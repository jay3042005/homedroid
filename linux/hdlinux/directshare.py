"""Direct Share (DirectShare.kt, DirectShareCore.kt, DirectShareNetworkCore.kt): the /share page lets two browsers
send files to each other over a WebRTC data channel; the phone only holds the setup messages for each room.
Creating a room needs the dashboard login; the device list is only for browsers on a directly attached LAN."""
from __future__ import annotations

import hmac
import ipaddress
import json
import re
import secrets
import subprocess
import threading
import time
from urllib.parse import urlsplit

LOBBY_ACTIONS = {"enter", "devices", "connect", "depart"}
ACTIONS = {"create", "join", "signal", "poll", "leave"} | LOBBY_ACTIONS
DEVICE_KINDS = {"computer", "phone", "tablet", "browser"}
MAX_VISITORS, PRESENCE_S = 48, 30
MAX_ROOMS, ROOM_S, CLOSED_S = 32, 300, 15
MAX_SDP = 32 * 1024
MAX_REQUEST = 64 * 1024
ROOM_ID = re.compile(r"[0-9a-f]{32}")
TOKEN = re.compile(r"[0-9a-f]{64}")
SDP_LINE = re.compile(r"[a-z]=[ -~]*")
DATA_MEDIA = re.compile(r"m=application [0-9]+ (?:UDP|TCP)/DTLS/SCTP webrtc-datachannel")
FINGERPRINT = re.compile(r"a=fingerprint:sha-256 ([0-9a-f]{2}:){31}[0-9a-f]{2}", re.I)
PRIVATE = [ipaddress.ip_network(n) for n in ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")]
PAGE_HEADERS = {
    "Cache-Control": "no-store", "Referrer-Policy": "no-referrer", "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; script-src 'self'; worker-src 'self'; style-src 'unsafe-inline'; "
                               "connect-src 'self'; img-src 'self'; object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'none'"}


class Problem(Exception):
    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status


def _invalid():
    raise Problem(400, "Invalid share request")


def _missing():
    raise Problem(404, "Share room unavailable")


def _conflict():
    raise Problem(409, "Share room state changed")


def valid_sdp(sdp: str) -> bool:
    if len(sdp) > MAX_SDP:
        return False
    lines = re.split(r"\r\n|\n", sdp)
    while lines and not lines[-1]:
        lines.pop()
    if not lines or lines[0] != "v=0" or not all(SDP_LINE.fullmatch(x) for x in lines):
        return False
    media = [x for x in lines if x.startswith("m=")]
    if len(media) != 1 or not DATA_MEDIA.fullmatch(media[0]) or not any(FINGERPRINT.fullmatch(x) for x in lines):
        return False
    for x in lines:
        if x.startswith("a=candidate:"):
            f = x.split(" ", 8)
            if len(f) < 8 or f[6] != "typ" or f[7] != "host":
                return False
    return True


def _ip(s: str):
    try:
        ip = ipaddress.ip_address(s.strip().strip("[]").split("%")[0])
    except ValueError:
        return None
    return ip.ipv4_mapped if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped else ip


def scope(remote: str, headers, networks: list) -> str | None:
    """Which LAN a browser is on, as origin@network, or None outside one (DirectShareNetworkCore)."""
    origin_raw = headers.get("Origin")
    if not origin_raw or headers.get("Sec-Fetch-Site") == "cross-site":
        return None
    origin = urlsplit(origin_raw)
    if not origin.hostname or origin.netloc.lower() != (headers.get("Host") or "").lower():
        return None
    addr = _ip(remote)
    if addr is None:
        return None
    if addr.is_loopback:
        if "CF-Connecting-IP" in headers:
            return None
        fwd = headers.get("X-Forwarded-For")
        if fwd is None:
            h = _ip(origin.hostname)
            return origin_raw.lower() if origin.hostname == "localhost" or (h is not None and h.is_loopback) else None
        if origin.scheme != "https" or headers.get("X-Forwarded-Proto") != "https":
            return None
        addr = _ip(fwd.split(",")[-1])
        if addr is None:
            return None
    if not any(addr in n for n in PRIVATE if n.version == addr.version):
        return None
    nets = [n for n in networks if n.version == addr.version and addr in n]
    if not nets:
        return None
    net = max(nets, key=lambda n: n.prefixlen)
    if origin.scheme == "http":
        dest = _ip(origin.hostname)
        if dest is None or dest.version != net.version or dest not in net:
            return None
    return f"{origin_raw.lower()}@{net}"


def lan_networks() -> list:
    """Networks of the Wi-Fi and Ethernet interfaces, from `ip -j addr`."""
    try:
        ifaces = json.loads(subprocess.run(["ip", "-j", "addr"], capture_output=True, text=True, timeout=5).stdout or "[]")
    except (OSError, ValueError, subprocess.SubprocessError):
        return []
    out = []
    for i in ifaces:
        name = i.get("ifname", "")
        if name == "lo" or name.startswith(("tailscale", "tun", "podman", "veth", "docker")):
            continue
        for a in i.get("addr_info", []):
            try:
                n = ipaddress.ip_network(f"{a['local']}/{a['prefixlen']}", strict=False)
            except (KeyError, ValueError):
                continue
            if n.prefixlen > 0:
                out.append(n)
    return out


class DirectShare:
    def __init__(self, clock=time.monotonic):
        self.clock = clock
        self.lock = threading.Lock()
        self.rooms: dict[str, dict] = {}
        self.visitors: dict[str, dict] = {}

    @staticmethod
    def _secret(n: int) -> str:
        return secrets.token_hex(n)

    @staticmethod
    def _matches(expected, given: str) -> bool:
        return expected is not None and hmac.compare_digest(expected.encode(), given.encode())

    def _new_id(self, entries) -> str:
        i = self._secret(16)
        while i in entries:
            i = self._secret(16)
        return i

    def handle(self, action: str, body: dict, scope_: str | None = None) -> dict:
        with self.lock:
            now = self.clock()
            for d in (self.rooms, self.visitors):
                for k in [k for k, v in d.items() if v["until"] <= now]:
                    del d[k]
            if action in LOBBY_ACTIONS:
                if scope_ is None:
                    raise Problem(403, "LAN required")
                return self._lobby(action, body, scope_, now)
            if action == "create":
                if body:
                    _invalid()
                rid, room = self._new_room(now, self._secret(32))
                return {"room": rid, "token": room["host"], "invite": room["invite"]}
            fields = {"room", "token", "description"} if action == "signal" else {"room", "token"}
            rid, token = body.get("room"), body.get("token")
            if set(body) != fields or not isinstance(rid, str) or not ROOM_ID.fullmatch(rid) \
                    or not isinstance(token, str) or not TOKEN.fullmatch(token):
                _invalid()
            room = self.rooms.get(rid)
            if room is None:
                if action == "leave" and any(v["seat"] and v["seat"]["room"] == rid and self._matches(v["seat"]["token"], token)
                                             for v in self.visitors.values()):
                    self._close(rid, now)
                    return {"ok": True}
                _missing()
            if action == "join":
                if not self._matches(room["invite"], token):
                    _missing()
                room["guest"], room["invite"] = self._secret(32), None
                return {"token": room["guest"]}
            host = self._matches(room["host"], token)
            if not host and not self._matches(room["guest"], token):
                _missing()
            if action == "poll":
                d = room["answer"] if host else room["offer"]
                return {"joined": room["guest"] is not None, "closed": room["closed"], "description": d}
            if action == "signal":
                return self._signal(room, host, body.get("description"))
            if action == "leave":
                self._close(rid, now)
                return {"ok": True}
            _missing()

    def _new_room(self, now: float, invite):
        if len(self.rooms) >= MAX_ROOMS:
            raise Problem(429, "Too many share rooms")
        rid = self._new_id(self.rooms)
        room = {"host": self._secret(32), "invite": invite, "until": now + ROOM_S, "guest": None, "offer": None, "answer": None,
                "closed": False}
        self.rooms[rid] = room
        return rid, room

    def _lobby(self, action: str, body: dict, scope_: str, now: float) -> dict:
        if action == "enter":
            kind = body.get("kind")
            if len(body) != 1 or kind not in DEVICE_KINDS:
                _invalid()
            if len(self.visitors) >= MAX_VISITORS:
                raise Problem(429, "Too many devices")
            vid = self._new_id(self.visitors)
            v = {"scope": scope_, "kind": kind, "token": self._secret(32), "until": now + PRESENCE_S, "seat": None}
            self.visitors[vid] = v
            return {"device": vid, "key": v["token"]}
        fields = {"device", "key", "peer"} if action == "connect" else {"device", "key"}
        vid, key = body.get("device"), body.get("key")
        if set(body) != fields or not isinstance(vid, str) or not ROOM_ID.fullmatch(vid) or not isinstance(key, str) \
                or not TOKEN.fullmatch(key):
            _invalid()
        v = self.visitors.get(vid)
        if v is None or v["scope"] != scope_ or not self._matches(v["token"], key):
            _missing()
        v["until"] = now + PRESENCE_S
        if action == "devices":
            return {"peers": [{"id": pid, "kind": p["kind"], "busy": p["seat"] is not None}
                              for pid, p in self.visitors.items() if pid != vid and p["scope"] == scope_],
                    "connection": self._seat_json(v["seat"])}
        if action == "connect":
            peer_id = body.get("peer")
            if not isinstance(peer_id, str) or not ROOM_ID.fullmatch(peer_id) or peer_id == vid:
                _invalid()
            if v["seat"]:
                if v["seat"]["peerId"] == peer_id:
                    return self._seat_json(v["seat"])
                _conflict()
            peer = self.visitors.get(peer_id)
            if peer is None or peer["scope"] != scope_:
                _missing()
            if peer["seat"] is not None:
                _conflict()
            rid, room = self._new_room(now, None)
            room["guest"] = self._secret(32)
            peer["seat"] = {"room": rid, "token": room["guest"], "host": False, "peerId": vid, "peerKind": v["kind"]}
            v["seat"] = {"room": rid, "token": room["host"], "host": True, "peerId": peer_id, "peerKind": peer["kind"]}
            return self._seat_json(v["seat"])
        if action == "depart":
            if v["seat"]:
                self._close(v["seat"]["room"], now)
            del self.visitors[vid]
            return {"ok": True}
        _missing()

    @staticmethod
    def _seat_json(seat) -> dict | None:
        if not seat:
            return None
        return {"room": seat["room"], "token": seat["token"], "host": seat["host"], "peer": {"id": seat["peerId"], "kind": seat["peerKind"]}}

    def _close(self, rid: str, now: float) -> None:
        for v in self.visitors.values():
            if v["seat"] and v["seat"]["room"] == rid:
                v["seat"] = None
        room = self.rooms.get(rid)
        if room and not room["closed"]:
            room.update({"closed": True, "until": min(room["until"], now + CLOSED_S), "invite": None, "offer": None, "answer": None})

    def _signal(self, room: dict, host: bool, data) -> dict:
        if not isinstance(data, dict) or set(data) != {"type", "sdp"}:
            _invalid()
        typ, sdp = data.get("type"), data.get("sdp")
        if not isinstance(typ, str) or not isinstance(sdp, str) or typ not in ("offer", "answer") or not valid_sdp(sdp):
            _invalid()
        if room["closed"] or typ != ("offer" if host else "answer") or (not host and room["offer"] is None):
            _conflict()
        key = "offer" if host else "answer"
        desc = {"type": typ, "sdp": sdp}
        if room[key] is not None and room[key] != desc:
            _conflict()
        room[key] = desc
        return {"ok": True}
