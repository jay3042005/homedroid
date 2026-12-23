"""The built-in port forwarder (PortForwardCore.kt, PortForwarder.kt, PortForwards.kt).

A rule relays TCP connections, UDP datagrams or both from a port on this phone to a device on the local network.
Destinations are private addresses only and never this phone. With no Firewall page on Linux yet, a client must
itself be on a private network (LAN, link-local, Tailscale's 100.64.0.0/10): the phone also has a public IPv6
address, and a rule must not open a LAN device to the internet.
"""
from __future__ import annotations

import ipaddress
import json
import os
import re
import secrets
import socket
import subprocess
import threading
import time
from dataclasses import asdict, dataclass

from .features import _close

MAX_RULES = 32
MAX_NAME = 40
MIN_LISTEN_PORT = 1024
PROTOCOLS = ("tcp", "udp", "both")
BINDS = ("all", "localhost", "tailscale")
BUILTIN_PORTS = {8800, 8801, 8080, 8090, 8091, 8191, 8282, 8283, 8284, 1053, 1055, 8022}
MAX_PER_RULE = 64
MAX_TOTAL = 256
MAX_UDP_SESSIONS = 128
IDLE_S = 300
UDP_IDLE_S = 60
CONNECT_TIMEOUT_S = 8
RETRY_S = 30

_PRIVATE = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "100.64.0.0/10", "fc00::/7", "fe80::/10")]
_CGNAT = ipaddress.ip_network("100.64.0.0/10")
_HOSTNAME = re.compile(r"[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")


def _ip(s: str):
    try:
        ip = ipaddress.ip_address(s.split("%", 1)[0])
    except ValueError:
        return None
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return ip


def destination_allowed(ip) -> bool:
    return not ip.is_loopback and any(ip in n for n in _PRIVATE if n.version == ip.version)


def client_allowed(addr: str, bind: str) -> bool:
    """Who may use a rule: anything on loopback for a "this phone only" rule, else private networks only."""
    ip = _ip(addr)
    if ip is None:
        return False
    if bind == "localhost":
        return ip.is_loopback
    return ip.is_loopback or any(ip in n for n in _PRIVATE if n.version == ip.version)


@dataclass
class Rule:
    id: str
    name: str
    listenPort: int
    host: str
    port: int
    protocol: str
    bind: str
    enabled: bool

    @property
    def tcp(self) -> bool:
        return self.protocol in ("tcp", "both")

    @property
    def udp(self) -> bool:
        return self.protocol in ("udp", "both")

    def runtime_key(self):
        return (self.listenPort, self.host, self.port, self.protocol, self.bind)


def clean_host(raw: str) -> str:
    s = str(raw or "").strip().removeprefix("[").removesuffix("]")
    if not s:
        raise ValueError("Enter the address of the device to forward to")
    if "%" in s:
        raise ValueError("Scope ids (like %wlan0) aren't supported; use the device's IPv4 address")
    if any(c.isspace() or ord(c) < 32 for c in s):
        raise ValueError("The address can't contain spaces")
    ip = _ip(s)
    if ip is not None:
        if not destination_allowed(ip):
            if ip.is_loopback:
                raise ValueError("Loopback addresses aren't allowed: that would expose services on this phone")
            raise ValueError("Only addresses on your own network are allowed (like 192.168.1.20, 10.x, 172.16-31.x, "
                             "169.254.x, 100.64-127.x or fc00::/7)")
        return str(ip)
    if ":" in s or all(c.isdigit() or c == "." for c in s):
        raise ValueError(f'"{s[:60]}" isn\'t a valid IP address')
    name = s.lower().removesuffix(".")
    if len(name) > 253 or not _HOSTNAME.fullmatch(name):
        raise ValueError(f'"{s[:60]}" isn\'t a valid hostname')
    if name == "localhost" or name.endswith(".localhost"):
        raise ValueError("Loopback addresses aren't allowed: that would expose services on this phone")
    return name


def _int(o: dict, key: str):
    v = o.get(key)
    if isinstance(v, bool):
        return None
    if isinstance(v, int):
        return v
    if isinstance(v, str) and re.fullmatch(r"\s*[0-9]{1,6}\s*", v):
        return int(v)
    return None


def listen_port_error(port, reserved: set[int]) -> str | None:
    if port is None:
        return "Enter the port to listen on"
    if not MIN_LISTEN_PORT <= port <= 65535:
        return f"The listen port must be between {MIN_LISTEN_PORT} and 65535"
    if port in reserved or port in BUILTIN_PORTS:
        return f"Port {port} is used by Homedroid or one of its modules; choose another"
    return None


def parse_rule(o: dict, rid: str, reserved: set[int]) -> Rule:
    name = "".join(c for c in str(o.get("name") or "") if ord(c) >= 32).strip()[:MAX_NAME]
    listen = _int(o, "listenPort")
    err = listen_port_error(listen, reserved)
    if err:
        raise ValueError(err)
    host = clean_host(o.get("host"))
    port = _int(o, "port")
    if port is None or not 1 <= port <= 65535:
        raise ValueError("The destination port must be between 1 and 65535")
    protocol = o.get("protocol") or "tcp"
    if protocol not in PROTOCOLS:
        raise ValueError("Protocol must be tcp, udp or both")
    bind = o.get("bind") or "all"
    if bind not in BINDS:
        raise ValueError("Listen on must be all, localhost or tailscale")
    enabled = bool(o.get("enabled", True))
    return Rule(rid, name or f"{host}:{port}", listen, host, port, protocol, bind, enabled)


def _overlap(a: Rule, b: Rule) -> bool:
    return a.listenPort == b.listenPort and ((a.tcp and b.tcp) or (a.udp and b.udp))


def validate_set(rules: list[Rule]) -> str | None:
    if len(rules) > MAX_RULES:
        return f"That's more than {MAX_RULES} rules"
    for i, a in enumerate(rules):
        for b in rules[i + 1:]:
            if _overlap(a, b):
                return f'Port {a.listenPort} is already used by "{b.name}" for the same protocol'
    return None


def upsert(current: list[Rule], o: dict, reserved: set[int], new_id) -> list[Rule]:
    given = str(o.get("id") or "")
    old = next((r for r in current if r.id == given), None) if given else None
    if given and old is None:
        raise ValueError("No such forwarding rule")
    if old is None and len(current) >= MAX_RULES:
        raise ValueError(f"That's the most rules this list holds ({MAX_RULES})")
    rule = parse_rule(o, old.id if old else new_id(), reserved)
    nxt = current + [rule] if old is None else [rule if r.id == old.id else r for r in current]
    err = validate_set(nxt)
    if err:
        raise ValueError(err)
    return nxt


def load(text: str) -> list[Rule]:
    try:
        arr = json.loads(text).get("rules") or []
    except (ValueError, AttributeError):
        return []
    out: list[Rule] = []
    for o in arr:
        if not isinstance(o, dict) or not o.get("id"):
            continue
        try:
            r = parse_rule(o, str(o["id"]), set())
        except ValueError:
            continue
        if all(x.id != r.id and not _overlap(x, r) for x in out):
            out.append(r)
        if len(out) == MAX_RULES:
            break
    return out


def diff(old: dict[str, Rule], nxt: list[Rule]) -> tuple[list[str], list[Rule]]:
    wanted = {r.id: r for r in nxt if r.enabled}
    stop = [i for i, r in old.items() if (wanted.get(i) and wanted[i].runtime_key()) != r.runtime_key()]
    start = [r for r in wanted.values() if (old.get(r.id) and old[r.id].runtime_key()) != r.runtime_key()]
    return stop, start


def tailscale_address(ip_json: str) -> str | None:
    """The first 100.64.0.0/10 IPv4 on tailscale0 or a tun interface, from `ip -j addr`."""
    try:
        ifaces = json.loads(ip_json or "[]")
    except ValueError:
        return None
    for i in ifaces:
        if i.get("ifname") != "tailscale0" and not re.fullmatch(r"tun[0-9]+", i.get("ifname", "")):
            continue
        for a in i.get("addr_info", []):
            ip = _ip(a.get("local", ""))
            if ip and ip.version == 4 and ip in _CGNAT:
                return str(ip)
    return None


def _ip_json() -> str:
    try:
        return subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return "[]"


def own_addresses(ip_json: str) -> set[str]:
    try:
        ifaces = json.loads(ip_json or "[]")
    except ValueError:
        return set()
    return {str(_ip(a.get("local", ""))) for i in ifaces for a in i.get("addr_info", []) if _ip(a.get("local", ""))}


class Forwarder:
    """One running rule: a TCP listener and/or a UDP relay with one upstream socket per client."""

    def __init__(self, rule: Rule, bind_host: str, destinations, total: list, lock: threading.Lock,
                 firewall_ok=lambda addr: True):
        self.rule, self.destinations, self.total, self.lock = rule, destinations, total, lock
        self.firewall_ok = firewall_ok
        self.connections = 0
        self.bytes_up = 0
        self.bytes_down = 0
        self.closed = False
        self.live: set[socket.socket] = set()
        self.tcp = self.udp = None
        try:
            if rule.tcp:
                self.tcp = self._listen(bind_host, socket.SOCK_STREAM)
                threading.Thread(target=self._accept, name=f"portfwd-{rule.listenPort}", daemon=True).start()
            if rule.udp:
                self.udp = self._listen(bind_host, socket.SOCK_DGRAM)
                self.udp.settimeout(2)
                threading.Thread(target=self._udp_loop, name=f"portfwd-udp-{rule.listenPort}", daemon=True).start()
        except OSError:
            self.close()
            raise

    def _listen(self, host: str, kind) -> socket.socket:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        s = socket.socket(family, kind)
        try:
            s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            if host == "::":
                s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
            s.bind((host, self.rule.listenPort))
            if kind == socket.SOCK_STREAM:
                s.listen(64)
        except OSError:
            s.close()
            raise
        return s

    def _client_ok(self, addr: str) -> bool:
        """Private networks only, then the Firewall page's web rules ("this phone only" rules skip those)."""
        return client_allowed(addr, self.rule.bind) and (self.rule.bind == "localhost" or self.firewall_ok(addr))

    def _count(self, d: int) -> bool:
        with self.lock:
            if d > 0 and (self.connections >= MAX_PER_RULE or self.total[0] >= MAX_TOTAL):
                return False
            self.connections += d
            self.total[0] += d
            return True

    def close(self) -> None:
        self.closed = True
        for s in (self.tcp, self.udp):
            if s is not None:
                _close(s)
        for s in list(self.live):
            _close(s)
        self.live.clear()

    # ---- TCP ----

    def _accept(self):
        while not self.closed:
            try:
                client, addr = self.tcp.accept()
            except OSError:
                if self.closed:
                    return
                time.sleep(0.2)
                continue
            if not self._client_ok(addr[0]) or not self._count(1):
                client.close()
                continue
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _connect(self) -> socket.socket:
        last: OSError = OSError("could not connect")
        for a in self.destinations(self.rule.host)[:3]:
            try:
                s = socket.create_connection((a, self.rule.port), timeout=CONNECT_TIMEOUT_S)
                s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                return s
            except OSError as e:
                last = e
        raise last

    def _serve(self, client: socket.socket):
        self.live.add(client)
        try:
            target = self._connect()
        except OSError:
            self.live.discard(client)
            client.close()
            self._count(-1)
            return
        self.live.add(target)
        last = [time.monotonic()]
        back = threading.Thread(target=self._pump, args=(target, client, "down", last), daemon=True)
        back.start()
        self._pump(client, target, "up", last)
        back.join(IDLE_S + 10)
        for s in (client, target):
            self.live.discard(s)
            s.close()
        self._count(-1)

    def _pump(self, src: socket.socket, dst: socket.socket, way: str, last: list):
        src.settimeout(5)
        try:
            while not self.closed:
                try:
                    data = src.recv(16384)
                except socket.timeout:
                    if time.monotonic() - last[0] > IDLE_S:
                        _close(src)
                        _close(dst)
                        return
                    continue
                if not data:
                    break
                dst.sendall(data)
                last[0] = time.monotonic()
                if way == "up":
                    self.bytes_up += len(data)
                else:
                    self.bytes_down += len(data)
            try:
                dst.shutdown(socket.SHUT_WR)
            except OSError:
                pass
        except OSError:
            _close(src)
            _close(dst)

    # ---- UDP ----

    def _udp_loop(self):
        sessions: dict = {}
        swept = time.monotonic()
        while not self.closed:
            now = time.monotonic()
            if now - swept >= 2:
                swept = now
                for k, (up, seen) in list(sessions.items()):
                    if now - seen[0] > UDP_IDLE_S and sessions.pop(k, None):
                        _close(up)
            try:
                data, addr = self.udp.recvfrom(65535)
            except socket.timeout:
                continue
            except OSError:
                break
            if self.closed or not addr:
                break
            s = sessions.get(addr)
            if s is None:
                if not self._client_ok(addr[0]) or len(sessions) >= MAX_UDP_SESSIONS:
                    continue
                dests = self.destinations(self.rule.host)
                if not dests or not self._count(1):
                    continue
                d = dests[0]
                up = socket.socket(socket.AF_INET6 if ":" in d else socket.AF_INET, socket.SOCK_DGRAM)
                try:
                    up.connect((d, self.rule.port))
                except OSError:
                    up.close()
                    self._count(-1)
                    continue
                s = sessions[addr] = (up, [now])
                self.live.add(up)
                threading.Thread(target=self._udp_replies, args=(addr, s, sessions), daemon=True).start()
            s[1][0] = time.monotonic()
            try:
                s[0].send(data)
                self.bytes_up += len(data)
            except OSError:
                pass
        for up, _ in sessions.values():
            _close(up)

    def _udp_replies(self, client, s, sessions):
        up, seen = s
        try:
            while not self.closed:
                data = up.recv(65535)
                if not data and up.fileno() < 0:
                    break
                seen[0] = time.monotonic()
                self.udp.sendto(data, client)
                self.bytes_down += len(data)
        except OSError:
            pass
        finally:
            self.live.discard(up)
            _close(up)
            if sessions.get(client) is s:
                sessions.pop(client, None)
            self._count(-1)


class PortForwards:
    """Rules in port-forwards.json, a Forwarder per enabled rule, rules that failed to open retried every 30 s."""

    def __init__(self, path: str, reserved=lambda: set(), ip_json=_ip_json, firewall_ok=lambda addr: True):
        self.path, self.reserved, self.ip_json, self.firewall_ok = path, reserved, ip_json, firewall_ok
        try:
            with open(path) as fh:
                self.rules = load(fh.read())
        except OSError:
            self.rules = []
        self.running: dict[str, Forwarder] = {}
        self.errors: dict[str, str] = {}
        self.started = False
        self.lock = threading.RLock()
        self.count_lock = threading.Lock()
        self.total = [0]
        self._own: tuple[float, set[str]] = (0.0, set())

    def _own_addresses(self) -> set[str]:
        t, own = self._own
        if time.monotonic() - t > 10 or not own:
            own = own_addresses(self.ip_json())
            self._own = (time.monotonic(), own)
        return own

    def destinations(self, host: str) -> list[str]:
        try:
            infos = socket.getaddrinfo(host, None, type=socket.SOCK_STREAM)
        except OSError:
            return []
        own = self._own_addresses()
        out = []
        for info in infos:
            a = info[4][0]
            ip = _ip(a)
            if ip and destination_allowed(ip) and str(ip) not in own and str(ip) not in out:
                out.append(str(ip))
        return sorted(out, key=lambda a: ":" in a)  # IPv4 first: many home networks have no working IPv6

    def _bind_host(self, rule: Rule) -> str:
        if rule.bind == "localhost":
            return "127.0.0.1"
        if rule.bind == "tailscale":
            a = tailscale_address(self.ip_json())
            if not a:
                raise OSError("This phone has no Tailscale interface address. Turn on Tailscale, or listen on this phone only.")
            return a
        return "::"

    def _launch(self, rule: Rule):
        try:
            self.running[rule.id] = Forwarder(rule, self._bind_host(rule), self.destinations, self.total, self.count_lock,
                                              self.firewall_ok)
            self.errors.pop(rule.id, None)
        except OSError as e:
            self.errors[rule.id] = (f"Port {rule.listenPort} is already in use" if getattr(e, "errno", 0) == 98
                                    else str(e) or f"Couldn't listen on port {rule.listenPort}")

    def start(self):
        with self.lock:
            self.started = True
            self._apply()
        threading.Thread(target=self._retry_loop, name="portfwd-retry", daemon=True).start()

    def stop(self):
        with self.lock:
            self.started = False
            for f in self.running.values():
                f.close()
            self.running.clear()
            self.errors.clear()

    def _apply(self):
        if not self.started:
            return
        stop, start = diff({i: f.rule for i, f in self.running.items()}, self.rules)
        for i in stop:
            f = self.running.pop(i, None)
            if f:
                f.close()
        enabled = {r.id for r in self.rules if r.enabled}
        for i in list(self.errors):
            if i not in enabled:
                del self.errors[i]
        ids = {r.id for r in start}
        for r in start + [r for r in self.rules if r.enabled and r.id in self.errors and r.id not in ids]:
            self.errors.pop(r.id, None)
            self._launch(r)

    def _retry_loop(self):
        while self.started:
            time.sleep(RETRY_S)
            with self.lock:
                if not self.started:
                    return
                for r in [r for r in self.rules if r.enabled and r.id in self.errors]:
                    self.errors.pop(r.id, None)
                    self._launch(r)

    def json(self) -> dict:
        with self.lock:
            out = []
            for r in self.rules:
                f = self.running.get(r.id)
                state = "off" if not r.enabled else "listening" if f else "error" if r.id in self.errors else "starting"
                out.append({**asdict(r), "state": state, "error": self.errors.get(r.id), "connections": f.connections if f else 0,
                            "bytesUp": f.bytes_up if f else 0, "bytesDown": f.bytes_down if f else 0})
            return {"rules": out, "max": MAX_RULES, "reserved": sorted(set(self.reserved()) | BUILTIN_PORTS)}

    def _commit(self, nxt: list[Rule]):
        tmp = self.path + ".tmp"
        with open(tmp, "w") as fh:
            json.dump({"rules": [asdict(r) for r in nxt]}, fh, indent=2)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, self.path)
        self.rules = nxt
        self._apply()

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, dict]:
        if method == "GET" and not seg:
            return 200, self.json()
        with self.lock:
            if method == "POST" and not seg:
                try:
                    nxt = upsert(self.rules, body, set(self.reserved()), lambda: secrets.token_hex(4))
                except ValueError as e:
                    return 400, {"error": str(e)}
                self._commit(nxt)
                return 200, self.json()
            if method == "DELETE" and len(seg) == 1:
                if all(r.id != seg[0] for r in self.rules):
                    return 404, {"error": "No such forwarding rule"}
                self._commit([r for r in self.rules if r.id != seg[0]])
                return 200, self.json()
        return 404, {"error": "No such port forwarding endpoint"}
