"""First-run admin login (Audiobookshelf) and the setup notice."""
import json
import os
import socket
import sqlite3
import tempfile
import threading
import unittest

from hdlinux import appauth


def fake_abs(sock_path: str, config_dir: str, inits: list):
    """A stand-in for the bootstrap helper's private socket."""
    srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    srv.bind(sock_path)
    srv.listen()

    def loop():
        while True:
            try:
                c, _ = srv.accept()
            except OSError:
                return
            data = c.recv(65536).decode()
            if data.startswith("POST /init"):
                inits.append(json.loads(data.split("\r\n\r\n", 1)[1]))
                with open(os.path.join(config_dir, appauth.STATE_FILE), "w") as f:
                    f.write("configured")
                body = "{}"
            else:
                body = json.dumps({"isInit": bool(inits), "app": "audiobookshelf"})
            c.sendall(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
            c.close()
    threading.Thread(target=loop, daemon=True).start()
    return srv


class AppAuthTest(unittest.TestCase):
    def test_status(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertEqual(appauth.status(d), {"pending": True, "localOnly": True})
            db = os.path.join(d, appauth.AUDIOBOOKSHELF_DB)
            con = sqlite3.connect(db)
            con.execute("CREATE TABLE users (type TEXT)")
            con.commit()
            self.assertEqual(appauth.status(d), {"pending": True, "localOnly": True})
            con.execute("INSERT INTO users VALUES ('root')")
            con.commit()
            con.close()
            self.assertIsNone(appauth.status(d))
            with open(os.path.join(d, appauth.STATE_FILE), "w") as f:
                f.write("pending")
            self.assertEqual(appauth.status(d)["pending"], True)

    def test_validate_and_reply(self):
        self.assertEqual(appauth.validate("", "x" * 8, None), "Enter a username")
        self.assertEqual(appauth.validate("a", "short", None), "Use a password of at least 8 characters")
        self.assertEqual(appauth.validate("a", "x" * 8, "y" * 8), "Passwords do not match")
        self.assertIsNone(appauth.validate("admin", "x" * 8, "x" * 8))
        self.assertEqual(appauth.parse_reply(b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\nhi\r\n0\r\n\r\n"), (200, "hi"))
        self.assertIsNone(appauth.sanitize_error("<html>x</html>"))

    def test_setup_round_trip(self):
        with tempfile.TemporaryDirectory() as d:
            os.makedirs(os.path.join(d, appauth.SETUP_DIR))
            inits = []
            srv = fake_abs(os.path.join(d, appauth.SETUP_DIR, appauth.SETUP_SOCKET), d, inits)
            try:
                lan = lambda m, p, b: (200, json.dumps({"isInit": True}))
                st, out = appauth.setup_login(d, "Audiobookshelf", 13378, " admin ", "secretpass", "secretpass", lan=lan, timeout=2)
                self.assertEqual((st, out["ready"]), (200, True))
                self.assertEqual(inits, [{"newRoot": {"username": "admin", "password": "secretpass"}}])
                self.assertTrue(os.path.exists(os.path.join(d, appauth.PROMOTE_FILE)))
                st, out = appauth.setup_login(d, "Audiobookshelf", 13378, "admin", "secretpass", None, lan=lan, timeout=1)
                self.assertEqual(st, 409)
            finally:
                srv.close()

    def test_notice(self):
        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(appauth.notice_visible(True, True, d))
            appauth.dismiss_notice(d)
            self.assertFalse(appauth.notice_visible(True, True, d))
            self.assertFalse(appauth.notice_visible(False, True, d))


if __name__ == "__main__":
    unittest.main()
