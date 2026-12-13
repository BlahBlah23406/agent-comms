"""
Statusline & Quota Wrapper
==========================
Stdlib-only helper for recording live usage-limit percentages to
~/.agent-comms/limits.json so tick.py can save and stop an agent before cut-off.

1. Claude Code statusLine wrapper:
   Reads Claude Code's statusLine JSON from stdin, extracts `rate_limits`
   (five_hour / seven_day / spend_limit / etc.), writes the latest reading to
   ~/.agent-comms/limits.json["claude"], and if a previous user statusLine
   command was chained (--chain-b64), runs it with the same stdin and passes
   its stdout through unchanged.

2. Antigravity (agy) quota refresh:
   `python3 statusline.py --refresh-agy` runs `agy usage --json` and writes
   the parsed per-group remaining_fraction -> used_percent into
   ~/.agent-comms/limits.json["agy"].
"""

import base64
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

LIMITS_FILE_NAME = "limits.json"
CHAIN_TIMEOUT = 5


def _to_float(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


def parse_claude_rate_limits(payload):
    """Extract Claude Code rate_limits dict from a statusLine stdin JSON payload."""
    if not isinstance(payload, dict):
        return None
    rl = payload.get("rate_limits")
    if not isinstance(rl, dict):
        return None

    windows = {}
    worst_name = None
    worst_pct = None
    worst_reset = None

    for name, info in rl.items():
        if not isinstance(info, dict):
            continue
        pct = _to_float(info.get("used_percentage"))
        if pct is None:
            pct = _to_float(info.get("used_percent"))
        if pct is None:
            util = _to_float(info.get("utilization"))
            if util is not None:
                pct = util * 100.0 if 0.0 <= util <= 1.0 else util
        if pct is None:
            continue
        resets_at = info.get("resets_at")
        if resets_at is None:
            resets_at = info.get("resetsAt")
        windows[name] = {"used_percent": round(pct, 2), "resets_at": resets_at}
        if worst_pct is None or pct > worst_pct:
            worst_pct = pct
            worst_name = name
            worst_reset = resets_at

    if worst_pct is None:
        return None

    entry = {
        "used_percent": round(worst_pct, 2),
        "window": worst_name,
        "resets_at": worst_reset,
        "windows": windows,
        "updated_at": time.time(),
    }
    session_id = payload.get("session_id")
    if session_id:
        entry["session_id"] = str(session_id)
    return entry


def parse_agy_usage(payload):
    """Parse `agy usage --json` output into a limits.json entry for provider 'agy'."""
    if not isinstance(payload, dict):
        return None
    cmd = payload.get("command")
    data = cmd.get("data") if isinstance(cmd, dict) else payload.get("data")
    if not isinstance(data, dict):
        return None
    groups_raw = data.get("groups")
    if not isinstance(groups_raw, list):
        return None

    groups = {}
    overall_pct = None
    overall_win = None
    overall_reset = None

    for grp in groups_raw:
        if not isinstance(grp, dict):
            continue
        gname = str(grp.get("name") or "").lower()
        buckets = grp.get("buckets")
        if not isinstance(buckets, list):
            continue

        windows = {}
        grp_pct = None
        grp_win = None
        grp_reset = None
        group_key = "3p" if ("claude" in gname or "gpt" in gname) else ("gemini" if "gemini" in gname else (gname or "default"))

        for b in buckets:
            if not isinstance(b, dict):
                continue
            rem = _to_float(b.get("remaining_fraction"))
            if rem is None:
                rem = _to_float(b.get("remainingFraction"))
            if rem is None:
                continue
            pct = round(max(0.0, min(100.0, (1.0 - rem) * 100.0)), 2)
            bid = str(b.get("id") or b.get("window") or "quota")
            reset_time = b.get("reset_time") or b.get("resetTime")
            if reset_time == "1970-01-01T00:00:00Z":
                reset_time = None
            windows[bid] = {"used_percent": pct, "resets_at": reset_time}
            if grp_pct is None or pct > grp_pct:
                grp_pct = pct
                grp_win = bid
                grp_reset = reset_time

        if grp_pct is not None:
            groups[group_key] = {
                "used_percent": grp_pct,
                "window": grp_win,
                "resets_at": grp_reset,
                "windows": windows,
            }
            if overall_pct is None or grp_pct > overall_pct:
                overall_pct = grp_pct
                overall_win = grp_win
                overall_reset = grp_reset

    if overall_pct is None:
        return None

    return {
        "used_percent": overall_pct,
        "window": overall_win,
        "resets_at": overall_reset,
        "groups": groups,
        "updated_at": time.time(),
    }


def record_provider_limit(provider, entry, folder=None):
    """Atomically merge `entry` under `provider` in ~/.agent-comms/limits.json."""
    if not entry:
        return
    try:
        base = Path(folder) if folder else (Path.home() / ".agent-comms")
        base.mkdir(parents=True, exist_ok=True)
        limits_path = base / LIMITS_FILE_NAME
        try:
            current = json.loads(limits_path.read_text(encoding="utf-8", errors="replace"))
            if not isinstance(current, dict):
                current = {}
        except (OSError, ValueError):
            current = {}
        current[provider] = entry
        fd, tmp_name = tempfile.mkstemp(prefix=".limits-", suffix=".json", dir=str(base))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(current, f, indent=2, ensure_ascii=True)
            os.replace(tmp_name, limits_path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
    except Exception:
        pass


def refresh_agy_limits(folder=None, agy_bin=None, timeout=10):
    """Query `agy usage --json` and store parsed quota percentages in limits.json."""
    try:
        exe = agy_bin or shutil.which("agy")
        if not exe:
            return None
        res = subprocess.run(
            [exe, "usage", "--json"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            check=False,
        )
        if res.returncode != 0 or not res.stdout.strip():
            return None
        payload = json.loads(res.stdout)
    except Exception:
        return None
    entry = parse_agy_usage(payload)
    if entry:
        record_provider_limit("agy", entry, folder=folder)
    return entry


def decode_chain(encoded):
    if not encoded:
        return ""
    try:
        return base64.urlsafe_b64decode(encoded.encode("ascii")).decode("utf-8")
    except Exception:
        return ""


def _write_stream_bytes(stream, data):
    if not data:
        return
    try:
        buf = getattr(stream, "buffer", None)
        if buf is not None:
            buf.write(data)
            buf.flush()
        else:
            stream.write(data.decode("utf-8", errors="replace"))
            stream.flush()
    except Exception:
        pass


def run_chained_command(command, raw_bytes, timeout=CHAIN_TIMEOUT):
    """Run the user's original statusLine command with identical stdin and pass stdout through."""
    if not command:
        return 0
    try:
        res = subprocess.run(
            command,
            shell=True,
            input=raw_bytes,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
        _write_stream_bytes(sys.stdout, res.stdout)
        _write_stream_bytes(sys.stderr, res.stderr)
        return 0
    except Exception:
        return 0


def _read_stdin_bytes():
    try:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            return buf.read()
        return sys.stdin.read().encode("utf-8", errors="replace")
    except Exception:
        return b""


def _main(argv=None):
    args = list(sys.argv[1:] if argv is None else argv)

    if "--refresh-agy" in args:
        refresh_agy_limits()
        return 0

    provider = "claude"
    chain_cmd = ""
    i = 0
    while i < len(args):
        arg = args[i]
        if arg == "--chain-b64" and i + 1 < len(args):
            chain_cmd = decode_chain(args[i + 1])
            i += 2
        elif arg == "--chain" and i + 1 < len(args):
            chain_cmd = args[i + 1]
            i += 2
        elif not arg.startswith("-"):
            provider = arg
            i += 1
        else:
            i += 1

    raw_bytes = _read_stdin_bytes()
    try:
        payload = json.loads(raw_bytes.decode("utf-8", "replace") or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except Exception:
        payload = {}

    if provider == "claude":
        entry = parse_claude_rate_limits(payload)
        if entry:
            record_provider_limit("claude", entry)

    if chain_cmd:
        return run_chained_command(chain_cmd, raw_bytes)
    return 0


def main(argv=None):
    try:
        return _main(argv)
    except Exception:
        return 0


if __name__ == "__main__":
    raise SystemExit(main())
