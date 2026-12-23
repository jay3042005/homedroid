"""The read-only viewer login: only listed GETs, and no secrets in the answers."""
import json
import unittest

from hdlinux import viewer
from tests.test_areas import Server


class ViewerTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()

    def tearDown(self):
        self.s.close()

    def test_hash(self):
        h = viewer.hash_password("a long viewer pw")
        self.assertTrue(viewer.verify_password("a long viewer pw", h))
        self.assertFalse(viewer.verify_password("other", h))
        self.assertFalse(viewer.verify_password("x", ""))
        self.assertIsNotNone(viewer.password_error("short", "admin"))
        self.assertIsNotNone(viewer.password_error("same as admin!!", "same as admin!!"))

    def test_viewer_session(self):
        s = self.s
        with open(s.layout.password_file, "w") as f:
            f.write("admin password here\n")
        st, _, body = s.req("POST", "/api/settings/viewer-password", {"currentPassword": "admin password here", "password": "a long viewer pw"})
        self.assertEqual(st, 200, body)
        self.assertTrue(json.loads(s.req("GET", "/api/settings")[2])["viewerPasswordSet"])
        st, h, body = s.req("POST", "/api/login", {"password": "a long viewer pw"})
        self.assertEqual(json.loads(body)["role"], "viewer")
        admin = s.cookie
        s.cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(json.loads(s.req("GET", "/api/session")[2])["role"], "viewer")
        st, _, body = s.req("GET", "/api/overview")
        self.assertEqual(st, 200)
        o = json.loads(body)
        self.assertEqual(o["status"]["role"], "viewer")
        self.assertFalse(any("notice" in m or "tailscale" in m for m in o["modules"]["core"] + o["modules"]["apps"]))
        self.assertNotIn("viewerPasswordSet", json.loads(s.req("GET", "/api/settings")[2]))
        for method, path in (("GET", "/api/files"), ("POST", "/api/modules/aria2/install"), ("GET", "/api/terminal"),
                             ("GET", "/api/modules?check=1"), ("GET", "/api/cluster"), ("POST", "/api/settings")):
            self.assertEqual(s.req(method, path, {} if method == "POST" else None)[0], 403, path)
        # changing the viewer password signs viewers out; admin keeps working
        s.cookie = admin
        self.assertEqual(s.req("POST", "/api/settings/viewer-password", {"currentPassword": "admin password here", "clear": True})[0], 200)
        self.assertFalse(json.loads(s.req("GET", "/api/settings")[2])["viewerPasswordSet"])
        s.cookie = h["Set-Cookie"].split(";")[0]
        self.assertEqual(s.req("GET", "/api/overview")[0], 401)
        self.assertEqual(s.req("POST", "/api/login", {"password": "a long viewer pw"})[0], 401)


if __name__ == "__main__":
    unittest.main()
