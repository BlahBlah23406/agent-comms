"""
Capsule Titler & Summarizer
===========================
Produces an instant heuristic title and short summary for conversation capsules,
then optionally refines them in a detached background process using a light-tier
agent CLI (agy, codex, or claude) so the Stop hook never blocks.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from agent_comms.capsule.store import CapsuleStore
from agent_comms.config import config_manager
from agent_comms.fleet import routing, runner

logger = logging.getLogger("agent_comms.fleet.titler")

HELPER_ENV = "AGENT_COMMS_HELPER"
TITLER_ORDER = ("agy", "codex", "claude")
MAX_TITLE_LEN = 70
MAX_SUMMARY_LEN = 400
MAX_LLM_SUMMARY_LEN = 600
MAX_PROMPT_CHARS = 6000
LLM_TIMEOUT_SECONDS = 90
LOCK_STALE_SECONDS = 180

_FENCED_BLOCK = re.compile(r"```.*?```", re.S)
_INLINE_CODE = re.compile(r"`([^`]*)`")
_LEADING_GREETING = re.compile(
    r"^(?:hey|hi|hello|yo|hiya|howdy|greetings|good\s+(?:morning|afternoon|evening))"
    r"(?:\s+(?:there|claude|codex|gemini|agy|assistant|team|bot|ai))?[\s,!.:;\-]+",
    re.I,
)
_LEADING_STARTER = re.compile(
    r"^(?:ok(?:ay)?|alright|so|well|um+|uh+|actually|basically|quick\s+question|"
    r"one\s+more\s+thing|btw|by\s+the\s+way)[\s,!.:;\-]+",
    re.I,
)
_LEADING_POLITE_MODAL = re.compile(
    r"^(?:(?:please|pls|plz)\s+)?(?:can|could|would|will)\s+(?:you|we)"
    r"(?:\s+(?:please|pls|plz))?(?:\s+help\s+(?:me|us)(?:\s+to)?)?\s+",
    re.I,
)
_LEADING_REQUEST_WRAPPER = re.compile(
    r"^(?:(?:please|pls|plz)\s+)?(?:help\s+(?:me|us)(?:\s+to)?|"
    r"i(?:'d|\s+would|\s+want|\s+need)(?:\s+like)?(?:\s+you)?\s+to|"
    r"let'?s|go\s+ahead\s+and|please|pls|plz|just)\s+",
    re.I,
)
_TRAILING_FILLER = re.compile(
    r"[\s,.;:!?]*(?:thanks?(?:\s+(?:a\s+lot|so\s+much|in\s+advance|again|everyone))?|"
    r"thank\s+you(?:\s+(?:so\s+much|very\s+much|in\s+advance))?|"
    r"thx|ty|please|pls|plz|appreciate\s+it|cheers)[\s,.;:!?]*$",
    re.I,
)
_TRIVIAL_MSG = re.compile(
    r"^(?:continue|yes|yep|yeah|no|nope|ok|okay|go ahead|proceed|sounds good|"
    r"do it|thanks|thank you|thx|ty|done|next|lgtm|sure|great|nice)[\s.!?]*$",
    re.I,
)
_DANGLING_END = re.compile(
    r"\s+(?:the|a|an|in|on|at|to|for|of|with|and|or|but|so|from|by|as|into|that|this)$",
    re.I,
)
_REFUSAL_OR_JUNK = re.compile(
    r"^(?:sorry|i\s+cannot|i\s+can't|i\s+am\s+unable|as\s+an\s+ai|error:|"
    r"usage\s+limit|rate\s+limit|quota\s+exceeded|not\s+logged\s+in|"
    r"authentication\s+failed|invalid\s+api\s+key|please\s+run\s+/login)\b",
    re.I,
)
_DATE_PREFIX = re.compile(
    r"^(?:\[?\d{4}[-/]\d{1,2}[-/]\d{1,2}\]?[\s:\-–—]+|"
    r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\s+\d{1,2},?\s+\d{4}[\s:\-–—]+)",
    re.I,
)
_PLACEHOLDERS = {"...", "title", "summary", "none", "n/a", "null", "unknown", "untitled"}
_FENCE_JSON = re.compile(r"```(?:json)?\s*(.*?)\s*```", re.S | re.I)


def set_capsule_summary(capsule: Any, summary: str) -> None:
    """Set summary on ContextCapsule if the model defines the field, and always mirror in extra_metadata."""
    fields = getattr(type(capsule), "model_fields", None)
    if isinstance(fields, dict) and "summary" in fields:
        setattr(capsule, "summary", summary)
    meta = getattr(capsule, "extra_metadata", None)
    if isinstance(meta, dict):
        meta["summary"] = summary


def get_capsule_summary(capsule: Any) -> str:
    """Read summary from ContextCapsule field or extra_metadata fallback."""
    if capsule is None:
        return ""
    fields = getattr(type(capsule), "model_fields", None)
    if isinstance(fields, dict) and "summary" in fields:
        val = getattr(capsule, "summary", "") or ""
        if val:
            return str(val)
    meta = getattr(capsule, "extra_metadata", None)
    if isinstance(meta, dict):
        return str(meta.get("summary") or "")
    return ""


def _clean_text(text: str) -> str:
    if not text:
        return ""
    cleaned = _FENCED_BLOCK.sub(" ", text)
    cleaned = _INLINE_CODE.sub(r"\1", cleaned)
    cleaned = re.sub(r"^#{1,6}\s+", "", cleaned, flags=re.M)
    cleaned = re.sub(r"[*_]{1,3}([^*_]+)[*_]{1,3}", r"\1", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    return cleaned


def _strip_filler(text: str) -> str:
    s = _clean_text(text)
    s = s.strip(" \"'`")
    for _ in range(8):
        prev = s
        s = re.sub(r"^[-*•>\s]+", "", s)
        s = _LEADING_GREETING.sub("", s)
        s = _LEADING_STARTER.sub("", s)
        s = _LEADING_POLITE_MODAL.sub("", s)
        s = _LEADING_REQUEST_WRAPPER.sub("", s)
        s = _TRAILING_FILLER.sub("", s)
        s = s.strip(" \"'`")
        if s == prev:
            break
    s = re.sub(r"[\s,;:!?]+$", "", s).rstrip(".")
    return s.strip()


def _truncate_words(text: str, max_len: int, drop_dangling: bool = True) -> str:
    text = re.sub(r"\s+", " ", text).strip()
    if len(text) <= max_len:
        return text
    if max_len <= 1:
        return text[:max_len]
    cut = text[:max_len]
    if " " in cut:
        cut = cut.rsplit(" ", 1)[0]
    cut = cut.rstrip(" ,;:-–—/")
    if drop_dangling:
        for _ in range(3):
            shorter = _DANGLING_END.sub("", cut).rstrip(" ,;:-–—/")
            if not shorter or shorter == cut:
                break
            cut = shorter
    return cut or text[:max_len].rstrip()


def _first_sentence(text: str) -> str:
    m = re.search(r"(.+?[.!?])(?:\s|$)", text)
    return m.group(1).strip() if m else text.strip()


def _ensure_sentence(text: str, max_len: int) -> str:
    cleaned = _clean_text(text)
    if not cleaned:
        return ""
    if len(cleaned) <= max_len:
        out = cleaned
    else:
        sent = _first_sentence(cleaned)
        if 15 <= len(sent) <= max_len:
            out = sent
        else:
            out = _truncate_words(cleaned, max_len - 1, drop_dangling=True)
    out = out.rstrip(" ,;:-–—")
    if out and out[-1] not in ".!?":
        out += "."
    return out


def heuristic_title(folder_name: str, user_messages: List[str], fallback: str = "") -> str:
    """Instant title like 'RobotArm_Dashboard: fix joint mapping in 3D arm view' (<=70 chars)."""
    folder = (folder_name or "").strip()
    candidates = [m for m in (user_messages or []) if isinstance(m, str) and m.strip()]
    if fallback and fallback.strip():
        candidates.append(fallback)

    topic = ""
    for raw in candidates:
        if _TRIVIAL_MSG.match(raw.strip()):
            continue
        # Prefer first meaningful lines before stack traces or huge pastes.
        non_empty = [ln.strip() for ln in _FENCED_BLOCK.sub("\n", raw).splitlines() if ln.strip()]
        snippet = " ".join(non_empty[:3]) if non_empty else raw
        stripped = _strip_filler(snippet)
        if stripped and not _TRIVIAL_MSG.match(stripped):
            topic = stripped
            break

    if not topic:
        topic = _strip_filler(fallback) if fallback else ""
    if not topic:
        topic = "conversation"

    # Keep topic focused on the first sentence if multi-sentence and long.
    prefix = f"{folder}: " if folder else ""
    if folder and topic.lower().startswith(f"{folder.lower()}:"):
        prefix = ""
    budget = MAX_TITLE_LEN - len(prefix)
    if budget < 15 and prefix:
        # Very long folder name: keep prefix concise while preserving topic.
        short_folder = _truncate_words(folder, 24, drop_dangling=False)
        prefix = f"{short_folder}: "
        budget = MAX_TITLE_LEN - len(prefix)

    if len(topic) > budget:
        first_sent = _first_sentence(topic).rstrip(".!?")
        if 12 <= len(first_sent) <= budget:
            topic = first_sent
        else:
            topic = _truncate_words(topic, budget, drop_dangling=True)

    title = f"{prefix}{topic}".strip()
    if len(title) > MAX_TITLE_LEN:
        title = _truncate_words(title, MAX_TITLE_LEN, drop_dangling=True)
    return title


def heuristic_summary(
    first_request: str,
    latest_request: str,
    last_reply: str,
    folder_name: str = "",
) -> str:
    """Instant 2-3 sentence summary from first request, latest request, and start of last reply (<=400 chars)."""
    first_clean = _strip_filler(first_request) if first_request else ""
    latest_clean = _strip_filler(latest_request) if latest_request else ""
    reply_clean = _clean_text(last_reply) if last_reply else ""

    same_request = (
        not latest_clean
        or _TRIVIAL_MSG.match(latest_clean) is not None
        or latest_clean.lower() == first_clean.lower()
        or (first_clean and latest_clean.lower().startswith(first_clean[:40].lower()))
    )

    parts: List[str] = []
    if first_clean and first_clean.lower() != "unknown goal":
        s1 = _ensure_sentence(f"Goal: {first_clean}", 135 if not same_request else 160)
        if s1:
            parts.append(s1)
    if not same_request:
        s2 = _ensure_sentence(f"Latest request: {latest_clean}", 120)
        if s2:
            parts.append(s2)
    if reply_clean:
        reply_budget = 140 if len(parts) >= 2 else (220 if len(parts) == 1 else 360)
        s3 = _ensure_sentence(f"Latest reply: {reply_clean}", reply_budget)
        if s3:
            parts.append(s3)

    if not parts:
        return f"Work session in {folder_name}." if folder_name else "Conversation autosave."

    combined = " ".join(parts)
    if len(combined) > MAX_SUMMARY_LEN:
        combined = _truncate_words(combined, MAX_SUMMARY_LEN - 1, drop_dangling=True).rstrip(".!?") + "."
    return combined


def should_title(turn: int, last_titled_turn: Optional[int]) -> bool:
    """Cadence: 1st save, then turn 3, 8, 18, 28, ... (every 10 turns after 8)."""
    if last_titled_turn is None:
        return True
    try:
        last = int(last_titled_turn)
    except (TypeError, ValueError):
        return True
    if last < 1:
        next_due = 1
    elif last < 3:
        next_due = 3
    elif last < 8:
        next_due = 8
    else:
        next_due = 8 + (((last - 8) // 10) + 1) * 10
    return int(turn) >= next_due


def pick_agent(setting: Optional[str] = None) -> Optional[str]:
    """Selects which local CLI to use for background titling, respecting 'capsule_titler' config."""
    raw = setting if setting is not None else config_manager.get("capsule_titler")
    choice = str(raw if raw is not None else "auto").strip().lower()
    if choice in ("off", "none", "false", "0", "disabled"):
        return None
    if choice in ("", "auto"):
        for agent in TITLER_ORDER:
            if agent in runner.COMMANDS and runner._which(agent) and _logged_in(agent):
                return agent
        return None
    if choice in runner.COMMANDS and runner._which(choice) and _logged_in(choice):
        return choice
    return None


# A CLI started under a HOME it was never set up in (a test's temp home, a service account)
# opens a browser sign-in pop-up on the user's screen, so only use CLIs set up in this HOME.
LOGIN_MARKERS = {
    "agy": (".gemini/antigravity-cli", ".gemini/config"),
    "codex": (".codex/auth.json",),
    "claude": (".claude.json", ".claude/.credentials.json"),
}


def _logged_in(agent: str) -> bool:
    home = Path.home()
    return any((home / marker).exists() for marker in LOGIN_MARKERS.get(agent, ("",)))


def build_titler_command(
    agent: str,
    prompt: str,
    model: Optional[str] = None,
    timeout: int = LLM_TIMEOUT_SECONDS,
) -> List[str]:
    """Builds a non-interactive, read-only/no-tools CLI command using routing.model_args."""
    exe = runner._which(agent) or agent
    m_args = routing.model_args(agent, model)
    if agent == "agy":
        return [exe, *m_args, "--disable-slash-commands", "--print-timeout", f"{timeout}s", "-p", prompt]
    if agent == "codex":
        return [exe, *m_args, "exec", "-s", "read-only", "--skip-git-repo-check", prompt]
    if agent == "claude":
        return [exe, *m_args, "-p", "--tools", "", "--no-session-persistence", prompt]
    ollama_model = model or config_manager.get("ollama_model") or "gpt-oss:120b-cloud"
    cmd = [
        part.format(prompt=prompt, model=ollama_model, timeout=timeout)
        for part in runner.COMMANDS[agent]["auto"]
    ]
    cmd[1:1] = m_args
    cmd[0] = exe
    return cmd


def build_prompt(
    folder_name: str,
    user_messages: List[str],
    last_reply: str,
    max_chars: int = MAX_PROMPT_CHARS,
) -> str:
    """Builds a bounded (~6000 char) prompt asking for JSON {title, summary}."""
    header = (
        "Summarize this coding/work conversation for a searchable session capsule.\n"
        "Do NOT call any tools or inspect files; answer directly from the excerpt below.\n"
        "Respond with ONLY a single valid JSON object containing two string keys: \"title\" and \"summary\".\n"
        "Rules:\n"
        "- title: <= 70 characters, specific and descriptive of WHAT the work is "
        "(include the project/folder name and concrete topic), no dates, no surrounding quotes.\n"
        "- summary: 2-4 concise sentences covering what the work is about, what was done or decided, "
        "and where it stands now.\n"
        "- Output raw JSON only (no markdown fences, no commentary).\n\n"
        f"Project folder: {folder_name or 'unknown'}\n\n"
    )
    budget = max(800, max_chars - len(header) - 80)
    reply_budget = min(2000, int(budget * 0.38))
    user_budget = budget - reply_budget

    clean_users = [m.strip() for m in (user_messages or []) if isinstance(m, str) and m.strip()]
    selected_users: List[str] = []
    if clean_users:
        if len(clean_users) == 1:
            selected_users = [clean_users[0][:user_budget]]
        else:
            # Always keep first user message plus the most recent user messages within budget.
            first_msg = clean_users[0][: min(900, user_budget // 2)]
            remaining = user_budget - len(first_msg) - 12
            recent: List[str] = []
            for msg in reversed(clean_users[1:]):
                snippet = msg[: min(700, max(120, remaining))]
                if len(snippet) + 8 > remaining and recent:
                    break
                recent.append(snippet)
                remaining -= len(snippet) + 8
                if remaining <= 80:
                    break
            recent.reverse()
            selected_users = [first_msg, *recent]

    user_block = "\n---\n".join(f"User: {m}" for m in selected_users) if selected_users else "User: (none)"
    if len(user_block) > user_budget:
        user_block = user_block[:user_budget].rstrip()

    reply_text = (last_reply or "").strip()
    if len(reply_text) > reply_budget:
        reply_text = reply_text[:reply_budget].rstrip()

    prompt = (
        f"{header}"
        f"User messages:\n{user_block}\n\n"
        f"Last assistant reply:\n{reply_text or '(none)'}\n"
    )
    if len(prompt) > max_chars:
        prompt = prompt[:max_chars]
    return prompt


def _sanitize_title(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    title = re.sub(r"\s+", " ", raw).strip()
    title = title.strip("\"'`")
    title = _DATE_PREFIX.sub("", title).strip().strip("\"'`")
    if not title or len(title) < 4 or len(title) > 160:
        return None
    if title.lower() in _PLACEHOLDERS or _REFUSAL_OR_JUNK.match(title):
        return None
    if len(title) > MAX_TITLE_LEN:
        title = _truncate_words(title, MAX_TITLE_LEN, drop_dangling=True)
    return title if len(title) >= 4 else None


def _sanitize_summary(raw: Any) -> Optional[str]:
    if not isinstance(raw, str):
        return None
    summary = re.sub(r"\s+", " ", raw).strip().strip("\"'`")
    if not summary or len(summary) < 10:
        return None
    if summary.lower() in _PLACEHOLDERS or _REFUSAL_OR_JUNK.match(summary):
        return None
    if len(summary) > MAX_LLM_SUMMARY_LEN:
        summary = _truncate_words(summary, MAX_LLM_SUMMARY_LEN - 1, drop_dangling=True).rstrip(".!?") + "."
    return summary


def _extract_pair(obj: Any) -> Optional[Tuple[str, str]]:
    if not isinstance(obj, dict):
        return None
    title = _sanitize_title(obj.get("title"))
    summary = _sanitize_summary(obj.get("summary"))
    if title and summary:
        return title, summary
    return None


def parse_titler_response(raw_output: str) -> Optional[Tuple[str, str]]:
    """Extracts and validates (title, summary) JSON from model output; returns None on junk."""
    if not isinstance(raw_output, str) or not raw_output.strip():
        return None
    text = raw_output.strip()

    # 1. Direct JSON parse.
    try:
        pair = _extract_pair(json.loads(text))
        if pair:
            return pair
    except ValueError:
        pass

    # 2. Markdown fenced JSON blocks (check last valid first in case prompt was echoed).
    fenced_matches = _FENCE_JSON.findall(text)
    for block in reversed(fenced_matches):
        try:
            pair = _extract_pair(json.loads(block.strip()))
            if pair:
                return pair
        except ValueError:
            continue

    # 3. Scan for embedded JSON objects via raw_decode; take the last valid one.
    decoder = json.JSONDecoder()
    candidates: List[Tuple[str, str]] = []
    idx = 0
    while idx < len(text):
        brace = text.find("{", idx)
        if brace == -1:
            break
        try:
            obj, end = decoder.raw_decode(text, brace)
            pair = _extract_pair(obj)
            if pair:
                candidates.append(pair)
            idx = max(end, brace + 1)
        except ValueError:
            idx = brace + 1

    return candidates[-1] if candidates else None


def call_llm_titler(
    folder_name: str,
    user_messages: List[str],
    last_reply: str,
    agent: Optional[str] = None,
    timeout: int = LLM_TIMEOUT_SECONDS,
) -> Optional[Tuple[str, str, str, Optional[str]]]:
    """Invokes the light-tier local CLI in a temp dir with AGENT_COMMS_HELPER=1.
    Returns (title, summary, agent_name, model_name) or None on failure/junk.
    """
    chosen = pick_agent(agent)
    if not chosen:
        return None
    model = routing.model_for(chosen, "light")
    prompt = build_prompt(folder_name, user_messages, last_reply)
    env = {**os.environ, HELPER_ENV: "1"}

    for attempt_model in (model, None) if model else (None,):
        cmd = build_titler_command(chosen, prompt, model=attempt_model, timeout=timeout)
        try:
            with tempfile.TemporaryDirectory(prefix="agent-comms-titler-") as tmpdir:
                proc = subprocess.run(
                    cmd,
                    cwd=tmpdir,
                    env=env,
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    timeout=timeout,
                )
        except (OSError, subprocess.SubprocessError) as e:
            logger.debug("Titler CLI '%s' failed: %s", chosen, e)
            return None

        combined = f"{proc.stdout or ''}\n{proc.stderr or ''}"
        parsed = parse_titler_response(proc.stdout or "")
        if proc.returncode == 0 and parsed:
            return parsed[0], parsed[1], chosen, attempt_model
        if attempt_model and routing.model_rejected(combined):
            continue
        # Even if returncode != 0, if stdout had clean JSON (rare), ignore non-zero as failure.
        return None
    return None


class _CapsuleLock:
    """Non-blocking per-capsule lock file so two titlers cannot race on the same capsule."""

    def __init__(self, path: Path, stale_seconds: int = LOCK_STALE_SECONDS):
        self.path = path
        self.stale_seconds = stale_seconds
        self.acquired = False

    def __enter__(self) -> "_CapsuleLock":
        self.path.parent.mkdir(parents=True, exist_ok=True)
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                try:
                    os.write(fd, f"{os.getpid()}\n".encode("ascii"))
                finally:
                    os.close(fd)
                self.acquired = True
                return self
            except FileExistsError:
                try:
                    age = time.time() - self.path.stat().st_mtime
                except OSError:
                    continue
                if age > self.stale_seconds:
                    self.path.unlink(missing_ok=True)
                    continue
                return self
            except OSError:
                return self
        return self

    def __exit__(self, *exc) -> None:
        if self.acquired:
            self.path.unlink(missing_ok=True)


def run_titler_job(job: Dict[str, Any]) -> bool:
    """Executes one titler update job under a per-capsule lock; updates local capsule + storage."""
    capsule_path = Path(job["capsule_path"])
    capsule_id = str(job.get("capsule_id") or capsule_path.stem)
    store_dir = Path(job.get("store_dir") or capsule_path.parent)
    lock_path = store_dir / f".{capsule_id}.titler.lock"

    if not capsule_path.is_file():
        return False

    with _CapsuleLock(lock_path) as lock:
        if not lock.acquired:
            logger.debug("Titler lock busy for %s; skipping", capsule_id)
            return False
        if not capsule_path.is_file():
            return False

        result = call_llm_titler(
            folder_name=str(job.get("folder_name") or ""),
            user_messages=list(job.get("user_messages") or []),
            last_reply=str(job.get("last_reply") or ""),
            agent=job.get("agent_override"),
            timeout=int(job.get("timeout") or LLM_TIMEOUT_SECONDS),
        )
        if not result:
            return False

        new_title, new_summary, agent_used, model_used = result
        if not capsule_path.is_file():
            return False

        store = CapsuleStore(base_dir=store_dir, storage_url=job.get("storage_url"))
        try:
            capsule = store.load_from_file(capsule_path)
        except Exception as e:
            logger.debug("Could not reload capsule %s: %s", capsule_path, e)
            return False

        capsule.title = new_title
        # A slower titler may finish after the next Stop has saved a newer reply.
        if capsule.executive_summary == (str(job.get("last_reply") or "")[:2000] or "No reply yet."):
            set_capsule_summary(capsule, new_summary)
        prev_turn = int(capsule.extra_metadata.get("llm_titled_turn") or 0)
        job_turn = int(job.get("turn") or 1)
        capsule.extra_metadata.update({
            "title_source": "llm",
            "llm_titled_turn": max(prev_turn, job_turn),
            "llm_titler_agent": agent_used,
            "llm_titler_model": model_used or "default",
        })
        store.save(capsule, push_remote=job.get("push_remote"))
        return True


def spawn_titler(
    capsule_path: Path,
    capsule_id: str,
    task_id: str,
    store_dir: Path,
    storage_url: Optional[str],
    folder_name: str,
    user_messages: List[str],
    last_reply: str,
    turn: int,
    agent_override: Optional[str] = None,
    push_remote: Optional[bool] = None,
) -> Optional[subprocess.Popen]:
    """Launches the titler in a detached background process and returns immediately."""
    if pick_agent(agent_override) is None:
        return None

    jobs_dir = config_manager.config_dir / "titler"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    job_file = jobs_dir / f"job-{capsule_id}-{os.getpid()}-{uuid.uuid4().hex[:6]}.json"

    # Trim inputs before serializing so job files stay small.
    trimmed_users = [m[:1200] for m in (user_messages or [])[-12:] if isinstance(m, str) and m.strip()]
    if user_messages and user_messages[0] and (not trimmed_users or trimmed_users[0] != user_messages[0][:1200]):
        trimmed_users = [user_messages[0][:1200], *trimmed_users]

    job = {
        "capsule_path": str(capsule_path),
        "capsule_id": capsule_id,
        "task_id": task_id,
        "store_dir": str(store_dir),
        "storage_url": storage_url,
        "folder_name": folder_name,
        "user_messages": trimmed_users,
        "last_reply": (last_reply or "")[:3000],
        "turn": int(turn),
        "config_dir": str(config_manager.config_dir),
        "agent_override": agent_override,
        "push_remote": push_remote,
    }
    job_file.write_text(json.dumps(job), encoding="utf-8")

    env = {**os.environ, HELPER_ENV: "1"}
    creationflags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
    )
    return subprocess.Popen(
        [sys.executable, "-m", "agent_comms.fleet.titler", str(job_file)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        env=env,
        start_new_session=True,
        creationflags=creationflags,
    )


def main(argv: Optional[List[str]] = None) -> int:
    args = argv if argv is not None else sys.argv[1:]
    if not args:
        return 1
    job_file = Path(args[0])
    try:
        job = json.loads(job_file.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0
    finally:
        try:
            job_file.unlink(missing_ok=True)
        except OSError:
            pass

    cfg_dir = job.get("config_dir")
    if cfg_dir:
        try:
            config_manager.config_dir = Path(cfg_dir)
            config_manager.load()
        except Exception:
            pass

    try:
        run_titler_job(job)
    except Exception as e:
        logger.debug("Titler job failed: %s", e)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
