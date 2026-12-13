"""Subprocess fail-open tests for all installed chat hooks (tick, autosave, statusline).

Every test runs against an isolated temporary HOME directory and NEVER touches the real ~/.agent-comms.
"""

import base64
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_comms.fleet import install, statusline, tick

TICK_SCRIPT = Path(tick.__file__).resolve()
STATUSLINE_SCRIPT = Path(statusline.__file__).resolve()


def _base_env(home: Path, extra=None):
    env = dict(os.environ)
    env["HOME"] = str(home)
    env["USERPROFILE"] = str(home)
    env["AGENT_COMMS_NO_AGY_REFRESH"] = "1"
    env["AGENT_COMMS_AUTO_SYNC"] = "false"
    env["AGENT_COMMS_STORAGE_URL"] = ""
    env["AGENT_COMMS_RELAY_URL"] = ""
    env["AGENT_COMMS_RELAY"] = ""
    env["AGENT_COMMS_CLOUD_PROVIDER"] = ""
    env.pop("AGENT_COMMS_HELPER", None)
    if extra:
        env.update(extra)
    return env


def _tick_cmd(agent: str):
    return [sys.executable, str(TICK_SCRIPT), agent]


def _autosave_cmd(agent: str):
    return [sys.executable, "-m", "agent_comms.cli", "autosave", "--agent", agent]


def _statusline_cmd(chain_cmd: str = ""):
    cmd = [sys.executable, str(STATUSLINE_SCRIPT), "claude"]
    if chain_cmd:
        encoded = base64.urlsafe_b64encode(chain_cmd.encode("utf-8")).decode("ascii")
        cmd.extend(["--chain-b64", encoded])
    return cmd


class TestHookFailsafe(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.ac_dir = self.home / ".agent-comms"
        self.cwd = self.home / "workspace"
        self.cwd.mkdir(parents=True, exist_ok=True)

    def tearDown(self):
        # Ensure any read-only permissions set during tests are restored before cleanup.
        for root, dirs, files in os.walk(self.home):
            for name in files:
                try:
                    os.chmod(Path(root) / name, 0o644)
                except OSError:
                    pass
            for name in dirs:
                try:
                    os.chmod(Path(root) / name, 0o755)
                except OSError:
                    pass
        try:
            os.chmod(self.home, 0o755)
        except OSError:
            pass
        self._tmp.cleanup()

    def _seed_clean_config(self, overrides=None):
        self.ac_dir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "install_version": install.INSTALL_VERSION,
            "capsule_titler": "off",
            "auto_sync_storage": False,
        }
        if overrides:
            cfg.update(overrides)
        (self.ac_dir / "config.json").write_text(json.dumps(cfg), encoding="utf-8")

    def _run_hook(self, cmd, stdin_bytes: bytes, extra_env=None, timeout: float = 10.0):
        t0 = time.monotonic()
        res = subprocess.run(
            cmd,
            input=stdin_bytes,
            capture_output=True,
            env=_base_env(self.home, extra_env),
            timeout=timeout,
            check=False,
        )
        return res, time.monotonic() - t0

    def test_empty_malformed_nondict_and_binary_stdin_fail_open(self):
        self._seed_clean_config()
        bad_inputs = [
            b"",
            b"   \n\t  ",
            b"{not valid json",
            b"[]",
            b"null",
            b"42",
            b'"just a string"',
            b"\xff\xfe\x00\x80{bad-utf8",
        ]
        for raw in bad_inputs:
            for agent in ("claude", "codex", "agy"):
                with self.subTest(hook="tick", agent=agent, raw=raw[:16]):
                    res, elapsed = self._run_hook(_tick_cmd(agent), raw)
                    self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
                    self.assertEqual(json.loads(res.stdout.decode("utf-8")), {})
                    self.assertLess(elapsed, 5.0)
            with self.subTest(hook="statusline", raw=raw[:16]):
                res, elapsed = self._run_hook(_statusline_cmd(), raw)
                self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
                self.assertLess(elapsed, 5.0)

        # Exercise Stop hook CLI (autosave) across representative malformed/empty/binary/non-dict inputs.
        for agent, raw in (
            ("claude", b""),
            ("codex", b"{broken json"),
            ("agy", b"[]"),
            ("claude", b"\xff\xfe\x00\x80bad"),
        ):
            with self.subTest(hook="autosave", agent=agent, raw=raw[:16]):
                res, elapsed = self._run_hook(_autosave_cmd(agent), raw)
                self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
                self.assertEqual(json.loads(res.stdout.decode("utf-8")), {})
                self.assertLess(elapsed, 8.0)

    def test_missing_and_corrupt_state_files_fail_open(self):
        # 1. Completely missing ~/.agent-comms (no config.json, no limits.json).
        payload = json.dumps({"session_id": "s-miss", "cwd": str(self.cwd)}).encode("utf-8")
        for agent in ("claude", "codex", "agy"):
            res, _ = self._run_hook(_tick_cmd(agent), payload)
            self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(res.stdout.decode("utf-8")), {})

        res_sl, _ = self._run_hook(_statusline_cmd(), b'{"rate_limits":{"five_hour":{"used_percentage":10}}}')
        self.assertEqual(res_sl.returncode, 0)

        # 2. Corrupt JSON, wrong root types, NaN/Inf, and invalid UTF-8 in all state files.
        self.ac_dir.mkdir(parents=True, exist_ok=True)
        (self.ac_dir / "config.json").write_bytes(b"\xff{corrupt config")
        (self.ac_dir / "limits.json").write_text(
            '{"claude": {"used_percent": NaN, "windows": {"five_hour": {"used_percent": Infinity}}}}',
            encoding="utf-8",
        )
        (self.ac_dir / "saves.json").write_text('{"s-corrupt": "not-a-float", "limit:s-corrupt": []}', encoding="utf-8")
        (self.ac_dir / "limit_stops.json").write_text("[]", encoding="utf-8")
        (self.ac_dir / "turns.json").write_text('{"s-corrupt": "bad-int"}', encoding="utf-8")

        corrupt_payload = json.dumps({
            "session_id": "s-corrupt",
            "cwd": str(self.cwd),
            "prompt": "Check resilience",
        }).encode("utf-8")

        for agent in ("claude", "codex", "agy"):
            res_t, _ = self._run_hook(_tick_cmd(agent), corrupt_payload)
            self.assertEqual(res_t.returncode, 0, res_t.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(res_t.stdout.decode("utf-8")), {})

        res_a, _ = self._run_hook(_autosave_cmd("claude"), corrupt_payload)
        self.assertEqual(res_a.returncode, 0, res_a.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_a.stdout.decode("utf-8")), {})

        res_s, _ = self._run_hook(
            _statusline_cmd(),
            b'{"rate_limits": {"five_hour": {"used_percentage": "NaN", "utilization": "Infinity"}}}',
        )
        self.assertEqual(res_s.returncode, 0)

    def test_unwritable_agent_comms_dir_fails_open(self):
        if os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0):
            self.skipTest("chmod read-only test requires non-root POSIX")

        # Case A: ~/.agent-comms is read-only with limits at 98% -> tick & statusline must fail open with {}.
        self.ac_dir.mkdir(parents=True, exist_ok=True)
        (self.ac_dir / "config.json").write_text(
            json.dumps({"install_version": install.INSTALL_VERSION, "capsule_titler": "off"}),
            encoding="utf-8",
        )
        (self.ac_dir / "limits.json").write_text(
            json.dumps({"claude": {"used_percent": 98.0, "window": "five_hour", "updated_at": time.time()}}),
            encoding="utf-8",
        )
        (self.ac_dir / "turns.json").write_text("{}", encoding="utf-8")
        capsules_dir = self.ac_dir / "capsules"
        capsules_dir.mkdir(exist_ok=True)

        os.chmod(self.ac_dir / "turns.json", 0o444)
        os.chmod(self.ac_dir / "limits.json", 0o444)
        os.chmod(capsules_dir, 0o555)
        os.chmod(self.ac_dir, 0o555)

        payload = json.dumps({"session_id": "ro-sess", "cwd": str(self.cwd), "prompt": "Work"}).encode("utf-8")

        res_tick, _ = self._run_hook(_tick_cmd("claude"), payload)
        self.assertEqual(res_tick.returncode, 0, res_tick.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_tick.stdout.decode("utf-8")), {})

        res_sl, _ = self._run_hook(
            _statusline_cmd(),
            b'{"rate_limits": {"five_hour": {"used_percentage": 55.0}}}',
        )
        self.assertEqual(res_sl.returncode, 0, res_sl.stderr.decode("utf-8", "replace"))

        res_auto, _ = self._run_hook(_autosave_cmd("claude"), payload)
        self.assertEqual(res_auto.returncode, 0, res_auto.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_auto.stdout.decode("utf-8")), {})

        # Restore perms and test Case B: ~/.agent-comms is a regular file (not a directory) for tick & statusline.
        os.chmod(self.ac_dir, 0o755)
        os.chmod(capsules_dir, 0o755)
        os.chmod(self.ac_dir / "turns.json", 0o644)
        os.chmod(self.ac_dir / "limits.json", 0o644)
        for p in sorted(self.ac_dir.rglob("*"), reverse=True):
            p.unlink() if p.is_file() else p.rmdir()
        self.ac_dir.rmdir()
        self.ac_dir.write_text("not a directory", encoding="utf-8")

        res_tick_file, _ = self._run_hook(_tick_cmd("claude"), payload)
        self.assertEqual(res_tick_file.returncode, 0, res_tick_file.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_tick_file.stdout.decode("utf-8")), {})

        res_sl_file, _ = self._run_hook(
            _statusline_cmd(),
            b'{"rate_limits": {"five_hour": {"used_percentage": 55.0}}}',
        )
        self.assertEqual(res_sl_file.returncode, 0)

    def test_huge_non_utf8_and_missing_transcripts_fail_open_fast(self):
        self._seed_clean_config()

        # 1. Huge (~6 MB) transcript containing non-UTF8 bytes.
        huge = self.home / "huge_transcript.jsonl"
        filler = (json.dumps({"type": "assistant", "message": {"role": "assistant", "content": [{"type": "text", "text": "a" * 4000}]}}) + "\n").encode("utf-8")
        with open(huge, "wb") as f:
            f.write(b'{"type":"user","message":{"role":"user","content":"Initial goal"}}\n')
            for _ in range(1500):
                f.write(filler)
            f.write(b"\xff\xfe\x80\x81not-utf8-line\n")
            f.write(b'{"type":"assistant","message":{"role":"assistant","content":[{"type":"text","text":"Latest reply."}]}}\n')

        huge_payload = json.dumps({
            "session_id": "huge-sub-1",
            "cwd": str(self.cwd),
            "transcript_path": str(huge),
        }).encode("utf-8")

        res_t, t_elapsed = self._run_hook(_tick_cmd("claude"), huge_payload)
        self.assertEqual(res_t.returncode, 0, res_t.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_t.stdout.decode("utf-8")), {})
        self.assertLess(t_elapsed, 4.0)

        res_a, a_elapsed = self._run_hook(_autosave_cmd("claude"), huge_payload)
        self.assertEqual(res_a.returncode, 0, res_a.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_a.stdout.decode("utf-8")), {})
        self.assertLess(a_elapsed, 5.0)

        # 2. Missing transcript, directory-as-transcript, and NUL-byte transcript path.
        for label, bad_path in (
            ("missing", str(self.home / "does_not_exist.jsonl")),
            ("directory", str(self.cwd)),
            ("nul_byte", "bad\x00path.jsonl"),
        ):
            payload = json.dumps({
                "session_id": f"bad-t-{label}",
                "cwd": str(self.cwd),
                "transcript_path": bad_path,
            }).encode("utf-8")
            with self.subTest(label=label):
                rt, _ = self._run_hook(_tick_cmd("claude"), payload)
                self.assertEqual(rt.returncode, 0, rt.stderr.decode("utf-8", "replace"))
                self.assertEqual(json.loads(rt.stdout.decode("utf-8")), {})

                ra, _ = self._run_hook(_autosave_cmd("claude"), payload)
                self.assertEqual(ra.returncode, 0, ra.stderr.decode("utf-8", "replace"))
                self.assertEqual(json.loads(ra.stdout.decode("utf-8")), {})

    def test_slow_storage_server_does_not_block_autosave_hook(self):
        # Local TCP server that accepts connections and intentionally hangs without responding.
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind(("127.0.0.1", 0))
        port = srv.getsockname()[1]
        srv.listen(5)
        stop_evt = threading.Event()
        accepted = []

        def _accept_and_hang():
            srv.settimeout(0.2)
            while not stop_evt.is_set():
                try:
                    conn, _ = srv.accept()
                    accepted.append(conn)
                except socket.timeout:
                    continue
                except OSError:
                    break

        t = threading.Thread(target=_accept_and_hang, daemon=True)
        t.start()
        try:
            self._seed_clean_config({
                "auto_sync_storage": True,
                "storage_server_url": f"http://127.0.0.1:{port}",
            })
            payload = json.dumps({
                "session_id": "slow-srv-sess",
                "cwd": str(self.cwd),
                "prompt": "Verify slow storage does not stall stop hook",
                "last_assistant_message": "Done.",
            }).encode("utf-8")
            # Override AGENT_COMMS_AUTO_SYNC/STORAGE_URL so config.json's slow server is actually used.
            extra_env = {
                "AGENT_COMMS_AUTO_SYNC": "true",
                "AGENT_COMMS_STORAGE_URL": f"http://127.0.0.1:{port}",
            }
            res, elapsed = self._run_hook(_autosave_cmd("claude"), payload, extra_env=extra_env, timeout=9.0)
            self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
            self.assertEqual(json.loads(res.stdout.decode("utf-8")), {})
            # Must finish well below the 10s urllib upload timeout.
            self.assertLess(elapsed, 6.5)
            # Local capsule must still have been persisted before the network timeout.
            saved = list((self.ac_dir / "capsules").glob("*.json"))
            self.assertEqual(len(saved), 1)
        finally:
            stop_evt.set()
            srv.close()
            for conn in accepted:
                try:
                    conn.close()
                except OSError:
                    pass
            t.join(timeout=1.0)

    def test_windows_paths_and_cp1252_console_encoding(self):
        self._seed_clean_config()
        cp1252_env = {"PYTHONIOENCODING": "cp1252"}

        # Payload with Windows paths and non-cp1252 Unicode characters (⚠, ·, 日本語, emoji).
        win_payload = json.dumps({
            "session_id": "win-cp1252-sess",
            "cwd": r"C:\Users\shaya\café\My Project ⚠",
            "prompt": "Fix Windows hook · 日本語 · 🚀",
            "last_assistant_message": "Handled cp1252 cleanly ✓",
            "transcript_path": r"\\fileserver\share\missing\transcript.jsonl",
        }, ensure_ascii=False).encode("utf-8")

        for agent in ("claude", "codex", "agy"):
            with self.subTest(hook="tick", agent=agent):
                res, _ = self._run_hook(_tick_cmd(agent), win_payload, extra_env=cp1252_env)
                self.assertEqual(res.returncode, 0, res.stderr.decode("utf-8", "replace"))
                self.assertEqual(json.loads(res.stdout.decode("ascii")), {})

        res_auto, _ = self._run_hook(_autosave_cmd("claude"), win_payload, extra_env=cp1252_env)
        self.assertEqual(res_auto.returncode, 0, res_auto.stderr.decode("utf-8", "replace"))
        self.assertEqual(json.loads(res_auto.stdout.decode("ascii")), {})

        # Also test tick emitting a stop response containing non-cp1252 chars under PYTHONIOENCODING=cp1252.
        sys_t = self.home / "win_stop.jsonl"
        sys_t.write_text(
            json.dumps({
                "type": "system",
                "subtype": "informational",
                "content": "⚠ Usage limit reached · resets soon",
            }, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        stop_payload = json.dumps({
            "session_id": "win-stop-sess",
            "cwd": str(self.cwd),
            "transcript_path": str(sys_t),
        }).encode("utf-8")
        res_stop, _ = self._run_hook(_tick_cmd("claude"), stop_payload, extra_env=cp1252_env)
        self.assertEqual(res_stop.returncode, 0, res_stop.stderr.decode("utf-8", "replace"))
        stop_json = json.loads(res_stop.stdout.decode("ascii"))
        self.assertIs(stop_json.get("continue"), False)

        # statusline with UTF-8 non-cp1252 JSON under cp1252 console.
        sl_payload = json.dumps({
            "session_id": "win-sl",
            "model": {"display_name": "Opus · 日本語"},
            "rate_limits": {"five_hour": {"used_percentage": 22.5, "resets_at": 1799999999}},
        }, ensure_ascii=False).encode("utf-8")
        res_sl, _ = self._run_hook(_statusline_cmd(), sl_payload, extra_env=cp1252_env)
        self.assertEqual(res_sl.returncode, 0, res_sl.stderr.decode("utf-8", "replace"))

    def test_statusline_failing_and_slow_chained_command_fails_open(self):
        # Failing chained command (non-zero exit) -> statusline still exits 0 and records limits.
        failing_chain = f'"{sys.executable}" -c "import sys; sys.exit(42)"'
        sl_payload = json.dumps({
            "session_id": "sl-fail-chain",
            "rate_limits": {"five_hour": {"used_percentage": 33.0, "resets_at": 1799999999}},
        }).encode("utf-8")
        res, elapsed = self._run_hook(_statusline_cmd(failing_chain), sl_payload)
        self.assertEqual(res.returncode, 0)
        self.assertLess(elapsed, 5.0)
        limits = json.loads((self.ac_dir / "limits.json").read_text(encoding="utf-8"))
        self.assertEqual(limits["claude"]["used_percent"], 33.0)

        # Hanging chained command respects timeout and returns 0.
        slow_chain = f'"{sys.executable}" -c "import time; time.sleep(10)"'
        t0 = time.monotonic()
        rc = statusline.run_chained_command(slow_chain, b"{}", timeout=0.3)
        self.assertEqual(rc, 0)
        self.assertLess(time.monotonic() - t0, 2.0)

        # --refresh-agy with empty PATH (agy missing) exits 0 fast.
        res_agy, elapsed_agy = self._run_hook(
            [sys.executable, str(STATUSLINE_SCRIPT), "--refresh-agy"],
            b"",
            extra_env={"PATH": ""},
        )
        self.assertEqual(res_agy.returncode, 0)
        self.assertLess(elapsed_agy, 4.0)

    def test_unexpected_internal_exception_fails_open(self):
        out = io.StringIO()
        with patch.object(tick, "_main", side_effect=RuntimeError("unexpected crash")), patch.object(
            sys, "stdout", out
        ):
            tick.main()
        self.assertEqual(json.loads(out.getvalue().strip()), {})

        with patch.object(statusline, "_main", side_effect=RuntimeError("unexpected crash")):
            self.assertEqual(statusline.main([]), 0)


if __name__ == "__main__":
    unittest.main()
