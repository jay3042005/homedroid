import os
import tempfile
import unittest

from hdlinux.features import Root, Store
from hdlinux.keepawake import KeepAwake


class Cfg(dict):
    def set(self, k, v):
        self[k] = v


class KeepAwakeTest(unittest.TestCase):
    def test_off_by_default_and_switched_in_root(self):
        d = tempfile.mkdtemp()
        marker = os.path.join(d, "run", "keep-awake")
        k = KeepAwake(Store(os.path.join(d, "s.json")), marker, inhibit=lambda name: None)
        cfg = Cfg()
        root = Root(cfg, [k])
        root.start()
        self.assertFalse(os.path.exists(marker))  # off until the owner turns it on: it costs battery
        self.assertFalse(root.json()["features"]["keep-alive"]["enabled"])
        st, out = root.handle("POST", ["keep-alive"], {"enabled": True})
        self.assertEqual(st, 200, out)
        self.assertTrue(os.path.exists(marker))
        root.stop()  # homedroidd stopping lets the phone sleep again
        self.assertFalse(os.path.exists(marker))
        root.start()
        self.assertTrue(os.path.exists(marker))
        root.handle("POST", ["keep-alive"], {"enabled": False})
        self.assertFalse(os.path.exists(marker))


if __name__ == "__main__":
    unittest.main()
