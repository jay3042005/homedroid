import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

from hdlinux import catalog, logins
from hdlinux.features import Root
from hdlinux.layout import Layout
from hdlinux.modules import Config, Jobs, Modules
from hdlinux.server import App, serve

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
ASSETS = os.path.join(REPO, "app", "src", "main", "assets")


def write(path, text, mode=0o600):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w") as fh:
        fh.write(text)
    os.chmod(path, mode)


class SecretFileTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        self.root = os.path.join(self.tmp, "alpine")
        self.data = os.path.join(self.tmp, "appdata", "n8n")
        write(os.path.join(self.root, "var/lib/x/pw"), "s3cret\n")
        write(os.path.join(self.data, "n8n/.homedroid-password"), "datapw")
        write(os.path.join(self.tmp, "outside"), "host-secret")

    def tearDown(self):
        shutil.rmtree(self.tmp)

    def test_reads_rootfs_and_data_paths(self):
        self.assertEqual(logins.read(self.root, None, "/var/lib/x/pw"), "s3cret")
        self.assertEqual(logins.read(self.root, self.data, "@data/n8n/.homedroid-password"), "datapw")

    def test_refuses_escapes(self):
        self.assertIsNone(logins.read(self.root, None, "/../outside"))
        self.assertIsNone(logins.read(self.root, self.data, "@data/../../outside"))
        os.symlink(os.path.join(self.tmp, "outside"), os.path.join(self.root, "var/lib/x/link"))
        self.assertIsNone(logins.read(self.root, None, "/var/lib/x/link"))
        self.assertIsNone(logins.read(self.root, None, "/var/lib/x"))  # a folder

    def test_extract(self):
        self.assertEqual(logins.extract("rpc-secret=abc\nother=1\n", r"^rpc-secret=(\S+)$"), "abc")
        self.assertIsNone(logins.extract("two words", None))
        self.assertIsNone(logins.extract("", None))
        self.assertIsNone(logins.extract("x" * 200, None))

    def test_render_waits_for_every_field(self):
        f = [catalog.NoticeField("user", "/u"), catalog.NoticeField("password", "/p")]
        vals = {"/u": "admin", "/p": None}
        self.assertIsNone(logins.render("{user} / {password}", f, lambda x: vals[x.file]))
        vals["/p"] = "pw"
        self.assertEqual(logins.render("{user} / {password}", f, lambda x: vals[x.file]), "admin / pw")
        self.assertEqual(logins.render("{user} / {password}", f, lambda x: vals[x.file], mask=True),
                         f"{logins.MASK} / {logins.MASK}")

    def test_log_notice_takes_the_newest_match(self):
        lines = ["Homedroid media stack: old", "noise", "Homedroid media stack: new login"]
        self.assertEqual(logins.log_notice(lines, r"^Homedroid media stack: (.+)$", "$1"), "new login")
        self.assertIsNone(logins.log_notice(["noise"], r"^x(.+)$", "$1"))


class ConnectionApiTest(unittest.TestCase):
    """An AdGuard Home installed before this change: its password file is already in the rootfs."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        layout = Layout(state=os.path.join(cls.tmp, "state"), assets=ASSETS, units=os.path.join(cls.tmp, "units"))
        os.makedirs(layout.state)
        write(layout.password_file, "correct horse\n")
        write(os.path.join(layout.alpine, "var/lib/adguardhome/.initial-password"), "Adg-Pass-123")
        write(os.path.join(layout.alpine, "var/lib/homedroid-mosquitto/default-password"), "mqtt-pw\n")
        for app_id in ("adguard", "mosquitto", "syncthing"):
            write(os.path.join(layout.markers, app_id), "", 0o644)
        config = Config(layout.config)
        jobs = Jobs()
        cls.httpd = serve(App(layout, config, Modules(layout, config, jobs), Root(config, []), jobs), "127.0.0.1", 0)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()
        c = http.client.HTTPConnection("127.0.0.1", cls.httpd.server_address[1], timeout=20)
        c.request("POST", "/api/login", json.dumps({"password": "correct horse"}), {"X-Homedroid-Request": "1"})
        r = c.getresponse()
        r.read()
        cls.cookie = r.getheader("Set-Cookie").split(";")[0]

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp)

    def get(self, path):
        c = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=20)
        c.request("GET", path, headers={"Cookie": self.cookie})
        r = c.getresponse()
        return r.status, r.getheader("Cache-Control"), json.loads(r.read())

    def test_card_shows_a_masked_login_with_a_connection_button(self):
        _, _, mods = self.get("/api/modules")
        adguard = next(a for a in mods["apps"] if a["id"] == "adguard")
        self.assertTrue(adguard["hasLoginNotice"])
        self.assertIn(logins.MASK, adguard["notice"])
        self.assertNotIn("Adg-Pass-123", json.dumps(mods))
        mosquitto = next(a for a in mods["apps"] if a["id"] == "mosquitto")
        self.assertTrue(mosquitto["hasConnection"])

    def test_notice_gives_the_real_login(self):
        status, cache, body = self.get("/api/modules/adguard/notice")
        self.assertEqual(status, 200)
        self.assertEqual(cache, "no-store")
        self.assertIn("admin / Adg-Pass-123", body["notice"])

    def test_connection_details(self):
        status, _, body = self.get("/api/modules/mosquitto/connection")
        self.assertEqual((status, body), (200, {"port": 18830, "username": "homedroid", "password": "mqtt-pw"}))

    def test_not_generated_yet(self):
        status, _, body = self.get("/api/modules/syncthing/notice")
        self.assertEqual(status, 404)
        _, _, mods = self.get("/api/modules")
        syncthing = next(a for a in mods["apps"] if a["id"] == "syncthing")
        self.assertNotIn("hasLoginNotice", syncthing)

    def test_not_installed(self):
        self.assertEqual(self.get("/api/modules/stalwart/notice")[0], 404)
        self.assertEqual(self.get("/api/modules/filex/connection")[0], 404)


if __name__ == "__main__":
    unittest.main()
