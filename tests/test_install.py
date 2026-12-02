import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from agent_comms.fleet import install


class InstallTests(unittest.TestCase):
    def test_module_entrypoint_prints_help(self):
        result = subprocess.run(
            [sys.executable, "-m", "agent_comms", "--help"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("usage:", result.stdout.lower())

    def test_codex_tool_approvals_adds_all_and_is_idempotent(self):
        result = install.codex_tool_approvals("")
        for name in install.CODEX_APPROVED_TOOLS:
            with self.subTest(tool=name):
                section = f'[mcp_servers.agent-comms.tools.{name}]\napproval_mode = "approve"'
                self.assertIn(section, result)
        self.assertEqual(install.codex_tool_approvals(result), result)

        partial = '[mcp_servers.agent-comms.tools.push_handoff_capsule]\nother = true\n'
        approved = install.codex_tool_approvals(partial)
        self.assertIn('[mcp_servers.agent-comms.tools.push_handoff_capsule]\napproval_mode = "approve"', approved)
        self.assertIn("other = true", approved)
        self.assertEqual(install.codex_tool_approvals(approved), approved)

    def test_install_codex_writes_hooks_options_and_approvals(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            hooks_path = install.install_codex(home, "/usr/bin/python3", "triskelion")
            config = (home / ".codex" / "config.toml").read_text(encoding="utf-8")
            hooks = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertTrue(hooks_path.exists())
            self.assertIn("Stop", hooks["hooks"])
            for option in install.CODEX_OPTIONS:
                self.assertIn(option, config)
            for name in install.CODEX_APPROVED_TOOLS:
                self.assertIn(
                    f'[mcp_servers.agent-comms.tools.{name}]\napproval_mode = "approve"',
                    config,
                )

    def test_guidance_authorizes_trusted_internal_storage(self):
        self.assertIn('cloud_provider="storage"', install.GUIDANCE)
        self.assertIn("trusted user-owned internal storage", install.GUIDANCE)
        self.assertIn("push_handoff_capsule", install.GUIDANCE)


if __name__ == "__main__":
    unittest.main()
