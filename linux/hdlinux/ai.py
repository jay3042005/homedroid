"""The AI page (Ai.kt, AiCore.kt, LlamaRuntime.kt): an OpenAI-compatible API on port 8090 with its own key, the
dashboard's chat, cloud services the user connects, and models on the phone through llama.cpp's server. On Android
llama.cpp comes prebuilt for bionic; here it is built once from the same pinned release inside Alpine, for the
phone's own CPU, and runs as a unit in homedroid.slice on 127.0.0.1:8091 behind its own key."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import re
import secrets
import shutil
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from . import device, units
from .units import SLICE, env_file_systemd, systemd_quote

PORT, LOCAL_PORT = 8090, 8091
SERVICE = "ai-llama"
# The same llama.cpp release the Android app bundles (native/build-llama.sh).
LLAMA_TAG = "v0.5.0"
LLAMA_COMMIT = "7fe450e19305b828c199d602c23a8337aaa1f03b"
RUNTIME = "/opt/llama"
USABLE_SPEED = 5.0
HOT_C = 85.0
_GGUF = re.compile(r"[A-Za-z0-9._-]+\.gguf")

HF = "https://huggingface.co"
CATALOG = [
    # id, name, url, bytes, sha256, note, active bytes
    ("qwen2.5-0.5b", "Qwen2.5 0.5B Instruct", f"{HF}/Qwen/Qwen2.5-0.5B-Instruct-GGUF/resolve/main/qwen2.5-0.5b-instruct-q4_k_m.gguf",
     491400032, "74a4da8c9fdbcd15bd1f6d01d621410d31c6fc00986f5eb687824e7b93d7a9db", "Fastest; fine for short summaries", None),
    ("qwen2.5-1.5b", "Qwen2.5 1.5B Instruct", f"{HF}/Qwen/Qwen2.5-1.5B-Instruct-GGUF/resolve/main/qwen2.5-1.5b-instruct-q4_k_m.gguf",
     1117320736, "6a1a2eb6d15622bf3c96857206351ba97e1af16c30d7a74ee38970e434e9407e", "Good balance for most phones", None),
    ("qwen2.5-3b", "Qwen2.5 3B Instruct", f"{HF}/Qwen/Qwen2.5-3B-Instruct-GGUF/resolve/main/qwen2.5-3b-instruct-q4_k_m.gguf",
     2104932768, "626b4a6678b86442240e33df819e00132d3ba7dddfe1cdc4fbb18e0a9615c62d", "Better answers; needs 6 GB of RAM or more", None),
    ("llama3.2-1b", "Llama 3.2 1B Instruct", f"{HF}/bartowski/Llama-3.2-1B-Instruct-GGUF/resolve/main/Llama-3.2-1B-Instruct-Q4_K_M.gguf",
     807694464, "6f85a640a97cf2bf5b8e764087b1e83da0fdb51d7c9fab7d0fece9385611df83", "Small and quick", None),
    ("llama3.2-3b", "Llama 3.2 3B Instruct", f"{HF}/bartowski/Llama-3.2-3B-Instruct-GGUF/resolve/main/Llama-3.2-3B-Instruct-Q4_K_M.gguf",
     2019377696, "6c1a2b41161032677be168d354123594c0e6e67d2b9227c84f296ad037c728ff", "Good writing; needs 6 GB of RAM or more", None),
    ("gemma3-1b", "Gemma 3 1B", f"{HF}/ggml-org/gemma-3-1b-it-GGUF/resolve/main/gemma-3-1b-it-Q4_K_M.gguf",
     806058240, "8ccc5cd1f1b3602548715ae25a66ed73fd5dc68a210412eea643eb20eb75a135", "Small, multilingual", None),
    ("gemma4-e2b", "Gemma 4 E2B", f"{HF}/google/gemma-4-E2B-it-qat-q4_0-gguf/resolve/main/gemma-4-E2B_q4_0-it.gguf",
     3349516256, "fa401b55b07ee70a54c6dae3903c783a6e65064312529ea57175cb5f8dec6634",
     "Newest Gemma: smart for its speed, multilingual; runs like a 2B model", 1_450_000_000),
    ("gemma3-4b", "Gemma 3 4B", f"{HF}/ggml-org/gemma-3-4b-it-GGUF/resolve/main/gemma-3-4b-it-Q4_K_M.gguf",
     2489757856, "882e8d2db44dc554fb0ea5077cb7e4bc49e7342a1f0da57901c0802ea21a0863", "Best quality here; needs 8 GB of RAM", None),
]


def catalog() -> list[dict]:
    return [{"id": i, "name": n, "url": u, "bytes": b, "sha256": h, "note": note, "activeBytes": a or b,
             "file": u.rsplit("/", 1)[1], "ramMb": (a or b) // 1048576 * 13 // 10 + 400} for i, n, u, b, h, note, a in CATALOG]


def advise(models: list[dict], ram_mb: int, free: int, cores: int, bench_tg: float | None, bench_bytes: int | None) -> dict:
    """AiCore.advise: how each catalog model suits this phone, and the one to recommend."""
    def speed(m):
        return bench_tg * bench_bytes / m["activeBytes"] if bench_tg and bench_bytes else None

    def fit(m):
        if m["bytes"] > free - (512 << 20):
            return "no-space"
        return "fits" if m["ramMb"] < ram_mb * 0.55 else "tight" if m["ramMb"] < ram_mb * 0.75 else "too-big"
    usable = [m for m in models if fit(m) == "fits" and ((speed(m) or 0) >= USABLE_SPEED if speed(m) is not None
                                                          else cores >= 8 or m["activeBytes"] <= 1_200_000_000)]
    best = max(usable, key=lambda m: m["bytes"], default=None)
    out = {}
    for m in models:
        s, f = speed(m), fit(m)
        if m is best:
            reason = (f"The best model that answers quickly here (about {s:.0f} words/s)" if s is not None
                      else "The best model that fits this phone's memory; run the benchmark to check its speed")
        elif f == "no-space":
            reason = "Not enough free space where models are kept"
        elif f == "too-big":
            reason = "Needs more memory than this phone has"
        elif f == "tight":
            reason = "Fits, but leaves little memory for your other apps"
        elif s is not None and s < USABLE_SPEED:
            reason = f"Fits, but slow here (about {s:.1f} words/s)"
        elif s is not None:
            reason = f"About {s:.0f} words/s here"
        else:
            reason = ""
        out[m["id"]] = {"fit": f, "recommended": m is best, "wordsPerSecond": s, "reason": reason}
    return out


def base_url(kind: str, given: str) -> str:
    return {"openai": "https://api.openai.com/v1", "gemini": "https://generativelanguage.googleapis.com/v1beta/openai"}.get(
        kind, (given or "").strip().rstrip("/"))


def valid_base_url(s: str) -> bool:
    return bool(re.fullmatch(r"https?://[A-Za-z0-9.\-\[\]:]+(:\d{1,5})?(/[A-Za-z0-9._~\-/]*)?", s))


def slug(name: str, taken) -> str:
    base = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")[:24] or "ai"
    if base != "local" and base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def chat_models(kind: str, ids: list[str]) -> list[str]:
    clean = sorted(set(i.removeprefix("models/") for i in ids))
    if kind == "openai":
        return [i for i in clean if re.match(r"^(gpt-|o\d|chatgpt-)", i)
                and not re.search(r"audio|realtime|tts|transcribe|image|embedding|search|instruct|moderation", i)]
    if kind == "gemini":
        return [i for i in clean if i.startswith("gemini") and not re.search(r"embedding|image|tts|live|aqa", i)]
    return clean


def error_message(body: str) -> str:
    try:
        o = json.loads(body)
        e = o.get("error")
        if isinstance(e, dict) and e.get("message"):
            return str(e["message"])
        return str(e) if e else body[:300]
    except (ValueError, AttributeError):
        return body[:300]


def resolve(model: str, providers: list[dict], local_alias: str | None, local_up: bool, hot: bool, fallback: str, local_key: str) -> dict:
    """Where [model] runs (AiCore.resolve). LookupError for an unknown model, RuntimeError when nothing can answer."""
    def pick(m):
        if m.startswith("local/"):
            if not local_alias or m != f"local/{local_alias}":
                return None
            return {"url": f"http://127.0.0.1:{LOCAL_PORT}/v1/chat/completions", "key": local_key, "model": local_alias, "local": True,
                    "label": "On this phone", "note": None, "id": m}
        p = next((p for p in providers if m.startswith(p["id"] + "/") and len(m) > len(p["id"]) + 1), None)
        if not p:
            return None
        return {"url": p["baseUrl"] + "/chat/completions", "key": p.get("apiKey", ""), "model": m[len(p["id"]) + 1:], "local": False,
                "label": p["name"], "note": None, "id": m}
    t = pick(model)
    if t is None:
        raise LookupError(f"Unknown model {model}")
    if not t["local"] or (local_up and not hot):
        return t
    fb = pick(fallback) if fallback and fallback != model else None
    if fb and not fb["local"]:
        why = "the on-phone model isn't running" if not local_up else "the phone is too hot"
        return {**fb, "note": f"Used {fb['label']} because {why}"}
    if not local_up:
        raise RuntimeError("The on-phone model isn't running yet. Pick a model in AI → On this phone, or choose a cloud model.")
    return t


def content(response: dict) -> str:
    try:
        return (response["choices"][0]["message"].get("content") or "").strip()
    except (KeyError, IndexError, TypeError, AttributeError):
        return ""


def alias(file: str) -> str:
    return file.removesuffix(".gguf").lower()


def new_key() -> str:
    return "hd-" + secrets.token_hex(20)


def install_script() -> str:
    """Builds llama-server and llama-bench from the pinned release for this CPU (no GPU backend)."""
    return f"""set -e
apk add --no-cache --virtual .llama-build git cmake make g++ linux-headers
apk add --no-cache libstdc++ libgcc
src=/tmp/llama-src
rm -rf "$src"
git clone -q --depth 1 --branch {LLAMA_TAG} https://github.com/ggml-org/llama.cpp.git "$src"
got=$(git -C "$src" rev-parse HEAD)
[ "$got" = {LLAMA_COMMIT} ] || {{ echo "llama.cpp {LLAMA_TAG} is $got, expected {LLAMA_COMMIT}" >&2; exit 1; }}
cd "$src"
cmake -B build -DCMAKE_BUILD_TYPE=Release -DBUILD_SHARED_LIBS=OFF -DGGML_NATIVE=ON -DGGML_OPENMP=OFF \\
  -DLLAMA_CURL=OFF -DLLAMA_OPENSSL=OFF -DLLAMA_BUILD_TESTS=OFF -DLLAMA_BUILD_EXAMPLES=OFF
echo "Building llama.cpp for this CPU; this takes a while on a phone"
cmake --build build -j 4 --target llama-server llama-bench
mkdir -p {RUNTIME}/bin
install -m 755 build/bin/llama-server build/bin/llama-bench {RUNTIME}/bin/
echo {LLAMA_COMMIT} > {RUNTIME}/version
cd / && rm -rf "$src"
apk del .llama-build
echo "llama.cpp {LLAMA_TAG} installed"
"""


class Download:
    def __init__(self, name: str, file: str):
        self.name, self.file = name, file
        self.total = self.done = 0
        self.state, self.error, self.cancelled = "running", None, False

    def json(self) -> dict:
        return {"name": self.name, "file": self.file, "total": self.total, "done": self.done, "state": self.state, "error": self.error}


class Ai:
    def __init__(self, layout, modules, jobs, config):
        self.layout, self.modules, self.jobs, self.config = layout, modules, jobs, config
        self.file = os.path.join(layout.state, "ai.json")
        self.models_dir = os.path.join(layout.state, "ai", "models")
        self.lock = threading.RLock()
        self.download: Download | None = None
        self.health_error: str | None = None
        self.benchmarking = False
        self.httpd: ThreadingHTTPServer | None = None
        self.failures: dict[str, tuple[int, float]] = {}
        self.port = PORT

    # ---- settings (ai.json, 0600: provider keys never leave the phone) ----

    def load(self) -> dict:
        try:
            with open(self.file) as f:
                o = json.load(f)
                return o if isinstance(o, dict) else {}
        except (OSError, ValueError):
            return {}

    def save(self, o: dict) -> None:
        fd = os.open(self.file + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            json.dump(o, f, indent=1)
        os.replace(self.file + ".tmp", self.file)

    def get(self, key, default=None):
        return self.load().get(key, default)

    def set(self, **fields) -> None:
        with self.lock:
            o = self.load()
            o.update(fields)
            self.save(o)

    def secret(self, name: str) -> str:
        with self.lock:
            v = self.get(name)
            if not v:
                v = new_key()
                self.set(**{name: v})
            return v

    @property
    def enabled(self) -> bool:
        return bool(self.get("enabled", False))

    def providers(self) -> list[dict]:
        return [p for p in self.get("providers", []) if isinstance(p, dict) and p.get("id")]

    @staticmethod
    def public(p: dict) -> dict:
        return {"id": p["id"], "type": p["type"], "name": p["name"], "baseUrl": p["baseUrl"], "hasKey": bool(p.get("apiKey")),
                "models": p.get("models", [])}

    def threads(self) -> int:
        t = int(self.get("threads", 0) or 0)
        return t if t > 0 else max(1, min(4, (os.cpu_count() or 2) // 2))

    # ---- the local model ----

    @property
    def runtime_dir(self) -> str:
        return os.path.join(self.layout.alpine, RUNTIME.lstrip("/"))

    def runtime_installed(self) -> bool:
        return os.path.isfile(os.path.join(self.runtime_dir, "bin", "llama-server"))

    def runtime_outdated(self) -> bool:
        try:
            with open(os.path.join(self.runtime_dir, "version")) as f:
                return f.read().strip() != LLAMA_COMMIT
        except OSError:
            return False

    def local_model(self) -> str | None:
        f = self.get("localModel")
        return f if f and os.path.isfile(os.path.join(self.models_dir, f)) else None

    def local_alias(self) -> str | None:
        f = self.local_model()
        return alias(f) if f else None

    def local_up(self) -> bool:
        if not self.local_alias():
            return False
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{LOCAL_PORT}/health", timeout=1) as r:
                ok = r.status == 200
                self.health_error = None if ok else f"health check answered {r.status}"
                return ok
        except urllib.error.HTTPError as e:
            self.health_error = f"health check answered {e.code}"  # 503 while the model loads
            return False
        except OSError as e:
            self.health_error = str(getattr(e, "reason", e))
            return False

    def hot(self) -> bool:
        t = device.cpu_temp_c()
        return t is not None and t >= HOT_C

    def specs(self) -> list:
        f = self.local_model()
        if not self.enabled or self.benchmarking or not f or not self.runtime_installed() or not self.modules.alpine.installed:
            return []
        args = [f"{RUNTIME}/bin/llama-server", "-m", f"/models/{f}", "--alias", alias(f), "--host", "127.0.0.1", "--port", str(LOCAL_PORT),
                "-c", str(int(self.get("contextSize", 4096))), "-t", str(self.threads()),
                # Sleep between requests instead of spinning, and let go of the model after 10 idle minutes.
                "--poll", "0", "--sleep-idle-seconds", "600", "--jinja", "--device", "none", "-ngl", "0"]
        env_file = os.path.join(self.layout.envdir, f"{SERVICE}.env")
        unit = "\n".join([
            "# Written by homedroidd for the AI page; edits are overwritten.", "[Unit]", "Description=Homedroid AI model (llama.cpp)",
            "PartOf=homedroid.service", "After=homedroid.service", "StartLimitIntervalSec=0", "", "[Service]", f"Slice={SLICE}",
            "Type=exec", f"RootDirectory={self.layout.alpine}", "MountAPIVFS=yes", f"EnvironmentFile={env_file}",
            f"BindReadOnlyPaths={self.models_dir}:/models", "WorkingDirectory=/",
            # The phone stays usable while the model writes: lower CPU weight than the modules.
            "CPUWeight=10", "Nice=5",
            "ExecStart=" + " ".join(systemd_quote(a) for a in args),
            "Restart=on-failure", "RestartSec=5s", "RestartSteps=8", "RestartMaxDelaySec=5min"]) + "\n"
        # The key goes through the environment so it doesn't show up in the process list.
        return [units.UnitSpec(SERVICE, "ai", unit, env_file, env_file_systemd({"LLAMA_API_KEY": self.secret("localKey")}), [])]

    def local_state(self) -> str:
        if not self.local_model():
            return "none"
        if self.benchmarking:
            return "benchmarking"
        from .modules import unit_states
        name = units.unit_name(SERVICE)
        st = unit_states([name]).get(name, (None, 0))[0]
        if st is None:
            return "stopped"
        if st != "running":
            return st
        return "ready" if self.local_up() else "loading"

    def reconcile(self) -> None:
        threading.Thread(target=self.modules.reconcile, daemon=True).start()

    # ---- routing ----

    def target(self, model: str) -> dict:
        return resolve(model, self.providers(), self.local_alias(), self.local_up(), self.hot(), self.get("fallback", ""), self.secret("localKey"))

    def models(self) -> list[dict]:
        out = []
        a = self.local_alias()
        if a:
            out.append({"id": f"local/{a}", "name": a, "local": True, "label": "On this phone"})
        for p in self.providers():
            out += [{"id": f"{p['id']}/{m}", "name": m, "local": False, "label": p["name"]} for m in p.get("models", [])]
        return out

    def open(self, t: dict, body: dict, timeout: float | None = None):
        data = json.dumps({**body, "model": t["model"]}).encode()
        req = urllib.request.Request(t["url"], data=data, method="POST", headers={"Content-Type": "application/json"})
        if t["key"]:
            req.add_header("Authorization", "Bearer " + t["key"])
        return urllib.request.urlopen(req, timeout=timeout or (600 if t["local"] else 180))

    def complete(self, t: dict, body: dict, timeout: float | None = None) -> dict:
        try:
            with self.open(t, body, timeout) as r:
                return json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RuntimeError(f"{t['label']}: {error_message(e.read(65536).decode(errors='replace'))}")

    def chat(self, model: str, messages: list, max_tokens: int = 700, timeout: float | None = None) -> tuple[str, dict]:
        t = self.target(model)
        return content(self.complete(t, {"messages": messages, "stream": False, "max_tokens": max_tokens, "temperature": 0.3}, timeout)), t

    def proxy(self, h, body: dict):
        """Forwards a chat request and streams the answer back through the handler [h]."""
        try:
            t = self.target(str(body.get("model") or ""))
        except LookupError as e:
            return h.error(404, str(e))
        except RuntimeError as e:
            return h.error(503, str(e))
        try:
            r = self.open(t, body)
        except urllib.error.HTTPError as e:
            return h.error(e.code, f"{t['label']}: {error_message(e.read(65536).decode(errors='replace')) or f'error {e.code}'}")
        except OSError as e:
            return h.error(502, f"{t['label']} isn't reachable: {getattr(e, 'reason', e)}")
        with r:
            h.close_connection = True
            h.send_response(r.status)
            h.send_header("Content-Type", r.headers.get("Content-Type", "application/json"))
            h.send_header("Cache-Control", "no-store")
            h.send_header("Connection", "close")
            h.send_header("X-Homedroid-Model", t["id"])
            h.send_header("X-Homedroid-Where", "local" if t["local"] else "cloud")
            if t.get("note"):
                h.send_header("X-Homedroid-Note", t["note"])
            h.end_headers()
            try:
                while True:
                    chunk = r.read1(8192) if hasattr(r, "read1") else r.read(8192)
                    if not chunk:
                        break
                    h.wfile.write(chunk)
                    h.wfile.flush()  # each token as it comes
            except OSError:
                pass

    # ---- the API for other apps, on its own port ----

    def start(self) -> None:
        with self.lock:
            if not self.enabled or self.httpd:
                return
            ai = self

            class Api(BaseHTTPRequestHandler):
                protocol_version = "HTTP/1.1"
                server_version = "homedroid-ai"

                def log_message(self, *a):
                    pass

                def error(self, status, message):
                    body = json.dumps({"error": message}).encode()
                    self.send_response(status)
                    self.send_header("Content-Type", "application/json")
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)

                def handle_any(self):
                    n = int(self.headers.get("Content-Length") or 0)
                    if n > 4 << 20:
                        self.close_connection = True
                        return self.error(413, "Request body is too large")
                    raw = self.rfile.read(n) if n else b""
                    if self.command == "GET" and self.path == "/":
                        body = b"Homedroid AI: OpenAI-compatible API at /v1\n"
                        self.send_response(200)
                        self.send_header("Content-Type", "text/plain")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        return self.wfile.write(body)
                    # Like DNS and port forwarding: the phone has a public IPv6 address, so only home and tailnet clients.
                    from .features import private_source
                    if not (private_source(self.client_address[0]) or ai.tailnet(self.client_address[0])):
                        return self.error(403, "The AI API answers clients on your own network only")
                    h = self.headers.get("Authorization") or ""
                    given = h[7:].strip() if h.lower().startswith("bearer ") else None
                    if not given:
                        return self.error(401, "Send the Homedroid AI key as: Authorization: Bearer <key>")
                    ok, wait = ai.guard(self.client_address[0], hmac.compare_digest(given.encode(), ai.secret("key").encode()))
                    if not ok:
                        return self.error(429, f"Too many wrong keys; try again in {wait} seconds") if wait else self.error(401, "Wrong key")
                    path = self.path.split("?")[0]
                    if self.command == "GET" and path == "/v1/models":
                        body = json.dumps({"object": "list", "data": [{"id": m["id"], "object": "model", "owned_by": m["label"]}
                                                                      for m in ai.models()]}).encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "application/json")
                        self.send_header("Content-Length", str(len(body)))
                        self.end_headers()
                        return self.wfile.write(body)
                    if self.command == "POST" and path == "/v1/chat/completions":
                        try:
                            body = json.loads(raw or b"{}")
                            assert isinstance(body, dict)
                        except (ValueError, AssertionError):
                            return self.error(400, "Send a JSON chat request")
                        return ai.proxy(self, body)
                    return self.error(404, "Supported: GET /v1/models, POST /v1/chat/completions")

                do_GET = do_POST = handle_any

            try:
                self.httpd = ThreadingHTTPServer(("::", self.port), Api)
            except OSError:
                try:
                    self.httpd = ThreadingHTTPServer(("0.0.0.0", self.port), Api)
                except OSError as e:
                    self.jobs.line(f"AI: port {self.port} could not open: {e}")
                    return
            self.httpd.daemon_threads = True
            threading.Thread(target=self.httpd.serve_forever, name="ai-api", daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            if self.httpd:
                self.httpd.shutdown()
                self.httpd.server_close()
                self.httpd = None

    @staticmethod
    def tailnet(addr: str) -> bool:
        import ipaddress
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return False
        if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        return ip.version == 4 and ip in ipaddress.ip_network("100.64.0.0/10")

    def guard(self, client: str, ok: bool) -> tuple[bool, int]:
        with self.lock:
            n, until = self.failures.get(client, (0, 0.0))
            if until > time.time():
                return False, int(until - time.time()) + 1
            if ok:
                self.failures.pop(client, None)
                return True, 0
            n += 1
            wait = 0 if n < 5 else min(300, 2 ** (n - 4) * 15)
            self.failures[client] = (n, time.time() + wait)
            return False, wait

    def switch(self, on: bool, body: dict) -> str | None:
        self.set(enabled=on)
        self.start() if on else self.stop()
        self.reconcile()
        return None

    def module(self) -> dict:
        return {"id": "ai", "name": "AI", "kind": "core", "installed": True, "enabled": self.enabled, "port": PORT,
                "description": "Chat and an OpenAI-compatible API for your other apps, with models on this phone or cloud services you connect.",
                "state": "running" if self.httpd else "stopped"}

    # ---- the dashboard ----

    def json(self) -> dict:
        os.makedirs(self.models_dir, exist_ok=True)
        files = sorted(n for n in os.listdir(self.models_dir) if n.endswith(".gguf") and os.path.isfile(os.path.join(self.models_dir, n)))
        ram = device.meminfo(open("/proc/meminfo").read()).get("MemTotal", 0) // 1024 if os.path.exists("/proc/meminfo") else 0
        free = shutil.disk_usage(self.models_dir).free
        bench = self.get("benchmark")
        cat = catalog()
        bench_bytes = None
        if bench:
            bench_bytes = next((m["activeBytes"] for m in cat if m["file"] == bench.get("model")), bench.get("bytes"))
        tg = ((bench or {}).get("cpu") or {}).get("tg")
        advice = advise(cat, ram, free, os.cpu_count() or 1, tg, bench_bytes)
        lan = device.ipv4s()
        return {"enabled": self.enabled, "running": self.httpd is not None, "port": PORT, "key": self.secret("key"), "ips": lan,
                "ramTotalMb": ram, "cores": os.cpu_count() or 1, "localSupported": True, "localUnsupported": None,
                "runtimeInstalled": self.runtime_installed(), "runtimeOutdated": self.runtime_outdated(), "runtimeBytes": 0,
                "runtimeAbi": "aarch64 (built on this phone)", "device": "cpu", "devices": [], "benchmark": bench,
                "localModel": self.get("localModel"), "localState": self.local_state(), "localError": self.health_error,
                "contextSize": int(self.get("contextSize", 4096)), "threads": int(self.get("threads", 0) or 0),
                "effectiveThreads": self.threads(), "fallback": self.get("fallback", ""), "modelsDir": self.models_dir, "modelsFree": free,
                "modelsDirs": [{"path": None, "label": "Homedroid's data folder"}],
                "files": [{"file": n, "bytes": os.path.getsize(os.path.join(self.models_dir, n))} for n in files],
                "catalog": [{**{k: m[k] for k in ("id", "name", "bytes", "ramMb", "note", "file")},
                             "downloaded": os.path.isfile(os.path.join(self.models_dir, m["file"])), **advice[m["id"]]} for m in cat],
                "download": self.download.json() if self.download else None,
                "providers": [self.public(p) for p in self.providers()], "models": self.models()}

    def handle(self, h, method: str, seg: list[str], body: dict) -> tuple[int, object] | None:
        """None when the answer was already streamed through [h]."""
        if method == "GET" and not seg:
            return 200, self.json()
        if method == "POST" and seg == ["chat"]:
            self.proxy(h, {**body, "stream": True})
            return None
        if method == "POST" and seg == ["settings"]:
            return self.save_settings(body)
        if method == "POST" and seg == ["key"]:
            self.set(key=new_key())
            return 200, {"ok": True}
        if method == "POST" and seg == ["providers"]:
            return self.save_provider(body)
        if method == "POST" and len(seg) == 3 and seg[0] == "providers" and seg[2] == "refresh":
            p = next((p for p in self.providers() if p["id"] == seg[1]), None)
            if not p:
                return 404, {"error": "No such service"}
            try:
                return 200, self.public(self.refresh(p))
            except OSError as e:
                return 502, {"error": str(e) or "Couldn't list models"}
        if method == "DELETE" and len(seg) == 2 and seg[0] == "providers":
            with self.lock:
                self.set(providers=[p for p in self.providers() if p["id"] != seg[1]])
                if str(self.get("fallback", "")).startswith(seg[1] + "/"):
                    self.set(fallback="")
            return 200, {"ok": True}
        if method == "POST" and seg == ["download"]:
            return self.start_download(body)
        if method == "POST" and seg == ["download", "cancel"]:
            if self.download:
                self.download.cancelled = True
            return 200, {"ok": True}
        if method == "DELETE" and len(seg) == 2 and seg[0] == "files":
            return self.delete_model(seg[1])
        if method == "POST" and seg == ["runtime", "install"]:
            return self.install_runtime()
        if method == "POST" and seg == ["runtime", "remove"]:
            shutil.rmtree(self.runtime_dir, ignore_errors=True)
            self.reconcile()
            return 200, {"ok": True}
        if method == "POST" and seg == ["runtime", "upload"]:
            return 404, {"error": "On Linux llama.cpp is built on the phone: use Install instead"}
        if method == "POST" and seg == ["benchmark"]:
            return self.benchmark()
        return 404, {"error": "No such AI endpoint"}

    def save_settings(self, b: dict) -> tuple[int, object]:
        restart = False
        changes = {}
        if "localModel" in b:
            f = b.get("localModel") or None
            if f and (not _GGUF.fullmatch(f) or not os.path.isfile(os.path.join(self.models_dir, f))):
                return 400, {"error": "Download that model first"}
            restart |= f != self.get("localModel")
            changes["localModel"] = f
        if "contextSize" in b:
            c = b.get("contextSize")
            if not isinstance(c, int) or not 512 <= c <= 32768:
                return 400, {"error": "Context must be 512–32768 tokens"}
            restart |= c != self.get("contextSize", 4096)
            changes["contextSize"] = c
        if "threads" in b:
            t = b.get("threads")
            if not isinstance(t, int) or not 0 <= t <= 64:
                return 400, {"error": "Invalid thread count"}
            restart |= t != self.get("threads", 0)
            changes["threads"] = t
        if "device" in b:
            if b["device"] not in ("auto", "cpu", "gpu"):
                return 400, {"error": "Pick Auto, CPU or GPU"}
            if b["device"] == "gpu":
                return 400, {"error": "The Linux version runs models on the CPU only for now"}
        if "fallback" in b:
            f = str(b.get("fallback") or "")
            if f and (f.startswith("local/") or not any(f.startswith(p["id"] + "/") for p in self.providers())):
                return 400, {"error": "Pick a cloud model as the fallback"}
            changes["fallback"] = f
        if "modelsDir" in b and b.get("modelsDir"):
            return 400, {"error": "Pick one of the offered locations"}
        self.set(**changes)
        if restart and self.enabled:
            self.reconcile()
            from .modules import systemctl
            systemctl("restart", "--no-block", units.unit_name(SERVICE))
        return 200, {"ok": True}

    def save_provider(self, b: dict) -> tuple[int, object]:
        kind = b.get("type")
        if kind not in ("openai", "gemini", "compatible"):
            return 400, {"error": "Pick a service type"}
        existing = next((p for p in self.providers() if p["id"] == b.get("id")), None)
        name = "".join(c for c in str(b.get("name") or "") if ord(c) >= 32).strip()[:40] or \
            {"openai": "OpenAI", "gemini": "Google Gemini"}.get(kind, "AI service")
        base = base_url(kind, str(b.get("baseUrl") or ""))
        if not valid_base_url(base):
            return 400, {"error": "Enter the API address, like http://192.168.1.10:11434/v1"}
        key = str(b.get("apiKey") or "").strip() or (existing or {}).get("apiKey", "")
        if kind != "compatible" and not key:
            return 400, {"error": "Paste an API key"}
        if any(ord(c) < 32 for c in key) or len(key) > 512:
            return 400, {"error": "That key doesn't look right"}
        pid = existing["id"] if existing else slug(name if kind == "compatible" else kind, [p["id"] for p in self.providers()])
        p = {"id": pid, "type": kind, "name": name, "baseUrl": base, "apiKey": key, "models": (existing or {}).get("models", [])}
        try:
            # Check the key works before saving it: listing models is free on every service.
            p = self.refresh(p, save=False)
        except OSError as e:
            return 400, {"error": f"Couldn't connect: {e}"}
        with self.lock:
            self.set(providers=[x for x in self.providers() if x["id"] != pid] + [p])
        return 200, self.public(p)

    def refresh(self, p: dict, save: bool = True) -> dict:
        req = urllib.request.Request(p["baseUrl"] + "/models")
        if p.get("apiKey"):
            req.add_header("Authorization", "Bearer " + p["apiKey"])
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                data = json.loads(r.read(4 << 20))
        except urllib.error.HTTPError as e:
            raise OSError(error_message(e.read(65536).decode(errors="replace")) or f"HTTP {e.code}")
        except ValueError:
            raise OSError("it didn't answer with a model list")
        ids = [str(x.get("id")) for x in (data.get("data") or []) if isinstance(x, dict) and x.get("id")]
        models = chat_models(p["type"], ids)
        if not models:
            raise OSError("it offers no chat models")
        updated = {**p, "models": models}
        if save:
            with self.lock:
                self.set(providers=[updated if x["id"] == p["id"] else x for x in self.providers()])
        return updated

    def start_download(self, b: dict) -> tuple[int, object]:
        if self.download and self.download.state in ("running", "checking"):
            return 409, {"error": "Another model is downloading"}
        entry = next((m for m in catalog() if m["id"] == b.get("id")), None)
        url = entry["url"] if entry else str(b.get("url") or "").strip()
        name = url.split("?")[0].rsplit("/", 1)[-1]
        if not url.startswith("https://") or not _GGUF.fullmatch(name):
            return 400, {"error": 'Paste an https:// link to a .gguf file, like a Hugging Face "resolve" link'}
        if os.path.isfile(os.path.join(self.models_dir, name)):
            return 409, {"error": f"{name} is already downloaded"}
        d = Download(entry["name"] if entry else name, name)
        self.download = d
        threading.Thread(target=self.fetch, args=(d, url, entry["sha256"] if entry else None), name="ai-download", daemon=True).start()
        return 200, d.json()

    def fetch(self, d: Download, url: str, sha256: str | None) -> None:
        os.makedirs(self.models_dir, exist_ok=True)
        part = os.path.join(self.models_dir, d.file + ".part")
        try:
            have = os.path.getsize(part) if os.path.exists(part) else 0
            req = urllib.request.Request(url, headers={"Range": f"bytes={have}-"} if have else {})
            with urllib.request.urlopen(req, timeout=60) as r:
                if r.status not in (200, 206):
                    raise OSError(f"the server answered HTTP {r.status}")
                if r.status == 200:
                    have = 0
                length = int(r.headers.get("Content-Length") or 0)
                d.total, d.done = have + length, have
                if length > shutil.disk_usage(self.models_dir).free - (512 << 20):
                    raise OSError(f"not enough space: needs {d.total >> 20} MB")
                with open(part, "ab" if r.status == 206 else "wb") as out:
                    while True:
                        if d.cancelled:
                            raise OSError("cancelled")
                        chunk = r.read(1 << 16)
                        if not chunk:
                            break
                        out.write(chunk)
                        d.done += len(chunk)
            if sha256:
                d.state = "checking"
                h = hashlib.sha256()
                with open(part, "rb") as f:
                    for chunk in iter(lambda: f.read(1 << 20), b""):
                        h.update(chunk)
                if h.hexdigest() != sha256:
                    os.remove(part)
                    raise OSError("the download was damaged; try again")
            os.replace(part, os.path.join(self.models_dir, d.file))
            if not self.get("localModel"):  # the first model is the one to run
                self.set(localModel=d.file)
                if self.enabled:
                    self.reconcile()
            d.state = "done"
        except Exception as e:
            if d.cancelled and os.path.exists(part):
                os.remove(part)
            d.state = "cancelled" if d.cancelled else "failed"
            d.error = str(e) or type(e).__name__

    def delete_model(self, file: str) -> tuple[int, object]:
        if not _GGUF.fullmatch(file):
            return 400, {"error": "invalid file"}
        f = os.path.join(self.models_dir, file)
        if not os.path.isfile(f):
            return 404, {"error": "No such model"}
        if self.get("localModel") == file:
            self.set(localModel=None)
            self.modules.reconcile()  # stops the server before the file goes
        os.remove(f)
        return 200, {"ok": True}

    def install_runtime(self) -> tuple[int, object]:
        def work():
            self.modules.alpine.ensure(self.jobs.line)
            rc = self.modules.alpine.run(install_script(), self.jobs.line)
            if rc != 0:
                return f"building llama.cpp failed (exit {rc})"
            if self.enabled:
                self.modules.reconcile()
            return None
        if not self.jobs.start(f"Installing llama.cpp {LLAMA_TAG} for this phone", work, "AI"):
            return 409, {"error": "Another job is running; wait for it to finish"}
        return 200, {"ok": True}

    def benchmark(self) -> tuple[int, object]:
        f = self.local_model()
        if not f:
            return 409, {"error": "Pick a model to run first"}
        if not self.runtime_installed():
            return 409, {"error": "Install llama.cpp first"}

        def work():
            self.benchmarking = True
            try:
                self.modules.reconcile()  # stops the model server: the phone has memory for one copy
                self.jobs.line("Benchmarking on the CPU…")
                out: list[str] = []
                rc = self.modules.alpine.run(f'exec {RUNTIME}/bin/llama-bench -m "/models/$M" -p 128 -n 48 -r 2 -o json -ngl 0 -t {self.threads()}',
                                             out.append, env={"M": f}, binds=[(self.models_dir, "/models")])
                text = "\n".join(out)
                if rc != 0:
                    for x in [x for x in out if x.strip()][-8:]:
                        self.jobs.line("  " + x)
                    return f"llama-bench failed (exit {rc})"
                try:
                    rows = json.loads(text[text.index("["):])
                except ValueError:
                    return "couldn't read the benchmark results"
                pp = next((r.get("avg_ts", 0) for r in rows if r.get("n_prompt", 0) > 0), 0)
                tg = next((r.get("avg_ts", 0) for r in rows if r.get("n_gen", 0) > 0), 0)
                self.jobs.line(f"  the CPU: reads {pp:.1f} tokens/s, writes {tg:.1f} tokens/s")
                self.set(benchmark={"model": f, "bytes": os.path.getsize(os.path.join(self.models_dir, f)), "at": int(time.time() * 1000),
                                    "cpu": {"pp": pp, "tg": tg}})
                return None
            finally:
                self.benchmarking = False
                self.modules.reconcile()
        if not self.jobs.start(f"Benchmarking {f}", work, "AI"):
            return 409, {"error": "Another job is running; wait for it to finish"}
        return 200, {"ok": True}
