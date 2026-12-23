"""The dashboard API end to end, on a temporary state folder (systemd calls fail harmlessly off a phone)."""

import http.client
import json
import os
import shutil
import tempfile
import threading
import unittest

from hdlinux.features import Root, Store, Zram
from hdlinux.layout import Layout
from hdlinux.modules import Config, Jobs, Modules
from hdlinux.server import App, serve

REPO = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))


class ServerTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.mkdtemp()
        assets = os.path.join(REPO, "app", "src", "main", "assets")
        layout = Layout(state=os.path.join(cls.tmp, "state"), assets=assets, units=os.path.join(cls.tmp, "units"))
        os.makedirs(layout.state)
        with open(layout.password_file, "w") as fh:
            fh.write("correct horse\n")
        config = Config(layout.config)
        jobs = Jobs()
        modules = Modules(layout, config, jobs)
        root = Root(config, [Zram(Store(os.path.join(layout.state, "rf.json")), root=cls.tmp)])
        cls.httpd = serve(App(layout, config, modules, root, jobs), "127.0.0.1", 0)
        cls.port = cls.httpd.server_address[1]
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        shutil.rmtree(cls.tmp)

    def req(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=20)
        h = {"X-Homedroid-Request": "1", **(headers or {})}
        c.request(method, path, body=json.dumps(body) if body is not None else None, headers=h)
        r = c.getresponse()
        data = r.read()
        c.close()
        return r.status, r, data

    def login(self):
        status, r, _ = self.req("POST", "/api/login", {"password": "correct horse"})
        self.assertEqual(status, 200)
        return {"Cookie": r.getheader("Set-Cookie").split(";")[0]}

    def test_page_is_the_apps_dashboard(self):
        status, r, data = self.req("GET", "/")
        self.assertEqual(status, 200)
        self.assertIn(b"<html", data[:500].lower())
        self.assertIn("Content-Security-Policy", dict(r.getheaders()))

    def test_api_needs_login(self):
        self.assertEqual(self.req("GET", "/api/status")[0], 401)
        self.assertEqual(self.req("POST", "/api/login", {"password": "wrong"})[0], 401)

    def test_writes_need_the_pages_header(self):
        c = self.login()
        status, _, _ = self.req("POST", "/api/modules/jellyfin/enable", {}, {**c, "X-Homedroid-Request": "0"})
        self.assertEqual(status, 403)

    def test_overview_shapes(self):
        c = self.login()
        status, _, data = self.req("GET", "/api/overview", headers=c)
        self.assertEqual(status, 200)
        o = json.loads(data)
        self.assertIn("model", o["status"])
        self.assertIn("os", o["status"])
        self.assertIn("cpu", o["status"]["metrics"])
        ids = [a["id"] for a in o["modules"]["apps"]]
        self.assertIn("jellyfin", ids)
        self.assertTrue(all(a["state"] == "stopped" and not a["installed"] for a in o["modules"]["apps"]))
        self.assertEqual(o["deploys"], [])

    def test_root_page(self):
        c = self.login()
        status, _, data = self.req("GET", "/api/root", headers=c)
        self.assertEqual(status, 200)
        self.assertIn("zram", json.loads(data)["features"])

    def test_unknown_route_is_json_404(self):
        c = self.login()
        status, _, data = self.req("GET", "/api/ipcam", headers=c)
        self.assertEqual(status, 404)
        self.assertIn("Linux", json.loads(data)["error"])

    def test_ui_prefs_round_trip(self):
        c = self.login()
        status, _, data = self.req("PUT", "/api/ui/prefs", {"layout": [1, 2]}, c)
        self.assertEqual(status, 200)
        status, _, data = self.req("GET", "/api/ui/prefs", headers=c)
        self.assertEqual(json.loads(data)["layout"], [1, 2])

    def test_remove_refused_when_not_installed(self):
        c = self.login()
        status, _, _ = self.req("POST", "/api/modules/jellyfin/remove", {}, c)
        self.assertEqual(status, 409)


if __name__ == "__main__":
    unittest.main()
