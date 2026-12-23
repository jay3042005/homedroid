"""Battery guard with a smart plug."""
import http.server
import threading
import unittest

from hdlinux import batteryguard as bg
from hdlinux.modules import Config


class PlugServer(http.server.BaseHTTPRequestHandler):
    hits = []

    def log_message(self, *a):
        pass

    def do_GET(self):
        PlugServer.hits.append(self.path)
        code = 302 if "redir" in self.path else 200
        self.send_response(code)
        if code == 302:
            self.send_header("Location", "http://evil.example/")
        self.send_header("Content-Length", "0")
        self.end_headers()


class GuardTest(unittest.TestCase):
    def test_pure(self):
        self.assertEqual(bg.decide(81, True, 30, 80), "off")
        self.assertEqual(bg.decide(29, False, 30, 80), "on")
        self.assertIsNone(bg.decide(50, True, 30, 80))
        self.assertEqual(bg.mask("http://u:p@10.0.0.5:8080/relay?token=x"), "http://10.0.0.5:8080/…")
        self.assertEqual(bg.mask("http://10.0.0.5"), "http://10.0.0.5")
        with self.assertRaises(bg.Invalid):
            bg.settings({"control": "root"}, {"low": 30, "high": 80, "method": "GET", "onUrl": "", "offUrl": ""})
        with self.assertRaises(bg.Invalid):
            bg.settings({"low": 75}, {"low": 30, "high": 80, "method": "GET", "onUrl": "", "offUrl": ""})

    def test_plug(self):
        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), PlugServer)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{srv.server_address[1]}"
        try:
            import tempfile, os
            with tempfile.TemporaryDirectory() as d:
                level = [85, True]
                g = bg.BatteryGuard(Config(os.path.join(d, "c.json")), lambda: tuple(level))
                st, out = g.handle("POST", [], {"enabled": True, "onUrl": base + "/on?t=secret", "offUrl": base + "/off"})
                self.assertEqual((st, out["onUrl"]), (200, base + "/…"))
                g.tick()
                self.assertEqual(PlugServer.hits[-1], "/off")
                self.assertTrue(g.last["ok"])
                self.assertEqual(bg.request(base + "/redir", "GET")["code"], "redirect")
                st, out = g.handle("POST", ["test"], {"action": "on"})
                self.assertEqual((st, PlugServer.hits[-1]), (200, "/on?t=secret"))
                g.set_enabled(False)  # lets go of the plug: switches it on once
                for _ in range(50):
                    if PlugServer.hits[-1] == "/on?t=secret" and len(PlugServer.hits) >= 4:
                        break
                    threading.Event().wait(0.05)
                self.assertGreaterEqual(len(PlugServer.hits), 4)
        finally:
            srv.shutdown()


if __name__ == "__main__":
    unittest.main()
