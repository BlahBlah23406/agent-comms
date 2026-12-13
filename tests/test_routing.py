import json
import time
import unittest
from unittest.mock import patch

from agent_comms.fleet import routing


class TestRouting(unittest.TestCase):
    def test_classify_light(self):
        self.assertEqual(routing.classify("Summarize the README and fix a typo in docstring"), "light")
        self.assertEqual(routing.classify("Look up the version and update changelog docs"), "light")
        self.assertEqual(routing.classify("Summarize the README"), "light")
        self.assertEqual(routing.classify("List the files in agent_comms/fleet"), "light")
        self.assertEqual(routing.classify("Fix the typo in README.md"), "light")
        self.assertEqual(routing.classify("Reply with OK. Do not edit files."), "light")

    def test_classify_heavy_multi_signal(self):
        self.assertEqual(
            routing.classify("Redesign the architecture and debug the intermittent race condition"),
            "heavy",
        )
        self.assertEqual(
            routing.classify("Find the root cause of the deadlock and refactor concurrency"),
            "heavy",
        )
        self.assertEqual(
            routing.classify("Redesign the scheduler to fix a race condition affecting production data loss"),
            "heavy",
        )

    def test_classify_standard(self):
        self.assertEqual(
            routing.classify("Add a --tier flag to the run subcommand in cli.py and update tests"),
            "standard",
        )
        self.assertEqual(routing.classify("Fix the off-by-one bug in runner.py"), "standard")
        self.assertEqual(routing.classify("Add a --json option to the jobs command"), "standard")
        self.assertEqual(routing.classify("Rename variable x to count in cli.py"), "standard")
        self.assertIn(
            routing.classify("Search for usages of pick() and then refactor it"),
            ("standard", "heavy"),
        )

    def test_classify_very_long_is_heavy(self):
        long_task = " ".join(["word"] * 405)
        self.assertEqual(routing.classify(long_task), "heavy")

    def test_tier_of_explicit_vs_invalid(self):
        self.assertEqual(routing.tier_of("light", "Redesign architecture and debug deadlock"), "light")
        self.assertEqual(routing.tier_of("  HEAVY ", "Summarize the readme"), "heavy")
        self.assertEqual(routing.tier_of("standard", "Summarize the readme"), "standard")
        # Invalid or empty falls back to classify(task)
        self.assertEqual(routing.tier_of("ultra", "Summarize the readme and fix typo"), "light")
        self.assertEqual(routing.tier_of(None, "Redesign architecture and debug race condition"), "heavy")
        self.assertEqual(routing.tier_of("", "Add a helper function to parse args"), "standard")

    def test_model_for_defaults_and_override(self):
        with patch.object(routing.config_manager, "get", return_value=None):
            self.assertEqual(routing.model_for("claude", "light"), "haiku")
            self.assertEqual(routing.model_for("claude", "standard"), "sonnet")
            self.assertEqual(routing.model_for("claude", "heavy"), "opus")
            self.assertEqual(routing.model_for("codex", "light"), "gpt-6-luna")
            self.assertEqual(routing.model_for("codex", "standard"), "gpt-6.2-sol")
            self.assertEqual(routing.model_for("codex", "heavy"), "gpt-6.2-astra")
            self.assertEqual(routing.model_for("agy", "light"), "gemini-4-hydrogen-medium")
            self.assertEqual(routing.model_for("agy", "standard"), "gemini-4-carbon-medium")
            self.assertEqual(routing.model_for("agy", "heavy"), "gemini-4-neon-high")
            self.assertIsNone(routing.model_for("gemini", "standard"))
            self.assertEqual(routing.model_for("ollama", "heavy"), "kimi-k2.7-code")

        override = {"claude": {"heavy": "fable", "light": ""}, "gemini": {"light": "gemini-flash"}}
        with patch.object(routing.config_manager, "get", side_effect=lambda k, default=None: override if k == "fleet_models" else default):
            self.assertEqual(routing.model_for("claude", "heavy"), "opus")
            self.assertEqual(routing.model_for("claude", "standard"), "sonnet")
            self.assertEqual(routing.model_for("claude", "light"), "haiku")
            self.assertEqual(routing.model_for("gemini", "light"), "gemini-flash")

    def test_model_args(self):
        self.assertEqual(routing.model_args("claude", "sonnet"), ["--model", "sonnet"])
        self.assertEqual(routing.model_args("codex", "gpt-6.2-sol"), ["-m", "gpt-6.2-sol"])
        self.assertEqual(routing.model_args("agy", "gemini-4-carbon-medium"), ["--model", "gemini-4-carbon-medium"])
        self.assertEqual(routing.model_args("gemini", "gemini-2.5-pro"), ["-m", "gemini-2.5-pro"])
        self.assertEqual(routing.model_args("ollama", "glm-5.4"), ["--model", "glm-5.4"])
        self.assertEqual(routing.model_args("claude", None), [])
        self.assertEqual(routing.model_args("claude", ""), [])
        self.assertEqual(routing.model_args("unknown", "foo"), [])

    def test_cost_defaults(self):
        self.assertEqual(routing.cost("light"), 0.25)
        self.assertEqual(routing.cost("standard"), 0.6)
        self.assertEqual(routing.cost("heavy"), 1.0)
        self.assertEqual(routing.cost(None), 0.6)
        self.assertEqual(routing.cost("unknown"), 0.6)

    def test_model_rejected_positive_and_negative(self):
        self.assertTrue(routing.model_rejected("Error: model gpt-x not found"))
        self.assertTrue(routing.model_rejected("unknown model: foo"))
        self.assertTrue(routing.model_rejected("There's an issue with the selected model"))
        self.assertTrue(routing.model_rejected("Some preamble\nError: model 'opus-9' is not available\nDone"))

        self.assertFalse(routing.model_rejected("I updated the model table in README."))
        self.assertFalse(routing.model_rejected("All tests passed without issues."))
        self.assertFalse(
            routing.model_rejected(
                "In this PR we documented how the runner handles an unknown model when a CLI rejects it, "
                "and added tests for the fallback path."
            )
        )

    def test_tokens_used(self):
        self.assertEqual(routing.tokens_used("codex", "Done.\ntokens used\n30,733\n"), 30733)
        self.assertEqual(routing.tokens_used("codex", "tokens used: 30733"), 30733)
        self.assertEqual(routing.tokens_used("codex", "tokens used\n30.7k"), 30700)
        self.assertEqual(
            routing.tokens_used("codex", "tokens used: 1,000\nlater output\ntokens used\n42,500\n"),
            42500,
        )
        self.assertIsNone(routing.tokens_used("claude", "All done, task completed."))
        self.assertIsNone(routing.tokens_used("agy", ""))


if __name__ == "__main__":
    unittest.main()


class TestCodexSessionPercent(unittest.TestCase):
    def test_reads_newest_rollout_and_ignores_junk(self):
        import tempfile
        from pathlib import Path
        now = time.time()
        with tempfile.TemporaryDirectory() as d:
            day = Path(d) / time.strftime("%Y/%m/%d", time.localtime(now))
            day.mkdir(parents=True)
            rl = {"primary": {"used_percent": 81.0, "resets_at": now + 3600},
                  "secondary": {"used_percent": 40.0, "resets_at": now + 86400}}
            (day / "rollout-a.jsonl").write_text(
                "not json\n" + json.dumps({"payload": {"rate_limits": rl}}) + "\n{\"rate_limits\": broken\n")
            self.assertEqual(routing.codex_session_percent(now, Path(d)), 81.0)
            expired = {"primary": {"used_percent": 99.0, "resets_at": now - 60}}
            (day / "rollout-a.jsonl").write_text(json.dumps({"payload": {"rate_limits": expired}}))
            self.assertIsNone(routing.codex_session_percent(now, Path(d)))
            self.assertIsNone(routing.codex_session_percent(now, Path(d) / "missing"))
