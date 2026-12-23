"""Tailscale settings for the Linux version (Tailscale.kt, TailscaleServeCore and TailscaleLoginCore in the app).

On Linux the system's own tailscaled (Arch's tailscale package) does the work, so the Tailscale settings change that
service through its CLI. Unlike the app, nothing is reset: `tailscale set` changes only the device name, exit node and
subnet routes, and `tailscale up` runs only to log in (or when the login server or tags change). Settings made on
the phone by hand therefore stay. A first login passes --netfilter-mode=off (the C65's kernel has no nftables for
it), unless "tailscaleNetfilterMode" in config.json says otherwise.
"""
import json
import os
import re
import subprocess
import threading
import urllib.parse

DASHBOARD_LISTEN = 443
FUNNEL_PORTS = [8443, 10000]
TOO_MANY_PUBLIC_ROUTES = "Only two public app routes fit (ports 8443 and 10000)"
SIGNED_IN = {"Running", "Starting", "NeedsMachineAuth"}


def normalize_login_server(raw: str) -> str | None:
    """TailscaleLoginCore.normalize: "" for the default, the cleaned https URL, or None when it isn't acceptable."""
    s = (raw or "").strip()
    if not s:
        return ""
    if len(s) > 255 or any(ord(c) <= 32 or ord(c) == 127 or ord(c) > 126 or c in "\\?#@" for c in s):
        return None
    try:
        u = urllib.parse.urlsplit(s)
        port = u.port
    except ValueError:
        return None
    if u.scheme.lower() != "https" or not u.hostname or u.query or u.fragment:
        return None
    if port == 0 or (port is None and u.netloc.endswith(":")):
        return None
    out = f"https://{u.hostname.lower()}{f':{port}' if port else ''}{u.path.rstrip('/')}"
    return out if len(out) <= 255 else None


def logout_first(applied: str, wanted: str, state: str) -> bool:
    return applied != wanted and state in SIGNED_IN


def parse_routes(saved) -> list[dict]:
    if isinstance(saved, str):
        try:
            saved = json.loads(saved) if saved.strip() else {}
        except ValueError:
            return []
    out = []
    for app, e in (saved or {}).items() if isinstance(saved, dict) else []:
        if not isinstance(e, dict):
            continue
        mode, port = e.get("mode"), e.get("port", 0)
        listen = e.get("listen", port)
        if not isinstance(port, int) or not isinstance(listen, int):
            continue
        ok = listen in FUNNEL_PORTS if mode == "funnel" else 1 <= listen <= 65535
        if mode in ("tailnet", "funnel") and 1 <= port <= 65535 and ok:
            out.append({"app": app, "mode": mode, "port": port, "listen": listen})
    return sorted(out, key=lambda r: r["app"])


def routes_json(routes: list[dict]) -> dict:
    return {r["app"]: {"mode": r["mode"], "port": r["port"], **({"listen": r["listen"]} if r["listen"] != r["port"] else {})}
            for r in routes}


def dashboard_route(serve: str, port: int) -> dict | None:
    return {"app": "dashboard", "mode": serve, "port": port, "listen": DASHBOARD_LISTEN} if serve in ("tailnet", "funnel") else None


def route_command(r: dict) -> list[str]:
    return ["funnel" if r["mode"] == "funnel" else "serve", "--bg", "--yes", "--https", str(r["listen"]), str(r["port"])]


def apply_plan(serve: str, port: int, saved: list[dict]) -> list[list[str]]:
    desired = ([dashboard_route(serve, port)] if dashboard_route(serve, port) else []) + sorted(saved, key=lambda r: r["app"])
    return [["serve", "reset"]] + [route_command(r) for r in desired]


def conflicts(routes: list[dict]) -> list[str]:
    by: dict[int, list[str]] = {}
    for r in routes:
        by.setdefault(r["listen"], []).append(r["app"])
    return [f"{', '.join(apps)} both use port {listen}" for listen, apps in sorted(by.items()) if len(apps) > 1]


def validate_app_routes(body: dict, ports: dict[str, int], current: list[dict], pending: dict[str, str]) -> tuple[list[dict], str | None]:
    wanted = []
    for app in sorted(body):
        mode = body[app] if body[app] in ("tailnet", "funnel") else "off"
        port = ports.get(app) or 0
        if mode != "off" and 1 <= port <= 65535:
            wanted.append({"app": app, "mode": mode, "port": port, "listen": port})
    for r in wanted:
        if r["app"] in pending:
            return [], f"Create the {pending[r['app']]} login on your local network before publishing it over Tailscale"
    keep = {r["app"]: r["listen"] for r in current if r["mode"] == "funnel" and r["listen"] in FUNNEL_PORTS}
    taken = {r["port"] for r in wanted if r["mode"] == "tailnet"} | {DASHBOARD_LISTEN}
    taken |= {keep[r["app"]] for r in wanted if r["mode"] == "funnel" and r["app"] in keep}
    out = []
    for r in wanted:
        if r["mode"] == "funnel":
            listen = keep.get(r["app"]) or next((p for p in FUNNEL_PORTS if p not in taken), None)
            if listen is None:
                return [], TOO_MANY_PUBLIC_ROUTES
            taken.add(listen)
            r = {**r, "listen": listen}
        out.append(r)
    return out, None


def _cli(args: list[str], timeout: int = 30) -> tuple[int, str]:
    try:
        p = subprocess.run(["tailscale", *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except subprocess.TimeoutExpired as e:
        out = (e.stdout or b"") + (e.stderr or b"")
        return -1, (out.decode(errors="replace") if isinstance(out, bytes) else str(out)).strip()
    except OSError as e:
        return -1, str(e)


class Tailscale:
    def __init__(self, app, cli=_cli):
        self.app, self.cli = app, cli
        self.lock = threading.Lock()
        self.error: str | None = None
        self.key_file = os.path.join(app.layout.state, "tailscale-authkey")

    @property
    def c(self):
        return self.app.config

    def settings(self) -> dict:
        g = self.c.get
        return {"hostname": g("tailscaleHostname", "homedroid"), "loginServer": g("tailscaleLoginServer", ""),
                "routes": g("tailscaleRoutes", ""), "tags": g("tailscaleTags", ""), "serve": g("tailscaleServe", "off"),
                "exitNode": bool(g("tailscaleExitNode", False)), "appRoutes": parse_routes(g("tailscaleAppRoutes", {}))}

    def json(self, running: bool) -> dict:
        s = self.settings()
        return {"enabled": running, "hostname": s["hostname"], "loginServer": s["loginServer"], "hasAuthKey": os.path.isfile(self.key_file),
                "exitNode": s["exitNode"], "routes": s["routes"], "tags": s["tags"], "serve": s["serve"],
                "appRoutes": {r["app"]: r["mode"] for r in s["appRoutes"]}, "proxy": False, "proxyPort": 1055,
                "status": self.status() if running else {"state": "Stopped"}}

    def raw_status(self) -> dict | None:
        rc, out = self.cli(["status", "--json", "--peers"], 10)
        if not out.startswith("{"):
            return None
        try:
            return json.loads(out)
        except ValueError:
            return None

    def status(self) -> dict:
        o = {"error": self.error}
        s = self.raw_status()
        if s is None:
            return {**o, "state": "Stopped"}
        me = s.get("Self") or {}
        dns = str(me.get("DNSName") or "").rstrip(".")
        peers = s.get("Peer") or {}
        state = s.get("BackendState") or ""
        o.update({"state": state, "authUrl": s.get("AuthURL") or "", "ips": s.get("TailscaleIPs") or [], "dnsName": dns,
                  "tailnet": (s.get("CurrentTailnet") or {}).get("Name", ""), "peers": len(peers),
                  "peersOnline": sum(1 for p in peers.values() if isinstance(p, dict) and p.get("Online")),
                  "version": s.get("Version", "")})
        st = self.settings()
        if dns and st["serve"] != "off" and state == "Running":
            o["serveUrl"] = f"https://{dns}"
        if s.get("Health"):
            o["health"] = s["Health"]
        if state == "Running":
            o["routes"] = st["appRoutes"]
            d = dashboard_route(st["serve"], self.app.port or 8800)
            o["serveWarnings"] = conflicts(([d] if d else []) + st["appRoutes"])
        return o

    def save(self, body: dict) -> str | None:
        """Validates and saves the settings present in [body] (saveTailscale); an error, or None."""
        cur = self.settings()
        host = str(body.get("hostname", cur["hostname"])).strip().lower()
        if not re.fullmatch(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?", host):
            return "Use letters, digits and dashes for the device name"
        routes = [x.strip() for x in re.split(r"[,\s]+", str(body.get("routes", cur["routes"]))) if x.strip()]
        bad = next((r for r in routes if not re.fullmatch(r"[0-9a-fA-F:.]+/[0-9]{1,3}", r)), None)
        if bad:
            return f"{bad} isn't a subnet like 192.168.1.0/24"
        tags = [t if t.startswith("tag:") else f"tag:{t}" for t in (x.strip() for x in re.split(r"[,\s]+", str(body.get("tags", cur["tags"])))) if t]
        if any(not re.fullmatch(r"tag:[A-Za-z0-9-]{1,63}", t) for t in tags):
            return "Use letters, digits and dashes in tags, like tag:server"
        login = cur["loginServer"]
        if "loginServer" in body:
            login = normalize_login_server(str(body.get("loginServer") or ""))
            if login is None:
                return ("Use an https:// address with a host for the login server, like https://headscale.example.com "
                        "(no username, query or #)")
        serve = body.get("serve", cur["serve"])
        if serve not in ("off", "tailnet", "funnel"):
            return "Unknown Serve mode"
        app_routes = cur["appRoutes"]
        if "appRoutes" in body:
            m = self.app.modules
            ports = {a.id: a.port for a in m.installed() if a.port}
            pending = {}
            for a in m.installed():
                d = m.auth_config_dir(a)
                if d:
                    from . import appauth
                    if appauth.status(d):
                        pending[a.id] = a.name
            ar = body.get("appRoutes")
            app_routes, err = validate_app_routes(ar if isinstance(ar, dict) else {}, ports, cur["appRoutes"], pending)
            if err:
                return err
        if body.get("proxy"):
            return "The local proxy isn't available on the Linux version: programs on the phone reach the tailnet directly"
        cfg = self.c
        cfg.set("tailscaleHostname", host)
        cfg.set("tailscaleLoginServer", login)
        cfg.set("tailscaleRoutes", ",".join(routes))
        cfg.set("tailscaleTags", ",".join(tags))
        cfg.set("tailscaleServe", serve)
        cfg.set("tailscaleAppRoutes", routes_json(app_routes))
        if "exitNode" in body:
            cfg.set("tailscaleExitNode", bool(body.get("exitNode")))
        key = str(body.get("authKey") or "").strip()
        if key:
            if not re.fullmatch(r"[A-Za-z0-9_-]{8,256}", key):
                return "That doesn't look like a Tailscale auth key"
            fd = os.open(self.key_file + ".new", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(key)
            os.replace(self.key_file + ".new", self.key_file)
        if body.get("clearAuthKey") and os.path.exists(self.key_file):
            os.remove(self.key_file)
        return None

    def apply(self) -> str | None:
        """Applies the saved settings to the running tailscaled. Starts a login when the phone isn't signed in."""
        with self.lock:
            s = self.settings()
            raw = None
            for _ in range(20):  # tailscaled may still be starting
                raw = self.raw_status()
                if raw is not None:
                    break
                threading.Event().wait(1)
            if raw is None:
                self.error = "tailscaled isn't running"
                return self.error
            state = raw.get("BackendState") or ""
            server = s["loginServer"]
            applied = self.c.get("tailscaleLoginServerApplied", "")
            tags_applied = self.c.get("tailscaleTagsApplied", "")
            if logout_first(applied, server, state):
                self.cli(["logout"], 20)
                state = "NeedsLogin"
            common = [f"--hostname={s['hostname']}", f"--advertise-exit-node={'true' if s['exitNode'] else 'false'}",
                      f"--advertise-routes={s['routes']}"]
            if state not in SIGNED_IN or tags_applied != s["tags"]:
                key = os.path.isfile(self.key_file)
                args = ["up", f"--timeout={45 if key else 5}s", *common]
                if key:
                    args.append(f"--auth-key=file:{self.key_file}")
                if server:
                    args.append(f"--login-server={server}")
                if s["tags"]:
                    args.append(f"--advertise-tags={s['tags']}")
                if state not in SIGNED_IN:
                    args.append(f"--netfilter-mode={self.c.get('tailscaleNetfilterMode', 'off')}")
                rc, out = self.cli(args, 60)
                pending = "To authenticate" in out or "timeout waiting" in out
                if rc != 0 and not pending:
                    self.error = next((l for l in reversed(out.splitlines()) if l.strip()), f"tailscale up failed ({rc})")
                    return self.error
                self.c.set("tailscaleLoginServerApplied", server)
                self.c.set("tailscaleTagsApplied", s["tags"])
            else:
                rc, out = self.cli(["set", *common], 30)
                if rc != 0:
                    self.error = next((l for l in reversed(out.splitlines()) if l.strip()), f"tailscale set failed ({rc})")
                    return self.error
            self.error = self.apply_serve()
            return self.error

    def apply_serve(self) -> str | None:
        raw = self.raw_status() or {}
        if raw.get("BackendState") != "Running":
            return None
        s = self.settings()
        err = None
        for cmd in apply_plan(s["serve"], self.app.port or 8800, s["appRoutes"]):
            rc, out = self.cli(cmd, 15 if cmd[1:2] == ["reset"] else 20)
            if rc == 0 or cmd[1:2] == ["reset"]:
                continue
            need = next((l.strip() for l in out.splitlines() if "https://login.tailscale.com" in l), None)
            err = err or (f"Needs a tailnet setting: {need}" if need else next((l for l in reversed(out.splitlines()) if l.strip()),
                                                                            f"tailscale {cmd[0]} failed ({rc})"))
        return err

    def logout(self) -> str | None:
        rc, out = self.cli(["logout"], 20)
        self.error = None if rc == 0 else (out or f"logout failed ({rc})")
        return self.error

    def route(self, method: str, seg: list[str], body: dict) -> tuple[int, dict]:
        """GET/POST /api/tailscale[/login|/logout]."""
        running = "tailscale" in [c["id"] for c in self.app.modules._core_json() if c.get("state") == "running"]
        if method == "GET" and not seg:
            return 200, self.json(running)
        if method != "POST":
            return 404, {"error": "No such Tailscale endpoint"}
        if not running:
            return 409, {"error": "Turn on the Tailscale module first"}
        if not seg:
            err = self.save(body)
            if err:
                return 400, {"error": err}
        elif seg == ["logout"]:
            err = self.logout()
            return (500, {"error": err}) if err else (200, {"ok": True})
        elif seg != ["login"]:
            return 404, {"error": "No such Tailscale endpoint"}
        threading.Thread(target=self.apply, name="tailscale-up", daemon=True).start()
        return 200, {"ok": True}
