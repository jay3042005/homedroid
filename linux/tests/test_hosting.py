"""Web hosting, Cloudflare Tunnel and custom domains."""
import json
import os
import unittest
from unittest import mock

from hdlinux import domains as dm, firewall as fw, hosting
from tests.test_areas import Server


class HostingTest(unittest.TestCase):
    def test_caddy_rules(self):
        rules = fw.parse_rules({"rules": [{"action": "deny", "cidr": "203.0.113.0/24", "scope": "web"},
                                          {"action": "allow", "cidr": "192.168.1.0/24", "scope": "dashboard"}]})
        text = hosting.caddy_rules(rules)
        self.assertIn("client_ip 203.0.113.0/24", text)
        self.assertNotIn("192.168.1.0/24", text)
        self.assertTrue(hosting.caddy_rules([]).startswith("#"))

    def test_ensure_caddyfile(self):
        out = dm.ensure_caddyfile(hosting.default_caddyfile(), "/x/Caddyfile.d")
        self.assertIn("trusted_proxies static 127.0.0.1/8 ::1", out)
        self.assertIn("\nimport /x/Caddyfile.d/*.caddy", out)
        self.assertIn(":8080 {\n\timport homedroid-site", out)
        self.assertEqual(dm.ensure_caddyfile(out, "/x/Caddyfile.d"), out)

    def test_config_and_logs(self):
        sites = [{"host": "blog.example.com", "token": "t", "headers": {"X-A": "1", "-Server": ""},
                  "routes": [("/api", True, ("proxy", 3000))], "target": ("static", "/srv/homedroid/www/blog")}]
        c = dm.caddy_config(sites, "respond 403\n", "/l.log")
        self.assertIn("http://blog.example.com:8080 {", c)
        self.assertIn("uri strip_prefix /api", c)
        self.assertIn("\t\t\t-Server\n", c)
        line = json.dumps({"ts": 1.5, "status": 404, "duration": 0.002, "size": 9, "request": {"host": "blog.example.com:8080", "method": "GET", "uri": "/x", "client_ip": "1.2.3.4"}})
        self.assertEqual(dm.filter_logs([line, "junk"], "BLOG.example.com", "4xx", 10)[0]["status"], 404)
        with self.assertRaises(ValueError):
            dm.domain({"host": "x", "target": {"type": "port", "port": 3000}}, "1", "t", None)
        with self.assertRaises(ValueError):
            dm.domain({"host": "a.example.com", "target": {"type": "port", "port": 8800}}, "1", "t", None)

    def test_api(self):
        s = Server()
        try:
            h = s.app.hosting
            tmp_www = os.path.join(s.tmp, "www")
            loads = []
            with mock.patch.object(hosting, "WWW", tmp_www), \
                 mock.patch.object(hosting.Hosting, "binary", staticmethod(lambda n: f"/usr/bin/{n}")), \
                 mock.patch.object(h, "load", lambda: loads.append(1)), \
                 mock.patch.object(s.modules, "reconcile", lambda: None):
                self.assertEqual(s.req("POST", "/api/domains", {"host": "a.example.com", "target": {"type": "port", "port": 3000}})[0], 409)
                self.assertEqual(s.req("POST", "/api/modules/tunnel/enable", {})[0], 409)
                self.assertEqual(s.req("POST", "/api/modules/tunnel/enable", {"token": "eyJ" + "a" * 40})[0], 200)
                self.assertEqual(s.req("POST", "/api/modules/web/enable", {})[0], 200)
                specs = {x.service: x for x in h.specs()}
                self.assertIn('ExecStart="/usr/bin/caddy" "run"', specs["web"].unit)
                self.assertNotIn("eyJ", specs["tunnel"].unit)  # the token stays out of the unit and ps
                with open(h.caddyfile) as f:
                    text = f.read()
                self.assertIn("admin unix//run/homedroid/caddy-admin.sock|0600", text)
                self.assertIn(f"import {h.snippets}/*.caddy", text)
                st, _, body = s.req("POST", "/api/domains", {"host": "Blog.Example.com", "target": {"type": "static", "path": "blog"}})
                self.assertEqual(st, 200, body)
                with open(os.path.join(h.snippets, "homedroid-domains.caddy")) as f:
                    self.assertIn("http://blog.example.com:8080", f.read())
                self.assertEqual(s.req("POST", "/api/domains", {"host": "blog.example.com", "target": {"type": "port", "port": 9}})[0], 409)
                with mock.patch.object(h, "load", lambda: "bad config"):
                    st, _, body = s.req("POST", "/api/firewall", {"rules": [{"action": "deny", "cidr": "203.0.113.9", "scope": "web"}]})
                    self.assertEqual(st, 409, body)
                    self.assertEqual(s.app.firewall.rules, [])
                st, _, body = s.req("POST", "/api/firewall", {"rules": [{"action": "deny", "cidr": "203.0.113.9", "scope": "web"}]})
                self.assertEqual(st, 200)
                with open(os.path.join(h.snippets, "homedroid-domains.caddy")) as f:
                    self.assertIn("import homedroid-firewall", f.read())
                self.assertEqual(json.loads(s.req("GET", "/api/domains/logs")[2]), {"entries": []})
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
