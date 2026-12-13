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
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path

EVERY_SECONDS = 600
NEAR_LIMIT_PERCENT = 90
STOP_AT_PERCENT = 95
STOP_AT_LIMIT = True
TAIL_BYTES = 200_000
LIMITS_MAX_AGE = 1800
WARNING_MAX_AGE = 600
AGY_REFRESH_SECONDS = 120
SYNC_SAVE_TIMEOUT = 8

# Genuine provider warning phrases (matched ONLY against extracted text from
# provider system/API-error/usage-limit entries — never tool_result or user/assistant prose).
WARNING_TEXT = re.compile(
    r"^\s*[\[\s■⚠•·]*(?:(?:error|warning|heads up)[:,]?\s*)?(?:you(?:['’]ve| have)\s+)?"
    r"(grace allowance remains|usage limit (?:was )?reached|(?:hit|reached) your [^\n]{0,30}limit"
    r"|approaching (?:your )?(?:usage|rate) limit|less than \d+% of your|RESOURCE_EXHAUSTED"
    r"|quota (?:exceeded|exhausted)|rate limit (?:reached|exceeded))",
    re.I,
)
# Explicit provider limit-reset / release entries that clear earlier warnings.
RESET_TEXT = re.compile(
    r"(?:usage|rate) limit (?:has )?reset|earlier usage-limit notes no longer apply",
    re.I,
)
# Claude Code's exact bracketed meta wrap-up note injected when a grace allowance starts.
CLAUDE_GRACE_NOTE = re.compile(
    r"^\s*\[Usage limit reached;\s+a short grace allowance remains\b",
    re.I,
)
# Backwards-compatible alias.
WARNINGS = WARNING_TEXT
USED_PERCENT = re.compile(r'"used_percent(?:age)?":\s*([\d.]+)')


def _to_float(val):
    if isinstance(val, bool) or val is None:
        return None
    try:
        num = float(val)
    except (TypeError, ValueError):
        return None
    return num if math.isfinite(num) else None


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


def _extract_entry_text(val):
    """Extract plain text from a string or list of text content blocks (never tool_result)."""
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts = []
        for item in val:
            if isinstance(item, dict) and item.get("type", "text") in ("text", "input_text", "output_text"):
                txt = item.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _classify_transcript_entry(obj):
    """Classify a parsed transcript JSON entry as a genuine provider warning or reset.

    Returns:
      - ("reset", None, None, None) if the entry explicitly resets/releases earlier limit notes
      - ("warning", warning_text, source_kind, resets_at) for genuine provider system/API-error limit entries
      - None for user/assistant prose, tool_result, attachments, and all non-limit entries.
    """
    if not isinstance(obj, dict):
        return None
    etype = obj.get("type")
    subtype = obj.get("subtype")

    # 1. Explicit limit reset / release entries (Claude Code).
    if obj.get("usageLimitNote") == "release":
        return ("reset", None, None, None)
    if etype == "system" and subtype in (None, "informational", "notice"):
        sys_text = _extract_entry_text(obj.get("content") or obj.get("message"))
        if sys_text and RESET_TEXT.search(sys_text):
            return ("reset", None, None, None)
    if etype == "queue-operation":
        q_text = _extract_entry_text(obj.get("content") or obj.get("message"))
        if q_text and RESET_TEXT.search(q_text):
            return ("reset", None, None, None)

    # 2. Claude Code API error message (isApiErrorMessage=True).
    if obj.get("isApiErrorMessage") is True:
        err_code = str(obj.get("error") or "").lower()
        api_err = str(obj.get("apiError") or "").lower()
        api_status = obj.get("apiErrorStatus")
        ql = obj.get("quotaLimits") if isinstance(obj.get("quotaLimits"), dict) else {}
        api_params = obj.get("apiErrorParams") if isinstance(obj.get("apiErrorParams"), dict) else {}
        rl_info = api_params.get("rate_limit_info") if isinstance(api_params.get("rate_limit_info"), dict) else {}
        resets_at = ql.get("resetsAt") or ql.get("resets_at") or rl_info.get("resetsAt") or rl_info.get("resets_at")
        msg_obj = obj.get("message")
        msg_text = _extract_entry_text(msg_obj.get("content") if isinstance(msg_obj, dict) else msg_obj)
        is_rate_limit_err = (
            err_code == "rate_limit"
            or api_err in ("usage_limit_reached", "rate_limit_error", "rate_limit")
            or api_status == 429
            or str(ql.get("status") or "").lower() == "rejected"
        )
        if is_rate_limit_err:
            m = WARNING_TEXT.search(msg_text) if msg_text else None
            why = m.group(1) if m else (msg_text[:120].strip() if msg_text else "rate_limit")
            return ("warning", why, "api_error", resets_at)
        if msg_text:
            m = WARNING_TEXT.search(msg_text)
            if m:
                return ("warning", m.group(1), "api_error", resets_at)
        return None

    # 3. Claude Code system informational/warning/notice entries.
    if etype == "system":
        if subtype in ("stop_hook_summary", "away_summary", "local_command", "compact_boundary", "turn_duration"):
            return None
        sys_text = _extract_entry_text(obj.get("content") or obj.get("message"))
        if sys_text:
            m = WARNING_TEXT.search(sys_text)
            if m:
                return ("warning", m.group(1), "system", None)
        return None

    # 4. Claude Code injected meta wrap-up note (usageLimitNote="wrap_up" / bracketed grace note).
    if etype == "user":
        uln = obj.get("usageLimitNote")
        msg_obj = obj.get("message")
        raw_content = msg_obj.get("content") if isinstance(msg_obj, dict) else obj.get("content")
        # Never trust tool_result lists or ordinary user prose.
        if isinstance(raw_content, str):
            if uln and uln != "release":
                m = WARNING_TEXT.search(raw_content)
                if m:
                    return ("warning", m.group(1), "usage_limit_note", None)
            elif CLAUDE_GRACE_NOTE.search(raw_content):
                m = WARNING_TEXT.search(raw_content)
                if m:
                    return ("warning", m.group(1), "usage_limit_note", None)
        return None

    # 5. Codex rollout error/warning/rate_limit event_msg entries.
    if etype == "event_msg":
        inner = obj.get("payload")
        if isinstance(inner, dict) and inner.get("type") in (
            "error", "warning", "stream_error", "rate_limit", "turn_aborted", "system"
        ):
            for field in ("message", "reason", "error", "content", "text"):
                txt = _extract_entry_text(inner.get(field))
                if txt:
                    m = WARNING_TEXT.search(txt)
                    if m:
                        return ("warning", m.group(1), f"codex_{inner.get('type')}", None)
        return None

    # 6. Antigravity (agy) ERROR / SYSTEM_MESSAGE or explicit top-level error/warning entries.
    if etype in ("ERROR", "error", "warning", "SYSTEM_MESSAGE"):
        candidates = [
            obj.get("userMessage"),
            obj.get("message"),
            obj.get("content"),
        ]
        err_obj = obj.get("errorMessage")
        if isinstance(err_obj, dict):
            candidates.extend([err_obj.get("userMessage"), err_obj.get("message")])
        elif isinstance(err_obj, str):
            candidates.append(err_obj)
        for cand in candidates:
            txt = _extract_entry_text(cand)
            if txt:
                m = WARNING_TEXT.search(txt)
                if m:
                    return ("warning", m.group(1), str(etype).lower(), None)
        return None

    return None


def _inspect_transcript_details(transcript, now=None):
    """Inspect transcript tail and return (used_percent, window_id, warning_text, warning_source, warning_resets_at)."""
    if not transcript or not isinstance(transcript, str):
        return None, None, None, None, None
    try:
        with open(transcript, "rb") as f:
            f.seek(0, os.SEEK_END)
            size = f.tell()
            start = max(0, size - TAIL_BYTES)
            f.seek(start)
            tail = f.read().decode("utf-8", "replace")
    except (OSError, ValueError):
        return None, None, None, None, None
    if start > 0 and "\n" in tail:
        tail = tail.split("\n", 1)[1]
    lines = tail.splitlines()[-60:]

    used_pct = None
    window_id = None
    # Codex: the newest genuine token_count rate-limit report says how much of the 5-hour and weekly limits is used.
    for line in reversed(lines):
        if '"rate_limits"' not in line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if not isinstance(obj, dict):
            continue
        rl = None
        etype = obj.get("type")
        inner = obj.get("payload")
        if etype == "event_msg" and isinstance(inner, dict) and inner.get("type") == "token_count" and isinstance(inner.get("rate_limits"), dict):
            rl = inner["rate_limits"]
        elif etype == "token_count" and isinstance(obj.get("rate_limits"), dict):
            rl = obj["rate_limits"]
        if rl is not None:
            used_pct, window_id = _extract_best_window(rl, now=now)
            break

    # Scan recent entries chronologically so a later reset/release clears any earlier warning,
    # and ignore stale warnings older than WARNING_MAX_AGE or with expired resets_at.
    warning = None
    warning_source = None
    warning_resets_at = None
    for line in lines[-25:]:
        if not line.strip():
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        classified = _classify_transcript_entry(obj)
        if not classified:
            continue
        kind, text, source, resets_at = classified
        if kind == "reset":
            warning = None
            warning_source = None
            warning_resets_at = None
            continue
        if _is_expired(resets_at, now):
            continue
        if now is not None:
            entry_ts = _parse_reset_epoch(obj.get("timestamp") or obj.get("created_at"))
            if entry_ts is not None and now - entry_ts > WARNING_MAX_AGE:
                continue
        warning = text
        warning_source = source
        warning_resets_at = resets_at

    return used_pct, window_id, warning, warning_source, warning_resets_at


def _inspect_transcript(transcript, now=None):
    """Inspect transcript tail and return (used_percent, window_id, warning_text)."""
    used_pct, window_id, warning, _, _ = _inspect_transcript_details(transcript, now=now)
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
        data = json.loads((folder / "limits.json").read_text(encoding="utf-8", errors="replace"))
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
    # agy run under a HOME it was never logged into (a test's temp home) pops up a sign-in window.
    if not (Path.home() / ".gemini" / "antigravity-cli").exists():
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
        last_attempt = _to_float(stamp.read_text(encoding="utf-8", errors="replace").strip())
        if last_attempt is not None and now - last_attempt < AGY_REFRESH_SECONDS:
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

    Returns a dict with keys: used_percent, why, window_id, signal, warning_source, should_save, should_stop.
    """
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    t_pct, t_win, warning, warning_source, warning_resets_at = _inspect_transcript_details(transcript, now=now)

    entry = _read_limits_entry(folder, agent)
    l_pct, l_win = _extract_limits_reading(agent, entry, payload, now)

    if agent == "agy":
        _maybe_refresh_agy(folder, entry, now)

    # Choose the highest numeric reading across limits.json and transcript.
    used_pct = None
    window_id = None
    num_signal = None
    if l_pct is not None and (t_pct is None or l_pct >= t_pct):
        used_pct, window_id, num_signal = l_pct, l_win, "limits_json"
    elif t_pct is not None:
        used_pct, window_id, num_signal = t_pct, t_win, "transcript_rate_limits"

    numeric_stop = used_pct is not None and used_pct >= stop_at
    numeric_save = used_pct is not None and used_pct >= save_at

    signal = None
    why = None
    active_warning_source = None
    if numeric_stop:
        signal = num_signal
        why = f"{used_pct:.0f}% of the usage limit used"
        norm_win = f"{agent}:{window_id or 'default'}"
    elif warning is not None:
        # Stop triggered by a genuine provider transcript warning — do NOT attribute it to an
        # unrelated sub-threshold limits.json window (e.g. seven_day at 67%).
        signal = "transcript_warning"
        active_warning_source = warning_source
        why = warning
        if warning_resets_at not in (None, ""):
            norm_win = f"{agent}:warning:{warning_resets_at}"
        else:
            norm_win = f"{agent}:warning"
    elif numeric_save:
        signal = num_signal
        why = f"{used_pct:.0f}% of the usage limit used"
        norm_win = f"{agent}:{window_id or 'default'}"
    else:
        norm_win = f"{agent}:{window_id or 'default'}"

    should_save = why is not None
    should_stop = numeric_stop or (warning is not None)
    return {
        "used_percent": used_pct,
        "why": why,
        "window_id": norm_win,
        "signal": signal,
        "warning_source": active_warning_source,
        "should_save": should_save,
        "should_stop": should_stop,
    }


def _load_config(folder):
    try:
        cfg = json.loads((folder / "config.json").read_text(encoding="utf-8", errors="replace"))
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
        cwd = Path(cwd_raw).resolve() if (isinstance(cwd_raw, str) and cwd_raw) else Path.cwd().resolve()
    except (OSError, ValueError):
        cwd = Path(cwd_raw) if (isinstance(cwd_raw, str) and cwd_raw) else Path(".")
    session_id = str(payload.get("session_id") or payload.get("conversationId") or cwd)
    digest = hashlib.sha1(f"{agent}:{session_id}".encode("utf-8", errors="replace")).hexdigest()[:12]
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


def _safe_write_json(path, data):
    """Atomically write JSON to `path`, returning True on success and False on any OS/IO failure."""
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-", suffix=".tmp", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(data, f, ensure_ascii=True)
            os.replace(tmp_name, path)
            return True
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            return False
    except OSError:
        return False


def _last_ts(state, key):
    val = _to_float(state.get(key))
    return val if val is not None else 0.0


def _read_stdin_text():
    try:
        buf = getattr(sys.stdin, "buffer", None)
        if buf is not None:
            return buf.read().decode("utf-8", errors="replace")
        return sys.stdin.read()
    except Exception:
        return ""


def _emit_json(obj):
    try:
        sys.stdout.write(json.dumps(obj, ensure_ascii=True) + "\n")
        sys.stdout.flush()
    except Exception:
        pass


def _start_save(agent, raw, folder):
    try:
        folder.mkdir(parents=True, exist_ok=True)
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
    except OSError:
        pass


def _run_save_sync(agent, raw, folder):
    """Run autosave synchronously so the capsule is on disk before stopping the agent."""
    try:
        folder.mkdir(parents=True, exist_ok=True)
        payload_file = folder / f"tick-{os.getpid()}.json"
        payload_file.write_text(raw, encoding="utf-8")
        proc = subprocess.Popen(
            [sys.executable, "-m", "agent_comms.cli", "autosave", "--agent", agent, "--force", "--payload", str(payload_file)],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except OSError:
        return
    try:
        proc.wait(timeout=SYNC_SAVE_TIMEOUT)
    except (subprocess.TimeoutExpired, OSError):
        pass


def _main():
    agent = sys.argv[1] if len(sys.argv) > 1 else "claude"
    raw = _read_stdin_text()
    try:
        payload = json.loads(raw or "{}")
        if not isinstance(payload, dict):
            payload = {}
    except ValueError:
        _emit_json({})
        return

    session = str(payload.get("session_id") or payload.get("conversationId") or payload.get("cwd") or "")
    folder = Path.home() / ".agent-comms"
    state_file = folder / "saves.json"
    stops_file = folder / "limit_stops.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8", errors="replace"))
        if not isinstance(state, dict):
            state = {}
    except (OSError, ValueError):
        state = {}
    try:
        stops = json.loads(stops_file.read_text(encoding="utf-8", errors="replace"))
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
        used_pct = status.get("used_percent")
        why = status["why"] or (f"{used_pct:.0f}% of the usage limit used" if used_pct is not None else "usage limit reached")
        state[limit_key] = now
        state[session] = now
        stop_record = {
            "ts": now,
            "signal": status.get("signal") or "unknown",
            "why": why,
        }
        if used_pct is not None:
            stop_record["used_percent"] = used_pct
        if status.get("warning_source"):
            stop_record["warning_source"] = status["warning_source"]
        stops[stop_key] = stop_record
        payload["near_limit"] = why
        raw = json.dumps(payload)
        _safe_write_json(state_file, dict(list(state.items())[-400:]))
        if not _safe_write_json(stops_file, dict(list(stops.items())[-400:])):
            # Could not persist stop latch (e.g. unwritable ~/.agent-comms) -> fail open so we never loop-stop.
            _emit_json({})
            return
        _run_save_sync(agent, raw, folder)
        capsule_id = _capsule_id_for(agent, payload)
        reason = _format_stop_reason(why, capsule_id)
        _emit_json(_stop_response(agent, reason))
        return

    if status["should_save"] and now - _last_ts(state, limit_key) >= EVERY_SECONDS:
        # Save now, once per warning window, even if a regular save just ran.
        state[limit_key] = now
        state[session] = now
        payload["near_limit"] = status["why"]
        raw = json.dumps(payload)
        _safe_write_json(state_file, dict(list(state.items())[-400:]))
        _run_save_sync(agent, raw, folder)
        _emit_json({})
        return

    has_session_context = bool(session or payload.get("transcript_path") or payload.get("transcriptPath"))
    if has_session_context and not status["should_save"] and now - _last_ts(state, session) >= EVERY_SECONDS:
        state[session] = now
        if _safe_write_json(state_file, dict(list(state.items())[-400:])):
            _start_save(agent, raw, folder)

    _emit_json({})


def main():
    try:
        _main()
    except Exception:
        _emit_json({})


if __name__ == "__main__":
    main()
