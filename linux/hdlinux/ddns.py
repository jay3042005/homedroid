"""Dynamic DNS (Ddns.kt): keeps DuckDNS names and Cloudflare A/AAAA records pointed at the phone's public address.
Entries live in ddns.json; every five minutes the address is looked up and entries whose address changed, whose
last update failed, or that haven't been rewritten for a day are updated. Tokens never leave this file."""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

MAX_ENTRIES = 32
MASK = "***"
REFRESH_S = 24 * 3600
IPV4_SOURCES = ["https://api.ipify.org", "https://ipv4.icanhazip.com", "https://checkip.amazonaws.com"]
IPV6_SOURCES = ["https://api6.ipify.org", "https://ipv6.icanhazip.com"]
_PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "100.64.0.0/10",
                                              "169.254.0.0/16", "0.0.0.0/8", "fc00::/7", "fe80::/10", "::/128")]
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_DUCK = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")


def host(raw: str) -> str | None:
    """DomainsCore.host: a plain hostname with at least one dot, lowercased; no wildcards."""
    s = str(raw or "").strip().lower().removesuffix(".")
    if len(s) > 253 or "." not in s:
        return None
    labels = s.split(".")
    if not all(_LABEL.fullmatch(x) for x in labels) or labels[-1].isdigit():
        return None
    return s


def parse_ip(text: str, v6: bool) -> str | None:
    first = (text or "").strip().splitlines()[:1]
    try:
        ip = ipaddress.ip_address(first[0].strip()) if first else None
    except ValueError:
        return None
    if ip is None or ip.version != (6 if v6 else 4) or ip.is_loopback or any(ip in n for n in _PRIVATE if n.version == ip.version):
        return None
    return str(ip)


def entry(o: dict, eid: str, old: dict | None) -> dict:
    provider = o.get("provider") or (old or {}).get("provider", "")
    given = str(o.get("token") or "").strip()
    token = (old or {}).get("token", "") if (not given or given == MASK) and (old or {}).get("provider") == provider else given
    if not token:
        raise ValueError("Enter the token")
    if len(token) > 200 or any(c.isspace() or ord(c) < 32 for c in token):
        raise ValueError("That token doesn't look right")
    e = {"id": eid, "provider": provider, "token": token, "ipv6": bool(o.get("ipv6")), "enabled": bool(o.get("enabled", True))}
    if provider == "duckdns":
        names = [x.strip().lower().removesuffix(".duckdns.org") for x in str(o.get("domain") or "").split(",")]
        names = [x for x in names if x]
        if not names or len(names) > 5 or not all(_DUCK.fullmatch(x) for x in names):
            raise ValueError("Enter your DuckDNS name, like myhome (for myhome.duckdns.org)")
        e["domain"] = ",".join(names)
    elif provider == "cloudflare":
        zone = str(o.get("zone") or "").strip().lower()
        if not re.fullmatch(r"[0-9a-f]{32}", zone) and host(zone) is None:
            raise ValueError("Enter the zone ID or the zone's domain, like example.com")
        record = host(o.get("record"))
        if record is None:
            raise ValueError("Enter the record's full name, like home.example.com")
        e.update({"zone": zone, "record": record, "proxied": bool(o.get("proxied"))})
    else:
        raise ValueError("Choose DuckDNS or Cloudflare")
    if old is not None and all(old.get(k, "") == e.get(k, "") for k in ("provider", "domain", "zone", "record")):
        for k in ("ip", "ipv6Address", "lastUpdate", "lastCheck", "result", "error"):
            if k in old:
                e[k] = old[k]
    return e


def public(e: dict) -> dict:
    return {**e, "token": MASK}


def due(e: dict, ip4: str | None, ip6: str | None, now_ms: int) -> bool:
    if not e.get("enabled", True) or (ip4 is None and ip6 is None):
        return False
    if e.get("result") != "ok":
        return True
    if ip4 is not None and ip4 != e.get("ip"):
        return True
    if e.get("ipv6") and ip6 is not None and ip6 != e.get("ipv6Address"):
        return True
    return now_ms - int(e.get("lastUpdate") or 0) > REFRESH_S * 1000


def duck_url(e: dict, ip4: str | None, ip6: str | None) -> str:
    q = urllib.parse.quote
    return (f"https://www.duckdns.org/update?domains={q(e['domain'], safe='')}&token={q(e['token'], safe='')}&ip={q(ip4 or '', safe='')}"
            + (f"&ipv6={q(ip6, safe='')}" if e.get("ipv6") and ip6 else ""))


def cloudflare_error(body: str, code: int) -> str:
    try:
        msg = (json.loads(body).get("errors") or [{}])[0].get("message")
    except (ValueError, AttributeError, IndexError):
        msg = None
    return msg or f"Cloudflare answered {code}"


def http(method: str, url: str, body: dict | None = None, auth: str | None = None) -> tuple[int, str]:
    headers = {"User-Agent": "Homedroid"}
    if auth:
        headers["Authorization"] = auth
    data = None
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=15) as r:
            return r.status, r.read(1 << 16).decode("utf-8", "replace")
    except urllib.error.HTTPError as e:
        return e.code, e.read(1 << 16).decode("utf-8", "replace")


class Ddns:
    def __init__(self, path: str, log=lambda line: None, call=http):
        self.path, self.log, self.call = path, log, call
        self.lock = threading.Lock()
        self.tick_lock = threading.Lock()

    def load(self) -> list[dict]:
        try:
            with open(self.path) as f:
                return [e for e in json.load(f).get("entries", []) if isinstance(e, dict)]
        except (OSError, ValueError, AttributeError):
            return []

    def save(self, entries: list[dict]) -> None:
        tmp = self.path + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)  # holds API tokens
        with os.fdopen(fd, "w") as f:
            json.dump({"entries": entries}, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, self.path)

    def start(self) -> None:
        def loop():
            time.sleep(30)
            while True:
                try:
                    self.tick(False)
                except Exception:
                    pass
                time.sleep(300)
        threading.Thread(target=loop, name="ddns", daemon=True).start()

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, object]:
        if method == "GET" and not seg:
            return 200, {"entries": [public(e) for e in self.load()]}
        if method == "POST" and not seg:
            with self.lock:
                entries = self.load()
                old = next((e for e in entries if e.get("id") == body.get("id")), None) if body.get("id") else None
                try:
                    e = entry(body, old["id"] if old else secrets.token_hex(6), old)
                except ValueError as x:
                    return 400, {"error": str(x)}
                if old is not None:
                    entries[entries.index(old)] = e
                elif len(entries) >= MAX_ENTRIES:
                    return 409, {"error": "That's the most entries this list holds"}
                else:
                    entries.append(e)
                self.save(entries)
            self.tick(True, e["id"])
            return 200, public(next((x for x in self.load() if x.get("id") == e["id"]), e))
        if method == "POST" and len(seg) == 2 and seg[1] == "update":
            if not any(x.get("id") == seg[0] for x in self.load()):
                return 404, {"error": "No such entry"}
            self.tick(True, seg[0])
            return 200, public(next(x for x in self.load() if x.get("id") == seg[0]))
        if (method == "DELETE" and len(seg) == 1) or (method == "POST" and len(seg) == 2 and seg[1] == "delete"):
            with self.lock:
                entries = self.load()
                keep = [x for x in entries if x.get("id") != seg[0]]
                if len(keep) == len(entries):
                    return 404, {"error": "No such entry"}
                self.save(keep)
            return 200, {"ok": True}
        return 404, {"error": "No such DDNS endpoint"}

    def lookup(self, sources: list[str], v6: bool) -> str | None:
        for url in sources:
            try:
                ip = parse_ip(self.call("GET", url)[1], v6)
            except (OSError, ValueError):
                continue
            if ip:
                return ip
        return None

    def tick(self, force: bool, only: str | None = None) -> None:
        with self.tick_lock:
            entries = [e for e in self.load() if only is None or e.get("id") == only]
            if not entries:
                return
            ip4 = self.lookup(IPV4_SOURCES, False)
            ip6 = self.lookup(IPV6_SOURCES, True) if any(e.get("ipv6") for e in entries) else None
            now = int(time.time() * 1000)
            results = {}
            for e in entries:
                if not (force or due(e, ip4, ip6, now)):
                    continue
                if ip4 is None and ip6 is None:
                    err = "Couldn't find the phone's public address; is it online?"
                else:
                    try:
                        err = self.duck(e, ip4, ip6) if e["provider"] == "duckdns" else self.cloudflare(e, ip4, ip6)
                    except Exception as x:
                        err = str(x) or type(x).__name__
                results[e["id"]] = err
            with self.lock:
                current = self.load()
                ids = {e.get("id") for e in entries}
                for e in current:
                    eid = e.get("id")
                    if eid not in results:
                        if eid in ids:
                            e["lastCheck"] = now
                        continue
                    err = results[eid]
                    e.update({"lastCheck": now, "result": "error" if err else "ok", "error": err})
                    if not err:
                        e["lastUpdate"] = now
                        if ip4:
                            e["ip"] = ip4
                        if e.get("ipv6") and ip6:
                            e["ipv6Address"] = ip6
                        self.log(f"DDNS: {e.get('domain') or e.get('record')} -> {', '.join(x for x in (ip4, ip6 if e.get('ipv6') else None) if x)}")
                self.save(current)

    def duck(self, e: dict, ip4, ip6) -> str | None:
        code, body = self.call("GET", duck_url(e, ip4, ip6))
        return None if code == 200 and body.strip().startswith("OK") else "DuckDNS refused the update (check the name and token)"

    def cloudflare(self, e: dict, ip4, ip6) -> str | None:
        auth = "Bearer " + e["token"]
        api = "https://api.cloudflare.com/client/v4"

        def cf(method, url, body=None):
            code, text = self.call(method, url, body, auth)
            if not 200 <= code < 300:
                raise RuntimeError(cloudflare_error(text, code))
            return json.loads(text)
        zone = e["zone"]
        if not re.fullmatch(r"[0-9a-f]{32}", zone):
            res = cf("GET", f"{api}/zones?name={urllib.parse.quote(zone)}").get("result") or []
            if not res:
                return f"Cloudflare has no zone called {zone} for this token"
            zone = res[0]["id"]
        wanted = [("A", ip4)] if ip4 else []
        if ip6 and e.get("ipv6"):
            wanted.append(("AAAA", ip6))
        for typ, ip in wanted:
            name = urllib.parse.quote(e["record"])
            res = cf("GET", f"{api}/zones/{zone}/dns_records?type={typ}&name={name}").get("result") or []
            record = {"type": typ, "name": e["record"], "content": ip, "ttl": 1, "proxied": bool(e.get("proxied"))}
            if not res:
                cf("POST", f"{api}/zones/{zone}/dns_records", record)
            elif res[0].get("content") != ip or bool(res[0].get("proxied")) != bool(e.get("proxied")):
                cf("PUT", f"{api}/zones/{zone}/dns_records/{res[0]['id']}", record)
        return None
