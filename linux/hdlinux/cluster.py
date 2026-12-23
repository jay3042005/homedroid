"""Several phones as one (Cluster.kt, ClusterCore.kt): each phone runs its own modules and any phone's dashboard manages
all of them. Phones talk HTTP over mutual TLS on port 8801 and know each other by the SHA-256 fingerprint of a self-signed
certificate learned during pairing, compared by the user as a 10-digit code. The protocol matches the Android app's,
so Android and Linux phones can be in one cluster.

The server side needs pyOpenSSL (python-pyopenssl), because Python's own ssl module can't accept a certificate it has
never seen, which a phone asking to pair always has."""
from __future__ import annotations

import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import socket
import socketserver
import ssl
import threading
import time
import urllib.parse

PORT, PROTOCOL = 8801, 2
PAIR_TIMEOUT, MAX_PENDING, RATE_LIMIT, RATE_WINDOW = 180, 4, 5, 600
_ID = re.compile(r"[0-9a-f]{16}")
_FP = re.compile(r"[0-9a-f]{64}")
_HOST = re.compile(r"[0-9A-Za-z.:%-]+")
FORWARD = ["content-type", "range", "upgrade", "connection", "sec-websocket-key", "sec-websocket-version"]
RETURN = ["content-range", "accept-ranges", "content-disposition", "content-security-policy", "cache-control", "x-frame", "retry-after",
          "upgrade", "connection", "sec-websocket-accept", "x-homedroid-model", "x-homedroid-where", "x-homedroid-note"]


def clean_name(s: str) -> str:
    return "".join(c for c in str(s or "") if ord(c) >= 32 and ord(c) != 127).strip()[:40]


def valid_host(s: str) -> bool:
    return 1 <= len(s or "") <= 253 and bool(_HOST.fullmatch(s))


def is_local(s: str) -> bool:
    h = (s or "").lower()
    if h == "localhost":
        return True
    try:
        a = ipaddress.ip_address(h.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(a, ipaddress.IPv6Address) and a.ipv4_mapped:
        a = a.ipv4_mapped
    return a.is_loopback or a.is_unspecified


def pair_code(a: str, b: str) -> str:
    """The 10-digit code both phones show, from both certificate fingerprints."""
    x, y = sorted([a, b])
    h = hashlib.sha256(f"homedroid-pair-v2|{x}|{y}".encode()).digest()
    return f"{int.from_bytes(h[:8], 'big') % 10_000_000_000:010d}"


def peer_from(o: dict) -> dict | None:
    pid, fp = str(o.get("id") or ""), str(o.get("fingerprint") or "")
    if not _ID.fullmatch(pid) or not _FP.fullmatch(fp):
        return None
    addr = str(o.get("address") or "")
    try:
        port = int(o.get("port", PORT))
    except (TypeError, ValueError):
        port = PORT
    return {"id": pid, "name": clean_name(o.get("name")) or "Phone", "model": clean_name(o.get("model")), "fingerprint": fp,
            "address": addr if valid_host(addr) else "", "port": port if 1 <= port <= 65535 else PORT}


class State:
    """Who is in the cluster, and pairing requests waiting for the user (ClusterState)."""

    def __init__(self, path: str, node_id: str, self_fp: str, clock=time.time):
        self.path, self.self_fp, self.clock = path, self_fp, clock
        self.lock = threading.RLock()
        try:
            with open(path) as f:
                o = json.load(f)
        except (OSError, ValueError):
            o = {}
        self.id = node_id
        self.name = clean_name(o.get("name"))
        self.peers: dict[str, dict] = {}
        for x in o.get("peers") or []:
            p = peer_from(x) if isinstance(x, dict) else None
            if p:
                self.peers[p["id"]] = p
        self.pending: dict[str, dict] = {}  # by fingerprint
        self.attempts: dict[str, list[float]] = {}

    def save(self) -> None:
        with self.lock:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            fd = os.open(self.path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"id": self.id, "name": self.name, "peers": list(self.peers.values())}, f)
                f.flush()
                os.fsync(f.fileno())
            os.replace(self.path + ".tmp", self.path)

    def peer(self, pid: str) -> dict | None:
        return self.peers.get(pid)

    def by_fingerprint(self, fp: str | None) -> dict | None:
        return next((p for p in self.peers.values() if p["fingerprint"] == fp), None) if fp else None

    def _expire(self):
        now = self.clock()
        for k in [k for k, v in self.pending.items() if now - v["created"] > PAIR_TIMEOUT]:
            del self.pending[k]

    def request(self, peer: dict, address: str) -> str:
        """A pairing request; the code to compare. ValueError for a bad request, RuntimeError when rate limited."""
        with self.lock:
            now = self.clock()
            self._expire()
            if peer["fingerprint"] == self.self_fp or peer["id"] == self.id:
                raise ValueError("A phone can't pair with itself")
            recent = [t for t in self.attempts.get(address, []) if now - t <= RATE_WINDOW]
            self.attempts[address] = recent
            if len(recent) >= RATE_LIMIT and peer["fingerprint"] not in self.pending:
                raise RuntimeError("Too many pairing requests; try again in a few minutes")
            p = self.pending.get(peer["fingerprint"])
            if p and p["state"] == "pending":
                return p["code"]
            recent.append(now)
            while len(self.pending) >= MAX_PENDING:
                del self.pending[next(iter(self.pending))]
            code = pair_code(self.self_fp, peer["fingerprint"])
            self.pending[peer["fingerprint"]] = {"peer": peer, "code": code, "created": now, "state": "pending"}
            return code

    def pending_list(self) -> list[dict]:
        with self.lock:
            self._expire()
            return [p for p in self.pending.values() if p["state"] == "pending"]

    def request_state(self, fp: str) -> str:
        with self.lock:
            self._expire()
            if self.by_fingerprint(fp):
                return "approved"
            p = self.pending.get(fp)
            return p["state"] if p else "expired"

    def approve(self, pid: str) -> dict | None:
        with self.lock:
            self._expire()
            p = next((x for x in self.pending.values() if x["peer"]["id"] == pid and x["state"] == "pending"), None)
            if not p:
                return None
            p["state"] = "approved"
            self.add(p["peer"])
            return p["peer"]

    def reject(self, pid: str) -> bool:
        with self.lock:
            p = next((x for x in self.pending.values() if x["peer"]["id"] == pid and x["state"] == "pending"), None)
            if p:
                p["state"] = "rejected"
            return p is not None

    def add(self, p: dict) -> bool:
        with self.lock:
            if any(x["fingerprint"] == p["fingerprint"] and x["id"] != p["id"] for x in self.peers.values()):
                return False
            known = self.peers.get(p["id"])
            if known and known["fingerprint"] != p["fingerprint"]:
                return False
            self.peers[p["id"]] = p
            self.save()
            return True

    def add_members(self, members) -> list[dict]:
        added = []
        with self.lock:
            for x in members if isinstance(members, list) else []:
                p = peer_from(x) if isinstance(x, dict) else None
                if not p or p["id"] == self.id or p["fingerprint"] == self.self_fp:
                    continue
                known = self.peers.get(p["id"])
                if not known:
                    if self.add(p):
                        added.append(p)
                elif known["fingerprint"] == p["fingerprint"] and not known["address"] and p["address"]:
                    known["address"] = p["address"]
            if added:
                self.save()
        return added

    def remove(self, pid: str) -> bool:
        with self.lock:
            if self.peers.pop(pid, None) is None:
                return False
            self.save()
            return True

    def clear(self) -> None:
        with self.lock:
            self.peers.clear()
            self.save()

    def rename(self, name: str) -> None:
        with self.lock:
            self.name = clean_name(name)
            self.save()

    def seen(self, p: dict, address: str, info: dict | None = None) -> None:
        with self.lock:
            changed = False
            if valid_host(address) and not is_local(address) and address != p["address"]:
                p["address"], changed = address, True
            for k in ("name", "model"):
                v = clean_name((info or {}).get(k))
                if v and v != p[k]:
                    p[k], changed = v, True
            if changed:
                self.save()


# ---- identity and TLS ----

class Identity:
    """An EC P-256 key and a self-signed certificate, made on first use (ClusterIdentity)."""

    def __init__(self, d: str):
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        import datetime as dt
        os.makedirs(d, mode=0o700, exist_ok=True)
        self.cert_file, self.key_file = os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")
        if not (os.path.exists(self.cert_file) and os.path.exists(self.key_file)):
            key = ec.generate_private_key(ec.SECP256R1())
            name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Homedroid cluster node")])
            cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                    .serial_number(int.from_bytes(secrets.token_bytes(16), "big") >> 1)
                    .not_valid_before(dt.datetime(2020, 1, 1, tzinfo=dt.timezone.utc))
                    .not_valid_after(dt.datetime(2099, 12, 31, 23, 59, 59, tzinfo=dt.timezone.utc))
                    .sign(key, hashes.SHA256()))
            # The certificate first, so a crash never leaves a key without its certificate.
            with open(self.cert_file + ".tmp", "wb") as f:
                f.write(cert.public_bytes(serialization.Encoding.PEM))
            os.replace(self.cert_file + ".tmp", self.cert_file)
            fd = os.open(self.key_file + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "wb") as f:
                f.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
            os.replace(self.key_file + ".tmp", self.key_file)
        with open(self.cert_file, "rb") as f:
            der = x509.load_pem_x509_certificate(f.read()).public_bytes(serialization.Encoding.DER)
        self.fingerprint = hashlib.sha256(der).hexdigest()

    def client_context(self) -> ssl.SSLContext:
        # Not the system's CA trust: the server's own certificate is pinned by fingerprint after the handshake.
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(self.cert_file, self.key_file)
        return ctx


class PeerResponse:
    def __init__(self, status: int, headers: dict, body, sock, fingerprint: str):
        self.status, self.headers, self.body, self.sock, self.fingerprint = status, headers, body, sock, fingerprint

    def read(self) -> bytes:
        n = self.headers.get("content-length")
        return self.body.read(int(n)) if n and n.isdigit() else self.body.read()

    def json(self) -> dict:
        try:
            o = json.loads(self.read() or b"{}")
            return o if isinstance(o, dict) else {}
        except ValueError:
            return {"error": "invalid response"}

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


def request(identity: Identity, host: str, port: int, pin: str | None, method: str, path: str, headers: dict | None = None,
            body: bytes | None = None, stream=None, length: int = 0, timeout: float = 4, read_timeout: float = 15) -> PeerResponse:
    """HTTP/1.1 over the cluster's TLS, one request per connection (PeerHttp.request)."""
    raw = socket.create_connection((host, port), timeout)
    try:
        s = identity.client_context().wrap_socket(raw, server_hostname=None)
        der = s.getpeercert(binary_form=True)
        if not der:
            raise OSError("no server certificate")
        fp = hashlib.sha256(der).hexdigest()
        if pin and fp != pin:
            raise OSError("this is not the phone that was paired")
        s.settimeout(read_timeout or None)
        if body is not None:
            length = len(body)
        h = f"{method} {path} HTTP/1.1\r\nHost: {'[' + host + ']' if ':' in host else host}:{port}\r\n"
        for k, v in (headers or {}).items():
            if any(c in k for c in "\r\n:") or any(c in v for c in "\r\n"):
                raise ValueError("bad header")
            h += f"{k}: {v}\r\n"
        if length > 0 or method in ("POST", "PUT"):
            h += f"Content-Length: {length}\r\n"
        s.sendall((h + "\r\n").encode())
        if body:
            s.sendall(body)
        elif stream:
            stream(s)
        f = s.makefile("rb")
        line = f.readline(8192).decode("latin-1")
        try:
            status = int(line.split(" ")[1])
        except (IndexError, ValueError):
            raise OSError("bad response from the phone")
        hs = {}
        while True:
            line = f.readline(8192).decode("latin-1").rstrip("\r\n")
            if not line:
                break
            k, _, v = line.partition(":")
            hs[k.strip().lower()] = v.strip()
            if len(hs) > 64:
                raise OSError("too many headers")
        return PeerResponse(status, hs, f, s, fp)
    except Exception:
        raw.close()
        raise


def request_json(identity: Identity, p_or_host, port=None, pin=None, method="GET", path="/", body: dict | None = None,
                 timeout: float = 4, read_timeout: float = 15) -> tuple[int, dict]:
    data = json.dumps(body).encode() if body is not None else None
    with request(identity, p_or_host, port, pin, method, path, {"Content-Type": "application/json"} if data else {}, data,
                 timeout=timeout, read_timeout=read_timeout) as r:
        return r.status, r.json()


class _TlsFile(io.RawIOBase):
    """A pyOpenSSL connection as a file, for the HTTP handler."""

    def __init__(self, conn):
        self.conn = conn

    def readable(self):
        return True

    def writable(self):
        return True

    def readinto(self, b):
        from OpenSSL import SSL
        try:
            data = self.conn.recv(len(b))
        except (SSL.ZeroReturnError, SSL.SysCallError):
            return 0
        except SSL.Error as e:
            raise OSError(str(e))
        b[:len(data)] = data
        return len(data)

    def write(self, b):
        from OpenSSL import SSL
        try:
            self.conn.sendall(bytes(b))
        except SSL.Error as e:
            raise OSError(str(e))
        return len(b)


class TlsSocket:
    """Enough of a socket for socketserver and BaseHTTPRequestHandler."""

    def __init__(self, conn, sock):
        self.conn, self.sock = conn, sock

    def makefile(self, mode="rb", buffering=-1):
        raw = _TlsFile(self.conn)
        return io.BufferedReader(raw, 65536) if "r" in mode else _Writer(raw)

    def settimeout(self, t):
        _os_timeout(self.sock, t or 0)

    def setsockopt(self, *a):
        self.sock.setsockopt(*a)

    def getpeername(self):
        return self.sock.getpeername()

    def sendall(self, data):
        self.conn.sendall(data)

    def shutdown(self, how):
        try:
            self.conn.shutdown()
        except Exception:
            pass
        try:
            self.sock.shutdown(how)
        except OSError:
            pass

    def close(self):
        try:
            self.sock.close()
        except OSError:
            pass


class _Writer(io.BufferedWriter):
    def __init__(self, raw):
        super().__init__(raw, 65536)


class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
    """The cluster port: TLS that asks every client for its certificate and accepts any, with the fingerprint checked
    per request by the handler."""
    daemon_threads = True
    allow_reuse_address = True
    address_family = socket.AF_INET6

    def __init__(self, addr, handler, identity: Identity):
        from OpenSSL import SSL
        self.ctx = SSL.Context(SSL.TLS_SERVER_METHOD)
        self.ctx.set_min_proto_version(SSL.TLS1_2_VERSION)
        self.ctx.use_certificate_file(identity.cert_file)
        self.ctx.use_privatekey_file(identity.key_file)
        self.ctx.set_verify(SSL.VERIFY_PEER | SSL.VERIFY_FAIL_IF_NO_PEER_CERT, lambda conn, cert, errno, depth, ok: True)
        try:
            super().__init__(addr, handler, bind_and_activate=False)
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:  # no IPv6 on this system: IPv4 only
            self.address_family = socket.AF_INET
            super().__init__(("0.0.0.0", addr[1]), handler, bind_and_activate=False)
        try:
            self.server_bind()
            self.server_activate()
        except Exception:
            self.server_close()
            raise

    def get_request(self):
        from OpenSSL import SSL
        sock, addr = self.socket.accept()
        # pyOpenSSL needs a blocking socket: a Python timeout makes it non-blocking, so time out at the OS level instead.
        sock.settimeout(None)
        _os_timeout(sock, 10)
        conn = SSL.Connection(self.ctx, sock)
        conn.set_accept_state()
        try:
            conn.do_handshake()
        except SSL.Error:
            sock.close()
            raise OSError("TLS handshake failed")
        cert = conn.get_peer_certificate()
        fp = None
        if cert is not None:
            from cryptography.hazmat.primitives import serialization
            fp = hashlib.sha256(cert.to_cryptography().public_bytes(serialization.Encoding.DER)).hexdigest()
        _os_timeout(sock, 120)
        wrapped = TlsSocket(conn, sock)
        wrapped.peer_fingerprint = fp
        return wrapped, addr

    def handle_error(self, request, client_address):
        pass


class Cluster:
    def __init__(self, app, d: str):
        self.app = app
        self.identity = Identity(d)
        self.state = State(os.path.join(d, "state.json"), app.node_id, self.identity.fingerprint)
        self.outgoing: dict | None = None
        self.server: Server | None = None
        self.cached: tuple[float, list] | None = None
        self.error: str | None = None

    @property
    def name(self) -> str:
        return self.state.name or socket.gethostname()

    def self_json(self) -> dict:
        from . import VERSION, device
        return {"id": self.state.id, "name": self.name, "model": device.model(), "version": VERSION, "protocol": PROTOCOL, "port": PORT}

    def self_member(self) -> dict:
        from . import device
        ips = device.ipv4s()
        return {**self.self_json(), "fingerprint": self.identity.fingerprint, "address": ips[0] if ips else ""}

    def start(self, handler_cls, port: int = PORT) -> None:
        try:
            self.server = Server(("::", port), type("ClusterHandler", (handler_cls,), {"app": self.app}), self.identity)
        except Exception as e:
            self.error = str(e)
            return
        threading.Thread(target=self.server.serve_forever, name="cluster", daemon=True).start()

    def async_call(self, fn) -> None:
        threading.Thread(target=lambda: _quiet(fn), daemon=True).start()

    # ---- the cluster port (called by the handler with the client's fingerprint) ----

    def handle(self, h, fp: str | None, path: str, body: bytes):
        """"api" to let the handler serve /api/… for this peer (h.peer set); otherwise the answer was sent."""
        if not fp:
            return h.error(403, "A certificate is required")
        if h.command == "GET" and path == "/cluster/hello":
            return h.json(self.self_json())
        if path == "/cluster/pair":
            if h.command == "POST":
                # The phone has a public IPv6 address: only phones on the home network or the tailnet may ask to join.
                from .features import private_source
                addr = h.client_address[0]
                try:
                    a = ipaddress.ip_address(addr.split("%", 1)[0])
                    a = a.ipv4_mapped or a if a.version == 6 else a
                    tailnet = a.version == 4 and a in ipaddress.ip_network("100.64.0.0/10")
                except ValueError:
                    tailnet = False
                if not (private_source(addr) or tailnet):
                    return h.error(403, "Pair from the same network or tailnet")
                return self.pair_request(h, fp, body)
            if h.command == "GET":
                s = self.state.request_state(fp)
                o = {"state": s}
                if s == "approved":
                    o["members"] = [p for p in self.state.peers.values() if p["fingerprint"] != fp]
                return h.json(o)
        peer = self.state.by_fingerprint(fp)
        if not peer:
            return h.error(403, "This phone isn't in the cluster")
        self.state.seen(peer, h.client_address[0])
        h.peer = peer
        if h.command == "POST" and path == "/cluster/members":
            added = self.state.add_members(_json(body).get("members"))
            if added:
                self.app.jobs.line(f"Cluster: {peer['name']} added {', '.join(p['name'] for p in added)}")
            return h.json({"ok": True})
        if h.command == "POST" and path == "/cluster/remove":
            rid = _json(body).get("id")
            self.state.clear() if rid == self.state.id else self.state.remove(str(rid))
            return h.json({"ok": True})
        if path.startswith("/api/"):
            first = path[5:].split("/", 1)[0]
            if first in ("nodes", "cluster", "login", "logout"):
                return h.error(403, "Not available between phones")
            return "api"
        return h.error(404, "no such endpoint")

    def pair_request(self, h, fp: str, body: bytes):
        from . import VERSION
        b = _json(body)
        if b.get("protocol") != PROTOCOL:
            return h.error(409, f"Update both phones to the same Homedroid version first (this one runs {VERSION})")
        if self.state.by_fingerprint(fp):
            return h.json({**self.self_json(), "state": "approved"})
        remote = h.client_address[0]
        peer = peer_from({"id": b.get("id"), "name": b.get("name"), "model": b.get("model"), "fingerprint": fp,
                          "address": "" if is_local(remote) else remote.removeprefix("::ffff:"), "port": b.get("port", PORT)})
        if not peer:
            return h.error(400, "Invalid pairing request")
        try:
            code = self.state.request(peer, remote)
        except RuntimeError as e:
            return h.error(429, str(e))
        except ValueError as e:
            return h.error(400, str(e))
        self.app.jobs.line(f"Cluster: {peer['name']} ({peer['address']}) asks to join, code {code}. Approve it on the Cluster page "
                           "only if the other dashboard shows the same code.")
        return h.json({**self.self_json(), "state": "pending", "code": code})

    # ---- pairing from the dashboard ----

    def pair(self, host: str, port: int) -> tuple[int, dict]:
        if not valid_host(host) or not 1 <= port <= 65535:
            return 400, {"error": "Enter the other phone's address, like 192.168.1.20"}
        try:
            with request(self.identity, host, port, None, "POST", "/cluster/pair", {"Content-Type": "application/json"},
                         json.dumps(self.self_json()).encode()) as r:
                st, reply, fp = r.status, r.json(), r.fingerprint
        except Exception as e:
            return 502, {"error": f"Couldn't reach Homedroid at {host}:{port}. Is its server running on the same network? ({e or type(e).__name__})"}
        if st != 200:
            return st, {"error": reply.get("error", "The other phone refused")}
        if fp == self.identity.fingerprint:
            return 400, {"error": "That's this phone"}
        o = {"address": host, "port": port, "id": reply.get("id", ""), "name": reply.get("name", ""), "model": reply.get("model", ""),
             # Computed here, not taken from the reply: only matches the other screen if nobody is in between.
             "code": pair_code(self.identity.fingerprint, fp), "state": "waiting", "started": int(time.time() * 1000)}
        self.outgoing = o
        if reply.get("state") == "approved":
            self.finish_pairing(o, fp, [])
        else:
            threading.Thread(target=self.wait_for_approval, args=(o, host, port, fp), daemon=True).start()
        return 200, o

    def wait_for_approval(self, o: dict, host: str, port: int, fp: str) -> None:
        deadline = time.time() + PAIR_TIMEOUT
        while self.outgoing is o and time.time() < deadline:
            time.sleep(2)
            try:
                st, reply = request_json(self.identity, host, port, fp, "GET", "/cluster/pair")
            except Exception:
                continue  # the other phone may be switching networks
            s = reply.get("state") if st == 200 else "failed"
            if s == "approved":
                return self.finish_pairing(o, fp, reply.get("members"))
            if s in ("rejected", "expired"):
                o["state"] = s
                return
        if self.outgoing is o:
            o["state"] = "expired"

    def finish_pairing(self, o: dict, fp: str, members) -> None:
        p = peer_from({**o, "fingerprint": fp})
        if not p or not self.state.add(p):
            o.update({"state": "failed", "error": "That phone's identity conflicts with another member"})
            return
        self.state.add_members(members)
        o["state"] = "approved"
        self.app.jobs.line(f"Cluster: paired with {p['name']}")
        self.announce()

    def announce(self) -> None:
        """Tells every member about every other member, so a new phone is known everywhere."""
        peers = list(self.state.peers.values())
        body = {"members": [self.self_member()] + peers}
        for p in peers:
            self.async_call(lambda p=p: request_json(self.identity, p["address"], p["port"], p["fingerprint"], "POST", "/cluster/members", body))

    def approve(self, pid: str) -> bool:
        if not self.state.approve(pid):
            return False
        self.announce()
        return True

    def remove(self, pid: str) -> bool:
        if not self.state.peer(pid):
            return False
        for p in list(self.state.peers.values()):
            self.async_call(lambda p=p: request_json(self.identity, p["address"], p["port"], p["fingerprint"], "POST", "/cluster/remove", {"id": pid}))
        self.state.remove(pid)
        return True

    def leave(self) -> None:
        peers = list(self.state.peers.values())
        self.state.clear()
        for p in peers:
            self.async_call(lambda p=p: request_json(self.identity, p["address"], p["port"], p["fingerprint"], "POST", "/cluster/remove",
                                                     {"id": self.state.id}))

    def peer_stream(self, p: dict, path: str, read_timeout: float = 120) -> PeerResponse:
        """GET [path] on [p] with its body left to read (an app's archive)."""
        return request(self.identity, p["address"], p["port"], p["fingerprint"], "GET", path, read_timeout=read_timeout)

    def peer_json(self, p: dict, method: str, path: str, body: dict | None = None, read_timeout: float = 30) -> tuple[int, dict]:
        return request_json(self.identity, p["address"], p["port"], p["fingerprint"], method, path, body, read_timeout=read_timeout)

    # ---- the dashboard's view ----

    def members(self) -> list[dict]:
        if self.cached and time.time() - self.cached[0] < 2:
            return self.cached[1]
        from concurrent.futures import ThreadPoolExecutor
        peers = list(self.state.peers.values())

        def one(p):
            try:
                st, s = request_json(self.identity, p["address"], p["port"], p["fingerprint"], "GET", "/api/status", timeout=3, read_timeout=6)
                if st != 200:
                    raise OSError(s.get("error", f"status {st}"))
                self.state.seen(p, p["address"], {**(s.get("node") or {}), "model": s.get("model")})
                o = {"online": True, "status": s}
            except Exception as e:
                o = {"online": False, "error": str(e) or type(e).__name__}
            return {**o, "id": p["id"], "name": p["name"], "model": p["model"], "address": p["address"], "port": p["port"],
                    "fingerprint": p["fingerprint"][:16]}
        with ThreadPoolExecutor(8) as pool:
            out = list(pool.map(one, peers))
        self.cached = (time.time(), out)
        return out

    def json(self) -> dict:
        from . import device
        now = time.time()
        return {"self": {**self.self_json(), "fingerprint": self.identity.fingerprint[:16], "ips": device.ipv4s()},
                "members": self.members(),
                "pending": [{**{k: v for k, v in p["peer"].items() if k != "fingerprint"}, "code": p["code"],
                             "expiresIn": int(PAIR_TIMEOUT - (now - p["created"]))} for p in self.state.pending_list()],
                "outgoing": self.outgoing, "discovering": False, "discovered": [], "error": self.error}

    def route(self, method: str, seg: list[str], body: dict) -> tuple[int, object]:
        if method == "GET" and not seg:
            return 200, self.json()
        if method != "POST":
            return 404, {"error": "No such cluster endpoint"}
        if seg == ["discover"]:
            return 200, {"ok": True}  # no network discovery here yet: pair by address
        if seg == ["pair"]:
            m = re.fullmatch(r"\[?([0-9A-Za-z.:%-]+?)]?(?::(\d{1,5}))?", str(body.get("address") or "").strip())
            if not m:
                return 400, {"error": "Enter the other phone's address, like 192.168.1.20"}
            return self.pair(m.group(1), int(m.group(2) or PORT))
        if seg == ["pair", "cancel"]:
            self.outgoing = None
            return 200, {"ok": True}
        if len(seg) == 3 and seg[0] == "requests" and seg[2] in ("approve", "reject"):
            ok = self.approve(seg[1]) if seg[2] == "approve" else self.state.reject(seg[1])
            return (200, {"ok": True}) if ok else (404, {"error": "That request expired; ask again from the other phone"})
        if len(seg) == 3 and seg[0] == "members" and seg[2] == "remove":
            return (200, {"ok": True}) if self.remove(seg[1]) else (404, {"error": "No such phone in the cluster"})
        if seg == ["leave"]:
            self.leave()
            return 200, {"ok": True}
        if seg == ["name"]:
            name = clean_name(body.get("name"))
            if not name:
                return 400, {"error": "Enter a name"}
            self.state.rename(name)
            return 200, {"ok": True}
        return 404, {"error": "No such cluster endpoint"}

    # ---- forwarding the browser to another phone ----

    def proxy(self, h, pid: str, rest: list[str], query: str, body: bytes):
        """/api/nodes/<id>/<rest> → /api/<rest> on that phone, streamed both ways (WebSockets too)."""
        p = self.state.peer(pid)
        if not p:
            return h.error(404, "That phone isn't in the cluster")
        if not p["address"]:
            return h.error(502, f"{p['name']}'s address isn't known yet")
        path = "/api/" + "/".join(urllib.parse.quote(x, safe="") for x in rest) + (f"?{query}" if query else "")
        headers = {k: h.headers[k] for k in FORWARD if h.headers.get(k)}
        ws = (h.headers.get("Upgrade") or "").lower() == "websocket"
        length = 0 if ws else int(h.headers.get("Content-Length") or 0)
        stream = None
        if not ws and length and not body:  # a streamed upload: copy it as it arrives
            def stream(s, left=length):
                while left > 0:
                    chunk = h.rfile.read(min(left, 1 << 16))
                    if not chunk:
                        raise OSError("upload cut off")
                    s.sendall(chunk)
                    left -= len(chunk)
        try:
            res = request(self.identity, p["address"], p["port"], p["fingerprint"], h.command, path, headers,
                          body if body else None, stream, length if stream else 0, read_timeout=0 if ws else 120)
        except Exception as e:
            return h.error(502, f"{p['name']} isn't reachable right now ({e or type(e).__name__})")
        self.state.seen(p, p["address"])
        h.close_connection = True
        h.send_response(res.status)
        for k in RETURN:
            if k in res.headers:
                h.send_header("-".join(w.capitalize() for w in k.split("-")), res.headers[k])
        if res.status == 101 and ws:
            h.end_headers()
            h.wfile.flush()
            return self.pipe(h, res)
        h.send_header("Content-Type", res.headers.get("content-type", "application/octet-stream"))
        n = res.headers.get("content-length")
        if n:
            h.send_header("Content-Length", n)
        h.end_headers()
        with res:
            left = int(n) if n and n.isdigit() else None
            try:
                while left is None or left > 0:
                    chunk = res.body.read1(1 << 16) if hasattr(res.body, "read1") else res.body.read(1 << 16)
                    if not chunk:
                        break
                    h.wfile.write(chunk)
                    if left is None:
                        h.wfile.flush()  # answers without a length (AI) go on piece by piece
                    else:
                        left -= len(chunk)
                h.wfile.flush()
            except OSError:
                pass

    def pipe(self, h, res):
        def up():
            try:
                while True:
                    b = h.rfile.read1(1 << 16)
                    if not b:
                        break
                    res.sock.sendall(b)
            except OSError:
                pass
            res.close()
        t = threading.Thread(target=up, daemon=True)
        t.start()
        try:
            while True:
                b = res.body.read1(1 << 16)
                if not b:
                    break
                h.wfile.write(b)
                h.wfile.flush()
        except OSError:
            pass
        res.close()
        t.join(2)


def _os_timeout(sock, seconds: float) -> None:
    import struct
    tv = struct.pack("ll", int(seconds), int((seconds % 1) * 1_000_000))
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVTIMEO, tv)
    sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDTIMEO, tv)


def _json(body: bytes) -> dict:
    try:
        o = json.loads(body or b"{}")
        return o if isinstance(o, dict) else {}
    except ValueError:
        return {}


def _quiet(fn):
    try:
        fn()
    except Exception:
        pass
