"""IP allow and deny rules (Firewall.kt, firewall.json).

"dashboard" rules are enforced by homedroidd for every request. "web" rules apply to Caddy (web hosting), the port 80
relay and port forwarding. Deny wins; when a scope has allow
rules, only those addresses get in. Port forwarding still serves private networks only whatever the rules say.
"""
from __future__ import annotations

import ipaddress
import json
import os
import threading

SCOPES = ("dashboard", "web", "all")
MAX_RULES = 200


def parse_ip(raw: str):
    s = raw.strip().removeprefix("[").split("]", 1)[0].split("%", 1)[0]
    try:
        ip = ipaddress.ip_address(s)
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv4Address) and any(p != "0" and p.startswith("0") for p in s.split(".")):
        return None  # leading zeros are ambiguous (some tools read them as octal)
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        return ip.ipv4_mapped
    return ip


def parse_cidr(raw: str):
    s = str(raw or "").strip()
    addr, _, prefix = s.partition("/")
    ip = parse_ip(addr)
    if ip is None:
        return None
    bits = ip.max_prefixlen
    p = bits
    if prefix:
        if not prefix.isdigit() or len(prefix) > 3:
            return None
        p = int(prefix)
        if ip.version == 4 and ":" in addr:
            p -= 96
        if not 0 <= p <= bits:
            return None
    return ipaddress.ip_network(f"{ip}/{p}", strict=False)


def cidr_text(n) -> str:
    return str(n.network_address) if n.prefixlen == n.max_prefixlen else str(n)


def parse_rules(o: dict) -> list[dict]:
    arr = o.get("rules") or []
    if not isinstance(arr, list):
        raise ValueError("rules must be a list")
    if len(arr) > MAX_RULES:
        raise ValueError(f"That's more than {MAX_RULES} rules")
    out = []
    for i, r in enumerate(arr, 1):
        if not isinstance(r, dict):
            raise ValueError(f"Rule {i} is not an object")
        action = r.get("action")
        if action not in ("allow", "deny"):
            raise ValueError(f"Rule {i}: action must be allow or deny")
        net = parse_cidr(r.get("cidr"))
        if net is None:
            raise ValueError(f'Rule {i}: "{str(r.get("cidr"))[:60]}" isn\'t an IP address or range like 192.168.1.0/24')
        scope = r.get("scope") or "all"
        if scope not in SCOPES:
            raise ValueError(f"Rule {i}: scope must be dashboard, web or all")
        note = "".join(c for c in str(r.get("note") or "") if ord(c) >= 32).strip()[:80]
        out.append({"action": action, "cidr": cidr_text(net), "scope": scope, "note": note, "_net": net})
    return out


def allows(rules: list[dict], scope: str, ip) -> bool:
    scoped = [r for r in rules if r["scope"] in ("all", scope)]
    if ip is None:
        return not any(r["action"] == "allow" for r in scoped)
    if any(r["action"] == "deny" and ip.version == r["_net"].version and ip in r["_net"] for r in scoped):
        return False
    allow = [r for r in scoped if r["action"] == "allow"]
    return not allow or any(ip.version == r["_net"].version and ip in r["_net"] for r in allow)


def _public(rules: list[dict]) -> list[dict]:
    return [{k: v for k, v in r.items() if k != "_net"} for r in rules]


class Firewall:
    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        self.on_change = lambda: None  # applies the web rules elsewhere (Caddy); an error rolls the change back
        try:
            with open(path) as f:
                self.rules = parse_rules(json.load(f))
        except (OSError, ValueError):
            self.rules = []

    def _save(self, rules: list[dict]) -> None:
        tmp = self.path + ".new"
        with open(tmp, "w") as f:
            json.dump({"rules": _public(rules)}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)
        self.rules = rules

    def allows(self, scope: str, addr: str) -> bool:
        return allows(self.rules, scope, parse_ip(addr))

    def json(self, you: str) -> dict:
        ip = parse_ip(you)
        return {"rules": _public(self.rules), "you": str(ip) if ip else None, "panel": False}

    def handle(self, method: str, seg: list[str], body: dict, you: str) -> tuple[int, dict]:
        if method == "GET" and seg in ([], ["rules"]):
            return 200, self.json(you)
        if method == "POST" and seg in ([], ["rules"]):
            try:
                nxt = parse_rules(body)
            except ValueError as e:
                return 400, {"error": str(e)}
            if not allows(nxt, "dashboard", parse_ip(you)):
                return 409, {"error": f"These rules would block your own address ({you}) from the dashboard"}
            with self.lock:
                previous = self.rules
                self._save(nxt)
                err = self.on_change()
                if err:
                    self._save(previous)
                    self.on_change()
                    return 409, {"error": f"Caddy rejected the web rules: {err}"}
            return 200, self.json(you)
        return 404, {"error": "No such firewall endpoint"}
