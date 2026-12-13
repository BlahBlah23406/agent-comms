import json
import subprocess
import sys
import tempfile
import tomllib
import unittest
from pathlib import Path

from agent_comms.fleet import install

MAC_STOP_CMD = '"/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" -m agent_comms.cli autosave --agent codex'
MAC_POST_TOOL_CMD = '"/Library/Frameworks/Python.framework/Versions/3.12/bin/python3" "/Users/shaya/agent-comms/agent_comms/fleet/tick.py" codex'
MAC_STOP_HASH = "sha256:dd6c8f44fb63109ebcd955fade42d3ecb96e1bd6516de9816232f8298733ff4e"
MAC_POST_TOOL_HASH = "sha256:1118eb17800374b6bc5a214cc7c9ee0e6a22e2fb7991c3c6ef67a5b33486652c"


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
            self.assertTrue(install.approve_codex_hooks(home, check_only=True))
            parsed = tomllib.loads(config)
            state = parsed["hooks"]["state"]
            self.assertEqual(len(state), 2)

    def test_codex_hook_trusted_hash_reproduces_mac_fixture(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            hooks_path = home / ".codex" / "hooks.json"
            hooks_path.parent.mkdir(parents=True, exist_ok=True)
            hooks_fixture = {
                "hooks": {
                    "Stop": [
                        {
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": MAC_STOP_CMD,
                                    "timeout": 30,
                                }
                            ]
                        }
                    ],
                    "PostToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [
                                {
                                    "type": "command",
                                    "command": MAC_POST_TOOL_CMD,
                                    "timeout": 30,
                                }
                            ],
                        }
                    ],
                }
            }
            hooks_path.write_text(json.dumps(hooks_fixture, indent=2), encoding="utf-8")

            hashes = install.codex_agent_comms_hook_hashes(
                hooks_path,
                is_windows=False,
                key_source="/Users/shaya/.codex/hooks.json",
            )
            self.assertEqual(
                hashes,
                {
                    "/Users/shaya/.codex/hooks.json:stop:0:0": MAC_STOP_HASH,
                    "/Users/shaya/.codex/hooks.json:post_tool_use:0:0": MAC_POST_TOOL_HASH,
                },
            )
            # Stop ignores matcher fields in codex-rs matcher_pattern_for_event.
            self.assertEqual(
                install.codex_hook_trusted_hash(
                    "Stop", "*", {"type": "command", "command": MAC_STOP_CMD, "timeout": 30}, is_windows=False
                ),
                MAC_STOP_HASH,
            )

    def test_approve_codex_hooks_only_approves_own_hooks_preserves_toml_and_writes_backup(self):
        with tempfile.TemporaryDirectory() as tmp:
            home = Path(tmp)
            codex_dir = home / ".codex"
            codex_dir.mkdir(parents=True, exist_ok=True)
            hooks_path = codex_dir / "hooks.json"
            config_path = codex_dir / "config.toml"
            backup_path = codex_dir / "config.toml.bak"

            # User has their own untrusted Stop hook at group 0 and PreToolUse hook, plus a mixed group.
            hooks_data = {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "Bash",
                            "hooks": [{"type": "command", "command": "/usr/local/bin/other-guard", "timeout": 10}],
                        }
                    ],
                    "Stop": [
                        {
                            "hooks": [{"type": "command", "command": "echo user-stop-hook", "timeout": 5}]
                        },
                        {
                            "hooks": [
                                {"type": "command", "command": "echo sibling-untrusted", "timeout": 5},
                                {"type": "command", "command": MAC_STOP_CMD, "timeout": 30},
                            ]
                        },
                    ],
                    "PostToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": MAC_POST_TOOL_CMD, "timeout": 30}],
                        }
                    ],
                }
            }
            hooks_path.write_text(json.dumps(hooks_data, indent=2), encoding="utf-8")

            src = install._codex_hooks_path_str(hooks_path)
            original_config = (
                '# Top comment preserved\n'
                'model = "gpt-5"\n\n'
                '[projects."/tmp/demo"]\n'
                'trust_level = "trusted"\n\n'
                '[hooks.state]\n\n'
                '[hooks.state."warp@codex-warp:hooks/hooks.json:stop:0:0"]\n'
                'trusted_hash = "sha256:6a3b3af655efa426e920425de93a830fe25b8b5a62ef7b9a699e7ff40d9ef351"\n\n'
                f'[hooks.state.{json.dumps(f"{src}:post_tool_use:0:0")}]\n'
                'enabled = false\n'
                'trusted_hash = "sha256:stale0000"\n\n'
                '[desktop]\n'
                'followUpQueueMode = "steer"\n'
            )
            config_path.write_text(original_config, encoding="utf-8")

            self.assertFalse(install.approve_codex_hooks(home, check_only=True))
            self.assertFalse(backup_path.exists())

            self.assertTrue(install.approve_codex_hooks(home))
            self.assertTrue(backup_path.exists())
            self.assertEqual(backup_path.read_text(encoding="utf-8"), original_config)
            self.assertTrue(install.approve_codex_hooks(home, check_only=True))

            updated_text = config_path.read_text(encoding="utf-8")
            self.assertIn("# Top comment preserved", updated_text)
            self.assertIn('[desktop]\nfollowUpQueueMode = "steer"', updated_text)

            parsed = tomllib.loads(updated_text)
            self.assertEqual(parsed["model"], "gpt-5")
            self.assertEqual(parsed["projects"]["/tmp/demo"]["trust_level"], "trusted")
            state = parsed["hooks"]["state"]
            # Existing third-party state preserved; only agent-comms's own handlers added/updated.
            self.assertEqual(
                state["warp@codex-warp:hooks/hooks.json:stop:0:0"]["trusted_hash"],
                "sha256:6a3b3af655efa426e920425de93a830fe25b8b5a62ef7b9a699e7ff40d9ef351",
            )
            self.assertEqual(state[f"{src}:stop:1:1"]["trusted_hash"], MAC_STOP_HASH)
            self.assertEqual(state[f"{src}:post_tool_use:0:0"]["trusted_hash"], MAC_POST_TOOL_HASH)
            self.assertNotIn("enabled", state[f"{src}:post_tool_use:0:0"])
            self.assertNotIn(f"{src}:stop:0:0", state)
            self.assertNotIn(f"{src}:stop:1:0", state)
            self.assertNotIn(f"{src}:pre_tool_use:0:0", state)

            # Re-running is idempotent and does not clobber config.toml.bak.
            self.assertTrue(install.approve_codex_hooks(home))
            self.assertEqual(config_path.read_text(encoding="utf-8"), updated_text)
            self.assertEqual(backup_path.read_text(encoding="utf-8"), original_config)

            # Editing hooks.json voids approval check.
            hooks_data["hooks"]["Stop"][1]["hooks"][1]["timeout"] = 45
            hooks_path.write_text(json.dumps(hooks_data, indent=2), encoding="utf-8")
            self.assertFalse(install.approve_codex_hooks(home, check_only=True))

    def test_codex_hook_approvals_escapes_windows_paths_in_toml_keys(self):
        with tempfile.TemporaryDirectory() as tmp:
            hooks_path = Path(tmp) / "hooks.json"
            win_cmd = r'"C:\Python312\python.exe" -m agent_comms.cli autosave --agent codex'
            hooks_path.write_text(
                json.dumps({"hooks": {"Stop": [{"hooks": [{"type": "command", "command": win_cmd, "timeout": 30}]}]}}),
                encoding="utf-8",
            )
            win_source = r"C:\Users\shaya\.codex\hooks.json"
            toml_text = install.codex_hook_approvals(
                'model = "gpt-5"\n',
                hooks_path,
                is_windows=True,
                key_source=win_source,
            )
            parsed = tomllib.loads(toml_text)
            win_key = rf"{win_source}:stop:0:0"
            self.assertIn(win_key, parsed["hooks"]["state"])
            self.assertTrue(parsed["hooks"]["state"][win_key]["trusted_hash"].startswith("sha256:"))
            self.assertEqual(
                install.codex_hook_approvals(toml_text, hooks_path, is_windows=True, key_source=win_source),
                toml_text,
            )

    def test_guidance_authorizes_trusted_internal_storage(self):
        self.assertIn('cloud_provider="storage"', install.GUIDANCE)
        self.assertIn("trusted user-owned internal storage", install.GUIDANCE)
        self.assertIn("push_handoff_capsule", install.GUIDANCE)


if __name__ == "__main__":
    unittest.main()
