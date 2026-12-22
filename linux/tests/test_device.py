import os
import re
import tempfile
import unittest

from hdlinux import alpine, device

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class ThermalTest(unittest.TestCase):
    def test_hottest_cpu_zone(self):
        zones = [("mtktscpu", "52300"), ("battery", "35000"), ("mtktspmic", "60000"), ("soc", "88")]
        self.assertEqual(device.hottest(zones), 52.3)

    def test_soc_gauge_is_not_a_temperature(self):
        self.assertIsNone(device.hottest([("soc", "99")]))
        self.assertEqual(device.hottest([("soc_thermal", "41000")]), 41.0)

    def test_labels(self):
        self.assertEqual(device.thermal_label(None), "unknown")
        self.assertEqual(device.thermal_label(55), "normal")
        self.assertEqual(device.thermal_label(72), "hot")


class FilesTest(unittest.TestCase):
    def test_fake_phone(self):
        with tempfile.TemporaryDirectory() as root:
            bat = os.path.join(root, "sys/class/power_supply/battery")
            os.makedirs(bat)
            for name, text in {"capacity": "77", "status": "Charging", "temp": "331", "type": "Battery"}.items():
                with open(os.path.join(bat, name), "w") as fh:
                    fh.write(text + "\n")
            z = os.path.join(root, "sys/class/thermal/thermal_zone0")
            os.makedirs(z)
            with open(os.path.join(z, "type"), "w") as fh:
                fh.write("mtktscpu\n")
            with open(os.path.join(z, "temp"), "w") as fh:
                fh.write("47500\n")
            self.assertEqual(device.battery(root), (77, True))
            self.assertEqual(device.battery_temp_c(root), 33.1)
            self.assertEqual(device.cpu_temp_c(root), 47.5)

    def test_parsers(self):
        self.assertEqual(device.meminfo("MemTotal:  3900000 kB\nMemAvailable: 1200000 kB\n")["MemAvailable"], 1200000)
        self.assertEqual(device.cpu_ticks("cpu  100 0 50 800 50 0 0 0 0 0\ncpu0 1 2 3"), (150, 1000))
        dev = ("Inter-|   Receive |  Transmit\n face |bytes    packets\n"
               "    lo: 999 1 0 0 0 0 0 0 999 1 0 0 0 0 0 0\n"
               " wlan0: 1000 5 0 0 0 0 0 0 400 3 0 0 0 0 0 0\n")
        self.assertEqual(device.net_bytes(dev), (1000, 400))


class AlpinePinTest(unittest.TestCase):
    """The Linux daemon pins the same Alpine release as the app; this fails when they drift."""

    def test_matches_the_app(self):
        kt = open(os.path.join(REPO, "app/src/main/java/dev/homedroid/AlpineBranchCore.kt"), encoding="utf-8").read()
        self.assertIn(f'const val TARGET = "{alpine.BRANCH}"', kt)
        self.assertIn(f'const val TARGET_VERSION = "{alpine.VERSION}"', kt)
        for arch, sha in alpine.MINIROOTFS_SHA256.items():
            self.assertRegex(kt, rf'"{re.escape(arch)}" to "{sha}"')

    def test_run_command_enters_the_rootfs(self):
        from hdlinux.layout import Layout
        a = alpine.Alpine(Layout(state="/var/lib/homedroid"))
        argv = a.command("apk add jellyfin", {"HOMEDROID_JOB": "1"})
        self.assertEqual(argv[0], "systemd-run")
        self.assertIn("RootDirectory=/var/lib/homedroid/alpine", argv)
        self.assertIn("--setenv=HOMEDROID_JOB=1", argv)
        self.assertEqual(argv[-3:], ["/bin/sh", "-c", "apk add jellyfin"])


if __name__ == "__main__":
    unittest.main()
