"""Dynamic DNS with a fake network."""
import json
import os
import tempfile
import unittest

from hdlinux import ddns


class Fake:
    def __init__(self):
        self.calls = []
        self.records = {}

    def __call__(self, method, url, body=None, auth=None):
        self.calls.append((method, url, body, auth))
        if "ipify" in url and "api6" not in url:
            return 200, "203.0.113.9\n"
        if "icanhazip" in url or "amazonaws" in url or "api6" in url:
            return 200, "2001:db8::9"
        if "duckdns" in url:
            return (200, "OK") if "token=good" in url else (200, "KO")
        if "/zones?name=" in url:
            return 200, json.dumps({"result": [{"id": "z" * 32}]})
        if "dns_records?" in url:
            return 200, json.dumps({"result": []})
        if url.endswith("/dns_records") and method == "POST":
            self.records[body["type"]] = body["content"]
            return 200, "{}"
        return 404, json.dumps({"errors": [{"message": "nope"}]})


class DdnsTest(unittest.TestCase):
    def test_entry(self):
        e = ddns.entry({"provider": "duckdns", "domain": "MyHome.duckdns.org, other", "token": "t"}, "1", None)
        self.assertEqual(e["domain"], "myhome,other")
        e2 = ddns.entry({"provider": "duckdns", "domain": "myhome", "token": "***"}, "1", {**e, "ip": "1.2.3.4"})
        self.assertEqual(e2["token"], "t")
        with self.assertRaises(ValueError):
            ddns.entry({"provider": "cloudflare", "token": "t", "zone": "example.com", "record": "nodot"}, "1", None)
        self.assertEqual(ddns.public(e)["token"], "***")
        self.assertIsNone(ddns.parse_ip("192.168.1.2", False))
        self.assertEqual(ddns.parse_ip("203.0.113.9\nx", False), "203.0.113.9")

    def test_due(self):
        e = {"enabled": True, "result": "ok", "ip": "1.1.1.1", "lastUpdate": 0}
        self.assertTrue(ddns.due(e, "1.1.1.2", None, 1000))
        self.assertFalse(ddns.due({**e, "lastUpdate": 1000}, "1.1.1.1", None, 2000))
        self.assertTrue(ddns.due({**e, "lastUpdate": 0}, "1.1.1.1", None, ddns.REFRESH_S * 1000 + 1))

    def test_api(self):
        with tempfile.TemporaryDirectory() as d:
            net = Fake()
            dd = ddns.Ddns(os.path.join(d, "ddns.json"), call=net)
            st, out = dd.handle("POST", [], {"provider": "duckdns", "domain": "myhome", "token": "good"})
            self.assertEqual((st, out["result"], out["ip"], out["token"]), (200, "ok", "203.0.113.9", "***"))
            self.assertEqual(oct(os.stat(os.path.join(d, "ddns.json")).st_mode & 0o777), "0o600")
            st, out = dd.handle("POST", [], {"provider": "duckdns", "domain": "bad", "token": "bad"})
            self.assertEqual(out["result"], "error")
            st, out = dd.handle("POST", [], {"provider": "cloudflare", "zone": "example.com", "record": "home.example.com",
                                             "token": "cf", "ipv6": True})
            self.assertEqual(out["result"], "ok", out)
            self.assertEqual(net.records, {"A": "203.0.113.9", "AAAA": "2001:db8::9"})
            self.assertEqual(dd.handle("DELETE", [out["id"]], {})[0], 200)
            self.assertEqual(len(dd.handle("GET", [], {})[1]["entries"]), 2)


if __name__ == "__main__":
    unittest.main()
