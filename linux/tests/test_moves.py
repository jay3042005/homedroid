"""Moving between phones: the app archive format, the library safety check, copying files and moving a module."""
import io
import json
import os
import shutil
import struct
import tempfile
import time
import unittest
from unittest import mock

from hdlinux import apparchive as ar
from hdlinux import moves

try:
    import OpenSSL  # noqa: F401
    HAVE = True
except ImportError:
    HAVE = False


def java_utf(s: str) -> bytes:  # what DataOutputStream.writeUTF writes for these ASCII names
    return struct.pack(">H", len(s)) + s.encode()


class ArchiveTest(unittest.TestCase):
    def setUp(self):
        self.d = tempfile.mkdtemp()

    def tearDown(self):
        shutil.rmtree(self.d)

    def test_round_trip(self):
        src = os.path.join(self.d, "src")
        os.makedirs(os.path.join(src, "sub", "日本"))
        with open(os.path.join(src, "sub", "a.txt"), "wb") as f:
            f.write(b"hello" * 1000)
        os.chmod(os.path.join(src, "sub", "a.txt"), 0o640)
        os.utime(os.path.join(src, "sub", "a.txt"), (1_600_000_000, 1_600_000_000))
        with open(os.path.join(src, "sub", "日本", "😀"), "w") as f:
            f.write("x")
        os.symlink("/etc/passwd", os.path.join(src, "link"))
        lib = os.path.join(src, "lib")
        os.makedirs(lib)
        open(os.path.join(lib, "skipped"), "w").close()
        buf = io.BytesIO()
        ar.write([ar.Root("data0", src, lib)], buf, owners=True)
        self.assertEqual(ar.size([ar.Root("data0", src, lib)]), 5001)
        dst = os.path.join(self.d, "dst")
        n = ar.read([ar.Root("data0", dst)], io.BytesIO(buf.getvalue()), folders_only=True)
        self.assertEqual(n, 5001)
        with open(os.path.join(dst, "sub", "a.txt"), "rb") as f:
            self.assertEqual(f.read(), b"hello" * 1000)
        st = os.stat(os.path.join(dst, "sub", "a.txt"))
        self.assertEqual(st.st_mode & 0o777, 0o640)
        self.assertEqual(int(st.st_mtime), 1_600_000_000)
        self.assertEqual(os.readlink(os.path.join(dst, "link")), "/etc/passwd")
        self.assertTrue(os.path.isfile(os.path.join(dst, "sub", "日本", "😀")))
        self.assertFalse(os.path.exists(os.path.join(dst, "lib")))

    def test_reads_an_android_stream(self):
        # Built byte by byte as AppArchive.write (DataOutputStream) lays it out.
        b = ar.MAGIC + b"D" + java_utf("appdata") + struct.pack(">iq", 0o700, 1000)
        b += b"F" + java_utf("appdata/.secret") + struct.pack(">iqq", 0o600, 2000, 3) + b"abc"
        b += b"L" + java_utf("appdata/l") + java_utf("/x") + b"E"
        dst = os.path.join(self.d, "app")
        ar.read([ar.Root("appdata", dst)], io.BytesIO(b), folders_only=True)
        with open(os.path.join(dst, ".secret")) as f:
            self.assertEqual(f.read(), "abc")
        self.assertEqual(os.stat(os.path.join(dst, ".secret")).st_mode & 0o777, 0o600)
        # and what this side writes without owners is the same bytes
        out = io.BytesIO()
        os.remove(os.path.join(dst, "l"))
        ar.write([ar.Root("appdata", dst)], out)
        self.assertTrue(out.getvalue().startswith(ar.MAGIC + b"D" + java_utf("appdata")))
        self.assertNotIn(b"O\x00", out.getvalue())

    def test_refuses_escapes(self):
        root = os.path.join(self.d, "r")
        os.makedirs(root)
        for bad in (b"F" + java_utf("r/../x") + struct.pack(">iqq", -1, 0, 0),
                    b"F" + java_utf("other/x") + struct.pack(">iqq", -1, 0, 0),
                    b"L" + java_utf("r") + java_utf("/")):
            with self.assertRaises(ar.ArchiveError):
                ar.read([ar.Root("r", root)], io.BytesIO(ar.MAGIC + bad + b"E"), folders_only=True)
        os.symlink(self.d, os.path.join(root, "out"))
        with self.assertRaises(ar.ArchiveError):
            ar.read([ar.Root("r", root)], io.BytesIO(ar.MAGIC + b"F" + java_utf("r/out/x") + struct.pack(">iqq", -1, 0, 0) + b"E"))
        self.assertFalse(os.path.exists(os.path.join(self.d, "x")))
        with self.assertRaises(ar.ArchiveError):
            ar.read([ar.Root("r", root)], io.BytesIO(b"nope"))


class LibraryTest(unittest.TestCase):
    def test_refuse_wipe(self):
        for p in ("/", "/home", "/home/jay", "/mnt", "/mnt/sd/DCIM", "/home/x/Downloads", "relative"):
            self.assertIsNotNone(moves.refuse_wipe(p, ["/mnt/sd"]), p)
        self.assertIsNotNone(moves.refuse_wipe("/srv", []))
        self.assertIsNotNone(moves.refuse_wipe("/data/media", ["/data/media/usb"]))
        self.assertIsNone(moves.refuse_wipe("/mnt/sd/media", ["/mnt/sd"]))
        self.assertIsNone(moves.refuse_wipe("/var/lib/homedroid/alpine/media", ["/"]))
        self.assertEqual(moves.mounts("/dev/sda1 /mnt/my\\040disk ext4 rw 0 0\nproc /proc proc rw 0 0"), ["/mnt/my disk"])
        self.assertTrue(moves.library_confirmed(" Delete "))
        self.assertFalse(moves.library_confirmed("yes"))


@unittest.skipUnless(HAVE, "needs pyOpenSSL")
class BetweenPhonesTest(unittest.TestCase):
    def setUp(self):
        from hdlinux.server import ClusterHandler
        from tests.test_areas import Server
        self.a, self.b = Server(), Server()
        for s in (self.a, self.b):
            s.app.files.cluster = lambda s=s: s.app.cluster
            s.app.cluster.start(ClusterHandler, 0)
            s.app.modules.reconcile = lambda: None
        a, b = self.a, self.b
        pb = b.app.cluster.server.server_address[1]
        a.req("POST", "/api/cluster/pair", {"address": f"127.0.0.1:{pb}"})
        rid = json.loads(b.req("GET", "/api/cluster")[2])["pending"][0]["id"]
        b.req("POST", f"/api/cluster/requests/{rid}/approve")
        for _ in range(60):
            if a.app.cluster.state.peers and b.app.cluster.state.peers:
                break
            time.sleep(0.1)
        self.bid = next(iter(a.app.cluster.state.peers))
        self.aid = next(iter(b.app.cluster.state.peers))
        for s, other in ((a, b), (b, a)):
            p = next(iter(s.app.cluster.state.peers.values()))
            p["address"], p["port"] = "127.0.0.1", other.app.cluster.server.server_address[1]

    def tearDown(self):
        for s in (self.a, self.b):
            s.app.cluster.server.shutdown()
            s.app.cluster.server.server_close()
            s.close()

    def wait_job(self, s):
        for _ in range(200):
            j = s.app.jobs.json()
            if not j["running"]:
                return j
            time.sleep(0.05)
        self.fail(f"job still running: {s.app.jobs.json()['log']}")

    def test_copy_and_move_a_folder(self):
        a, b = self.a, self.b
        os.makedirs(os.path.join(b.home, "photos"))
        with open(os.path.join(b.home, "photos", "p.jpg"), "wb") as f:
            f.write(os.urandom(70000))
        st, _, body = a.req("POST", "/api/files/home/fetch?path=copied", {"from": self.bid, "root": "home", "path": "photos", "move": True})
        self.assertEqual(st, 200, body)
        for _ in range(100):
            t = json.loads(a.req("GET", "/api/files/transfers")[2])[0]
            if t["state"] != "running":
                break
            time.sleep(0.05)
        self.assertEqual(t["state"], "done", t)
        self.assertEqual(t["done"], 70000)
        self.assertEqual(os.path.getsize(os.path.join(a.home, "copied", "p.jpg")), 70000)
        self.assertFalse(os.path.exists(os.path.join(b.home, "photos")))
        # packing is only for the other phones
        self.assertEqual(b.req("GET", "/api/files/home/pack?path=x")[0], 403)
        self.assertEqual(b.req("GET", "/api/modules/aria2/export")[0], 403)

    def test_move_a_module(self):
        a, b = self.a, self.b
        app_b = b.app.modules.app("aria2")
        # Installed on b, with its settings and a library file.
        open(os.path.join(b.layout.markers, "aria2"), "w").close()
        data = os.path.join(b.app.modules.alpine.root, "var/lib/aria2")
        os.makedirs(data)
        with open(os.path.join(data, "aria2.conf"), "w") as f:
            f.write("rpc-secret=abc\n")
        lib = os.path.join(b.app.modules.alpine.root, "media")
        os.makedirs(os.path.join(lib, "Downloads"))
        with open(os.path.join(lib, "Downloads", "film.mkv"), "wb") as f:
            f.write(b"m" * 5000)
        os.makedirs(b.layout.app_data("aria2"), exist_ok=True)
        with open(os.path.join(b.layout.app_data("aria2"), ".secret"), "w") as f:
            f.write("s")

        def install(app):
            open(os.path.join(a.layout.markers, app.id), "w").close()
        a.app.modules.install = install
        stopped = lambda names: {n: (None, 0) for n in names}
        with mock.patch("hdlinux.moves.unit_states", stopped), mock.patch("hdlinux.modules.unit_states", stopped), \
                mock.patch("hdlinux.modules.systemctl", lambda *x, **k: (0, "")):
            st, _, body = a.req("POST", "/api/modules/aria2/move", {"from": self.bid, "library": True, "removeSource": True})
            self.assertEqual(st, 200, body)
            j = self.wait_job(a)
            self.assertIsNone(j["error"], j["log"])
            self.wait_job(b)
        root_a = a.app.modules.alpine.root
        with open(os.path.join(root_a, "var/lib/aria2/aria2.conf")) as f:
            self.assertEqual(f.read(), "rpc-secret=abc\n")
        self.assertEqual(os.path.getsize(os.path.join(root_a, "media/Downloads/film.mkv")), 5000)
        with open(os.path.join(a.layout.app_data("aria2"), ".secret")) as f:
            self.assertEqual(f.read(), "s")
        self.assertNotIn("aria2", a.app.modules.disabled())
        # removed on b, library included (the user moved it, nothing else there uses it)
        self.assertFalse(b.app.modules.is_installed(app_b))
        self.assertFalse(os.path.exists(data))
        self.assertEqual(os.listdir(lib), [])

    def test_move_a_deployment(self):
        a, b = self.a, self.b
        d = b.app.deploys.validate({"repo": "https://example.com/x.git", "port": 13100, "env": {"K": "v"}}, "site", "Site", False)
        d["tokenHash"] = "h"
        b.app.deploys.save([d])
        self.assertEqual(b.req("GET", "/api/deploys/site/config")[0], 403)
        a.app.deploys.deploy = lambda did: None
        st, _, body = a.req("POST", "/api/deploys/site/move", {"from": self.bid, "removeSource": False})
        self.assertEqual(st, 200, body)
        j = self.wait_job(a)
        self.assertIsNone(j["error"], j["log"])
        d = a.app.deploys.get("site")
        self.assertEqual((d["port"], d["env"], d["tokenHash"]), (13100, {"K": "v"}, b.app.deploys.get("site")["tokenHash"]))
        st, _, body = a.req("POST", "/api/deploys/site/move", {"from": self.bid})
        self.assertEqual(st, 409, body)

    def test_roll_out_a_deployment(self):
        a, b = self.a, self.b
        d = a.app.deploys.validate({"repo": "https://example.com/x.git", "port": 13200, "replicated": True,
                                    "balanced": {"port": 13201}}, "app", "App", False)
        a.app.deploys.save([d])
        for s in (a, b):
            s.app.deploys.deploy = lambda did: None
        with mock.patch("hdlinux.deploys.Deploys.healthy", staticmethod(lambda *x, **k: True)):
            self.assertTrue(a.app.deploys.queue("app"))
            j = self.wait_job(a)
        self.assertIsNone(j["error"], j["log"])
        r = b.app.deploys.get("app")
        self.assertTrue(r["replica"])
        self.assertEqual((r["port"], r["replicated"], r["balanced"]), (13200, False, None))
        self.assertEqual(b.req("POST", "/api/deploys/app/settings", {"branch": "x"})[0], 409)
        self.assertEqual(b.req("POST", "/api/deploys/app/replica", {})[0], 403)
        # the balancer sends to this phone and the other one
        loads = []
        a.app.deploys.hosting = type("H", (), {"snippets": os.path.join(a.tmp, "snip"), "load": lambda self: loads.append(1)})()
        b.app.cluster.state.peers[self.aid]["address"] = "127.0.0.1"
        a.app.deploys.refresh_balancer()
        with open(os.path.join(a.tmp, "snip", "homedroid-balancer.caddy")) as f:
            self.assertIn(":13201 {\n\treverse_proxy 127.0.0.1:13200 {", f.read())
        self.assertEqual(loads, [1])
        a.app.deploys.refresh_balancer()
        self.assertEqual(loads, [1])  # unchanged: Caddy isn't reloaded

    def test_remove_keeps_the_library_unless_confirmed(self):
        b = self.b
        open(os.path.join(b.layout.markers, "aria2"), "w").close()
        lib = os.path.join(b.app.modules.alpine.root, "media")
        os.makedirs(lib)
        open(os.path.join(lib, "keep"), "w").close()
        with mock.patch("hdlinux.modules.systemctl", lambda *x, **k: (0, "")):
            self.assertEqual(b.req("POST", "/api/modules/aria2/remove", {"deleteData": True, "deleteLibrary": True})[0], 400)
            self.assertEqual(b.req("POST", "/api/modules/aria2/remove", {"deleteData": True})[0], 200)
            self.wait_job(b)
        self.assertTrue(os.path.exists(os.path.join(lib, "keep")))


if __name__ == "__main__":
    unittest.main()
