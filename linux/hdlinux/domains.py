"""Custom domains and request logs (Domains.kt, DomainsCore). Each hostname points at a module, a folder under the
web root, a local port or (later) a deployment, served by Caddy on its :8080 listener over plain HTTP: TLS ends at
the Cloudflare tunnel or Tailscale. Stored in domains.json and written to Caddyfile.d/homedroid-domains.caddy,
which the Caddyfile imports. The file also carries the access log and the Firewall page's web rules."""
from __future__ import annotations

import json
import os
import re
import secrets
import subprocess
import threading
import time
import urllib.error
import urllib.request

VERIFY_PATH = "/.well-known/homedroid-verify/"
MAX_DOMAINS, MAX_ROUTES, MAX_HEADERS = 64, 32, 32
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_HEADER = re.compile(r"-?[A-Za-z0-9!#$%&'*+.^_`|~-]{1,100}")
_SEGMENT = re.compile(r"[A-Za-z0-9._~@+-]+")
TRUSTED = ["\t# Added by Homedroid: the tunnel connects from this phone and names the visitor in X-Forwarded-For.",
           "\tservers {", "\t\ttrusted_proxies static 127.0.0.1/8 ::1", "\t\tclient_ip_headers X-Forwarded-For", "\t}"]


def host(raw) -> str | None:
    s = str(raw or "").strip().lower().removesuffix(".")
    if len(s) > 253 or "." not in s:
        return None
    labels = s.split(".")
    if not all(_LABEL.fullmatch(x) for x in labels) or labels[-1].isdigit():
        return None
    return s


def route_path(raw) -> str | None:
    s = str(raw or "").strip().rstrip("/")
    if not s.startswith("/") or len(s) > 200:
        return None
    return s if all(_SEGMENT.fullmatch(x) and x not in (".", "..") for x in s[1:].split("/")) else None


def target(o) -> dict:
    if not isinstance(o, dict):
        raise ValueError("Choose where the domain points")
    t = o.get("type")
    if t in ("deploy", "app"):
        i = str(o.get("id") or "").strip()
        if not re.fullmatch(r"[a-z0-9][a-z0-9-]{0,63}", i):
            raise ValueError(f"Choose a {'app' if t == 'app' else 'deployment'}")
        return {"type": t, "id": i}
    if t == "static":
        p = str(o.get("path") or "").strip().strip("/")
        if p and not all(_SEGMENT.fullmatch(x) and x not in (".", "..") for x in p.split("/")):
            raise ValueError('The folder must be inside the web root, like "blog"')
        return {"type": "static", "path": p}
    if t == "port":
        port = o.get("port")
        if not isinstance(port, int) or isinstance(port, bool) or not 1 <= port <= 65535 or port in (8080, 8800, 8801):
            raise ValueError("Enter the local port the service listens on (not 8080, 8800 or 8801, Homedroid's own)")
        return {"type": "port", "port": port}
    raise ValueError(f'Unknown target type "{str(t)[:20]}"')


def domain(o: dict, did: str, token: str, old: dict | None) -> dict:
    h = host(o.get("host"))
    if h is None:
        raise ValueError("Enter a domain name like blog.example.com")
    t = target(o.get("target"))
    hs = o.get("headers") or {}
    if not isinstance(hs, dict) or len(hs) > MAX_HEADERS:
        raise ValueError(f"That's more than {MAX_HEADERS} headers")
    headers = {}
    for name, value in hs.items():
        value = str(value)
        if not _HEADER.fullmatch(name):
            raise ValueError(f'"{name[:40]}" isn\'t a valid header name')
        if len(value) > 1000 or any(ord(c) < 32 or c in '\\"' or ord(c) == 127 for c in value):
            raise ValueError(f"The value of {name} can't contain quotes, backslashes or line breaks")
        headers[name] = value
    rs = o.get("routes") or []
    if not isinstance(rs, list) or len(rs) > MAX_ROUTES:
        raise ValueError(f"That's more than {MAX_ROUTES} path routes")
    routes, seen = [], set()
    for i, r in enumerate(rs, 1):
        if not isinstance(r, dict):
            raise ValueError(f"Route {i} is not an object")
        p = route_path(r.get("path"))
        if p is None:
            raise ValueError(f"Route {i}: the path must look like /api")
        if p in seen:
            raise ValueError(f"The path {p} is listed twice")
        seen.add(p)
        try:
            rt = target(r.get("target"))
        except ValueError as e:
            raise ValueError(f"Route {p}: {e}")
        routes.append({"path": p, "target": rt, "strip": bool(r.get("strip"))})
    same = old is not None and old.get("host") == h
    return {"id": did, "host": h, "target": t, "headers": headers, "routes": routes, "token": token,
            "verified": bool(same and old.get("verified")), "verifiedAt": old.get("verifiedAt", 0) if same else 0,
            "verifyError": old.get("verifyError") if same else None}


def quote(s: str) -> str:
    return '"' + s.replace('"', "") + '"'


def _upstream(u: tuple, indent: str) -> str:
    kind, val = u
    if kind == "proxy":
        return f"{indent}reverse_proxy 127.0.0.1:{val}\n"
    if kind == "static":
        return f"{indent}root * {quote(val)}\n{indent}file_server\n"
    return f"{indent}respond {quote(val)} 502\n"


def caddy_config(sites: list[dict], firewall: str | None, log_file: str | None, port: int = 8080) -> str:
    out = "# Managed by Homedroid; changes here are overwritten. Edit domains in the dashboard.\n\n"
    if log_file is None:
        out += "(homedroid-log) {\n\tlog {\n\t\toutput discard\n\t}\n}\n\n"
    else:
        out += (f"(homedroid-log) {{\n\tlog {{\n\t\toutput file {quote(log_file)} {{\n"
                "\t\t\troll_size 5MiB\n\t\t\troll_keep 3\n\t\t}\n\t\tformat json\n\t}\n}\n\n")
    if firewall:
        out += "(homedroid-firewall) {\n" + firewall + "}\n\n"
    out += "(homedroid-site) {\n\timport homedroid-log\n"
    if firewall:
        out += "\troute {\n\t\timport homedroid-firewall\n\t}\n"
    out += "}\n"
    for s in sorted(sites, key=lambda x: x["host"]):
        out += f"\nhttp://{s['host']}:{port} {{\n\timport homedroid-log\n\troute {{\n"
        out += f"\t\thandle {VERIFY_PATH}{s['token']} {{\n\t\t\trespond {quote(s['token'])} 200\n\t\t}}\n"
        if firewall:
            out += "\t\timport homedroid-firewall\n"
        if s["headers"]:
            out += "\t\theader {\n\t\t\tdefer\n"
            for k, v in s["headers"].items():
                out += f"\t\t\t{k}" + ("" if k.startswith("-") else f" {quote(v)}") + "\n"
            out += "\t\t}\n"
        for i, (path, strip, u) in enumerate(sorted(s["routes"], key=lambda r: -len(r[0]))):
            out += f"\t\t@route{i} path {path} {path}/*\n\t\thandle @route{i} {{\n"
            if strip:
                out += f"\t\t\turi strip_prefix {path}\n"
            out += _upstream(u, "\t\t\t") + "\t\t}\n"
        out += "\t\thandle {\n" + _upstream(s["target"], "\t\t\t") + "\t\t}\n\t}\n}\n"
    return out


def _code(line: str) -> str:
    quoted = False
    for i, c in enumerate(line):
        if c == '"' and (i == 0 or line[i - 1] != "\\"):
            quoted = not quoted
        if c == "#" and not quoted and (i == 0 or line[i - 1].isspace()):
            return line[:i]
    return line


def _block_end(lines: list[str], start: int) -> int:
    depth, opened = 0, False
    for j in range(start, len(lines)):
        quoted = False
        for c in _code(lines[j]):
            if c == '"':
                quoted = not quoted
            if quoted:
                continue
            if c == "{":
                depth += 1
                opened = True
            elif c == "}":
                depth -= 1
        if opened and depth <= 0:
            return j
    return -1


def ensure_caddyfile(text: str, snippets: str) -> str:
    """The user's Caddyfile made to use the managed file, touching as little as possible (DomainsCore.ensureCaddyfile)."""
    imp = f"import {snippets}/*.caddy"
    lines = text.split("\n")
    i = 0
    while i < len(lines) and (not lines[i].strip() or lines[i].strip().startswith("#")):
        i += 1
    if i < len(lines) and _code(lines[i]).strip() == "{":
        end = _block_end(lines, i)
        if end < 0:
            return text
        if not any(_code(x).strip().startswith("servers") or "trusted_proxies" in _code(x) for x in lines[i + 1:end]):
            lines[end:end] = TRUSTED
            end += len(TRUSTED)
    else:
        lines[i:i] = ["{"] + TRUSTED + ["}", ""]
        end = i + len(TRUSTED) + 1
    if not any(re.fullmatch(r"import\s+\S*Caddyfile\.d/\*\.caddy", _code(x).strip()) and not x.startswith("\t") for x in lines):
        lines[end + 1:end + 1] = ["", "# Sites managed by Homedroid (Domains in the dashboard).", imp]
    o = next((k for k, x in enumerate(lines) if re.fullmatch(r"(http://)?:8080\s*\{", _code(x).strip())), -1)
    if o >= 0:
        e = _block_end(lines, o)
        if e > o:
            block = [_code(x).strip() for x in lines[o + 1:e]]
            if not any("homedroid-site" in x or x == "log" or x.startswith(("log ", "log{")) for x in block):
                lines.insert(o + 1, "\timport homedroid-site")
    return "\n".join(lines)


def parse_log(line: str) -> dict | None:
    try:
        o = json.loads(line)
    except ValueError:
        return None
    req = o.get("request") if isinstance(o, dict) else None
    if not isinstance(req, dict) or "status" not in o:
        return None
    return {"time": int(float(o.get("ts", 0)) * 1000), "host": str(req.get("host", "")).split(":")[0], "method": req.get("method", ""),
            "uri": req.get("uri", ""), "status": int(o.get("status") or 0), "duration": round(float(o.get("duration", 0)) * 1000, 3),
            "size": int(o.get("size") or 0), "remote": req.get("client_ip") or req.get("remote_ip") or ""}


def filter_logs(lines: list[str], host_: str | None, status: str | None, limit: int) -> list[dict]:
    cls = (status or "").strip().lower().removesuffix("xx") or None
    out = []
    for line in reversed(lines):
        if len(out) >= limit:
            break
        e = parse_log(line)
        if e is None:
            continue
        if host_ and host_.strip() and e["host"].lower() != host_.strip().lower():
            continue
        if cls and not str(e["status"]).startswith(cls):
            continue
        out.append(e)
    return out


class Domains:
    def __init__(self, layout, hosting, modules, firewall_rules, caddy_rules, deploy_port=lambda did: None):
        self.layout, self.hosting, self.modules, self.deploy_port = layout, hosting, modules, deploy_port
        self.firewall_rules, self.caddy_rules = firewall_rules, caddy_rules
        self.file = os.path.join(layout.state, "domains.json")
        self.managed = os.path.join(hosting.snippets, "homedroid-domains.caddy")
        self.access_log = os.path.join(layout.state, "logs", "caddy-access.log")
        self.lock = threading.RLock()
        self.error = None

    def load(self) -> list[dict]:
        try:
            with open(self.file) as f:
                return [d for d in json.load(f).get("domains", []) if isinstance(d, dict)]
        except (OSError, ValueError, AttributeError):
            return []

    def save(self, items: list[dict]) -> None:
        tmp = self.file + ".new"
        with open(tmp, "w") as f:
            json.dump({"domains": items}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.file)

    def _resolve(self, t: dict) -> tuple:
        from . import appauth
        kind = t.get("type")
        if kind in ("app", "port"):
            for a in self.modules.installed():
                if (kind == "app" and a.id == t.get("id")) or (kind == "port" and a.port == t.get("port")):
                    d = self.modules.auth_config_dir(a)
                    if d and appauth.status(d):
                        return ("missing", f"{a.name} login is not set up yet")
        if kind == "app":
            a = self.modules.app(t.get("id"))
            return ("proxy", a.port) if a else ("missing", "Unknown app")
        if kind == "port":
            return ("proxy", t["port"])
        if kind == "static":
            from . import hosting as h
            return ("static", os.path.join(h.WWW, t.get("path", "")).rstrip("/"))
        if kind == "deploy":
            port = self.deploy_port(t.get("id"))
            return ("proxy", port) if port else ("missing", f"The deployment {t.get('id')} no longer exists")
        return ("missing", "No target")

    def apply(self) -> str | None:
        """Writes the managed file and has Caddy load it; on refusal both files are put back and the error returned."""
        with self.lock:
            if not os.path.exists(self.hosting.caddyfile):
                return None  # web hosting has never been on: nothing to write into yet
            sites = [{"host": d["host"], "token": d["token"], "headers": d.get("headers") or {},
                      "routes": [(r["path"], bool(r.get("strip")), self._resolve(r["target"])) for r in d.get("routes") or []],
                      "target": self._resolve(d["target"])} for d in self.load()]
            fw = self.caddy_rules(self.firewall_rules())
            config = caddy_config(sites, fw if fw and not fw.startswith("#") else None, self.access_log)
            with open(self.hosting.caddyfile) as f:
                old_caddyfile = f.read()
            try:
                with open(self.managed) as f:
                    old_config = f.read()
            except OSError:
                old_config = None
            caddyfile = ensure_caddyfile(old_caddyfile, self.hosting.snippets)
            if config == old_config and caddyfile == old_caddyfile:
                return None
            os.makedirs(os.path.dirname(self.managed), exist_ok=True)
            os.makedirs(os.path.dirname(self.access_log), exist_ok=True)
            for path, text in ((self.managed, config), (self.hosting.caddyfile, caddyfile)):
                with open(path + ".new", "w") as f:
                    f.write(text)
                os.replace(path + ".new", path)
            err = self.hosting.load()
            if err:
                if old_config is None:
                    os.remove(self.managed)
                else:
                    with open(self.managed, "w") as f:
                        f.write(old_config)
                with open(self.hosting.caddyfile, "w") as f:
                    f.write(old_caddyfile)
            self.error = err
            return err

    def handle(self, method: str, seg: list[str], body: dict, query: dict) -> tuple[int, object]:
        if method == "GET" and not seg:
            return 200, {"domains": self.load(), "error": self.error, "config": self.managed}
        if method == "GET" and seg == ["logs"]:
            def q(k):
                return (query.get(k) or [None])[0]
            try:
                limit = max(1, min(int(q("limit") or 100), 1000))
            except ValueError:
                limit = 100
            return 200, {"entries": filter_logs(self._tail(), q("host"), q("status"), limit)}
        if method == "POST" and not seg:
            if not os.path.exists(self.hosting.caddyfile):
                return 409, {"error": "Turn on Web hosting in Modules first"}
            with self.lock:
                items, previous = self.load(), self.load()
                old = next((d for d in items if d.get("id") == body.get("id")), None) if body.get("id") else None
                did = old["id"] if old else secrets.token_hex(6)
                try:
                    d = domain(body, did, old["token"] if old else secrets.token_hex(16), old)
                except ValueError as e:
                    return 400, {"error": str(e)}
                if any(x.get("host") == d["host"] and x.get("id") != did for x in items):
                    return 409, {"error": f"{d['host']} is already set up"}
                if old is not None:
                    items[items.index(old)] = d
                elif len(items) >= MAX_DOMAINS:
                    return 409, {"error": "That's the most domains this phone holds"}
                else:
                    items.append(d)
                self.save(items)
                err = self.apply()
                if err:
                    self.save(previous)
                    self.apply()
                    return 409, {"error": f"Caddy rejected the config: {err}"}
                return 200, d
        if (method == "DELETE" and len(seg) == 1) or (method == "POST" and len(seg) == 2 and seg[1] == "delete"):
            with self.lock:
                items = self.load()
                keep = [x for x in items if x.get("id") != seg[0]]
                if len(keep) == len(items):
                    return 404, {"error": "No such domain"}
                self.save(keep)
                err = self.apply()
                return (409, {"error": f"Caddy rejected the config: {err}"}) if err else (200, {"ok": True})
        if method == "POST" and len(seg) == 2 and seg[1] == "verify":
            return self.verify(seg[0])
        return 404, {"error": "No such domains endpoint"}

    def verify(self, did: str) -> tuple[int, dict]:
        d = next((x for x in self.load() if x.get("id") == did), None)
        if d is None:
            return 404, {"error": "No such domain"}
        error = "No answer"
        for scheme in ("https", "http"):
            url = f"{scheme}://{d['host']}{VERIFY_PATH}{d['token']}"
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "Homedroid"})
                with urllib.request.urlopen(req, timeout=8) as r:
                    text = r.read(256).decode("utf-8", "replace").strip()
                    if text == d["token"]:
                        error = ""
                        break
                    error = f"{scheme}://{d['host']} answered, but not with this phone's token"
            except urllib.error.HTTPError as e:
                error = f"{scheme}://{d['host']} answered {e.code}"
            except (OSError, ValueError) as e:
                error = f"{scheme}://{d['host']}: {e}"
        with self.lock:
            items = self.load()
            cur = next((x for x in items if x.get("id") == did), None)
            if cur is None:
                return 404, {"error": "No such domain"}
            if not error:
                cur.update({"verified": True, "verifiedAt": int(time.time() * 1000), "verifyError": None})
            else:
                cur.update({"verified": False, "verifyError": error})
            self.save(items)
            return 200, cur

    def _tail(self, size: int = 2 << 20) -> list[str]:
        try:
            with open(self.access_log, "rb") as f:
                f.seek(0, 2)
                n = f.tell()
                start = max(0, n - size)
                f.seek(start)
                lines = f.read().decode("utf-8", "replace").split("\n")
        except OSError:
            return []
        return [x for x in (lines[1:] if start else lines) if x.strip()]
