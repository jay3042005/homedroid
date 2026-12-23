"""Deployments: build scripts, uploads, hooks, pipelines and the API, with the build itself stubbed out."""
import io
import json
import os
import subprocess
import tarfile
import tempfile
import unittest
import zipfile
import hashlib
import hmac

from hdlinux import deploys as dp
from tests.test_areas import Server


class CoreTest(unittest.TestCase):
    def test_scripts_parse(self):
        for source in ("git", "upload"):
            d = {"id": "web", "source": source, "runtime": "auto"}
            r = subprocess.run(["sh", "-n"], input=dp.build_script(d), text=True, capture_output=True)
            self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn('[ -f package.json ]; then rt=node', dp.detect_script())

    def test_detect_runs(self):
        with tempfile.TemporaryDirectory() as t:
            open(os.path.join(t, "go.mod"), "w").close()
            r = subprocess.run(["sh", "-c", dp.detect_script() + "\necho $rt"], cwd=t, capture_output=True, text=True)
            self.assertEqual(r.stdout.strip(), "go")

    def test_secrets(self):
        tok = dp.new_secret("hd_")
        self.assertTrue(tok.startswith("hd_") and len(tok) == 67)
        self.assertTrue(dp.token_matches(tok, dp.token_hash(tok)))
        self.assertFalse(dp.token_matches("hd_x", dp.token_hash(tok)))
        self.assertFalse(dp.token_matches(None, dp.token_hash(tok)))
        sig = "sha256=" + hmac.new(b"s", b"body", hashlib.sha256).hexdigest()
        self.assertTrue(dp.github_signature_valid("s", b"body", sig))
        self.assertFalse(dp.github_signature_valid("s", b"other", sig))
        self.assertEqual(dp.push_branch({"ref": "refs/heads/main"}), "main")
        self.assertIsNone(dp.push_branch({"ref": "refs/tags/v1"}))

    def test_pipeline(self):
        self.assertEqual(dp.parse_pipeline('{"steps":[{"run":"npm test"}]}'), [{"name": "Step 1", "run": "npm test"}])
        self.assertEqual(dp.parse_pipeline(""), [])
        for bad in ("nope", '[{"name":"x"}]', [{"run": "a"}] * 31, "{}"):
            with self.assertRaises(ValueError):
                dp.parse_pipeline(bad)

    def test_runs_keep_newest(self):
        with tempfile.TemporaryDirectory() as t:
            runs = dp.Runs(t, keep=3)
            ids = [runs.create("manual", [{"name": "a", "run": "x"}])["id"] for _ in range(5)]
            listed = runs.list()
            self.assertEqual(len(listed), 3)
            self.assertNotIn("log", listed[0]["steps"][0])
            self.assertIsNone(runs.get("../etc"))
            self.assertEqual(runs.get(ids[-1])["trigger"], "manual")

    def test_extract(self):
        with tempfile.TemporaryDirectory() as t:
            z = os.path.join(t, "a.zip")
            with zipfile.ZipFile(z, "w") as f:
                f.writestr("repo-main/index.html", "hi")
                f.writestr("repo-main/sub/a.js", "x")
            dest = os.path.join(t, "out")
            dp.extract(z, dest)
            self.assertTrue(os.path.isfile(os.path.join(dest, "index.html")))
            bad = os.path.join(t, "bad.zip")
            with zipfile.ZipFile(bad, "w") as f:
                f.writestr("../escape", "x")
            with self.assertRaises(ValueError):
                dp.extract(bad, os.path.join(t, "out2"))
            tgz = os.path.join(t, "b.tar.gz")
            with tarfile.open(tgz, "w:gz") as tf:
                info = tarfile.TarInfo("link")
                info.type, info.linkname = tarfile.SYMTYPE, "/etc/passwd"
                tf.addfile(info)
                data = b"ok"
                info = tarfile.TarInfo("app.py")
                info.size = len(data)
                tf.addfile(info, io.BytesIO(data))
            dp.extract(tgz, os.path.join(t, "out3"))
            self.assertEqual(os.listdir(os.path.join(t, "out3")), ["app.py"])
            txt = os.path.join(t, "c.txt")
            open(txt, "w").write("x" * 600)
            with self.assertRaises(ValueError):
                dp.extract(txt, os.path.join(t, "out4"))


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.s = Server()
        self.d = self.s.app.deploys
        self.built = []
        self.d.deploy = lambda did: self.built.append(did)  # no Alpine here

    def tearDown(self):
        self.s.close()

    def wait_idle(self):
        import time
        for _ in range(100):
            if not self.s.jobs.running:
                return
            time.sleep(0.05)

    def test_create_settings_hooks(self):
        s = self.s
        st, _, body = s.req("POST", "/api/deploys", {"name": "My Site", "repo": "https://user:pw@example.com/a.git", "port": 13000,
                                                     "env": {"SECRET": "v"}, "replicated": False, "balanced": None})
        self.assertEqual(st, 200, body)
        r = json.loads(body)
        self.assertEqual(r["id"], "my-site")
        self.assertTrue(r["token"].startswith("hd_") and r["webhookSecret"].startswith("whsec_"))
        self.assertEqual(r["repo"], "https://***@example.com/a.git")
        self.assertEqual(r["env"], {"SECRET": "***"})
        self.wait_idle()
        self.assertEqual(self.built, ["my-site"])
        with open(self.d.file) as f:
            stored = json.load(f)[0]
        self.assertNotIn(r["token"], json.dumps(stored))
        self.assertEqual(os.stat(self.d.file).st_mode & 0o777, 0o600)
        # taken ports and cluster options are refused
        self.assertEqual(s.req("POST", "/api/deploys", {"name": "b", "repo": "https://x/y", "port": 13000})[0], 400)
        self.assertEqual(s.req("POST", "/api/deploys", {"name": "c", "repo": "https://x/y", "port": 8800})[0], 400)
        st, _, body = s.req("POST", "/api/deploys", {"name": "d", "repo": "https://x/y", "port": 13001, "balanced": {"port": 9000, "policy": "x"}})
        self.assertIn("policy", json.loads(body)["error"])
        st, _, body = s.req("POST", "/api/deploys", {"name": "e", "repo": "https://x/y", "port": 13003, "balanced": {"port": 13001, "healthUri": "/ x"}})
        self.assertEqual(st, 400, body)
        # settings keep a masked env value
        st, _, body = s.req("POST", "/api/deploys/my-site/settings", {"env": {"SECRET": "***", "NEW": "1"}, "branch": "dev",
                                                                       "replicated": False, "balanced": None})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.d.get("my-site")["env"], {"SECRET": "v", "NEW": "1"})
        self.assertEqual(self.d.get("my-site")["branch"], "dev")
        # deploy hook: wrong token refused, right one queues
        self.built.clear()
        st, _, _ = s.req("POST", "/hooks/deploy/my-site", headers={"Authorization": "Bearer hd_wrong", "Cookie": ""})
        self.assertEqual(st, 401)
        st, _, body = s.req("POST", "/hooks/deploy/my-site?wait=1", headers={"Authorization": "Bearer " + r["token"], "Cookie": ""})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.built, ["my-site"])
        # GitHub: signature, ping, other branch
        payload = json.dumps({"ref": "refs/heads/main"}).encode()
        sig = "sha256=" + hmac.new(r["webhookSecret"].encode(), payload, hashlib.sha256).hexdigest()
        hdr = {"X-Hub-Signature-256": sig, "X-GitHub-Event": "push", "Cookie": ""}
        st, _, body = s.req("POST", "/hooks/github/my-site", raw=payload, headers=hdr)
        self.assertEqual(st, 202)
        self.assertIn("dev", json.loads(body)["ignored"])
        self.assertEqual(s.req("POST", "/hooks/github/my-site", raw=payload, headers={**hdr, "X-Hub-Signature-256": "sha256=00"})[0], 401)
        # a new token replaces the old one
        st, _, body = s.req("POST", "/api/deploys/my-site/token", {"kind": "deploy"})
        new = json.loads(body)["token"]
        self.assertNotEqual(new, r["token"])
        self.assertEqual(s.req("GET", "/api/deploys")[0], 200)

    def test_hooks_slow_down_guessing(self):
        for _ in range(4):
            self.assertEqual(self.s.req("POST", "/hooks/deploy/nope", headers={"Authorization": "Bearer x", "Cookie": ""})[0], 401)
        self.assertEqual(self.s.req("POST", "/hooks/deploy/nope", headers={"Authorization": "Bearer x", "Cookie": ""})[0], 429)

    def test_upload_and_specs_and_domain(self):
        s = self.s
        st, _, body = s.req("POST", "/api/deploys", {"name": "site", "source": "upload", "port": 13002})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.built, [])  # uploads wait for the archive
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("index.html", "hi")
        st, _, body = s.req("POST", "/api/deploys/site/upload?wait=1", raw=buf.getvalue(),
                            headers={"Content-Type": "application/octet-stream"})
        self.assertEqual(st, 200, body)
        self.assertEqual(self.built, ["site"])
        self.assertTrue(os.path.isfile(self.d.artifact("site")))
        # once built, it gets a unit in Alpine
        os.makedirs(os.path.join(s.layout.alpine, "etc"), exist_ok=True)
        open(os.path.join(s.layout.alpine, "etc/alpine-release"), "w").write("3.21\n")
        meta = os.path.join(s.layout.alpine, "srv/.homedroid")
        os.makedirs(meta)
        for k, v in (("commit", "upload-abc"), ("runtime", "static"), ("root", "dist")):
            open(os.path.join(meta, f"site.{k}"), "w").write(v + "\n")
        spec = [x for x in self.d.specs()][0]
        self.assertEqual(spec.service, "deploy-site")
        self.assertIn("RootDirectory=" + s.layout.alpine, spec.unit)
        self.assertIn("HOMEDROID_ROOT=\"/srv/site/dist\"", spec.env_text)
        self.assertIn("PORT=\"13002\"", spec.env_text)
        self.assertEqual(s.app.domains._resolve({"type": "deploy", "id": "site"}), ("proxy", 13002))
        self.assertEqual(s.app.domains._resolve({"type": "deploy", "id": "gone"})[0], "missing")



class ClusterPartsTest(unittest.TestCase):
    def test_balancer_snippet(self):
        from hdlinux import deploys as dp
        b = dp.parse_balance({"port": 9000})
        self.assertEqual(b, {"port": 9000, "policy": "round_robin", "healthUri": "/", "interval": 10})
        self.assertIsNone(dp.upstream("evil host", 80))
        self.assertEqual(dp.upstream("fd00::1", 3000), "[fd00::1]:3000")
        text = dp.balancer_snippet([("site", b, ["127.0.0.1:13000", "192.168.1.9:13000"])])
        self.assertIn(":9000 {\n\treverse_proxy 127.0.0.1:13000 192.168.1.9:13000 {", text)
        self.assertIn("health_uri /", text)


if __name__ == "__main__":
    unittest.main()
