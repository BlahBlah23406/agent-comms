"""
Remote Job Side
===============
Runs a helper job sent over SSH. The sender's project state arrives as a capsule;
the helper works in a throwaway git worktree, and only the helper's own changes
are sent back as a patch. The machine's real project folder is never touched.
"""

from __future__ import annotations

import base64
import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path
from typing import Any, Dict, Optional

from agent_comms.capsule.store import CapsuleStore
from agent_comms.capsule.unpacker import CapsuleUnpacker
from agent_comms.config import config_manager
from agent_comms.fleet import capacity

PATCH_START = "<<<AGENT-COMMS-PATCH>>>"
PATCH_END = "<<<AGENT-COMMS-PATCH-END>>>"
BUSY_EXIT = 75
FOLDER_TOKEN = "@@AGENT_COMMS_FOLDER@@"


def encode(spec: Dict[str, Any]) -> str:
    return base64.b64encode(json.dumps(spec).encode("utf-8")).decode("ascii")


def _git(folder: Path, *args: str, check: bool = False) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["git", "-c", "user.name=agent-comms", "-c", "user.email=agent-comms@localhost", "-C", str(folder), *args],
        capture_output=True, text=True, check=check,
    )


def _hydrate_windows_env(env: Dict[str, str], names: tuple = ()) -> None:
    """SSH sessions on Windows don't get the user's HKCU environment (tokens, API keys)."""
    if sys.platform != "win32":
        return
    try:
        import winreg
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, "Environment") as key:
            index = 0
            while True:
                try:
                    name, value, _ = winreg.EnumValue(key, index)
                except OSError:
                    break
                index += 1
                if (name == "CLAUDE_CODE_OAUTH_TOKEN" or name in names
                        or name.startswith(("ANTHROPIC_", "OPENAI_", "GEMINI_", "GOOGLE_", "AGY_"))) \
                        and name not in env and isinstance(value, str):
                    env[name] = value
    except Exception:
        pass


def _cancelled(job_id: Optional[str]) -> bool:
    return bool(job_id) and (config_manager.config_dir / "jobs" / f"{job_id}.cancelled").exists()


def _kill_proc(proc: subprocess.Popen) -> None:
    try:
        if sys.platform == "win32":
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
        else:
            try:
                os.killpg(proc.pid, 9)
            except (ProcessLookupError, PermissionError, OSError):
                proc.kill()
    except Exception:
        pass
    try:
        proc.kill()
    except Exception:
        pass
    try:
        proc.wait(timeout=5)
    except Exception:
        pass


def env_value(name: str) -> str:
    """A variable from this machine's environment, including the Windows user environment an SSH session lacks."""
    env = dict(os.environ)
    _hydrate_windows_env(env, (name,))
    return env.get(name) or ""


def _run(cmd: list, cwd: Path, timeout: int, extra_env: Optional[Dict[str, str]] = None,
         job_id: Optional[str] = None, env_from: Optional[Dict[str, str]] = None) -> tuple[str, int]:
    cmd = [shutil.which(cmd[0]) or cmd[0], *cmd[1:]]
    env = {**os.environ, "AGENT_COMMS_HELPER": "1", **(extra_env or {})}
    if sys.platform == "win32":
        _hydrate_windows_env(env, tuple((env_from or {}).values()))
    # Secrets are named by the sender and read here, so they never travel over SSH or sit in a job file.
    for target, source in (env_from or {}).items():
        if not env.get(source):
            return f"{source} is not set on this machine, so this job can't run here.\n", 1
        env[target] = env[source]
    if env.get("ANTHROPIC_BASE_URL"):
        # A job pointed at another API (Ollama Cloud) must never carry the user's Claude login.
        env.pop("CLAUDE_CODE_OAUTH_TOKEN", None)
    if sys.platform == "win32":
        # SSH sessions can't read Credential Manager, so agy keeps its login in a file instead
        # (~/.gemini/antigravity-cli/antigravity-oauth-token), shared with the desktop when the
        # same variable is set for the user.
        env.setdefault("AGY_CLI_FORCE_FILE_TOKEN_STORAGE", "1")
        # The console code page (cp1252) can't print every character a helper writes.
        env.setdefault("PYTHONUTF8", "1")
        env.setdefault("PYTHONIOENCODING", "utf-8")
    with tempfile.TemporaryFile("w+", encoding="utf-8", errors="replace") as out:
        proc = subprocess.Popen(cmd, cwd=cwd, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL, env=env,
                                start_new_session=(sys.platform != "win32"))
        deadline = time.monotonic() + timeout
        code = -1
        while True:
            polled = proc.poll()
            if polled is not None:
                code = polled
                break
            if _cancelled(job_id):
                _kill_proc(proc)
                break
            if time.monotonic() >= deadline:
                _kill_proc(proc)
                code = -1
                break
            time.sleep(0.5)
        out.seek(0)
        return out.read(), code


def _worktree(folder: Path, capsule_id: Optional[str]) -> Optional[Path]:
    """A throwaway copy of the project at the sender's state, or None if that isn't possible."""
    if not capsule_id or _git(folder, "rev-parse", "--git-dir").returncode != 0:
        return None
    capsule = CapsuleStore().load_by_id(capsule_id, fetch_remote=True)
    base = capsule and capsule.workspace.base_commit
    if not base:
        return None
    if _git(folder, "cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
        _git(folder, "fetch", "-q", "--all")
        if _git(folder, "cat-file", "-e", f"{base}^{{commit}}").returncode != 0:
            return None
    tree = Path(tempfile.mkdtemp(prefix="agent-comms-job-"))
    tree.rmdir()
    if _git(folder, "worktree", "add", "-q", "--detach", str(tree), base).returncode != 0:
        return None
    CapsuleUnpacker(workspace_path=tree).apply(capsule, apply_workspace=True)
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "--no-verify", "--allow-empty", "-m", "sender state")
    return tree


def snapshot(folder: Path, limit_mb: int = 50) -> Optional[str]:
    """The sender's project as it is right now (tracked and new files, not ignored ones), so a
    machine without its own copy of the project can still work on it and send changes back."""
    files = _git(folder, "ls-files", "-z", "-co", "--exclude-standard")
    if files.returncode != 0:
        return None
    buf = io.BytesIO()
    total = 0
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name in filter(None, files.stdout.split("\0")):
            path = folder / name
            if not path.is_file() or path.is_symlink():
                continue
            total += path.stat().st_size
            if total > limit_mb * 1024 * 1024:
                return None
            tar.add(path, arcname=name, recursive=False)
    return base64.b64encode(buf.getvalue()).decode("ascii")


def _snapshot_tree(data: str) -> Optional[Path]:
    tree = Path(tempfile.mkdtemp(prefix="agent-comms-job-"))
    try:
        with tarfile.open(fileobj=io.BytesIO(base64.b64decode(data)), mode="r:gz") as tar:
            tar.extractall(tree, filter="data") if hasattr(tarfile, "data_filter") else tar.extractall(tree)
    except (tarfile.TarError, ValueError, OSError):
        shutil.rmtree(tree, ignore_errors=True)
        return None
    _git(tree, "init", "-q")
    _git(tree, "config", "core.autocrlf", "false")
    _git(tree, "add", "-A")
    _git(tree, "commit", "-q", "--no-verify", "--allow-empty", "-m", "sender state")
    return tree


STALE_TREE_SECONDS = 6 * 3600


def _clean_stale_trees(folder: Optional[Path] = None):
    """Throwaway copies left by jobs that were killed (reboot, cancel) would fill the disk."""
    now = time.time()
    for tree in Path(tempfile.gettempdir()).glob("agent-comms-job-*"):
        try:
            if now - tree.stat().st_mtime < STALE_TREE_SECONDS:
                continue
            for name in DEPENDENCY_DIRS:
                link = tree / name
                if link.is_symlink() or getattr(os.path, "isjunction", lambda _p: False)(link):
                    _remove_link(link)
            shutil.rmtree(tree, ignore_errors=True)
        except OSError:
            continue
    if folder and folder.is_dir():
        _git(folder, "worktree", "prune")


CPU_RECHECKS = 2
CPU_RECHECK_SECONDS = 10


def run(encoded: str) -> int:
    spec = json.loads(base64.b64decode(encoded).decode("utf-8"))
    if sys.platform == "win32":
        # The sender reads UTF-8; a cp1252 console would crash on the first unusual character.
        for stream in (sys.stdout, sys.stderr):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (AttributeError, ValueError):
                pass
    if spec.get("snapshot"):
        spec["snapshot_data"] = sys.stdin.read().strip()
    from agent_comms.fleet.runner import _Lock
    jobs_dir = config_manager.config_dir / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    marker = jobs_dir / f"incoming-{os.getpid()}.pid"
    for attempt in range(CPU_RECHECKS + 1):
        # Check and register in one step: jobs that arrive together must see each other.
        with _Lock(jobs_dir / "admit.lock"):
            state = capacity.check()
            if not state["busy"]:
                marker.touch()
                break
            if not state["reason"].startswith("CPU") or attempt == CPU_RECHECKS:
                print(f"BUSY: {state['reason']}")
                return BUSY_EXIT
        # CPU load comes in bursts of a few seconds (Providence's inference server); wait one out
        # here rather than bench the whole machine on the sender's side.
        time.sleep(CPU_RECHECK_SECONDS)
    try:
        _clean_stale_trees(Path(spec.get("folder") or "~").expanduser())
        return _run_here(spec)
    finally:
        marker.unlink(missing_ok=True)


DEPENDENCY_DIRS = ("node_modules", ".venv", "venv")


def _is_same_repo(dir1: Path, dir2: Path) -> bool:
    r1 = _git(dir1, "rev-parse", "--git-common-dir")
    r2 = _git(dir2, "rev-parse", "--git-common-dir")
    if r1.returncode != 0 or r2.returncode != 0:
        return False
    c1 = (dir1 / r1.stdout.strip()).resolve()
    c2 = (dir2 / r2.stdout.strip()).resolve()
    return c1 == c2


def _link_dir(src: Path, dst: Path) -> bool:
    try:
        if sys.platform == "win32":
            res = subprocess.run(["cmd", "/c", "mklink", "/J", str(dst), str(src.resolve())],
                                 capture_output=True, text=True)
            return res.returncode == 0
        else:
            os.symlink(str(src.resolve()), str(dst))
            return True
    except OSError:
        return False


def _remove_link(path: Path) -> None:
    try:
        if sys.platform == "win32":
            try:
                os.unlink(path)
            except OSError:
                os.rmdir(path)
        else:
            os.unlink(path)
    except OSError:
        pass


def _run_here(spec: Dict[str, Any]) -> int:
    folder = Path(spec.get("folder") or "~").expanduser()
    if not folder.is_dir():
        folder = Path.home()
    tree = _worktree(folder, spec.get("capsule"))
    copied = False
    if not tree and spec.get("snapshot_data"):
        tree = _snapshot_tree(spec["snapshot_data"])
        copied = tree is not None
    workdir = tree or folder
    cmd = [part.replace(FOLDER_TOKEN, str(workdir)) for part in spec["cmd"]]

    linked_dirs: list[Path] = []
    if tree and not copied and folder.is_dir() and _is_same_repo(folder, tree):
        for name in DEPENDENCY_DIRS:
            src = folder / name
            dst = tree / name
            if src.is_dir() and not os.path.lexists(dst):
                if _link_dir(src, dst):
                    linked_dirs.append(dst)

    try:
        before = _git(folder, "status", "--porcelain").stdout if tree else ""
        extra_env = {**(spec.get("env") or {}), **({"AGENT_COMMS_THROWAWAY": "1"} if tree else {})}
        output, code = _run(cmd, workdir, int(spec.get("timeout") or 1800), extra_env=extra_env or None,
                              job_id=spec.get("job_id"), env_from=spec.get("env_from"))
        if tree:
            print("(note: this helper worked in a throwaway copy without installed dependencies, build outputs or .env files; only source changes come back)")
        print(output)
        if tree and not copied and _git(folder, "status", "--porcelain").stdout != before:
            print(f"(warning: the helper also changed this machine's own copy at {folder}; those changes were left there)")

        if tree:
            for dst in linked_dirs:
                _remove_link(dst)
            linked_dirs.clear()

            exclude_args = [f":(exclude){name}" for name in DEPENDENCY_DIRS]
            _git(tree, "add", "-A", "--", ".", *exclude_args)
            patch = _git(tree, "diff", "--cached", "--binary", "HEAD").stdout
            if patch.strip():
                print(PATCH_START)
                print(patch, end="" if patch.endswith("\n") else "\n")
                print(PATCH_END)
        else:
            print("(note: worked in this machine's own copy of the project, so file changes stayed here)")
        return code
    finally:
        for dst in linked_dirs:
            _remove_link(dst)
        if tree:
            if copied:
                shutil.rmtree(tree, ignore_errors=True)
            else:
                _git(folder, "worktree", "remove", "--force", str(tree))


if __name__ == "__main__":
    sys.exit(run(sys.argv[1]))
