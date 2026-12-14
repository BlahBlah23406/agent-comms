import base64
import json
import os
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_comms.config import config_manager
from agent_comms.fleet import capacity, doctor, remote, routing, runner

SECRET = "sk-ollama-test-SECRET-do-not-leak"


def _spec(argv):
    """The remote-run spec inside an ssh command for a POSIX host."""
    script = shlex.split(argv[-1])[-1]
    return json.loads(base64.b64decode(script.split("remote-run ", 1)[1]).decode("utf-8"))


class TestOllamaProvider(unittest.TestCase):

    def setUp(self):
        self.temp_dir = Path(tempfile.mkdtemp(prefix="agent_comms_test_ollama_")).resolve()
        self.settings = {"fleet_hosts": [
            {"name": "box", "ssh": "test@box"},
            {"name": "providence", "ssh": "test@providence", "shell": "powershell"},
        ]}
        self.enterContext(patch.object(config_manager, "config_dir", self.temp_dir))
        self.enterContext(patch.object(config_manager, "_data", self.settings))
        self.enterContext(patch.object(routing, "codex_session_percent", return_value=None))
        self.enterContext(patch.dict(os.environ, {}, clear=False))
        os.environ.pop(runner.OLLAMA_KEY_ENV, None)
        os.environ.pop(runner.HELPER_ENV, None)
        runner._OLLAMA_READY.clear()

    def tearDown(self):
        runner._OLLAMA_READY.clear()
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    # Command and environment

    def test_local_command_runs_claude_code_with_coding_tools(self):
        with patch.object(runner, "_which", side_effect=lambda name: name):
            argv = runner.build_command("ollama", "do it", str(self.temp_dir), model="glm-5.4")
            self.assertEqual(argv, ["claude", "--model", "glm-5.4", "-p", "--allowedTools", "Read,Edit,Write,Glob,Grep,Bash",
                                    "--permission-mode", "acceptEdits", "do it"])
            self.settings["fleet_full_agents"] = ["ollama"]
            argv = runner.build_command("ollama", "do it", str(self.temp_dir), model="glm-5.4")
            self.assertEqual(argv, ["claude", "--model", "glm-5.4", "-p", "--dangerously-skip-permissions", "do it"])

    def test_job_env_reads_key_from_this_machine(self):
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET
        env = runner.job_env("ollama", "kimi-k2.7-code")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], SECRET)
        self.assertEqual(env["ANTHROPIC_API_KEY"], "")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://ollama.com")
        for name in ("ANTHROPIC_MODEL", "CLAUDE_CODE_SUBAGENT_MODEL", "ANTHROPIC_DEFAULT_OPUS_MODEL",
                     "ANTHROPIC_DEFAULT_SONNET_MODEL", "ANTHROPIC_DEFAULT_HAIKU_MODEL"):
            self.assertEqual(env[name], "kimi-k2.7-code")
        self.assertEqual(env["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "128000")
        self.assertEqual(runner.job_env("codex", "x"), {})

        self.settings.update(ollama_base_url="https://example.test", ollama_key_env="MY_OLLAMA")
        os.environ["MY_OLLAMA"] = "other"
        env = runner.job_env("ollama")
        self.assertEqual(env["ANTHROPIC_BASE_URL"], "https://example.test")
        self.assertEqual(env["ANTHROPIC_AUTH_TOKEN"], "other")
        self.assertEqual(env["ANTHROPIC_MODEL"], "glm-5.4")

        self.settings["ollama_context_window"] = 200000
        self.assertEqual(runner.job_env("ollama")["CLAUDE_CODE_AUTO_COMPACT_WINDOW"], "200000")

    def test_missing_key_makes_local_slot_unusable(self):
        with patch.object(runner, "_which", side_effect=lambda name: "/bin/" + name):
            with self.assertRaises(RuntimeError) as err:
                runner.job_env("ollama")
            self.assertIn(runner.OLLAMA_KEY_ENV, str(err.exception))
            self.assertFalse(runner._ollama_ready("ollama", "standard", None))
            self.assertNotIn("ollama", runner.available_slots())
            os.environ[runner.OLLAMA_KEY_ENV] = SECRET
            self.assertTrue(runner._ollama_ready("ollama", "standard", None))
            self.assertIn("ollama", runner.available_slots())
        with patch.object(runner, "_which", side_effect=lambda name: None if name == "claude" else "/bin/" + name):
            self.assertFalse(runner._ollama_ready("ollama", "standard", None))
            self.assertNotIn("ollama", runner.available_slots())

    def test_remote_command_names_key_but_never_carries_it(self):
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET
        argv = runner.build_command("ollama@box", "do it", str(self.temp_dir), model="glm-5.4", job_id="j1")
        self.assertNotIn(SECRET, " ".join(argv))
        spec = _spec(argv)
        self.assertNotIn(SECRET, json.dumps(spec))
        self.assertEqual(spec["cmd"][:3], ["claude", "--model", "glm-5.4"])
        self.assertEqual(spec["env_from"], {"ANTHROPIC_AUTH_TOKEN": "OLLAMA_CLOUD_KEY"})
        self.assertEqual(spec["env"]["ANTHROPIC_BASE_URL"], "https://ollama.com")
        self.assertEqual(spec["env"]["ANTHROPIC_API_KEY"], "")
        self.assertNotIn("ANTHROPIC_AUTH_TOKEN", spec["env"])

        argv = runner.build_command("ollama@providence", "do it", str(self.temp_dir), model="kimi-k2.7-code")
        self.assertNotIn(SECRET, " ".join(argv))
        encoded = argv[-1].split("remote-run ", 1)[1].split(";", 1)[0]
        spec = json.loads(base64.b64decode(encoded).decode("utf-8"))
        self.assertEqual(spec["env_from"], {"ANTHROPIC_AUTH_TOKEN": "OLLAMA_CLOUD_KEY"})
        self.assertEqual(spec["env"]["ANTHROPIC_DEFAULT_SONNET_MODEL"], "kimi-k2.7-code")

        plain = _spec(runner.build_command("claude@box", "do it", str(self.temp_dir), model="opus"))
        self.assertNotIn("env", plain)
        self.assertNotIn("env_from", plain)

    def test_remote_side_reads_key_from_its_own_environment(self):
        check = [sys.executable, "-c",
                 "import os; print('MATCH' if os.environ['ANTHROPIC_AUTH_TOKEN'] == os.environ['OLLAMA_CLOUD_KEY'] "
                 "and os.environ['ANTHROPIC_API_KEY'] == '' else 'DIFFERENT')"]
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET
        output, code = remote._run(check, self.temp_dir, 30, extra_env={"ANTHROPIC_API_KEY": ""},
                                   env_from={"ANTHROPIC_AUTH_TOKEN": "OLLAMA_CLOUD_KEY"})
        self.assertEqual((output.strip(), code), ("MATCH", 0))

        del os.environ[runner.OLLAMA_KEY_ENV]
        with patch.object(remote.subprocess, "Popen") as popen:
            output, code = remote._run(check, self.temp_dir, 30, env_from={"ANTHROPIC_AUTH_TOKEN": "OLLAMA_CLOUD_KEY"})
        popen.assert_not_called()
        self.assertEqual(code, 1)
        self.assertIn("OLLAMA_CLOUD_KEY is not set", output)

    def test_remote_readiness_check_runs_there_and_prints_no_key(self):
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET
        with patch.object(runner, "_ssh_env", return_value={}), patch.object(runner.subprocess, "run") as run:
            run.return_value = subprocess.CompletedProcess([], 0, "OLLAMA-READY\n")
            self.assertTrue(runner._ollama_ready("ollama@box", "standard", None))
            argv = run.call_args.args[0]
            self.assertEqual(argv[0], "ssh")
            self.assertIn("OLLAMA_CLOUD_KEY", argv[-1])
            self.assertIn("command -v claude", argv[-1])
            self.assertNotIn(SECRET, " ".join(argv))
            # Cached for a few minutes.
            self.assertTrue(runner._ollama_ready("ollama@box", "heavy", None))
            self.assertEqual(run.call_count, 1)

            run.return_value = subprocess.CompletedProcess([], 0, "OLLAMA-MISSING\r\n")
            self.assertFalse(runner._ollama_ready("ollama@providence", "standard", None))
            ps = run.call_args.args[0][-1]
            self.assertIn("Get-Command claude", ps)
            self.assertIn("GetEnvironmentVariable('OLLAMA_CLOUD_KEY','User')", ps)
            self.assertNotIn(SECRET, ps)

            # An unreachable machine is skipped quietly and asked again next time.
            runner._OLLAMA_READY.clear()
            run.return_value = subprocess.CompletedProcess([], 255, "", "ssh: connect timed out")
            self.assertFalse(runner._ollama_ready("ollama@box", "standard", None))
            self.assertNotIn("box", runner._OLLAMA_READY)

    def test_pick_skips_unusable_ollama_silently(self):
        with patch.object(runner, "available_slots", return_value=["ollama", "ollama@box", "codex"]), patch.object(
            capacity, "check", return_value={"busy": False}
        ), patch.object(runner, "_ssh_env", return_value={}), patch.object(
            runner.subprocess, "run", return_value=subprocess.CompletedProcess([], 0, "OLLAMA-MISSING\n")
        ):
            self.assertEqual(runner.pick(tier="heavy"), "codex")
            self.assertIsNone(runner.pick(tier="heavy", exclude=["codex"]))
            self.assertIn("ollama", [r["agent"] for r in runner.status()])

    # Models

    def test_model_tiers_and_overrides(self):
        self.assertEqual(routing.model_for("ollama", "light"), "glm-5.3-flash")
        self.assertEqual(routing.model_for("ollama", "standard"), "glm-5.4")
        self.assertEqual(routing.model_for("ollama", "heavy"), "kimi-k2.7-code")
        self.assertEqual(routing.model_for("ollama", "heavy", override="glm-5.2"), "glm-5.2")
        self.settings["fleet_models"] = {"ollama": {"heavy": "kimi-k3"}}
        self.assertEqual(routing.model_for("ollama", "heavy"), "kimi-k3")
        self.settings["fleet_hosts"][1]["models"] = {"ollama": {"heavy": "gpt-oss:120b"}}
        self.assertEqual(routing.model_for("ollama", "heavy", "providence"), "gpt-oss:120b")
        self.assertEqual(routing.fit_penalty("ollama", "heavy"), 0.0)

    # Limits

    def test_ollama_quota_errors_count_as_usage_limit(self):
        for text in ('API Error: 402 {"error":"you have run out of usage credits"}',
                     "API Error: 429 Too Many Requests",
                     "  ⎿  API Error: 429 rate limit exceeded, retry later"):
            with self.subTest(text=text):
                self.assertTrue(runner.usage_limited("work...\n" + text, "ollama@providence"))
        prose = "I added handling for HTTP 429 rate limit errors and the 402 usage credits case."
        self.assertFalse(runner.usage_limited(prose, "ollama"))
        self.assertFalse(runner.usage_limited("API Error: 402 Payment Required", "codex"))

    def test_402_rests_ollama_and_fails_over_without_storing_key(self):
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET
        seen_env = {}

        def run(cmd, **kwargs):
            if cmd[0] == "claude":
                seen_env.update(kwargs["env"])
                kwargs["stdout"].write('API Error: 402 {"error":"usage credits exhausted"}\n')
                return subprocess.CompletedProcess(cmd, 1)
            kwargs["stdout"].write("done")
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(runner, "_which", side_effect=lambda name: name), patch.object(
            runner.subprocess, "run", side_effect=run
        ), patch.object(runner, "pick", return_value="codex") as pick, patch.object(
            runner, "_cool_down"
        ) as cool:
            runner.write_job({"id": "oll1", "prompt": "edit a file", "tier": "heavy", "agent": "ollama",
                              "cwd": str(self.temp_dir), "status": "queued", "created": time.time(), "tried": []})
            runner.work("oll1")
            job = runner.read_job("oll1")
        self.assertEqual(seen_env["ANTHROPIC_AUTH_TOKEN"], SECRET)
        self.assertEqual(seen_env["ANTHROPIC_MODEL"], "kimi-k2.7-code")
        cool.assert_any_call("ollama", runner.COOLDOWN_SECONDS)
        self.assertEqual(pick.call_args.kwargs["tier"], "heavy")
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["tried"], ["ollama", "codex"])
        self.assertEqual(job["attempts"][0]["model"], "kimi-k2.7-code")
        for path in self.temp_dir.rglob("*"):
            if path.is_file():
                self.assertNotIn(SECRET, path.read_text(encoding="utf-8", errors="replace"), path)

    # Doctor

    def test_leaked_thinking_counts_as_failed_and_moves_on(self):
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET

        def run(cmd, **kwargs):
            if cmd[0] == "claude":
                kwargs["stdout"].write("$ git show feat/x:mathy.py\ndef sub(a, b):</think>add, sub\n")
                return subprocess.CompletedProcess(cmd, 0)
            kwargs["stdout"].write("add, mul")
            return subprocess.CompletedProcess(cmd, 0)

        with patch.object(runner, "_which", side_effect=lambda name: name), patch.object(
            runner.subprocess, "run", side_effect=run
        ), patch.object(runner, "pick", return_value="codex"), patch.object(runner, "_cool_down"):
            runner.write_job({"id": "oll2", "prompt": "list functions", "tier": "light", "agent": "ollama",
                              "cwd": str(self.temp_dir), "status": "queued", "created": time.time(), "tried": []})
            runner.work("oll2")
            job = runner.read_job("oll2")
        self.assertEqual(job["status"], "done")
        self.assertEqual(job["tried"], ["ollama", "codex"])
        self.assertEqual(job["attempts"][0]["exit_code"], 1)
        self.assertEqual(job["output"].strip().splitlines()[-1], "add, mul")

    def test_doctor_reports_presence_only(self):
        with patch.object(runner, "_which", side_effect=lambda name: "/bin/" + name):
            missing = doctor._check_agent_local("ollama", False)
            os.environ[runner.OLLAMA_KEY_ENV] = SECRET
            present = doctor._check_agent_local("ollama", False)
        self.assertFalse(missing["found"])
        self.assertTrue(present["found"])
        self.assertNotIn(SECRET, json.dumps(present))

        def line(info):
            report = doctor.evaluate_machine("providence", False, 1.0, "abc", 1, {
                "reachable": True, "ssh": "test@providence",
                "data": {"os": "Windows", "git": {"commit": "abc"}, "agents": {"ollama": info}},
            })
            return next(c for c in report["checks"] if c["label"] == "ollama provider"), doctor.format_report([report])

        check, text = line(present)
        self.assertEqual(check["status"], "OK")
        self.assertIn("claude present, OLLAMA_CLOUD_KEY present", check["detail"])
        self.assertNotIn(SECRET, text)
        check, _ = line(missing)
        self.assertEqual(check["status"], "NOTE")
        self.assertIn("OLLAMA_CLOUD_KEY missing", check["detail"])

    def test_doctor_probe_uses_ollama_env_and_flags_402(self):
        os.environ[runner.OLLAMA_KEY_ENV] = SECRET
        with patch.object(runner, "_which", side_effect=lambda name: name), patch.object(
            doctor.subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "API Error: 402 Payment Required\n", "")
        ) as run:
            result = doctor.probe_slot("ollama", cwd=str(self.temp_dir))
        self.assertEqual(result, {"ok": False, "error": "usage/rate limit reached"})
        self.assertEqual(run.call_args.kwargs["env"]["ANTHROPIC_AUTH_TOKEN"], SECRET)
        self.assertNotIn(SECRET, " ".join(run.call_args.args[0]))

        del os.environ[runner.OLLAMA_KEY_ENV]
        result = doctor.probe_slot("ollama", cwd=str(self.temp_dir))
        self.assertFalse(result["ok"])
        self.assertNotIn(SECRET, result["error"])


if __name__ == "__main__":
    unittest.main()


class TestOllamaNeverSendsClaudeLogin(unittest.TestCase):
    def test_remote_run_drops_claude_oauth_token_for_other_apis(self):
        import os, sys, tempfile
        from pathlib import Path
        from unittest.mock import patch
        from agent_comms.fleet import remote
        script = "import os,sys;sys.stdout.write(os.environ.get('CLAUDE_CODE_OAUTH_TOKEN','none')+'|'+os.environ.get('ANTHROPIC_AUTH_TOKEN',''))"
        with tempfile.TemporaryDirectory() as d, patch.dict(os.environ, {"CLAUDE_CODE_OAUTH_TOKEN": "claude-secret", "FAKE_OLLAMA_KEY": "k"}):
            out, code = remote._run([sys.executable, "-c", script], Path(d), 30,
                                    extra_env={"ANTHROPIC_BASE_URL": "https://ollama.com"},
                                    env_from={"ANTHROPIC_AUTH_TOKEN": "FAKE_OLLAMA_KEY"})
        self.assertEqual(code, 0)
        self.assertIn("none|k", out)
