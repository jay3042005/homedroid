"""Web hosting (Caddy on 8080) and Cloudflare Tunnel, the app's bundled "web" and "tunnel" built-in modules.

On Linux both are the distribution's own programs (pacman -S caddy cloudflared), run by homedroidd as units in
homedroid.slice. Caddy's admin API listens on a root-only Unix socket, never on TCP, since it can replace the whole
running config. The tunnel token goes through a root-only environment file so it never shows in `ps`.
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess

from . import units
from .units import SLICE, env_file_systemd, systemd_quote

WWW = "/srv/homedroid/www"
ADMIN_SOCKET = "/run/homedroid/caddy-admin.sock"
WEB_PORT = 8080
_TOKEN = re.compile(r"[A-Za-z0-9+/=_.-]{20,4096}")


def caddy_rules(rules: list[dict]) -> str:
    """FirewallCore.caddyRules: matchers for the "web" rules (loopback always passes, for the tunnel)."""
    web = [r for r in rules if r["scope"] in ("all", "web")]
    deny = list(dict.fromkeys(r["cidr"] for r in web if r["action"] == "deny"))
    allow = list(dict.fromkeys(r["cidr"] for r in web if r["action"] == "allow"))
    out = ""
    if deny:
        out += f"@homedroid_denied {{\n\tclient_ip {' '.join(deny)}\n\tnot client_ip 127.0.0.0/8 ::1\n}}\n"
        out += 'respond @homedroid_denied "Forbidden" 403\n'
    if allow:
        out += f"@homedroid_unlisted not client_ip {' '.join(allow + ['127.0.0.0/8', '::1'])}\n"
        out += 'respond @homedroid_unlisted "Forbidden" 403\n'
    return out or "# No firewall rules for web sites.\n"


def default_caddyfile() -> str:
    return (
        "{\n"
        "\t# A root-only Unix socket, never a TCP port: the admin API can replace the whole config.\n"
        f"\tadmin unix/{ADMIN_SOCKET}|0600\n"
        "\t# Public TLS is terminated by the Cloudflare tunnel.\n"
        "\tauto_https off\n"
        "}\n\n"
        f":{WEB_PORT} {{\n"
        f"\troot * {WWW}\n"
        "\tencode gzip\n"
        "\tfile_server\n"
        "}\n")


class Hosting:
    def __init__(self, layout, config):
        self.layout, self.config = layout, config
        self.after_files = lambda: None  # writes the managed snippets (domains.apply)
        self.etc = os.path.join(layout.state, "etc")
        self.caddyfile = os.path.join(self.etc, "Caddyfile")
        self.snippets = os.path.join(self.etc, "Caddyfile.d")

    # ---- modules ----

    @staticmethod
    def binary(name: str) -> str | None:
        return shutil.which(name, path="/usr/bin:/usr/local/bin:/bin")

    def web_on(self) -> bool:
        return bool(self.config.get("webEnabled", False))

    def tunnel_on(self) -> bool:
        return bool(self.config.get("tunnelToken")) and not self.config.get("tunnelDisabled", False)

    def modules(self) -> list[dict]:
        from .modules import unit_states
        st = unit_states([units.unit_name("web"), units.unit_name("tunnel")])
        caddy, cloudflared = self.binary("caddy"), self.binary("cloudflared")

        def state(on, present, name):
            if not present:
                return "not installed"
            return (st.get(units.unit_name(name), (None, 0))[0] or "stopped") if on else "stopped"
        return [
            {"id": "web", "name": "Web hosting", "kind": "core", "port": WEB_PORT, "installed": bool(caddy), "enabled": self.web_on(),
             "description": f"Caddy web server for {WWW} (pacman -S caddy).", "state": state(self.web_on(), caddy, "web")},
            {"id": "tunnel", "name": "Cloudflare Tunnel", "kind": "core", "port": 0, "installed": bool(cloudflared),
             "enabled": self.tunnel_on(), "description": "Publishes services on the internet, no port forwarding (pacman -S cloudflared).",
             "state": state(self.tunnel_on(), cloudflared, "tunnel")},
        ]

    def set_web(self, on: bool, body: dict | None = None) -> str | None:
        if on and not self.binary("caddy"):
            return "Install Caddy first: sudo pacman -S caddy"
        self.config.set("webEnabled", on)
        return None

    def set_tunnel(self, on: bool, body: dict | None = None) -> str | None:
        token = str((body or {}).get("token") or "").strip()
        if token:
            if not _TOKEN.fullmatch(token):
                return "That doesn't look like a tunnel token"
            self.config.set("tunnelToken", token)
        if on and not self.config.get("tunnelToken"):
            return "a tunnel token is needed"
        if on and not self.binary("cloudflared"):
            return "Install cloudflared first: sudo pacman -S cloudflared"
        self.config.set("tunnelDisabled", not on)
        return None

    # ---- files and units ----

    def ensure_files(self) -> None:
        os.makedirs(self.snippets, exist_ok=True)
        os.makedirs(WWW, exist_ok=True)
        index = os.path.join(WWW, "index.html")
        if not os.listdir(WWW):
            with open(index, "w") as f:
                f.write("<!doctype html><title>Homedroid</title><p>Put your site in /srv/homedroid/www.</p>\n")
        if not os.path.exists(self.caddyfile):
            with open(self.caddyfile, "w") as f:
                f.write(default_caddyfile())
        else:  # the first Linux version imported its snippets inside the :8080 site; they are top-level now
            with open(self.caddyfile) as f:
                text = f.read()
            old = f"\timport {self.snippets}/*.caddy\n"
            if old in text:
                with open(self.caddyfile, "w") as f:
                    f.write(text.replace(old, ""))
        try:
            os.remove(os.path.join(self.snippets, "firewall.caddy"))
        except OSError:
            pass
        self.after_files()

    def _caddy(self, args: list[str]) -> str | None:
        try:
            p = subprocess.run([self.binary("caddy"), *args], capture_output=True, text=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as e:
            return str(e) or "Couldn't run caddy"
        if p.returncode == 0:
            return None
        last = ((p.stderr or p.stdout).strip().splitlines() or ["caddy failed"])[-1]
        m = re.search(r'"msg":"([^"]*)".*"error":"([^"]*)"', last)
        return f"{m.group(1)}: {m.group(2)}" if m else last[:500]

    def load(self) -> str | None:
        """Loads the config into the running Caddy through its admin socket, or only checks it when Caddy is off.
        An error message if Caddy refused it."""
        if not self.binary("caddy"):
            return None
        from .modules import unit_states
        running = (unit_states([units.unit_name("web")]).get(units.unit_name("web"), (None, 0))[0] == "running")
        if running and self._caddy(["reload", "--config", self.caddyfile, "--adapter", "caddyfile",
                                    "--address", f"unix/{ADMIN_SOCKET}"]) is None:
            return None
        err = self._caddy(["adapt", "--config", self.caddyfile, "--adapter", "caddyfile"])
        if err is None and running:
            subprocess.run(["systemctl", "restart", "--no-block", units.unit_name("web")], capture_output=True)
        return err

    def specs(self) -> list:
        from .units import UnitSpec
        out = []
        head = ["# Written by homedroidd; edits are overwritten.", "[Unit]", "PartOf=homedroid.service",
                "After=homedroid.service network-online.target", "Wants=network-online.target", "StartLimitIntervalSec=0", ""]
        restart = ["Restart=on-failure", "RestartSec=3s", "RestartSteps=8", "RestartMaxDelaySec=5min"]
        caddy = self.binary("caddy")
        if self.web_on() and caddy:
            self.ensure_files()
            data = os.path.join(self.layout.state, "caddy")
            os.makedirs(os.path.join(self.layout.state, "logs"), exist_ok=True)
            env = env_file_systemd({"XDG_DATA_HOME": data, "XDG_CONFIG_HOME": data, "HOME": data})
            env_file = os.path.join(self.layout.envdir, "web.env")
            unit = "\n".join(head[:2] + ["Description=Homedroid web hosting (Caddy)"] + head[2:] + [
                "[Service]", f"Slice={SLICE}", "Type=exec", f"EnvironmentFile={env_file}",
                "ExecStartPre=/bin/sh -c 'mkdir -p /run/homedroid && chmod 700 /run/homedroid && rm -f " + ADMIN_SOCKET + "'",
                "ExecStart=" + " ".join(systemd_quote(a) for a in [caddy, "run", "--config", self.caddyfile, "--adapter", "caddyfile"]),
                "ProtectSystem=strict", f"ReadWritePaths={data} /run/homedroid {os.path.join(self.layout.state, 'logs')}",
                "ProtectHome=read-only", "PrivateTmp=yes",
                "NoNewPrivileges=yes", *restart]) + "\n"
            os.makedirs(data, exist_ok=True)
            out.append(UnitSpec("web", "web", unit, env_file, env, []))
        cloudflared = self.binary("cloudflared")
        if self.tunnel_on() and cloudflared:
            env_file = os.path.join(self.layout.envdir, "tunnel.env")
            env = env_file_systemd({"TUNNEL_TOKEN": self.config.get("tunnelToken")})
            unit = "\n".join(head[:2] + ["Description=Homedroid Cloudflare Tunnel"] + head[2:] + [
                "[Service]", f"Slice={SLICE}", "Type=exec", f"EnvironmentFile={env_file}",
                "ExecStart=" + " ".join(systemd_quote(a) for a in [cloudflared, "tunnel", "--no-autoupdate", "run"]),
                "DynamicUser=yes", "ProtectSystem=strict", "ProtectHome=yes", "PrivateTmp=yes", "NoNewPrivileges=yes", *restart]) + "\n"
            out.append(UnitSpec("tunnel", "tunnel", unit, env_file, env, []))
        return out
