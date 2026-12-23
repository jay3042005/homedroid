"""Tailscale settings on Linux: validation as in the app, and only `set` (never a reset) once the phone is signed in."""
import json
import os
import unittest

from hdlinux import tailscale as ts
from tests.test_areas import Server


class CoreTest(unittest.TestCase):
    def test_login_server(self):
        self.assertEqual(ts.normalize_login_server(""), "")
        self.assertEqual(ts.normalize_login_server("HTTPS://Head.Example.com:8443/x/"), "https://head.example.com:8443/x")
        for bad in ("http://x", "https://u@x", "https://x?q", "https://x#f", "https:// x", "https://x:"):
            self.assertIsNone(ts.normalize_login_server(bad), bad)

    def test_routes(self):
        routes, err = ts.validate_app_routes({"a": "funnel", "b": "funnel", "c": "tailnet", "d": "off"},
                                             {"a": 1000, "b": 2000, "c": 3000, "d": 4000}, [], {})
        self.assertIsNone(err)
        self.assertEqual([(r["app"], r["listen"]) for r in routes], [("a", 8443), ("b", 10000), ("c", 3000)])
        _, err = ts.validate_app_routes({"a": "funnel", "b": "funnel", "e": "funnel"}, {"a": 1, "b": 2, "e": 3}, [], {})
        self.assertEqual(err, ts.TOO_MANY_PUBLIC_ROUTES)
        _, err = ts.validate_app_routes({"a": "tailnet"}, {"a": 1}, [], {"a": "Audiobookshelf"})
        self.assertIn("Audiobookshelf", err)
        self.assertEqual(ts.parse_routes(json.dumps(ts.routes_json(routes))), routes)
        self.assertEqual(ts.apply_plan("tailnet", 8800, [])[1], ["serve", "--bg", "--yes", "--https", "443", "8800"])
        self.assertEqual(ts.conflicts([{"app": "x", "listen": 443}, {"app": "dashboard", "listen": 443}]), ["x, dashboard both use port 443"])


class ApplyTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.calls, self.state = [], "NeedsLogin"

        def cli(args, timeout=30):
            self.calls.append(args)
            if args[:1] == ["status"]:
                return 0, json.dumps({"BackendState": self.state, "Self": {"DNSName": "phone.tail1.ts.net."}, "Peer": {},
                                      "TailscaleIPs": ["100.64.0.5"]})
            return 0, ""
        self.t = ts.Tailscale(self.s.app, cli)

    def tearDown(self):
        self.s.close()

    def test_first_login_then_set(self):
        self.assertIsNone(self.t.save({"hostname": "C65", "routes": "192.168.1.0/24", "authKey": "tskey-auth-abc123"}))
        self.assertEqual(os.stat(self.t.key_file).st_mode & 0o777, 0o600)
        self.assertIsNone(self.t.apply())
        up = next(c for c in self.calls if c[0] == "up")
        self.assertIn("--hostname=c65", up)
        self.assertIn("--netfilter-mode=off", up)
        self.assertIn(f"--auth-key=file:{self.t.key_file}", up)
        self.assertNotIn("--reset", up)
        self.calls.clear()
        self.state = "Running"
        self.assertIsNone(self.t.save({"exitNode": True, "serve": "tailnet"}))
        self.assertIsNone(self.t.apply())
        self.assertFalse(any(c[0] == "up" for c in self.calls))
        self.assertIn(["set", "--hostname=c65", "--advertise-exit-node=true", "--advertise-routes=192.168.1.0/24"], self.calls)
        self.assertIn(["serve", "reset"], self.calls)
        st = self.t.json(True)
        self.assertEqual((st["status"]["dnsName"], st["status"]["serveUrl"], st["hasAuthKey"]), ("phone.tail1.ts.net", "https://phone.tail1.ts.net", True))
        self.assertIn("Linux", self.t.save({"proxy": True}))
        self.assertIsNotNone(self.t.save({"routes": "nope"}))
        self.assertIsNotNone(self.t.save({"hostname": "-x"}))


if __name__ == "__main__":
    unittest.main()
