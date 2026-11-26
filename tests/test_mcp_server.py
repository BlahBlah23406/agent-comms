"""The MCP server answers calls concurrently: a long check_jobs wait must not hold up later calls."""
import json
import os
import select
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipIf(sys.platform == "win32", "uses select() on a pipe")
class ConcurrentCallsTest(unittest.TestCase):
    def setUp(self):
        self.home = tempfile.mkdtemp()
        jobs = Path(self.home, ".agent-comms", "jobs")
        jobs.mkdir(parents=True)
        # A running job whose worker is this test process, so it never looks stale.
        (jobs / "slow.json").write_text(json.dumps({
            "id": "slow", "agent": "codex", "status": "running", "prompt": "x", "cwd": self.home,
            "tried": ["codex"], "created": time.time(), "started": time.time(), "pid": os.getpid(),
        }))
        env = {**os.environ, "HOME": self.home, "PYTHONPATH": str(ROOT)}
        self.proc = subprocess.Popen([sys.executable, "-m", "agent_comms.cli", "mcp"], cwd=self.home, env=env,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
        self.send({"jsonrpc": "2.0", "id": 0, "method": "initialize", "params": {"clientInfo": {"name": "claude-code"}}})
        self.assertEqual(self.read(30)["id"], 0)

    def tearDown(self):
        self.proc.kill()
        self.proc.wait()

    def send(self, msg):
        self.proc.stdin.write((json.dumps(msg) + "\n").encode())
        self.proc.stdin.flush()

    def read(self, timeout):
        ready, _, _ = select.select([self.proc.stdout], [], [], timeout)
        self.assertTrue(ready, "no reply in time")
        return json.loads(self.proc.stdout.readline())

    def call(self, msg_id, name, arguments):
        self.send({"jsonrpc": "2.0", "id": msg_id, "method": "tools/call",
                   "params": {"name": name, "arguments": arguments}})

    def test_later_call_answers_while_check_jobs_waits(self):
        self.call(1, "check_jobs", {"job_ids": ["slow"], "wait_seconds": 60})
        self.call(2, "check_jobs", {"job_ids": ["slow"]})
        reply = self.read(15)
        self.assertEqual(reply["id"], 2)
        row = json.loads(reply["result"]["content"][0]["text"])[0]
        self.assertEqual(row["status"], "running")
        self.assertIn("call check_jobs again", row["hint"])

    def test_cancelled_call_gets_no_reply_and_stops(self):
        self.call(1, "check_jobs", {"job_ids": ["slow"], "wait_seconds": 60})
        time.sleep(0.5)
        self.send({"jsonrpc": "2.0", "method": "notifications/cancelled", "params": {"requestId": 1}})
        self.send({"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(self.read(15)["id"], 2)
        ready, _, _ = select.select([self.proc.stdout], [], [], 2)
        self.assertFalse(ready, "a cancelled call must not be answered")


if __name__ == "__main__":
    unittest.main()
