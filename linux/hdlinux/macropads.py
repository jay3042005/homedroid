"""Desktop & MacroPads (DesktopLink.kt, DesktopCore.kt, MacroPads.kt, MacroPadsCore.kt, MacroLookCore.kt, MacroAssets.kt):
the deck of buttons in the dashboard, paired computers running Homedroid Desktop that carry out its actions, HTTP
buttons run by the phone, and the deck's images and fonts. The phone's webcam for the desktop isn't available here."""
from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import queue
import re
import secrets
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor

from . import device

VERSION = 2
KINDS = ["hotkey", "key", "text", "media", "open", "launch", "command", "mouse", "sequence", "page", "profile", "back", "http"]
MEDIA_KEYS = ["play_pause", "next", "previous", "stop", "volume_up", "volume_down", "mute"]
LOCAL_KINDS = {"page", "profile", "back", "http"}
NAMED_KEYS = {"ctrl", "shift", "alt", "meta", "enter", "tab", "escape", "space", "backspace", "delete", "up", "down", "left", "right",
              "home", "end", "pageup", "pagedown", "printscreen"}
_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
_HEX = re.compile(r"#[0-9a-fA-F]{6}")
_ASSET = re.compile(r"a-[a-z0-9]{6,32}")
FAMILIES = ["system", "sans", "serif", "mono", "rounded", "condensed", "custom"]
BACKGROUNDS = ["color", "gradient", "image", "oled"]
POSITIONS = ["below", "inside", "none"]
ALIGNS = ["center", "start", "end"]
GROUPS = {"bg": {"type", "color", "colors", "angle", "image", "blur", "dim"},
          "font": {"family", "custom", "weight", "scale", "position", "color", "upper"},
          "key": {"radius", "gap", "border", "borderColor", "glow", "shadow", "gradient", "color"},
          "icon": {"size", "tint"}}
ASSET_MAX_BYTES, ASSET_MAX_FILES, EXPORT_CAP = 1 << 20, 40, 1_500_000
PRE_AUTH_BODY = 4096
MAX_COMPUTERS, MAX_CODE_FAILURES = 8, 10
THEMES = [
    ('studio', 'Studio', '{"bg":{"type":"gradient","colors":["#1B2230","#0E121A"],"angle":180},"font":{"family":"system","weight":500},"key":{"radius":20,"gap":6,"border":1,"gradient":true,"shadow":30},"icon":{"size":30}}'),
    ('neon', 'Neon', '{"bg":{"type":"color","color":"#07040F"},"font":{"family":"mono","weight":700,"color":"#E0FFFF","upper":true,"scale":90},"key":{"radius":14,"gap":8,"border":2,"borderColor":"#00F0FF","glow":70,"gradient":false,"color":"#120B22"},"icon":{"size":32,"tint":"#00F0FF"}}'),
    ('minimal', 'Minimal', '{"bg":{"type":"color","color":"#F4F4F2"},"font":{"family":"sans","weight":400,"color":"#222222"},"key":{"radius":12,"gap":10,"border":1,"borderColor":"#DDDDDD","gradient":false,"shadow":20,"color":"#FFFFFF"},"icon":{"size":28,"tint":"#222222"}}'),
    ('paper', 'Paper', '{"bg":{"type":"color","color":"#F1E7D0"},"font":{"family":"serif","weight":500,"color":"#4A3B22"},"key":{"radius":8,"gap":8,"border":2,"borderColor":"#C9B48A","gradient":false,"shadow":15,"color":"#FBF4E4"},"icon":{"size":28,"tint":"#6B5330"}}'),
    ('oled', 'OLED', '{"bg":{"type":"oled"},"font":{"family":"system","weight":500,"color":"#EDEDED"},"key":{"radius":28,"gap":8,"border":1,"borderColor":"#262626","gradient":false,"color":"#0B0B0B"},"icon":{"size":30}}'),
    ('sunset', 'Sunset', '{"bg":{"type":"gradient","colors":["#FF7E5F","#FEB47B","#6A3093"],"angle":135},"font":{"family":"rounded","weight":600,"color":"#FFFFFF"},"key":{"radius":26,"gap":8,"border":0,"gradient":false,"shadow":40,"color":"#2B1630"},"icon":{"size":32}}'),
    ('ocean', 'Ocean', '{"bg":{"type":"gradient","colors":["#0F2027","#203A43","#2C5364"],"angle":90},"font":{"family":"condensed","weight":500,"color":"#E6F6FF"},"key":{"radius":18,"gap":6,"border":1,"borderColor":"#4FA3C7","gradient":true,"glow":20,"color":"#16384A"},"icon":{"size":30,"tint":"#9BDCF5"}}'),
]


def is_key(v) -> bool:
    if not isinstance(v, str):
        return False
    return v in NAMED_KEYS or bool(re.fullmatch(r"f([1-9]|1[0-9]|2[0-4])", v)) or (len(v) == 1 and ord(v) >= 32 and ord(v) != 127 and not 0xD800 <= ord(v) <= 0xDFFF)


def _string(o: dict, k: str, mx: int, empty: bool = False) -> str:
    v = o.get(k)
    if not isinstance(v, str) or len(v) > mx or (not empty and not v.strip()):
        raise ValueError(f"{k} must be {0 if empty else 1}–{mx} characters")
    return v


def _int(o: dict, k: str, lo: int, hi: int, default: int | None = None) -> int:
    if k not in o and default is not None:
        return default
    n = o.get(k)
    if isinstance(n, bool) or not isinstance(n, (int, float)) or n != int(n) or not lo <= int(n) <= hi:
        raise ValueError(f"{k} must be {lo}–{hi}")
    return int(n)


def _opt_string(o, k, mx):
    if o.get(k) is not None:
        _string(o, k, mx, True)


def _bool(o, k):
    if k in o and not isinstance(o[k], bool):
        raise ValueError(f"{k} must be true or false")


def _id(o, k) -> str:
    v = _string(o, k, 64)
    if not _ID.fullmatch(v):
        raise ValueError(f"Invalid {k}")
    return v


def _target(o):
    if o.get("computer") is not None:
        _id(o, "computer")


def http_url(v: str) -> str:
    u = urllib.parse.urlsplit(v)
    if (u.scheme or "").lower() not in ("http", "https") or not u.hostname or u.username or u.password:
        raise ValueError("Use an http or https URL without embedded credentials")
    return v


def validate_action(a: dict, depth: int = 0) -> None:
    if depth > 3:
        raise ValueError("Sequences may be nested at most three levels")
    if not isinstance(a, dict):
        raise ValueError("action must be an object")
    _target(a)
    _int(a, "delayMs", 0, 10_000, 0)
    kind = _string(a, "kind", 16)
    if kind == "hotkey":
        keys = a.get("keys")
        if not isinstance(keys, list) or not 1 <= len(keys) <= 8:
            raise ValueError("Use 1–8 keys")
        if len(set(map(str, keys))) != len(keys) or not all(is_key(k) for k in keys):
            raise ValueError("Invalid or repeated hotkey")
    elif kind == "key":
        if not is_key(_string(a, "key", 32)):
            raise ValueError("Unknown key")
        _int(a, "repeat", 1, 100, 1)
    elif kind == "text":
        _string(a, "text", 8192, True)
    elif kind == "media":
        if _string(a, "key", 32) not in MEDIA_KEYS:
            raise ValueError("Unknown media key")
    elif kind == "open":
        _string(a, "target", 2048)
    elif kind == "launch":
        _string(a, "path", 2048)
        args = a.get("args", [])
        if not isinstance(args, list) or len(args) > 32 or not all(isinstance(x, str) and len(x) <= 2048 for x in args):
            raise ValueError("Invalid launch arguments")
    elif kind == "command":
        _string(a, "command", 8192)
        _bool(a, "shell")
    elif kind == "mouse":
        act = _string(a, "action", 16)
        if act == "move":
            _int(a, "x", -100000, 100000)
            _int(a, "y", -100000, 100000)
        elif act == "scroll":
            _int(a, "dy", -10000, 10000)
        elif act not in ("click", "right_click"):
            raise ValueError("Unknown mouse action")
    elif kind == "sequence":
        steps = a.get("steps")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
            raise ValueError("Use 1–32 sequence steps")
        for s in steps:
            if not isinstance(s, dict) or s.get("kind") in LOCAL_KINDS or s.get("computer") is not None:
                raise ValueError("Sequence steps must be desktop actions on the same computer")
            validate_action(s, depth + 1)
        count = 0

        def walk(o):
            nonlocal count
            count += 1
            if count > 64:
                raise ValueError("Sequence is too large")
            if o.get("kind") == "sequence":
                for s in o["steps"]:
                    walk(s)
        walk(a)
    elif kind == "page":
        _id(a, "page")
    elif kind == "profile":
        _id(a, "profile")
    elif kind == "back":
        pass
    elif kind == "http":
        if _string(a, "method", 8) not in ("GET", "POST", "PUT", "PATCH", "DELETE", "HEAD"):
            raise ValueError("Unknown HTTP method")
        http_url(_string(a, "url", 2048))
        _opt_string(a, "body", 65536)
    else:
        raise ValueError("Unknown action kind")


def _color(o, k):
    if o.get(k) is not None and not (isinstance(o[k], str) and _HEX.fullmatch(o[k])):
        raise ValueError(f"{k} must be #RRGGBB")


def _range(o, k, lo, hi):
    if o.get(k) is not None:
        n = o[k]
        if isinstance(n, bool) or not isinstance(n, (int, float)) or n != int(n) or not lo <= int(n) <= hi:
            raise ValueError(f"{k} must be {lo}–{hi}")


def _choice(o, k, values):
    if o.get(k) is not None and o[k] not in values:
        raise ValueError(f"{k} must be one of {', '.join(values)}")


def _flag(o, k):
    if o.get(k) is not None and not isinstance(o[k], bool):
        raise ValueError(f"{k} must be true or false")


def _asset(o, k, kind, exists):
    if o.get(k) is None:
        return
    if not isinstance(o[k], str) or not _ASSET.fullmatch(o[k]):
        raise ValueError(f"{k} must be an asset id")
    if not exists(o[k], kind):
        raise ValueError(f"Unknown {kind} asset {o[k]}")


def validate_look(look: dict, exists=lambda i, k: True) -> None:
    if not isinstance(look, dict):
        raise ValueError("look must be an object")
    for k in look:
        if k != "theme" and k not in GROUPS:
            raise ValueError(f"Unknown look section: {k}")
    if look.get("theme") is not None and not (isinstance(look["theme"], str) and 1 <= len(look["theme"]) <= 24):
        raise ValueError("theme must be 1–24 characters")
    for name, allowed in GROUPS.items():
        g = look.get(name)
        if g is None:
            continue
        if not isinstance(g, dict):
            raise ValueError(f"{name} must be an object")
        for k in g:
            if k not in allowed:
                raise ValueError(f"Unknown {name} option: {k}")
    g = look.get("bg")
    if isinstance(g, dict):
        _choice(g, "type", BACKGROUNDS)
        _color(g, "color")
        _range(g, "blur", 0, 25)
        _range(g, "dim", 0, 90)
        _range(g, "angle", 0, 315)
        if g.get("angle") is not None and int(g["angle"]) % 45:
            raise ValueError("angle must be a multiple of 45")
        if g.get("colors") is not None:
            c = g["colors"]
            if not isinstance(c, list):
                raise ValueError("colors must be a list")
            if not 2 <= len(c) <= 3:
                raise ValueError("Use 2–3 gradient colors")
            if not all(isinstance(x, str) and _HEX.fullmatch(x) for x in c):
                raise ValueError("Gradient colors must be #RRGGBB")
        _asset(g, "image", "image", exists)
        if g.get("type") == "gradient" and not isinstance(g.get("colors"), list):
            raise ValueError("A gradient needs 2–3 colors")
        if g.get("type") == "image" and g.get("image") is None:
            raise ValueError("Choose an image for the background")
    g = look.get("font")
    if isinstance(g, dict):
        _choice(g, "family", FAMILIES)
        _color(g, "color")
        _flag(g, "upper")
        _choice(g, "position", POSITIONS)
        _range(g, "weight", 100, 900)
        _range(g, "scale", 50, 200)
        if g.get("weight") is not None and int(g["weight"]) % 100:
            raise ValueError("weight must be 100, 200 … 900")
        _asset(g, "custom", "font", exists)
        if g.get("family") == "custom" and g.get("custom") is None:
            raise ValueError("Import a font file to use a custom font")
    g = look.get("key")
    if isinstance(g, dict):
        for k, hi in (("radius", 40), ("gap", 24), ("border", 6), ("glow", 100), ("shadow", 100)):
            _range(g, k, 0, hi)
        _color(g, "borderColor")
        _color(g, "color")
        _flag(g, "gradient")
    g = look.get("icon")
    if isinstance(g, dict):
        _range(g, "size", 16, 64)
        _color(g, "tint")


def _appearance(o, required, exists):
    if required or "label" in o:
        _string(o, "label", 80, True)
    _opt_string(o, "icon", 40)
    _opt_string(o, "emoji", 32)
    for k in ("color", "textColor"):
        if k in o and not _HEX.fullmatch(_string(o, k, 7)):
            raise ValueError(f"{k} must be #RRGGBB")
    _range(o, "textSize", 6, 40)
    _choice(o, "align", ALIGNS)
    _asset(o, "image", "image", exists)


def validate(model: dict, exists=lambda i, k: True) -> dict:
    """Migrates a v1 deck to the current schema in place, then checks it strictly."""
    if len(json.dumps(model)) > 524288:
        raise ValueError("Deck exceeds 512 KB")
    v = model.get("version")
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v) or not 1 <= int(v) <= VERSION:
        raise ValueError(f"version must be 1–{VERSION}")
    model["version"] = VERSION
    if model.get("look") is not None:
        validate_look(model["look"], exists)
    profiles = model.get("profiles")
    if not isinstance(profiles, list) or not 1 <= len(profiles) <= 16:
        raise ValueError("Use 1–16 profiles")
    ids, profile_ids, links = set(), set(), []
    for p in profiles:
        if not isinstance(p, dict):
            raise ValueError("profiles must be objects")
        pid = _id(p, "id")
        if pid in ids:
            raise ValueError("IDs must be unique")
        ids.add(pid)
        profile_ids.add(pid)
        _string(p, "name", 80)
        if p.get("look") is not None:
            validate_look(p["look"], exists)
        rows, cols = _int(p, "rows", 2, 6), _int(p, "cols", 2, 8)
        pages = p.get("pages")
        if not isinstance(pages, list) or not 1 <= len(pages) <= 16:
            raise ValueError("Use 1–16 pages")
        page_ids = set()
        for page in pages:
            pg = _id(page, "id")
            if pg in ids:
                raise ValueError("IDs must be unique")
            ids.add(pg)
            page_ids.add(pg)
            _string(page, "name", 80)
            if page.get("look") is not None:
                validate_look(page["look"], exists)
            buttons = page.get("buttons")
            if not isinstance(buttons, list) or len(buttons) > rows * cols:
                raise ValueError("Too many buttons for the grid")
            cells = set()
            for b in buttons:
                bid = _id(b, "id")
                if bid in ids:
                    raise ValueError("IDs must be unique")
                ids.add(bid)
                r, c = _int(b, "row", 0, rows - 1), _int(b, "col", 0, cols - 1)
                if (r, c) in cells:
                    raise ValueError("Two buttons occupy the same cell")
                cells.add((r, c))
                _appearance(b, True, exists)
                _target(b)
                _bool(b, "disabled")
                if "toggle" in b:
                    if not isinstance(b["toggle"], dict):
                        raise ValueError("toggle must be an object")
                    _appearance(b["toggle"], False, exists)
                validate_action(b.get("action"))
                links.append((b["action"], page_ids))
    for a, pages in links:
        if a.get("kind") == "page" and a["page"] not in pages:
            raise ValueError("Page link must refer to a page in this profile")
        if a.get("kind") == "profile" and a["profile"] not in profile_ids:
            raise ValueError("Unknown profile link")
    return model


def starter() -> dict:
    buttons = []

    def add(label, icon, a, color="#285A78", disabled=False):
        i = len(buttons)
        buttons.append({"id": f"b-{i + 1}", "row": i // 5, "col": i % 5, "label": label, "icon": icon, "color": color, "textColor": "#FFFFFF",
                        "action": a, "disabled": disabled})
    media = lambda k: {"kind": "media", "key": k}
    hotkey = lambda *k: {"kind": "hotkey", "keys": list(k)}
    add("Play / pause", "play", media("play_pause"))
    add("Previous", "previous", media("previous"))
    add("Next", "next", media("next"))
    add("Mute mic", "mic-off", hotkey("ctrl", "shift", "m"), "#67509B")
    buttons[3]["toggle"] = {"label": "Unmute mic", "icon": "mic", "color": "#A53E54"}
    add("Screenshot", "screenshot", {"kind": "key", "key": "printscreen"})
    add("Volume down", "volume-down", media("volume_down"))
    add("Volume up", "volume-up", media("volume_up"))
    add("Mute", "volume-mute", media("mute"))
    add("Lock screen", "lock", hotkey("meta", "l"), "#67509B")
    add("Browser", "browser", {"kind": "open", "target": "https://example.com"})
    add("Copy", "copy", hotkey("ctrl", "c"))
    add("Paste", "paste", hotkey("ctrl", "v"))
    add("Undo", "undo", hotkey("ctrl", "z"))
    add("Redo", "redo", hotkey("ctrl", "shift", "z"))
    add("Home Assistant", "light", {"kind": "http", "method": "POST", "url": "http://homeassistant.local:8123/api/webhook/REPLACE_ME", "body": ""},
        "#806331", True)
    return {"version": VERSION, "profiles": [{"id": "p-default", "name": "Everyday", "rows": 3, "cols": 5,
                                              "pages": [{"id": "pg-1", "name": "Main", "buttons": buttons}]}]}


def themes_json() -> list[dict]:
    return [{"id": i, "name": n, "look": {**json.loads(j), "theme": i}} for i, n, j in THEMES]


# ---- assets ----

def asset_extension(kind: str, b: bytes) -> str | None:
    if kind == "image":
        if b[:3] == b"\xff\xd8\xff" and len(b) > 3:
            return "jpg"
        if b[:4] == b"\x89PNG" and len(b) > 4:
            return "png"
        if b[:4] == b"RIFF" and b[8:12] == b"WEBP":
            return "webp"
        return None
    if kind == "font":
        if (b[:4] == b"\x00\x01\x00\x00" or b[:4] == b"true") and len(b) > 4:
            return "ttf"
        if b[:4] == b"OTTO" and len(b) > 4:
            return "otf"
    return None


MIMES = {"jpg": "image/jpeg", "png": "image/png", "webp": "image/webp", "ttf": "font/ttf", "otf": "font/otf"}


class Assets:
    def __init__(self, d: str):
        self.dir = d
        self.lock = threading.Lock()

    def files(self) -> list[str]:
        try:
            return [n for n in os.listdir(self.dir) if not n.endswith(".name") and _ASSET.fullmatch(n.rsplit(".", 1)[0])]
        except OSError:
            return []

    def file(self, aid: str) -> str | None:
        if not _ASSET.fullmatch(aid or ""):
            return None
        n = next((n for n in self.files() if n.rsplit(".", 1)[0] == aid), None)
        return os.path.join(self.dir, n) if n else None

    def kind(self, aid: str) -> str | None:
        f = self.file(aid)
        return None if not f else ("font" if f.rsplit(".", 1)[1] in ("ttf", "otf") else "image")

    def has(self, aid: str, kind: str) -> bool:
        return self.kind(aid) == kind

    def mime(self, aid: str) -> str:
        f = self.file(aid)
        return MIMES.get(f.rsplit(".", 1)[1], "application/octet-stream") if f else "application/octet-stream"

    def put(self, kind: str, data: bytes, name: str = "") -> str:
        if not data or len(data) > ASSET_MAX_BYTES:
            raise ValueError("Files must be 1 byte–1 MB")
        ext = asset_extension(kind, data)
        if not ext:
            raise ValueError("Use a .ttf or .otf font file" if kind == "font" else "Use a JPEG, PNG or WebP image" if kind == "image"
                             else "kind must be image or font")
        with self.lock:
            if len(self.files()) >= ASSET_MAX_FILES:
                raise ValueError("Too many images and fonts; remove unused ones first")
            os.makedirs(self.dir, exist_ok=True)
            aid = "a-" + secrets.token_hex(8)
            with open(os.path.join(self.dir, f"{aid}.{ext}"), "wb") as f:
                f.write(data)
            n = name.strip()[:40]
            if n:
                with open(os.path.join(self.dir, f"{aid}.name"), "w") as f:
                    f.write(n)
            return aid

    def delete(self, aid: str) -> None:
        for p in (self.file(aid), os.path.join(self.dir, f"{aid}.name")):
            if p and os.path.exists(p):
                os.remove(p)

    def describe(self, path: str) -> dict:
        aid, ext = os.path.basename(path).rsplit(".", 1)
        try:
            with open(os.path.join(self.dir, f"{aid}.name")) as f:
                name = f.read()
        except OSError:
            name = ""
        return {"id": aid, "kind": "font" if ext in ("ttf", "otf") else "image", "bytes": os.path.getsize(path), "name": name}

    def list(self) -> list[dict]:
        return [self.describe(os.path.join(self.dir, n)) for n in sorted(self.files())]

    def prune(self, model: dict) -> None:
        """Deletes assets the deck doesn't use; files under 10 minutes old stay for a save that is on its way."""
        text, cutoff = json.dumps(model), time.time() - 600
        for n in self.files():
            aid = n.rsplit(".", 1)[0]
            if f'"{aid}"' not in text and os.path.getmtime(os.path.join(self.dir, n)) < cutoff:
                self.delete(aid)


# ---- the desktop link ----

def token() -> str:
    return secrets.token_hex(32)


def token_hash(t: str) -> str:
    return hashlib.sha256(t.encode()).hexdigest()


class Pairing:
    """A 6-digit code for 5 minutes; 5 wrong tries a minute per client, and 10 wrong tries end a code."""

    def __init__(self, now=time.time, generate=lambda: f"{secrets.randbelow(1_000_000):06d}"):
        self.now, self.generate = now, generate
        self.code, self.expires, self.code_failures = None, 0.0, 0
        self.failures: dict[str, list[float]] = {}
        self.lock = threading.Lock()

    def issue(self) -> dict:
        with self.lock:
            self.code, self.expires, self.code_failures = self.generate(), self.now() + 300, 0
            return {"code": self.code, "expires": int(self.expires * 1000)}

    @staticmethod
    def client_key(addr: str) -> str:
        import ipaddress
        try:
            ip = ipaddress.ip_address(addr.split("%", 1)[0])
        except ValueError:
            return addr
        if ip.version == 6 and not ip.ipv4_mapped:
            return "v6:" + ip.packed[:8].hex()  # one subscriber's /64
        return addr

    def consume(self, addr: str, attempt: str) -> int:
        with self.lock:
            t, key = self.now(), self.client_key(addr)
            self.failures = {k: [x for x in v if t - x < 60] for k, v in self.failures.items()}
            self.failures = {k: v for k, v in self.failures.items() if v}
            mine = self.failures.get(key)
            if (mine and len(mine) >= 5) or (mine is None and len(self.failures) >= 1024):
                return 429
            if self.code_failures >= MAX_CODE_FAILURES:
                self.code = None
            if self.code and t < self.expires and hmac.compare_digest(self.code.encode(), str(attempt).encode()):
                self.code = None
                return 200
            self.failures.setdefault(key, []).append(t)
            if self.code:
                self.code_failures += 1
                if self.code_failures >= MAX_CODE_FAILURES:
                    self.code = None
            return 403


class Stream:
    def __init__(self):
        self.queue: queue.Queue = queue.Queue(32)
        self.active = True


class DesktopLink:
    def __init__(self, state_dir: str):
        self.file = os.path.join(state_dir, "desktop.json")
        self.lock = threading.RLock()
        self.pairing = Pairing()
        self.streams: dict[str, Stream] = {}
        self.pending: dict[str, tuple[str, float, Future]] = {}
        self.computers: dict[str, dict] = {}
        if os.path.exists(self.file):
            # A damaged store isn't silently replaced, so no credentials come back from elsewhere.
            with open(self.file) as f:
                for c in json.load(f)["computers"][:MAX_COMPUTERS]:
                    self.computers[c["id"]] = c
        self.phone_id = self._phone_id(state_dir)
        threading.Thread(target=self._expire_loop, name="desktop-acks", daemon=True).start()

    @staticmethod
    def _phone_id(state_dir: str) -> str:
        p = os.path.join(state_dir, "desktop-phone-id")
        try:
            with open(p) as f:
                return f.read().strip()
        except OSError:
            import uuid
            v = str(uuid.uuid4())
            with open(p, "w") as f:
                f.write(v)
            return v

    def save(self) -> None:
        with self.lock:
            fd = os.open(self.file + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as f:
                json.dump({"version": 1, "computers": list(self.computers.values())}, f)
            os.replace(self.file + ".tmp", self.file)

    def public(self, c: dict) -> dict:
        s = self.streams.get(c["id"])
        return {"id": c["id"], "name": c["name"], "os": c["os"], "online": bool(s and s.active), "lastSeen": c.get("lastSeen", 0)}

    def list(self) -> list[dict]:
        with self.lock:
            return [self.public(c) for c in self.computers.values()]

    def remove(self, cid: str) -> bool:
        with self.lock:
            c = self.computers.pop(cid, None)
            if not c:
                return False
            try:
                self.save()
            except OSError:
                self.computers[cid] = c
                raise
            s = self.streams.get(cid)
            if s:
                s.active = False
            self._disconnect(cid)
            return True

    def authenticate(self, auth: str | None) -> str | None:
        if not auth or not auth.startswith("Bearer "):
            return None
        t = auth[7:]
        if not re.fullmatch(r"[0-9a-fA-F]{64}", t):
            return None
        h = token_hash(t)
        match = None
        with self.lock:
            for c in self.computers.values():  # no early exit: every slot is compared
                if hmac.compare_digest(h, c["tokenHash"]):
                    match = c
            if match:
                match["lastSeen"] = int(time.time() * 1000)
            return match["id"] if match else None

    def pair(self, client: str, body: dict) -> tuple[int, dict]:
        name, os_name, version = body.get("name"), body.get("os"), body.get("version")
        if not (isinstance(name, str) and name.strip() and len(name) <= 80 and os_name in ("windows", "linux", "macos")
                and isinstance(version, str) and len(version) <= 40):
            return 400, {"error": "Invalid pairing request"}
        with self.lock:
            st = self.pairing.consume(client, str(body.get("code") or ""))
            if st != 200:
                return st, {"error": "Too many attempts; wait one minute" if st == 429 else "That code is wrong or expired"}
            if len(self.computers) >= MAX_COMPUTERS:
                return 409, {"error": "Eight computers are paired; remove one first"}
            import uuid
            t, cid = token(), f"c-{uuid.uuid4()}"
            self.computers[cid] = {"id": cid, "name": name, "os": os_name, "version": version, "tokenHash": token_hash(t),
                                   "lastSeen": int(time.time() * 1000)}
            try:
                self.save()
            except OSError:
                del self.computers[cid]
                raise
            return 200, {"token": t, "computerId": cid, "phone": device.model(), "phoneId": self.phone_id}

    # ---- acknowledgements: only the receiving computer may answer, within 10 seconds ----

    def _expire_loop(self):
        while True:
            time.sleep(0.25)
            now = time.monotonic()
            with self.lock:
                for aid in [a for a, p in self.pending.items() if p[1] <= now]:
                    self.pending.pop(aid)[2].set_result("Computer did not respond within 10 seconds")

    def _disconnect(self, cid: str):
        for aid in [a for a, p in self.pending.items() if p[0] == cid]:
            self.pending.pop(aid)[2].set_result("Computer disconnected")

    def ack(self, cid: str, body: dict) -> tuple[int, dict]:
        ok = body.get("ok")
        if not isinstance(ok, bool) or not isinstance(body.get("id"), str):
            return 400, {"error": "Invalid acknowledgement"}
        err = None if ok else str(body.get("error") or "Action failed")[:512]
        with self.lock:
            p = self.pending.get(body["id"])
            if not p or p[0] != cid:
                return 404, {"error": "Unknown or expired action"}
            del self.pending[body["id"]]
            p[2].set_result("Computer did not respond within 10 seconds" if time.monotonic() >= p[1] else err)
        return 200, {"ok": True}

    def send(self, action: dict, target: str | None) -> Future:
        """Done when every chosen computer has acknowledged; its result is an error or None."""
        import uuid
        done: Future = Future()
        with self.lock:
            ids = [target] if target else [k for k, s in self.streams.items() if s.active]
            if not ids or any(not (self.streams.get(i) and self.streams[i].active) for i in ids):
                done.set_result("Computer is offline; open Homedroid Desktop")
                return done
            if len(self.pending) + len(ids) > 256:
                done.set_result("Too many pending actions; try again shortly")
                return done
            futures = []
            for cid in ids:
                aid = f"a-{uuid.uuid4()}"
                fut: Future = Future()
                self.pending[aid] = (cid, time.monotonic() + 10, fut)
                futures.append(fut)
                wire = {k: v for k, v in action.items() if k != "computer"}
                try:
                    self.streams[cid].queue.put_nowait({"type": "action", "id": aid, "action": wire})
                except queue.Full:
                    self.pending.pop(aid)
                    fut.set_result("Computer action queue is full")

        def collect():
            results = [f.result() for f in futures]
            done.set_result(next((r for r in results if r), None))
        threading.Thread(target=collect, daemon=True).start()
        return done

    def events(self, h, cid: str) -> None:
        """The computer's long-lived NDJSON stream of actions, as chunked HTTP; the newest stream of a computer wins."""
        with self.lock:
            old = self.streams.get(cid)
            if old:
                old.active = False
            s = Stream()
            self.streams[cid] = s
        valid = lambda: s.active and cid in self.computers
        h.close_connection = True
        h.send_response(200)
        h.send_header("Content-Type", "application/x-ndjson")
        h.send_header("Transfer-Encoding", "chunked")
        h.send_header("Cache-Control", "no-store")
        h.end_headers()

        def chunk(o):
            data = (json.dumps(o) + "\n").encode()
            h.wfile.write(f"{len(data):x}\r\n".encode() + data + b"\r\n")
            h.wfile.flush()
        try:
            chunk({"type": "hello", "computerId": cid})
            while valid():
                try:
                    nxt = s.queue.get(timeout=15)
                except queue.Empty:
                    nxt = {"type": "ping"}
                if not valid():
                    break
                if nxt.get("type") == "action":
                    with self.lock:
                        p = self.pending.get(nxt["id"])
                        if not p or p[0] != cid or time.monotonic() >= p[1]:
                            continue
                chunk(nxt)
                with self.lock:
                    if cid in self.computers:
                        self.computers[cid]["lastSeen"] = int(time.time() * 1000)
            h.wfile.write(b"0\r\n\r\n")
        except OSError:
            pass
        finally:
            with self.lock:
                s.active = False
                if self.streams.get(cid) is s:
                    del self.streams[cid]
                    self._disconnect(cid)
                try:
                    self.save()
                except OSError:
                    pass

    def handle(self, h, path: str, body: bytes):
        """/desktop/v1/…: pairing with a code, then everything with the computer's own token."""
        if path == "/desktop/v1/pair":
            if h.command != "POST":
                return h.error(405, "Use POST")
            if len(body) > PRE_AUTH_BODY:
                return h.error(413, "Request body is too large")
            try:
                b = json.loads(body or b"{}")
                assert isinstance(b, dict)
            except (ValueError, AssertionError):
                return h.error(400, "Send JSON")
            st, out = self.pair(h.client_address[0], b)
            return h.json(out, st)
        cid = self.authenticate(h.headers.get("Authorization"))
        if not cid:
            return h.error(401, "Pair again")
        if h.command == "GET" and path == "/desktop/v1/hello":
            return h.json({"phone": device.model(), "computerId": cid, "cameras": [], "features": ["macros"]})
        if h.command == "GET" and path == "/desktop/v1/events":
            return self.events(h, cid)
        if h.command == "POST" and path == "/desktop/v1/ack":
            try:
                b = json.loads(body or b"{}")
            except ValueError:
                return h.error(400, "Send JSON")
            st, out = self.ack(cid, b if isinstance(b, dict) else {})
            return h.json(out, st)
        if path.startswith("/desktop/v1/webcam"):
            return h.error(409, "The phone's camera isn't available on the Linux version")
        return h.error(404, "No such desktop endpoint")


class MacroPads:
    def __init__(self, state_dir: str, desktop: DesktopLink):
        self.file = os.path.join(state_dir, "macropads.json")
        self.desktop = desktop
        self.assets = Assets(os.path.join(state_dir, "macropad-assets"))
        self.lock = threading.Lock()
        self.workers = ThreadPoolExecutor(2, thread_name_prefix="macro-http")
        if os.path.exists(self.file):
            with open(self.file) as f:
                self.model = validate(json.load(f), self.assets.has)
        else:
            self.model = starter()
            self.save(self.model)

    def read(self) -> dict:
        with self.lock:
            return json.loads(json.dumps(self.model))

    def save(self, value: dict) -> None:
        copy = json.loads(json.dumps(value))
        copy.pop("computers", None)
        validate(copy, self.assets.has)
        with self.lock:
            with open(self.file + ".tmp", "w") as f:
                json.dump(copy, f, indent=2)
            os.replace(self.file + ".tmp", self.file)
            self.model = copy
        self.assets.prune(copy)

    def press(self, profile: str, page: str, button: str) -> tuple[str | None, dict | None]:
        doc = self.read()
        p = next((x for x in doc["profiles"] if x["id"] == profile), None)
        if not p:
            return "Unknown profile", None
        pg = next((x for x in p["pages"] if x["id"] == page), None)
        if not pg:
            return "Unknown page", None
        b = next((x for x in pg["buttons"] if x["id"] == button), None)
        if not b:
            return "Unknown button", None
        if b.get("disabled"):
            return "Configure this button and enable it in the editor first", None
        a = b["action"]
        if a["kind"] in ("page", "profile", "back"):
            return None, a
        if a["kind"] == "http":
            try:
                return self.workers.submit(self.request, a).result(timeout=12), None
            except Exception as e:
                return str(e) or "HTTP request failed", None
        target = b.get("computer") or a.get("computer")
        try:
            return self.desktop.send(a, target).result(timeout=12), None
        except Exception as e:
            return str(e) or "Action failed", None

    @staticmethod
    def request(a: dict) -> str | None:
        class NoRedirect(urllib.request.HTTPRedirectHandler):  # a redirect could change the target or method the user set
            def redirect_request(self, *x, **k):
                return None
        data = a.get("body") or None
        method = a["method"]
        req = urllib.request.Request(http_url(a["url"]), method=method,
                                     data=data.encode() if data and method not in ("GET", "HEAD") else None,
                                     headers={"Content-Type": "application/json; charset=utf-8"} if data else {})
        try:
            with urllib.request.build_opener(NoRedirect).open(req, timeout=8) as r:
                return None if 200 <= r.status < 300 else f"HTTP {r.status}"
        except urllib.error.HTTPError as e:
            return f"HTTP {e.code}"
        except OSError as e:
            return str(getattr(e, "reason", e)) or "HTTP request failed"

    def handle(self, h, method: str, seg: list[str], body: bytes, query: dict):
        """/api/macropads/… for the dashboard's deck and editor."""
        def body_json():
            o = json.loads(body or b"{}")
            if not isinstance(o, dict):
                raise ValueError("Expected a JSON object")
            return o
        try:
            if method == "GET" and not seg:
                return h.json({**self.read(), "computers": self.desktop.list()})
            if method == "PUT" and not seg:
                self.save(body_json())
                return h.json({"ok": True})
            if method == "POST" and seg == ["press"]:
                b = body_json()
                err, nav = self.press(str(b.get("profile")), str(b.get("page")), str(b.get("button")))
                if err:
                    return h.error(409, err)
                return h.json({"ok": True, **({"navigation": nav} if nav else {})})
            if method == "GET" and seg == ["themes"]:
                return h.json(themes_json())
            if method == "GET" and seg == ["assets"]:
                return h.json(self.assets.list())
            if method == "POST" and seg == ["assets"]:
                aid = self.assets.put((query.get("kind") or [""])[0], body, (query.get("name") or [""])[0])
                return h.json(self.assets.describe(self.assets.file(aid)))
            if len(seg) == 2 and seg[0] == "assets":
                f = self.assets.file(seg[1])
                if not f:
                    return h.error(404, "No such image or font")
                if method == "GET":
                    with open(f, "rb") as fh:
                        return h.send(200, fh.read(), self.assets.mime(seg[1]), {"Cache-Control": "private, max-age=3600", "X-Content-Type-Options": "nosniff"})
                if method == "DELETE":
                    if f'"{seg[1]}"' in json.dumps(self.read()):
                        return h.error(409, "This file is used by the deck; remove it from the look first")
                    self.assets.delete(seg[1])
                    return h.json({"ok": True})
                return h.error(405, "Use GET or DELETE")
        except ValueError as e:
            return h.error(400, str(e))
        return h.error(404, "No such MacroPads endpoint")


import urllib.error  # noqa: E402
