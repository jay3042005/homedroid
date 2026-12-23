"""First-run admin login for apps whose first visitor becomes the administrator (AppAuth.kt, AppAuthCore.kt),
and the "finish setup" notice (SetupNoticeCore.kt).

Audiobookshelf starts behind audiobookshelf-bootstrap.cjs on a private Unix socket in its config folder
(config/.setup/s.sock) until an admin exists. The dashboard creates that admin over the socket, then the helper
opens the normal port. Credentials are never logged or echoed.
"""
from __future__ import annotations

import json
import os
import re
import socket
import sqlite3
import threading
import time
import urllib.request

KIND_AUDIOBOOKSHELF = "audiobookshelf"
STATE_FILE = ".homedroid-auth-state"
PROMOTE_FILE = ".homedroid-promote-now"
SETUP_DIR = ".setup"
SETUP_SOCKET = "s.sock"
AUDIOBOOKSHELF_DB = "absdatabase.sqlite"
NOTICE_MARKER = ".setup-notice-dismissed"
MAX_REPLY = 64 * 1024
_lock = threading.Lock()


# ---- the "finish setup" notice ----

def notice_visible(declared: bool, installed: bool, data_dir: str) -> bool:
    return declared and installed and not os.path.exists(os.path.join(data_dir, NOTICE_MARKER))


def dismiss_notice(data_dir: str) -> None:
    os.makedirs(data_dir, exist_ok=True)
    with open(os.path.join(data_dir, NOTICE_MARKER), "w") as f:
        f.write("1")


# ---- status ----

def read_state(config_dir: str) -> str | None:
    try:
        with open(os.path.join(config_dir, STATE_FILE)) as f:
            return f.read().strip().lower() or None
    except OSError:
        return None


def db_has_root_user(db: str) -> bool | None:
    if not os.path.isfile(db):
        return False
    try:
        with open(db, "rb") as f:
            if not f.read(16).startswith(b"SQLite format 3\x00"):
                return False
        con = sqlite3.connect(f"file:{db}?mode=ro", uri=True, timeout=2)
        try:
            return con.execute("SELECT 1 FROM users WHERE type = 'root' LIMIT 1").fetchone() is not None
        finally:
            con.close()
    except sqlite3.OperationalError as e:
        return False if "no such table" in str(e).lower() else None
    except (OSError, sqlite3.Error):
        return None


def status(config_dir: str, root_user=db_has_root_user) -> dict | None:
    """{"pending": True, "localOnly": True} while no admin exists, else None. Fails closed without a database."""
    db = os.path.join(config_dir, AUDIOBOOKSHELF_DB)
    if not os.path.isfile(db):
        return {"pending": True, "localOnly": True}
    st = read_state(config_dir)
    if st == "configured":
        return None
    if st == "pending":
        return {"pending": True, "localOnly": True}
    return None if root_user(db) is True else {"pending": True, "localOnly": True}


def validate(username: str, password: str, confirm: str | None) -> str | None:
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in username):
        return "Username contains invalid control characters"
    user = username.strip()
    if not user:
        return "Enter a username"
    if len(user) > 64:
        return "Username must be 64 characters or fewer"
    if not password:
        return "Enter a password"
    if len(password) < 8:
        return "Use a password of at least 8 characters"
    if len(password) > 128:
        return "Password must be 128 characters or fewer"
    if any(ord(c) < 0x20 or ord(c) == 0x7F for c in password):
        return "Password contains invalid control characters"
    if confirm is not None and password != confirm:
        return "Passwords do not match"
    return None


def sanitize_error(body: str) -> str | None:
    s = re.sub(r"[\x00-\x1f\x7f]+", "", re.sub(r"[\r\n\t]+", " ", body or "")).strip()
    if not s or s.lower().startswith(("<!doctype", "<html")) or "<html" in s.lower():
        return None
    return s[:200].strip() or None


def parse_status(body: str) -> bool | None:
    """Audiobookshelf's GET /status isInit, or None for an unexpected answer."""
    try:
        o = json.loads(body)
    except ValueError:
        return None
    if not isinstance(o, dict) or not isinstance(o.get("isInit"), bool):
        return None
    if o.get("app") not in (None, KIND_AUDIOBOOKSHELF):
        return None
    return o["isInit"]


# ---- transports ----

def parse_reply(raw: bytes) -> tuple[int, str] | None:
    head, sep, body = raw.partition(b"\r\n\r\n")
    if not sep:
        head, sep, body = raw.partition(b"\n\n")
        if not sep:
            return None
    lines = head.decode("latin-1").splitlines()
    m = re.fullmatch(r"HTTP/1\.[01]\s+(\d{3})(?:\s.*)?", lines[0] if lines else "")
    if not m:
        return None
    headers = {}
    for line in lines[1:]:
        if ":" not in line:
            return None
        k, v = line.split(":", 1)
        headers[k.strip().lower()] = v.strip()
    if "chunked" in headers.get("transfer-encoding", "").lower():
        out, pos = b"", 0
        while True:
            end = body.find(b"\n", pos)
            if end < 0:
                return None
            try:
                n = int(body[pos:end].split(b";")[0].strip(), 16)
            except ValueError:
                return None
            pos = end + 1
            if n == 0:
                break
            out += body[pos:pos + n]
            pos += n
            pos += 2 if body[pos:pos + 2] == b"\r\n" else 1
        body = out
    elif "content-length" in headers:
        try:
            n = int(headers["content-length"])
        except ValueError:
            return None
        if n < 0 or len(body) < n:
            return None
        body = body[:n]
    return int(m.group(1)), body.decode("utf-8", "replace")


def unix_transport(config_dir: str):
    def request(method: str, path: str, body: str | None):
        setup = os.path.join(config_dir, SETUP_DIR)
        sock_path = os.path.join(setup, SETUP_SOCKET)
        if any(os.path.islink(p) for p in (config_dir, setup, sock_path)) or not os.path.exists(sock_path) \
                or os.path.isdir(sock_path):
            raise OSError("Setup socket unavailable")
        data = (body or "").encode()
        head = f"{method} {path} HTTP/1.1\r\nHost: localhost\r\nConnection: close\r\nAccept: application/json\r\n"
        if body is not None:
            head += f"Content-Type: application/json; charset=utf-8\r\nContent-Length: {len(data)}\r\n"
        with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as s:
            s.settimeout(10)
            s.connect(sock_path)
            s.sendall(head.encode("latin-1") + b"\r\n" + data)
            raw = b""
            while chunk := s.recv(4096):
                raw += chunk
                if len(raw) > MAX_REPLY:
                    raise OSError("Setup socket response too large")
        r = parse_reply(raw)
        if r is None:
            raise OSError("Malformed HTTP reply from setup socket")
        return r
    return request


def tcp_transport(port: int):
    def request(method: str, path: str, body: str | None):
        req = urllib.request.Request(f"http://127.0.0.1:{port}{path}", method=method,
                                     data=body.encode() if body is not None else None,
                                     headers={"Accept": "application/json", "Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, r.read(MAX_REPLY).decode("utf-8", "replace")
        except urllib.error.HTTPError as e:
            return e.code, e.read(MAX_REPLY).decode("utf-8", "replace")
    return request


def _status_ok(transport) -> bool | None:
    try:
        code, body = transport("GET", "/status", None)
    except OSError:
        return None
    return parse_status(body) if 200 <= code < 300 else None


def setup_login(config_dir: str, name: str, port: int, username: str, password: str, confirm: str | None,
                setup=None, lan=None, timeout: float = 10, poll: float = 0.2, restart=lambda: None) -> tuple[int, dict]:
    err = validate(username, password, confirm)
    if err:
        return 400, {"error": err}
    setup = setup or unix_transport(config_dir)
    lan = lan or tcp_transport(port)
    with _lock:
        try:
            code, body = setup("GET", "/status", None)
        except OSError:
            if (read_state(config_dir) == "configured" and os.path.isfile(os.path.join(config_dir, AUDIOBOOKSHELF_DB))) \
                    or _status_ok(lan) is True:
                return 409, {"error": f"{name} login is already configured"}
            return 503, {"error": f"Couldn't reach {name}; wait until it is running and try again"}
        if not 200 <= code < 300:
            return 503, {"error": f"Couldn't reach {name} (HTTP {code})"}
        is_init = parse_status(body)
        if is_init is None:
            return 502, {"error": f"Received an unexpected response from {name}"}
        if is_init:
            return 409, {"error": f"{name} login is already configured"}
        payload = json.dumps({"newRoot": {"username": username.strip(), "password": password}})
        try:
            code, body = setup("POST", "/init", payload)
        except OSError:
            return 503, {"error": f"Couldn't reach {name} to create the admin account"}
        if 400 <= code < 500:
            return 400, {"error": sanitize_error(body) or f"{name} rejected the login settings"}
        if not 200 <= code < 300:
            if _status_ok(setup) is True:
                return 409, {"error": f"{name} login is already configured"}
            return 502, {"error": sanitize_error(body) or f"{name} couldn't save login settings (HTTP {code})"}
        try:
            with open(os.path.join(config_dir, PROMOTE_FILE), "w") as f:
                f.write("1\n")
        except OSError:
            pass
        deadline = time.monotonic() + timeout
        configured = read_state(config_dir) == "configured"
        while not configured and time.monotonic() < deadline:
            time.sleep(poll)
            configured = read_state(config_dir) == "configured"
        ready = False
        if not configured:
            restart()
        else:
            while True:
                if _status_ok(lan) is True:
                    ready = True
                    break
                if time.monotonic() >= deadline:
                    break
                time.sleep(poll)
        return 200, {"ok": True, "configured": configured, "exposedToLan": ready, "ready": ready}
