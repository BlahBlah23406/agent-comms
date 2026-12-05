"""
Turn Autosave
=============
Saves one up-to-date capsule per conversation on every finished reply (Stop hook)
and right away when a usage limit shows up, so any agent on any machine can find
and continue the work.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent_comms.capsule.packager import CapsulePackager
from agent_comms.capsule.store import CapsuleStore
from agent_comms.config import config_manager
from agent_comms.fleet import titler
from agent_comms.models.capsule import ContextCapsule
from agent_comms.quota.watchdog import RATE_LIMIT_PATTERNS

KEEP_LOCAL = 40
MAX_SESSIONS = 200
HELPER_ENV = "AGENT_COMMS_HELPER"
# Instruction files and IDE context the CLIs send as if the user typed them.
INJECTED = re.compile(r"#\s*(AGENTS\.md|CLAUDE\.md|GEMINI\.md) instructions|# Context from my IDE", re.I)
ROLES = {"gemini": "assistant", "model": "assistant", "USER_INPUT": "user", "PLANNER_RESPONSE": "assistant"}


def _is_helper_env() -> bool:
    return os.environ.get(HELPER_ENV, "").strip().lower() in ("1", "true", "yes")


def task_id_for(folder: Path) -> str:
    return "auto-" + (re.sub(r"[^A-Za-z0-9_-]+", "-", folder.name).strip("-") or "root")


def capsule_id_for(agent: str, session_id: str) -> str:
    """Stable per-conversation capsule ID derived from agent and session ID."""
    digest = hashlib.sha1(f"{agent}:{session_id}".encode("utf-8")).hexdigest()[:12]
    return f"chat-{digest}"


def _text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = [
            c.get("text", "")
            for c in content
            if isinstance(c, dict) and c.get("type", "text") in ("text", "input_text", "output_text")
        ]
        return "\n".join(p for p in parts if isinstance(p, str) and p)
    return ""


def _message(obj: Any) -> Optional[Tuple[str, str]]:
    if not isinstance(obj, dict):
        return None
    msg = obj.get("payload") or obj.get("message") or obj
    if not isinstance(msg, dict):
        return None
    role = msg.get("role") or obj.get("type")
    content = msg.get("content")
    if obj.get("type") == "event_msg":
        role = {"user_message": "user", "agent_message": "assistant"}.get(msg.get("type"))
        content = msg.get("message")
    role = ROLES.get(role, role)
    if role not in ("user", "assistant"):
        return None
    text = _text(content).strip()
    if role == "user":
        request = re.search(r"<USER_REQUEST>(.*?)</USER_REQUEST>", text, re.S)
        if request:
            text = request.group(1).strip()
        elif INJECTED.match(text):
            marker = "## My request for Codex:"
            if not text.startswith("# Context from my IDE") or marker not in text:
                return None
            text = text.partition(marker)[2].strip()
        elif text.startswith(("<environment_context>", "<command-name>", "<local-command-", "<system-reminder>")):
            return None
    if not text:
        return None
    return role, text


def read_transcript(path: Optional[str]) -> Tuple[List[Tuple[str, str]], str]:
    """Returns (messages, raw tail) from a Claude, Codex, or Gemini transcript."""
    if not path:
        return [], ""
    try:
        raw = Path(path).read_text(encoding="utf-8-sig", errors="replace")
    except OSError:
        return [], ""
    try:
        whole = json.loads(raw)
        rows = whole.get("messages", [whole]) if isinstance(whole, dict) else whole
        if not isinstance(rows, list):
            rows = []
    except ValueError:
        rows = []
        for line in raw.splitlines():
            try:
                rows.append(json.loads(line))
            except ValueError:
                continue
    messages = []
    for row in rows:
        message = _message(row)
        if message and messages[-1:] != [message]:
            messages.append(message)
    tail = "\n".join(raw.splitlines()[-3:])
    return messages, tail


def hit_limit(text: str) -> bool:
    return any(p.search(text) for p in RATE_LIMIT_PATTERNS)


def _count_turn(session_id: str) -> int:
    state_file = config_manager.config_dir / "turns.json"
    try:
        state = json.loads(state_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        state = {}
    state[session_id] = state.pop(session_id, 0) + 1
    state = dict(list(state.items())[-MAX_SESSIONS:])
    state_file.write_text(json.dumps(state), encoding="utf-8")
    return state[session_id]


def _is_autosave_chat(data: Dict[str, Any]) -> bool:
    meta = data.get("extra_metadata")
    if isinstance(meta, dict) and meta.get("autosave"):
        return True
    cid = str(data.get("capsule_id") or "")
    return cid.startswith("chat-")


def _prune(store: CapsuleStore, task_id: str):
    """Prune oldest autosave conversation capsules for this folder; never delete non-autosave capsules."""
    if not store.base_dir or not store.base_dir.exists():
        return
    try:
        keep_cfg = config_manager.get("autosave_keep")
        keep = int(keep_cfg) if keep_cfg is not None and str(keep_cfg) != "" else KEEP_LOCAL
    except (TypeError, ValueError):
        keep = KEEP_LOCAL
    if keep <= 0:
        return

    autosaves: List[Tuple[Tuple[float, str], Path]] = []
    for path in store.base_dir.glob(f"{task_id}_*.json"):
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not _is_autosave_chat(data):
                continue
            stat = path.stat()
            meta = data.get("extra_metadata") if isinstance(data.get("extra_metadata"), dict) else {}
            ts = str(meta.get("updated_at") or data.get("created_at") or "")
            autosaves.append(((stat.st_mtime, ts), path))
        except (OSError, ValueError):
            continue

    if len(autosaves) <= keep:
        return
    autosaves.sort(key=lambda item: item[0])
    for _, path in autosaves[:-keep]:
        path.unlink(missing_ok=True)
        path.with_suffix(".md").unlink(missing_ok=True)


def autosave(
    payload: Dict[str, Any],
    agent: str,
    every: Optional[int] = None,
    store: Optional[CapsuleStore] = None,
    force: bool = False,
) -> Optional[ContextCapsule]:
    if _is_helper_env():
        return None

    folder = Path(payload.get("cwd") or payload.get("workingDirectory") or Path.cwd()).resolve()
    transcript = payload.get("transcript_path") or payload.get("transcriptPath")
    session_id = payload.get("session_id") or payload.get("conversationId") or payload.get("sessionId")
    if not (session_id or transcript):
        return None
    session_id = str(session_id or Path(transcript).resolve())
    turn = 0 if force else _count_turn(session_id)

    messages, tail = read_transcript(transcript)
    if agent == "agy" and not messages and re.fullmatch(r"[a-zA-Z0-9_-]+", session_id):
        # Stop hooks can identify the conversation without supplying a transcript path.
        logs = Path.home() / ".gemini" / "antigravity-cli" / "brain" / session_id / ".system_generated" / "logs"
        for log in sorted(logs.glob("transcript*.jsonl"), key=lambda p: p.stat().st_mtime_ns):
            records, log_tail = read_transcript(str(log))
            messages.extend(records)
            if log_tail:
                tail = log_tail
    reply = _text(payload.get("last_assistant_message") or payload.get("lastAssistantMessage") or payload.get("prompt_response")).strip()
    limited = hit_limit(f"{reply}\n{tail}") or bool(payload.get("near_limit"))

    # Every Stop saves a capsule by default, even if legacy config still has autosave_every=2.
    # Only throttle when a caller explicitly passes every > 1.
    if every is not None and every > 1 and not force and turn % every and not limited:
        return None

    store = store or CapsuleStore()
    task_id = task_id_for(folder)
    capsule_id = capsule_id_for(agent, session_id)

    existing: Optional[ContextCapsule] = None
    existing_path = store.base_dir / f"{task_id}_{capsule_id}.json"
    if not existing_path.is_file():
        # A chat can change working directory between hooks. Keep its original store key.
        existing_path = next(store.base_dir.glob(f"*_{capsule_id}.json"), existing_path)
    if existing_path.is_file():
        try:
            existing = store.load_from_file(existing_path)
            task_id = existing.task_id
        except Exception:
            existing = None

    users = [t for r, t in messages if r == "user"]
    if not reply:
        reply = next((t for r, t in reversed(messages) if r == "assistant"), "")
    if not users and existing and existing.task_graph.goal != "Unknown goal":
        users.append(existing.task_graph.goal)
    prompt_text = _text(payload.get("prompt") or payload.get("lastUserInput")).strip()
    if prompt_text and (not users or users[-1] != prompt_text):
        users = [*users, prompt_text]

    first = users[0] if users else "Unknown goal"
    if not reply and existing and existing.executive_summary != "No reply yet.":
        reply = existing.executive_summary
    last = prompt_text or (users[-1] if users else first)
    if len(last) < 40:
        # "continue" alone says nothing; add the last real request.
        earlier = next((u for u in reversed(users) if len(u) >= 40 and u != first), "")
        if earlier:
            last = f"{last} (earlier request: {earlier[:600]})"

    existing_meta = existing.extra_metadata if (existing and isinstance(existing.extra_metadata, dict)) else {}
    prev_turns = int(existing_meta.get("turns") or existing_meta.get("turn") or 0)
    turns = max(prev_turns, turn) if not force else max(prev_turns, 1)
    if not force and turns < 1:
        turns = 1

    h_title = titler.heuristic_title(folder.name, users, fallback=first)
    h_summary = titler.heuristic_summary(first, last, reply, folder_name=folder.name)

    has_llm_title = existing is not None and existing_meta.get("title_source") == "llm" and bool(existing.title)
    title = existing.title if has_llm_title else h_title
    same_reply = existing is not None and existing.executive_summary == reply[:2000]
    existing_summary = titler.get_capsule_summary(existing) if has_llm_title and same_reply else ""
    summary = existing_summary or h_summary
    title_source = "llm" if has_llm_title else "heuristic"

    capsule = CapsulePackager(workspace_path=folder, store=store).package(
        task_id=task_id,
        title=title,
        executive_summary=reply[:2000] or "No reply yet.",
        goal=first[:1500],
        next_action=f"Continue from the last request: {last[:800]}",
        agent_name=agent,
        session_id=session_id,
        capture_loose_files=False,
    )

    now_iso = datetime.now(timezone.utc).isoformat()
    started_at = existing_meta.get("started_at") or (existing.created_at if existing else None) or now_iso
    capsule.capsule_id = capsule_id
    capsule.created_at = now_iso
    capsule.title = title
    titler.set_capsule_summary(capsule, summary)

    prev_llm_turn = existing_meta.get("llm_titled_turn")
    prev_attempted_turn = existing_meta.get("llm_attempted_turn")
    effective_last = prev_llm_turn if prev_llm_turn is not None else prev_attempted_turn
    want_titler = titler.should_title(turns, effective_last) and titler.pick_agent() is not None

    capsule.extra_metadata.update({
        "autosave": True,
        "turn": turn,
        "turns": turns,
        "hit_limit": limited,
        "started_at": started_at,
        "updated_at": now_iso,
        "agent": agent,
        "folder": str(folder),
        "title_source": title_source,
    })
    if prev_llm_turn is not None:
        capsule.extra_metadata["llm_titled_turn"] = prev_llm_turn
    if existing_meta.get("llm_titler_agent"):
        capsule.extra_metadata["llm_titler_agent"] = existing_meta["llm_titler_agent"]
    if existing_meta.get("llm_titler_model"):
        capsule.extra_metadata["llm_titler_model"] = existing_meta["llm_titler_model"]
    if want_titler:
        capsule.extra_metadata["llm_attempted_turn"] = turns
    elif prev_attempted_turn is not None:
        capsule.extra_metadata["llm_attempted_turn"] = prev_attempted_turn
    if payload.get("near_limit"):
        capsule.extra_metadata["near_limit"] = payload["near_limit"]

    store.save(capsule)
    _prune(store, capsule.task_id)

    saved_path = store.base_dir / f"{capsule.task_id}_{capsule.capsule_id}.json"
    if want_titler and saved_path.is_file():
        is_default = bool(getattr(store, "_is_default_store", False))
        try:
            titler.spawn_titler(
                capsule_path=saved_path,
                capsule_id=capsule.capsule_id,
                task_id=capsule.task_id,
                store_dir=store.base_dir,
                storage_url=getattr(store, "storage_url", None) if is_default else None,
                folder_name=folder.name,
                user_messages=users,
                last_reply=reply,
                turn=turns,
                push_remote=None if is_default else False,
            )
        except Exception:
            pass
    return capsule


def latest(task_id: str, store: Optional[CapsuleStore] = None) -> Optional[ContextCapsule]:
    store = store or CapsuleStore()
    best: Optional[ContextCapsule] = None
    for path in store.base_dir.glob(f"{task_id}_*.json"):
        try:
            cap = store.load_from_file(path)
        except Exception:
            continue
        if not best or cap.created_at > best.created_at:
            best = cap
    if store.storage_url:
        try:
            records = [r for r in store.list_storage_capsules(task_id=task_id) if r.task_id == task_id]
            newest = max(records, key=lambda r: r.created_at, default=None)
            if newest and (not best or newest.created_at > best.created_at):
                best = store.pull_from_storage(newest.capsule_id, save_local=True)
        except Exception:
            pass
    return best
