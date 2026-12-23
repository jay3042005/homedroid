import os
import tempfile
import unittest

from hdlinux.keepawake import KeepAwake


class Cfg(dict):
    def get(self, k, d=None):
        return super().get(k, d)


class KeepAwakeTest(unittest.TestCase):
    def test_marker_and_opt_out(self):
        marker = os.path.join(tempfile.mkdtemp(), "run", "keep-awake")
        k = KeepAwake(Cfg(), marker, inhibit=lambda name: None)
        k.start()
        self.assertTrue(os.path.exists(marker))
        self.assertEqual(k.json(), {"enabled": True, "inhibitor": False, "marker": True})
        k.stop()
        self.assertFalse(os.path.exists(marker))
        off = KeepAwake(Cfg(keepAwake=False), marker, inhibit=lambda name: "/bin/true")
        off.start()
        self.assertFalse(os.path.exists(marker))
        self.assertIsNone(off.proc)


if __name__ == "__main__":
    unittest.main()
