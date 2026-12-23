"""Scheduled reboot and the CPU power profile."""
import os
import tempfile
import time
import unittest

from hdlinux import features as f


class FakeStore:
    def __init__(self):
        self.d = {}

    def get(self, k):
        return self.d.get(k)

    def set(self, k, v):
        self.d[k] = v


class RebootTest(unittest.TestCase):
    def test_settings(self):
        s = f.r_settings({"time": "03:30", "days": [1, 1, 5], "minUptimeHours": 2}, {})
        self.assertEqual(s, {"time": "03:30", "days": [1, 5], "minUptimeHours": 2})
        for bad in ({"time": "24:00"}, {"days": []}, {"days": [7]}, {"minUptimeHours": 0}):
            with self.assertRaises(f.Invalid):
                f.r_settings(bad, {})

    def test_due_and_loop_guard(self):
        s = f.r_lenient({"time": "04:00"})
        at = time.mktime((2026, 12, 23, 4, 0, 0, 0, 0, -1))
        self.assertTrue(f.r_due(at + 60, 13 * 3600, 0, s))
        self.assertFalse(f.r_due(at + 60, 3600, 0, s))  # just started: no reboot loop
        self.assertFalse(f.r_due(at + 60, 13 * 3600, at + 30, s))  # already asked
        self.assertFalse(f.r_due(at + 700, 13 * 3600, 0, s))  # past the grace window
        self.assertEqual(f.r_next(at + 60, s), at + 86400)

    def test_tick(self):
        calls = []
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, "proc"))
            with open(os.path.join(d, "proc/uptime"), "w") as fh:
                fh.write("999999.0 1.0")
            r = f.Reboot(FakeStore(), lambda line: None, root=d, reboot=lambda: (calls.append(1), (0, ""))[1])
            r.settings_now = {"time": "04:00"}
            at = time.mktime((2026, 12, 23, 4, 0, 0, 0, 0, -1))
            self.assertTrue(r.tick(at + 30))
            self.assertFalse(r.tick(at + 90))
            self.assertEqual(len(calls), 1)


class CpuTest(unittest.TestCase):
    def test_apply_revert(self):
        with tempfile.TemporaryDirectory() as d:
            for n, avail, cur in (("policy0", "schedutil performance", "schedutil"), ("policy6", "schedutil", "schedutil")):
                p = os.path.join(d, "sys/devices/system/cpu/cpufreq", n)
                os.makedirs(p)
                with open(os.path.join(p, "scaling_available_governors"), "w") as fh:
                    fh.write(avail)
                with open(os.path.join(p, "scaling_governor"), "w") as fh:
                    fh.write(cur)
            c = f.Cpu(FakeStore(), root=d)
            self.assertEqual(c.status({})["governors"], ["schedutil", "performance"])
            self.assertTrue(c.apply({"governor": "performance"}).ok)
            self.assertEqual([p["current"] for p in c.policies], ["performance", "schedutil"])
            self.assertEqual(c.apply({"governor": "powersave"}).code, "unsupported")
            self.assertTrue(c.revert({}).ok)
            self.assertEqual([p["current"] for p in c.policies], ["schedutil", "schedutil"])
            with self.assertRaises(f.Invalid):
                f.cpu_settings({"governor": "Bad Name"}, {})


if __name__ == "__main__":
    unittest.main()
