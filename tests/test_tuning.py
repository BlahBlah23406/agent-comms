import io
import sys
import tempfile
import time
import unittest
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from agent_comms import cli
from agent_comms.config import config_manager
from agent_comms.fleet import routing, runner


class TestFleetTuning(unittest.TestCase):
    def setUp(self):
        directory = Path(self.enterContext(tempfile.TemporaryDirectory(dir=Path.cwd())))
        self.enterContext(patch.object(config_manager, "config_dir", directory))
        self.enterContext(patch.object(config_manager, "_data", {}))
        self.enterContext(patch.object(runner, "_which", return_value=True))
        self.enterContext(patch.object(runner.capacity, "check", return_value={"busy": False}))
        config_manager.set("fleet_agents", ["codex"])
        config_manager.set("fleet_hosts", [{"name": "box", "agents": ["codex"]}])

    def run_cli(self, *args):
        output = io.StringIO()
        with patch.object(sys, "argv", ["agent-comms", "fleet", *args]), redirect_stdout(output):
            cli.main()
        return output.getvalue()

    def test_config_writes_stay_in_the_patched_folder(self):
        self.assertEqual(config_manager.config_file, config_manager.config_dir / "config.json")
        self.assertTrue(config_manager.config_file.exists())
        self.assertNotEqual(config_manager.config_file, Path.home() / ".agent-comms" / "config.json")

    def test_local_wins_at_equal_load(self):
        self.assertEqual(runner.pick(), "codex")

    def test_remote_wins_after_local_accumulates_load(self):
        runner.save_usage({"runs": {"codex": [time.time()]}, "cooldown": {}})
        self.assertEqual(runner.pick(), "codex@box")

    def test_zero_weight_is_excluded(self):
        config_manager.set("fleet_hosts", [{"name": "box", "agents": ["codex"], "weight": 0}])
        self.assertIsNone(runner.pick(exclude=["codex"]))
        config_manager.set("fleet_local_weight", 0)
        self.assertIsNone(runner.pick())

    def test_remote_weight_defaults_and_can_be_overridden(self):
        local, remote = runner.status()
        self.assertNotIn("weight", local)
        self.assertEqual(remote["weight"], 0.7)
        config_manager.set("fleet_remote_weight", 0.4)
        self.assertEqual(runner.status()[1]["weight"], 0.4)

    def test_model_precedence_and_cli_default(self):
        default = routing.DEFAULT_MODELS["codex"]["heavy"]
        self.assertEqual(routing.model_for("codex", "heavy", "box"), default)
        config_manager.set("fleet_models", {"codex": {"heavy": "fleet"}})
        self.assertEqual(routing.model_for("codex", "heavy", "box"), "fleet")
        config_manager.set("fleet_hosts", [{
            "name": "box", "agents": ["codex"], "models": {"codex": {"heavy": "host", "light": ""}},
        }])
        self.assertEqual(routing.model_for("codex", "heavy", "box"), "host")
        self.assertEqual(routing.model_for("codex", "heavy"), "fleet")
        self.assertIsNone(routing.model_for("codex", "light", "box"))

    def test_cli_sets_shows_and_removes_overrides(self):
        self.run_cli("weight", "local", "1.2")
        self.run_cli("weight", "--remote", "0.6")
        self.run_cli("weight", "box", "0")
        self.assertEqual(config_manager.get("fleet_local_weight"), 1.2)
        self.assertEqual(config_manager.get("fleet_remote_weight"), 0.6)
        self.assertEqual(config_manager.get("fleet_hosts")[0]["weight"], 0)
        self.run_cli("model", "codex", "heavy", "fleet")
        self.run_cli("model", "codex", "heavy", "host", "--host", "box")
        self.assertEqual(config_manager.get("fleet_models"), {"codex": {"heavy": "fleet"}})
        self.assertEqual(config_manager.get("fleet_hosts")[0]["models"], {"codex": {"heavy": "host"}})
        show = self.run_cli("show")
        self.assertIn("local (weight 1.2)", show)
        self.assertIn("box (weight 0)", show)
        self.assertIn("heavy=fleet", show)
        self.assertIn("heavy=host", show)
        self.run_cli("model", "codex", "heavy", "-", "--host", "box")
        self.assertEqual(routing.model_for("codex", "heavy", "box"), "fleet")
        self.run_cli("model", "codex", "heavy", "-")
        self.assertEqual(routing.model_for("codex", "heavy"), routing.DEFAULT_MODELS["codex"]["heavy"])

    def test_cli_rejects_invalid_tuning(self):
        for args in [
            ("weight", "local", "-1"),
            ("weight", "--remote", "nan"),
            ("weight", "missing", "1"),
            ("model", "codex", "invalid", "model"),
        ]:
            with self.subTest(args=args), self.assertRaises(SystemExit):
                self.run_cli(*args)
