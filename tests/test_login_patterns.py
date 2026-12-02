import unittest

from agent_comms.fleet import runner


class TestLoginPatterns(unittest.TestCase):
    def test_antigravity_login_errors(self):
        for line in (
            "E1201 07:31:10.484155 339 errorreport.go:282] error getting token source: "
            "You are not logged into Antigravity.",
            ": auth timed out",
            "E1201 07:31:11.534812 1 printmode.go:483] Print mode: auth timed out",
        ):
            with self.subTest(line=line):
                self.assertIsNotNone(runner.BROKEN_PATTERNS["login"].search(f"startup\r\n{line}\r\n"))

    def test_helper_summary_does_not_match(self):
        summary = "I fixed the auth timed out bug in login.py"
        self.assertIsNone(runner.BROKEN_PATTERNS["login"].search(summary))
