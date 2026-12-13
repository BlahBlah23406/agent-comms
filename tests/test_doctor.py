import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_comms import cli
from agent_comms.config import config_manager
from agent_comms.fleet import doctor, install, runner


def _cp(stdout="", stderr="", returncode=0):
    return subprocess.CompletedProcess(args=["ssh"], returncode=returncode, stdout=stdout, stderr=stderr)


def _sample_local_data(**overrides):
    data = {
        "doctor_version": 1,
        "machine_alias": "triskelion",
        "os": "Darwin",
        "repo": "/Users/me/agent-comms",
        "git": {"commit": "abc1234", "dirty": False, "error": None},
        "config": {
            "exists": True,
            "has_fleet_hosts": True,
            "fleet_hosts_count": 2,
            "install_version": install.INSTALL_VERSION,
            "expected_install_version": install.INSTALL_VERSION,
        },
        "busy": {
            "busy": False,
            "reason": None,
            "cpu_percent": 12,
            "free_memory_mb": 4096,
            "running_agents": 0,
        },
        "agents": {
            "claude": {"found": True, "path": "/usr/local/bin/claude", "version": "1.2.3", "version_error": None},
            "codex": {"found": True, "path": "/usr/local/bin/codex", "version": "0.9.0", "version_error": None},
            "agy": {
                "found": True,
                "path": "/usr/local/bin/agy",
                "version": "2.0.0",
                "version_error": None,
                "token_file_exists": True,
                "token_file_path": "/Users/me/.gemini/antigravity-cli/antigravity-oauth-token",
                "force_file_token_env": None,
            },
        },
    }
    data.update(overrides)
    return data


class TestFleetDoctor(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        self.enterContext(patch.object(config_manager, "config_dir", directory))
        self.enterContext(patch.object(config_manager, "_data", {}))
        config_manager.set("machine_alias", "test-local")
        config_manager.set("install_version", install.INSTALL_VERSION)
        config_manager.set("fleet_agents", ["claude", "codex", "agy"])
        config_manager.set("fleet_hosts", [
            {"name": "box-linux", "ssh": "me@10.0.0.2", "agents": ["claude", "codex"]},
            {"name": "box-win", "ssh": "me@10.0.0.3", "agents": ["agy"], "shell": "powershell"},
        ])

    def run_cli(self, *args):
        out = io.StringIO()
        with patch.object(sys, "argv", ["agent-comms", "fleet", "doctor", *args]), redirect_stdout(out):
            cli.main()
        return out.getvalue()

    def test_parse_doctor_json_handles_clean_and_banner_output(self):
        payload = json.dumps(_sample_local_data())
        self.assertEqual(doctor.parse_doctor_json(payload)["git"]["commit"], "abc1234")
        noisy = "Welcome to Ubuntu!\nLast login: Mon\n" + payload + "\n"
        self.assertEqual(doctor.parse_doctor_json(noisy)["machine_alias"], "triskelion")
        self.assertIsNone(doctor.parse_doctor_json("not json at all"))
        self.assertIsNone(doctor.parse_doctor_json(""))

    def test_build_remote_doctor_cmd_posix_and_powershell(self):
        posix_cmd = doctor._build_remote_doctor_cmd({"name": "lx", "ssh": "u@h", "agents": ["claude", "agy"]})
        self.assertIn("BatchMode=yes", posix_cmd)
        self.assertIn("ConnectTimeout=10", posix_cmd)
        self.assertIn("PATH_DIRS" if False else runner.PATH_DIRS, posix_cmd[-1])
        self.assertIn("agent-comms fleet doctor --local --json --agents claude,agy", posix_cmd[-1])

        ps_cmd = doctor._build_remote_doctor_cmd(
            {"name": "win", "ssh": "u@w", "agents": ["agy"], "shell": "powershell"}
        )
        self.assertEqual(ps_cmd[-1], "agent-comms fleet doctor --local --json --agents agy; exit $LASTEXITCODE")

    def test_check_remote_host_success_unreachable_timeout_and_fallback(self):
        host = {"name": "box", "ssh": "me@10.0.0.2", "agents": ["claude"]}
        payload = json.dumps(_sample_local_data())

        with patch.object(doctor.subprocess, "run", return_value=_cp(stdout=payload, returncode=0)):
            res = doctor.check_remote_host(host)
        self.assertTrue(res["reachable"])
        self.assertFalse(res["fallback"])
        self.assertEqual(res["data"]["git"]["commit"], "abc1234")

        with patch.object(doctor.subprocess, "run", return_value=_cp(stderr="Permission denied", returncode=255)):
            res = doctor.check_remote_host(host)
        self.assertFalse(res["reachable"])
        self.assertIn("Permission denied", res["error"])

        with patch.object(doctor.subprocess, "run", side_effect=subprocess.TimeoutExpired("ssh", 60)):
            res = doctor.check_remote_host(host)
        self.assertFalse(res["reachable"])
        self.assertIn("timed out", res["error"])

        # Older remote lacks `fleet doctor` (argparse exit code 2) -> falls back to plain git check.
        side_effects = [
            _cp(stderr="invalid choice: 'doctor'", returncode=2),
            _cp(stdout="COMMIT:def5678\nDIRTY:1\n", returncode=0),
        ]
        with patch.object(doctor.subprocess, "run", side_effect=side_effects):
            res = doctor.check_remote_host(host)
        self.assertTrue(res["reachable"])
        self.assertTrue(res["fallback"])
        self.assertEqual(res["git"]["commit"], "def5678")
        self.assertTrue(res["git"]["dirty"])

    def test_evaluate_and_format_healthy_report(self):
        rep = doctor.evaluate_machine(
            name="local",
            is_local=True,
            weight=1.0,
            local_commit="abc1234",
            expected_install_version=install.INSTALL_VERSION,
            raw=_sample_local_data(),
        )
        text = doctor.format_report([rep])
        self.assertIn("=== local (triskelion) ===", text)
        self.assertNotIn("PROBLEM", text)
        self.assertIn("all ", text)
        self.assertIn("checks OK", text)

    def test_evaluate_flags_problems_with_fixes(self):
        # Remote Windows host with weight 0, commit mismatch, dirty tree, empty fleet_hosts,
        # outdated install_version, busy, missing claude, agy missing token & env var.
        win_data = _sample_local_data(
            machine_alias="providence",
            os="Windows",
            git={"commit": "999aaaa", "dirty": True, "error": None},
            config={
                "exists": True,
                "has_fleet_hosts": False,
                "fleet_hosts_count": 0,
                "install_version": 2,
                "expected_install_version": install.INSTALL_VERSION,
            },
            busy={
                "busy": True,
                "reason": "switched off (agent-comms config set accept_work true to turn back on)",
                "cpu_percent": 10,
                "free_memory_mb": 8000,
                "running_agents": 0,
            },
            agents={
                "claude": {"found": False, "path": None, "version": None, "version_error": None},
                "agy": {
                    "found": True,
                    "path": "C:\\Users\\me\\.local\\bin\\agy.exe",
                    "version": "2.0.0",
                    "version_error": None,
                    "token_file_exists": False,
                    "token_file_path": "C:\\Users\\me\\.gemini\\antigravity-cli\\antigravity-oauth-token",
                    "force_file_token_env": False,
                },
            },
        )
        rep = doctor.evaluate_machine(
            name="providence",
            is_local=False,
            weight=0.0,
            local_commit="abc1234",
            expected_install_version=install.INSTALL_VERSION,
            raw={"name": "providence", "ssh": "me@providence", "shell": "powershell",
                 "reachable": True, "fallback": False, "data": win_data},
            probes={"agy": {"ok": False, "error": "Not logged in"}},
        )
        text = doctor.format_report([rep])
        self.assertIn("OFF     weight: 0 (switched off for helper jobs on purpose)", text)
        self.assertIn("PROBLEM git: 999aaaa (dirty) (differs from local abc1234)", text)
        self.assertIn("PROBLEM config: fleet_hosts is missing or empty", text)
        self.assertIn("PROBLEM install: install_version is 2", text)
        self.assertIn("PROBLEM busy: switched off", text)
        self.assertIn("agent-comms config set accept_work true", text)
        self.assertIn("PROBLEM agent claude: CLI not found on PATH", text)
        self.assertIn("PROBLEM agy token:", text)
        self.assertIn("PROBLEM agy env: AGY_CLI_FORCE_FILE_TOKEN_STORAGE not set", text)
        self.assertIn("setx AGY_CLI_FORCE_FILE_TOKEN_STORAGE 1", text)
        self.assertIn("PROBLEM probe agy: Not logged in", text)
        # Every PROBLEM line must be followed by a fix line.
        lines = text.splitlines()
        for idx, line in enumerate(lines):
            if line.strip().startswith("PROBLEM "):
                self.assertIn("fix:", lines[idx + 1], f"Missing fix for: {line}")

    def test_evaluate_unreachable_and_fallback(self):
        unreach = doctor.evaluate_machine(
            name="offline", is_local=False, weight=0.7, local_commit="abc1234",
            expected_install_version=install.INSTALL_VERSION,
            raw={"name": "offline", "ssh": "me@offline", "reachable": False, "error": "Connection timed out"},
        )
        fb = doctor.evaluate_machine(
            name="older", is_local=False, weight=0.7, local_commit="abc1234",
            expected_install_version=install.INSTALL_VERSION,
            raw={
                "name": "older", "ssh": "me@older", "reachable": True, "fallback": True,
                "fallback_reason": "invalid choice: 'doctor'",
                "git": {"commit": "111bbbb", "dirty": False, "error": None},
            },
        )
        text = doctor.format_report([unreach, fb])
        self.assertIn("PROBLEM ssh: unreachable (Connection timed out)", text)
        self.assertIn("PROBLEM doctor: remote agent-comms lacks 'fleet doctor'", text)
        self.assertIn("PROBLEM git: 111bbbb (clean) (differs from local abc1234)", text)

    def test_cli_local_json_and_full_fleet_report(self):
        with patch.object(doctor, "_git_info", return_value={"commit": "abc1234", "dirty": False, "error": None}), \
             patch.object(doctor.capacity, "check", return_value={"busy": False, "reason": None, "cpu_percent": 5, "free_memory_mb": 2048, "running_agents": 0}), \
             patch.object(runner, "_which", return_value="/usr/local/bin/fake"), \
             patch.object(doctor, "_agent_version", return_value=("1.0.0", None)):
            raw_json = self.run_cli("--local", "--json")
        parsed = json.loads(raw_json)
        self.assertEqual(parsed["git"]["commit"], "abc1234")
        self.assertIn("claude", parsed["agents"])

        with patch.object(doctor, "collect_local", return_value=_sample_local_data()), \
             patch.object(doctor, "check_remote_host", return_value={
                 "name": "box-linux", "ssh": "me@10.0.0.2", "reachable": True,
                 "fallback": False, "data": _sample_local_data(machine_alias="box-linux"),
             }):
            report = self.run_cli()
        self.assertIn("=== local (triskelion) ===", report)
        self.assertIn("=== box-linux (me@10.0.0.2) ===", report)
        self.assertIn("Summary: 3 machine(s) checked", report)

    def test_codex_hooks_trusted_verifies_exact_hashes_and_detects_stale_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            self.assertIsNone(doctor._codex_hooks_trusted(home))

            hooks_path = home / ".codex" / "hooks.json"
            hooks_path.parent.mkdir(parents=True, exist_ok=True)
            hooks_path.write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": "echo hi", "timeout": 5}]}]}}),
                encoding="utf-8",
            )
            self.assertIsNone(doctor._codex_hooks_trusted(home))

            install.install_codex(home, "/usr/bin/python3", "code-47")
            self.assertTrue(doctor._codex_hooks_trusted(home))

            # Modifying an unrelated user hook does not affect agent-comms's own hook trust.
            data = json.loads(hooks_path.read_text(encoding="utf-8"))
            data["hooks"]["Stop"][0]["hooks"][0]["timeout"] = 60
            hooks_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            self.assertTrue(doctor._codex_hooks_trusted(home))

            # Modifying agent-comms's own Stop hook (at index 1) without re-approving must flag False.
            data["hooks"]["Stop"][1]["hooks"][0]["timeout"] = 60
            hooks_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
            self.assertFalse(doctor._codex_hooks_trusted(home))

            raw = _sample_local_data()
            raw["agents"]["codex"]["hooks_trusted"] = False
            rep = doctor.evaluate_machine(
                name="code-47",
                is_local=False,
                weight=0.7,
                local_commit="abc1234",
                expected_install_version=install.INSTALL_VERSION,
                raw={"name": "code-47", "ssh": "me@code-47", "reachable": True, "fallback": False, "data": raw},
            )
            rendered = doctor.format_report([rep])
            self.assertIn("PROBLEM codex hooks:", rendered)
            self.assertIn("agent-comms setup", rendered)


if __name__ == "__main__":
    unittest.main()
