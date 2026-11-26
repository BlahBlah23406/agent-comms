import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_comms.config import config_manager
from agent_comms.fleet import remote, runner


def _git_init(path: Path) -> None:
    subprocess.run(
        ["git", "-c", "user.name=agent-comms", "-c", "user.email=agent-comms@localhost", "-C", str(path), "init", "-q"],
        check=True,
    )
    subprocess.run(
        ["git", "-c", "user.name=agent-comms", "-c", "user.email=agent-comms@localhost", "-C", str(path), "config", "user.name", "agent-comms"],
        check=True,
    )
    subprocess.run(
        ["git", "-c", "user.name=agent-comms", "-c", "user.email=agent-comms@localhost", "-C", str(path), "config", "user.email", "agent-comms@localhost"],
        check=True,
    )


class TestRemoteAssets(unittest.TestCase):

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agent_comms_test_remote_assets_")).resolve()
        self._saved_helper_env = os.environ.pop(runner.HELPER_ENV, None)
        self._saved_throwaway_env = os.environ.pop("AGENT_COMMS_THROWAWAY", None)

    def tearDown(self):
        if self._saved_helper_env is not None:
            os.environ[runner.HELPER_ENV] = self._saved_helper_env
        else:
            os.environ.pop(runner.HELPER_ENV, None)

        if self._saved_throwaway_env is not None:
            os.environ["AGENT_COMMS_THROWAWAY"] = self._saved_throwaway_env
        else:
            os.environ.pop("AGENT_COMMS_THROWAWAY", None)

        if self.temp_dir.exists():
            shutil.rmtree(self.temp_dir, ignore_errors=True)

    @unittest.skipIf(sys.platform == "win32", "Symlink tests skipped on Windows")
    def test_dependency_folder_linked_into_tree_and_not_in_patch_and_survives_cleanup(self):
        repo_dir = self.temp_dir / "repo"
        repo_dir.mkdir()
        _git_init(repo_dir)

        # Create tracked file
        src_file = repo_dir / "src.py"
        src_file.write_text("before\n", encoding="utf-8")

        # Create ignored dependency folders: node_modules, .venv, and a .gitignore
        (repo_dir / ".gitignore").write_text("node_modules/\n.venv/\n", encoding="utf-8")
        nm = repo_dir / "node_modules"
        nm.mkdir()
        (nm / "dep.txt").write_text("package data\n", encoding="utf-8")
        venv = repo_dir / ".venv"
        venv.mkdir()
        (venv / "pyvenv.cfg").write_text("home = /bin\n", encoding="utf-8")

        remote._git(repo_dir, "add", "src.py", ".gitignore", check=True)
        remote._git(repo_dir, "commit", "-m", "init", check=True)

        # Create a real git worktree
        tree_dir = self.temp_dir / "tree"
        remote._git(repo_dir, "worktree", "add", "-q", "--detach", str(tree_dir), "HEAD", check=True)

        # Helper command: verify node_modules and .venv exist, verify AGENT_COMMS_THROWAWAY=1, edit src.py
        helper_code = (
            "import os, pathlib, sys; "
            "assert (pathlib.Path('node_modules') / 'dep.txt').read_text() == 'package data\\n'; "
            "assert (pathlib.Path('.venv') / 'pyvenv.cfg').is_file(); "
            "assert os.environ.get('AGENT_COMMS_THROWAWAY') == '1'; "
            "pathlib.Path('src.py').write_text('after\\n'); "
            "print('helper executed successfully')"
        )
        spec = {
            "cmd": [sys.executable, "-c", helper_code],
            "folder": str(repo_dir),
            "capsule": "test-capsule",
        }

        buf = io.StringIO()
        with patch.object(remote, "_worktree", return_value=tree_dir):
            with redirect_stdout(buf):
                code = remote._run_here(spec)

        output = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn("helper executed successfully", output)

        # Real node_modules and .venv survive cleanup
        self.assertTrue(nm.exists())
        self.assertEqual((nm / "dep.txt").read_text(encoding="utf-8"), "package data\n")
        self.assertTrue(venv.exists())
        self.assertEqual((venv / "pyvenv.cfg").read_text(encoding="utf-8"), "home = /bin\n")

        # Worktree was cleaned up
        self.assertFalse(tree_dir.exists())

        # Check patch: contains src.py, does NOT contain node_modules or .venv
        self.assertIn(remote.PATCH_START, output)
        patch_text = output.split(remote.PATCH_START)[1].split(remote.PATCH_END)[0]
        self.assertIn("diff --git a/src.py b/src.py", patch_text)
        self.assertNotIn("node_modules", patch_text)
        self.assertNotIn(".venv", patch_text)

    def test_oversized_patch_not_applied(self):
        workspace = self.temp_dir / "workspace"
        workspace.mkdir()
        _git_init(workspace)
        target = workspace / "data.txt"
        target.write_text("initial\n", encoding="utf-8")
        remote._git(workspace, "add", "data.txt", check=True)
        remote._git(workspace, "commit", "-m", "init", check=True)

        target.write_text("updated\n", encoding="utf-8")
        diff = remote._git(workspace, "diff", "--", "data.txt", check=True).stdout
        target.write_text("initial\n", encoding="utf-8")

        # Create an oversized patch: 2 MB
        filler = "# " + ("x" * 100) + "\n"
        multiplier = (2 * 1024 * 1024) // len(filler) + 1
        large_patch = diff + (filler * multiplier)
        output = f"Helper summary\n{remote.PATCH_START}\n{large_patch}\n{remote.PATCH_END}\nDone"

        with patch.object(config_manager, "config_dir", self.temp_dir), \
             patch.object(runner, "PATCH_LIMIT_MB", 1):
            result = runner._take_patch({"id": "oversized-job", "cwd": str(workspace)}, output)

        # Patch should NOT be applied
        self.assertEqual(target.read_text(encoding="utf-8"), "initial\n")
        # Patch should be saved
        saved_patch = self.temp_dir / "jobs" / "oversized-job.patch"
        self.assertTrue(saved_patch.exists())
        self.assertIn(filler, saved_patch.read_text(encoding="utf-8"))
        # Message should mention size, why it wasn't applied, and where it was saved
        self.assertIn("(the helper's patch is 2 MB, which usually means build output that isn't in .gitignore was included; not applied, saved at ", result)

    def test_lockfile_note_appended(self):
        workspace = self.temp_dir / "workspace"
        workspace.mkdir()
        _git_init(workspace)

        pkg = workspace / "package.json"
        pkg.write_text('{"name": "app", "version": "1.0.0"}\n', encoding="utf-8")
        lock = workspace / "pnpm-lock.yaml"
        lock.write_text("lockfileVersion: 5.4\n", encoding="utf-8")
        other = workspace / "index.js"
        other.write_text("console.log('hi');\n", encoding="utf-8")

        remote._git(workspace, "add", "-A", check=True)
        remote._git(workspace, "commit", "-m", "init", check=True)

        # Modify package.json, pnpm-lock.yaml, and index.js
        pkg.write_text('{"name": "app", "version": "1.0.1"}\n', encoding="utf-8")
        lock.write_text("lockfileVersion: 5.4\npackages:\n", encoding="utf-8")
        other.write_text("console.log('updated');\n", encoding="utf-8")

        diff = remote._git(workspace, "diff", check=True).stdout
        # Reset files to initial
        pkg.write_text('{"name": "app", "version": "1.0.0"}\n', encoding="utf-8")
        lock.write_text("lockfileVersion: 5.4\n", encoding="utf-8")
        other.write_text("console.log('hi');\n", encoding="utf-8")

        output = f"Helper summary\n{remote.PATCH_START}\n{diff}\n{remote.PATCH_END}\nDone"

        with patch.object(config_manager, "config_dir", self.temp_dir):
            result = runner._take_patch({"id": "lockfile-job", "cwd": str(workspace)}, output)

        self.assertEqual(pkg.read_text(encoding="utf-8"), '{"name": "app", "version": "1.0.1"}\n')
        self.assertIn("file changes from the helper were applied to this project", result)
        self.assertIn(
            "(the helper changed dependencies (package.json, pnpm-lock.yaml); install them on this machine, e.g. npm install, before building or running)",
            result,
        )
        self.assertNotIn("index.js", result.split("the helper changed dependencies (")[1].split(")")[0])

    def test_throwaway_note_printed(self):
        repo_dir = self.temp_dir / "repo_throwaway"
        repo_dir.mkdir()
        _git_init(repo_dir)
        (repo_dir / "file.txt").write_text("content\n", encoding="utf-8")
        remote._git(repo_dir, "add", "file.txt", check=True)
        remote._git(repo_dir, "commit", "-m", "init", check=True)

        tree_dir = self.temp_dir / "tree_throwaway"
        remote._git(repo_dir, "worktree", "add", "-q", "--detach", str(tree_dir), "HEAD", check=True)

        spec = {
            "cmd": [sys.executable, "-c", "import os; print('AGENT_COMMS_THROWAWAY=' + os.environ.get('AGENT_COMMS_THROWAWAY', 'none'))"],
            "folder": str(repo_dir),
            "capsule": "test-capsule",
        }

        buf = io.StringIO()
        with patch.object(remote, "_worktree", return_value=tree_dir):
            with redirect_stdout(buf):
                code = remote._run_here(spec)

        output = buf.getvalue()
        self.assertEqual(code, 0)
        self.assertIn(
            "(note: this helper worked in a throwaway copy without installed dependencies, build outputs or .env files; only source changes come back)",
            output,
        )
        self.assertIn("AGENT_COMMS_THROWAWAY=1", output)

        # When tree is None (working in machine's own copy)
        buf2 = io.StringIO()
        spec_local = {
            "cmd": [sys.executable, "-c", "import os; print('AGENT_COMMS_THROWAWAY=' + os.environ.get('AGENT_COMMS_THROWAWAY', 'none'))"],
            "folder": str(repo_dir),
        }
        with patch.object(remote, "_worktree", return_value=None):
            with redirect_stdout(buf2):
                code2 = remote._run_here(spec_local)

        output2 = buf2.getvalue()
        self.assertEqual(code2, 0)
        self.assertNotIn(
            "(note: this helper worked in a throwaway copy without installed dependencies, build outputs or .env files; only source changes come back)",
            output2,
        )
        self.assertIn("(note: worked in this machine's own copy of the project, so file changes stayed here)", output2)
        self.assertIn("AGENT_COMMS_THROWAWAY=none", output2)

    def test_crlf_patch_retry_whitespace(self):
        workspace = self.temp_dir / "workspace_crlf"
        workspace.mkdir()
        _git_init(workspace)
        target = workspace / "foo.txt"
        target.write_bytes(b"line1\nline2\n")
        remote._git(workspace, "add", "foo.txt", check=True)
        remote._git(workspace, "commit", "-m", "init", check=True)

        patch_content = (
            "diff --git a/foo.txt b/foo.txt\r\n"
            "--- a/foo.txt\r\n"
            "+++ b/foo.txt\r\n"
            "@@ -1,2 +1,2 @@\r\n"
            " line1\r\n"
            "-line2\r\n"
            "+line2 modified\r\n"
        )
        output = f"Helper output\n{remote.PATCH_START}\n{patch_content}{remote.PATCH_END}\nDone"

        with patch.object(config_manager, "config_dir", self.temp_dir):
            result = runner._take_patch({"id": "crlf-job", "cwd": str(workspace)}, output)

        self.assertIn("file changes from the helper were applied to this project", result)
        self.assertEqual(target.read_bytes(), b"line1\nline2 modified\r\n")


class TestStaleTrees(unittest.TestCase):
    @unittest.skipIf(sys.platform == "win32", "uses a symlink")
    def test_old_trees_removed_but_linked_folders_survive(self):
        import os
        import time as _time
        base = Path(tempfile.mkdtemp())
        real = base / "real_node_modules"
        real.mkdir()
        (real / "dep.js").write_text("x")
        with patch.object(remote.tempfile, "gettempdir", return_value=str(base)):
            old = base / "agent-comms-job-old"
            new = base / "agent-comms-job-new"
            for tree in (old, new):
                tree.mkdir()
                os.symlink(real, tree / "node_modules")
            past = _time.time() - remote.STALE_TREE_SECONDS - 60
            os.utime(old, (past, past))
            remote._clean_stale_trees()
        self.assertFalse(old.exists())
        self.assertTrue(new.exists())
        self.assertTrue((real / "dep.js").exists())

    def test_remote_prompt_forbids_installing(self):
        self.assertIn("never run a package installer", runner.REMOTE_NOTE)


if __name__ == "__main__":
    unittest.main()
