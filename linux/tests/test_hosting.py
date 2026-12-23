"""Web hosting and Cloudflare Tunnel units."""
import json
import os
import unittest
from unittest import mock

from hdlinux import firewall as fw, hosting
from tests.test_areas import Server


class HostingTest(unittest.TestCase):
    def test_caddy_rules(self):
        rules = fw.parse_rules({"rules": [{"action": "deny", "cidr": "203.0.113.0/24", "scope": "web"},
                                          {"action": "allow", "cidr": "192.168.1.0/24", "scope": "dashboard"}]})
        text = hosting.caddy_rules(rules)
        self.assertIn("client_ip 203.0.113.0/24", text)
        self.assertNotIn("192.168.1.0/24", text)
        self.assertTrue(hosting.caddy_rules([]).startswith("#"))

    def test_units_and_switches(self):
        s = Server()
        try:
            h = s.app.hosting
            tmp_www = os.path.join(s.tmp, "www")
            with mock.patch.object(hosting, "WWW", tmp_www), \
                 mock.patch.object(hosting.Hosting, "binary", staticmethod(lambda n: f"/usr/bin/{n}")), \
                 mock.patch.object(s.modules, "reconcile", lambda: None):
                self.assertEqual(s.req("POST", "/api/modules/tunnel/enable", {})[0], 409)
                self.assertEqual(s.req("POST", "/api/modules/tunnel/enable", {"token": "eyJ" + "a" * 40})[0], 200)
                self.assertEqual(s.req("POST", "/api/modules/web/enable", {})[0], 200)
                specs = {x.service: x for x in h.specs()}
                self.assertIn('ExecStart="/usr/bin/caddy" "run"', specs["web"].unit)
                self.assertIn("TUNNEL_TOKEN=", specs["tunnel"].env_text)
                self.assertNotIn("eyJ", specs["tunnel"].unit)  # the token stays out of the unit and ps
                with open(h.caddyfile) as f:
                    self.assertIn("admin unix//run/homedroid/caddy-admin.sock|0600", f.read())
                self.assertTrue(os.path.exists(os.path.join(tmp_www, "index.html")))
                mods = json.loads(s.req("GET", "/api/modules")[2])
                web = next(c for c in mods["core"] if c["id"] == "web")
                self.assertTrue(web["enabled"])
                with mock.patch.object(h, "reload", lambda: "bad config"):
                    st, _, body = s.req("POST", "/api/firewall", {"rules": [{"action": "deny", "cidr": "203.0.113.9", "scope": "web"}]})
                    self.assertEqual(st, 409, body)
                    self.assertEqual(s.app.firewall.rules, [])
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
