"""The Firewall page's rules."""
import json
import unittest

from hdlinux import firewall as fw
from tests.test_areas import Server


class RulesTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(fw.cidr_text(fw.parse_cidr("192.168.1.77/24")), "192.168.1.0/24")
        self.assertEqual(fw.cidr_text(fw.parse_cidr("::ffff:10.0.0.0/104")), "10.0.0.0/8")
        self.assertEqual(fw.cidr_text(fw.parse_cidr("2001:db8::1")), "2001:db8::1")
        for bad in ("010.0.0.1", "1.2.3.4/33", "nope", ""):
            self.assertIsNone(fw.parse_cidr(bad), bad)
        with self.assertRaises(ValueError):
            fw.parse_rules({"rules": [{"action": "maybe", "cidr": "1.2.3.4"}]})

    def test_allows(self):
        rules = fw.parse_rules({"rules": [{"action": "allow", "cidr": "192.168.1.0/24", "scope": "dashboard"},
                                          {"action": "deny", "cidr": "192.168.1.66", "scope": "all"}]})
        ip = fw.parse_ip
        self.assertTrue(fw.allows(rules, "dashboard", ip("192.168.1.5")))
        self.assertTrue(fw.allows(rules, "dashboard", ip("::ffff:192.168.1.5")))
        self.assertFalse(fw.allows(rules, "dashboard", ip("192.168.1.66")))
        self.assertFalse(fw.allows(rules, "dashboard", ip("10.0.0.1")))
        self.assertTrue(fw.allows(rules, "web", ip("10.0.0.1")))
        self.assertFalse(fw.allows(rules, "web", ip("192.168.1.66")))
        self.assertFalse(fw.allows(rules, "dashboard", None))

    def test_api(self):
        s = Server()
        try:
            st, _, body = s.req("GET", "/api/firewall")
            self.assertEqual(json.loads(body)["you"], "127.0.0.1")
            st, _, body = s.req("POST", "/api/firewall", {"rules": [{"action": "allow", "cidr": "10.0.0.0/8", "scope": "dashboard"}]})
            self.assertEqual(st, 409)  # would lock this browser out
            st, _, body = s.req("POST", "/api/firewall", {"rules": [{"action": "deny", "cidr": "10.0.0.0/8", "note": "test"}]})
            self.assertEqual((st, json.loads(body)["rules"][0]["note"]), (200, "test"))
            s.app.firewall.rules = fw.parse_rules({"rules": [{"action": "deny", "cidr": "127.0.0.1", "scope": "dashboard"}]})
            self.assertEqual(s.req("GET", "/")[0], 403)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
