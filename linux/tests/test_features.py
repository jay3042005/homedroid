import os
import tempfile
import unittest

from hdlinux import features as f


class ChargeCurrentTest(unittest.TestCase):
    def test_settings(self):
        self.assertEqual(f.cc_settings({"ma": 1500}, {}), {"ma": 1500})
        self.assertEqual(f.cc_settings({}, {"ma": 800}), {"ma": 800})
        for bad in (50, 7000, 1.5, "1000", True):
            with self.subTest(bad=bad), self.assertRaises(f.Invalid):
                f.cc_settings({"ma": bad}, {})

    def test_encode(self):
        self.assertEqual(f.cc_encode("decimal_ua", 1000000), "1000000")
        self.assertEqual(f.cc_encode("hex_ua", 1000000), "f4240")
        self.assertEqual(f.cc_encode("hex_ua", -1), "ffffffff")

    def test_shown(self):
        self.assertEqual(f.cc_shown_ma(1500000), 1500)
        self.assertIsNone(f.cc_shown_ma(f.UNLIMITED_U32))
        self.assertIsNone(f.cc_shown_ma(None))

    def test_apply_and_revert_on_a_fake_sysfs(self):
        with tempfile.TemporaryDirectory() as root:
            ctl = os.path.join(root, "sys/class/power_supply/battery")
            os.makedirs(ctl)
            path = os.path.join(ctl, "constant_charge_current_max")
            with open(path, "w") as fh:
                fh.write("3000000\n")
            store = f.Store(os.path.join(root, "store.json"))
            cc = f.ChargeCurrent(store, root=root)
            o = cc.apply({"ma": 1200})
            self.assertTrue(o.ok, o.detail)
            cc.stop()
            with open(path) as fh:
                self.assertEqual(fh.read().strip(), "1200000")
            self.assertEqual(cc.status({})["currentMa"], 1200)
            self.assertTrue(cc.revert({}).ok)
            with open(path) as fh:
                self.assertEqual(fh.read().strip(), "3000000")

    def test_no_control(self):
        with tempfile.TemporaryDirectory() as root:
            cc = f.ChargeCurrent(f.Store(os.path.join(root, "s.json")), root=root)
            self.assertEqual(cc.apply({"ma": 1000}).code, "unsupported")


class ThermalGuardTest(unittest.TestCase):
    S = {"high": 45, "low": 40, "modules": ["jellyfin"]}

    def test_decide(self):
        self.assertEqual(f.tg_decide(46, False, self.S), "pause")
        self.assertIsNone(f.tg_decide(43, False, self.S))
        self.assertIsNone(f.tg_decide(43, True, self.S))
        self.assertEqual(f.tg_decide(40, True, self.S), "resume")
        self.assertEqual(f.tg_decide(None, True, self.S), "resume")
        self.assertIsNone(f.tg_decide(None, False, self.S))
        self.assertIsNone(f.tg_decide(50, False, {**self.S, "modules": []}))

    def test_settings(self):
        self.assertEqual(f.tg_settings({"high": 50, "low": 44, "modules": ["a", "a", "b"]}, {}),
                         {"high": 50, "low": 44, "modules": ["a", "b"]})
        with self.assertRaises(f.Invalid):
            f.tg_settings({"high": 45, "low": 44}, {})
        with self.assertRaises(f.Invalid):
            f.tg_settings({"modules": ["Bad Id"]}, {})


class WifiWatchdogTest(unittest.TestCase):
    S = {"failures": 3, "target": "", "iface": "wlan0"}

    def test_probe(self):
        addr = "3: wlan0    inet 192.168.1.5/24 brd 192.168.1.255 scope global dynamic wlan0"
        routes = "default via 192.168.1.1 dev wlan0 proto dhcp metric 600\n192.168.1.0/24 dev wlan0 proto kernel"
        self.assertEqual(f.ww_parse_probe(addr, routes, "wlan0"), ("192.168.1.5", "192.168.1.1"))
        self.assertEqual(f.ww_parse_probe("", "default via 10.0.0.1 dev usb0", "wlan0"), (None, None))

    def test_step_restarts_after_threshold_with_backoff(self):
        st = {"failures": 0, "restarts": 0, "lastRestartAt": 0, "nextAllowedAt": 0}
        st, r = f.ww_step(st, "unreachable", 1000, self.S)
        self.assertFalse(r)
        st, r = f.ww_step(st, "unreachable", 2000, self.S)
        self.assertFalse(r)
        st, r = f.ww_step(st, "unreachable", 3000, self.S)
        self.assertTrue(r)
        self.assertEqual(st["nextAllowedAt"], 3000 + 300_000)
        for t in (4000, 5000, 6000):
            st, r = f.ww_step(st, "unreachable", t, self.S)
        self.assertFalse(r)  # backing off
        st, r = f.ww_step(st, "wifi_off", 7000, self.S)
        self.assertEqual(st["failures"], 0)
        st, r = f.ww_step(st, "up", 8000, self.S)
        self.assertEqual(st["restarts"], 0)

    def test_backoff(self):
        self.assertEqual([f.ww_backoff_s(n) for n in (1, 2, 3, 5)], [300, 600, 1200, 3600])

    def test_settings(self):
        self.assertEqual(f.ww_settings({"failures": 5, "target": " 1.1.1.1 "}, {})["target"], "1.1.1.1")
        with self.assertRaises(f.Invalid):
            f.ww_settings({"target": "example.com"}, {})
        with self.assertRaises(f.Invalid):
            f.ww_settings({"failures": 1}, {})


class ZramTest(unittest.TestCase):
    def test_algorithms(self):
        self.assertEqual(f.z_algorithms("lzo lzo-rle [lz4] zstd"), (["lzo", "lzo-rle", "lz4", "zstd"], "lz4"))

    def test_swaps(self):
        text = "Filename Type Size Used Priority\n/dev/zram0 partition 2097148 51200 100\n"
        self.assertEqual(f.z_swap(text), (2097148, 51200))
        self.assertIsNone(f.z_swap("Filename Type Size Used Priority\n"))

    def test_settings(self):
        self.assertEqual(f.z_settings({"sizeMb": 2048, "algorithm": "zstd", "swappiness": 100}, {}),
                         {"sizeMb": 2048, "algorithm": "zstd", "swappiness": 100})
        for bad in ({"sizeMb": 64}, {"algorithm": "Z STD"}, {"swappiness": 300}):
            with self.subTest(bad=bad), self.assertRaises(f.Invalid):
                f.z_settings(bad, {})


class FakeConfig(dict):
    def set(self, k, v):
        self[k] = v


class RootTest(unittest.TestCase):
    def test_settings_saved_and_unsupported_switches_off(self):
        with tempfile.TemporaryDirectory() as root:
            store = f.Store(os.path.join(root, "s.json"))
            r = f.Root(FakeConfig(), [f.ChargeCurrent(store, root=root)])
            status, out = r.handle("POST", ["charge-current"], {"enabled": True, "settings": {"ma": 900}})
            self.assertEqual(status, 502)
            self.assertEqual(out["code"], "unsupported")
            self.assertFalse(out["features"]["charge-current"]["enabled"])
            self.assertEqual(out["features"]["charge-current"]["settings"], {"ma": 900})
            status, out = r.handle("POST", ["nope"], {})
            self.assertEqual(status, 404)
            status, out = r.handle("POST", ["charge-current"], {"settings": {"ma": 1}})
            self.assertEqual(status, 400)
            status, out = r.handle("GET", [], {})
            self.assertEqual(out["state"], "granted")


if __name__ == "__main__":
    unittest.main()
