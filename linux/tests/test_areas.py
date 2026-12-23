"""Files, Wake on LAN and Backups, through the API on a temporary state folder."""
import http.client
import io
import json
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile

from hdlinux import backups as bk, wol
from hdlinux.features import Root as RootFeatures
from hdlinux.files import FileBrowser, resolve, Root
from hdlinux.layout import Layout
from hdlinux.modules import Config, Jobs, Modules
from hdlinux.server import App, serve

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS = os.path.join(REPO, "app", "src", "main", "assets")


class Server:
    def __init__(self):
        self.tmp = tempfile.mkdtemp()
        self.layout = Layout(state=os.path.join(self.tmp, "state"), assets=ASSETS, units=os.path.join(self.tmp, "units"),
                             run=os.path.join(self.tmp, "run"))
        os.makedirs(self.layout.state)
        with open(self.layout.password_file, "w") as fh:
            fh.write("pw\n")
        self.config = Config(self.layout.config)
        self.jobs = Jobs()
        self.modules = Modules(self.layout, self.config, self.jobs)
        self.app = App(self.layout, self.config, self.modules, RootFeatures(self.config, []), self.jobs)
        self.home = os.path.join(self.tmp, "home")
        os.makedirs(self.home)
        self.app.files = FileBrowser(self.modules, self.home)
        self.httpd = serve(self.app, "127.0.0.1", 0)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.cookie = None
        st, h, _ = self.req("POST", "/api/login", {"password": "pw"})
        self.cookie = h["Set-Cookie"].split(";")[0]

    def req(self, method, path, body=None, raw=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        h = {"X-Homedroid-Request": "1", **({"Cookie": self.cookie} if self.cookie else {}), **(headers or {})}
        data = raw if raw is not None else (json.dumps(body) if body is not None else None)
        c.request(method, path, body=data, headers=h)
        r = c.getresponse()
        out = r.read()
        c.close()
        return r.status, dict(r.getheaders()), out

    def close(self):
        self.httpd.shutdown()
        shutil.rmtree(self.tmp)


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def test_resolve_stays_inside(self):
        r = Root("x", "X", self.s.home)
        self.assertIsNone(resolve(r, "../etc/passwd", True))
        os.symlink("/etc", os.path.join(self.s.home, "out"))
        self.assertIsNone(resolve(r, "out/passwd", True))
        self.assertEqual(resolve(r, "out", False), os.path.join(os.path.realpath(self.s.home), "out"))

    def test_upload_list_range_zip_move_delete(self):
        s = self.s
        st, _, body = s.req("GET", "/api/files")
        self.assertEqual(st, 200)
        self.assertIn("home", [r["id"] for r in json.loads(body)])
        self.assertEqual(s.req("POST", "/api/files/home/mkdir?path=docs")[0], 200)
        st, _, _ = s.req("PUT", "/api/files/home?path=docs/a.txt", raw=b"hello world")
        self.assertEqual(st, 201)
        self.assertEqual(s.req("PUT", "/api/files/home?path=docs/a.txt", raw=b"again")[0], 409)
        st, _, body = s.req("GET", "/api/files/home?path=docs")
        self.assertEqual([e["name"] for e in json.loads(body)["entries"]], ["a.txt"])
        st, h, body = s.req("GET", "/api/files/home/download?path=docs/a.txt", headers={"Range": "bytes=6-"})
        self.assertEqual((st, body, h["Content-Range"]), (206, b"world", "bytes 6-10/11"))
        st, h, body = s.req("GET", "/api/files/home/download?path=docs")
        self.assertEqual(zipfile.ZipFile(io.BytesIO(body)).read("a.txt"), b"hello world")
        self.assertEqual(s.req("POST", "/api/files/home/move?path=docs/a.txt", {"to": "docs/b.txt"})[0], 200)
        self.assertEqual(s.req("GET", "/api/files/home?path=../..")[0], 403)
        self.assertEqual(s.req("DELETE", "/api/files/home?path=docs")[0], 200)
        self.assertFalse(os.path.exists(os.path.join(s.home, "docs")))


class WolTest(unittest.TestCase):
    def test_mac_and_packet(self):
        self.assertEqual(wol.parse_mac("3C-7C-3F-12-34-56"), "3c:7c:3f:12:34:56")
        self.assertIsNone(wol.parse_mac("ff:ff:ff:ff:ff:ff"))
        p = wol.magic_packet("3c:7c:3f:12:34:56")
        self.assertEqual((len(p), p[:6]), (102, b"\xff" * 6))

    def test_broadcasts(self):
        j = json.dumps([{"ifname": "lo", "flags": ["UP"], "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]},
                        {"ifname": "wlan0", "flags": ["UP"], "addr_info": [{"family": "inet", "local": "192.168.1.105", "prefixlen": 24}]}])
        self.assertEqual(wol.broadcasts(j), ["192.168.1.255"])

    def test_api(self):
        s = Server()
        try:
            self.assertEqual(s.req("GET", "/api/wol")[0], 409)
            self.assertEqual(s.req("POST", "/api/modules/wol/enable", {})[0], 200)
            st, _, body = s.req("POST", "/api/wol/devices", {"name": "PC", "mac": "3c7c3f123456", "broadcast": "127.255.255.255"})
            d = json.loads(body)
            self.assertEqual((st, d["mac"]), (200, "3c:7c:3f:12:34:56"))
            st, _, body = s.req("POST", "/api/wol/wake", {"id": d["id"]})
            self.assertEqual(st, 200)
            self.assertEqual(s.req("POST", "/api/wol/devices", {"name": "", "mac": "x"})[0], 400)
        finally:
            s.close()


class BackupsTest(unittest.TestCase):
    def test_names_and_retention(self):
        n = bk.file_name("mosquitto", 0)
        self.assertEqual(n, "mosquitto-19700101T000000Z.tar")
        self.assertEqual(bk.parse_name(n, "mosquitto"), 0)
        self.assertIsNone(bk.parse_name("mosquitto-x.tar", "mosquitto"))
        with tempfile.TemporaryDirectory() as d:
            for t in (0, 100, 200):
                open(os.path.join(d, bk.file_name("m", t)), "w").close()
            open(os.path.join(d, bk.file_name("m", 300) + ".partial"), "w").close()
            open(os.path.join(d, bk.pre_restore_name("m", 50)), "w").close()
            open(os.path.join(d, "notes.txt"), "w").close()
            gone = sorted(os.path.basename(p) for p in bk.deletable(d, "m", 2))
            self.assertEqual(gone, sorted([bk.file_name("m", 0), bk.file_name("m", 300) + ".partial"]))
            self.assertEqual(len(bk.listing(d, "m")), 4)

    def test_schedule(self):
        sch = bk.parse_schedule({"kind": "daily", "time": "03:00"})
        now = time.mktime((2026, 12, 23, 4, 0, 0, 0, 0, -1))
        slot = sch.due(0, now)
        self.assertIsNotNone(slot)
        self.assertIsNone(sch.due(int(slot * 1000), now))
        with self.assertRaises(ValueError):
            bk.parse_schedule({"kind": "weekly", "days": []})

    def test_backup_and_restore(self):
        s = Server()
        try:
            dest = os.path.join(s.tmp, "drive")
            os.makedirs(dest)
            s.app.backups.volumes = lambda: [{"label": "Drive", "path": dest, "removable": True, "free": 1, "needsAccess": False}]
            data = os.path.join(s.layout.alpine, "var/lib/homedroid-mosquitto")
            os.makedirs(data)
            with open(os.path.join(data, "mosquitto.conf"), "w") as fh:
                fh.write("original")
            os.makedirs(s.layout.markers, exist_ok=True)
            open(os.path.join(s.layout.markers, "mosquitto"), "w").close()
            st, _, body = s.req("POST", "/api/backups", {"enabled": True, "modules": ["mosquitto"], "destination": dest, "keep": 3,
                                                          "schedule": {"kind": "daily", "time": "03:00"}})
            self.assertEqual(st, 200, body)
            self.assertEqual(s.req("POST", "/api/backups/run", {})[0], 200)
            for _ in range(100):
                if not s.jobs.running:
                    break
                time.sleep(0.05)
            st, _, body = s.req("GET", "/api/backups/files?module=mosquitto")
            files = json.loads(body)["files"]
            self.assertEqual(len(files), 1, s.jobs.json())
            with open(os.path.join(data, "mosquitto.conf"), "w") as fh:
                fh.write("changed")
            self.assertEqual(s.req("POST", "/api/backups/restore", {"module": "mosquitto", "file": files[0]["name"], "confirm": "nope"})[0], 400)
            st, _, _ = s.req("POST", "/api/backups/restore", {"module": "mosquitto", "file": files[0]["name"], "confirm": "Eclipse Mosquitto"})
            self.assertEqual(st, 200)
            for _ in range(100):
                if not s.jobs.running:
                    break
                time.sleep(0.05)
            with open(os.path.join(data, "mosquitto.conf")) as fh:
                self.assertEqual(fh.read(), "original", s.jobs.json())
            st, _, body = s.req("GET", "/api/backups/files?module=mosquitto")
            self.assertEqual(sum(f["preRestore"] for f in json.loads(body)["files"]), 1)
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
