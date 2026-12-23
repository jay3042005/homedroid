"""The optional read-only "viewer" dashboard login (ViewerAccessCore in the app).

The server enforces it: a viewer session may only make the read-only GETs listed here (everything else, including
every POST but logout, terminals, files and the cluster, is refused before any handler runs), and the answers lose
logins, secrets and deployment details on the way out.
"""
import hashlib
import hmac
import json
import re
import secrets

ADMIN, VIEWER = "admin", "viewer"
WORK_QUERY = {"modules": "check", "update": "refresh"}
READ_ONLY_GET = {("status",), ("overview",), ("modules",), ("job",), ("services",), ("deploys",), ("settings",), ("update",),
                 ("session",)}
SECRET_KEY = re.compile(r"(?i)(pass(word|phrase)?|secret|token|api_?key|auth_?key|private_?key|credential)")
HARMLESS_KEYS = {"hasConnection", "hasAuthKey"}
ITERATIONS, PREFIX = 60_000, "pbkdf2-sha256"


def allowed(method: str, path: str, query: dict) -> bool:
    if not path.startswith("/api/"):
        return False
    seg = tuple(path.removeprefix("/api/").split("/"))
    if method == "POST" and seg == ("logout",):
        return True
    if method != "GET" or seg not in READ_ONLY_GET:
        return False
    return WORK_QUERY.get(seg[0]) not in query


def _job(o: dict) -> None:
    o["log"] = []


def _modules(o: dict) -> None:
    if isinstance(o.get("job"), dict):
        _job(o["job"])
    for key in ("core", "apps"):
        for m in o.get(key) or []:
            if isinstance(m, dict):
                for k in ("notice", "setupNotice", "loginSetup", "tailscale"):
                    m.pop(k, None)


def _deploys(lst: list) -> None:
    for d in lst:
        if isinstance(d, dict):
            for k in ("env", "repo", "build", "start", "hooks", "hasToken", "hasWebhookSecret", "error", "pipeline", "balanced"):
                d.pop(k, None)


def _scrub(node) -> None:
    if isinstance(node, dict):
        for k in list(node):
            if k not in HARMLESS_KEYS and SECRET_KEY.search(k):
                del node[k]
            else:
                _scrub(node[k])
    elif isinstance(node, list):
        for x in node:
            _scrub(x)


def redact(path: str, body: bytes) -> bytes | None:
    """What a viewer may see of a JSON answer; None when it isn't JSON (the answer is refused)."""
    try:
        o = json.loads(body)
    except ValueError:
        return None
    first = path.removeprefix("/api/").split("/")[0]
    if first == "overview" and isinstance(o, dict):
        if isinstance(o.get("status"), dict):
            o["status"]["role"] = VIEWER
        if isinstance(o.get("modules"), dict):
            _modules(o["modules"])
        if isinstance(o.get("deploys"), list):
            _deploys(o["deploys"])
    elif first == "status" and isinstance(o, dict):
        o["role"] = VIEWER
    elif first == "modules" and isinstance(o, dict):
        _modules(o)
    elif first == "deploys" and isinstance(o, list):
        _deploys(o)
    elif first == "job" and isinstance(o, dict):
        _job(o)
    elif first == "settings" and isinstance(o, dict):
        o.pop("viewerPasswordSet", None)
    _scrub(o)
    return json.dumps(o, separators=(",", ":")).encode()


def hash_password(password: str, salt: bytes | None = None) -> str:
    salt = salt or secrets.token_bytes(16)
    return "$".join([PREFIX, str(ITERATIONS), salt.hex(), hashlib.pbkdf2_hmac("sha256", password.encode(), salt, ITERATIONS, 32).hex()])


def verify_password(password: str, stored: str) -> bool:
    parts = (stored or "").split("$")
    if len(parts) != 4 or parts[0] != PREFIX:
        return False
    try:
        n = int(parts[1])
        salt, want = bytes.fromhex(parts[2]), bytes.fromhex(parts[3])
    except ValueError:
        return False
    if not 1 <= n <= 1_000_000 or not salt or not want:
        return False
    return hmac.compare_digest(hashlib.pbkdf2_hmac("sha256", password.encode(), salt, n, len(want)), want)


def password_error(password: str, admin: str) -> str | None:
    if not 12 <= len(password) <= 128 or any(ord(c) < 32 or ord(c) == 127 for c in password):
        return "Use 12–128 characters without control characters"
    if hmac.compare_digest(password.encode(), admin.encode()):
        return "The viewer password must differ from the admin password"
    return None
