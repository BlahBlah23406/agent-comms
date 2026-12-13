"""
Fleet Doctor
============
Verifies that this machine and every configured SSH fleet host are properly
set up to run helper agents, printing a clear OK / PROBLEM report with a
one-line fix for each problem.
"""

from __future__ import annotations

import json
import os
import platform
import re
import shlex
import socket
import subprocess
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Dict, List, Optional

from agent_comms.config import config_manager
from agent_comms.fleet import capacity, install, runner

DOCTOR_VERSION = 1
SSH_CONNECT_TIMEOUT = 10
REMOTE_TIMEOUT = 60
PROBE_TIMEOUT = 120
PROBE_PROMPT = "Reply with the word OK"


def _find_repo() -> Path:
    """Locate the agent-comms git repo (~/agent-comms or %USERPROFILE%\\agent-comms)."""
    home_repo = Path.home() / "agent-comms"
    if (home_repo / ".git").exists():
        return home_repo
    pkg_repo = Path(__file__).resolve().parents[2]
    if (pkg_repo / ".git").exists():
        return pkg_repo
    return home_repo


def _git_info(repo: Path) -> Dict[str, Any]:
    if not repo.exists():
        return {"commit": None, "dirty": None, "error": f"repo not found at {repo}"}
    try:
        head = subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--short", "HEAD"],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"commit": None, "dirty": None, "error": str(exc)}
    if head.returncode != 0:
        err = (head.stderr or head.stdout or "git rev-parse failed").strip()
        return {"commit": None, "dirty": None, "error": err}
    commit = head.stdout.strip()
    dirty: Optional[bool] = None
    try:
        st = subprocess.run(
            ["git", "-C", str(repo), "status", "--porcelain"],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
        if st.returncode == 0:
            dirty = bool(st.stdout.strip())
    except (OSError, subprocess.SubprocessError):
        dirty = None
    return {"commit": commit, "dirty": dirty, "error": None}


def _agent_version(exe: str) -> tuple[Optional[str], Optional[str]]:
    try:
        res = subprocess.run(
            [exe, "--version"],
            capture_output=True, text=True, timeout=10, stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return None, str(exc)
    combined = (res.stdout or "") + "\n" + (res.stderr or "")
    for line in combined.splitlines():
        line = line.strip()
        if line:
            return line[:120], None if res.returncode == 0 else f"exit {res.returncode}: {line[:120]}"
    if res.returncode != 0:
        return None, f"exit code {res.returncode}"
    return None, None


def _check_agent_local(name: str, is_windows: bool) -> Dict[str, Any]:
    if name == "ollama":
        return _check_ollama_local()
    path = runner._which(name)
    info: Dict[str, Any] = {
        "found": bool(path),
        "path": path if isinstance(path, str) else None,
        "version": None,
        "version_error": None,
    }
    if path and isinstance(path, str):
        version, err = _agent_version(path)
        info["version"] = version
        info["version_error"] = err
    if name == "agy":
        token_path = Path.home() / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        info["token_file_exists"] = token_path.is_file()
        info["token_file_path"] = str(token_path)
        if is_windows:
            info["force_file_token_env"] = bool(os.environ.get("AGY_CLI_FORCE_FILE_TOKEN_STORAGE"))
        else:
            info["force_file_token_env"] = None
    if name == "codex":
        info["hooks_trusted"] = _codex_hooks_trusted()
    return info


def _check_ollama_local() -> Dict[str, Any]:
    """The ollama provider is Claude Code plus an Ollama Cloud key. Only whether the key is set is reported."""
    path = runner._which("claude")
    key_present = runner.ollama_key_present()
    return {
        "found": bool(path) and key_present,
        "path": path if isinstance(path, str) else None,
        "version": None,
        "version_error": None,
        "claude_found": bool(path),
        "key_env": runner.ollama_key_env(),
        "key_present": key_present,
    }


def _codex_hooks_trusted(home: Optional[Path] = None) -> Optional[bool]:
    """Whether Codex approved all agent-comms hooks with matching trusted_hash; None if not installed.

    Codex only runs hooks whose current definition matches `[hooks.state."<path>/hooks.json:<event>:..."]`
    `trusted_hash` in `~/.codex/config.toml`; editing `hooks.json` voids stale hashes.
    """
    return install.approve_codex_hooks(home or Path.home(), check_only=True)


def collect_local(agents: Optional[List[str]] = None) -> Dict[str, Any]:
    """Collect local diagnostic information as a JSON-serializable dict."""
    sys_name = platform.system()
    is_windows = sys_name == "Windows"
    repo = _find_repo()
    git = _git_info(repo)

    fleet_hosts = config_manager.get("fleet_hosts")
    has_fleet_hosts = isinstance(fleet_hosts, list) and len(fleet_hosts) > 0
    cfg = {
        "exists": config_manager.config_file.exists(),
        "has_fleet_hosts": has_fleet_hosts,
        "fleet_hosts_count": len(fleet_hosts) if isinstance(fleet_hosts, list) else 0,
        "install_version": config_manager.get("install_version"),
        "expected_install_version": install.INSTALL_VERSION,
    }

    try:
        busy = capacity.check()
    except Exception as exc:
        busy = {"busy": False, "reason": None, "error": str(exc),
                "cpu_percent": None, "free_memory_mb": None, "running_agents": 0}

    agent_list = list(agents) if agents is not None else list(config_manager.get("fleet_agents") or runner.DEFAULT_AGENTS)
    agent_results = {name: _check_agent_local(name, is_windows) for name in agent_list}

    return {
        "doctor_version": DOCTOR_VERSION,
        "machine_alias": config_manager.get("machine_alias") or socket.gethostname(),
        "os": sys_name,
        "repo": str(repo),
        "git": git,
        "config": cfg,
        "busy": busy,
        "agents": agent_results,
    }


def parse_doctor_json(stdout: str) -> Optional[Dict[str, Any]]:
    """Parse JSON emitted by `agent-comms fleet doctor --local --json`, tolerating login banners."""
    text = (stdout or "").strip()
    if not text:
        return None
    try:
        obj = json.loads(text)
        if isinstance(obj, dict) and ("doctor_version" in obj or "git" in obj):
            return obj
    except ValueError:
        pass
    for line in reversed(text.splitlines()):
        stripped = line.strip()
        if stripped.startswith("{") and stripped.endswith("}"):
            try:
                obj = json.loads(stripped)
                if isinstance(obj, dict) and ("doctor_version" in obj or "git" in obj):
                    return obj
            except ValueError:
                continue
    return None


def _ssh_argv(host: Dict[str, Any], remote_cmd: str) -> List[str]:
    return [
        "ssh", "-n",
        "-o", "BatchMode=yes",
        "-o", f"ConnectTimeout={SSH_CONNECT_TIMEOUT}",
        "-o", "LogLevel=ERROR",
        host["ssh"],
        remote_cmd,
    ]


def _build_remote_doctor_cmd(host: Dict[str, Any]) -> List[str]:
    agents = [a for a in (host.get("agents") or []) if re.fullmatch(r"[A-Za-z0-9_.-]+", str(a))]
    agents_arg = f" --agents {','.join(agents)}" if agents else ""
    if host.get("shell") == "powershell":
        remote_cmd = f"agent-comms fleet doctor --local --json{agents_arg}; exit $LASTEXITCODE"
    else:
        script = f'export PATH="$PATH:{runner.PATH_DIRS}"; agent-comms fleet doctor --local --json{agents_arg}'
        remote_cmd = f'exec "${{SHELL:-sh}}" -lc {shlex.quote(script)}'
    return _ssh_argv(host, remote_cmd)


def _fallback_remote_git(host: Dict[str, Any], timeout: int = 30) -> Dict[str, Any]:
    """Plain git check when the remote host's agent-comms predates `fleet doctor`."""
    if host.get("shell") == "powershell":
        remote_cmd = (
            "$r = Join-Path $env:USERPROFILE 'agent-comms'; "
            "$c = git -C $r rev-parse --short HEAD 2>$null; "
            "$d = git -C $r status --porcelain 2>$null; "
            'Write-Output "COMMIT:$c"; '
            'Write-Output "DIRTY:$(if ($d) { 1 } else { 0 })"'
        )
    else:
        script = (
            'r="$HOME/agent-comms"; '
            'c=$(git -C "$r" rev-parse --short HEAD 2>/dev/null); '
            'd=$(git -C "$r" status --porcelain 2>/dev/null); '
            'printf "COMMIT:%s\\nDIRTY:%s\\n" "$c" "${d:+1}"'
        )
        remote_cmd = f'exec "${{SHELL:-sh}}" -lc {shlex.quote(script)}'
    try:
        res = subprocess.run(
            _ssh_argv(host, remote_cmd),
            capture_output=True, text=True, timeout=timeout,
            env=runner._ssh_env(), stdin=subprocess.DEVNULL,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"commit": None, "dirty": None, "error": str(exc)}

    commit = None
    dirty: Optional[bool] = None
    for line in (res.stdout or "").splitlines():
        if line.startswith("COMMIT:"):
            val = line.partition(":")[2].strip()
            commit = val or None
        elif line.startswith("DIRTY:"):
            val = line.partition(":")[2].strip()
            dirty = val == "1"
    if not commit:
        return {"commit": None, "dirty": dirty, "error": "could not read git commit in ~/agent-comms"}
    return {"commit": commit, "dirty": dirty, "error": None}


def check_remote_host(host: Dict[str, Any], timeout: int = REMOTE_TIMEOUT) -> Dict[str, Any]:
    """Run one SSH call to collect doctor JSON from a remote host, falling back if outdated."""
    argv = _build_remote_doctor_cmd(host)
    try:
        res = subprocess.run(
            argv,
            capture_output=True, text=True, timeout=timeout,
            env=runner._ssh_env(), stdin=subprocess.DEVNULL,
        )
    except subprocess.TimeoutExpired:
        return {
            "name": host["name"], "ssh": host["ssh"], "shell": host.get("shell"),
            "reachable": False, "error": f"SSH timed out after {timeout}s",
        }
    except OSError as exc:
        return {
            "name": host["name"], "ssh": host["ssh"], "shell": host.get("shell"),
            "reachable": False, "error": str(exc),
        }

    if res.returncode == runner.SSH_FAILED:
        err_text = (res.stderr or res.stdout or "SSH connection failed").strip()
        first_err = err_text.splitlines()[-1][:200] if err_text else "SSH connection failed"
        return {
            "name": host["name"], "ssh": host["ssh"], "shell": host.get("shell"),
            "reachable": False, "error": first_err,
        }

    data = parse_doctor_json(res.stdout)
    if data is not None:
        return {
            "name": host["name"], "ssh": host["ssh"], "shell": host.get("shell"),
            "reachable": True, "fallback": False, "data": data,
        }

    # Reachable over SSH, but remote agent-comms lacks `fleet doctor` (or failed to run).
    reason_src = (res.stderr or res.stdout or f"exit code {res.returncode}").strip()
    reason = reason_src.splitlines()[-1][:160] if reason_src else f"exit code {res.returncode}"
    git = _fallback_remote_git(host, timeout=min(timeout, 30))
    return {
        "name": host["name"], "ssh": host["ssh"], "shell": host.get("shell"),
        "reachable": True, "fallback": True, "fallback_reason": reason, "git": git,
    }


def probe_slot(slot: str, cwd: Optional[str] = None, timeout: int = PROBE_TIMEOUT) -> Dict[str, Any]:
    """Run a tiny real prompt through an agent via runner.build_command (local or remote-run)."""
    work_cwd = str(Path(cwd or Path.cwd()).resolve())
    try:
        argv = runner.build_command(slot, PROBE_PROMPT, work_cwd, capsule_id=None, snapshot=False)
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    try:
        env = runner._ssh_env() if "@" in slot else {**os.environ, runner.HELPER_ENV: "1", **runner.job_env(slot)}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    try:
        res = subprocess.run(
            argv, cwd=work_cwd, capture_output=True, text=True,
            timeout=timeout, stdin=subprocess.DEVNULL, env=env,
        )
    except subprocess.TimeoutExpired:
        return {"ok": False, "error": f"timed out after {timeout}s"}
    except OSError as exc:
        return {"ok": False, "error": str(exc)}

    combined = ((res.stdout or "") + "\n" + (res.stderr or "")).strip()
    if res.returncode == runner.BUSY_EXIT or combined.startswith("BUSY:"):
        return {"ok": False, "busy": True, "error": combined.splitlines()[0][:200]}
    broken = runner.broken_reason(combined[-6000:], slot, failed=res.returncode != 0)
    if broken:
        return {"ok": False, "error": broken}
    if runner.usage_limited(combined, slot):
        return {"ok": False, "error": "usage/rate limit reached"}
    if res.returncode == 0 and re.search(r"\bok\b", combined, re.I):
        return {"ok": True, "reply": "OK"}
    if res.returncode == 0 and combined:
        return {"ok": True, "reply": combined.splitlines()[-1].strip()[:80]}
    err = combined.splitlines()[-1].strip()[:200] if combined else f"exit code {res.returncode}"
    return {"ok": False, "error": err}


def _item(status: str, label: str, detail: str, fix: Optional[str] = None) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"status": status, "label": label, "detail": detail}
    if fix:
        entry["fix"] = fix
    return entry


def evaluate_machine(
    name: str,
    is_local: bool,
    weight: float,
    local_commit: Optional[str],
    expected_install_version: int,
    raw: Dict[str, Any],
    probes: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Dict[str, Any]:
    """Turn collected machine data into a structured list of OK / PROBLEM check items."""
    ssh_target = raw.get("ssh")
    shell = raw.get("shell")
    items: List[Dict[str, Any]] = []
    target_label = "this machine" if is_local else name
    repo_hint = "%USERPROFILE%\\agent-comms" if shell == "powershell" else "~/agent-comms"

    # 1. Reachability (remote only)
    if not is_local:
        if not raw.get("reachable"):
            items.append(_item(
                "PROBLEM", "ssh",
                f"unreachable ({raw.get('error') or 'connection failed'})",
                f"check network/Tailscale/sshd and run: ssh {ssh_target} true",
            ))
            if weight == 0:
                items.append(_item("OFF", "weight", "0 (switched off for helper jobs on purpose)"))
            else:
                items.append(_item("OK", "weight", f"{weight:g}"))
            return {
                "name": name, "is_local": False, "ssh": ssh_target,
                "reachable": False, "checks": items,
            }
        items.append(_item("OK", "ssh", "reachable"))

    # 2. Weight
    if weight == 0:
        # A weight of 0 is a choice (e.g. a machine too small for helpers), not a fault.
        items.append(_item("OFF", "weight", "0 (switched off for helper jobs on purpose)"))
    else:
        items.append(_item("OK", "weight", f"{weight:g}"))

    # Fallback path when remote lacks `fleet doctor`
    if not is_local and raw.get("fallback"):
        git = raw.get("git") or {}
        _append_git_check(items, git, is_local=False, local_commit=local_commit,
                          ssh_target=ssh_target, repo_hint=repo_hint)
        items.append(_item(
            "PROBLEM", "doctor",
            f"remote agent-comms lacks 'fleet doctor' ({raw.get('fallback_reason') or 'older version'})",
            f"ssh {ssh_target} git -C {repo_hint} pull",
        ))
        return {
            "name": name, "is_local": False, "ssh": ssh_target,
            "reachable": True, "fallback": True, "checks": items,
        }

    data = raw if is_local else (raw.get("data") or {})
    is_windows = (data.get("os") == "Windows") or (shell == "powershell")
    if is_windows:
        repo_hint = "%USERPROFILE%\\agent-comms"

    # 3. Git commit + dirty
    _append_git_check(items, data.get("git") or {}, is_local=is_local, local_commit=local_commit,
                      ssh_target=ssh_target, repo_hint=repo_hint)

    # 4. Config: fleet_hosts & install_version
    cfg = data.get("config") or {}
    if cfg.get("has_fleet_hosts"):
        items.append(_item("OK", "config", f"fleet_hosts configured ({cfg.get('fleet_hosts_count', 0)} host(s))"))
    else:
        items.append(_item(
            "PROBLEM", "config",
            "fleet_hosts is missing or empty (cannot hand work out to other machines)",
            f"run 'agent-comms fleet add-host <name> --ssh <target>' on {target_label}",
        ))

    iv = cfg.get("install_version")
    if iv == expected_install_version:
        items.append(_item("OK", "install", f"version {iv} (current)"))
    else:
        items.append(_item(
            "PROBLEM", "install",
            f"install_version is {iv if iv is not None else 'unset'} (expected {expected_install_version})",
            f"run 'agent-comms setup' on {target_label} to update hooks and instructions",
        ))

    # 5. Capacity / busy
    busy = data.get("busy") or {}
    if busy.get("busy"):
        reason = busy.get("reason") or "busy"
        if "accept_work" in reason:
            fix = f"run 'agent-comms config set accept_work true' on {target_label}"
        else:
            fix = f"wait for load/jobs to drop or raise cap_* in config.json on {target_label}"
        items.append(_item("PROBLEM", "busy", reason, fix))
    else:
        parts = []
        if busy.get("cpu_percent") is not None:
            parts.append(f"CPU {busy['cpu_percent']}%")
        if busy.get("free_memory_mb") is not None:
            parts.append(f"{busy['free_memory_mb']} MB free")
        parts.append(f"{busy.get('running_agents', 0)} helper job(s)")
        items.append(_item("OK", "busy", f"ready ({', '.join(parts)})"))

    # 6. Agents
    agents = data.get("agents") or {}
    for agent_name, ainfo in agents.items():
        if agent_name == "ollama" and "key_present" in ainfo:
            key_env = ainfo.get("key_env") or "OLLAMA_CLOUD_KEY"
            detail = (f"claude {'present' if ainfo.get('claude_found') else 'missing'}, "
                      f"{key_env} {'present' if ainfo.get('key_present') else 'missing'}")
            if ainfo.get("found"):
                items.append(_item("OK", "ollama provider", f"ready ({detail})"))
            else:
                # Optional: without the key, helper jobs just skip Ollama Cloud on this machine.
                items.append(_item("NOTE", "ollama provider", f"not used here ({detail})"))
            continue
        if not ainfo.get("found"):
            items.append(_item(
                "PROBLEM", f"agent {agent_name}", "CLI not found on PATH",
                f"install {agent_name} on {target_label} or remove it from configured agents",
            ))
        else:
            ver = ainfo.get("version") or "(version unknown)"
            path_str = f" ({ainfo['path']})" if ainfo.get("path") else ""
            if ainfo.get("version_error") and not ainfo.get("version"):
                items.append(_item(
                    "PROBLEM", f"agent {agent_name}", f"found at {ainfo.get('path')} but --version failed: {ainfo['version_error']}",
                    f"reinstall or check {agent_name} on {target_label}",
                ))
            else:
                items.append(_item("OK", f"agent {agent_name}", f"{ver}{path_str}"))

        if agent_name == "codex" and ainfo.get("hooks_trusted") is not None:
            if ainfo["hooks_trusted"]:
                items.append(_item("OK", "codex hooks", "approved (chats save capsules)"))
            else:
                items.append(_item(
                    "PROBLEM", "codex hooks",
                    "agent-comms hooks not approved, so Codex chats never save capsules",
                    f"run 'agent-comms setup' on {target_label} (or start `codex`, type /hooks and approve the agent-comms Stop and PostToolUse hooks)",
                ))

        if agent_name == "agy":
            if ainfo.get("token_file_exists"):
                items.append(_item("OK", "agy token", "~/.gemini/antigravity-cli/antigravity-oauth-token present"))
            elif data.get("os") == "Darwin":
                # macOS keeps the login in Keychain; the file is only a fallback when it is locked.
                items.append(_item("NOTE", "agy token", "login is in Keychain (no token file)"))
            else:
                win_note = " (with AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1)" if is_windows else ""
                items.append(_item(
                    "PROBLEM", "agy token", "~/.gemini/antigravity-cli/antigravity-oauth-token missing",
                    f"log in with agy on {target_label}{win_note} so the token file is created",
                ))
            if is_windows:
                if ainfo.get("force_file_token_env"):
                    items.append(_item("OK", "agy env", "AGY_CLI_FORCE_FILE_TOKEN_STORAGE is set in SSH session"))
                else:
                    items.append(_item(
                        "PROBLEM", "agy env",
                        "AGY_CLI_FORCE_FILE_TOKEN_STORAGE not set in SSH session (Windows SSH cannot read Credential Manager)",
                        f"run 'setx AGY_CLI_FORCE_FILE_TOKEN_STORAGE 1' on {target_label} and restart sshd",
                    ))

    # 7. Optional probe results
    if probes:
        for agent_name, pres in probes.items():
            if pres.get("ok"):
                items.append(_item("OK", f"probe {agent_name}", f'answered "{pres.get("reply", "OK")}"'))
            elif pres.get("busy"):
                # The machine turned the probe down; that says nothing about the agent itself.
                items.append(_item("NOTE", f"probe {agent_name}", f"not tested, machine busy ({pres.get('error')})"))
            else:
                items.append(_item(
                    "PROBLEM", f"probe {agent_name}", pres.get("error") or "probe failed",
                    f"run '{agent_name}' interactively on {target_label} to fix login/permissions",
                ))

    return {
        "name": name,
        "alias": data.get("machine_alias"),
        "is_local": is_local,
        "ssh": ssh_target,
        "os": data.get("os"),
        "reachable": True,
        "checks": items,
    }


def _append_git_check(
    items: List[Dict[str, Any]],
    git: Dict[str, Any],
    is_local: bool,
    local_commit: Optional[str],
    ssh_target: Optional[str],
    repo_hint: str,
) -> None:
    commit = git.get("commit")
    dirty = git.get("dirty")
    err = git.get("error")
    if not commit:
        fix = f"clone agent-comms into {repo_hint}" if is_local else f"ssh {ssh_target} git -C {repo_hint} pull"
        items.append(_item("PROBLEM", "git", err or "could not determine commit", fix))
        return
    dirty_suffix = " (dirty)" if dirty else " (clean)" if dirty is False else ""
    if not is_local and local_commit and commit != local_commit:
        items.append(_item(
            "PROBLEM", "git",
            f"{commit}{dirty_suffix} (differs from local {local_commit})",
            f"ssh {ssh_target} git -C {repo_hint} pull",
        ))
    else:
        items.append(_item("OK", "git", f"{commit}{dirty_suffix}"))


def evaluate_local_only(data: Dict[str, Any], probe: bool = False) -> Dict[str, Any]:
    weights = runner.machine_weights()
    probes: Dict[str, Dict[str, Any]] = {}
    if probe:
        found_agents = [a for a, info in (data.get("agents") or {}).items() if info.get("found")]
        if found_agents:
            with ThreadPoolExecutor(max_workers=len(found_agents)) as pool:
                futs = {a: pool.submit(probe_slot, a) for a in found_agents}
                probes = {a: f.result() for a, f in futs.items()}
    return evaluate_machine(
        name="local",
        is_local=True,
        weight=weights.get("", 1.0),
        local_commit=(data.get("git") or {}).get("commit"),
        expected_install_version=install.INSTALL_VERSION,
        raw=data,
        probes=probes or None,
    )


def run_fleet_doctor(probe: bool = False, timeout: int = REMOTE_TIMEOUT) -> List[Dict[str, Any]]:
    """Run doctor checks on this machine and every configured fleet host in parallel."""
    hosts = list(config_manager.get("fleet_hosts") or [])
    weights = runner.machine_weights()

    with ThreadPoolExecutor(max_workers=max(1, len(hosts) + 1)) as pool:
        local_fut = pool.submit(collect_local)
        remote_futs = [(host, pool.submit(check_remote_host, host, timeout)) for host in hosts]
        local_data = local_fut.result()
        remote_results = [(host, fut.result()) for host, fut in remote_futs]

    local_commit = (local_data.get("git") or {}).get("commit")

    # Optional --probe across local and reachable non-fallback hosts in parallel
    probe_map: Dict[str, Dict[str, Dict[str, Any]]] = {}
    if probe:
        slots_to_probe: List[tuple[str, str, str]] = []  # (machine_key, agent_name, slot)
        for a, info in (local_data.get("agents") or {}).items():
            if info.get("found"):
                slots_to_probe.append(("", a, a))
        for host, rres in remote_results:
            if rres.get("reachable") and not rres.get("fallback"):
                ragents = (rres.get("data") or {}).get("agents") or {}
                for a, info in ragents.items():
                    if info.get("found"):
                        slots_to_probe.append((host["name"], a, f"{a}@{host['name']}"))
        if slots_to_probe:
            # Machines in parallel, but one probe at a time per machine: probing every agent at once
            # makes a small machine turn its own probes down as busy.
            by_machine: Dict[str, List[tuple]] = {}
            for mkey, a, slot in slots_to_probe:
                by_machine.setdefault(mkey, []).append((a, slot))

            def probe_machine(items):
                return {a: probe_slot(slot) for a, slot in items}

            with ThreadPoolExecutor(max_workers=len(by_machine)) as pool:
                futs = {mkey: pool.submit(probe_machine, items) for mkey, items in by_machine.items()}
                for mkey, fut in futs.items():
                    probe_map[mkey] = fut.result()

    reports: List[Dict[str, Any]] = [
        evaluate_machine(
            name="local",
            is_local=True,
            weight=weights.get("", 1.0),
            local_commit=local_commit,
            expected_install_version=install.INSTALL_VERSION,
            raw=local_data,
            probes=probe_map.get(""),
        )
    ]
    for host, rres in remote_results:
        reports.append(
            evaluate_machine(
                name=host["name"],
                is_local=False,
                weight=weights.get(host["name"], 0.7),
                local_commit=local_commit,
                expected_install_version=install.INSTALL_VERSION,
                raw=rres,
                probes=probe_map.get(host["name"]),
            )
        )
    return reports


def format_report(reports: List[Dict[str, Any]]) -> str:
    """Render machine check reports into human-readable OK / PROBLEM lines."""
    lines: List[str] = []
    ok_count = 0
    problem_count = 0

    for rep in reports:
        if rep.get("is_local"):
            alias = rep.get("alias")
            header = f"=== local ({alias}) ===" if alias else "=== local ==="
        else:
            header = f"=== {rep['name']} ({rep.get('ssh', '')}) ==="
        lines.append(header)
        for chk in rep.get("checks", []):
            status = chk["status"]
            if status == "OK":
                ok_count += 1
            elif status == "PROBLEM":
                problem_count += 1
            lines.append(f"  {status:<7} {chk['label']}: {chk['detail']}")
            if chk.get("fix"):
                lines.append(f"          fix: {chk['fix']}")
        lines.append("")

    summary = (
        f"Summary: {len(reports)} machine(s) checked — {ok_count} OK, {problem_count} PROBLEM(s)."
        if problem_count
        else f"Summary: {len(reports)} machine(s) checked — all {ok_count} checks OK."
    )
    lines.append(summary)
    return "\n".join(lines)
