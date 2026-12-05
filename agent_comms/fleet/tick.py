"""
Tool-Call Tick
==============
Runs after tool calls (Claude Code, Codex) and around model invocations (agy).
Kept to the standard library so it starts fast.

Every 10 minutes it starts a background save, so long turns are saved too.
When usage reaches `save_at_percent` (default 90%), it saves immediately
(synchronously) so the capsule is on disk before a cut-off. When usage reaches
`stop_at_percent` (default 95%) — or a limit warning appears in the transcript —
and `stop_at_limit` is enabled (default true), it synchronously saves the
capsule and emits a stop request so the user can resume cleanly
on another provider. Stops at most once per session per limit window so the
user can deliberately continue if they want.
"""

from datetime import datetime, timezone
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path

EVERY_SECONDS = 600
NEAR_LIMIT_PERCENT = 90
STOP_AT_PERCENT = 95
STOP_AT_LIMIT = True
TAIL_BYTES = 200_000
LIMITS_MAX_AGE = 1800
AGY_REFRESH_SECONDS = 120
SYNC_SAVE_TIMEOUT = 20

# Warnings that come before (or right at) the cut-off. Only a message that starts with one counts,
# so a chat or tool output that merely talks about limits doesn't trigger a save.
WARNINGS = re.compile(
    r'"(?:content|message|text|userMessage)":\s*"[\[\s■⚠]*(?:(?:error|warning|heads up)[:,]?\s*)?(?:you(?:[\'’]ve| have)\s+)?'
    r'(grace allowance remains|usage limit (?:was )?reached|(?:hit|reached) your [^"]{0,20}limit'
    r'|approaching (?:your )?(?:usage|rate) limit|less than \d+% of your|RESOURCE_EXHAUSTED|quota (?:exceeded|exhausted))',
    re.I,
)
USED_PERCENT = re.compile(r'"used_percent(?:age)?":\s*([\d.]+)')


def _to_float(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        return float(val)
    except (TypeError, ValueError):
        return None


def _to_bool(val, default):
    if val is None:
        return default
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("0", "false", "no", "off"):
            return False
        if low in ("1", "true", "yes", "on"):
            return True
    return default


def _parse_reset_epoch(resets_at):
    """Convert numeric epoch or ISO-8601 UTC string to Unix epoch float, or None."""
    num = _to_float(resets_at)
    if num is not None:
        return num if num > 0 else None
    if isinstance(resets_at, str) and resets_at.strip():
        text = resets_at.strip()
        if text.startswith("1970-01-01"):
            return None
        try:
            dt = datetime.fromisoformat(text.replace("Z", "+00:00"))
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            ts = dt.timestamp()
            return ts if ts > 0 else None
        except ValueError:
            return None
    return None


def _is_expired(resets_at, now):
    if now is None:
        return False
    ts = _parse_reset_epoch(resets_at)
    return ts is not None and ts <= now


def _extract_best_window(rate_limits_dict, now=None):
    """Return (max_used_percent, window_id) from a dict of rate-limit windows."""
    if not isinstance(rate_limits_dict, dict):
        return None, None
    best_pct = None
    best_win = None
    for name, info in rate_limits_dict.items():
        if not isinstance(info, dict):
            continue
        pct = _to_float(info.get("used_percent"))
        if pct is None:
            pct = _to_float(info.get("used_percentage"))
        if pct is None:
            continue
        resets_at = info.get("resets_at")
        if resets_at is None:
            resets_at = info.get("resetsAt")
        if _is_expired(resets_at, now):
            continue
        if best_pct is None or pct > best_pct:
            best_pct = pct
            best_win = f"{name}:{resets_at}" if resets_at not in (None, "") else str(name)
    return best_pct, best_win


def _inspect_transcript(transcript, now=None):
    """Inspect transcript tail and return (used_percent, window_id, warning_text)."""
    if not transcript:
        return None, None, None
    try:
        with open(transcript, "rb") as f:
            f.seek(0, os.SEEK_END)
            f.seek(max(0, f.tell() - TAIL_BYTES))
            tail = f.read().decode("utf-8", "ignore")
    except OSError:
        return None, None, None
    lines = tail.splitlines()[-60:]

    used_pct = None
    window_id = None
    # Codex: the newest rate-limit report says how much of the 5-hour and weekly limits is used.
    for line in reversed(lines):
        if '"rate_limits"' in line:
            parsed = False
            try:
                obj = json.loads(line)
                if isinstance(obj, dict):
                    rl = None
                    inner = obj.get("payload")
                    if isinstance(inner, dict) and isinstance(inner.get("rate_limits"), dict):
                        rl = inner["rate_limits"]
                    elif isinstance(obj.get("rate_limits"), dict):
                        rl = obj["rate_limits"]
                    if rl is not None:
                        used_pct, window_id = _extract_best_window(rl, now=now)
                        parsed = True
            except ValueError:
                parsed = False
            if not parsed:
                used = [float(v) for v in USED_PERCENT.findall(line)]
                if used:
                    used_pct = max(used)
                    window_id = "transcript"
            break

    warning = None
    for line in lines[-25:]:
        match = WARNINGS.search(line)
        if match:
            warning = match.group(1)
            break

    return used_pct, window_id, warning


def near_limit(transcript, percent=NEAR_LIMIT_PERCENT):
    """Why this chat is about to run out of usage, or None."""
    used_pct, _, warning = _inspect_transcript(transcript)
    if used_pct is not None and used_pct >= percent:
        return f"{used_pct:.0f}% of the usage limit used"
    if warning:
        return warning
    return None


def _read_limits_entry(folder, agent):
    """Read provider entry from ~/.agent-comms/limits.json, or None."""
    try:
        data = json.loads((folder / "limits.json").read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get(agent), dict):
            return data[agent]
    except (OSError, ValueError):
        pass
    return None


def _extract_limits_reading(agent, entry, payload, now):
    """Return (used_percent, window_id) from a limits.json provider entry, or (None, None)."""
    if not isinstance(entry, dict):
        return None, None
    updated_at = _to_float(entry.get("updated_at"))
    if updated_at is not None and now - updated_at > LIMITS_MAX_AGE:
        return None, None

    target = entry
    if agent == "agy" and isinstance(entry.get("groups"), dict):
        groups = entry["groups"]
        model = str(payload.get("modelName") or payload.get("model") or "").lower()
        if any(tok in model for tok in ("claude", "gpt", "o1", "o3", "o4")) and isinstance(groups.get("3p"), dict):
            target = groups["3p"]
        elif any(tok in model for tok in ("gemini", "orchestrator")) and isinstance(groups.get("gemini"), dict):
            target = groups["gemini"]

    if isinstance(target.get("windows"), dict):
        pct, win = _extract_best_window(target["windows"], now=now)
        if pct is not None:
            return pct, win

    pct = _to_float(target.get("used_percent"))
    if pct is None:
        pct = _to_float(target.get("used_percentage"))
    if pct is None:
        return None, None
    resets_at = target.get("resets_at")
    if _is_expired(resets_at, now):
        return None, None
    win_name = str(target.get("window") or "default")
    win_id = f"{win_name}:{resets_at}" if resets_at not in (None, "") else win_name
    return pct, win_id


def _maybe_refresh_agy(folder, entry, now):
    """Spawn a detached background refresh of `agy usage --json` when cached quota is missing/stale."""
    if os.environ.get("AGENT_COMMS_NO_AGY_REFRESH") == "1":
        return
    if isinstance(entry, dict):
        updated_at = _to_float(entry.get("updated_at"))
        if updated_at is None and (_to_float(entry.get("used_percent")) is not None or _to_float(entry.get("used_percentage")) is not None):
            # Static/manual fixture without timestamp — do not overwrite in background.
            return
        if updated_at is not None and now - updated_at < AGY_REFRESH_SECONDS:
            return
    if not shutil.which("agy"):
        return
    stamp = folder / ".agy_refresh_ts"
    try:
        last_attempt = float(stamp.read_text(encoding="utf-8").strip())
        if now - last_attempt < AGY_REFRESH_SECONDS:
            return
    except (OSError, ValueError):
        pass
    try:
        folder.mkdir(parents=True, exist_ok=True)
        stamp.write_text(str(now), encoding="utf-8")
        subprocess.Popen(
            [sys.executable, str(Path(__file__).with_name("statusline.py")), "--refresh-agy"],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
    except OSError:
        pass


def detect_limit(agent, payload, folder, save_at, stop_at, now):
    """Evaluate all available usage-limit signals for `agent`.

    Returns a dict with keys: used_percent, why, window_id, should_save, should_stop.
    """
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    t_pct, t_win, warning = _inspect_transcript(transcript, now=now)

    entry = _read_limits_entry(folder, agent)
    l_pct, l_win = _extract_limits_reading(agent, entry, payload, now)

    if agent == "agy":
        _maybe_refresh_agy(folder, entry, now)

    # Choose the highest numeric reading across limits.json and transcript.
    used_pct = None
    window_id = None
    if l_pct is not None and (t_pct is None or l_pct >= t_pct):
        used_pct, window_id = l_pct, l_win
    elif t_pct is not None:
        used_pct, window_id = t_pct, t_win

    why = None
    if used_pct is not None and used_pct >= save_at:
        why = f"{used_pct:.0f}% of the usage limit used"
    elif warning:
        why = warning

    should_save = why is not None
    should_stop = (used_pct is not None and used_pct >= stop_at) or (warning is not None)
    norm_win = f"{agent}:{window_id or ('warning' if warning else 'default')}"
    return {
        "used_percent": used_pct,
        "why": why,
        "window_id": norm_win,
        "should_save": should_save,
        "should_stop": should_stop,
    }


def _load_config(folder):
    try:
        cfg = json.loads((folder / "config.json").read_text(encoding="utf-8"))
        if not isinstance(cfg, dict):
            cfg = {}
    except (OSError, ValueError):
        cfg = {}
    save_at = _to_float(cfg.get("save_at_percent"))
    if save_at is None:
        save_at = float(NEAR_LIMIT_PERCENT)
    stop_at = _to_float(cfg.get("stop_at_percent"))
    if stop_at is None:
        stop_at = float(STOP_AT_PERCENT)
    stop_enabled = _to_bool(cfg.get("stop_at_limit"), STOP_AT_LIMIT)
    return save_at, stop_at, stop_enabled


def _capsule_id_for(agent, payload):
    """Compute the same deterministic capsule ID as agent_comms.fleet.autosave.capsule_id_for."""
    cwd_raw = payload.get("cwd")
    try:
        cwd = Path(cwd_raw).resolve() if cwd_raw else Path.cwd().resolve()
    except OSError:
        cwd = Path(cwd_raw) if cwd_raw else Path(".")
    session_id = str(payload.get("session_id") or payload.get("conversationId") or cwd)
    digest = hashlib.sha1(f"{agent}:{session_id}".encode("utf-8")).hexdigest()[:12]
    return f"chat-{digest}"


def _format_stop_reason(why, capsule_id):
    return (
        f"Near usage limit ({why}). Work saved as capsule {capsule_id}. "
        "Resume on another provider with `agent-comms resume`."
    )


def _can_stop_event(agent, payload):
    """Whether the current hook event natively supports stopping execution."""
    if agent == "agy":
        # agy PostToolUse only supports overwriteResult; PreInvocation and PostInvocation support terminationBehavior.
        event = str(payload.get("hookEventName") or payload.get("hook_event_name") or "")
        return event != "PostToolUse"
    return True


def _stop_response(agent, reason):
    """Build the agent-specific hook JSON that requests an end to the turn."""
    if agent == "agy":
        return {
            "injectSteps": [{"errorMessage": {"userMessage": reason}}],
            "terminationBehavior": "terminate",
        }
    if agent == "codex":
        # Codex CLI 0.172 sends stopReason to the model as the tool result.
        reason = f"End this turn now without calling more tools. Tell the user: {reason}"
    return {"continue": False, "stopReason": reason}


def _start_save(agent, raw, folder):
    payload_file = folder / f"tick-{os.getpid()}.json"
    payload_file.write_text(raw, encoding="utf-8")
    subprocess.Popen(
        [sys.executable, "-m", "agent_comms.cli", "autosave", "--agent", agent, "--force", "--payload", str(payload_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        start_new_session=True,
        creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )


def _run_save_sync(agent, raw, folder):
    """Run autosave synchronously so the capsule is on disk before stopping the agent."""
    payload_file = folder / f"tick-{os.getpid()}.json"
    payload_file.write_text(raw, encoding="utf-8")
    proc = subprocess.Popen(
        [sys.executable, "-m", "agent_comms.cli", "autosave", "--agent", agent, "--force", "--payload", str(payload_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        proc.wait(timeout=SYNC_SAVE_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        pass


def main():
    agent = sys.argv[1] if len(sys.argv) > 1 else "claude"
    raw = sys.stdin.read()
    try:
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        print("{}")
        return

    session = str(payload.get("session_id") or payload.get("conversationId") or payload.get("cwd") or "")
    folder = Path.home() / ".agent-comms"
    state_file = folder / "saves.json"
    stops_file = folder / "limit_stops.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    try:
        stops = json.loads(stops_file.read_text(encoding="utf-8"))
        if not isinstance(stops, dict):
            stops = {}
    except (OSError, ValueError):
        stops = {}

    now = time.time()
    save_at, stop_at, stop_enabled = _load_config(folder)
    status = detect_limit(agent, payload, folder, save_at, stop_at, now)

    limit_key = f"limit:{session}"
    stop_key = f"{session}|{status['window_id']}"
    will_stop = (
        status["should_stop"]
        and stop_enabled
        and _can_stop_event(agent, payload)
        and stop_key not in stops
    )

    if will_stop:
        why = status["why"] or f"{status['used_percent']:.0f}% of the usage limit used"
        state[limit_key] = now
        state[session] = now
        stops[stop_key] = now
        payload["near_limit"] = why
        raw = json.dumps(payload)
        folder.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(dict(list(state.items())[-400:])), encoding="utf-8")
        stops_file.write_text(json.dumps(dict(list(stops.items())[-400:])), encoding="utf-8")
        _run_save_sync(agent, raw, folder)
        capsule_id = _capsule_id_for(agent, payload)
        reason = _format_stop_reason(why, capsule_id)
        print(json.dumps(_stop_response(agent, reason)))
        return

    if status["should_save"] and now - state.get(limit_key, 0) >= EVERY_SECONDS:
        # Save now, once per warning window, even if a regular save just ran.
        state[limit_key] = now
        state[session] = now
        payload["near_limit"] = status["why"]
        raw = json.dumps(payload)
        folder.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(dict(list(state.items())[-400:])), encoding="utf-8")
        _run_save_sync(agent, raw, folder)
        print("{}")
        return

    if not status["should_save"] and now - state.get(session, 0) >= EVERY_SECONDS:
        state[session] = now
        folder.mkdir(parents=True, exist_ok=True)
        state_file.write_text(json.dumps(dict(list(state.items())[-400:])), encoding="utf-8")
        _start_save(agent, raw, folder)

    print("{}")


if __name__ == "__main__":
    main()
