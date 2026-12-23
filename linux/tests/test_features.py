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


class PortsTest(unittest.TestCase):
    def test_validate(self):
        self.assertEqual(f.ports_validate({"dns": True}, {}), {"http": True, "https": False, "dns": True})
        with self.assertRaises(f.Invalid):
            f.ports_validate({"dns": "yes"}, {})
        with self.assertRaises(f.Invalid):
            f.ports_validate({"ssh": True}, {})

    def test_plan(self):
        maps, skipped = f.ports_plan({"http": True, "https": True, "dns": True}, 8800, None, 1053)
        self.assertEqual(maps, [("tcp", 80, 8800), ("udp", 53, 1053), ("tcp", 53, 1053)])
        self.assertEqual(skipped, [{"key": "https", "reason": "no_https"}])
        maps, skipped = f.ports_plan({"http": False, "https": False, "dns": True}, 8800, None, None)
        self.assertEqual((maps, skipped), ([], [{"key": "dns", "reason": "dns_off"}]))

    def test_script_only_touches_its_own_chain_and_private_sources(self):
        s = f.ports_apply_script([("udp", 53, 1053)])
        self.assertIn("-I PREROUTING 1 -j HD_PORTS", s)
        self.assertIn("-s 10.0.0.0/8,172.16.0.0/12,192.168.0.0/16,169.254.0.0/16 $L -p udp --dport 53 -j REDIRECT --to-ports 1053", s)
        self.assertIn("-s fc00::/7,fe80::/10", s)
        self.assertIn("-i lo -j RETURN", s)
        for line in s.splitlines():
            if " -A " in line or " -F " in line or " -N " in line:
                self.assertIn("HD_PORTS", line)
        self.assertIn("-X HD_PORTS", f.ports_revert_script())

    def test_listening(self):
        with tempfile.TemporaryDirectory() as root:
            os.makedirs(os.path.join(root, "proc/net"))
            with open(os.path.join(root, "proc/net/tcp"), "w") as fh:
                fh.write("  sl  local_address rem_address   st\n"
                         "   0: 00000000:1F90 00000000:0000 0A 00000000:00000000\n"
                         "   1: 0100007F:2260 0100007F:9C40 01 00000000:00000000\n")
            self.assertTrue(f.listening_tcp(8080, root))
            self.assertFalse(f.listening_tcp(8800, root))  # established, not listening

    def test_port_80_falls_back_to_the_dashboard(self):
        with tempfile.TemporaryDirectory() as root:
            p = f.Ports(None, lambda _: None, 8800, lambda: True, root=root)
            self.assertEqual(p.targets(), (8800, None, 1053))


if __name__ == "__main__":
    unittest.main()
