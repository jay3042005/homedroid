"""The Mail page's pure parts and its API before Stalwart is installed."""
import json
import unittest

from hdlinux import mail as m
from tests.test_areas import Server


class CoreTest(unittest.TestCase):
    def test_setup(self):
        s = m.setup({"domain": "Example.com.", "mode": "relay", "relay": {"host": "smtp.x.net", "port": 465, "username": "u", "password": "p"},
                     "spfInclude": "include:spf.x.net, spf.y.net"}, None)
        self.assertEqual(s["hostname"], "mail.example.com")
        self.assertTrue(s["relay"]["implicitTls"])
        self.assertEqual(s["spfInclude"], ["spf.x.net", "spf.y.net"])
        kept = m.setup({"domain": "example.com", "mode": "relay", "relay": {"host": "smtp.x.net", "password": "***"}}, s)
        self.assertEqual(kept["relay"]["password"], "p")
        self.assertEqual(m.public_setup(s)["relay"]["password"], "***")
        for bad in ({"domain": "nodot"}, {"domain": "a.com", "mode": "relay"}, {"domain": "a.com", "address": "not an ip!"},
                    {"domain": "a.com", "dmarcPolicy": "x"}, {"domain": "a.com", "reportEmail": "x"}):
            with self.assertRaises(ValueError):
                m.setup(bad, None)

    def test_plan_and_records(self):
        s = m.setup({"domain": "example.com", "address": "203.0.113.7"}, None)
        lines = [json.loads(x) for x in m.plan(s).splitlines()]
        self.assertEqual(lines[0]["object"], "NetworkListener")
        self.assertIn("0.0.0.0:2525", json.dumps(lines[0]))
        recs = {r["id"]: r for r in m.dns_records(s, [])}
        self.assertEqual(recs["address"]["zone"], "mail.example.com. IN A 203.0.113.7")
        self.assertEqual(recs["spf"]["value"], "v=spf1 mx ip4:203.0.113.7 ~all")
        self.assertTrue(recs["dkim"]["pending"])
        self.assertEqual(m.compare(recs["mx"], ["10 mail.example.com."]), "ok")
        self.assertEqual(m.compare(recs["spf"], ['"v=spf1 mx ip4:203.0.113.7 ~all"', '"google-site-verification=x"']), "ok")
        self.assertEqual(m.compare(recs["dmarc"], ['"google=x"']), "missing")
        self.assertEqual(m.compare(recs["srv-imaps"], ["0 1 993 mail.example.com."]), "ok")

    def test_dkim(self):
        zone = 'v1-rsa-sha256-20260101._domainkey.example.com. IN TXT ( "v=DKIM1; k=rsa; " "p=ABC\\"D" )\nexample.com. IN MX 10 mail.example.com.'
        keys = m.parse_dkim(zone)
        self.assertEqual(keys, [{"selector": "v1-rsa-sha256-20260101", "name": "v1-rsa-sha256-20260101._domainkey.example.com",
                                 "value": 'v=DKIM1; k=rsa; p=ABC"D'}])
        self.assertEqual(m.zone_txt("a" * 300), '("' + "a" * 255 + '" "' + "a" * 45 + '")')

    def test_accounts_and_certs(self):
        self.assertEqual(m.account_name(" Alice.B "), "alice.b")
        self.assertIsNone(m.account_name("a b"))
        self.assertRegex(m.generate_password(), r"^[A-Za-z2-9]{4}(-[A-Za-z2-9]{4}){3}$")
        with self.assertRaises(ValueError):
            m.certificate({"certificate": "x", "privateKey": "y"})
        c = m.client_settings(m.setup({"domain": "example.com"}, None), "a@example.com", "192.168.1.105")
        self.assertEqual(c["home"]["incoming"]["port"], 9930)
        self.assertEqual(c["away"]["outgoing"]["port"], 465)


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def test_not_installed(self):
        st, _, body = self.s.req("GET", "/api/mail")
        self.assertEqual(st, 200)
        self.assertEqual(json.loads(body)["phase"], "not_installed")
        st, _, body = self.s.req("POST", "/api/mail/setup", {"domain": "example.com"})
        self.assertEqual(st, 409)
        self.assertEqual(self.s.req("GET", "/api/mail/dns")[0], 409)


if __name__ == "__main__":
    unittest.main()
