"""Direct Share's pairing endpoints."""
import http.client
import ipaddress
import json
import unittest

from hdlinux import directshare as ds
from tests.test_areas import Server

SDP = "v=0\r\nm=application 9 UDP/DTLS/SCTP webrtc-datachannel\r\na=fingerprint:sha-256 " + ":".join(["ab"] * 32) + "\r\n"


class CoreTest(unittest.TestCase):
    def test_room_flow(self):
        t = [0.0]
        d = ds.DirectShare(lambda: t[0])
        c = d.handle("create", {})
        g = d.handle("join", {"room": c["room"], "token": c["invite"]})
        with self.assertRaises(ds.Problem):
            d.handle("join", {"room": c["room"], "token": c["invite"]})  # the invite works once
        self.assertEqual(d.handle("signal", {"room": c["room"], "token": c["token"], "description": {"type": "offer", "sdp": SDP}}), {"ok": True})
        self.assertEqual(d.handle("poll", {"room": c["room"], "token": g["token"]})["description"]["type"], "offer")
        with self.assertRaises(ds.Problem):
            d.handle("signal", {"room": c["room"], "token": g["token"], "description": {"type": "answer", "sdp": SDP + "a=candidate:1 1 udp 1 203.0.113.5 9 typ srflx\r\n"}})
        t[0] = 1000
        with self.assertRaises(ds.Problem):
            d.handle("poll", {"room": c["room"], "token": c["token"]})  # expired

    def test_lobby_and_scope(self):
        d = ds.DirectShare()
        a = d.handle("enter", {"kind": "phone"}, "s")
        b = d.handle("enter", {"kind": "computer"}, "s")
        d.handle("enter", {"kind": "tablet"}, "other")
        peers = d.handle("devices", {"device": a["device"], "key": a["key"]}, "s")["peers"]
        self.assertEqual([p["kind"] for p in peers], ["computer"])
        seat = d.handle("connect", {"device": a["device"], "key": a["key"], "peer": b["device"]}, "s")
        self.assertTrue(seat["host"])
        self.assertEqual(d.handle("devices", {"device": b["device"], "key": b["key"]}, "s")["connection"]["room"], seat["room"])
        nets = [ipaddress.ip_network("192.168.1.0/24")]
        h = {"Origin": "http://192.168.1.105:8800", "Host": "192.168.1.105:8800"}
        self.assertEqual(ds.scope("192.168.1.20", h, nets), "http://192.168.1.105:8800@192.168.1.0/24")
        self.assertIsNone(ds.scope("203.0.113.9", h, nets))
        self.assertIsNone(ds.scope("127.0.0.1", {**h, "CF-Connecting-IP": "1.2.3.4"}, nets))


class ApiTest(unittest.TestCase):
    def test_create_needs_login_and_page(self):
        s = Server()
        try:
            port = s.httpd.server_address[1]
            c = http.client.HTTPConnection("127.0.0.1", port)
            c.request("POST", "/api/direct-share/create", body="{}", headers={"Content-Type": "application/json", "X-Homedroid-Request": "1"})
            r = c.getresponse()
            self.assertEqual(r.status, 401)
            r.read()
            st, h, body = s.req("POST", "/api/direct-share/create", raw=b"{}", headers={"Content-Type": "application/json"})
            self.assertEqual((st, len(json.loads(body)["room"])), (200, 32))
            st, h, body = s.req("GET", "/share/")
            self.assertEqual(st, 200)
            self.assertIn("frame-ancestors 'none'", h["Content-Security-Policy"])
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
