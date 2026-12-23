"""Desktop & MacroPads: the deck model, assets, pairing, and an action carried to a paired computer and back."""
import http.client
import json
import threading
import time
import unittest

from hdlinux import macropads as mp
from tests.test_areas import Server


class CoreTest(unittest.TestCase):
    def test_validate(self):
        deck = mp.starter()
        mp.validate(deck)
        bad = json.loads(json.dumps(deck))
        bad["profiles"][0]["pages"][0]["buttons"][1]["row"] = 0
        bad["profiles"][0]["pages"][0]["buttons"][1]["col"] = 0
        with self.assertRaisesRegex(ValueError, "same cell"):
            mp.validate(bad)
        for a in ({"kind": "hotkey", "keys": ["ctrl", "ctrl"]}, {"kind": "http", "method": "GET", "url": "http://u:p@x/"},
                  {"kind": "media", "key": "louder"}, {"kind": "sequence", "steps": [{"kind": "page", "page": "x"}]}):
            with self.assertRaises(ValueError):
                mp.validate_action(a)
        mp.validate_action({"kind": "sequence", "steps": [{"kind": "text", "text": "hi"}, {"kind": "key", "key": "f12"}]})
        with self.assertRaises(ValueError):
            mp.validate_look({"bg": {"type": "gradient"}})
        mp.validate_look(mp.themes_json()[1]["look"])

    def test_pairing(self):
        now = [1000.0]
        p = mp.Pairing(now=lambda: now[0], generate=lambda: "123456")
        p.issue()
        self.assertEqual(p.consume("10.0.0.2", "000000"), 403)
        self.assertEqual(p.consume("10.0.0.2", "123456"), 200)
        self.assertEqual(p.consume("10.0.0.2", "123456"), 403)  # used up
        p.issue()
        for _ in range(3):
            p.consume("10.0.0.2", "1")
        self.assertEqual(p.consume("10.0.0.2", "123456"), 429)  # five tries a minute
        now[0] += 61
        self.assertEqual(p.consume("10.0.0.2", "123456"), 200)
        self.assertEqual(mp.Pairing.client_key("2001:db8:1:2:3::9"), mp.Pairing.client_key("2001:db8:1:2:ffff::1"))

    def test_assets(self):
        import tempfile
        a = mp.Assets(tempfile.mkdtemp())
        aid = a.put("image", b"\x89PNG\r\n\x1a\nrest", "logo")
        self.assertTrue(a.has(aid, "image"))
        self.assertEqual(a.list()[0]["name"], "logo")
        with self.assertRaises(ValueError):
            a.put("font", b"\x89PNGxx")


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def test_pair_and_press(self):
        s = self.s
        code = json.loads(s.req("POST", "/api/desktop/pair")[2])["code"]
        st, _, body = s.req("POST", "/desktop/v1/pair", raw=json.dumps({"code": code, "name": "Desk", "os": "linux", "version": "1.0"}),
                            headers={"Cookie": ""})
        self.assertEqual(st, 200, body)
        tok = json.loads(body)["token"]
        self.assertEqual(len(json.loads(s.req("GET", "/api/desktop/computers")[2])), 1)
        self.assertEqual(s.req("GET", "/desktop/v1/hello", headers={"Authorization": "Bearer " + "0" * 64, "Cookie": ""})[0], 401)
        # the computer opens its event stream, receives the action and acknowledges it
        port = s.httpd.server_address[1]
        got = []

        def computer():
            c = http.client.HTTPConnection("127.0.0.1", port, timeout=20)
            c.request("GET", "/desktop/v1/events", headers={"Authorization": "Bearer " + tok})
            r = c.getresponse()
            while True:
                line = r.fp.readline()
                if not line:
                    break
                line = line.strip()
                if not line.startswith(b"{"):
                    continue
                ev = json.loads(line)
                got.append(ev)
                if ev["type"] == "action":
                    s.req("POST", "/desktop/v1/ack", raw=json.dumps({"id": ev["id"], "ok": True}),
                          headers={"Authorization": "Bearer " + tok, "Cookie": ""})
                    break
            c.close()
        t = threading.Thread(target=computer, daemon=True)
        t.start()
        for _ in range(100):
            if any(c["online"] for c in json.loads(s.req("GET", "/api/desktop/computers")[2])):
                break
            time.sleep(0.05)
        st, _, body = s.req("POST", "/api/macropads/press", {"profile": "p-default", "page": "pg-1", "button": "b-1"})
        self.assertEqual(st, 200, body)
        t.join(5)
        self.assertEqual(got[1]["action"], {"kind": "media", "key": "play_pause"})
        # the deck saves, and a disabled button says so
        deck = json.loads(s.req("GET", "/api/macropads")[2])
        self.assertEqual(deck["computers"][0]["name"], "Desk")
        self.assertEqual(s.req("PUT", "/api/macropads", deck)[0], 200)
        st, _, body = s.req("POST", "/api/macropads/press", {"profile": "p-default", "page": "pg-1", "button": "b-15"})
        self.assertEqual(st, 409)
        self.assertEqual(len(json.loads(s.req("GET", "/api/macropads/themes")[2])), 7)


if __name__ == "__main__":
    unittest.main()
