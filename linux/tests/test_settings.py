"""Settings, diagnostics and the DNS for apps."""
import json
import os
import tempfile
import unittest
from unittest import mock

from hdlinux import alpine, diagnostics as dg, server
from tests.test_areas import Server


class RedactTest(unittest.TestCase):
    def test_secrets_and_identifiers(self):
        cases = {
            "AdGuard Home login: admin / hunter2hunter2": "AdGuard Home login: admin / ***",
            "rpc_secret=abc123 user=bob": "rpc_secret=*** user=bob",
            '{"adminToken": "xyz", "port": 80}': '{"adminToken": "***", "port": 80}',
            "--api-key s3cr3t --port 9": "--api-key *** --port 9",
            "Authorization: Bearer abcdefghijkl": "Authorization: ***",
            "fetch https://me:pw@example.com/x": "fetch https://me:***@example.com/x",
            "from 192.168.1.20 and 8.8.8.8": "from 192.168.1.20 and [ip]",
            "mail jay@example.com mac aa:bb:cc:dd:ee:ff": "mail [email] mac [mac]",
            "v6 2001:db8::1 lo ::1": "v6 [ip] lo ::1",
            "token tskey-auth-abcdef": "token ***",
        }
        for given, want in cases.items():
            self.assertEqual(dg.redact(given), want, given)
        self.assertEqual(dg.redact_all(["-----BEGIN OPENSSH PRIVATE KEY-----", "AAAA", "-----END OPENSSH PRIVATE KEY-----", "ok"]),
                         ["[private key removed]", "***", "***", "ok"])

    def test_cap(self):
        r = {"generatedAt": "x", "version": "v", "model": "m", "os": "Arch", "kernel": "7.4", "arch": "aarch64", "ramFreeMb": 1,
             "ramTotalMb": 2, "storageFreeMb": 3, "storageTotalMb": 4, "uptimeS": 3700, "battery": {}, "modules": [],
             "job": None, "services": [{"name": "a", "state": "running", "restarts": 0, "log": ["x" * 900] * 80}]}
        text = dg.format_report(r, max_bytes=4096)
        self.assertLessEqual(len(text.encode()), 4096)
        self.assertIn("[truncated: the report is limited to 4 KB]", text)
        self.assertIn("Uptime: 1h 1m", dg.format_report(r))


class DnsTest(unittest.TestCase):
    def test_parse(self):
        self.assertEqual(alpine.parse_dns("1.1.1.1, 9.9.9.9"), ["1.1.1.1", "9.9.9.9"])
        self.assertEqual(alpine.parse_dns(""), [])
        self.assertIsNone(alpine.parse_dns("1.1.1.1 2.2.2.2 3.3.3.3 4.4.4.4"))
        self.assertIsNone(alpine.parse_dns("fe80::1"))
        self.assertIsNone(alpine.parse_dns("dns.google"))
        self.assertEqual(alpine.parse_dns("2606:4700:4700::1111"), ["2606:4700:4700::1111"])

    def test_ssh_port(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = os.path.join(d, "sshd_config")
            self.assertEqual(server.ssh_port(cfg), 22)
            with open(cfg, "w") as fh:
                fh.write("#Port 22\nPort 2222\n")
            self.assertEqual(server.ssh_port(cfg), 2222)
            os.makedirs(cfg + ".d")
            with open(os.path.join(cfg + ".d", "10-port.conf"), "w") as fh:
                fh.write("Port 8022\n")
            self.assertEqual(server.ssh_port(cfg), 8022)


class SettingsApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def test_password_change(self):
        s = self.s
        with mock.patch.object(server, "autostart", lambda: True), mock.patch.object(server, "ssh_port", lambda: 22):
            st, _, body = s.req("POST", "/api/settings", {"password": "newpassword123", "currentPassword": "wrong"})
            self.assertEqual(st, 403)
            self.assertEqual(s.req("POST", "/api/settings", {"password": "short", "currentPassword": "pw"})[0], 400)
            old = s.cookie
            st, h, body = s.req("POST", "/api/settings", {"password": "newpassword123", "currentPassword": "pw", "sshPort": 22,
                                                          "autostart": True, "memoryOnlyLogs": False})
            self.assertEqual(st, 200, body)
            with open(s.layout.password_file) as fh:
                self.assertEqual(fh.read(), "newpassword123\n")
            self.assertEqual(oct(os.stat(s.layout.password_file).st_mode & 0o777), "0o600")
            self.assertEqual(s.req("GET", "/api/settings")[0], 401)  # the old session is signed out
            s.cookie = h["Set-Cookie"].split(";")[0]
            self.assertNotEqual(s.cookie, old)
            self.assertEqual(s.req("GET", "/api/settings")[0], 200)
            self.assertEqual(s.req("POST", "/api/settings", {"sshPort": 2200})[0], 400)
            self.assertEqual(s.req("POST", "/api/settings", {"appsDns": "nope"})[0], 400)
            st, _, _ = s.req("POST", "/api/settings", {"appsDns": "1.1.1.1 9.9.9.9"})
            self.assertEqual(st, 200)
            self.assertEqual(json.loads(s.req("GET", "/api/settings")[2])["appsDns"], "1.1.1.1, 9.9.9.9")

    def test_diagnostics_and_logs(self):
        st, h, body = self.s.req("GET", "/api/diagnostics")
        self.assertEqual(st, 200)
        self.assertIn("homedroid-diagnostics-", h["Content-Disposition"])
        self.assertIn(b"== Modules ==", body)
        st, _, body = self.s.req("GET", "/api/services/adguard/logs")
        self.assertEqual((st, json.loads(body)["name"]), (200, "adguard"))


if __name__ == "__main__":
    unittest.main()
