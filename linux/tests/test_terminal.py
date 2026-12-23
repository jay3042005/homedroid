"""The web terminal, the SSH page and port forwarding."""
import base64
import hashlib
import json
import os
import socket
import struct
import tempfile
import threading
import time
import unittest

from hdlinux import portforward as pf, terminal
from tests.test_areas import Server


def ws_frame(data: bytes, op=2) -> bytes:
    mask = os.urandom(4)
    n = len(data)
    head = bytes([0x80 | op, 0x80 | n]) if n < 126 else bytes([0x80 | op, 0x80 | 126]) + struct.pack(">H", n)
    return head + mask + bytes(c ^ mask[i & 3] for i, c in enumerate(data))


def ws_read(sock) -> tuple[int, bytes]:
    def read(n):
        b = b""
        while len(b) < n:
            c = sock.recv(n - len(b))
            if not c:
                raise EOFError
            b += c
        return b
    b0, b1 = read(2)
    n = b1 & 0x7F
    if n == 126:
        n = struct.unpack(">H", read(2))[0]
    elif n == 127:
        n = struct.unpack(">Q", read(8))[0]
    return b0 & 0x0F, read(n)


class TerminalTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.s.config.set("terminalUser", "root")

    def tearDown(self):
        self.s.close()

    def handshake(self, origin=True):
        port = self.s.httpd.server_address[1]
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        key = base64.b64encode(os.urandom(16)).decode()
        req = (f"GET /api/terminal?cols=100&rows=30 HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\nUpgrade: websocket\r\nConnection: Upgrade\r\n"
               f"Sec-WebSocket-Key: {key}\r\nSec-WebSocket-Version: 13\r\nCookie: {self.s.cookie}\r\n"
               + (f"Origin: http://127.0.0.1:{port}\r\n" if origin else "") + "\r\n")
        sock.sendall(req.encode())
        head = b""
        while b"\r\n\r\n" not in head:
            head += sock.recv(1)
        return sock, key, head.decode()

    def test_refuses_other_origin(self):
        sock, _, head = self.handshake(origin=False)
        self.assertIn(" 403 ", head.splitlines()[0])
        sock.close()

    def test_shell_round_trip(self):
        sock, key, head = self.handshake()
        self.assertIn(" 101 ", head.splitlines()[0])
        accept = base64.b64encode(hashlib.sha1((key + terminal.GUID).encode()).digest()).decode()
        self.assertIn(accept, head)
        sock.sendall(ws_frame(json.dumps({"cols": 120, "rows": 40}).encode(), op=1))
        sock.sendall(ws_frame(b"stty size; echo done$((40+2))\n"))
        out = b""
        deadline = time.time() + 10
        while b"done42" not in out and time.time() < deadline:
            op, data = ws_read(sock)
            out += data
        self.assertIn(b"done42", out)
        self.assertIn(b"40 120", out)
        sock.sendall(ws_frame(b"exit\n"))
        try:
            while ws_read(sock)[0] != 8:
                pass
        except (EOFError, OSError):
            pass
        sock.close()
        for _ in range(50):
            st, _, body = self.s.req("GET", "/api/ssh/sessions")
            if json.loads(body):
                break
            time.sleep(0.1)
        self.assertEqual(json.loads(body)[0]["via"], "web")


class SshTest(unittest.TestCase):
    KEY = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIHq1gQ0eXgT6U1s3wq4n2bH3bM9VvF2y8m0Yq4b7q1Zk laptop"

    def test_keys_history_journal(self):
        s = Server()
        try:
            home = os.path.join(s.tmp, "u")
            os.makedirs(home)
            s.app.ssh.user = lambda: type("U", (), {"pw_dir": home, "pw_uid": os.getuid(), "pw_gid": os.getgid(), "pw_name": "u"})()
            self.assertEqual(s.req("POST", "/api/ssh/keys", {"key": "nope"})[0], 400)
            self.assertEqual(s.req("POST", "/api/ssh/keys", {"key": self.KEY, "name": "Work laptop"})[0], 200)
            self.assertEqual(s.req("POST", "/api/ssh/keys", {"key": self.KEY})[0], 409)
            st, _, body = s.req("GET", "/api/ssh/keys")
            keys = json.loads(body)
            self.assertEqual((keys[0]["name"], keys[0]["type"]), ("Work laptop", "ssh-ed25519"))
            self.assertEqual(oct(os.stat(os.path.join(home, ".ssh", "authorized_keys")).st_mode & 0o777), "0o600")
            fp = keys[0]["fingerprint"]
            s.app.ssh.journal = lambda: [json.dumps({"__REALTIME_TIMESTAMP": str(int((time.time() - 5) * 1e6)),
                                                     "MESSAGE": f"Accepted publickey for u from 192.168.1.20 port 5555 ssh2: ED25519 {fp}"}),
                                         json.dumps({"__REALTIME_TIMESTAMP": "1000000", "MESSAGE": "Invalid user admin from 1.2.3.4 port 1"})]
            st, _, body = s.req("GET", "/api/ssh/sessions")
            ss = json.loads(body)
            self.assertEqual([(x["key"], x["ip"]) for x in ss if not x.get("failed")], [("Work laptop", "192.168.1.20")])
            self.assertEqual([x["failed"] for x in ss if x.get("failed")], ["unknown user"])
            s.req("DELETE", "/api/ssh/sessions")
            self.assertEqual(json.loads(s.req("GET", "/api/ssh/sessions")[2]), [])
            self.assertEqual(s.req("DELETE", f"/api/ssh/keys?fingerprint={fp.replace('+', '%2B')}")[0], 200)
            self.assertEqual(json.loads(s.req("GET", "/api/ssh/keys")[2]), [])
            with open(os.path.join(home, ".bash_history"), "w") as fh:
                fh.write("ls\n#1766448000\nuptime\n")
            h = json.loads(s.req("GET", "/api/ssh/history")[2])
            self.assertEqual(h["phone"], [{"time": 1766448000, "command": "uptime"}, {"time": None, "command": "ls"}])
        finally:
            s.close()


class PortForwardTest(unittest.TestCase):
    def test_hosts(self):
        self.assertEqual(pf.clean_host(" 192.168.1.20 "), "192.168.1.20")
        self.assertEqual(pf.clean_host("NAS.lan."), "nas.lan")
        for bad in ("127.0.0.1", "8.8.8.8", "localhost", "1.2.3", "a b", "fe80::1%wlan0"):
            with self.assertRaises(ValueError):
                pf.clean_host(bad)

    def test_clients(self):
        self.assertTrue(pf.client_allowed("192.168.1.9", "all"))
        self.assertTrue(pf.client_allowed("100.101.1.2", "all"))
        self.assertFalse(pf.client_allowed("2001:db8::1", "all"))
        self.assertFalse(pf.client_allowed("192.168.1.9", "localhost"))

    def test_rules(self):
        new = map("abcdefgh".__getitem__, range(8)).__next__
        rules = pf.upsert([], {"listenPort": "2222", "host": "192.168.1.20", "port": 22}, set(), new)
        with self.assertRaises(ValueError):
            pf.upsert(rules, {"listenPort": 2222, "host": "192.168.1.21", "port": 22, "protocol": "both"}, set(), new)
        with self.assertRaises(ValueError):
            pf.upsert(rules, {"listenPort": 8096, "host": "192.168.1.21", "port": 22}, {8096}, new)
        rules = pf.upsert(rules, {"listenPort": 2222, "host": "192.168.1.21", "port": 53, "protocol": "udp"}, set(), new)
        self.assertEqual([r.name for r in rules], ["192.168.1.20:22", "192.168.1.21:53"])
        rules[1].id = "b"
        moved = pf.upsert(rules, {"id": "a", "listenPort": 2222, "host": "192.168.1.30", "port": 22}, set(), new)
        stop, start = pf.diff({r.id: r for r in rules}, moved)
        self.assertEqual((stop, [r.id for r in start]), (["a"], ["a"]))
        renamed = pf.upsert(rules, {"id": "a", "name": "x", "listenPort": 2222, "host": "192.168.1.20", "port": 22}, set(), new)
        self.assertEqual(pf.diff({r.id: r for r in rules}, renamed), ([], []))
        self.assertEqual(len(pf.load(json.dumps({"rules": [vars(r) for r in rules] + [{"id": "z"}]}))), 2)

    def test_relay(self):
        echo = socket.socket()
        echo.bind(("127.0.0.1", 0))
        echo.listen()

        def serve():
            c, _ = echo.accept()
            c.sendall(c.recv(100).upper())
            c.close()
        threading.Thread(target=serve, daemon=True).start()
        free = socket.socket()
        free.bind(("127.0.0.1", 0))
        port = free.getsockname()[1]
        free.close()
        rule = pf.Rule("r", "test", port, "x", echo.getsockname()[1], "tcp", "all", True)
        f = pf.Forwarder(rule, "127.0.0.1", lambda h: ["127.0.0.1"], [0], threading.Lock())
        try:
            c = socket.create_connection(("127.0.0.1", port), timeout=5)
            c.sendall(b"hello")
            self.assertEqual(c.recv(100), b"HELLO")
            c.close()
            time.sleep(0.2)
            self.assertEqual((f.bytes_up, f.bytes_down), (5, 5))
        finally:
            f.close()
            echo.close()

    def test_api(self):
        with tempfile.TemporaryDirectory() as d:
            p = pf.PortForwards(os.path.join(d, "f.json"), lambda: {8096}, ip_json=lambda: "[]")
            p.start()
            try:
                st, out = p.handle("POST", [], {"listenPort": 0, "host": "192.168.1.20", "port": 22})
                self.assertEqual(st, 400)
                st, out = p.handle("POST", [], {"listenPort": 40222, "host": "192.168.1.20", "port": 22, "bind": "localhost"})
                self.assertEqual((st, out["rules"][0]["state"]), (200, "listening"))
                self.assertIn(8096, out["reserved"])
                rid = out["rules"][0]["id"]
                self.assertEqual(pf.PortForwards(os.path.join(d, "f.json")).rules[0].id, rid)
                st, out = p.handle("DELETE", [rid], {})
                self.assertEqual((st, out["rules"]), (200, []))
            finally:
                p.stop()


if __name__ == "__main__":
    unittest.main()
