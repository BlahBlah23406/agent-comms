import sys
import types
import unittest
from unittest.mock import patch

from agent_comms.fleet import capacity


class FakeProc:
    def __init__(self, pid, value, denied=False):
        # value: CPU per slice, or a list with one value per call (the first call primes it)
        self.pid, self.denied = pid, denied
        self.values = list(value) if isinstance(value, list) else None
        self.value = value

    def cpu_percent(self, interval=None):
        if self.denied:
            raise FakePsutil.Error()
        return self.values.pop(0) if self.values is not None else self.value


class FakeSelf:
    """The process running the check; pids 100 and 101 are its parents (shell, sshd)."""
    pid = 102

    def __init__(self, procs):
        self.procs = procs

    def parents(self):
        return [p for p in self.procs if p.pid in (100, 101)]


class FakePsutil(types.ModuleType):
    class Error(Exception):
        pass

    def __init__(self, procs, cores=8):
        super().__init__("psutil")
        self.procs, self.cores = procs, cores

    def process_iter(self):
        return iter(self.procs)

    def Process(self):
        return FakeSelf(self.procs)

    def cpu_count(self):
        return self.cores


class TestWindowsCpu(unittest.TestCase):
    def test_sums_processes_like_task_manager_and_skips_idle_and_denied(self):
        procs = [FakeProc(0, 800.0), FakeProc(4, 40.0), FakeProc(7072, 160.0), FakeProc(9, 99.0, denied=True)]
        with patch.dict(sys.modules, {"psutil": FakePsutil(procs)}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 25.0)

    def test_leaves_out_the_check_and_the_ssh_session_that_started_it(self):
        procs = [FakeProc(7072, 400.0), FakeProc(100, 200.0), FakeProc(101, 80.0), FakeProc(102, 160.0)]
        with patch.dict(sys.modules, {"psutil": FakePsutil(procs)}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 50.0)

    def test_caps_at_100(self):
        with patch.dict(sys.modules, {"psutil": FakePsutil([FakeProc(5, 2000.0)])}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 100.0)

    def test_short_burst_does_not_count_but_steady_load_does(self):
        # 8 cores; one process at 50% of the machine with a single 95% slice -> median 50
        burst = FakeProc(7072, [0.0, 400.0, 760.0, 400.0, 400.0, 400.0])
        with patch.dict(sys.modules, {"psutil": FakePsutil([burst])}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 50.0)
        steady = FakeProc(7072, [0.0, 720.0, 760.0, 400.0, 720.0, 740.0])
        with patch.dict(sys.modules, {"psutil": FakePsutil([steady])}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 90.0)

    def test_falls_back_to_counter_without_psutil(self):
        with patch.object(capacity.platform, "system", return_value="Windows"), \
                patch.object(capacity, "_windows_process_cpu", side_effect=ImportError), \
                patch.object(capacity, "_powershell", return_value="42.5"):
            self.assertEqual(capacity.cpu_percent(), 42.5)


if __name__ == "__main__":
    unittest.main()
