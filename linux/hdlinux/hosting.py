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


def default_caddyfile(snippets: str) -> str:
    return (
        "{\n"
        "\t# A root-only Unix socket, never a TCP port: the admin API can replace the whole config.\n"
        f"\tadmin unix/{ADMIN_SOCKET}|0600\n"
        "\t# Public TLS is terminated by the Cloudflare tunnel.\n"
        "\tauto_https off\n"
        "}\n\n"
        f":{WEB_PORT} {{\n"
        f"\timport {snippets}/*.caddy\n"
        f"\troot * {WWW}\n"
        "\tencode gzip\n"
        "\tfile_server\n"
        "}\n")


class Hosting:
    def __init__(self, layout, config, firewall_rules=lambda: []):
        self.layout, self.config, self.firewall_rules = layout, config, firewall_rules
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
                f.write(default_caddyfile(self.snippets))
        self.write_firewall()

    def write_firewall(self) -> bool:
        """The firewall snippet; true when it changed (then Caddy is reloaded)."""
        path = os.path.join(self.snippets, "firewall.caddy")
        text = caddy_rules(self.firewall_rules())
        try:
            with open(path) as f:
                if f.read() == text:
                    return False
        except OSError:
            pass
        os.makedirs(self.snippets, exist_ok=True)
        with open(path + ".new", "w") as f:
            f.write(text)
        os.replace(path + ".new", path)
        return True

    def reload(self) -> str | None:
        """Applies a changed Caddyfile or snippet through the admin socket; an error message if Caddy refused it."""
        if not self.web_on() or not self.binary("caddy"):
            return None
        p = subprocess.run([self.binary("caddy"), "reload", "--config", self.caddyfile, "--adapter", "caddyfile",
                            "--address", f"unix/{ADMIN_SOCKET}"], capture_output=True, text=True, timeout=30)
        return None if p.returncode == 0 else (p.stderr.strip().splitlines() or ["caddy reload failed"])[-1][:300]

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
            env = env_file_systemd({"XDG_DATA_HOME": data, "XDG_CONFIG_HOME": data, "HOME": data})
            env_file = os.path.join(self.layout.envdir, "web.env")
            unit = "\n".join(head[:2] + ["Description=Homedroid web hosting (Caddy)"] + head[2:] + [
                "[Service]", f"Slice={SLICE}", "Type=exec", f"EnvironmentFile={env_file}",
                "ExecStartPre=/bin/sh -c 'mkdir -p /run/homedroid && chmod 700 /run/homedroid && rm -f " + ADMIN_SOCKET + "'",
                "ExecStart=" + " ".join(systemd_quote(a) for a in [caddy, "run", "--config", self.caddyfile, "--adapter", "caddyfile"]),
                "ProtectSystem=strict", f"ReadWritePaths={data} /run/homedroid", "ProtectHome=read-only", "PrivateTmp=yes",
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
