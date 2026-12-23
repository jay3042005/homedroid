"""Job progress from the apk and wget shims."""
import time
import unittest

from hdlinux import jobprogress as jp
from hdlinux.modules import Jobs


class ProgressTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(jp.parse_line("3/10 download"), (jp.PHASE_PACKAGES_DOWNLOAD, jp.UNIT_RATIO, 3, 10))
        self.assertEqual(jp.parse_line("3/10"), (jp.PHASE_PACKAGES_INSTALL, jp.UNIT_RATIO, 3, 10))
        self.assertEqual(jp.parse_line("@@homedroid-progress bytes 5 0"), (jp.PHASE_DOWNLOAD, jp.UNIT_BYTES, 5, None))
        self.assertIsNone(jp.parse_line("11/10"))
        self.assertIsNone(jp.parse_line("(1/3) Installing musl"))

    def test_tracker(self):
        t = [0.0]
        tr = jp.Tracker(lambda: t[0])
        self.assertTrue(tr.report("download", "X", "bytes", 10, 100))
        self.assertFalse(tr.report("download", "X", "bytes", 20, 100))  # throttled
        t[0] = 1
        self.assertTrue(tr.report("download", "X", "bytes", 5, 100))  # never goes back
        self.assertEqual(tr.current["done"], 20)
        self.assertTrue(tr.report("download", "X", "bytes", 500, 100))
        self.assertEqual(tr.current["percent"], 100)

    def test_jobs(self):
        j = Jobs()
        seen = []

        def work():
            j.line("fetch 1")
            j.line("2/4 download")
            seen.append(j.json())
            return None
        j.start("Installing AdGuard Home", work, "AdGuard Home")
        for _ in range(50):
            if not j.running:
                break
            time.sleep(0.02)
        self.assertEqual(seen[0]["progress"]["subject"], "AdGuard Home")
        self.assertEqual(seen[0]["progress"]["percent"], 50)
        self.assertEqual(seen[0]["log"], ["fetch 1"])
        self.assertIsNone(j.json()["progress"])


if __name__ == "__main__":
    unittest.main()
