"""Network tools: validation, parsers and the TCP check."""
import json
import socket
import time
import unittest

from hdlinux import network as nw
from tests.test_areas import Server


class PureTest(unittest.TestCase):
    def test_commands(self):
        self.assertEqual(nw.command("ping", {"host": "192.168.1.1"}), ["ping", "-c", "5", "-W", "2", "192.168.1.1"])
        self.assertIn("@1.1.1.1", nw.command("dns", {"host": "example.com", "server": "1.1.1.1", "type": "MX"}))
        self.assertIn("--top-ports", nw.command("scan", {"host": "192.168.1.0/24"}))
        for bad in ({"host": "-oX"}, {"host": "a b"}, {"host": "300.1.1.1"}):
            with self.assertRaises(ValueError):
                nw.command("ping", bad)
        with self.assertRaises(ValueError):
            nw.command("scan", {"host": "10.0.0.0/16"})
        with self.assertRaises(ValueError):
            nw.command("http", {"url": "http://u:p@example.com/"})
        self.assertEqual(len(nw.subnet("192.168.1.7/24")), 254)

    def test_parsers(self):
        out = "Nmap scan report for 192.168.1.5\n22/tcp open  ssh\n80/tcp closed http\nNmap scan report for 192.168.1.9\n"
        self.assertEqual(nw.nmap(out), [{"ip": "192.168.1.5", "ports": [22]}, {"ip": "192.168.1.9", "ports": []}])
        self.assertEqual(nw.curl("Status=200\nDownload=1250000.5\nExpire date: Jan 1 2027"),
                         {"Status": 200.0, "Download": 1250000.5, "certExpiry": "Jan 1 2027"})
        self.assertEqual(nw.ssdp("HTTP/1.1 200 OK\r\nSERVER: Router/1\r\n")["server"], "Router/1")
        self.assertTrue(nw.ping_denied("ping: socket: Operation not permitted"))
        d = nw.Discovery(lambda: json.dumps([{"ifname": "wlan0", "flags": ["UP"], "addr_info": [
            {"family": "inet", "local": "192.168.1.105", "prefixlen": 16}]}]))
        self.assertEqual(d.own_subnet()[0], "192.168.1.1")


class ApiTest(unittest.TestCase):
    def test_tcp_check(self):
        s = Server()
        lst = socket.socket()
        lst.bind(("127.0.0.1", 0))
        lst.listen()
        try:
            self.assertEqual(s.req("POST", "/api/network/run/tcp", {"host": "127.0.0.1", "port": 1})[0], 409)
            mods = json.loads(s.req("GET", "/api/modules")[2])
            self.assertIn("network", [c["id"] for c in mods["core"]])
            s.config.set("networkEnabled", True)
            st, _, body = s.req("POST", "/api/network/run/tcp", {"host": "127.0.0.1", "port": str(lst.getsockname()[1])})
            self.assertEqual(st, 200, body)
            for _ in range(100):
                jobs = json.loads(s.req("GET", "/api/network")[2])["jobs"]
                if jobs and not jobs[0]["running"]:
                    break
                time.sleep(0.05)
            self.assertEqual(jobs[0]["output"].count("connected in"), 5)
            self.assertEqual(s.req("POST", "/api/modules/network/disable", {})[0], 200)
            self.assertFalse(s.config.get("networkEnabled"))
        finally:
            lst.close()
            s.close()


if __name__ == "__main__":
    unittest.main()
