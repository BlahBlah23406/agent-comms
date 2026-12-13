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

    def test_false_positive_tool_output_and_prose_do_not_stop(self):
        """Tool output, user/assistant prose, and non-limit entries containing limit phrases must NEVER stop."""
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "claude": {
                    "used_percent": 67.0,
                    "window": "seven_day",
                    "resets_at": 1797332400,
                    "windows": {
                        "five_hour": {"used_percent": 8.0, "resets_at": 1797213000},
                        "seven_day": {"used_percent": 67.0, "resets_at": 1797332400},
                    },
                    "updated_at": 9995.0,
                }
            }),
            encoding="utf-8",
        )
        (self.ac_dir / "saves.json").write_text(json.dumps({"sess-fp": 9990.0}), encoding="utf-8")

        cases = [
            # Claude tool_result containing warning text (e.g. reading tick.py or test files)
            ("claude", {
                "type": "user",
                "message": {
                    "role": "user",
                    "content": [{"type": "tool_result", "tool_use_id": "t1", "content": "approaching usage limit"}],
                },
            }),
            # Claude api-request-blob carrying tool_result or prompt text
            ("claude", {
                "type": "api-request-blob",
                "message": {"role": "user", "content": [{"type": "text", "text": "Usage limit reached; approaching usage limit"}]},
            }),
            # Ordinary user prose starting with warning phrase
            ("claude", {
                "type": "user",
                "message": {"role": "user", "content": "approaching usage limit — please fix tick.py"},
            }),
            # Ordinary assistant prose (not isApiErrorMessage)
            ("claude", {
                "type": "assistant",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Usage limit reached is the phrase matched by WARNINGS."}]},
            }),
            # Claude stop_hook_summary / away_summary
            ("claude", {
                "type": "system",
                "subtype": "away_summary",
                "content": "Usage limit reached in earlier turn; continuing.",
            }),
            # Claude non-rate-limit API error (authentication_failed)
            ("claude", {
                "type": "assistant",
                "isApiErrorMessage": True,
                "error": "authentication_failed",
                "message": {"role": "assistant", "content": [{"type": "text", "text": "Invalid API key"}]},
            }),
            # Tool output containing fake Codex rate_limits JSON string at 99%
            ("codex", {
                "type": "response_item",
                "payload": {
                    "type": "function_call_output",
                    "output": '{"rate_limits": {"primary": {"used_percent": 99.0}}} approaching usage limit',
                },
            }),
            # agy generic tool output containing RESOURCE_EXHAUSTED
            ("agy", {
                "type": "GENERIC",
                "content": "RESOURCE_EXHAUSTED: test fixture output",
            }),
        ]

        for idx, (agent, entry) in enumerate(cases):
            with self.subTest(idx=idx, agent=agent, etype=entry.get("type")):
                transcript = self.home / f"fp_{idx}.jsonl"
                transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
                payload = {
                    "session_id": "sess-fp",
                    "conversationId": "sess-fp",
                    "cwd": str(self.cwd),
                    "transcript_path": str(transcript),
                    "hookEventName": "PostInvocation",
                }
                resp, popen, _ = self._run_tick(agent, payload, now=10000.0)
                self.assertEqual(resp, {}, f"Unexpected stop for false-positive case {idx}: {resp}")
                self.assertEqual(popen.call_count, 0)
                self.assertFalse((self.ac_dir / "limit_stops.json").exists())

    def test_claude_reset_and_stale_system_warning_do_not_retrigger_after_resume(self):
        """Reproduces session 71604efd: old Usage limit reached before reset must not stop after reset at 67%."""
        now = 1797195072.0  # 2026-12-13T20:51:12Z (72s after 5h reset)
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "claude": {
                    "used_percent": 67.0,
                    "window": "seven_day",
                    "resets_at": 1797332400,
                    "windows": {
                        "five_hour": {"used_percent": 8.0, "resets_at": 1797213000},
                        "seven_day": {"used_percent": 67.0, "resets_at": 1797332400},
                    },
                    "updated_at": now - 10.0,
                }
            }),
            encoding="utf-8",
        )
        (self.ac_dir / "saves.json").write_text(json.dumps({"71604efd": now - 5.0}), encoding="utf-8")

        transcript = self.home / "71604efd.jsonl"
        transcript.write_text(
            "\n".join([
                json.dumps({
                    "type": "user",
                    "isMeta": True,
                    "usageLimitNote": "wrap_up",
                    "timestamp": "2026-12-13T18:14:12.585Z",
                    "message": {"role": "user", "content": "[Usage limit reached; a short grace allowance remains]"},
                }),
                json.dumps({
                    "type": "system",
                    "subtype": "informational",
                    "level": "notice",
                    "timestamp": "2026-12-13T18:14:26.145Z",
                    "content": "Usage limit reached · continuing automatically at 12:50pm · esc to cancel",
                }),
                json.dumps({
                    "type": "system",
                    "subtype": "informational",
                    "level": "notice",
                    "timestamp": "2026-12-13T20:50:56.649Z",
                    "content": "Usage limit reset · continuing automatically",
                }),
                json.dumps({
                    "type": "user",
                    "isMeta": True,
                    "usageLimitNote": "release",
                    "timestamp": "2026-12-13T20:50:56.863Z",
                    "message": {"role": "user", "content": "[Earlier usage-limit notes no longer apply.]"},
                }),
            ]) + "\n",
            encoding="utf-8",
        )
        resp, popen, _ = self._run_tick(
            "claude",
            {"session_id": "71604efd", "cwd": str(self.cwd), "transcript_path": str(transcript)},
            now=now,
        )
        self.assertEqual(resp, {})
        self.assertEqual(popen.call_count, 0)
        self.assertFalse((self.ac_dir / "limit_stops.json").exists())

        # Even without an explicit reset entry, a warning older than WARNING_MAX_AGE is ignored.
        stale_only = self.home / "stale_warning.jsonl"
        stale_only.write_text(
            json.dumps({
                "type": "system",
                "subtype": "informational",
                "timestamp": "2026-12-13T18:14:26.145Z",
                "content": "Usage limit reached · continuing automatically at 12:50pm · esc to cancel",
            }) + "\n",
            encoding="utf-8",
        )
        resp2, _, _ = self._run_tick(
            "claude",
            {"session_id": "71604efd", "cwd": str(self.cwd), "transcript_path": str(stale_only)},
            now=now,
        )
        self.assertEqual(resp2, {})

    def test_genuine_claude_system_and_api_error_limit_messages_stop_and_record_signal(self):
        """A real provider limit system/API-error entry stops and records signal + warning window (not seven_day 67%)."""
        now = 1797195072.0
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "claude": {
                    "used_percent": 67.0,
                    "window": "seven_day",
                    "resets_at": 1797332400,
                    "windows": {"seven_day": {"used_percent": 67.0, "resets_at": 1797332400}},
                    "updated_at": now - 5.0,
                }
            }),
            encoding="utf-8",
        )

        # 1. Genuine Claude system informational notice -> stops with signal='transcript_warning', window='claude:warning'.
        sys_transcript = self.home / "claude_sys_warn.jsonl"
        sys_transcript.write_text(
            json.dumps({
                "type": "system",
                "subtype": "informational",
                "level": "notice",
                "timestamp": "2026-12-13T20:51:05.000Z",
                "content": "Approaching your usage limit",
            }) + "\n",
            encoding="utf-8",
        )
        resp, popen, proc = self._run_tick(
            "claude",
            {"session_id": "sess-real-sys", "cwd": str(self.cwd), "transcript_path": str(sys_transcript)},
            now=now,
        )
        self.assertIs(resp.get("continue"), False)
        self.assertEqual(popen.call_count, 1)
        proc.wait.assert_called_once()
        stops = json.loads((self.ac_dir / "limit_stops.json").read_text(encoding="utf-8"))
        self.assertIn("sess-real-sys|claude:warning", stops)
        self.assertNotIn("sess-real-sys|claude:seven_day:1797332400", stops)
        self.assertEqual(stops["sess-real-sys|claude:warning"]["signal"], "transcript_warning")
        self.assertEqual(stops["sess-real-sys|claude:warning"]["warning_source"], "system")

        # Later, when seven_day genuinely hits 96%, it STILL stops cleanly and records signal='limits_json'.
        (self.ac_dir / "limits.json").write_text(
            json.dumps({
                "claude": {
                    "used_percent": 96.0,
                    "window": "seven_day",
                    "resets_at": 1797332400,
                    "windows": {"seven_day": {"used_percent": 96.0, "resets_at": 1797332400}},
                    "updated_at": now + 10.0,
                }
            }),
            encoding="utf-8",
        )
        resp_num, _, _ = self._run_tick(
            "claude",
            {"session_id": "sess-real-sys", "cwd": str(self.cwd), "transcript_path": str(sys_transcript)},
            now=now + 15.0,
        )
        self.assertIs(resp_num.get("continue"), False)
        stops = json.loads((self.ac_dir / "limit_stops.json").read_text(encoding="utf-8"))
        self.assertIn("sess-real-sys|claude:seven_day:1797332400", stops)
        self.assertEqual(stops["sess-real-sys|claude:seven_day:1797332400"]["signal"], "limits_json")
        self.assertEqual(stops["sess-real-sys|claude:seven_day:1797332400"]["used_percent"], 96.0)

        # 2. Genuine Claude isApiErrorMessage=True rate_limit entry -> stops and records warning_source='api_error'.
        api_transcript = self.home / "claude_api_err.jsonl"
        api_transcript.write_text(
            json.dumps({
                "type": "assistant",
                "isApiErrorMessage": True,
                "error": "rate_limit",
                "apiError": "usage_limit_reached",
                "apiErrorStatus": 429,
                "timestamp": "2026-12-13T20:51:10.000Z",
                "quotaLimits": {"status": "rejected", "resetsAt": int(now) + 3600, "rateLimitType": "five_hour"},
                "message": {
                    "model": "<synthetic>",
                    "role": "assistant",
                    "content": [{"type": "text", "text": "You've hit your session limit · resets 11pm"}],
                },
            }) + "\n",
            encoding="utf-8",
        )
        # Drop seven_day back to 50% so only the API error triggers.
        (self.ac_dir / "limits.json").write_text(
            json.dumps({"claude": {"used_percent": 50.0, "window": "seven_day", "resets_at": 1797332400, "updated_at": now}}),
            encoding="utf-8",
        )
        resp_api, _, _ = self._run_tick(
            "claude",
            {"session_id": "sess-api-err", "cwd": str(self.cwd), "transcript_path": str(api_transcript)},
            now=now,
        )
        self.assertIs(resp_api.get("continue"), False)
        stops = json.loads((self.ac_dir / "limit_stops.json").read_text(encoding="utf-8"))
        expected_key = f"sess-api-err|claude:warning:{int(now) + 3600}"
        self.assertIn(expected_key, stops)
        self.assertEqual(stops[expected_key]["signal"], "transcript_warning")
        self.assertEqual(stops[expected_key]["warning_source"], "api_error")


if __name__ == "__main__":
    unittest.main()
