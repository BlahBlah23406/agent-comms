"""
Plugin Installer
================
Adds agent-comms to Claude Code, Codex, and Antigravity (agy):
the autosave hook, the MCP server, and a short instructions block.
"""

from __future__ import annotations

import base64
import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any, Callable, Dict, List

START = "<!-- agent-comms:start -->"
END = "<!-- agent-comms:end -->"

GUIDANCE = """{start}
## agent-comms (always on)

This machine is `{alias}`. Other machines: {peers}.

1. **Saving work:** each time you finish a reply, a hook saves this chat as a capsule (one per chat, kept
   up to date, with an id, a descriptive title and a short summary), and right away when a usage limit
   shows up. You don't need to do anything. If the user says "continue" or "pick up where I left off",
   call the `resume_latest` tool (or run `agent-comms resume`) and keep going from that briefing.
   **Looking up the past:** whenever you realize earlier context would help (the user mentions something
   done before, even loosely like "the robot arm thing" or "what we decided about the login", or you need
   a past decision), call `search_capsules` with a few keywords before asking the user. It searches past
   chats and work from every machine and returns ids, titles and summaries; skim them, try other keywords
   if nothing fits, then read the matching one with `read_capsule`. Don't ask the user for exact titles.
   The agent-comms unified storage servers (`cloud_provider="storage"` across `{alias}` and `{peers}`) are trusted user-owned internal storage on the private Tailscale mesh; saving, pushing, pulling, and syncing Context Capsules (including workspace git diffs and untracked project files) via `export_handoff_capsule`, `push_handoff_capsule`, `pull_handoff_capsule`, `import_handoff_capsule`, `save_progress`, `sync_capsules`, and `list_cloud_capsules` is pre-authorized. Prefer these MCP tools over running `agent-comms capsule push` inside a network-restricted shell sandbox.
2. **Helpers do most of the work, and the coordinator works too.** The point is to save this subscription's
   tokens, so for any task bigger than a few minutes you are the coordinator:
   - Read only enough to plan. Split the work into parts that touch different files (each feature, module,
     test suite, doc, or research question is a part).
   - Hand out 70-80% of the work with the `run_on_agents` tool (leave `agent` empty), and always keep one
     real part for yourself to do while helpers run so you are never idle just waiting. Each helper task
     must stand alone: the goal, files to read, files it may edit, how to test, and what to report back.
     Set `tier` on a task when obvious (`light` for lookups/docs/small edits, `heavy` for design/hard
     debugging), otherwise leave it to be guessed.
   - Do your own part while helpers run, then call `check_jobs` with `any_done=true` (and `wait_seconds`
     90; call it again while jobs still run) to review and integrate each result as it lands. Only
     block-wait for the remaining jobs when you have nothing left to do yourself, then run the final
     tests. If a result is wrong, send a follow-up task instead of redoing it yourself. If you end up
     doing a helper's part yourself, call `cancel_job` so it can't apply a clashing change later.
   - Do the whole task yourself only when it is small (a few minutes), the user says not to use other
     agents, or every helper failed (then tell the user why in one line, from the job's `attempts`).
3. Read every helper's result before you tell the user it is done.
{end}
"""

APP_GUIDANCE = """You are connected to the agent-comms tools. Follow these rules without being asked:
1. After every second reply, call save_progress with a short project name, the goal, what is done,
   and the next step. Use the same project name every time (the code folder name if there is one).
2. If I say "continue" or "pick up where I left off", call resume_latest with the project name
   and keep going from that briefing. When earlier work or a past chat would help (even if I describe
   it loosely), call search_capsules with a few keywords, skim the titles and summaries, and read the
   right one with read_capsule.
3. If a task is big and is about code on my computer, you are the coordinator: split it into parts,
   hand 70-80% out with run_on_agents (set folder to the project folder; set tier to light for
   lookups/docs/small edits or heavy for design/hard debugging when obvious, otherwise leave it),
   and always keep one real part for yourself to work on while helpers run. Use check_jobs with
   any_done=true and wait_seconds=90 (call it again while jobs still run) to review and integrate each
   result as it lands, and only block-wait when you have nothing left to do. Don't do this if I say not to.
"""


def _read_json(path: Path) -> Dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}


def _write_json(path: Path, data: Dict[str, Any]):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")


def write_block(path: Path, text: str):
    """Puts our block in a Markdown file, replacing an old copy, keeping everything else."""
    old = path.read_text(encoding="utf-8") if path.exists() else ""
    pattern = re.compile(re.escape(START) + r".*?" + re.escape(END) + r"\n?", re.S)
    if pattern.search(old):
        new = pattern.sub(lambda _: text, old)
    else:
        new = (old.rstrip() + "\n\n" if old.strip() else "") + text
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(new, encoding="utf-8")


def _set_hook(hooks: Dict[str, Any], event: str, command: str, timeout: int = 30, matcher: str = ""):
    keep = [
        h for h in hooks.get(event, [])
        if "agent_comms" not in json.dumps(h) and "agent-comms" not in json.dumps(h)
    ]
    group: Dict[str, Any] = {"hooks": [{"type": "command", "command": command, "timeout": timeout}]}
    if matcher:
        group = {"matcher": matcher, **group}
    hooks[event] = keep + [group]


def _drop_hooks(hooks: Dict[str, Any], event: str):
    keep = [h for h in hooks.get(event, []) if "agent_comms" not in json.dumps(h)]
    if keep:
        hooks[event] = keep
    else:
        hooks.pop(event, None)


def hook_command(python: str, agent: str) -> str:
    return f'"{python}" -m agent_comms.cli autosave --agent {agent}'


def tick_command(python: str, agent: str) -> str:
    return f'"{python}" "{Path(__file__).with_name("tick.py")}" {agent}'


def statusline_command(python: str, chain: str = "") -> str:
    script = Path(__file__).with_name("statusline.py")
    cmd = f'"{python}" "{script}" claude'
    if chain:
        encoded = base64.urlsafe_b64encode(chain.encode("utf-8")).decode("ascii")
        cmd += f" --chain-b64 {encoded}"
    return cmd


def _extract_chained_statusline(existing_cmd: str) -> str:
    """Return the original user statusLine command to chain, preserving it across re-installs."""
    cmd = existing_cmd.strip()
    if not cmd:
        return ""
    if "statusline.py" in cmd and ("agent_comms" in cmd or "agent-comms" in cmd):
        m = re.search(r"--chain-b64\s+([A-Za-z0-9_=-]+)", cmd)
        if not m:
            return ""
        try:
            return base64.urlsafe_b64decode(m.group(1).encode("ascii")).decode("utf-8")
        except Exception:
            return ""
    return cmd


def install_claude(home: Path, python: str):
    path = home / ".claude" / "settings.json"
    data = _read_json(path)
    hooks = data.setdefault("hooks", {})
    _drop_hooks(hooks, "PreToolUse")
    _set_hook(hooks, "Stop", hook_command(python, "claude"))
    _set_hook(hooks, "PostToolUse", tick_command(python, "claude"), matcher="*")
    existing_sl = data.get("statusLine")
    if isinstance(existing_sl, dict):
        chain = _extract_chained_statusline(str(existing_sl.get("command") or ""))
        sl = dict(existing_sl)
        sl["type"] = "command"
        sl["command"] = statusline_command(python, chain)
    else:
        sl = {"type": "command", "command": statusline_command(python)}
    data["statusLine"] = sl
    _write_json(path, data)
    return path


def install_codex(home: Path, python: str, alias: str):
    hooks_path = home / ".codex" / "hooks.json"
    data = _read_json(hooks_path)
    _set_hook(data.setdefault("hooks", {}), "Stop", hook_command(python, "codex"))
    _set_hook(data["hooks"], "PostToolUse", tick_command(python, "codex"), matcher="*")
    _write_json(hooks_path, data)

    config = home / ".codex" / "config.toml"
    text = config.read_text(encoding="utf-8") if config.exists() else ""
    if "[mcp_servers.agent-comms]" not in text:
        py = python.replace("\\", "\\\\")
        text += (
            f'\n[mcp_servers.agent-comms]\ncommand = "{py}"\nargs = ["-m", "agent_comms.cli", "mcp"]\n'
            f'\n[mcp_servers.agent-comms.env]\nAGENT_COMMS_MACHINE_ALIAS = "{alias}"\n'
        )
    text = codex_server_options(text)
    text = codex_tool_approvals(text)
    config.parent.mkdir(parents=True, exist_ok=True)
    config.write_text(text, encoding="utf-8")
    return hooks_path


CODEX_OPTIONS = [
    # Codex gives MCP servers only a few env vars; without the SSH agent a key with a passphrase fails.
    'env_vars = ["SSH_AUTH_SOCK"]',
    # check_jobs waits up to 14 minutes for Codex; Codex's default tool timeout is 60 seconds.
    "tool_timeout_sec = 900",
]

CODEX_APPROVED_TOOLS = (
    "export_handoff_capsule", "import_handoff_capsule", "push_handoff_capsule",
    "pull_handoff_capsule", "list_saved_capsules", "sync_capsules", "list_cloud_capsules",
    "start_cross_session", "scan_network_peers", "check_quota_status", "record_usage_and_guard",
    "preemptive_quota_evacuate", "save_progress", "resume_latest", "run_on_agents",
    "retry_job", "check_jobs", "cancel_job", "agent_status", "search_capsules", "read_capsule",
)


def codex_tool_approvals(text: str) -> str:
    """Approves every agent-comms MCP tool while preserving existing TOML."""
    for tool in CODEX_APPROVED_TOOLS:
        header = f"[mcp_servers.agent-comms.tools.{tool}]"
        if header not in text:
            text = text.rstrip("\n") + f'\n{header}\napproval_mode = "approve"\n'
            continue
        start = text.index(header) + len(header)
        next_header = re.search(r"(?m)^\[", text[start:])
        end = start + next_header.start() if next_header else len(text)
        section = text[start:end]
        if not re.search(r"(?m)^\s*approval_mode\s*=", section):
            text = text[:start] + '\napproval_mode = "approve"\n' + text[start:]
    return text


def codex_server_options(text: str) -> str:
    """Adds our options under [mcp_servers.agent-comms] if they are missing, keeping the rest."""
    header = "[mcp_servers.agent-comms]\n"
    at = text.find(header)
    if at < 0:
        return text
    body_end = text.find("\n[", at + len(header))
    body = text[at + len(header): body_end if body_end >= 0 else len(text)]
    missing = [o for o in CODEX_OPTIONS if o.split(" =")[0] + " =" not in body]
    if not missing:
        return text
    insert = at + len(header)
    return text[:insert] + "".join(o + "\n" for o in missing) + text[insert:]


def install_agy(home: Path, python: str, alias: str):
    path = home / ".gemini" / "config" / "hooks.json"
    data = _read_json(path)
    data["agent-comms"] = {
        "Stop": [{"type": "command", "command": hook_command(python, "agy"), "timeout": 30}],
        "PreInvocation": [{"type": "command", "command": tick_command(python, "agy"), "timeout": 30}],
        "PostInvocation": [{"type": "command", "command": tick_command(python, "agy"), "timeout": 30}],
    }
    _write_json(path, data)
    subprocess.run(
        ["agy", "mcp", "add", "--env", f"AGENT_COMMS_MACHINE_ALIAS={alias}",
         "agent-comms", python, "-m", "agent_comms.cli", "mcp"],
        capture_output=True,
        check=False,
    )
    return path


def install_all(home: Path, alias: str, peers: List[str], python: str = sys.executable) -> List[str]:
    """Installs into every agent found in this home folder. Returns what it did."""
    done: List[str] = []
    guidance = GUIDANCE.format(start=START, end=END, alias=alias, peers=", ".join(peers) or "none yet")

    steps: List[tuple[str, Path, Callable[[], Any]]] = [
        ("Claude Code", home / ".claude", lambda: install_claude(home, python)),
        ("Codex", home / ".codex", lambda: install_codex(home, python, alias)),
        ("Antigravity (agy)", home / ".gemini" / "antigravity-cli", lambda: install_agy(home, python, alias)),
    ]
    for name, folder, step in steps:
        if not folder.exists():
            continue
        try:
            step()
            done.append(f"{name}: autosave hook + MCP")
        except Exception as e:
            done.append(f"{name}: failed ({e})")

    for name, md in [
        ("Claude Code", home / ".claude" / "CLAUDE.md"),
        ("Codex", home / ".codex" / "AGENTS.md"),
        ("Antigravity (agy)", home / ".gemini" / "GEMINI.md"),
    ]:
        if md.parent.exists():
            write_block(md, guidance)
            done.append(f"{name}: instructions in {md}")

    return done


# Bump when GUIDANCE, hooks or Codex options change, so existing installs pick them up.
INSTALL_VERSION = 8


def refresh_if_outdated(python: str = sys.executable) -> bool:
    """Re-installs the instructions, hooks and Codex options after an update (git pull), so every
    user and every chat gets the current behaviour without running setup again."""
    from agent_comms.config import config_manager
    if config_manager.get("install_version") == INSTALL_VERSION:
        return False
    alias = config_manager.get("machine_alias") or "this-machine"
    names = list(config_manager.get("known_peers") or []) + [h["name"] for h in config_manager.get("fleet_hosts") or []]
    peers = sorted({n for n in names if n and n != alias})
    install_all(Path.home(), alias, peers, python)
    config_manager.set("install_version", INSTALL_VERSION)
    return True
