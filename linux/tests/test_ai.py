"""The AI page: routing, advice, settings, the API on its own port and the chat proxy, with a fake model server."""
import http.client
import json
import os
import subprocess
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from hdlinux import ai
from tests.test_areas import Server


class FakeModel(BaseHTTPRequestHandler):
    """An OpenAI-compatible service: lists two models and answers every chat with 'hi'."""
    protocol_version = "HTTP/1.1"
    seen = []

    def log_message(self, *a):
        pass

    def reply(self, o, status=200):
        b = json.dumps(o).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b)))
        self.end_headers()
        self.wfile.write(b)

    def do_GET(self):
        if self.headers.get("Authorization") != "Bearer sk-good":
            return self.reply({"error": {"message": "bad key"}}, 401)
        self.reply({"data": [{"id": "model-a"}, {"id": "model-b"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        FakeModel.seen.append(body)
        self.reply({"choices": [{"message": {"content": " hi "}}]})


class CoreTest(unittest.TestCase):
    def test_resolve(self):
        p = [{"id": "openai", "name": "OpenAI", "baseUrl": "https://api.openai.com/v1", "apiKey": "k", "models": ["gpt-4o"]}]
        t = ai.resolve("openai/gpt-4o", p, None, False, False, "", "lk")
        self.assertEqual((t["url"], t["model"], t["local"]), ("https://api.openai.com/v1/chat/completions", "gpt-4o", False))
        with self.assertRaises(LookupError):
            ai.resolve("x/y", p, None, False, False, "", "lk")
        with self.assertRaises(RuntimeError):
            ai.resolve("local/qwen", p, "qwen", False, False, "", "lk")
        fb = ai.resolve("local/qwen", p, "qwen", True, True, "openai/gpt-4o", "lk")
        self.assertIn("too hot", fb["note"])
        self.assertEqual(ai.resolve("local/qwen", p, "qwen", True, False, "", "lk")["key"], "lk")

    def test_advise_and_models(self):
        cat = ai.catalog()
        a = ai.advise(cat, 4000, 20 << 30, 8, None, None)
        best = [k for k, v in a.items() if v["recommended"]]
        self.assertEqual(len(best), 1)
        self.assertEqual(a["gemma3-4b"]["fit"], "too-big")
        self.assertEqual(ai.chat_models("openai", ["gpt-4o", "whisper-1", "gpt-4o-audio-preview", "o3"]), ["gpt-4o", "o3"])
        self.assertEqual(ai.slug("OpenAI", ["openai"]), "openai-2")

    def test_install_script_parses(self):
        r = subprocess.run(["sh", "-n"], input=ai.install_script(), text=True, capture_output=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.ai = self.s.app.ai
        self.fake = ThreadingHTTPServer(("127.0.0.1", 0), FakeModel)
        threading.Thread(target=self.fake.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.fake.server_address[1]}/v1"

    def tearDown(self):
        self.ai.stop()
        self.fake.shutdown()
        self.s.close()

    def test_provider_chat_and_api(self):
        s = self.s
        st, _, body = s.req("POST", "/api/ai/providers", {"type": "compatible", "name": "Home box", "baseUrl": self.base, "apiKey": "sk-bad"})
        self.assertEqual(st, 400)
        self.assertIn("bad key", json.loads(body)["error"])
        st, _, body = s.req("POST", "/api/ai/providers", {"type": "compatible", "name": "Home box", "baseUrl": self.base, "apiKey": "sk-good"})
        self.assertEqual(st, 200, body)
        p = json.loads(body)
        self.assertEqual((p["id"], p["models"], p["hasKey"]), ("home-box", ["model-a", "model-b"], True))
        self.assertNotIn("sk-good", s.req("GET", "/api/ai")[2].decode())
        self.assertEqual(os.stat(self.ai.file).st_mode & 0o777, 0o600)
        # the dashboard's chat streams the service's answer through
        st, h, body = s.req("POST", "/api/ai/chat", {"model": "home-box/model-a", "messages": [{"role": "user", "content": "x"}]})
        self.assertEqual(st, 200, body)
        self.assertEqual(h["X-Homedroid-Model"], "home-box/model-a")
        self.assertEqual(FakeModel.seen[-1]["model"], "model-a")
        # the API for other apps, with its own key
        self.ai.port = 0
        self.assertEqual(s.req("POST", "/api/modules/ai/enable")[0], 200)
        self.assertTrue(self.ai.enabled)
        port = self.ai.httpd.server_address[1]
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=10)
        c.request("GET", "/v1/models", headers={"Authorization": "Bearer wrong"})
        r = c.getresponse(); r.read()
        self.assertEqual(r.status, 401)
        c.request("GET", "/v1/models", headers={"Authorization": "Bearer " + self.ai.secret("key")})
        r = c.getresponse()
        self.assertEqual([m["id"] for m in json.loads(r.read())["data"]], ["home-box/model-a", "home-box/model-b"])
        c.close()
        text, t = self.ai.chat("home-box/model-b", [{"role": "user", "content": "x"}])
        self.assertEqual((text, t["label"]), ("hi", "Home box"))
        # the MCP agent can use it now
        self.assertEqual(s.req("POST", "/api/mcp/agent", {"message": "hello"})[0], 200)

    def test_settings_and_specs(self):
        s = self.s
        self.assertEqual(s.req("POST", "/api/ai/settings", {"localModel": "nope.gguf"})[0], 400)
        self.assertEqual(s.req("POST", "/api/ai/settings", {"device": "gpu"})[0], 400)
        self.assertEqual(s.req("POST", "/api/ai/settings", {"contextSize": 100})[0], 400)
        os.makedirs(self.ai.models_dir, exist_ok=True)
        open(os.path.join(self.ai.models_dir, "m.gguf"), "wb").close()
        self.assertEqual(s.req("POST", "/api/ai/settings", {"localModel": "m.gguf", "contextSize": 2048})[0], 200)
        self.assertEqual(self.ai.specs(), [])  # off, and no runtime yet
        self.ai.set(enabled=True)
        os.makedirs(os.path.join(self.ai.runtime_dir, "bin"))
        open(os.path.join(self.ai.runtime_dir, "bin", "llama-server"), "w").close()
        os.makedirs(os.path.join(s.layout.alpine, "etc"), exist_ok=True)
        open(os.path.join(s.layout.alpine, "etc/alpine-release"), "w").close()
        spec = self.ai.specs()[0]
        self.assertIn('"-c" "2048"', spec.unit)
        self.assertIn(f"BindReadOnlyPaths={self.ai.models_dir}:/models", spec.unit)
        self.assertIn("LLAMA_API_KEY", spec.env_text)
        self.assertNotIn(self.ai.secret("localKey"), spec.unit)
        st, _, body = s.req("GET", "/api/ai")
        self.assertEqual(json.loads(body)["models"][0]["id"], "local/m")


if __name__ == "__main__":
    unittest.main()
