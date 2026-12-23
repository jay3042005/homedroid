"""The dashboard and its /api, served the way Dashboard.kt serves them, for the routes Linux supports.

The page is the app's own dashboard.html, unchanged apart from showing the OS name. Routes the Linux
version doesn't have yet answer 404 with a JSON error, which the page shows as a message.
"""

import gzip
import hmac
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlsplit, parse_qs
from .moves import Moves, library_confirmed, LIBRARY_FIELD, LIBRARY_REFUSED
from . import viewer

from . import VERSION, alpine, appauth, device, diagnostics, units
from .features import Root
from .backups import Backups
from .batteryguard import BatteryGuard
from .databases import Databases
from .ddns import Ddns
from .ai import Ai
from .routines import Routines
from .mail import Mail
from .macropads import DesktopLink, MacroPads
from . import minecraft as mc
from .mcp import Mcp
from .deploys import Deploys, github_signature_valid, push_branch, token_matches
from . import directshare
from .directshare import DirectShare
from .files import FileBrowser
from .domains import Domains
from .hosting import Hosting, caddy_rules
from .network import NetworkTools
from .firewall import Firewall
from .modules import CORE, SIMPLE_CORE, Modules
from .portforward import PortForwards
from .terminal import Ssh, Terminals, WebSocket, accept_key, valid_key
from .wol import WakeOnLan

COOKIE = "homedroid_session"
SESSION_S = 30 * 86400
SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; img-src 'self' blob:; style-src 'self' 'unsafe-inline'; "
                               "script-src 'self' 'unsafe-inline'; object-src 'none'; frame-src http: https:; "
                               "base-uri 'none'; frame-ancestors 'none'; form-action 'self'",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
VENDOR = {"xterm.js", "xterm.css", "addon-fit.js", "JetBrainsMono-Regular.woff2"}
# Menus a browser can open directly (DirectLinksCore): same page, same login.
PAGE_PATHS = re.compile(r"^/(overview|modules|apps|services|logs|settings|root|files|ai|deploys|network|cluster|wol|backups|"
                        r"port-forwarding|ssh|databases|documents|domains|ddns|firewall|battery|mail)/?$")
MAX_BODY = 1 << 20


class Auth:
    """Sessions and a growing wait after wrong passwords (AuthSecurity, simplified)."""

    def __init__(self, password_file: str):
        self.password_file = password_file
        self.sessions: dict[str, float] = {}
        self.viewer_sessions: dict[str, float] = {}
        self.failures: dict[str, tuple[int, float]] = {}
        self.lock = threading.Lock()

    def password(self) -> str:
        with open(self.password_file, encoding="utf-8") as f:
            return f.read().strip()

    def check(self, client: str, given: str, matches=None) -> tuple[bool, int]:
        """Checks [given] against the dashboard password (or [matches]), under the same attempt limits."""
        with self.lock:
            n, until = self.failures.get(client, (0, 0.0))
            if until > time.time():
                return False, int(until - time.time()) + 1
            pw = self.password()
            if (matches(given) if matches else bool(pw) and hmac.compare_digest(given.encode(), pw.encode())):
                self.failures.pop(client, None)
                return True, 0
            n += 1
            wait = 0 if n < 5 else min(300, 2 ** (n - 4) * 15)
            self.failures[client] = (n, time.time() + wait)
            return False, wait

    def new_session(self, viewer: bool = False) -> str:
        token = secrets.token_urlsafe(32)
        with self.lock:
            (self.viewer_sessions if viewer else self.sessions)[token] = time.time() + SESSION_S
        return token

    def _valid(self, table: dict, token: str | None) -> bool:
        if not token:
            return False
        with self.lock:
            exp = table.get(token)
            if exp is None:
                return False
            if exp < time.time():
                del table[token]
                return False
            return True

    def valid(self, token: str | None) -> bool:
        return self._valid(self.sessions, token)

    def viewer(self, token: str | None) -> bool:
        return self._valid(self.viewer_sessions, token)

    def revoke_viewers(self) -> None:
        with self.lock:
            self.viewer_sessions.clear()

    def revoke_all(self) -> str:
        """Signs every session out (after a password change) and returns a new one for the browser that changed it."""
        with self.lock:
            self.sessions.clear()
            self.viewer_sessions.clear()
        return self.new_session()

    def logout(self, token: str | None) -> None:
        with self.lock:
            self.sessions.pop(token or "", None)
            self.viewer_sessions.pop(token or "", None)


class App:
    def __init__(self, layout, config, modules: Modules, root: Root, jobs):
        self.layout = layout
        self.config = config
        self.modules = modules
        self.root = root
        self.jobs = jobs
        self.auth = Auth(layout.password_file)
        self.metrics = device.Metrics()
        self.files = FileBrowser(modules, cluster=lambda: self.cluster)
        self.wol = WakeOnLan(os.path.join(layout.state, "wol.json"))
        self.backups = Backups(modules, os.path.join(layout.state, "backups.json"))
        self.firewall = Firewall(os.path.join(layout.state, "firewall.json"))
        self.direct_share = DirectShare()
        self.ddns = Ddns(os.path.join(layout.state, "ddns.json"), jobs.line)
        self.battery_guard = BatteryGuard(config, device.battery, jobs.line)
        modules.core_hooks["battery"] = self.battery_guard.set_enabled
        self.databases = Databases(layout, modules, lambda: self.files)
        self.network = NetworkTools(config, modules.alpine, jobs, self.metrics)
        modules.extra_core.append(self.network.module)
        modules.core_switches["network"] = lambda on, body: self.network.enable(on)
        self.deploys = Deploys(layout, modules, jobs, config)
        self.mail = Mail(modules, jobs)
        self.paper = mc.Paper()
        self.desktop = DesktopLink(layout.state)
        self.macropads = MacroPads(layout.state, self.desktop)
        self.ai = Ai(layout, modules, jobs, config)
        modules.extra_specs.append(self.ai.specs)
        modules.extra_core.append(self.ai.module)
        modules.core_switches["ai"] = self.ai.switch
        self.routines = Routines(layout, modules, self.ai)
        self.port = 8800
        self.mcp = Mcp(self, VERSION)
        modules.extra_specs.append(self.deploys.specs)
        self.hosting = Hosting(layout, config)
        self.domains = Domains(layout, self.hosting, modules, lambda: self.firewall.rules, caddy_rules,
                               lambda did: (self.deploys.get(did) or {}).get("port"))
        self.hosting.after_files = self.domains.apply
        self.deploys.hosting = self.hosting
        self.deploys.cluster = lambda: self.cluster
        modules.extra_core.append(self.hosting.modules)
        modules.extra_specs.append(self.hosting.specs)

        def switch(fn):
            def run(on, body):
                err = fn(on, body)
                if err is None:
                    threading.Thread(target=modules.reconcile, daemon=True).start()
                return err
            return run
        modules.core_switches["web"] = switch(self.hosting.set_web)
        modules.core_switches["tunnel"] = switch(self.hosting.set_tunnel)

        self.firewall.on_change = self.domains.apply
        self.ssh = Ssh(layout, config)
        self.terminals = Terminals(layout, config, self.ssh)
        self.forwards = PortForwards(os.path.join(layout.state, "port-forwards.json"),
                                     lambda: {a.port for a in modules.catalog if a.port} | {80, 53, 22, 443},
                                     firewall_ok=lambda addr: self.firewall.allows("web", addr))
        node = config.get("nodeId")
        if not node:
            node = secrets.token_hex(8)
            config.set("nodeId", node)
        self.node_id = node
        self.moves = Moves(self)
        from .tailscale import Tailscale
        self.tailscale = Tailscale(self)
        modules.tailscale = self.tailscale
        self.cluster = None
        try:
            from .cluster import Cluster
            self.cluster = Cluster(self, os.path.join(layout.state, "cluster"))
        except ImportError:
            pass  # python-pyopenssl (and python-cryptography) not installed: no cluster
        with open(layout.asset("dashboard.html"), "rb") as f:
            self.page = f.read()
        self.page_gz = gzip.compress(self.page)
        self.etag = f'"{VERSION}-{len(self.page)}-{int(os.path.getmtime(layout.asset("dashboard.html")))}"'

    def status(self) -> dict:
        return device.status(self.metrics, self.layout.state, VERSION, self.node_id, socket.gethostname())

    def settings(self) -> dict:
        return {"autostart": autostart(), "cameraEnabled": False, "wolEnabled": self.config.get("wolEnabled", False), "irEnabled": False,
                "dashboardPort": self.config.get("port", 8800), "sshPort": ssh_port(), "webPort": 8080,
                "appsDns": self.config.get("appsDns", ""), "memoryOnlyLogs": False,
                "viewerPasswordSet": bool(self.config.get("viewerPasswordHash")), "platform": "linux"}

    def save_settings(self, body: dict, auth_ok) -> tuple[int, dict, str | None]:
        """POST /api/settings. Returns (status, answer, new session token when the password changed)."""
        password = body.get("password") or ""
        if not isinstance(password, str):
            return 400, {"error": "Invalid password"}, None
        if password:
            ok, wait = auth_ok(str(body.get("currentPassword") or ""))
            if not ok:
                return (429 if wait else 403), {"error": f"Too many password attempts. Try again in {wait} seconds." if wait
                                                else "The current password is wrong"}, None
            if not 12 <= len(password) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in password):
                return 400, {"error": "Use 12–128 characters without control characters"}, None
            if viewer.verify_password(password, self.config.get("viewerPasswordHash", "")):
                return 400, {"error": "The dashboard password must differ from the viewer password"}, None
        if "autostart" in body and not isinstance(body["autostart"], bool):
            return 400, {"error": "Invalid startup preference"}, None
        dns = None
        if "appsDns" in body:
            dns = alpine.parse_dns(str(body.get("appsDns") or ""))
            if dns is None:
                return 400, {"error": "Enter up to three IP addresses, like 1.1.1.1, 9.9.9.9"}, None
        if "sshPort" in body and body["sshPort"] not in (None, 0, ssh_port()):
            return 400, {"error": "SSH is the system's OpenSSH here: change Port in /etc/ssh/sshd_config and restart sshd"}, None
        if body.get("memoryOnlyLogs"):
            return 400, {"error": "Logs go to the systemd journal here; set Storage=volatile in journald.conf to keep them in memory"}, None
        if "autostart" in body and body["autostart"] != autostart():
            r = subprocess.run(["systemctl", "enable" if body["autostart"] else "disable", "homedroid.service"],
                               capture_output=True, text=True)
            if r.returncode:
                return 500, {"error": (r.stderr.strip() or "systemctl failed")[:300]}, None
        if dns is not None:
            self.config.set("appsDns", ", ".join(dns))
            threading.Thread(target=self.modules.alpine.refresh, name="dns", daemon=True).start()
        token = None
        if password:
            write_secret(self.layout.password_file, password + "\n")
            token = self.auth.revoke_all()
        return 200, {"ok": True}, token

    def diagnostics(self) -> str:
        st = self.status()
        installed = self.modules.installed()
        mods = {m["id"]: m for m in self.modules.modules_json()["apps"]} if installed else {}
        services = []
        for svc in self.modules.services_json():
            name = units.UNIT_PREFIX + svc["name"] + ".service"
            services.append({**svc, "log": journal(name, diagnostics.MAX_SERVICE_LINES + 1)})
        job = self.jobs.json()
        return diagnostics.format_report({
            "generatedAt": diagnostics.stamp("%Y-%m-%dT%H:%M:%SZ"), "version": VERSION, "model": st.get("model", ""),
            "os": device.os_name("/"), "kernel": device.kernel(), "arch": os.uname().machine,
            "ramFreeMb": st["ramFreeMb"], "ramTotalMb": st["ramTotalMb"], "storageFreeMb": st["storageFreeMb"],
            "storageTotalMb": st["storageTotalMb"], "uptimeS": st.get("uptime", 0),
            "battery": {"percent": st.get("battery"), "charging": st.get("charging"), "tempC": st.get("batteryTemp")},
            "modules": [{"id": a.id, "state": mods.get(a.id, {}).get("state", "?"),
                         "update": (mods.get(a.id, {}).get("update") or {}).get("status")} for a in installed],
            "job": job if job.get("title") else None, "services": services,
            "daemonLog": journal("homedroid.service", diagnostics.MAX_SERVICE_LINES + 1)})


def journal(unit: str, n: int) -> list[str]:
    try:
        p = subprocess.run(["journalctl", "-u", unit, "-n", str(n), "--no-pager", "-o", "short-iso"],
                           capture_output=True, text=True, errors="replace", timeout=15)
    except (OSError, subprocess.SubprocessError):
        return []
    return [x for x in p.stdout.splitlines() if not x.startswith("-- ")]


def autostart() -> bool:
    try:
        return subprocess.run(["systemctl", "is-enabled", "homedroid.service"], capture_output=True, text=True,
                              timeout=10).stdout.strip() == "enabled"
    except (OSError, subprocess.SubprocessError):
        return False


def ssh_port(path: str = "/etc/ssh/sshd_config") -> int:
    """The first Port line of sshd's config (drop-ins first, as sshd reads them), else 22."""
    files = []
    d = path + ".d"
    if os.path.isdir(d):
        files += sorted(os.path.join(d, f) for f in os.listdir(d) if f.endswith(".conf"))
    for f in files + [path]:
        try:
            with open(f, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    m = re.match(r"\s*Port\s+(\d+)\s*$", line, re.I)
                    if m:
                        return int(m.group(1))
        except OSError:
            continue
    return 22


def write_secret(path: str, text: str) -> None:
    tmp = path + ".new"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(text)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _json(o) -> bytes:
    return json.dumps(o, separators=(",", ":")).encode()


class Handler(BaseHTTPRequestHandler):
    server_version = "homedroidd"
    protocol_version = "HTTP/1.1"
    app: App  # set on the class by serve()

    def log_message(self, fmt, *args):  # quiet: the journal gets only errors
        pass

    # ---- plumbing ---------------------------------------------------------------------------------

    def send(self, status: int, body: bytes, ctype: str, headers: dict | None = None) -> None:
        vp = getattr(self, "viewer_path", None)
        if vp and status == 200:
            body = viewer.redact(vp, body) if ctype.startswith("application/json") else None
            if body is None:
                status, body, ctype = 502, _json({"error": "Could not prepare a view-only answer"}), "application/json; charset=utf-8"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def json(self, o, status: int = 200, headers: dict | None = None) -> None:
        self.send(status, _json(o), "application/json; charset=utf-8", {"Cache-Control": "no-store", **(headers or {})})

    def error(self, status: int, message: str) -> None:
        self.json({"error": message}, status)

    def ok(self) -> None:
        self.json({"ok": True})

    def body_json(self) -> dict:
        raw = self.body
        if not raw:
            return {}
        o = json.loads(raw)
        if not isinstance(o, dict):
            raise ValueError("Expected a JSON object")
        return o

    def cookie(self) -> str | None:
        for part in (self.headers.get("Cookie") or "").split(";"):
            k, _, v = part.strip().partition("=")
            if k == COOKIE:
                return v
        return None

    def bearer(self) -> str | None:
        h = self.headers.get("Authorization") or ""
        return h[7:].strip() if h.lower().startswith("bearer ") else None

    def browser_allowed(self) -> bool:
        """AuthSecurity.browserAllowed: same-origin only; writes need the page's own header."""
        if self.headers.get("Sec-Fetch-Site") == "cross-site":
            return False
        origin = self.headers.get("Origin")
        if origin:
            u = urlsplit(origin)
            if u.scheme not in ("http", "https") or u.netloc.lower() != (self.headers.get("Host") or "").lower():
                return False
        return self.command in ("GET", "HEAD") or self.headers.get("X-Homedroid-Request") == "1" or self.bearer() is not None

    # ---- verbs ------------------------------------------------------------------------------------

    def do_GET(self):
        self.route()

    def do_HEAD(self):
        self.route()

    def do_POST(self):
        self.route()

    def do_PUT(self):
        self.route()

    def do_DELETE(self):
        self.route()

    def route(self):
        try:
            self._route()
        except BrokenPipeError:
            pass
        except Exception as e:  # never leave the browser hanging
            try:
                self.error(500, str(e) or type(e).__name__)
            except Exception:
                pass

    def _route(self):
        app = self.app
        self.viewer_path = None  # set per request: one connection can carry several
        url = urlsplit(self.path)
        path, query = url.path, parse_qs(url.query)
        # Read the whole body first: an answer sent before it would leave it to be parsed as the next request.
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        # A file upload streams its body to disk itself (files.py); everything else is read here.
        streamed = (self.command == "PUT" and (path.startswith("/api/files/")
                                               or re.fullmatch(r"/api/nodes/[^/]+/files/.*", path) is not None)) or (
            self.command == "POST" and (re.fullmatch(r"/api/deploys/[^/]+/upload", path) is not None
                                        or path == "/api/modules/minecraft/plugin/upload"
                                        or re.fullmatch(r"/api/nodes/[^/]+/(deploys/[^/]+/upload|modules/minecraft/plugin/upload)", path) is not None
                                        or re.fullmatch(r"/hooks/deploy/[^/]+/artifact", path) is not None))
        if not streamed and (n < 0 or n > MAX_BODY):
            self.close_connection = True
            return self.error(413, "Request body is too large")
        self.body = b"" if streamed else (self.rfile.read(n) if n else b"")
        if streamed:
            self.close_connection = True  # an unread upload body must never be parsed as the next request
        if not app.firewall.allows("dashboard", self.client_address[0]):
            self.close_connection = True
            return self.error(403, "This address is blocked by the dashboard firewall")
        if path.startswith("/hooks/"):
            return self.hook(path, query)
        if path.startswith("/desktop/v1/"):
            return app.desktop.handle(self, path, self.body)
        if path in ("/mcp", "/mcp/sse", "/mcp/messages"):
            return app.mcp.http(self, path, query)
        if path == "/api/direct-share" or path.startswith("/api/direct-share/"):
            return self.direct_share(path.removeprefix("/api/direct-share/"))
        if self.command == "GET" and path in ("/share", "/share/", "/share/app.js"):
            name, ctype = (("direct-share.js", "text/javascript; charset=utf-8") if path.endswith(".js")
                           else ("direct-share.html", "text/html; charset=utf-8"))
            try:
                with open(app.layout.asset(name), "rb") as f:
                    return self.send(200, f.read(), ctype, directshare.PAGE_HEADERS)
            except OSError:
                return self.error(404, "not found")
        if self.command in ("GET", "HEAD") and (path in ("/", "/index.html") or PAGE_PATHS.match(path)):
            return self.page()
        if self.command == "GET" and path == "/favicon.svg":
            return self.asset("favicon.svg", "image/svg+xml")
        if self.command == "GET" and path.startswith("/vendor/"):
            name = path.removeprefix("/vendor/")
            if name not in VENDOR:
                return self.error(404, "not found")
            ctype = "font/woff2" if name.endswith(".woff2") else "text/css" if name.endswith(".css") else "text/javascript"
            return self.asset(os.path.join("vendor", name), ctype, "max-age=2592000, immutable")
        for d in ("guides", "module-icons"):
            if self.command == "GET" and path.startswith(f"/{d}/"):
                name = path.removeprefix(f"/{d}/")
                if not re.fullmatch(r"[a-z0-9-]+\.png", name):
                    return self.error(404, "not found")
                return self.asset(os.path.join(d, name), "image/png")
        if not path.startswith("/api/"):
            return self.error(404, "not found")
        if getattr(self, "peer", None):  # another phone in the cluster, checked by its certificate
            return self.api(path.removeprefix("/api/").split("/"), query)
        if not self.browser_allowed():
            return self.error(403, "Use the dashboard from its own address")
        client = self.client_address[0]
        if path == "/api/login" and self.command == "POST":
            given = str(self.body_json().get("password", ""))
            role = [viewer.ADMIN]

            def matches(pw):
                admin = app.auth.password()
                if admin and hmac.compare_digest(pw.encode(), admin.encode()):
                    return True
                if viewer.verify_password(pw, app.config.get("viewerPasswordHash", "")):
                    role[0] = viewer.VIEWER
                    return True
                return False
            ok, wait = app.auth.check(client, given, matches)
            if not ok:
                if wait:
                    return self.json({"error": f"Too many password attempts. Try again in {wait} seconds.", "retryAfter": wait},
                                     429, {"Retry-After": str(wait)})
                return self.error(401, "Incorrect password")
            token = app.auth.new_session(viewer=role[0] == viewer.VIEWER)
            secure = "; Secure" if (self.headers.get("Origin") or "").startswith("https://") else ""
            return self.json({"ok": True, "role": role[0], "platform": "linux"},
                             headers={"Set-Cookie": f"{COOKIE}={token}; Max-Age={SESSION_S}; Path=/; HttpOnly; SameSite=Strict{secure}"})
        if not app.auth.valid(self.cookie()) and app.auth.viewer(self.cookie()):
            # A read-only login: only the listed GETs, with secrets cut from the answers (see viewer.py).
            if not viewer.allowed(self.command, path, query):
                return self.error(403, "This login is view-only")
            seg = path.removeprefix("/api/").split("/")
            if seg == ["session"]:
                return self.json({"role": viewer.VIEWER, "platform": "linux"})
            self.viewer_path = path
            return self.api(seg, query)
        if not app.auth.valid(self.cookie()):
            b = self.bearer()
            ok, wait = app.auth.check(client, b) if b else (False, 0)
            if not ok:
                return self.error(429 if wait else 401, "Too many password attempts" if wait else "log in first")
        seg = path.removeprefix("/api/").split("/")
        return self.api(seg, query)

    def page(self):
        app = self.app
        headers = {**SECURITY_HEADERS, "ETag": app.etag, "Cache-Control": "no-cache", "Vary": "Accept-Encoding"}
        if self.headers.get("If-None-Match") == app.etag:
            return self.send(304, b"", "text/html; charset=utf-8", headers)
        if "gzip" in (self.headers.get("Accept-Encoding") or ""):
            return self.send(200, app.page_gz, "text/html; charset=utf-8", {**headers, "Content-Encoding": "gzip"})
        return self.send(200, app.page, "text/html; charset=utf-8", headers)

    def asset(self, rel: str, ctype: str, cache: str = "max-age=86400"):
        try:
            with open(self.app.layout.asset(rel), "rb") as f:
                data = f.read()
        except OSError:
            return self.error(404, "not found")
        return self.send(200, data, ctype, {"Cache-Control": cache})

    # ---- the API ----------------------------------------------------------------------------------

    def api(self, seg: list[str], query: dict):
        app, m, method = self.app, self.app.modules, self.command
        if method == "POST" and seg == ["logout"]:
            app.auth.logout(self.cookie())
            return self.json({"ok": True}, headers={"Set-Cookie": f"{COOKIE}=; Max-Age=0; Path=/; HttpOnly; SameSite=Strict"})
        if method == "POST" and seg == ["settings", "viewer-password"]:
            try:
                body = self.body_json()
            except ValueError as e:
                return self.error(400, str(e))
            ok, wait = app.auth.check(self.client_address[0], str(body.get("currentPassword") or ""))
            if not ok:
                return self.error(429 if wait else 403, f"Too many password attempts. Try again in {wait} seconds." if wait
                                  else "The current password is wrong")
            if body.get("clear"):
                app.config.set("viewerPasswordHash", "")
            else:
                pw = body.get("password")
                err = viewer.password_error(pw, app.auth.password()) if isinstance(pw, str) else "Enter a password"
                if err:
                    return self.error(400, err)
                app.config.set("viewerPasswordHash", viewer.hash_password(pw))
            app.auth.revoke_viewers()
            return self.ok()
        if method == "GET" and seg == ["session"]:
            return self.json({"role": "admin", "platform": "linux"})
        if method == "GET" and seg == ["status"]:
            return self.json(app.status())
        if method == "GET" and seg == ["overview"]:
            return self.json({"status": app.status(), "modules": m.modules_json(), "deploys": app.deploys.list_json(),
                              "services": m.services_json()})
        if method == "GET" and seg == ["modules"]:
            if query.get("check") == ["1"]:
                m.updates.maybe_check()
            return self.json(m.modules_json())
        if method == "POST" and seg == ["modules", "check-updates"]:
            if app.jobs.running:
                return self.error(409, "another install is running")
            m.updates.check_async()
            return self.json(m.modules_json())
        if method == "POST" and seg == ["modules", "update-all"]:
            try:
                body = self.body_json()
            except ValueError as e:
                return self.error(400, str(e))
            if app.jobs.running:
                return self.error(409, "another install is running")
            ids = body.get("ids")
            wanted = {str(i) for i in ids if str(i)} if isinstance(ids, list) and ids else None
            eligible = [a.id for a in m.installed() if m.updates.status(a)["status"] == "outdated" and (wanted is None or a.id in wanted)]
            if not eligible:
                return self.error(409, "No apps have updates available")
            if not app.jobs.start("Updating all modules", lambda: m.update_all(set(eligible))):
                return self.error(409, "another install is running")
            return self.json({"ok": True, "ids": eligible})
        if method == "GET" and seg == ["services"]:
            return self.json(m.services_json())
        if seg[0] == "ai" and len(seg) > 1 and seg[1] in ("routines", "briefs", "speak"):
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.routines.handle(method, [x for x in seg[1:] if x], body)
            return self.json(out, status)
        if seg[0] == "ai":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            res = app.ai.handle(self, method, [x for x in seg[1:] if x], body)
            if res is not None:
                self.json(res[1], res[0])
            return
        if seg[0] == "nodes" and len(seg) >= 3:
            if not app.cluster:
                return self.error(404, "The cluster needs python-pyopenssl: sudo pacman -S python-pyopenssl")
            return app.cluster.proxy(self, seg[1], seg[2:], urlsplit(self.path).query, self.body)
        if seg[0] == "tailscale":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.tailscale.route(method, seg[1:], body)
            return self.json(out, status)
        if seg[0] == "cluster":
            if not app.cluster:
                return self.error(409, "The cluster needs python-pyopenssl: sudo pacman -S python-pyopenssl, then restart homedroid")
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.cluster.route(method, [x for x in seg[1:] if x], body)
            return self.json(out, status)
        if getattr(self, "peer", None) and seg[:2] == ["mcp", "token"]:
            return self.error(403, "Only this phone's dashboard can see its MCP token")
        if seg[0] == "macropads":
            return app.macropads.handle(self, method, [x for x in seg[1:] if x], self.body, query)
        if seg[0] == "desktop":
            if method == "POST" and seg[1:] == ["pair"]:
                return self.json(app.desktop.pairing.issue())
            if method == "GET" and seg[1:] == ["computers"]:
                return self.json(app.desktop.list())
            if method == "DELETE" and len(seg) == 3 and seg[1] == "computers":
                return self.ok() if app.desktop.remove(seg[2]) else self.error(404, "Unknown computer")
            return self.error(404, "No such desktop endpoint")
        if seg[0] == "mcp":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.mcp.api(method, [x for x in seg[1:] if x], body, query, self.client_address[0])
            return self.json(out, status)
        if seg[0] == "mail":
            try:
                body = self.body_json() if method in ("POST", "DELETE") else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.mail.handle(method, [x for x in seg[1:] if x], body, query)
            return self.json(out, status)
        if seg[0] == "deploys":
            rest = [x for x in seg[1:] if x]
            if method == "POST" and len(rest) == 2 and rest[1] == "upload":
                d = app.deploys.get(rest[0])
                if d is None:
                    return self.error(404, f"no deployment {rest[0]}")
                if d["source"] != "upload":
                    return self.error(409, f"{d['name']} deploys from Git")
                bad = app.deploys.save_artifact(d["id"], self.rfile, self.content_length())
                if bad:
                    return self.json(bad[1], bad[0])
                status, out = app.deploys.start(d["id"], query.get("wait") == ["1"])
                return self.json(out, status)
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            if method == "POST" and len(rest) == 2 and rest[1] == "move":
                status, out = app.moves.start("deploys", rest[0], body)
            else:
                status, out = app.deploys.handle(method, rest, body, query, peer=bool(getattr(self, "peer", None)))
            return self.json(out, status)
        if method == "GET" and seg == ["job"]:
            return self.json(app.jobs.json())
        if method == "GET" and seg == ["settings"]:
            return self.json(app.settings())
        if method == "POST" and seg == ["settings"]:
            try:
                body = self.body_json()
            except ValueError as e:
                return self.error(400, str(e))
            status, out, token = app.save_settings(body, lambda pw: app.auth.check(self.client_address[0], pw))
            headers = None
            if token:
                secure = "; Secure" if (self.headers.get("Origin") or "").startswith("https://") else ""
                headers = {"Set-Cookie": f"{COOKIE}={token}; Max-Age={SESSION_S}; Path=/; HttpOnly; SameSite=Strict{secure}"}
            return self.json(out, status, headers)
        if method == "GET" and seg == ["diagnostics"]:
            text = app.diagnostics().encode()
            name = diagnostics.file_name(diagnostics.stamp("%Y%m%d-%H%M%S"))
            return self.send(200, text, "text/plain; charset=utf-8",
                             {"Content-Disposition": f'attachment; filename="{name}"', "Cache-Control": "no-store"})
        if seg and seg[0] == "root":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.root.handle(method, seg[1:], body)
            return self.json(out, status)
        if seg[0] == "files":
            return self.app.files.handle(self, method, [x for x in seg[1:] if x], query)
        if seg[0] == "backups":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.backups.handle(method, seg[1:], body, query)
            return self.json(out, status)
        if method == "GET" and seg == ["terminal"]:
            return self.terminal(query)
        if seg[0] in ("db", "docs"):
            try:
                body = self.body_json() if method in ("POST", "PUT") else {}
            except ValueError as e:
                return self.error(400, str(e))
            rest = [x for x in seg[1:] if x]
            status, out = (app.databases.handle(method, rest, body, query) if seg[0] == "db"
                           else app.databases.handle_docs(method, rest, body, query))
            return self.json(out, status)
        if seg[0] == "network":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.network.handle(method, [x for x in seg[1:] if x], body)
            return self.json(out, status)
        if seg[0] == "battery-guard":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.battery_guard.handle(method, [x for x in seg[1:] if x], body)
            return self.json(out, status)
        if seg[0] == "domains":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.domains.handle(method, [x for x in seg[1:] if x], body, query)
            return self.json(out, status)
        if seg[0] == "ddns":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.ddns.handle(method, [x for x in seg[1:] if x], body)
            return self.json(out, status)
        if seg[0] == "firewall":
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.firewall.handle(method, [x for x in seg[1:] if x], body, self.client_address[0])
            return self.json(out, status)
        if seg[0] in ("ssh", "port-forwards"):
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            if seg[0] == "ssh":
                status, out = app.ssh.handle(method, seg[1:], body, query)
            else:
                status, out = app.forwards.handle(method, [x for x in seg[1:] if x], body)
            return self.json(out, status)
        if seg[0] == "wol":
            if not app.config.get("wolEnabled", False):
                return self.error(409, "Turn on Wake on LAN in Modules first")
            try:
                body = self.body_json() if method == "POST" else {}
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.wol.handle(method, seg[1:], body)
            return self.json(out, status)
        if seg[:2] == ["ui", "prefs"]:
            return self.prefs(method)
        if method == "GET" and len(seg) == 3 and seg[0] == "services" and seg[2] == "logs":
            return self.logs(seg[1])
        if method == "POST" and len(seg) == 3 and seg[0] == "services" and seg[2] == "restart":
            try:
                name = units.unit_name(seg[1])
            except ValueError:
                return self.error(400, "bad service name")
            subprocess.run(["systemctl", "restart", "--no-block", name], capture_output=True)
            return self.ok()
        if method == "POST" and seg == ["server", "restart"]:
            threading.Thread(target=m.reconcile, daemon=True).start()
            return self.ok()
        if seg[:2] == ["modules", "minecraft"] and len(seg) > 2 and seg[2] in ("server", "versions", "version", "plugin"):
            return self.minecraft(method, seg[2:], query)
        if method == "GET" and len(seg) == 3 and seg[0] == "modules" and seg[2] in ("connection", "notice"):
            return self.module_login(seg[1], seg[2])
        if method == "GET" and len(seg) == 3 and seg[0] == "modules" and seg[2] == "export":
            if not getattr(self, "peer", None):
                return self.error(403, "Only other phones in the cluster can copy a module's data")
            a = app.modules.app(seg[1])
            return app.moves.export(self, a, query) if a else self.error(404, f"no module {seg[1]}")
        if method == "POST" and len(seg) == 3 and seg[0] == "modules" and seg[2] == "move":
            try:
                body = self.body_json()
            except ValueError as e:
                return self.error(400, str(e))
            status, out = app.moves.start("modules", seg[1], body)
            return self.json(out, status)
        if method == "POST" and len(seg) == 3 and seg[0] == "modules":
            return self.module_action(seg[1], seg[2])
        if method == "GET" and seg == ["update"]:
            return self.json({"current": VERSION, "latest": None, "available": False, "platform": "linux",
                              "note": "Update Homedroid for Linux with pacman"})
        return self.error(404, "Not available on the Linux version of Homedroid yet")

    def minecraft(self, method: str, seg: list[str], query: dict):
        """The Minecraft module's server dialog, Paper versions and plugins (Dashboard.kt minecraft*)."""
        app, m = self.app, self.app.modules
        a = m.app("minecraft")
        if a is None or not m.is_installed(a):
            return self.error(404, "Minecraft is not installed")
        root, storage = m.alpine.root, m.storage_dir(a)
        from .modules import unit_states
        running = lambda: any(st == "running" for st, _ in unit_states([s.name for s in m.specs(a)]).values())
        def low_ram() -> bool:
            with open("/proc/meminfo") as f:
                return device.meminfo(f.read()).get("MemTotal", 0) // 1024 <= mc.LOW_RAM_PHONE_MB

        def server_json(st):
            lr = low_ram()
            return {**st, "lowRamPhone": lr, "load": mc.estimate_load(st, lr), "plugins": mc.list_plugins(root, storage)}
        try:
            if seg == ["server"] and method == "GET":
                return self.json(server_json(mc.state(root, storage)))
            if seg == ["server"] and method == "POST":
                patch = mc.parse_patch(self.body_json())
                st = mc.apply(root, storage, patch)
                return self.json({**server_json(st), "restart": any(k in patch for k in mc.SETTINGS_KEYS) and running()})
            if seg == ["plugin"] and method == "POST":
                b = self.body_json()
                if not isinstance(b.get("name"), str):
                    return self.error(400, "name must be text")
                if not isinstance(b.get("enabled"), bool):
                    return self.error(400, "enabled must be true or false")
                before = next((p["enabled"] for p in mc.list_plugins(root, storage) if p["name"] == b["name"].strip().removesuffix(".disabled")), None)
                p = mc.toggle_plugin(root, storage, b["name"], b["enabled"])
                return self.json({"plugin": p, "plugins": mc.list_plugins(root, storage),
                                  "restart": before is not None and before != b["enabled"] and running()})
            if seg == ["plugin", "upload"] and method == "POST":
                name = mc.check_plugin_name((query.get("name") or [""])[0])
                p = mc.save_plugin(root, storage, name, self.rfile, self.content_length())
                return self.json({"plugin": p, "plugins": mc.list_plugins(root, storage), "restart": running()})
            if seg == ["plugin", "delete"] and method == "POST":
                name = self.body_json().get("name")
                if not isinstance(name, str) or not name.strip():
                    return self.error(400, "name must be text")
                was = next((p["enabled"] for p in mc.list_plugins(root, storage) if p["name"] == name.strip().removesuffix(".disabled")), False)
                p = mc.delete_plugin(root, storage, name)
                return self.json({"deleted": p, "plugins": mc.list_plugins(root, storage), "restart": was and running()})
            if seg == ["versions"] and method == "GET":
                st = mc.state(root, storage)
                try:
                    versions = app.paper.versions(query.get("refresh") == ["1"])
                except (OSError, ValueError) as e:
                    return self.error(502, str(e) or "Couldn't reach PaperMC")
                return self.json({"current": st["version"], "currentVersion": mc.minecraft_version(st["version"]),
                                  "javaMajor": st["javaMajor"], "hasWorld": st["hasWorld"], "versions": versions})
            if seg == ["version"] and method == "POST":
                v = self.body_json().get("version")
                if not isinstance(v, str):
                    return self.error(400, "version must be text")
                if not mc.supported(v):
                    return self.error(400, f"Choose a supported Paper release version ({mc.MIN_VERSION} or newer)")
                v = v.strip()

                def work():
                    app.jobs.line(f"Resolving Paper {v}")
                    b = app.paper.latest(v)
                    app.jobs.line(f"Resolved Paper {b['stamp']} (Java {b['javaMajor']})")
                    app.jobs.line(f"Installing Java {b['javaMajor']} and Paper {b['stamp']}")
                    m.alpine.ensure(app.jobs.line)
                    rc = m.alpine.run(mc.install_script(b), app.jobs.line)
                    if rc != 0:
                        return f"Paper install exited with {rc}"
                    if a.id not in m.disabled():
                        subprocess.run(["systemctl", "restart", "--no-block", *[s.name for s in m.specs(a)]], capture_output=True)
                    return None
                if not app.jobs.start(f"Switching Minecraft to Paper {v}", work, a.name):
                    return self.error(409, "Another job is already running")
                return self.json({"ok": True, "version": v, "job": True})
        except ValueError as e:
            return self.error(400, str(e) or "Invalid setting")
        except OSError as e:
            return self.error(400, str(e) or "Upload failed")
        return self.error(404, "no such endpoint")

    def content_length(self) -> int:
        try:
            return int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return -1

    def hook(self, path: str, query: dict):
        """POST /hooks/deploy/<id>[/artifact] with a deploy token, /hooks/github/<id> with a webhook signature: for CI,
        without a dashboard session."""
        deploys = self.app.deploys
        seg = path.removeprefix("/hooks/").split("/")
        if self.command != "POST" or len(seg) < 2:
            return self.error(404, "not found")
        d = deploys.get(seg[1])

        def rejected(wait):
            if wait:
                return self.json({"error": f"Too many failed attempts. Try again in {wait} seconds.", "retryAfter": wait}, 429,
                                 {"Retry-After": str(wait)})
            return self.error(401, "Invalid or missing deploy token")
        if seg[0] == "deploy" and (len(seg) == 2 or (len(seg) == 3 and seg[2] == "artifact")):
            ok, wait = deploys.hook_allowed(self.client_address[0], d is not None and token_matches(self.bearer(), d.get("tokenHash", "")))
            if not ok:
                return rejected(wait)
            if len(seg) == 3:
                if d["source"] != "upload":
                    return self.error(409, f"{d['name']} deploys from Git: use /hooks/deploy/{d['id']}")
                bad = deploys.save_artifact(d["id"], self.rfile, self.content_length())
                if bad:
                    return self.json(bad[1], bad[0])
            status, out = deploys.start(d["id"], query.get("wait") == ["1"])
            return self.json(out, status)
        if seg[0] == "github" and len(seg) == 2:
            ok, wait = deploys.hook_allowed(self.client_address[0], d is not None and github_signature_valid(
                d.get("webhookSecret", ""), self.body, self.headers.get("X-Hub-Signature-256")))
            if not ok:
                return rejected(wait)
            event = self.headers.get("X-GitHub-Event")
            if event == "ping":
                return self.json({"ok": True, "pong": True})
            if event != "push":
                return self.json({"ok": True, "ignored": "only push events deploy"}, 202)
            if d["source"] != "git":
                return self.error(409, f"{d['name']} isn't deployed from Git")
            try:
                branch = push_branch(json.loads(self.body))
            except ValueError:
                branch = None
            if branch != d["branch"]:
                return self.json({"ok": True, "ignored": f"only pushes to {d['branch']} deploy"}, 202)
            status, out = deploys.start(d["id"], False)
            return self.json(out, status)
        return self.error(404, "not found")

    def direct_share(self, action: str):
        """Public pairing endpoints, outside the logged-in API: only "create" needs the dashboard login."""
        no_store = {"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"}
        if self.command != "POST" or action not in directshare.ACTIONS:
            return self.json({"error": "No such share endpoint"}, 404, no_store)
        if not self.browser_allowed():
            return self.json({"error": "Use the share page from its own address"}, 403, no_store)
        ctype = (self.headers.get("Content-Type") or "").split(";")[0].strip().lower()
        if urlsplit(self.path).query or not 2 <= len(self.body) <= directshare.MAX_REQUEST or ctype != "application/json":
            return self.json({"error": "Expected a small JSON share request"}, 400, no_store)
        scope = None
        if action in directshare.LOBBY_ACTIONS:
            scope = directshare.scope(self.client_address[0], self.headers, directshare.lan_networks())
            if scope is None:
                return self.json({"error": "The device list is available on the local network"}, 403, no_store)
        if action == "create" and not self.app.auth.valid(self.cookie()):
            return self.json({"error": "log in first"}, 401, no_store)
        try:
            body = json.loads(self.body)
            if not isinstance(body, dict):
                raise ValueError
            return self.json(self.app.direct_share.handle(action, body, scope), 200, no_store)
        except directshare.Problem as e:
            return self.json({"error": str(e)}, e.status, no_store)
        except ValueError:
            return self.json({"error": "Invalid share JSON"}, 400, no_store)

    def terminal(self, query: dict):
        key = self.headers.get("Sec-WebSocket-Key")
        if (self.headers.get("Upgrade") or "").lower() != "websocket" or key is None:
            return self.error(400, "expected a WebSocket")
        # Cookies ride along on cross-site WebSockets too, so insist on the page's own origin (another phone in the cluster
        # proved itself with its certificate instead).
        origin = urlsplit(self.headers.get("Origin") or "")
        if not getattr(self, "peer", None) and (origin.scheme not in ("http", "https") or origin.netloc.lower() != (self.headers.get("Host") or "").lower()):
            return self.error(403, "wrong origin")
        if self.headers.get("Sec-WebSocket-Version") != "13" or not valid_key(key):
            return self.error(400, "invalid WebSocket handshake")

        def num(k, d):
            try:
                return max(1, min(int((query.get(k) or [d])[0]), 1000))
            except ValueError:
                return d
        self.close_connection = True
        self.send_response(101)
        self.send_header("Upgrade", "websocket")
        self.send_header("Connection", "Upgrade")
        self.send_header("Sec-WebSocket-Accept", accept_key(key))
        self.end_headers()
        self.wfile.flush()
        self.connection.settimeout(None)
        ws = WebSocket(self.rfile, self.wfile)
        self.app.terminals.run(ws, num("cols", 80), num("rows", 24), (query.get("alpine") or [""])[0] == "1", self.client_address[0])

    def module_action(self, app_id: str, action: str):
        m, jobs = self.app.modules, self.app.jobs
        try:
            body = self.body_json()
        except ValueError as e:
            return self.error(400, str(e))
        if any(c["id"] == app_id for c in CORE) or app_id in SIMPLE_CORE or app_id in m.core_switches:
            if action not in ("enable", "disable"):
                return self.error(400, "built-in modules can only be enabled or disabled")
            err = m.set_core(app_id, action == "enable", body)
            return self.error(409, err) if err else self.ok()
        app = m.app(app_id)
        if app is None:
            return self.error(404, f"no module {app_id}")
        if jobs.running and action in ("install", "update", "remove", "clear", "setup-login"):
            return self.error(409, "another install is running")
        if action == "dismiss-setup-notice":
            if not m.is_installed(app):
                return self.error(409, f"{app.name} isn't installed")
            appauth.dismiss_notice(self.app.layout.app_data(app.id))
            return self.ok()
        if action == "setup-login":
            if not m.is_installed(app):
                return self.error(409, f"{app.name} isn't installed")
            if app.id in m.disabled():
                return self.error(409, f"Turn {app.name} on first")
            d = m.auth_config_dir(app)
            if not d:
                return self.error(400, f"{app.name} does not support dashboard login setup")

            def text(k):
                v = body.get(k)
                return v if isinstance(v, str) else ""
            confirm = body.get("confirmPassword")
            restart = lambda: subprocess.run(["systemctl", "restart", "--no-block", *[s.name for s in m.specs(app)][-1:]],
                                             capture_output=True)
            status, out = appauth.setup_login(d, app.name, app.port, text("username"), text("password"),
                                              confirm if isinstance(confirm, str) else None, restart=restart)
            return self.json(out, status)
        if action == "install":
            started = jobs.start(f"Installing {app.name}", lambda: m.install(app), app.name)
        elif action == "update":
            if not m.is_installed(app):
                return self.error(409, f"{app.name} isn't installed")
            started = jobs.start(f"Updating {app.name}", lambda: m.update(app), app.name)
        elif action == "remove":
            if not m.is_installed(app):
                return self.error(409, f"{app.name} isn't installed")
            library = bool(body.get("deleteLibrary"))
            if library and not library_confirmed(body.get(LIBRARY_FIELD)):
                return self.error(400, LIBRARY_REFUSED)
            delete = bool(body.get("deleteData")) or library

            def remove():
                err = m.remove(app, False)
                if not err and delete:
                    self.app.moves.wipe(app, library, jobs.line)
                return err
            started = jobs.start(f"Removing {app.name}", remove)
        elif action == "clear":
            if not m.is_installed(app):
                return self.error(409, f"{app.name} isn't installed")

            library = bool(body.get("deleteLibrary"))
            if library and not library_confirmed(body.get(LIBRARY_FIELD)):
                return self.error(400, LIBRARY_REFUSED)

            def clear():
                names = [s.name for s in m.specs(app)]
                subprocess.run(["systemctl", "stop", *names], capture_output=True)
                self.app.moves.wipe(app, library, jobs.line)
                m.reconcile()
                return None
            started = jobs.start(f"Clearing {app.name}", clear)
        elif action == "start-after":
            if not m.is_installed(app):
                return self.error(409, f"{app.name} isn't installed")
            if not isinstance(body.get("after"), list):
                return self.error(400, "Choose the modules to start after")
            err = m.set_start_after(app, body["after"])
            if err:
                return self.error(400, err)
            threading.Thread(target=m.reconcile, daemon=True).start()
            return self.ok()
        elif action == "storage":
            d = body.get("dir")
            if d is not None and not isinstance(d, str):
                return self.error(400, "dir is a folder path or null")
            err = m.set_storage_dir(app, d.strip() if d else None)
            if err:
                return self.error(400, err)
            threading.Thread(target=m.reconcile, daemon=True).start()
            return self.ok()
        elif action in ("enable", "disable"):
            m.set_disabled(app.id, action == "disable")
            threading.Thread(target=m.reconcile, daemon=True).start()
            return self.ok()
        else:
            return self.error(400, f"Not available on the Linux version yet: {action}")
        return self.ok() if started else self.error(409, "another install is running")

    def module_login(self, app_id: str, kind: str):
        """The real generated login behind a card's Connection button; never cached by the browser."""
        m = self.app.modules
        app = m.app(app_id)
        if app is None or not m.is_installed(app):
            return self.error(404, "No login details for this module")
        if kind == "connection":
            c = m.connection(app)
            if c is None:
                return self.error(404, "No module connection details" if not app.connection_user else "Default credentials are unavailable")
            return self.json(c)
        if not app.notice_fields or app.id in m.disabled():
            return self.error(404, "No login details for this module")
        text = m.file_notice(app)
        if text is None:
            return self.error(404, "The login has not been generated yet")
        return self.json({"notice": text})

    def logs(self, service: str):
        try:
            name = units.unit_name(service)
        except ValueError:
            return self.error(400, "bad service name")
        return self.json({"name": service, "lines": journal(name, 200)}, headers={"Cache-Control": "no-store"})

    def prefs(self, method: str):
        f = os.path.join(self.app.layout.state, "ui-prefs.json")
        if method == "GET":
            try:
                with open(f, encoding="utf-8") as fh:
                    return self.json(json.load(fh))
            except (OSError, ValueError):
                return self.json({})
        if method == "PUT":
            if len(self.body) > 256 * 1024:
                return self.error(413, "Layout is too large")
            try:
                o = json.loads(self.body or b"{}")
                if not isinstance(o, dict):
                    raise ValueError
            except ValueError:
                return self.error(400, "Expected a JSON object")
            o["updated"] = int(time.time() * 1000)
            tmp = f + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(o, fh)
            os.replace(tmp, f)
            return self.json(o)
        if method == "DELETE":
            if os.path.exists(f):
                os.remove(f)
            return self.ok()
        return self.error(404, "No such endpoint")


class ClusterHandler(Handler):
    """Requests on the cluster port: the phone that sent them is known by its certificate, not a session."""
    peer = None

    def _route(self):
        app = self.app
        url = urlsplit(self.path)
        try:
            n = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            n = -1
        streamed = (self.command == "PUT" and url.path.startswith("/api/files/")) or (
            self.command == "POST" and (re.fullmatch(r"/api/deploys/[^/]+/upload", url.path) is not None
                                        or url.path == "/api/modules/minecraft/plugin/upload"))
        if not streamed and (n < 0 or n > MAX_BODY):
            self.close_connection = True
            return self.error(413, "Request body is too large")
        self.body = b"" if streamed else (self.rfile.read(n) if n else b"")
        self.close_connection = True  # one request per connection, like the app
        fp = getattr(self.request, "peer_fingerprint", None)
        if app.cluster.handle(self, fp, url.path, self.body) != "api":
            return
        return self.api(url.path.removeprefix("/api/").split("/"), parse_qs(url.query))


def serve(app: App, host: str, port: int) -> ThreadingHTTPServer:
    app.port = port
    # A handler class of its own per server, so two servers in one process (the tests) never share an app.
    httpd = ThreadingHTTPServer((host, port), type("Handler", (Handler,), {"app": app}))
    httpd.daemon_threads = True
    return httpd
