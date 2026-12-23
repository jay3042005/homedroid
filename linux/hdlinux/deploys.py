"""Deployments (Deploys.kt, DeployOps.kt, DeployCore.kt): web apps from a git repository or an uploaded archive,
built in /srv/<id> inside Alpine and run as units in homedroid.slice. CI can redeploy through /hooks/deploy/<id>
with a token (only its hash is kept) or a GitHub webhook with an HMAC signature. Load balancing and rolling
out to other phones need the cluster, which the Linux version doesn't have yet."""
from __future__ import annotations

import gzip
import hashlib
import hmac
import io
import json
import os
import re
import secrets
import shutil
import stat
import tarfile
import threading
import time
import zipfile

from . import units
from .units import SLICE, env_file_systemd, systemd_quote

RESERVED_PORTS = {2019, 2283, 5432, 6379, 8022, 8080, 8081, 8090, 8091, 8096, 8123, 8800, 8801, 22, 53, 80}
EDITABLE = ("branch", "build", "start", "runtime", "env", "autoDeploy", "pipeline", "replicated", "balanced")
POLICIES = {"round_robin", "first", "least_conn", "ip_hash", "random"}
BALANCER_SNIPPET = "homedroid-balancer.caddy"


def parse_balance(o) -> dict | None:
    """DeployCore.Balance.parse: the balancer settings, or None; ValueError when invalid."""
    if not o:
        return None
    if not isinstance(o, dict):
        raise ValueError("balanced must be an object")
    port = o.get("port")
    if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
        raise ValueError("the balancer port must be between 1024 and 65535")
    policy = o.get("policy") or "round_robin"
    if policy not in POLICIES:
        raise ValueError(f"unknown balancing policy {policy}")
    uri = o.get("healthUri") or "/"
    # It's written into the Caddyfile: nothing that could end a token or a block.
    if not isinstance(uri, str) or len(uri) > 200 or not re.fullmatch(r"/[A-Za-z0-9._~/?&=%+-]*", uri):
        raise ValueError("the health check path must start with / and have no spaces")
    interval = o.get("interval", 10)
    if not isinstance(interval, int) or isinstance(interval, bool) or not 2 <= interval <= 3600:
        raise ValueError("the health check interval must be 2–3600 seconds")
    return {"port": port, "policy": policy, "healthUri": uri, "interval": interval}


def upstream(host: str, port: int) -> str | None:
    """A Caddy upstream for host:port, or None for anything that isn't a plain address or name."""
    if not 1 <= port <= 65535 or "%" in host or not re.fullmatch(r"[0-9A-Za-z.:-]{1,253}", host):
        return None
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def balancer_snippet(sites: list[tuple[str, dict, list[str]]]) -> str:
    out = "# Managed by Homedroid: load-balanced deployments. Changes here are overwritten.\n"
    for did, b, ups in sorted(sites):
        if not ups:
            continue
        out += (f"\n# {did}\n:{b['port']} {{\n\treverse_proxy {' '.join(ups)} {{\n\t\tlb_policy {b['policy']}\n"
                f"\t\tlb_try_duration 5s\n\t\thealth_uri {b['healthUri']}\n\t\thealth_interval {b['interval']}s\n"
                "\t\thealth_timeout 5s\n\t\tfail_duration 30s\n\t}\n}\n")
    return out
MAX_UPLOAD = 512 << 20
MAX_UNPACKED = 2048 << 20
MAX_ENTRIES = 100_000
MAX_STEPS = 30
MAX_STEP_LOG = 64 * 1024
AUTO_DEPLOY_S = 300
WAIT_S = 30 * 60
_ENV = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CREDS = re.compile(r"://[^/@]+@")
_RUN_ID = re.compile(r"[0-9]{13}-[0-9a-f]{4}")

# ---- runtimes (Runtimes) ----

RULES = [("deno", ["deno.json", "deno.jsonc"]), ("bun", ["bun.lockb", "bun.lock"]), ("php", ["composer.json"]),
         ("node", ["package.json"]), ("go", ["go.mod"]), ("python", ["requirements.txt", "pyproject.toml"]),
         ("php", ["index.php", "public/index.php"])]
BUN_VERSION = "1.3.0"
BUN_INSTALL = f"""command -v bun >/dev/null || {{
  case $(uname -m) in aarch64) a=aarch64 ;; x86_64) a=x64 ;; *) echo "Bun has no build for $(uname -m)" >&2; exit 1 ;; esac
  command -v curl >/dev/null || apk add --no-cache curl
  t=$(mktemp -d); f=bun-linux-$a-musl
  u=https://github.com/oven-sh/bun/releases/download/bun-v{BUN_VERSION}
  curl -fsSL -o "$t/$f.zip" "$u/$f.zip"
  curl -fsSL -o "$t/SHASUMS256.txt" "$u/SHASUMS256.txt"
  (cd "$t" && grep " $f.zip$" SHASUMS256.txt | sha256sum -c -)
  apk add --no-cache libstdc++ libgcc
  unzip -q "$t/$f.zip" -d "$t" && install -m 755 "$t/$f/bun" /usr/local/bin/bun
  rm -rf "$t"
}}
bun install"""
PHP_PACKAGES = ("php84 php84-ctype php84-curl php84-dom php84-fileinfo php84-iconv php84-mbstring php84-openssl php84-pdo "
                "php84-pdo_sqlite php84-phar php84-session php84-tokenizer php84-xml")
RUNTIMES = {
    "node": ("command -v npm >/dev/null || apk add --no-cache nodejs npm\nif [ -f package-lock.json ]; then npm ci; else npm install; fi",
             "npm run build --if-present", "npm start"),
    "python": ("command -v python3 >/dev/null || apk add --no-cache python3\n[ -d .venv ] || python3 -m venv .venv\n"
               "if [ -f requirements.txt ]; then .venv/bin/pip install -r requirements.txt\n"
               "elif [ -f pyproject.toml ]; then .venv/bin/pip install .; fi", "",
               "for f in main.py app.py server.py; do [ -f $f ] && exec .venv/bin/python $f; done; "
               "echo 'Set a start command for this Python app' >&2; exit 1"),
    "go": ("command -v go >/dev/null || apk add --no-cache go git\ngo mod download", "mkdir -p .homedroid && go build -o .homedroid/server .",
           "exec ./.homedroid/server"),
    "php": (f"command -v php84 >/dev/null || apk add --no-cache {PHP_PACKAGES}\n"
            "if [ -f composer.json ]; then command -v composer >/dev/null || apk add --no-cache composer; "
            "composer install --no-dev --no-interaction --optimize-autoloader; fi", "",
            "d=.; [ -f public/index.php ] && d=public; PHP_CLI_SERVER_WORKERS=4 exec php84 -S 0.0.0.0:$PORT -t $d"),
    "bun": (BUN_INSTALL, "if grep -q '\"build\"[[:space:]]*:' package.json 2>/dev/null; then bun run build; fi",
            "if grep -q '\"start\"[[:space:]]*:' package.json 2>/dev/null; then exec bun run start; fi; "
            "for f in index.ts index.js server.ts server.js; do [ -f $f ] && exec bun run $f; done; "
            "echo 'Set a start command for this Bun app' >&2; exit 1"),
    "deno": ("command -v deno >/dev/null || apk add --no-cache deno\ndeno install",
             "if grep -qs '\"build\"[[:space:]]*:' deno.json deno.jsonc; then deno task build; fi",
             "if grep -qs '\"start\"[[:space:]]*:' deno.json deno.jsonc; then exec deno task start; fi; "
             "for f in main.ts main.js server.ts mod.ts; do [ -f $f ] && exec deno run -A $f; done; "
             "echo 'Set a start command for this Deno app' >&2; exit 1"),
    # Android serves static sites with its bundled Caddy; here busybox's httpd in Alpine does it.
    "static": ("command -v httpd >/dev/null || apk add --no-cache busybox-extras", "",
               'exec httpd -f -p "$PORT" -h "$HOMEDROID_ROOT"'),
}
CHOICES = ["auto", "node", "python", "go", "php", "bun", "deno", "static"]


def detect_script() -> str:
    return "\n".join(("if " if i == 0 else "elif ") + " || ".join(f"[ -f {f} ]" for f in files) + f"; then rt={rt}"
                     for i, (rt, files) in enumerate(RULES)) + "\nelse rt=static; fi"


def install_script() -> str:
    out = "case $rt in\n"
    for rid, (install, _, _) in RUNTIMES.items():
        if install:
            out += f"{rid})\n" + "\n".join("  " + x for x in install.split("\n")) + " ;;\n"
    out += 'esac\nif [ -n "$BUILD" ]; then sh -c "$BUILD"\nelse case $rt in\n'
    for rid, (_, build, _) in RUNTIMES.items():
        if build:
            out += f"{rid}) {build} ;;\n"
    return out + "esac; fi"


def fetch_script(did: str, meta: str = "/srv/.homedroid") -> str:
    return f"""command -v git >/dev/null || apk add --no-cache git ca-certificates
gd={meta}/{did}.git
clean=$(printf '%s' "$REPO" | sed -E 's#^(https?://)[^/]*@#\\1#')
if [ -d "$dir/.git" ] && [ ! -L "$dir/.git" ]; then
  rm -rf "$gd"
  (cd "$dir" && git init -q --separate-git-dir="$gd" >/dev/null)
fi
if [ -f "$dir/.git" ] && [ -d "$gd" ]; then
  cd "$dir"
  git remote set-url origin "$clean"
  git fetch --depth 1 "$REPO" "$BRANCH"
  git reset --hard FETCH_HEAD
  git clean -fdx -e node_modules -e .venv
else
  rm -rf "$dir" "$gd"
  git clone --depth 1 --branch "$BRANCH" --separate-git-dir="$gd" "$REPO" "$dir"
  cd "$dir"
  git remote set-url origin "$clean"
fi
echo "commit $(git rev-parse --short HEAD): $(git log -1 --format=%s)"
"""[:-1]


def build_script(d: dict) -> str:
    did = d["id"]
    fetch = 'cd "$dir"\necho "upload $REV"' if d["source"] == "upload" else fetch_script(did)
    commit = 'echo "$REV"' if d["source"] == "upload" else "git rev-parse HEAD"
    return "\n".join([
        f'meta=/srv/.homedroid\ndir=/srv/{did}\nmkdir -p "$meta"\nrm -f "$meta/{did}.error"\n'
        f'trap \'echo "build failed" > "$meta/{did}.error"\' EXIT',
        fetch,
        f'rt={d["runtime"]}\nif [ "$rt" = auto ]; then\n{detect_script()}\nfi\necho "runtime: $rt"',
        install_script(),
        f'root=.\nif [ "$rt" = static ]; then\n  for c in dist build public out _site; do [ -f "$c/index.html" ] && {{ root=$c; break; }}; done\nfi\n'
        f'echo "$rt" > "$meta/{did}.runtime"\necho "$root" > "$meta/{did}.root"\n{commit} > "$meta/{did}.commit"\ntrap - EXIT'])


# ---- hooks and pipelines (DeployHooksCore, Pipelines) ----

def new_secret(prefix: str) -> str:
    return prefix + secrets.token_hex(32)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def token_matches(given: str | None, stored: str) -> bool:
    return bool(given) and bool(stored) and hmac.compare_digest(token_hash(given), stored)


def github_signature_valid(secret: str, body: bytes, header: str | None) -> bool:
    if not secret or not header or not header.startswith("sha256="):
        return False
    expected = "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header.lower())


def push_branch(payload: dict) -> str | None:
    ref = str(payload.get("ref") or "")
    return ref.removeprefix("refs/heads/") if ref.startswith("refs/heads/") else None


def parse_pipeline(value) -> list[dict]:
    if value is None:
        return []
    if isinstance(value, str):
        if not value.strip():
            return []
        try:
            value = json.loads(value)
        except ValueError:
            raise ValueError("pipeline isn't valid JSON")
    if isinstance(value, dict):
        value = value.get("steps")
        if not isinstance(value, list):
            raise ValueError('pipeline needs a "steps" list')
    if not isinstance(value, list):
        raise ValueError("pipeline must be a list of steps")
    if len(value) > MAX_STEPS:
        raise ValueError(f"a pipeline can have at most {MAX_STEPS} steps")
    out = []
    for i, o in enumerate(value, 1):
        if not isinstance(o, dict):
            raise ValueError(f"pipeline step {i} must be {{name, run}}")
        run = str(o.get("run") or "").strip()
        if not run or len(run) > 4000:
            raise ValueError(f"pipeline step {i} needs a run command")
        name = "".join(c for c in str(o.get("name") or "") if ord(c) >= 32).strip()[:80] or f"Step {i}"
        out.append({"name": name, "run": run})
    return out


class Runs:
    """A deployment's pipeline runs, one JSON file each, the newest 20 kept (PipelineRuns)."""

    def __init__(self, d: str, keep: int = 20):
        self.dir, self.keep = d, keep
        self.lock = threading.Lock()

    def _file(self, rid: str) -> str | None:
        return os.path.join(self.dir, rid + ".json") if _RUN_ID.fullmatch(rid) else None

    def _ids(self) -> list[str]:
        try:
            return sorted(n[:-5] for n in os.listdir(self.dir) if n.endswith(".json") and _RUN_ID.fullmatch(n[:-5]))
        except OSError:
            return []

    def create(self, trigger: str, steps: list[dict]) -> dict:
        with self.lock:
            os.makedirs(self.dir, exist_ok=True)
            ids = self._ids()
            # Sortable by name: millisecond time (kept increasing), then a random suffix.
            now = max(int(time.time() * 1000), int(ids[-1][:13]) + 1 if ids else 0)
            run = {"id": f"{now:013d}-{secrets.randbelow(0x10000):04x}", "trigger": trigger, "status": "queued", "started": now, "ms": 0,
                   "steps": [{"name": s["name"], "status": "pending", "ms": 0, "log": ""} for s in steps]}
            self._save(run)
            for old in self._ids()[:-self.keep]:
                os.remove(self._file(old))
            return run

    def _save(self, run: dict) -> None:
        f = self._file(run["id"])
        with open(f + ".tmp", "w") as fh:
            json.dump(run, fh)
        os.replace(f + ".tmp", f)

    def save(self, run: dict) -> None:
        with self.lock:
            self._save(run)

    def get(self, rid: str) -> dict | None:
        f = self._file(rid)
        try:
            with open(f) as fh:
                return json.load(fh)
        except (OSError, TypeError, ValueError):
            return None

    def list(self) -> list[dict]:
        out = []
        for rid in reversed(self._ids()):
            r = self.get(rid)
            if r:
                for s in r.get("steps", []):
                    s.pop("log", None)
                out.append(r)
        return out


# ---- uploads (UploadArchive) ----

def entry_path(name: str) -> str | None:
    if "\0" in name or "\\" in name or name.startswith("/"):
        return None
    parts = [p for p in name.split("/") if p and p != "."]
    return None if ".." in parts else "/".join(parts)


def extract(archive: str, dest: str, max_bytes: int = MAX_UNPACKED) -> int:
    """Unpacks a .zip, .tar.gz or .tar into [dest] (which must not exist), without links or paths outside it."""
    os.makedirs(dest)
    total, count = 0, 0
    with open(archive, "rb") as f:
        head = f.read(512)

    def add(size: int):
        nonlocal total, count
        total += size
        count += 1
        if total > max_bytes or count > MAX_ENTRIES:
            raise ValueError(f"The project unpacks to more than {max_bytes >> 20} MB")

    if head[:4] == b"PK\x03\x04":
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                rel = entry_path(info.filename)
                if rel is None:
                    raise ValueError(f"Unsafe path in the archive: {info.filename[:80]}")
                if not rel:
                    continue
                target = os.path.join(dest, rel)
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode):
                    continue  # links could point anywhere on the phone
                if info.is_dir():
                    os.makedirs(target, exist_ok=True)
                    continue
                add(info.file_size)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                with z.open(info) as src, open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                if mode & 0o111:
                    os.chmod(target, 0o755)
    elif head[:2] == b"\x1f\x8b" or head[257:262] == b"ustar":
        with tarfile.open(archive, "r:*") as t:
            for m in t:
                rel = entry_path(m.name)
                if rel is None:
                    raise ValueError(f"Unsafe path in the archive: {m.name[:80]}")
                if not rel or not (m.isreg() or m.isdir()):
                    continue
                target = os.path.join(dest, rel)
                if m.isdir():
                    os.makedirs(target, exist_ok=True)
                    continue
                add(m.size)
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = t.extractfile(m)
                with open(target, "wb") as out:
                    shutil.copyfileobj(src, out)
                if m.mode & 0o111:
                    os.chmod(target, 0o755)
    else:
        raise ValueError("Upload a .zip, .tar.gz or .tar file")
    children = os.listdir(dest)
    if len(children) == 1:  # one top folder (repo-main/): its contents become the project
        only = os.path.join(dest, children[0])
        if os.path.isdir(only) and not os.path.islink(only):
            tmp = dest + ".hoist"
            os.rename(only, tmp)
            os.rmdir(dest)
            os.rename(tmp, dest)
    return total


class Deploys:
    def __init__(self, layout, modules, jobs, config):
        self.layout, self.modules, self.jobs, self.config = layout, modules, jobs, config
        self.file = os.path.join(layout.state, "deploys.json")
        self.lock = threading.RLock()
        self.hook_failures: dict[str, tuple[int, float]] = {}
        self.cluster = lambda: None  # the cluster, set by the App (rolling out, load balancing)
        self.hosting = None  # web hosting's Caddy, set by the App (load balancing)

    # ---- storage ----

    def all(self) -> list[dict]:
        try:
            with open(self.file) as f:
                return [d for d in json.load(f) if isinstance(d, dict) and d.get("id")]
        except (OSError, ValueError, TypeError):
            return []

    def get(self, did: str) -> dict | None:
        return next((d for d in self.all() if d["id"] == did), None)

    def save(self, items: list[dict]) -> None:
        fd = os.open(self.file + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # env values and hook secrets
        with os.fdopen(fd, "w") as f:
            json.dump(items, f, indent=2)
        os.replace(self.file + ".tmp", self.file)

    def data_dir(self, did: str) -> str:
        return os.path.join(self.layout.state, "deploys", did)

    def artifact(self, did: str) -> str:
        return os.path.join(self.data_dir(did), "artifact")

    def runs(self, did: str) -> Runs:
        return Runs(os.path.join(self.data_dir(did), "runs"))

    def meta(self, did: str, name: str) -> str | None:
        try:
            with open(os.path.join(self.layout.alpine, "srv/.homedroid", f"{did}.{name}")) as f:
                return f.read().strip() or None
        except OSError:
            return None

    def validate(self, o: dict, did: str, name: str, imported: bool, replica: bool = False) -> dict:
        source = o.get("source") or "git"
        if source not in ("git", "upload"):
            raise ValueError("source must be git or upload")
        repo = str(o.get("repo") or "").strip()
        if source == "git" and not (repo.startswith("https://") or repo.startswith("git@")):
            raise ValueError("repo must be an https:// or git@ URL")
        port = o.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1024 <= port <= 65535:
            raise ValueError("port must be between 1024 and 65535")
        taken = {p for d in self.all() if d["id"] != did for p in (d["port"], (d.get("balanced") or {}).get("port")) if p} \
            | RESERVED_PORTS | {a.port for a in self.modules.catalog if a.port}
        if port in taken:
            raise ValueError(f"port {port} is already used")
        runtime = o.get("runtime") or "auto"
        if runtime not in CHOICES:
            raise ValueError(f"unknown runtime {runtime}")
        env = o.get("env") or {}
        if not isinstance(env, dict) or not all(_ENV.fullmatch(k) for k in env):
            raise ValueError("environment variable names must be letters, digits and _")
        balance = None if replica else parse_balance(o.get("balanced"))
        if balance and (balance["port"] == port or balance["port"] in taken):
            raise ValueError(f"balancer port {balance['port']} is already used")
        return {"id": did, "name": name, "repo": repo if source == "git" else "", "branch": str(o.get("branch") or "").strip() or "main",
                "port": port, "runtime": runtime, "build": str(o.get("build") or "").strip(), "start": str(o.get("start") or "").strip(),
                "env": {k: str(v) for k, v in env.items()}, "autoDeploy": source == "git" and bool(o.get("autoDeploy")),
                "source": source, "replicated": not replica and bool(o.get("replicated")), "replica": replica, "balanced": balance,
                "pipeline": parse_pipeline(o.get("pipeline")),
                "tokenHash": o.get("tokenHash", "") if imported else "",
                "webhookSecret": o.get("webhookSecret", "") if imported else new_secret("whsec_")}

    def public(self, d: dict, states: dict | None = None) -> dict:
        st = (states or {}).get(units.unit_name(self.service(d["id"])), (None, 0))
        return {"id": d["id"], "name": d["name"], "repo": _CREDS.sub("://***@", d["repo"]), "branch": d["branch"], "port": d["port"],
                "runtime": d["runtime"], "build": d["build"], "start": d["start"], "env": {k: "***" for k in d["env"]},
                "autoDeploy": d["autoDeploy"], "source": d["source"], "replicated": bool(d.get("replicated")),
                "replica": bool(d.get("replica")), "balanced": d.get("balanced"), "pipeline": d.get("pipeline") or [], "hasToken": bool(d.get("tokenHash")), "hasWebhookSecret": bool(d.get("webhookSecret")),
                "hooks": {"deploy": f"/hooks/deploy/{d['id']}", "artifact": f"/hooks/deploy/{d['id']}/artifact",
                          "github": f"/hooks/github/{d['id']}"},
                "state": st[0] or "stopped", "restarts": st[1], "commit": self.meta(d["id"], "commit"),
                "detected": self.meta(d["id"], "runtime"), "error": self.meta(d["id"], "error")}

    @staticmethod
    def service(did: str) -> str:
        return f"deploy-{did}"

    def list_json(self) -> list[dict]:
        from .modules import unit_states
        items = self.all()
        states = unit_states([units.unit_name(self.service(d["id"])) for d in items]) if items else {}
        return [self.public(d, states) for d in items]

    # ---- units ----

    def run_env(self, d: dict) -> dict:
        return {**d["env"], "PORT": str(d["port"]), "HOST": "0.0.0.0", "NODE_ENV": "production", "GOFLAGS": "-buildvcs=false",
                "HOME": "/root", "LANG": "C.UTF-8",
                "PATH": f"/srv/{d['id']}/.venv/bin:/srv/{d['id']}/node_modules/.bin:/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"}

    def specs(self) -> list:
        if not self.modules.alpine.installed:
            return []
        out = []
        for d in self.all():
            commit, rt = self.meta(d["id"], "commit"), self.meta(d["id"], "runtime")
            if not commit or not rt:
                continue
            env = self.run_env(d)
            start = d["start"] or RUNTIMES.get(rt, ("", "", ""))[2]
            if rt == "static":
                env["HOMEDROID_ROOT"] = os.path.normpath(f"/srv/{d['id']}/{self.meta(d['id'], 'root') or '.'}")
            if not start:
                continue
            env_file = os.path.join(self.layout.envdir, f"{self.service(d['id'])}.env")
            unit = "\n".join([
                "# Written by homedroidd from deploys.json; edits are overwritten.", "[Unit]",
                f"Description=Homedroid deployment {d['name'].replace('%', '%%')}", "PartOf=homedroid.service",
                "After=homedroid.service network-online.target", "Wants=network-online.target", "StartLimitIntervalSec=0", "",
                "[Service]", f"Slice={SLICE}", "Type=exec", f"RootDirectory={self.layout.alpine}", "MountAPIVFS=yes",
                f"EnvironmentFile={env_file}", f"WorkingDirectory=/srv/{d['id']}",
                "ExecStart=" + " ".join(systemd_quote(a) for a in ["/bin/sh", "-c", start]),
                "Restart=on-failure", "RestartSec=3s", "RestartSteps=8", "RestartMaxDelaySec=5min"]) + "\n"
            out.append(units.UnitSpec(self.service(d["id"]), self.service(d["id"]), unit, env_file, env_file_systemd(env), []))
        return out

    # ---- jobs ----

    def stage_upload(self, d: dict) -> str:
        art = self.artifact(d["id"])
        if not os.path.isfile(art):
            raise ValueError("Upload the project first")
        meta = os.path.join(self.layout.alpine, "srv/.homedroid")
        os.makedirs(meta, exist_ok=True)
        staged = os.path.join(meta, f"{d['id']}.upload")
        shutil.rmtree(staged, ignore_errors=True)
        self.jobs.line(f"Unpacking {os.path.getsize(art) >> 10} KB")
        try:
            extract(art, staged)
        except Exception:
            shutil.rmtree(staged, ignore_errors=True)
            raise
        dest = os.path.join(self.layout.alpine, "srv", d["id"])
        for keep in ("node_modules", ".venv"):
            old = os.path.join(dest, keep)
            if os.path.isdir(old) and not os.path.exists(os.path.join(staged, keep)):
                os.rename(old, os.path.join(staged, keep))
        shutil.rmtree(dest, ignore_errors=True)
        os.rename(staged, dest)
        h = hashlib.sha256()
        with open(art, "rb") as f:
            for chunk in iter(lambda: f.read(1 << 16), b""):
                h.update(chunk)
        return "upload-" + h.hexdigest()[:12]

    def pipeline(self, d: dict) -> list[dict]:
        if d.get("pipeline"):
            return d["pipeline"]
        base = os.path.join(self.layout.alpine, "srv", d["id"], ".homedroid")
        f = os.path.join(base, "pipeline.json")
        if os.path.islink(base) or os.path.islink(f) or not os.path.isfile(f):
            return []
        if os.path.getsize(f) > 64 * 1024:
            raise ValueError(".homedroid/pipeline.json is too large")
        with open(f) as fh:
            return parse_pipeline(fh.read())

    def run_pipeline(self, d: dict, trigger: str, run: dict | None = None) -> str | None:
        try:
            steps = self.pipeline(d)
        except ValueError as e:
            return str(e)
        if not steps:
            return None
        runs = self.runs(d["id"])
        record = run or runs.create(trigger, steps)
        started = int(time.time() * 1000)
        record.update({"status": "running", "started": started})
        runs.save(record)
        error = None
        for i, step in enumerate(steps):
            o = record["steps"][i]
            if error:
                o["status"] = "skipped"
                continue
            self.jobs.line(f"▶ {step['name']}")
            o["status"] = "running"
            runs.save(record)
            log: list[str] = []
            t0 = time.time()

            def line(text):
                self.jobs.line(text)
                log.append(text)
            rc = self.modules.alpine.run(f'cd "/srv/{d["id"]}"\nexec /bin/sh -c "$HOMEDROID_STEP"', line,
                                         env={**self.run_env(d), "HOMEDROID_STEP": step["run"]})
            text = "\n".join(log)
            o.update({"ms": int((time.time() - t0) * 1000), "status": "passed" if rc == 0 else "failed",
                      "log": text if len(text) <= MAX_STEP_LOG else "…\n" + text[-MAX_STEP_LOG:]})
            if rc != 0:
                error = f'pipeline step "{step["name"]}" exited with {rc}'
            record["ms"] = int(time.time() * 1000) - started
            runs.save(record)
        record.update({"status": "failed" if error else "passed", "ms": int(time.time() * 1000) - started})
        runs.save(record)
        return error

    def deploy(self, did: str) -> str | None:
        d = self.get(did)
        if d is None:
            return f"no deployment {did}"
        self.modules.alpine.ensure(self.jobs.line)
        rev = self.stage_upload(d) if d["source"] == "upload" else ""
        env = {**d["env"], "REPO": d["repo"], "BRANCH": d["branch"], "BUILD": d["build"], "REV": rev, "GOFLAGS": "-buildvcs=false"}
        rc = self.modules.alpine.run(build_script(d), self.jobs.line, env=env)
        if rc != 0:
            return f"build exited with {rc}"  # the previous version keeps running
        err = self.run_pipeline(d, "deploy")
        if err:
            return err
        self.modules.reconcile()
        from .modules import systemctl
        systemctl("restart", "--no-block", units.unit_name(self.service(did)))
        return None

    def undeploy(self, did: str) -> str | None:
        d = self.get(did)
        if d is None:
            return f"no deployment {did}"
        with self.lock:
            self.save([x for x in self.all() if x["id"] != did])
        self.modules.reconcile()
        shutil.rmtree(os.path.join(self.layout.alpine, "srv", did), ignore_errors=True)
        meta = os.path.join(self.layout.alpine, "srv/.homedroid")
        for name in (os.listdir(meta) if os.path.isdir(meta) else []):
            if name.startswith(did + "."):
                p = os.path.join(meta, name)
                shutil.rmtree(p, ignore_errors=True) if os.path.isdir(p) else os.remove(p)
        shutil.rmtree(self.data_dir(did), ignore_errors=True)
        try:
            self.refresh_balancer()
        except Exception:
            pass
        return None

    def queue(self, did: str, done: threading.Event | None = None, result: list | None = None) -> bool:
        d = self.get(did)

        def work():
            err = None
            try:
                err = self.deploy(did)
                if not err and (self.get(did) or {}).get("replicated"):
                    err = self.rollout(self.get(did))
                self.refresh_balancer()
                return err
            except Exception as e:
                err = str(e)
                raise
            finally:
                if result is not None:
                    result.append(err)
                if done is not None:
                    done.set()
        return d is not None and self.jobs.start(f"Deploying {d['name']}", work, d["name"])

    def start(self, did: str, wait: bool) -> tuple[int, dict]:
        """Queues a deploy; with [wait] (CI, ?wait=1), answers once it's built."""
        done, result = threading.Event(), []
        if not self.queue(did, done, result):
            return 409, {"error": "another install is running"}
        if not wait:
            return 200, {"ok": True, "queued": True}
        if not done.wait(WAIT_S):
            return 504, {"error": "Still deploying; see the dashboard"}
        if result and result[0]:
            return 500, {"ok": False, "error": result[0]}
        return 200, {"ok": True, "commit": self.meta(did, "commit")}

    # ---- across the cluster (DeployOps.rollout and refreshBalancer) ----

    def save_replica(self, did: str, o: dict) -> tuple[int, dict]:
        """POST /api/deploys/<id>/replica from the phone that owns the deployment."""
        if not re.fullmatch(r"[a-z0-9-]{1,64}", did):
            return 400, {"error": "invalid deployment"}
        with self.lock:
            old = self.get(did)
            if old and not old.get("replica"):
                return 409, {"error": f"this phone has its own deployment called {did}"}
            try:
                d = self.validate({**o, "replicated": False, "balanced": None}, did, str(o.get("name") or did).strip() or did, True,
                                  replica=True)
            except ValueError as e:
                return 400, {"error": str(e)}
            self.save([x for x in self.all() if x["id"] != did] + [d])
        return 200, {"ok": True}

    def rollout(self, d: dict) -> str | None:
        """Deploys [d] on each other phone in turn, waiting for its build and for it to answer, before going on."""
        cl = self.cluster()
        peers = list(cl.state.peers.values()) if cl else []
        if not peers:
            self.jobs.line("No other phones in the cluster to roll out to")
            return None
        from .cluster import request
        for p in peers:
            self.jobs.line(f"Rolling out to {p['name']}")
            try:
                if not p.get("address"):
                    raise OSError("its address isn't known yet")
                st, o = cl.peer_json(p, "POST", f"/api/deploys/{d['id']}/replica", d)
                if st != 200:
                    raise OSError(o.get("error") or f"answered {st}")
                if d["source"] == "upload":
                    art = self.artifact(d["id"])

                    def send(sock, path=art):
                        with open(path, "rb") as f:
                            while chunk := f.read(1 << 16):
                                sock.sendall(chunk)
                    with request(cl.identity, p["address"], p["port"], p["fingerprint"], "POST", f"/api/deploys/{d['id']}/upload?wait=1",
                                 {"Content-Type": "application/octet-stream"}, stream=send, length=os.path.getsize(art),
                                 read_timeout=WAIT_S + 60) as res:
                        st, o = res.status, res.json()
                else:
                    st, o = cl.peer_json(p, "POST", f"/api/deploys/{d['id']}/redeploy?wait=1", {}, read_timeout=WAIT_S + 60)
                if st != 200:
                    raise OSError(o.get("error") or f"answered {st}")
                if not self.healthy(p["address"], d["port"], (d.get("balanced") or {}).get("healthUri") or "/"):
                    raise OSError(f"it doesn't answer on port {d['port']}")
                self.jobs.line(f"{p['name']} serves {d['name']}")
            except Exception as e:
                return f"rollout stopped at {p['name']}: {e or type(e).__name__}"
        return None

    @staticmethod
    def healthy(host: str, port: int, uri: str, wait: float = 90) -> bool:
        import http.client
        deadline = time.time() + wait
        while time.time() < deadline:
            try:
                c = http.client.HTTPConnection(host, port, timeout=5)
                c.request("GET", uri)
                ok = c.getresponse().status < 500
                c.close()
                if ok:
                    return True
            except (OSError, http.client.HTTPException):
                pass
            time.sleep(2)
        return False

    def refresh_balancer(self) -> None:
        """Writes the Caddy snippet for balanced deployments (this phone first, then each phone that has it)."""
        if not self.hosting:
            return
        balanced = [d for d in self.all() if d.get("balanced")]
        path = os.path.join(self.hosting.snippets, BALANCER_SNIPPET)
        if not balanced and not os.path.exists(path):
            return
        others: list[tuple[str, list]] = []
        cl = self.cluster()
        for p in (list(cl.state.peers.values()) if cl and balanced else []):
            if not p.get("address"):
                continue
            try:
                st, o = cl.peer_json(p, "GET", "/api/deploys", read_timeout=6)
            except Exception:
                continue
            if st == 200 and isinstance(o, list):
                others.append((p["address"], o))
        sites = []
        for d in balanced:
            ups = [f"127.0.0.1:{d['port']}"]
            for host, lst in others:
                hit = next((x for x in lst if isinstance(x, dict) and x.get("id") == d["id"]), None)
                u = upstream(host, int(hit.get("port") or 0)) if hit else None
                if u and u not in ups:
                    ups.append(u)
            sites.append((d["id"], d["balanced"], ups))
        text = balancer_snippet(sites)
        try:
            with open(path) as f:
                if f.read() == text:
                    return
        except OSError:
            pass
        os.makedirs(self.hosting.snippets, exist_ok=True)
        with open(path + ".tmp", "w") as f:
            f.write(text)
        os.replace(path + ".tmp", path)
        self.hosting.load()

    def auto_deploy_loop(self) -> None:
        def loop():
            while True:
                time.sleep(AUTO_DEPLOY_S)
                if self.jobs.running or not self.modules.alpine.installed:
                    continue
                for d in [x for x in self.all() if x.get("autoDeploy")]:
                    head: list[str] = []
                    try:
                        rc = self.modules.alpine.run('git ls-remote "$REPO" "refs/heads/$BRANCH" | cut -f1', lambda t: head.append(t.strip()),
                                                     env={"REPO": d["repo"], "BRANCH": d["branch"]})
                    except Exception:
                        continue
                    h = "".join(head)
                    if rc == 0 and len(h) == 40 and h != self.meta(d["id"], "commit"):
                        self.queue(d["id"])
                        break
        threading.Thread(target=loop, name="auto-deploy", daemon=True).start()

        def balancer():
            while True:
                time.sleep(60)  # phones joining, leaving or deploying change the upstreams
                try:
                    self.refresh_balancer()
                except Exception:
                    pass
        threading.Thread(target=balancer, name="balancer", daemon=True).start()

    # ---- the API ----

    def save_artifact(self, did: str, rfile, length: int) -> tuple[int, dict] | None:
        if length <= 0:
            return 400, {"error": "Send the .zip or .tar.gz as the request body"}
        if length > MAX_UPLOAD:
            return 413, {"error": f"Archives can be up to {MAX_UPLOAD >> 20} MB"}
        d = self.data_dir(did)
        os.makedirs(d, exist_ok=True)
        if shutil.disk_usage(d).free < length * 4 + (256 << 20):
            return 507, {"error": "Not enough free space on the phone"}
        part = os.path.join(d, f"artifact.{time.monotonic_ns()}.part")
        left = length
        with open(part, "wb") as f:
            while left > 0:
                chunk = rfile.read(min(left, 1 << 16))
                if not chunk:
                    break
                f.write(chunk)
                left -= len(chunk)
        if left:
            os.remove(part)
            return 400, {"error": "The upload was cut off"}
        os.replace(part, self.artifact(did))
        return None

    def create(self, body: dict) -> tuple[int, dict]:
        name = str(body.get("name") or "").strip()
        did = re.sub(r"[^a-z0-9]+", "-", name.lower()).strip("-")
        if not did:
            return 400, {"error": "give the deployment a name"}
        with self.lock:
            if self.get(did):
                return 400, {"error": f"a deployment called {did} already exists"}
            try:
                d = self.validate(body, did, name, False)
            except ValueError as e:
                return 400, {"error": str(e)}
            token = new_secret("hd_")
            d["tokenHash"] = token_hash(token)
            self.save(self.all() + [d])
        if d["source"] == "git":
            self.queue(did)
        return 200, {**self.public(d), "token": token, "webhookSecret": d["webhookSecret"]}

    def import_config(self, did: str, o: dict) -> tuple[int, dict]:
        """Re-creates deployment [did] from another phone's stored config (with its token hash and webhook secret)."""
        name = str(o.get("name") or did).strip()
        with self.lock:
            if self.get(did):
                return 409, {"error": f"a deployment called {did} already exists"}
            try:
                d = self.validate({**o, "replicated": False, "balanced": None}, did, name, True)
            except ValueError as e:
                return 400, {"error": str(e)}
            self.save(self.all() + [d])
        return 200, d

    def handle(self, method: str, seg: list[str], body: dict, query: dict, peer: bool = False) -> tuple[int, object]:
        if method == "GET" and not seg:
            return 200, self.list_json()
        if method == "POST" and not seg:
            return self.create(body)
        if len(seg) == 2 and seg[1] == "replica":
            if not peer:
                return 403, {"error": "Only other phones in the cluster can do this"}
            return self.save_replica(seg[0], body) if method == "POST" else (404, {"error": "no such endpoint"})
        d = self.get(seg[0]) if seg else None
        if d is None:
            return 404, {"error": f"no deployment {seg[0] if seg else ''}"}
        did = d["id"]
        if method == "DELETE" and len(seg) == 1:
            if not self.jobs.start(f"Deleting {d['name']}", lambda: self.undeploy(did), d["name"]):
                return 409, {"error": "another install is running"}
            return 200, {"ok": True}
        action, rest = (seg[1] if len(seg) > 1 else ""), seg[2:]
        if method == "POST" and action == "redeploy" and not rest:
            return self.start(did, query.get("wait") == ["1"])
        if method == "POST" and action == "restart" and not rest:
            from .modules import systemctl
            systemctl("restart", "--no-block", units.unit_name(self.service(did)))
            return 200, {"ok": True}
        if method == "POST" and action == "token" and not rest:
            if body.get("kind") == "webhook":
                secret = new_secret("whsec_")
                self._change(did, {"webhookSecret": secret})
                return 200, {"webhookSecret": secret, "url": f"/hooks/github/{did}"}
            token = new_secret("hd_")
            self._change(did, {"tokenHash": token_hash(token)})
            return 200, {"token": token, "url": f"/hooks/deploy/{did}"}
        if method == "POST" and action == "settings" and not rest:
            if d.get("replica"):
                return 409, {"error": "This is a copy another phone rolled out: change it on that phone"}
            merged = dict(d)
            for k in EDITABLE:
                if k in body:
                    merged[k] = body[k]
            if isinstance(body.get("env"), dict):
                merged["env"] = {k: (d["env"][k] if str(v) in ("***", "") and k in d["env"] else str(v)) for k, v in body["env"].items()}
            try:
                nxt = self.validate(merged, did, d["name"], True)
            except ValueError as e:
                return 400, {"error": str(e)}
            with self.lock:
                self.save([nxt if x["id"] == did else x for x in self.all()])
            threading.Thread(target=self.refresh_balancer, daemon=True).start()
            return 200, self.public(nxt)
        if method == "POST" and action == "pipeline" and not rest:
            try:
                steps = self.pipeline(d)
            except ValueError as e:
                return 400, {"error": str(e)}
            if not steps:
                return 409, {"error": "No pipeline: add .homedroid/pipeline.json to the project or set steps"}
            run = self.runs(did).create("manual", steps)

            def work():
                err = self.run_pipeline(d, "manual", run)
                if run.get("status") in ("queued", "running"):
                    run["status"] = "failed"
                    self.runs(did).save(run)
                return err
            if not self.jobs.start(f"Pipeline for {d['name']}", work, d["name"]):
                return 409, {"error": "another install is running"}
            return 200, {"ok": True, "run": run["id"]}
        if method == "GET" and action == "runs" and not rest:
            return 200, {"runs": self.runs(did).list()}
        if method == "GET" and action == "runs" and len(rest) == 1:
            r = self.runs(did).get(rest[0])
            return (200, r) if r else (404, {"error": "No such run"})
        if method == "GET" and action == "config" and not rest:
            # The full config holds secrets (env, a token in the repo URL): only for a phone taking it over.
            return (200, d) if peer else (403, {"error": "Only other phones in the cluster can read this"})
        return 404, {"error": "no such endpoint"}

    def _change(self, did: str, fields: dict) -> None:
        with self.lock:
            self.save([{**x, **fields} if x["id"] == did else x for x in self.all()])

    def hook_allowed(self, client: str, ok: bool) -> tuple[bool, int]:
        """Separate from the dashboard's password check: guessing at hooks must not lock the owner out."""
        n, until = self.hook_failures.get(client, (0, 0.0))
        if until > time.time():
            return False, int(until - time.time()) + 1
        if ok:
            self.hook_failures.pop(client, None)
            return True, 0
        n += 1
        wait = 0 if n < 5 else min(300, 2 ** (n - 4) * 15)
        self.hook_failures[client] = (n, time.time() + wait)
        return False, wait
