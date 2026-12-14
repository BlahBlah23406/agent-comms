"""
Fleet Runner
============
Hands tasks to the agent CLIs installed on this machine (and on SSH hosts),
spreading the work so no single subscription runs out first.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_comms.config import config_manager
from agent_comms.fleet import capacity
from agent_comms.fleet import remote, routing, tick

COMMANDS = {
    "claude": {
        "auto": ["claude", "-p", "--permission-mode", "auto", "{prompt}"],
        "full": ["claude", "-p", "--dangerously-skip-permissions", "{prompt}"],
    },
    "codex": {
        "auto": ["codex", "exec", "-s", "workspace-write", "-c", "sandbox_workspace_write.network_access=true",
                 "--skip-git-repo-check", "{prompt}"],
        "full": ["codex", "exec", "--dangerously-bypass-approvals-and-sandbox", "--skip-git-repo-check", "{prompt}"],
    },
    "gemini": {
        "auto": ["gemini", "--approval-mode", "auto_edit", "-p", "{prompt}"],
        "full": ["gemini", "--yolo", "-p", "{prompt}"],
    },
    "agy": {
        # Older agy stops print mode after 5 minutes unless told otherwise.
        "auto": ["agy", "--mode", "auto", "--print-timeout", "{timeout}s", "-p", "{prompt}"],
        "full": ["agy", "--dangerously-skip-permissions", "--print-timeout", "{timeout}s", "-p", "{prompt}"],
    },
    # Claude Code against Ollama Cloud (see ollama_env). Its 'auto' mode needs a classifier model Ollama
    # doesn't serve, so edits are accepted and the coding tools allowed up front. --allowedTools takes
    # several values, so it must not come right before the prompt.
    "ollama": {
        "auto": ["claude", "-p", "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash",
                 "--permission-mode", "acceptEdits", "{prompt}"],
        "full": ["claude", "-p", "--dangerously-skip-permissions", "{prompt}"],
    },
}
DEFAULT_AGENTS = ["claude", "codex", "agy", "ollama"]
OLLAMA_BASE_URL = "https://ollama.com"
# Claude Code doesn't know Ollama's models and assumes a 1M-token window; compact well before
# the real one (GLM/Kimi are 128k-256k) instead of overflowing mid-task.
OLLAMA_CONTEXT_WINDOW = 128000
OLLAMA_KEY_ENV = "OLLAMA_CLOUD_KEY"
OLLAMA_READY_SECONDS = 300
WINDOW_SECONDS = 5 * 3600
COOLDOWN_SECONDS = 3600
FAILED_SECONDS = 600
BROKEN_SECONDS = 6 * 3600
UNREACHABLE_SECONDS = 300
BUSY_SECONDS = 600
CPU_BUSY_SECONDS = 180  # the machine already waited out short bursts before saying so
BAD_MODEL_SECONDS = 24 * 3600
SSH_FAILED = 255
BUSY_EXIT = remote.BUSY_EXIT
PATH_DIRS = "$HOME/.local/bin:/opt/homebrew/bin:/usr/local/bin"
EXTRA_DIRS = [str(Path.home() / ".local" / "bin"), "/opt/homebrew/bin", "/usr/local/bin"]
MAX_OUTPUT = 20000

# A helper's own usage-limit or time-out message, at the start of a line. Helpers often write *about*
# limits (in code, tests, summaries), so loose matching would throw good work away and retry it.
HELPER_LIMIT = re.compile(
    r"^[\s■⚠>*-]*(?:error:?\s*|\[\w+\]\s*)?(?:You[’']ve hit your \w+ limit|You have reached your usage limit"
    r"|Usage limit reached|Rate limit reached|You[’']ve exceeded your current quota|(?:error|status)[^\n]{0,40}RESOURCE_EXHAUSTED)",
    re.I | re.M,
)
# Ollama Cloud's own limits arrive as API errors in Claude Code's output (402: out of credits, 429: rate limited).
OLLAMA_LIMIT = re.compile(
    r"^[\s■⚠>*⎿-]*(?:API Error|error|status)\b[^\n]{0,60}?(?:\b40[29]\b|Payment Required|Too Many Requests"
    r"|usage credits|rate limit)",
    re.I | re.M,
)
TIMED_OUT = re.compile(r"^\[agy\] print timeout after", re.M)
# An Ollama model whose reasoning leaks into the reply has usually made up its tool calls too
# (seen live: glm-5.3-flash wrote a fake `git show` transcript instead of reading the file).
LEAKED_THINKING = re.compile(r"</think>")

# The agent started but can't work at all on that machine (exit code is often still 0).
BROKEN_PATTERNS = {
    "sandbox": re.compile(r"^bwrap: |Failed to create unified exec process", re.M),
    # Codex sometimes only reports these in its own words, and it echoes the task, so they count
    # only when the CLI also failed.
    "sandbox_prose": re.compile(r"bwrap: setting up uid map|local command runner timed out before starting a process"),
    # Anchor generic login errors so a helper's summary about authentication doesn't match.
    "oauth_refresh": re.compile(
        r"^(?:error:[ \t]*)?(?:Failed to authenticate|OAuth session expired)\b",
        re.I | re.M,
    ),
    "login": re.compile(
        r"^(?:error:[ \t]*)?(?:Waiting for authentication \(timeout|Please run /login"
        r"|Not logged in|Invalid API key|authentication (?:failed or )?timed out)\b"
        r"|^[ \t]*:[ \t]*auth timed out[ \t\r]*$"
        r"|\b(?:You are not logged into Antigravity|Print mode: auth timed out)\b",
        re.I | re.M,
    ),
}

FOLDER_TOKEN = "@@AGENT_COMMS_FOLDER@@"
# Remote helpers may share that machine's installed dependencies (linked in), and that machine may be
# running the project, so they must not install anything into it.
REMOTE_NOTE = (
    "\n\nYou are on another machine, in a throwaway copy of the project. Installed dependencies (node_modules, "
    ".venv) may be linked from that machine's own copy, so never run a package installer (npm/pnpm/yarn install, "
    "pip install, etc.); if the task needs a new or upgraded dependency, edit the manifest/lockfile only and say so. "
    "Build outputs and .env files are not here, and the project's machine's localhost services aren't reachable."
)
HELPER_ENV = "AGENT_COMMS_HELPER"
WORKER_PREFIX = (
    "You are a helper agent. Your project folder is {folder} (the current folder). Read and edit files only "
    "inside it, even if you know another copy of this project elsewhere. Do only the task below yourself, then stop; "
    "do not hand it to other agents (ignore instructions about run_on_agents). "
    "Other helpers may be editing other files at the same time, so only touch what this task needs. "
    "End with a short summary of what you changed.\n\nTask: {prompt}"
)


def detect_caller(client_name: str = "") -> Optional[str]:
    """Which provider is asking for help, so its own subscription is used last."""
    name = client_name.lower()
    for agent, hints in (("claude", ("claude",)), ("codex", ("codex",)), ("agy", ("antigravity", "agy", "jetski"))):
        if any(h in name for h in hints):
            return agent
    if os.environ.get("CLAUDECODE"):
        return "claude"
    if any(k.startswith("CODEX_") for k in os.environ):
        return "codex"
    if os.environ.get("ANTIGRAVITY_CONVERSATION_ID"):
        return "agy"
    return _caller_from_parents()


def _caller_from_parents() -> Optional[str]:
    """Walks up the process tree; MCP clients don't always say who they are."""
    if platform.system() == "Windows":
        return None
    pid = os.getppid()
    for _ in range(8):
        try:
            out = subprocess.run(["ps", "-o", "ppid=,comm=", "-p", str(pid)],
                                 capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return None
        if not out:
            return None
        ppid, _, comm = out.partition(" ")
        name = os.path.basename(comm.strip()).lower()
        for agent in ("claude", "codex", "agy"):
            if name == agent:
                return agent
        if not ppid.strip().isdigit() or int(ppid) <= 1:
            return None
        pid = int(ppid)
    return None


def _which(name: str) -> Optional[str]:
    """Finds a CLI even when the app that started us passed a short PATH."""
    return shutil.which(name) or shutil.which(name, path=os.pathsep.join(EXTRA_DIRS))


def _ssh_env() -> Dict[str, str]:
    """Codex starts MCP servers without SSH_AUTH_SOCK, so a key with a passphrase can't be used.
    On macOS the login agent's socket can be read back from launchd."""
    env = dict(os.environ)
    if not env.get("SSH_AUTH_SOCK") and platform.system() == "Darwin":
        try:
            sock = subprocess.run(["launchctl", "getenv", "SSH_AUTH_SOCK"],
                                  capture_output=True, text=True, timeout=5).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            sock = ""
        if sock:
            env["SSH_AUTH_SOCK"] = sock
    return env


def _data_dir() -> Path:
    path = config_manager.config_dir / "jobs"
    path.mkdir(parents=True, exist_ok=True)
    return path


def _usage_file() -> Path:
    return config_manager.config_dir / "fleet_usage.json"


def load_usage() -> Dict[str, Any]:
    try:
        return json.loads(_usage_file().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {"runs": {}, "cooldown": {}}


def _write_atomic(path: Path, text: str):
    """Several helper jobs write at once; a reader must never see half a file."""
    tmp = path.with_name(f".{path.name}.{os.getpid()}.{uuid.uuid4().hex[:6]}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


class _Lock:
    """A lock file shared by every process that changes the usage file."""

    def __init__(self, path: Path):
        self.path = path

    def __enter__(self):
        end = time.time() + 10
        while True:
            try:
                os.close(os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return self
            except FileExistsError:
                try:
                    if time.time() - self.path.stat().st_mtime > 30:
                        self.path.unlink(missing_ok=True)
                        continue
                except OSError:
                    continue
                if time.time() > end:
                    return self
                time.sleep(0.05)

    def __exit__(self, *exc):
        self.path.unlink(missing_ok=True)


def save_usage(usage: Dict[str, Any]):
    _write_atomic(_usage_file(), json.dumps(usage, indent=2))


def _change_usage(change):
    with _Lock(_usage_file().with_suffix(".lock")):
        usage = load_usage()
        usage.setdefault("runs", {})
        usage.setdefault("cooldown", {})
        change(usage)
        save_usage(usage)


def _record_run(slot: str):
    def change(usage):
        now = time.time()
        runs = [t for t in usage["runs"].get(slot, []) if now - t < WINDOW_SECONDS]
        usage["runs"][slot] = runs + [now]
    _change_usage(change)


def _record_minutes(slot: str, seconds: float, tier: Optional[str] = None):
    """How long an attempt actually worked: a 10-second probe and a 20-minute feature are not the same load."""
    def change(usage):
        now = time.time()
        done = [e for e in usage.setdefault("minutes", {}).get(slot, []) if now - e[0] < WINDOW_SECONDS]
        cap = int(config_manager.get("fleet_timeout") or 1800)
        usage["minutes"][slot] = done + [[now, round(min(max(seconds, 0), cap) / 60, 2), routing.cost(tier)]]
    _change_usage(change)


def _cool_down(slot: str, seconds: int = COOLDOWN_SECONDS, reason: Optional[str] = None):
    def change(usage):
        until = time.time() + seconds
        if until < usage["cooldown"].get(slot, 0):
            return
        usage["cooldown"][slot] = until
        if reason:
            usage.setdefault("reason", {})[slot] = reason
        else:
            usage.get("reason", {}).pop(slot, None)
    _change_usage(change)


def _reject_model(slot: str, model: str):
    """Remember that a machine's CLI doesn't know a model (an older CLI), so later jobs skip it."""
    def change(usage):
        usage.setdefault("bad_models", {}).setdefault(slot, {})[model] = time.time()
    _change_usage(change)


def _rejected_models(slot: str) -> set:
    now = time.time()
    return {m for m, t in load_usage().get("bad_models", {}).get(slot, {}).items() if now - t < BAD_MODEL_SECONDS}


AUTH_RETRY_SECONDS = 10
UNREACHABLE_COOLDOWNS = (UNREACHABLE_SECONDS, 20 * 60, 60 * 60)
UNREACHABLE_RESET_SECONDS = 2 * 3600
UNREACHABLE_REASON = "its machine did not answer over SSH (asleep or offline?)"


def usage_limited(output: str, slot: str = "") -> bool:
    """Whether the end of a helper's output is its provider saying the quota ran out."""
    tail = output[-1500:]
    return bool(HELPER_LIMIT.search(tail)) or (slot.partition("@")[0] == "ollama" and bool(OLLAMA_LIMIT.search(tail)))


def broken_reason(output: str, slot: str = "", failed: bool = True) -> Optional[str]:
    if BROKEN_PATTERNS["sandbox"].search(output) or (failed and BROKEN_PATTERNS["sandbox_prose"].search(output)):
        return (
            "its sandbox can't start there (add the agent to full_agents for that host, "
            "or fleet_full_agents for this machine, to run it without the sandbox)"
        )
    if BROKEN_PATTERNS["oauth_refresh"].search(output) or BROKEN_PATTERNS["login"].search(output):
        if slot.partition("@")[0] == "ollama":
            return f"Ollama Cloud refused its key there (check {ollama_key_env()})"
        if "@" in slot:
            return "it isn't logged in for SSH there (ssh in once and run that CLI to log in)"
        return "it isn't logged in on this machine (run that CLI once in a terminal to log in)"
    return None


def _rest_unreachable_host(host: str, slots: List[str]):
    def change(usage):
        now = time.time()
        unreachable = usage.setdefault("unreachable", {})
        count, last_time = unreachable.get(host, (0, now))
        if now - last_time > UNREACHABLE_RESET_SECONDS:
            count = 0
        count += 1
        unreachable[host] = [count, now]
        until = now + UNREACHABLE_COOLDOWNS[min(count, len(UNREACHABLE_COOLDOWNS)) - 1]
        for slot in slots:
            if until >= usage["cooldown"].get(slot, 0):
                usage["cooldown"][slot] = until
                usage.setdefault("reason", {})[slot] = UNREACHABLE_REASON
    _change_usage(change)


def _reset_unreachable_host(host: str):
    def change(usage):
        usage.get("unreachable", {}).pop(host, None)
    _change_usage(change)


def available_slots() -> List[str]:
    """Every agent we can use, written as 'agent' or 'agent@host'."""
    names = config_manager.get("fleet_agents") or DEFAULT_AGENTS
    slots = [n for n in names if n in COMMANDS and _which(COMMANDS[n]["auto"][0])
             and (n != "ollama" or ollama_key_present())]
    for host in config_manager.get("fleet_hosts") or []:
        slots += [f"{a}@{host['name']}" for a in host.get("agents", []) if a in COMMANDS]
    return slots


def status() -> List[Dict[str, Any]]:
    usage = load_usage()
    weights = machine_weights()
    now = time.time()
    rows = []
    for slot in available_slots():
        runs = [t for t in usage["runs"].get(slot, []) if now - t < WINDOW_SECONDS]
        entries = [e for e in usage.get("minutes", {}).get(slot, []) if now - e[0] < WINDOW_SECONDS]
        minutes = sum(e[1] for e in entries)
        load = sum(e[1] * (e[2] if len(e) > 2 else 1.0) for e in entries)
        cool = usage["cooldown"].get(slot, 0)
        row = {
            "agent": slot,
            "runs_last_5h": len(runs),
            "minutes_last_5h": round(minutes, 1),
            "load_last_5h": round(load, 1),
            "resting_until": time.strftime("%H:%M", time.localtime(cool)) if cool > now else None,
        }
        if cool > now and usage.get("reason", {}).get(slot):
            row["why"] = usage["reason"][slot]
        weight = weights.get(slot.partition("@")[2], 1.0)
        if weight != 1.0:
            row["weight"] = weight
        rows.append(row)
    return rows


def machine_weights() -> Dict[str, float]:
    """Usage weights keyed by host name, with an empty name for this machine."""
    local = config_manager.get("fleet_local_weight")
    remote = config_manager.get("fleet_remote_weight")
    weights = {"": float(local if local is not None else 1.0)}
    for host in config_manager.get("fleet_hosts") or []:
        weights[host["name"]] = float(host.get("weight", remote if remote is not None else 0.7))
    return weights


def _job_model(job: Dict[str, Any], slot: str) -> Optional[str]:
    provider, _, host = slot.partition("@")
    override = job.get("model_override") if job.get("model_provider", provider) == provider else None
    return routing.model_for(provider, job["tier"], host, override)


def ollama_key_env() -> str:
    """Name of the variable holding the Ollama Cloud key; only the name ever leaves a machine."""
    name = str(config_manager.get("ollama_key_env") or OLLAMA_KEY_ENV)
    return name if re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name) else OLLAMA_KEY_ENV


def ollama_key_present() -> bool:
    return bool(remote.env_value(ollama_key_env()))


def ollama_env(model: str) -> Dict[str, str]:
    """Settings that point Claude Code at Ollama Cloud, without the key (see job_env).
    Every model alias maps to `model` so Claude Code never asks Ollama for a Claude model."""
    env = {
        "ANTHROPIC_BASE_URL": str(config_manager.get("ollama_base_url") or OLLAMA_BASE_URL),
        "ANTHROPIC_API_KEY": "",
        "ANTHROPIC_MODEL": model,
        "CLAUDE_CODE_SUBAGENT_MODEL": model,
        "CLAUDE_CODE_AUTO_COMPACT_WINDOW": str(int(config_manager.get("ollama_context_window") or OLLAMA_CONTEXT_WINDOW)),
    }
    for alias in ("OPUS", "SONNET", "HAIKU"):
        env[f"ANTHROPIC_DEFAULT_{alias}_MODEL"] = model
    return env


def _helper_env(slot: str, model: Optional[str] = None) -> Dict[str, str]:
    env = {**os.environ, HELPER_ENV: "1", **job_env(slot, model)}
    if env.get("ANTHROPIC_BASE_URL") and slot.partition("@")[0] == "ollama":
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)  # never send the user's Claude login to Ollama Cloud
    return env


def job_env(slot: str, model: Optional[str] = None) -> Dict[str, str]:
    """Extra environment for a job run on this machine. The Ollama key is read here, at run time."""
    agent, _, host = slot.partition("@")
    if agent != "ollama":
        return {}
    model = routing.model_for("ollama", routing.DEFAULT_TIER, host, model)
    key = remote.env_value(ollama_key_env())
    if not key:
        raise RuntimeError(f"{ollama_key_env()} is not set on this machine, so the ollama helper can't run here.")
    return {**ollama_env(model), "ANTHROPIC_AUTH_TOKEN": key}


_OLLAMA_READY: Dict[str, tuple] = {}


def _ollama_ready(slot: str, tier: str = routing.DEFAULT_TIER, override: Optional[str] = None) -> bool:
    """An ollama slot needs Claude Code and the Ollama Cloud key on the machine that runs it. A machine
    without them (or one that doesn't answer) is skipped quietly; answers are kept for a few minutes."""
    host = slot.partition("@")[2]
    model = override or routing.model_for("ollama", tier, host)
    if not isinstance(model, str) or not model:
        return False
    if not host:
        return bool(_which("claude")) and ollama_key_present()
    cached = _OLLAMA_READY.get(host)
    if cached and time.time() - cached[0] < OLLAMA_READY_SECONDS:
        return cached[1]
    try:
        target = _host(host)
    except ValueError:
        return False
    if not target.get("ssh"):
        return False
    name = ollama_key_env()
    # Prints only a word, never the key.
    if target.get("shell") == "powershell":
        command = (f"if ((Get-Command claude -ErrorAction SilentlyContinue) -and ($env:{name} -or "
                   f"[Environment]::GetEnvironmentVariable('{name}','User'))) {{ 'OLLAMA-READY' }} else {{ 'OLLAMA-MISSING' }}")
    else:
        script = (f'export PATH="$PATH:{PATH_DIRS}"; command -v claude >/dev/null 2>&1 && [ -n "${{{name}:-}}" ] '
                  f'&& echo OLLAMA-READY || echo OLLAMA-MISSING')
        command = f'exec "${{SHELL:-sh}}" -lc {shlex.quote(script)}'
    argv = ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=3", "-o", "LogLevel=ERROR", target["ssh"], command]
    try:
        result = subprocess.run(argv, capture_output=True, text=True, errors="replace", timeout=8, env=_ssh_env())
    except (OSError, subprocess.SubprocessError):
        return False
    ready = result.returncode == 0 and "OLLAMA-READY" in (result.stdout or "")
    if result.returncode != SSH_FAILED:
        _OLLAMA_READY[host] = (time.time(), ready)
    return ready


def pick(exclude: Optional[List[str]] = None, avoid: Optional[set] = None,
         batch: Optional[Dict[str, int]] = None, tier: Optional[str] = None,
         ollama_model: Optional[str] = None) -> Optional[str]:
    """Least-used free slot. Providers in `avoid` (the caller's own) go last; within a batch,
    providers take turns (`batch` counts what each already got)."""
    def weight(r):
        return r.get("weight", 1.0)

    all_rows = status()
    rows = [r for r in all_rows if not r["resting_until"] and r["agent"] not in (exclude or []) and weight(r) > 0]
    full = _full_hosts()
    rows = [r for r in rows if r["agent"].partition("@")[2] not in full]
    if any("@" not in r["agent"] for r in rows) and capacity.check()["busy"]:
        rows = [r for r in rows if "@" in r["agent"]]
    rows = [r for r in rows if r["agent"].partition("@")[0] != "ollama"
            or _ollama_ready(r["agent"], tier or routing.DEFAULT_TIER, ollama_model)]
    if not rows:
        return None
    avoid = avoid or set()
    # One subscription covers a provider on every machine, so spread by provider first, weighted by
    # minutes actually worked (a stand-in for tokens). Each start adds half a minute so a batch spreads
    # out before any of it finishes.
    def load(r):
        return r.get("load_last_5h", r.get("minutes_last_5h", 0)) + 0.5 * r["runs_last_5h"]
    by_provider: Dict[str, float] = {}
    for r in all_rows:
        provider = r["agent"].partition("@")[0]
        by_provider[provider] = by_provider.get(provider, 0) + load(r)

    quotas = routing.quota_percentages()
    stop_at = tick._to_float(config_manager.get("stop_at_percent"))
    if stop_at is None:
        stop_at = tick.STOP_AT_PERCENT
    below_limit = [r for r in rows if quotas.get(r["agent"].partition("@")[0], -1) < stop_at]
    rows = below_limit or rows

    def rank(r):
        provider = r["agent"].partition("@")[0]
        remaining = max(0.01, 1 - quotas.get(provider, 0) / 100)
        score = (1 + by_provider[provider]) / remaining + routing.fit_penalty(provider, tier)
        return (provider in avoid, (batch or {}).get(provider, 0) / remaining, score, (load(r) + 1) / weight(r))
    return min(rows, key=rank)["agent"]


def _full_hosts() -> set:
    """Machines that already have as many of our jobs as they should take at once (`max_jobs`, default 2)."""
    counts: Dict[str, int] = {}
    for path in _data_dir().glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        host = job.get("agent", "").partition("@")[2]
        if host and job.get("status") in ("queued", "running") and (job.get("status") == "queued" or _alive(job.get("pid"))):
            counts[host] = counts.get(host, 0) + 1
    limits = {h["name"]: int(h.get("max_jobs", 2)) for h in config_manager.get("fleet_hosts") or []}
    return {h for h, n in counts.items() if n >= limits.get(h, 2)}


def _host(name: str) -> Dict[str, Any]:
    for host in config_manager.get("fleet_hosts") or []:
        if host["name"] == name:
            return host
    raise ValueError(f"Unknown host '{name}'. Add it with: agent-comms fleet add-host")


def _quote_ps(arg: str) -> str:
    return "'" + arg.replace("'", "''") + "'"


def _same_folder(cwd: str) -> str:
    try:
        return "~/" + Path(cwd).resolve().relative_to(Path.home().resolve()).as_posix()
    except ValueError:
        return "~"


def build_command(slot: str, prompt: str, cwd: str, capsule_id: Optional[str] = None, snapshot: bool = False, model: Optional[str] = None, job_id: Optional[str] = None) -> List[str]:
    agent, _, host_name = slot.partition("@")
    host = _host(host_name) if host_name else {}
    full = (
        config_manager.get("fleet_permissions") == "full"
        or agent in (config_manager.get("fleet_full_agents") or [])
        or agent in host.get("full_agents", [])
    )
    mode = "full" if full else "auto"
    if agent in ("claude", "ollama"):
        model = routing.model_for(agent, routing.DEFAULT_TIER, host_name, model)
        if not model:
            raise ValueError("Configure an Ollama model before building its command.")
    timeout = int(config_manager.get("fleet_timeout") or 1800)
    cmd = [part.format(prompt=prompt, model=model, timeout=timeout) for part in COMMANDS[agent][mode]]
    cmd[1:1] = routing.model_args(agent, model)
    if not host_name:
        return [_which(cmd[0]) or cmd[0], *cmd[1:]]
    spec_dict = {
        "cmd": cmd,
        "folder": host.get("dir") or _same_folder(cwd),
        "capsule": capsule_id,
        "snapshot": snapshot,
        "timeout": int(config_manager.get("fleet_timeout") or 1800),
    }
    if job_id:
        spec_dict["job_id"] = job_id
    if agent == "ollama":
        # The remote machine reads its own key; only the variable's name is sent.
        spec_dict["env"] = ollama_env(model)
        spec_dict["env_from"] = {"ANTHROPIC_AUTH_TOKEN": ollama_key_env()}
    spec = remote.encode(spec_dict)
    if host.get("shell") == "powershell":
        # PowerShell turns a native exit code into 1 unless it is passed on.
        remote_cmd = f"agent-comms remote-run {spec}; exit $LASTEXITCODE"
    else:
        script = f'export PATH="$PATH:{PATH_DIRS}"; agent-comms remote-run {spec}'
        remote_cmd = f'exec "${{SHELL:-sh}}" -lc {shlex.quote(script)}'
    return ["ssh", *([] if snapshot else ["-n"]), "-o", "BatchMode=yes", "-o", "ConnectTimeout=15",
            "-o", "LogLevel=ERROR", host["ssh"], remote_cmd]


def submit(
    prompts: List[Any],
    cwd: Optional[str] = None,
    agent: Optional[str] = None,
    caller: Optional[str] = None,
    avoid: Optional[set] = None,
) -> List[Dict[str, Any]]:
    """Starts one background job per prompt, each on a different provider when possible."""
    if os.environ.get(HELPER_ENV):
        raise RuntimeError("This is already a helper job; do the task yourself instead of handing it on.")
    cwd = str(Path(cwd or Path.cwd()).resolve())
    jobs = []
    used = set(avoid or ())
    if caller:
        used.add(caller)
    batch: Dict[str, int] = {}
    note = None
    if agent and caller and agent.partition("@")[0] == caller:
        other = pick(avoid=used)
        if other and other.partition("@")[0] != caller:
            # Asking for your own provider would spend the subscription we are trying to spare.
            note = f"'{agent}' is your own provider, so other providers go first; it is still used if they fail."
            agent = None
    for item in prompts:
        task = item if isinstance(item, dict) else {"task": item}
        prompt = task["task"]
        tier = routing.tier_of(task.get("tier"), prompt)
        override = task.get("model")
        slot = agent
        if slot and slot.partition("@")[0] == "ollama" and not _ollama_ready(slot, tier, override):
            slot = None
            override = None
        if not slot:
            slot = pick(avoid=used, batch=batch, tier=tier, ollama_model=override)
        if not slot:
            raise RuntimeError("No agent CLIs are available right now (none installed, or all resting).")
        job = {
            "id": uuid.uuid4().hex[:8],
            "prompt": prompt,
            "tier": tier,
            "model_override": override,
            "model_provider": slot.partition("@")[0],
            "agent": slot,
            "cwd": cwd,
            "status": "queued",
            "tried": [],
            "created": time.time(),
            "caller": caller,
            "attempts": [],
        }
        if task.get("retry_of"):
            job["retry_of"] = task["retry_of"]
        if note:
            job["note"] = note
        batch[slot.partition("@")[0]] = batch.get(slot.partition("@")[0], 0) + 1
        _record_run(slot)
        write_job(job)
        subprocess.Popen(
            [sys.executable, "-m", "agent_comms.cli", "jobs", "--work", job["id"]],
            cwd=cwd,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            start_new_session=True,
            creationflags=getattr(subprocess, "DETACHED_PROCESS", 0) | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
        )
        jobs.append(job)
    return jobs


def _next_tier(tier: str) -> str:
    index = routing.TIERS.index(tier)
    return routing.TIERS[min(index + 1, len(routing.TIERS) - 1)]


def retry(job_id: str, feedback: str = "", tier: Optional[str] = None) -> Dict[str, Any]:
    old = read_job(job_id)
    if not old:
        raise ValueError(f"No job '{job_id}'.")
    prompt = old["prompt"]
    if tier not in routing.TIERS:
        tier = _next_tier(routing.tier_of(old.get("tier"), prompt))
    prompt += (f"\n\nA previous attempt at this task was not good enough. Reviewer feedback: {feedback}"
               f"\nEnd of its output:\n{(old.get('output') or '')[-1500:]}")
    return submit([{"task": prompt, "tier": tier, "retry_of": job_id}], cwd=old["cwd"],
                  caller=old.get("caller"), avoid={old["agent"].partition("@")[0]})[0]


def mcp_retry(arguments: Dict[str, Any]) -> str:
    job = retry(arguments["job_id"], arguments.get("feedback", ""), arguments.get("tier"))
    return json.dumps({"job_id": job["id"], "agent": job["agent"], "tier": job["tier"],
                       "model": _job_model(job, job["agent"]),
                       "next": "Call check_jobs to review the result."})


def write_job(job: Dict[str, Any]):
    # A worker that is still finishing must not undo a cancel.
    if job.get("status") != "cancelled" and _cancelled(job["id"]):
        return
    _write_atomic(_data_dir() / f"{job['id']}.json", json.dumps(job, indent=2))


def _alive(pid: Optional[int]) -> bool:
    if not pid:
        return False
    if platform.system() == "Windows":
        try:
            out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return True
        return str(pid) in out
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except OSError:
        return True
    return True


def _check_stale(job: Dict[str, Any]) -> Dict[str, Any]:
    """A job whose worker died (reboot, crash, killed) would otherwise say 'running' forever."""
    if job.get("status") == "queued" and time.time() - job.get("created", 0) > 120:
        dead = True
    elif job.get("status") == "running" and job.get("pid"):
        dead = not _alive(job["pid"])
    elif job.get("status") == "running":
        dead = time.time() - job.get("started", job.get("created", 0)) > int(config_manager.get("fleet_timeout") or 1800) + 300
    else:
        dead = False
    if dead:
        job.update(status="failed", exit_code=-1, finished=time.time(),
                   output=(job.get("output") or "") + "\n(the helper process stopped before finishing; run the task again)")
        write_job(job)
    return job


def read_job(job_id: str) -> Optional[Dict[str, Any]]:
    path = _data_dir() / f"{job_id}.json"
    return _check_stale(json.loads(path.read_text(encoding="utf-8"))) if path.exists() else None


def running_local_jobs() -> int:
    """Helper jobs this machine is running itself (not ones it handed to other machines)."""
    count = 0
    for path in _data_dir().glob("*.json"):
        try:
            job = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if job.get("status") == "running" and "@" not in job.get("agent", "") and _alive(job.get("pid")):
            count += 1
    return count


def running_incoming_jobs() -> int:
    """Jobs other machines sent here; remote-run leaves an incoming-<pid> marker while it works."""
    count = 0
    for marker in _data_dir().glob("incoming-*.pid"):
        try:
            pid = int(marker.stem.partition("-")[2])
        except ValueError:
            continue
        if _alive(pid):
            count += 1
        else:
            marker.unlink(missing_ok=True)
    return count


def list_jobs(limit: int = 20) -> List[Dict[str, Any]]:
    paths = sorted(_data_dir().glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
    return [_check_stale(json.loads(p.read_text(encoding="utf-8"))) for p in paths[:limit]]


def _share_state(job: Dict[str, Any]) -> Optional[str]:
    """Uploads the project's current state so a helper on another machine starts from it."""
    from agent_comms.capsule.packager import CapsulePackager
    from agent_comms.capsule.store import CapsuleStore

    packager = CapsulePackager(workspace_path=Path(job["cwd"]))
    if not packager.git.is_git_repo():
        return None
    capsule = packager.package(
        task_id=f"job-{job['id']}",
        title=f"Helper job {job['id']}",
        executive_summary="Project state for a helper job.",
        goal=job["prompt"][:500],
        agent_name="agent-comms-fleet",
    )
    store = CapsuleStore()
    store.save(capsule, push_remote=False)
    store.push_to_storage(capsule)
    return capsule.capsule_id


PATCH_LIMIT_MB = 20


def _take_patch(job: Dict[str, Any], output: str, apply: bool = True) -> str:
    """Pulls the helper's patch out of the output and applies it to the local project."""
    if remote.PATCH_START not in output:
        return output
    before, _, rest = output.partition(remote.PATCH_START)
    patch, _, after = rest.partition(remote.PATCH_END)
    patch = patch.lstrip("\n")
    patch_file = _data_dir() / f"{job['id']}.patch"
    # newline="" keeps the patch byte-exact; Windows text mode would turn every \n into \r\n.
    patch_file.write_text(patch, encoding="utf-8", newline="")

    size_mb = len(patch.encode("utf-8")) / (1024 * 1024)
    if size_mb > PATCH_LIMIT_MB:
        n_mb = f"{size_mb:.1f}".rstrip("0").rstrip(".") or "0"
        note = f"(the helper's patch is {n_mb} MB, which usually means build output that isn't in .gitignore was included; not applied, saved at {patch_file})"
        return f"{before.rstrip()}\n{after.strip()}\n{note}".strip()

    if not apply:
        return f"{before.rstrip()}\n{after.strip()}\n(this attempt failed, so its changes were not applied; patch saved at {patch_file})".strip()

    res = subprocess.run(["git", "apply", "--whitespace=nowarn", str(patch_file)], cwd=job["cwd"], capture_output=True, text=True)
    if res.returncode != 0:
        res = subprocess.run(["git", "apply", "--3way", "--whitespace=nowarn", str(patch_file)], cwd=job["cwd"], capture_output=True, text=True)
    if res.returncode != 0:
        res = subprocess.run(["git", "apply", "--ignore-whitespace", "--whitespace=nowarn", str(patch_file)], cwd=job["cwd"], capture_output=True, text=True)

    if res.returncode == 0:
        note = "(file changes from the helper were applied to this project)"
        import fnmatch
        manifest_patterns = (
            "package.json", "package-lock.json", "pnpm-lock.yaml", "yarn.lock", "bun.lockb",
            "requirements*.txt", "pyproject.toml", "poetry.lock", "uv.lock",
            "Cargo.toml", "Cargo.lock", "go.mod", "go.sum", "Gemfile", "Gemfile.lock",
        )
        diff_re = re.compile(r'^diff --git (?:a/|"a/)(.+?)(?:"|\b)\s+(?:b/|"b/)(.+?)(?:"|$)')
        touched: List[str] = []
        for line in patch.splitlines():
            m = diff_re.match(line)
            if m:
                for cand in (m.group(2), m.group(1)):
                    fname = Path(cand).name
                    if any(fnmatch.fnmatch(fname, pat) for pat in manifest_patterns):
                        if cand not in touched:
                            touched.append(cand)
                        break
        if touched:
            note += f"\n(the helper changed dependencies ({', '.join(touched)}); install them on this machine, e.g. npm install, before building or running)"
    else:
        note = f"(could not apply the helper's changes automatically; patch saved at {patch_file}: {res.stderr.strip()[:300]})"
    return f"{before.rstrip()}\n{after.strip()}\n{note}".strip()


def work(job_id: str):
    """Runs a job, moving to another agent if one hits its usage limit or fails to start."""
    job = read_job(job_id)
    timeout = int(config_manager.get("fleet_timeout") or 1800)
    template = WORKER_PREFIX.format(folder=FOLDER_TOKEN, prompt=job["prompt"])
    slot = job["agent"]

    job.setdefault("attempts", [])
    job.setdefault("tier", routing.tier_of(None, job["prompt"]))
    job.setdefault("model_provider", slot.partition("@")[0])
    default_retry = False
    while slot and (slot not in job["tried"] or default_retry) and not _cancelled(job_id):
        provider = slot.partition("@")[0]
        model = None if default_retry else _job_model(job, slot)
        rejected_models = _rejected_models(slot)
        if provider == "claude" and (not model or model in rejected_models):
            aliases = routing.DEFAULT_MODELS["claude"]
            model = next((alias for alias in (aliases[job["tier"]], *aliases.values())
                          if alias not in rejected_models), None)
        elif provider != "ollama" and model in rejected_models:
            model = None
        if ((provider == "claude" and model is None)
                or (provider == "ollama" and not _ollama_ready(slot, job["tier"], model))):
            if slot not in job["tried"]:
                job["tried"].append(slot)
            default_retry = False
            slot = pick(exclude=job["tried"], avoid={job.get("caller")}, tier=job["tier"],
                        ollama_model=job.get("model_override") if job["model_provider"] == "ollama" else None)
            if slot:
                _record_run(slot)
            continue
        job["model"] = model
        job.update(agent=slot, status="running", started=time.time(), pid=os.getpid())
        # A remote machine fills in its own throwaway folder.
        prompt = template + REMOTE_NOTE if "@" in slot else template.replace(FOLDER_TOKEN, job["cwd"])
        if slot not in job["tried"]:
            job["tried"].append(slot)
        write_job(job)
        capsule_id = None
        snap = None
        if "@" in slot:
            if not job.get("capsule_failed"):
                try:
                    capsule_id = job.get("capsule_id") or _share_state(job)
                    job["capsule_id"] = capsule_id
                except Exception as e:
                    job["capsule_failed"] = str(e)
            snap = remote.snapshot(Path(job["cwd"]))
        try:
            with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out:
                try:
                    argv = build_command(slot, prompt, job["cwd"], capsule_id, snapshot=bool(snap), model=model, job_id=job["id"])
                except TypeError:  # a build_command replacement that predates job_id
                    argv = build_command(slot, prompt, job["cwd"], capsule_id, snapshot=bool(snap), model=model)
                env = _ssh_env() if "@" in slot else _helper_env(slot, model)
                code = subprocess.run(
                    argv,
                    cwd=job["cwd"],
                    stdout=out,
                    stderr=subprocess.STDOUT,
                    timeout=timeout,
                    input=snap,
                    stdin=None if snap else subprocess.DEVNULL,
                    text=bool(snap) or None,
                    env=env,
                ).returncode
                out.seek(0)
                output = out.read().strip()
        except subprocess.TimeoutExpired:
            output, code = f"Stopped after {timeout} seconds.", -1
        except Exception as e:
            output, code = str(e), -1

        _record_minutes(slot, time.time() - job["started"], job["tier"])
        host = slot.partition("@")[2]
        if host and output.startswith("BUSY:"):
            code = BUSY_EXIT
        limited = usage_limited(output, slot)
        failure_output = output[-6000:]
        if len(output) > 6000 and output[-6001] != "\n":
            # Preserve mid-line sandbox signatures without creating a false line start.
            failure_output = " " + failure_output
        broken = broken_reason(failure_output, slot, failed=code != 0)
        if TIMED_OUT.search(output[-1500:]) and code == 0:
            code = 1
        if provider == "ollama" and code == 0 and LEAKED_THINKING.search(output[-6000:]):
            code = 1
        rejected = routing.model_rejected(output)
        accepted = not limited and not broken and code in (0, -1)
        if "@" in slot:
            # Only the attempt we keep may change the project; the next agent redoes a failed one.
            output = _take_patch(job, output, apply=accepted and not _cancelled(job_id))
        job.update(output=output[-MAX_OUTPUT:], exit_code=code, finished=time.time())
        if accepted:
            if host and code == 0:
                _reset_unreachable_host(host)
            break
        if broken and code == 0:
            job["exit_code"] = code = 1
        job["attempts"].append({"agent": slot, "model": model, "exit_code": code, "error": output[-400:]})
        if host and code in (BUSY_EXIT, SSH_FAILED):
            host_slots = [other for other in available_slots() if other.partition("@")[2] == host]
            if slot not in host_slots:
                host_slots.append(slot)
            if code == SSH_FAILED:
                _rest_unreachable_host(host, host_slots)
            busy_for = CPU_BUSY_SECONDS if output.startswith("BUSY: CPU") else BUSY_SECONDS
            for other in host_slots:
                if code == BUSY_EXIT:
                    _cool_down(other, busy_for)
                if other not in job["tried"]:
                    job["tried"].append(other)
        elif broken:
            if (
                provider == "claude"
                and BROKEN_PATTERNS["oauth_refresh"].search(failure_output)
                and not broken.startswith("its sandbox")
                and slot not in job.get("auth_retry", [])
            ):
                job.setdefault("auth_retry", []).append(slot)
                # Let the next iteration use the same slot and model.
                job["tried"].remove(slot)
                _record_run(slot)
                write_job(job)
                time.sleep(AUTH_RETRY_SECONDS)
                continue
            _cool_down(slot, BROKEN_SECONDS, reason=broken)
        elif rejected and model is not None and not default_retry and provider != "ollama":
            _reject_model(slot, model)
            default_retry = True
            _record_run(slot)
            write_job(job)
            continue
        else:
            _cool_down(slot, COOLDOWN_SECONDS if limited else FAILED_SECONDS)
        default_retry = False
        write_job(job)
        tier = job["tier"]
        if not (limited or broken or rejected or code in (BUSY_EXIT, SSH_FAILED)):
            tier = _next_tier(tier)
        ollama_override = job.get("model_override") if job["model_provider"] == "ollama" and tier == job["tier"] else None
        slot = pick(exclude=job["tried"], avoid={job.get("caller")}, tier=tier, ollama_model=ollama_override)
        if slot and tier != job["tier"]:
            job.setdefault("escalated", []).append({"from": job["tier"], "to": tier, "reason": f"exit {code}"})
            job.update(tier=tier, model_override=None)
        if slot:
            _record_run(slot)

    job["status"] = "done" if job.get("exit_code") == 0 else "failed"
    if job["status"] == "failed" and job["attempts"]:
        tried = "; ".join(f"{a['agent']} (exit {a['exit_code']}): {a['error'].strip().splitlines()[-1][:150] if a['error'].strip() else 'no output'}"
                          for a in job["attempts"])
        job["output"] = f"{job.get('output', '')}\n\nEvery agent tried failed: {tried}"
    write_job(job)


FINISHED = ("done", "failed", "cancelled")
# Longest a check_jobs call blocks. Claude Code gives a tool call 120 s before moving it to the
# background, and a blocked call used to hold up every later call to this server.
CHECK_WAIT_MAX = {"codex": 840}
CHECK_WAIT_DEFAULT = 100


def wait(job_ids: List[str], timeout: float = 1800, any_done: bool = False,
         stop: Optional[threading.Event] = None) -> List[Dict[str, Any]]:
    end = time.time() + min(timeout, 900)
    pending = None
    while True:
        jobs = [read_job(j) for j in job_ids]
        finished = {j["id"] for j in jobs if j and j["status"] in FINISHED}
        if pending is None:
            pending = {jid for jid, j in zip(job_ids, jobs) if j and j["status"] in ("queued", "running")}
        if (any_done and bool(pending & finished)) or all(j and j["status"] in FINISHED for j in jobs) or time.time() > end:
            return jobs
        if stop is not None:
            if stop.wait(2):
                return jobs
        else:
            time.sleep(2)


def mcp_run(arguments: Dict[str, Any], folder: str, client_name: str = "") -> str:
    """The run_on_agents tool. Lives here so a code update reaches chats that are already open."""
    try:
        jobs = submit(arguments["tasks"], cwd=folder, agent=arguments.get("agent"), caller=detect_caller(client_name))
    except Exception as e:
        return json.dumps({"error": str(e), "what_to_do": "Tell the user no helper could take the work, then do it yourself."})
    rows = [{"job_id": j["id"], "agent": j["agent"], "task": j["prompt"][:200],
             "tier": j["tier"], "model": _job_model(j, j["agent"])} for j in jobs]
    notes = sorted({j["note"] for j in jobs if j.get("note")})
    return json.dumps({
        "jobs": rows,
        "notes": notes,
        "next": "Don't sit idle: keep at least one part (one no helper has) and do it now. Call check_jobs with any_done=true and wait_seconds=90 to review each result as it lands (call it again while jobs are still running); only block-wait when you have nothing left to do. Call cancel_job for a job you no longer need. If a job failed, read its attempts and tell the user why before doing that part yourself.",
    }, indent=2)


def mcp_check(job_ids: List[str], wait_seconds: float = 0, any_done: bool = False,
              client_name: str = "", stop: Optional[threading.Event] = None) -> str:
    caller = (detect_caller(client_name) or "") if client_name else ""
    limit = CHECK_WAIT_MAX.get(caller, CHECK_WAIT_DEFAULT)
    jobs = wait(job_ids, min(wait_seconds or 0, limit), any_done=any_done, stop=stop)
    rows = [
        {
            "id": j["id"], "agent": j["agent"], "status": j["status"], "exit_code": j.get("exit_code"),
            "attempts": [f"{a['agent']} exit {a['exit_code']}: {a['error'].strip()[-200:]}" for a in j.get("attempts", [])],
            "output": j.get("output"), "tier": j.get("tier"), "model": j.get("model"),
            **({"hint": "If this result is not good enough, call retry_job with feedback (reruns one tier up)."}
               if j["status"] in ("done", "failed") and j.get("tier") != "heavy" else {}),
            **({"hint": "Still running: keep working on your own part and call check_jobs again "
                        "(or cancel_job if you no longer need it)."}
               if j["status"] in ("queued", "running") else {}),
        } if j else None
        for j in jobs
    ]
    return json.dumps(rows, indent=2)


def cancel(job_id: str) -> Dict[str, Any]:
    import signal

    if not re.fullmatch(r"[A-Za-z0-9_-]+", job_id):
        return {"error": f"No job '{job_id}'."}

    job = read_job(job_id)
    if job is None:
        # An incoming remote helper has a job ID but no local job record.
        (_data_dir() / f"{job_id}.cancelled").touch()
        return {
            "id": job_id,
            "status": "cancelled",
            "agent": "remote helper",
            "prompt": "",
            "note": "Left a cancel marker for a remote helper.",
        }
    if job["status"] in FINISHED:
        return {**job, "note": f"Job is already {job['status']}."}

    worker_pid = job.get("pid")
    own_pid = os.getpid()
    can_stop = isinstance(worker_pid, int) and worker_pid > 0 and worker_pid != own_pid
    # Let the worker see the marker before it can start its completion steps.
    (_data_dir() / f"{job_id}.cancelled").touch()
    if can_stop and _alive(worker_pid):
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(worker_pid), "/T", "/F"],
                           capture_output=True, check=True)
        else:
            def children_of(pid):
                try:
                    result = subprocess.run(["pgrep", "-P", str(pid)], capture_output=True, text=True)
                    if result.returncode in (0, 1):  # 1 means no children.
                        return [int(p) for p in result.stdout.split()]
                except (OSError, ValueError):
                    pass
                # pgrep can be unusable in a sandbox; fall back to ps.
                try:
                    result = subprocess.run(["ps", "-Ao", "pid=,ppid="], capture_output=True, text=True)
                    if result.returncode != 0:
                        return []
                    found = []
                    for line in result.stdout.splitlines():
                        parts = line.split()
                        if len(parts) == 2 and parts[1] == str(pid):
                            found.append(int(parts[0]))
                    return found
                except (OSError, ValueError):
                    return []

            def descendants(pid):
                for child in children_of(pid):
                    if child != own_pid:
                        yield from descendants(child)
                        yield child

            pids = [*descendants(worker_pid), worker_pid]

            def send_signal(pid, signum):
                if _alive(pid):
                    if pid == worker_pid:
                        try:
                            os.killpg(pid, signum)
                        except (ProcessLookupError, PermissionError, OSError):
                            pass
                    try:
                        os.kill(pid, signum)
                    except (ProcessLookupError, PermissionError, OSError):
                        pass

            for pid in pids:
                send_signal(pid, signal.SIGTERM)
            deadline = time.monotonic() + 3
            while time.monotonic() < deadline and any(_alive(pid) for pid in pids):
                time.sleep(0.05)
            for pid in pids:
                send_signal(pid, signal.SIGKILL)

    if "@" in str(job.get("agent", "")):
        try:
            host = _host(job["agent"].partition("@")[2])
            script = f'export PATH="$PATH:{PATH_DIRS}"; agent-comms jobs --cancel {shlex.quote(job_id)}'
            if host.get("shell") == "powershell":
                remote_cmd = f"agent-comms jobs --cancel {job_id}"
            else:
                remote_cmd = f'exec "${{SHELL:-sh}}" -lc {shlex.quote(script)}'
            subprocess.Popen(
                ["ssh", "-n", "-o", "BatchMode=yes", "-o", "ConnectTimeout=5", host["ssh"], remote_cmd],
                stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                env=_ssh_env(),
            )
        except Exception:
            pass

    job.update(
        status="cancelled",
        finished=time.time(),
        output=(job.get("output") or "")
        + "\n(cancelled by the coordinator; no changes from this job were applied after this point)",
    )
    write_job(job)
    return job


def _cancelled(job_id: str) -> bool:
    return (_data_dir() / f"{job_id}.cancelled").exists()
