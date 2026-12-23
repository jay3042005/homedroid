"""The cluster: pairing two Linux phones over mutual TLS, forwarding a dashboard request, and leaving."""
import json
import os
import shutil
import tempfile
import threading
import time
import unittest

try:
    import OpenSSL  # noqa: F401
    HAVE = True
except ImportError:
    HAVE = False

from hdlinux import cluster as cl
from tests.test_areas import Server


class CoreTest(unittest.TestCase):
    def test_code_and_state(self):
        a, b = "a" * 64, "b" * 64
        self.assertEqual(cl.pair_code(a, b), cl.pair_code(b, a))
        self.assertEqual(len(cl.pair_code(a, b)), 10)
        d = tempfile.mkdtemp()
        s = cl.State(os.path.join(d, "state.json"), "0123456789abcdef", a)
        peer = cl.peer_from({"id": "fedcba9876543210", "name": "Other\n", "fingerprint": b, "address": "192.168.1.9"})
        self.assertEqual(peer["name"], "Other")
        with self.assertRaises(ValueError):
            s.request({**peer, "fingerprint": a}, "x")
        code = s.request(peer, "192.168.1.9")
        self.assertEqual(s.request(peer, "192.168.1.9"), code)
        self.assertEqual(s.request_state(b), "pending")
        self.assertTrue(s.approve(peer["id"]))
        self.assertEqual(s.request_state(b), "approved")
        self.assertFalse(s.add({**peer, "id": "1111111111111111"}))  # the same certificate under another id
        s2 = cl.State(os.path.join(d, "state.json"), "0123456789abcdef", a)
        self.assertEqual(list(s2.peers), [peer["id"]])
        shutil.rmtree(d)


@unittest.skipUnless(HAVE, "needs pyOpenSSL")
class PairTest(unittest.TestCase):
    def setUp(self):
        from hdlinux.server import ClusterHandler
        self.a, self.b = Server(), Server()
        for s in (self.a, self.b):
            s.app.cluster.start(ClusterHandler, 0)
        self.port_b = self.b.app.cluster.server.server_address[1]

    def tearDown(self):
        for s in (self.a, self.b):
            s.app.cluster.server.shutdown()
            s.app.cluster.server.server_close()
            s.close()

    def test_pair_forward_leave(self):
        a, b = self.a, self.b
        st, _, body = a.req("POST", "/api/cluster/pair", {"address": f"127.0.0.1:{self.port_b}"})
        self.assertEqual(st, 200, body)
        out = json.loads(body)
        pending = json.loads(b.req("GET", "/api/cluster")[2])["pending"]
        self.assertEqual(pending[0]["code"], out["code"])  # both screens show the same code
        self.assertEqual(b.req("POST", f"/api/cluster/requests/{pending[0]['id']}/approve")[0], 200)
        for _ in range(60):
            if json.loads(a.req("GET", "/api/cluster")[2])["outgoing"]["state"] == "approved":
                break
            time.sleep(0.1)
        members = json.loads(a.req("GET", "/api/cluster")[2])["members"]
        self.assertEqual(len(members), 1)
        bid = members[0]["id"]
        # a's address is only known from the request; on loopback it isn't recorded, so set it for the forward back
        a.app.cluster.state.peers[bid]["address"] = "127.0.0.1"
        self.assertTrue(members[0]["online"], members[0])
        st, _, body = a.req("GET", f"/api/nodes/{bid}/status")
        self.assertEqual(st, 200, body)
        self.assertEqual(json.loads(body)["node"]["id"], b.app.node_id)
        # a write through the other phone: a Wake on LAN device saved on b
        b.app.config.set("wolEnabled", True)
        st, _, body = a.req("POST", f"/api/nodes/{bid}/wol/devices", {"name": "PC", "mac": "aa:bb:cc:dd:ee:ff"})
        self.assertEqual(st, 200, body)
        self.assertEqual(b.app.wol.load()[0]["name"], "PC")
        self.assertEqual(a.req("GET", f"/api/nodes/{bid}/cluster")[0], 403)
        # a stranger's certificate is refused for everything but pairing
        from hdlinux.cluster import Identity, request_json
        stranger = Identity(tempfile.mkdtemp())
        st, o = request_json(stranger, "127.0.0.1", self.port_b, None, "GET", "/api/status")
        self.assertEqual(st, 403)
        self.assertEqual(a.req("POST", "/api/cluster/leave")[0], 200)
        for _ in range(50):
            if not b.app.cluster.state.peers:
                break
            time.sleep(0.1)
        self.assertEqual(b.app.cluster.state.peers, {})


if __name__ == "__main__":
    unittest.main()
