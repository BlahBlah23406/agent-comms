"""Tests for near-limit synchronous save + agent stop across Claude Code, Codex, and agy."""

import base64
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import MagicMock, patch

from agent_comms.fleet import install, statusline, tick


def _expected_capsule_id(agent: str, session_id: str) -> str:
    digest = hashlib.sha1(f"{agent}:{session_id}".encode("utf-8")).hexdigest()[:12]
    return f"chat-{digest}"


class TestLimitStop(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.home = Path(self._tmp.name)
        self.ac_dir = self.home / ".agent-comms"
        self.ac_dir.mkdir(parents=True, exist_ok=True)
        self.cwd = self.home / "project"
        self.cwd.mkdir()

    def tearDown(self):
        self._tmp.cleanup()

    def _run_tick(self, agent: str, payload: dict, now: float = 10000.0):
        """Invoke tick.main() against temp HOME with mocked Popen; returns (parsed_stdout, popen_mock)."""
        out = io.StringIO()
        raw = json.dumps(payload)
        proc = MagicMock()
        proc.wait.return_value = 0
        with patch.object(Path, "home", return_value=self.home), patch.dict(
            os.environ, {"AGENT_COMMS_NO_AGY_REFRESH": "1"}, clear=False
        ), patch.object(sys, "argv", ["tick.py", agent]), patch.object(
            sys, "stdin", io.StringIO(raw)
        ), patch.object(sys, "stdout", out), patch.object(
            tick.time, "time", return_value=now
        ), patch.object(tick.subprocess, "Popen", return_value=proc) as popen:
            tick.main()
        return json.loads(out.getvalue().strip()), popen, proc

    def test_claude_limits_json_at_96_saves_sync_and_stops(self):
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "claude": {
                    "used_percent": 96.0,
                    "window": "five_hour",
                    "resets_at": 20000,
                    "windows": {
                        "five_hour": {"used_percent": 96.0, "resets_at": 20000},
                        "seven_day": {"used_percent": 40.0, "resets_at": 90000},
                    },
                    "updated_at": 9995.0,
                }
            }),
            encoding="utf-8",
        )
        payload = {"session_id": "claude-sess-1", "cwd": str(self.cwd)}
        resp, popen, proc = self._run_tick("claude", payload, now=10000.0)

        self.assertEqual(popen.call_count, 1)
        proc.wait.assert_called_once()
        cmd = popen.call_args.args[0]
        self.assertIn("--force", cmd)
        self.assertIn("claude", cmd)
        saved_payload = json.loads(Path(cmd[-1]).read_text(encoding="utf-8"))
        self.assertEqual(saved_payload["near_limit"], "96% of the usage limit used")

        self.assertIs(resp.get("continue"), False)
        expected_cid = _expected_capsule_id("claude", "claude-sess-1")
        self.assertIn(expected_cid, resp.get("stopReason", ""))
        self.assertIn("agent-comms resume", resp.get("stopReason", ""))
        self.assertIn("96%", resp.get("stopReason", ""))

    def test_codex_transcript_at_96_saves_sync_and_requests_end_of_turn(self):
        transcript = self.home / "rollout.jsonl"
        transcript.write_text(
            json.dumps({
                "timestamp": "2026-12-05T21:32:22Z",
                "type": "event_msg",
                "payload": {
                    "type": "token_count",
                    "rate_limits": {
                        "primary": {"used_percent": 96.0, "window_minutes": 300, "resets_at": 25000},
                        "secondary": {"used_percent": 30.0, "window_minutes": 10080, "resets_at": 95000},
                    },
                },
            }) + "\n",
            encoding="utf-8",
        )
        payload = {
            "session_id": "codex-sess-1",
            "cwd": str(self.cwd),
            "transcript_path": str(transcript),
        }
        resp, popen, proc = self._run_tick("codex", payload, now=10000.0)

        self.assertEqual(popen.call_count, 1)
        proc.wait.assert_called_once()
        self.assertEqual(set(resp.keys()), {"continue", "stopReason"})
        self.assertIs(resp["continue"], False)
        self.assertIn("End this turn now without calling more tools", resp["stopReason"])
        self.assertIn("Tell the user: Near usage limit (96%", resp["stopReason"])
        expected_cid = _expected_capsule_id("codex", "codex-sess-1")
        self.assertIn(expected_cid, resp["stopReason"])
        self.assertIn("agent-comms resume", resp["stopReason"])

    def test_91_percent_saves_only_without_stopping(self):
        # Claude at 91% (>= default 90 save_at_percent, < default 95 stop_at_percent)
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "claude": {"used_percent": 91.0, "window": "five_hour", "resets_at": 20000, "updated_at": 9995.0}
            }),
            encoding="utf-8",
        )
        resp, popen, proc = self._run_tick("claude", {"session_id": "sess-91", "cwd": str(self.cwd)}, now=10000.0)
        self.assertEqual(resp, {})
        self.assertEqual(popen.call_count, 1)
        proc.wait.assert_called_once()

        # Codex at 91%
        transcript = self.home / "codex_91.jsonl"
        transcript.write_text(
            json.dumps({
                "type": "event_msg",
                "payload": {"type": "token_count", "rate_limits": {"primary": {"used_percent": 91.0, "resets_at": 20000}}},
            }) + "\n",
            encoding="utf-8",
        )
        resp2, popen2, _ = self._run_tick(
            "codex",
            {"session_id": "codex-91", "cwd": str(self.cwd), "transcript_path": str(transcript)},
            now=10000.0,
        )
        self.assertEqual(resp2, {})
        self.assertEqual(popen2.call_count, 1)

    def test_91_then_96_same_session_still_saves_and_stops_at_96(self):
        limits_file = self.ac_dir / "limits.json"
        limits_file.write_text(
            json.dumps({"claude": {"used_percent": 91.0, "window": "five_hour", "resets_at": 20000, "updated_at": 9995.0}}),
            encoding="utf-8",
        )
        payload = {"session_id": "sess-ramp", "cwd": str(self.cwd)}
        r1, p1, _ = self._run_tick("claude", payload, now=10000.0)
        self.assertEqual(r1, {})
        self.assertEqual(p1.call_count, 1)

        # 30 seconds later usage crosses stop_at_percent (95) -> must do fresh sync save AND stop.
        limits_file.write_text(
            json.dumps({"claude": {"used_percent": 96.0, "window": "five_hour", "resets_at": 20000, "updated_at": 10025.0}}),
            encoding="utf-8",
        )
        r2, p2, proc2 = self._run_tick("claude", payload, now=10030.0)
        self.assertEqual(p2.call_count, 1)
        proc2.wait.assert_called_once()
        self.assertIs(r2.get("continue"), False)

    def test_second_call_same_session_does_not_stop_again_but_new_window_does(self):
        limits_file = self.ac_dir / "limits.json"
        limits_file.write_text(
            json.dumps({"claude": {"used_percent": 96.0, "window": "five_hour", "resets_at": 20000, "updated_at": 9995.0}}),
            encoding="utf-8",
        )
        payload = {"session_id": "sess-once", "cwd": str(self.cwd)}

        first, p1, _ = self._run_tick("claude", payload, now=10000.0)
        self.assertIs(first.get("continue"), False)
        self.assertEqual(p1.call_count, 1)

        # Second call in same session + same window: user chose to continue -> no second stop.
        second, p2, _ = self._run_tick("claude", payload, now=10050.0)
        self.assertEqual(second, {})
        self.assertEqual(p2.call_count, 0)

        # Later, a NEW limit window (new resets_at) hits 96% -> stops again.
        limits_file.write_text(
            json.dumps({"claude": {"used_percent": 96.0, "window": "five_hour", "resets_at": 40000, "updated_at": 25000.0}}),
            encoding="utf-8",
        )
        third, p3, _ = self._run_tick("claude", payload, now=25005.0)
        self.assertIs(third.get("continue"), False)
        self.assertEqual(p3.call_count, 1)

    def test_stop_at_limit_false_never_stops(self):
        (self.ac_dir / "config.json").write_text(
            json.dumps({"stop_at_limit": False, "save_at_percent": 90, "stop_at_percent": 95}),
            encoding="utf-8",
        )
        (self.ac_dir / "limits.json").write_text(
            json.dumps({"claude": {"used_percent": 98.0, "window": "five_hour", "resets_at": 20000, "updated_at": 9995.0}}),
            encoding="utf-8",
        )
        resp, popen, _ = self._run_tick("claude", {"session_id": "sess-nostop", "cwd": str(self.cwd)}, now=10000.0)
        self.assertEqual(resp, {})
        self.assertEqual(popen.call_count, 1)

    def test_agy_post_invocation_stops_with_terminate_and_respects_model_group(self):
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "agy": {
                    "used_percent": 96.0,
                    "window": "gemini-weekly",
                    "resets_at": "2026-12-08T06:31:53Z",
                    "groups": {
                        "gemini": {
                            "used_percent": 96.0,
                            "window": "gemini-weekly",
                            "resets_at": "2026-12-08T06:31:53Z",
                            "windows": {"gemini-weekly": {"used_percent": 96.0, "resets_at": "2026-12-08T06:31:53Z"}},
                        },
                        "3p": {
                            "used_percent": 5.0,
                            "window": "3p-weekly",
                            "resets_at": "2026-12-09T03:16:55Z",
                            "windows": {"3p-weekly": {"used_percent": 5.0, "resets_at": "2026-12-09T03:16:55Z"}},
                        },
                    },
                    "updated_at": 9995.0,
                }
            }),
            encoding="utf-8",
        )

        # Seed recent periodic save so only a near-limit signal would trigger a save.
        (self.ac_dir / "saves.json").write_text(json.dumps({"agy-conv-3p": 9990.0}), encoding="utf-8")

        # Running a Claude model inside agy uses 3p group (5%) -> no save, no stop.
        r_3p, p_3p, proc_3p = self._run_tick(
            "agy",
            {
                "conversationId": "agy-conv-3p",
                "cwd": str(self.cwd),
                "modelName": "claude-opus-5-5",
                "hookEventName": "PostInvocation",
            },
            now=10000.0,
        )
        self.assertEqual(r_3p, {})
        self.assertEqual(p_3p.call_count, 0)
        proc_3p.wait.assert_not_called()

        # Legacy PostToolUse on agy cannot terminate -> saves, returns {}, does NOT latch stop.
        r_ptu, p_ptu, _ = self._run_tick(
            "agy",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.cwd),
                "modelName": "gemini-4-neon-high",
                "hookEventName": "PostToolUse",
            },
            now=10000.0,
        )
        self.assertEqual(r_ptu, {})
        self.assertEqual(p_ptu.call_count, 1)

        # PostInvocation on agy saves synchronously and emits agy's native terminate JSON.
        r_pi, p_pi, proc_pi = self._run_tick(
            "agy",
            {
                "conversationId": "agy-conv-1",
                "cwd": str(self.cwd),
                "modelName": "gemini-4-neon-high",
                "hookEventName": "PostInvocation",
            },
            now=10005.0,
        )
        self.assertEqual(p_pi.call_count, 1)
        proc_pi.wait.assert_called_once()
        self.assertEqual(r_pi.get("terminationBehavior"), "terminate")
        msg = r_pi["injectSteps"][0]["errorMessage"]["userMessage"]
        self.assertIn(_expected_capsule_id("agy", "agy-conv-1"), msg)
        self.assertIn("agent-comms resume", msg)

    def test_agy_transcript_resource_exhausted_stops(self):
        transcript = self.home / "agy_transcript.jsonl"
        transcript.write_text(
            json.dumps({"type": "ERROR", "userMessage": "RESOURCE_EXHAUSTED: Quota exhausted for model"}) + "\n",
            encoding="utf-8",
        )
        resp, popen, proc = self._run_tick(
            "agy",
            {
                "conversationId": "agy-exhausted-1",
                "cwd": str(self.cwd),
                "transcriptPath": str(transcript),
                "hookEventName": "PreInvocation",
            },
            now=10000.0,
        )
        self.assertEqual(popen.call_count, 1)
        proc.wait.assert_called_once()
        self.assertEqual(resp.get("terminationBehavior"), "terminate")
        self.assertIn("RESOURCE_EXHAUSTED", resp["injectSteps"][0]["errorMessage"]["userMessage"])

    def test_statusline_wrapper_records_limits_and_chains_original_command(self):
        script = Path(statusline.__file__).resolve()
        # A cross-platform chained command using sys.executable that echoes stdin model + marker.
        chain_code = "import json, sys; d = json.loads(sys.stdin.read()); print('ORIG:' + d['model']['display_name'])"
        chain_cmd = f'"{sys.executable}" -c "{chain_code}"'
        b64 = base64.urlsafe_b64encode(chain_cmd.encode("utf-8")).decode("ascii")

        stdin_payload = json.dumps({
            "session_id": "sl-sess-1",
            "model": {"display_name": "Opus"},
            "rate_limits": {
                "five_hour": {"used_percentage": 96.4, "resets_at": 1796524342},
                "seven_day": {"used_percentage": 42.0, "resets_at": 1796957702},
            },
        })

        env = dict(os.environ)
        env["HOME"] = str(self.home)
        env["USERPROFILE"] = str(self.home)
        res = subprocess.run(
            [sys.executable, str(script), "claude", "--chain-b64", b64],
            input=stdin_payload,
            capture_output=True,
            text=True,
            env=env,
            check=False,
        )
        self.assertEqual(res.returncode, 0, res.stderr)
        self.assertEqual(res.stdout.strip(), "ORIG:Opus")

        limits = json.loads((self.ac_dir / "limits.json").read_text(encoding="utf-8"))
        self.assertEqual(limits["claude"]["used_percent"], 96.4)
        self.assertEqual(limits["claude"]["window"], "five_hour")
        self.assertEqual(limits["claude"]["resets_at"], 1796524342)
        self.assertEqual(limits["claude"]["windows"]["seven_day"]["used_percent"], 42.0)

    def test_parse_agy_usage_json(self):
        sample = {
            "status": "SUCCESS",
            "command": {
                "name": "usage",
                "data": {
                    "groups": [
                        {
                            "name": "Gemini Models",
                            "buckets": [
                                {"id": "gemini-weekly", "window": "weekly", "remaining_fraction": 0.04, "reset_time": "2026-12-08T06:31:53Z"},
                                {"id": "gemini-5h", "window": "5h", "remaining_fraction": 0.85, "reset_time": "2026-12-06T01:30:09Z"},
                            ],
                        },
                        {
                            "name": "Claude and GPT models",
                            "buckets": [
                                {"id": "3p-weekly", "window": "weekly", "remaining_fraction": 0.95, "reset_time": "2026-12-09T03:16:55Z"},
                            ],
                        },
                    ]
                },
            },
        }
        entry = statusline.parse_agy_usage(sample)
        self.assertIsNotNone(entry)
        self.assertEqual(entry["used_percent"], 96.0)
        self.assertEqual(entry["groups"]["gemini"]["used_percent"], 96.0)
        self.assertEqual(entry["groups"]["3p"]["used_percent"], 5.0)

    def test_install_claude_chains_existing_statusline_idempotently(self):
        settings_path = self.home / ".claude" / "settings.json"
        settings_path.parent.mkdir(parents=True, exist_ok=True)
        settings_path.write_text(
            json.dumps({
                "model": "opus",
                "statusLine": {"type": "command", "command": "npx ccstatusline --compact", "padding": 2},
            }),
            encoding="utf-8",
        )

        install.install_claude(self.home, sys.executable)
        first = json.loads(settings_path.read_text(encoding="utf-8"))
        sl = first["statusLine"]
        self.assertEqual(sl["type"], "command")
        self.assertEqual(sl["padding"], 2)
        self.assertIn("statusline.py", sl["command"])
        self.assertIn("--chain-b64", sl["command"])
        self.assertEqual(install._extract_chained_statusline(sl["command"]), "npx ccstatusline --compact")

        # Re-installing must preserve the exact chained command without double-wrapping.
        install.install_claude(self.home, sys.executable)
        second = json.loads(settings_path.read_text(encoding="utf-8"))
        self.assertEqual(second["statusLine"], sl)

    def test_install_agy_registers_pre_and_post_invocation_and_bumps_version(self):
        hooks_path = self.home / ".gemini" / "config" / "hooks.json"
        hooks_path.parent.mkdir(parents=True, exist_ok=True)
        hooks_path.write_text(json.dumps({"other-hook": {"PreToolUse": []}}), encoding="utf-8")

        with patch.object(install.subprocess, "run"):
            install.install_agy(self.home, sys.executable, "test-host")

        data = json.loads(hooks_path.read_text(encoding="utf-8"))
        self.assertIn("other-hook", data)
        ac = data["agent-comms"]
        self.assertIn("Stop", ac)
        self.assertIn("PreInvocation", ac)
        self.assertIn("PostInvocation", ac)
        self.assertIn("tick.py", ac["PostInvocation"][0]["command"])
        self.assertIn("tick.py", ac["PreInvocation"][0]["command"])
        self.assertGreaterEqual(install.INSTALL_VERSION, 8)


if __name__ == "__main__":
    unittest.main()
