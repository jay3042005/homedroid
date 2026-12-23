"""Wake on LAN (WakeOnLan.kt / WolCore): saved devices, magic packets on every local IPv4 network."""

import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
from concurrent.futures import ThreadPoolExecutor

MAX_DEVICES = 64
PORTS = [9, 7]
STATUS_PORTS = [445, 3389, 22, 80, 5900]
_IPV4 = re.compile(r"(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}")
_HOST = re.compile(r"[A-Za-z0-9]([A-Za-z0-9.-]*[A-Za-z0-9])?")


def parse_mac(s: str) -> str | None:
    h = "".join(c for c in str(s).strip().lower() if c not in ":-. ")
    if not re.fullmatch(r"[0-9a-f]{12}", h) or h in ("000000000000", "ffffffffffff"):
        return None
    return ":".join(h[i:i + 2] for i in range(0, 12, 2))


def magic_packet(mac: str) -> bytes:
    return b"\xff" * 6 + bytes(int(x, 16) for x in mac.split(":")) * 16


def valid_ipv4(s: str) -> bool:
    return bool(_IPV4.fullmatch(s))


def valid_host(s: str) -> bool:
    return 1 <= len(s) <= 253 and (valid_ipv4(s) or bool(_HOST.fullmatch(s)))


def clean_name(s) -> str:
    return "".join(c for c in str(s) if c.isprintable()).strip()[:40]


def device(o: dict, dev_id: str) -> tuple[dict | None, str | None]:
    name = clean_name(o.get("name", ""))
    if not name:
        return None, "Give the device a name"
    mac = parse_mac(o.get("mac", ""))
    if not mac:
        return None, "Enter the MAC address, like 3c:7c:3f:12:34:56"
    host = str(o.get("host", "")).strip()
    if host and not valid_host(host):
        return None, "The address should be an IP or a hostname, like 192.168.1.20"
    bc = str(o.get("broadcast", "")).strip()
    if bc and not valid_ipv4(bc):
        return None, "The broadcast address should look like 192.168.1.255"
    return {"id": dev_id, "name": name, "mac": mac, "host": host, "broadcast": bc}, None


def broadcasts(ip_json: str) -> list[str]:
    """Broadcast addresses of the phone's own IPv4 networks (not loopback, tunnels or mobile data)."""
    try:
        ifaces = json.loads(ip_json or "[]")
    except ValueError:
        return []
    out = []
    for i in ifaces:
        name = i.get("ifname", "")
        if name == "lo" or name.startswith(("rmnet", "tun", "tailscale", "wwan")) or "UP" not in i.get("flags", []):
            continue
        for a in i.get("addr_info", []):
            if a.get("family") != "inet":
                continue
            b = a.get("broadcast") or str(ipaddress.ip_network(f"{a['local']}/{a.get('prefixlen', 32)}", strict=False).broadcast_address)
            if b not in out:
                out.append(b)
    return out


def reachable(host: str) -> bool:
    for port in STATUS_PORTS:
        try:
            with socket.create_connection((host, port), timeout=0.4):
                return True
        except ConnectionRefusedError:
            return True
        except OSError:
            continue
    return False


class WakeOnLan:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()

    def load(self) -> list[dict]:
        try:
            with open(self.path, encoding="utf-8") as f:
                return [d for d in json.load(f) if isinstance(d, dict)]
        except (OSError, ValueError):
            return []

    def save(self, devices: list[dict]) -> None:
        tmp = self.path + ".new"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(devices, f)
        os.replace(tmp, self.path)

    @staticmethod
    def local_broadcasts() -> list[str]:
        try:
            out = subprocess.run(["ip", "-j", "addr", "show"], capture_output=True, text=True, timeout=3).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        return broadcasts(out)

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, dict]:
        if method == "GET" and not seg:
            devices = self.load()
            checks = [d for d in devices if d.get("host")]
            if checks:
                with ThreadPoolExecutor(max_workers=min(8, len(checks))) as pool:
                    for d, ok in zip(checks, pool.map(lambda d: reachable(d["host"]), checks)):
                        d["online"] = ok
            return 200, {"devices": devices, "broadcasts": self.local_broadcasts()}
        if method == "POST" and seg == ["devices"]:
            with self.lock:
                devices = self.load()
                dev_id = body.get("id") if any(d.get("id") == body.get("id") for d in devices) else secrets.token_hex(6)
                d, err = device(body, dev_id)
                if err:
                    return 400, {"error": err}
                i = next((n for n, x in enumerate(devices) if x.get("id") == dev_id), -1)
                if i >= 0:
                    devices[i] = d
                elif len(devices) >= MAX_DEVICES:
                    return 409, {"error": "That's the most devices this list holds"}
                else:
                    devices.append(d)
                self.save(devices)
                return 200, d
        if method == "DELETE" and len(seg) == 2 and seg[0] == "devices":
            with self.lock:
                devices = self.load()
                kept = [d for d in devices if d.get("id") != seg[1]]
                if len(kept) == len(devices):
                    return 404, {"error": "No such device"}
                self.save(kept)
                return 200, {"ok": True}
        if method == "POST" and seg == ["wake"]:
            if body.get("id"):
                d = next((x for x in self.load() if x.get("id") == body["id"]), None)
                if d is None:
                    return 404, {"error": "No such device"}
            else:
                d, err = device({**body, "name": body.get("name") or "device"}, "")
                if err:
                    return 400, {"error": err}
            targets = [d["broadcast"]] if d.get("broadcast") else self.local_broadcasts() + ["255.255.255.255"]
            packet, sent = magic_packet(d["mac"]), []
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                s.setsockopt(socket.SOL_SOCKET, socket.SO_BROADCAST, 1)
                for t in dict.fromkeys(targets):
                    for port in PORTS:
                        try:
                            s.sendto(packet, (t, port))
                            sent.append(f"{t}:{port}")
                        except OSError:
                            pass
            if not sent:
                return 502, {"error": "Couldn't send on any network; is the phone on Wi-Fi or Ethernet?"}
            return 200, {"sent": sent}
        return 404, {"error": "No such endpoint"}
