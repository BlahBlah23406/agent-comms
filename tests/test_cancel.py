import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from agent_comms.config import config_manager
from agent_comms.fleet import runner


class TestCancel(unittest.TestCase):
    def setUp(self):
        temp_dir = self.enterContext(tempfile.TemporaryDirectory())
        self.data_dir = Path(temp_dir) / "jobs"
        self.enterContext(patch.object(config_manager, "config_dir", Path(temp_dir)))

    @unittest.skipIf(sys.platform == "win32", "requires POSIX sleep and signals")
    def test_cancel_stops_worker(self):
        worker = subprocess.Popen(["sleep", "60"])
        try:
            runner.write_job({"id": "running", "status": "running", "pid": worker.pid,
                              "output": "started"})

            job = runner.cancel("running")

            self.assertLess(worker.wait(timeout=5), 0)
            self.assertEqual(job["status"], "cancelled")
            self.assertGreater(job["finished"], 0)
            self.assertTrue(job["output"].startswith("started\n(cancelled by the coordinator"))
            self.assertEqual(runner.read_job("running"), job)
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)

    @unittest.skipIf(sys.platform == "win32", "requires POSIX sleep and signals")
    def test_cancel_handles_pgrep_sandbox_error_code_3(self):
        real_run = subprocess.run

        def fake_run(cmd, *args, **kwargs):
            if cmd[0] == "pgrep":
                return subprocess.CompletedProcess(cmd, 3, stdout="", stderr="pgrep: sysctl: Operation not permitted")
            return real_run(cmd, *args, **kwargs)

        worker = subprocess.Popen(["sleep", "60"])
        try:
            runner.write_job({"id": "sandboxed", "status": "running", "pid": worker.pid, "output": "started"})
            with patch.object(runner.subprocess, "run", side_effect=fake_run):
                job = runner.cancel("sandboxed")
            self.assertLess(worker.wait(timeout=5), 0)
            self.assertEqual(job["status"], "cancelled")
        finally:
            if worker.poll() is None:
                worker.kill()
                worker.wait(timeout=5)

    @unittest.skipIf(sys.platform == "win32", "requires POSIX sleep")
    def test_remote_run_stops_when_cancel_marker_appears(self):
        from agent_comms.fleet import remote
        jobs = Path(config_manager.config_dir) / "jobs"
        jobs.mkdir(parents=True, exist_ok=True)
        threading.Timer(1.0, lambda: (jobs / "rjob.cancelled").touch()).start()
        start = time.monotonic()
        _, code = remote._run(["sleep", "60"], Path.cwd(), 60, job_id="rjob")
        self.assertLess(time.monotonic() - start, 10)
        self.assertNotEqual(code, 0)

    def test_finished_job_is_unchanged(self):
        for status in ("done", "failed", "cancelled"):
            with self.subTest(status=status):
                job = {"id": status, "status": status, "finished": 123, "output": "finished"}
                runner.write_job(job)

                self.assertEqual(runner.cancel(status), {**job, "note": f"Job is already {status}."})
                self.assertEqual(runner.read_job(status), job)
                self.assertFalse(runner._cancelled(status))

    def test_unknown_job_leaves_marker_for_remote_helper(self):
        from agent_comms.fleet import remote

        job_id = "Remote_job-1"
        result = runner.cancel(job_id)

        self.assertEqual(result["id"], job_id)
        self.assertEqual(result["status"], "cancelled")
        self.assertIn("cancel marker for a remote helper", result["note"])
        self.assertTrue(remote._cancelled(job_id))
        self.assertIsNone(runner.read_job(job_id))

    def test_unsafe_job_ids_do_not_touch_files(self):
        for job_id in ("../escape", "..\\escape", "job with spaces", "job\n", ""):
            with self.subTest(job_id=job_id):
                self.assertEqual(runner.cancel(job_id), {"error": f"No job '{job_id}'."})
                self.assertFalse(self.data_dir.exists())
                self.assertFalse((self.data_dir.parent / "escape.cancelled").exists())

    def test_cancel_writes_marker(self):
        runner.write_job({"id": "queued", "status": "queued", "created": runner.time.time()})
        self.assertFalse(runner._cancelled("queued"))

        self.assertEqual(runner.cancel("queued")["status"], "cancelled")

        self.assertTrue((self.data_dir / "queued.cancelled").is_file())
        self.assertTrue(runner._cancelled("queued"))

    def test_worker_cannot_overwrite_a_cancelled_job(self):
        runner.write_job({"id": "late", "status": "queued", "created": runner.time.time()})
        runner.cancel("late")
        runner.write_job({"id": "late", "status": "done", "output": "finished after the cancel"})
        self.assertEqual(runner.read_job("late")["status"], "cancelled")

    def test_work_does_nothing_once_cancelled(self):
        runner.write_job({"id": "never", "status": "queued", "agent": "claude", "prompt": "x",
                          "cwd": ".", "tried": [], "created": runner.time.time()})
        runner.cancel("never")
        with patch.object(runner.subprocess, "run") as run:
            runner.work("never")
        run.assert_not_called()
        self.assertEqual(runner.read_job("never")["status"], "cancelled")
