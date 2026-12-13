import sys
import types
import unittest
from unittest.mock import patch

from agent_comms.fleet import capacity


class FakeProc:
    def __init__(self, pid, value, denied=False):
        self.pid, self.value, self.denied = pid, value, denied

    def cpu_percent(self, interval=None):
        if self.denied:
            raise FakePsutil.Error()
        return self.value


class FakePsutil(types.ModuleType):
    class Error(Exception):
        pass

    def __init__(self, procs, cores=8):
        super().__init__("psutil")
        self.procs, self.cores = procs, cores

    def process_iter(self):
        return iter(self.procs)

    def cpu_count(self):
        return self.cores


class TestWindowsCpu(unittest.TestCase):
    def test_sums_processes_like_task_manager_and_skips_idle_and_denied(self):
        procs = [FakeProc(0, 800.0), FakeProc(4, 40.0), FakeProc(7072, 160.0), FakeProc(9, 99.0, denied=True)]
        with patch.dict(sys.modules, {"psutil": FakePsutil(procs)}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 25.0)

    def test_caps_at_100(self):
        with patch.dict(sys.modules, {"psutil": FakePsutil([FakeProc(5, 2000.0)])}), patch.object(capacity.time, "sleep"):
            self.assertEqual(capacity._windows_process_cpu(), 100.0)

    def test_falls_back_to_counter_without_psutil(self):
        with patch.object(capacity.platform, "system", return_value="Windows"), \
                patch.object(capacity, "_windows_process_cpu", side_effect=ImportError), \
                patch.object(capacity, "_powershell", return_value="42.5"):
            self.assertEqual(capacity.cpu_percent(), 42.5)


if __name__ == "__main__":
    unittest.main()
