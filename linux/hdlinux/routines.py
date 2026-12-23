"""Scheduled AI tasks (Routines.kt, RoutinesCore.kt): at set times a routine reads its sources (news feeds, web pages,
the weather, this phone's health, unread email), has a model summarize them, and delivers the result: kept in the
Briefs inbox, pushed with ntfy or Telegram, or read aloud with espeak-ng. Routines only read: email is opened with
EXAMINE and BODY.PEEK, so nothing is marked as read, and it goes to a cloud model only if the routine allows it."""
from __future__ import annotations

import base64
import datetime as dt
import json
import os
import queue
import re
import shutil
import socket
import ssl
import subprocess
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET

from . import device

DEFAULT_ARTICLES, DEFAULT_CHARS, MAX_PROMPT, MIN_TIMEOUT, MAX_TIMEOUT = 12, 400, 4000, 30, 1800
DEFAULT_SYSTEM = "You write short personal briefings from the material given. Use only that material and say when something is missing."
DEFAULT_FORMAT = "Write plain text: short paragraphs or bullet points, no tables."
DEFAULT_INTERMEDIATE = "You condense source material for a personal briefing. Keep names, numbers and dates. Use only what is given."
LEGACY_TOTAL, UNKNOWN_CONTEXT_TOTAL, RESERVED_TOKENS, CHARS_PER_TOKEN = 12000, 48000, 1200, 3
USER_AGENT = "Homedroid/0.9 (+https://github.com/sudiptacmd/homedroid)"
_TIME = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


# ---- schedule ----

def schedule_from(o: dict) -> dict:
    kind = o.get("type") or "daily"
    if kind not in ("daily", "weekdays", "interval"):
        raise ValueError("Pick when it runs")
    m = _TIME.fullmatch(str(o.get("time") or "07:00"))
    if not m:
        raise ValueError("Enter a time like 07:00")
    try:
        hours = int(o.get("hours", 3))
    except (TypeError, ValueError):
        hours = 0
    if kind == "interval" and not 1 <= hours <= 24:
        raise ValueError("Run every 1 to 24 hours")
    return {"type": kind, "time": f"{int(m.group(1)):02d}:{m.group(2)}", "hours": hours}


def next_run(s: dict, after: dt.datetime) -> dt.datetime:
    """The first run strictly after [after] (a timezone-aware time)."""
    if s["type"] == "interval":
        return (after + dt.timedelta(hours=s["hours"])).replace(second=0, microsecond=0)
    h, m = map(int, s["time"].split(":"))
    t = after.replace(hour=h, minute=m, second=0, microsecond=0)
    while t <= after or (s["type"] == "weekdays" and t.weekday() >= 5):
        t = (t + dt.timedelta(days=1)).replace(hour=h, minute=m)
    return t


# ---- briefing options and material ----

def options_from(o: dict | None) -> dict:
    if not o:
        o = {}

    def num(key, default, message, ok):
        v = o.get(key)
        if v is None:
            return default
        try:
            v = int(v) if not isinstance(v, float) or v.is_integer() else None
        except (TypeError, ValueError):
            v = None
        if v is None or not ok(v):
            raise ValueError(message)
        return v

    def prompt(key, label):
        v = str(o.get(key) or "").strip()
        if len(v) > MAX_PROMPT:
            raise ValueError(f"{label} can be up to {MAX_PROMPT} characters")
        if any(ord(c) < 32 and c not in "\n\r\t" for c in v):
            raise ValueError(f"{label} has invalid characters")
        return v
    return {"maxArticles": num("maxArticles", DEFAULT_ARTICLES, "Use 1 to 50 articles per feed", lambda v: 1 <= v <= 50),
            "maxChars": num("maxChars", DEFAULT_CHARS, "Use 200 to 20000 characters per article", lambda v: 200 <= v <= 20000),
            "skipIntermediate": bool(o.get("skipIntermediate")), "systemPrompt": prompt("systemPrompt", "The prompt"),
            "intermediatePrompt": prompt("intermediatePrompt", "The summary prompt"),
            "timeoutSec": num("timeoutSec", 0, "Use a timeout of 30 seconds to 30 minutes", lambda v: v == 0 or MIN_TIMEOUT <= v <= MAX_TIMEOUT)}


def is_default(o: dict) -> bool:
    return (o["maxArticles"] == DEFAULT_ARTICLES and o["maxChars"] == DEFAULT_CHARS and not o["skipIntermediate"]
            and not o["systemPrompt"] and not o["intermediatePrompt"] and o["timeoutSec"] == 0)


def final_system(o: dict, now: str) -> str:
    return f"{DEFAULT_SYSTEM} Now is {now}. {DEFAULT_FORMAT}" if not o["systemPrompt"] else f"{o['systemPrompt']} Now is {now}."


def plan_of(o: dict, context_tokens: int | None) -> dict:
    if is_default(o):
        return {"summarizeAbove": 2500, "summarizeInput": 9000, "perSection": 3000, "total": LEGACY_TOTAL, "fair": False}
    total = max(2000, (context_tokens - RESERVED_TOKENS) * CHARS_PER_TOKEN) if context_tokens else UNKNOWN_CONTEXT_TOTAL
    return {"summarizeAbove": max(2500, o["maxChars"]), "summarizeInput": min(total, 30000), "perSection": total, "total": total, "fair": True}


def fit(texts: list[str], total: int) -> list[str]:
    if sum(map(len, texts)) <= total:
        return texts
    limits = [0] * len(texts)
    left = max(0, total)
    open_ = sorted(range(len(texts)), key=lambda i: len(texts[i]))
    while open_:
        share = left // len(open_)
        i = open_[0]
        if len(texts[i]) <= share:
            limits[i] = len(texts[i])
            left -= len(texts[i])
            open_.pop(0)
        else:
            for j in open_:
                limits[j] = share
            break
    return [t[:limits[i]] for i, t in enumerate(texts)]


def material(sections: list[tuple[str, str]], plan: dict) -> str:
    headers = [f"## {t}\n" for t, _ in sections]
    texts = (fit([x for _, x in sections], plan["total"] - sum(len(h) + 2 for h in headers)) if plan["fair"]
             else [x[:plan["perSection"]] for _, x in sections])
    return "\n\n".join(h + t for h, t in zip(headers, texts))[:plan["total"]]


# ---- readers ----

ENTITIES = {"amp": "&", "lt": "<", "gt": ">", "quot": '"', "apos": "'", "nbsp": " ", "#39": "'", "mdash": "—", "ndash": "–",
            "hellip": "…", "rsquo": "’", "lsquo": "‘", "rdquo": "”", "ldquo": "“"}


def clean(s: str) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def html_text(s: str) -> str:
    h = s or ""
    m = re.search(r"(?is)<(article|main)\b[^>]*>(.*?)</\1>", h)
    if m:
        h = m.group(2)
    h = re.sub(r"(?is)<(script|style|noscript|svg|nav|header|footer|form|aside|template)\b.*?</\1>", " ", h)
    h = re.sub(r"(?is)<!--.*?-->", " ", h)
    h = re.sub(r"(?i)<(br|/p|/div|/li|/h[1-6]|/tr)\b[^>]*>", "\n", h)
    h = re.sub(r"<[^>]*>", " ", h)

    def ent(m):
        e = m.group(1)
        try:
            if e.startswith("#x"):
                return chr(int(e[2:], 16))
            if e.startswith("#"):
                n = int(e[1:])
                return chr(n) if 1 <= n <= 0x10FFFF else m.group(0)
        except ValueError:
            return m.group(0)
        return ENTITIES.get(e, m.group(0))
    h = re.sub(r"&(#x[0-9a-fA-F]+|#\d+|[a-zA-Z]+);", ent, h)
    lines = [re.sub(r"[ \t\u00a0]+", " ", x).strip() for x in h.splitlines()]
    return "\n".join(x for x in lines if x)


def title(html: str) -> str:
    m = re.search(r"(?is)<title[^>]*>(.*?)</title>", html or "")
    return clean(html_text(m.group(1))) if m else ""


def feed(xml: bytes, limit: int = DEFAULT_ARTICLES, summary_chars: int = DEFAULT_CHARS) -> list[dict]:
    """Items of an RSS 2.0 or Atom feed; [] if it isn't one. No DOCTYPEs: no entity tricks."""
    if b"<!doctype" in xml[:2048].lower():
        return []
    try:
        root = ET.fromstring(xml)
    except ET.ParseError:
        return []
    local = lambda e: e.tag.rsplit("}", 1)[-1] if isinstance(e.tag, str) else ""
    ns = lambda e: e.tag[1:].split("}", 1)[0] if isinstance(e.tag, str) and e.tag.startswith("{") else ""

    def text(e, name, namespace=None):
        for c in e.iter():
            if c is not e and local(c) == name and (namespace is None or namespace in ns(c)):
                return "".join(c.itertext()).strip()
        return ""
    items = [e for e in root.iter() if local(e) == "item"] or [e for e in root.iter() if local(e) == "entry"]
    out = []
    for e in items[:limit]:
        link = ""
        for c in e:
            if local(c) == "link":
                link = (c.text or "").strip() or c.get("href", "")
                break
        short = clean(html_text(text(e, "description") or text(e, "summary") or text(e, "content")))
        if summary_chars > DEFAULT_CHARS:
            full = clean(html_text(text(e, "encoded", "purl.org/rss/1.0/modules/content")))
            if len(full) > len(short):
                short = full
        out.append({"title": clean(text(e, "title")), "link": link, "summary": short[:summary_chars],
                    "date": text(e, "pubDate") or text(e, "updated") or text(e, "published")})
    return out


WEATHER = {0: "clear sky", 1: "mainly clear", 2: "partly cloudy", 3: "overcast", 45: "fog", 48: "freezing fog", 51: "light drizzle",
           53: "drizzle", 55: "heavy drizzle", 56: "freezing drizzle", 57: "freezing drizzle", 61: "light rain", 63: "rain", 65: "heavy rain",
           66: "freezing rain", 67: "freezing rain", 71: "light snow", 73: "snow", 75: "heavy snow", 77: "snow grains", 80: "rain showers",
           81: "rain showers", 82: "violent rain showers", 85: "snow showers", 86: "heavy snow showers", 95: "thunderstorm",
           96: "thunderstorm with hail", 99: "thunderstorm with heavy hail"}


def weather(place: str, o: dict) -> str:
    now, day = o.get("current") or {}, o.get("daily") or {}
    first = lambda k: (day.get(k) or [None])[0]
    return (f"Weather in {place} now: {WEATHER.get(now.get('weather_code', -1), 'unknown conditions')}, {now.get('temperature_2m')} °C, "
            f"wind {now.get('wind_speed_10m')} km/h. Today: {WEATHER.get(first('weather_code') if first('weather_code') is not None else -1, 'mixed')}, "
            f"{first('temperature_2m_min')} to {first('temperature_2m_max')} °C, chance of rain {first('precipitation_probability_max')}%.")


# ---- email ----

def _charset(name: str | None) -> str:
    n = (name or "utf-8").strip('" ')
    try:
        "".encode(n)
        return n
    except LookupError:
        return "utf-8"


def qp(b: bytes) -> bytes:
    out, i = bytearray(), 0
    while i < len(b):
        c = b[i]
        if c == 61 and i + 1 < len(b) and b[i + 1] in (13, 10):
            i += 3 if b[i + 1] == 13 and i + 2 < len(b) and b[i + 2] == 10 else 2
            continue
        if c == 61 and i + 2 < len(b):
            try:
                out.append(int(b[i + 1:i + 3].decode("latin-1"), 16))
                i += 3
                continue
            except ValueError:
                pass
        out.append(c)
        i += 1
    return bytes(out)


def header(value: str) -> str:
    def dec(m):
        cs, kind, data = _charset(m.group(1)), m.group(2), m.group(3)
        try:
            raw = base64.b64decode(data + "===") if kind in "bB" else qp(data.replace("_", " ").encode("latin-1"))
            return raw.decode(cs, "replace")
        except (ValueError, UnicodeError):
            return m.group(0)
    return clean(re.sub(r"=\?([^?]+)\?([bBqQ])\?([^?]*)\?=(\s+(?==\?))?", dec, value or ""))


def headers(raw: str) -> dict:
    out, last = {}, None
    for line in re.split(r"\r?\n", raw or ""):
        if not line:
            continue
        if line[0] in " \t":
            if last:
                out[last] += " " + line.strip()
            continue
        i = line.find(":")
        if i <= 0:
            continue
        last = line[:i].strip().lower()
        out[last] = line[i + 1:].strip()
    return out


def _param(ct: str, name: str) -> str | None:
    m = re.search(rf'(?i)\b{name}\s*=\s*("([^"]*)"|([^;\s]+))', ct or "")
    return (m.group(2) or m.group(3)) if m else None


def body(raw: bytes, content_type: str, encoding: str, depth: int = 0) -> str:
    kind = (content_type or "").split(";")[0].strip().lower() or "text/plain"
    if kind.startswith("multipart/") and depth < 4:
        boundary = _param(content_type, "boundary")
        if not boundary:
            return ""
        parts = [p for p in raw.decode("latin-1").split("--" + boundary)[1:] if not p.startswith("--")]
        decoded = []
        for p in parts:
            m = re.search(r"\r?\n\r?\n", p)
            if not m:
                continue
            h = headers(p[:m.start()])
            if (h.get("content-disposition") or "").lower().startswith("attachment"):
                continue
            ct = h.get("content-type", "text/plain")
            decoded.append((ct, body(p[m.end():].encode("latin-1"), ct, h.get("content-transfer-encoding", ""), depth + 1)))
        pick = next((d for d in decoded if d[0].lower().startswith("text/plain") and d[1].strip()), None) or \
            next((d for d in decoded if d[1].strip()), None)
        return pick[1] if pick else ""
    if not kind.startswith("text/"):
        return ""
    enc = (encoding or "").strip().lower()
    if enc == "base64":
        s = re.sub(rb"[^A-Za-z0-9+/=]", b"", raw)
        try:
            data = base64.b64decode(s[:len(s) // 4 * 4])
        except ValueError:
            data = b""
    elif enc == "quoted-printable":
        data = qp(raw)
    else:
        data = raw
    s = data.decode(_charset(_param(content_type, "charset")), "replace")
    return html_text(s) if kind == "text/html" else "\n".join(x for x in s.splitlines() if not x.startswith(">")).strip()


def imap_quote(s: str) -> str:
    if any(c in s for c in "\r\n\0"):
        raise ValueError("invalid characters")
    return '"' + s.replace("\\", "\\\\").replace('"', '\\"') + '"'


def imap_response(f, max_bytes: int = 1 << 20) -> tuple[str, list[bytes]] | None:
    """One IMAP response with its {n} literals; None at the end of the stream."""
    text, literals, size = [], [], 0
    while True:
        line = f.readline(max_bytes + 1)
        if not line:
            return ("".join(text), literals) if text else None
        size += len(line)
        if size > max_bytes:
            raise OSError("IMAP response too large")
        s = line.decode("latin-1").rstrip("\r\n")
        text.append(s)
        m = re.search(r"\{(\d{1,9})}$", s)
        if not m:
            return "".join(text), literals
        n = int(m.group(1))
        size += n
        if size > max_bytes:
            raise OSError("IMAP response too large")
        data = f.read(n)
        if len(data) < n:
            raise OSError("IMAP literal cut off")
        literals.append(data)


class Imap:
    """Logs in over TLS (certificate and name checked), runs commands, logs out."""

    def __init__(self, host: str, port: int, user: str, password: str):
        self.sock = ssl.create_default_context().wrap_socket(socket.create_connection((host, port), 20), server_hostname=host)
        self.sock.settimeout(20)
        self.f = self.sock.makefile("rb")
        self.n = 0
        first = imap_response(self.f)
        if not first or not first[0].startswith("* OK"):
            raise OSError(f"{host} isn't an IMAP server")
        try:
            self.cmd(f"LOGIN {imap_quote(user)} {imap_quote(password)}")
        except OSError as e:
            raise OSError(f"login failed (use an app password): {e}")

    def cmd(self, c: str) -> list[tuple[str, list[bytes]]]:
        self.n += 1
        tag = f"h{self.n}"
        self.sock.sendall(f"{tag} {c}\r\n".encode())
        lines = []
        while True:
            r = imap_response(self.f)
            if r is None:
                raise OSError("the mail server hung up")
            if r[0].startswith(tag + " "):
                if not r[0].startswith(tag + " OK"):
                    raise OSError(r[0][len(tag) + 1:][:200])
                return lines
            lines.append(r)
            if len(lines) > 1000:
                raise OSError("too much from the mail server")

    def close(self):
        try:
            self.cmd("LOGOUT")
        except OSError:
            pass
        self.sock.close()


def fetch_url(url: str, limit: int = 2_000_000) -> bytes:
    if not (url.startswith("https://") or url.startswith("http://")):
        raise ValueError("only web addresses")
    req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT})
    with urllib.request.urlopen(req, timeout=20) as r:
        if not 200 <= r.status < 300:
            raise OSError(f"HTTP {r.status}")
        return r.read(limit)


def post(url: str, data: bytes, ctype: str, extra: dict | None = None) -> None:
    req = urllib.request.Request(url, data=data, method="POST", headers={"Content-Type": ctype, **(extra or {})})
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            r.read(4096)
    except urllib.error.HTTPError as e:
        from .ai import error_message
        raise OSError(f"HTTP {e.code} {error_message(e.read(4096).decode(errors='replace'))[:150]}")


def speak(text: str) -> str | None:
    """Reads [text] aloud on the phone's speaker with espeak-ng; an error, or None."""
    exe = shutil.which("espeak-ng") or shutil.which("espeak")
    if not exe:
        return "Install espeak-ng to read briefs aloud: sudo pacman -S espeak-ng"
    plain = re.sub(r"```.*?```", " ", text, flags=re.S)
    plain = re.sub(r"(?m)^\s*[-•]\s*", "", re.sub(r"[*#`_>]+", "", plain)).strip()
    try:
        subprocess.Popen([exe, "--stdin"], stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).communicate(
            plain[:20000].encode(), timeout=600)
    except (OSError, subprocess.SubprocessError) as e:
        return f"espeak-ng failed: {e}"
    return None


class Routines:
    def __init__(self, layout, modules, ai):
        self.layout, self.modules, self.ai = layout, modules, ai
        self.dir = os.path.join(layout.state, "ai")
        self.file = os.path.join(self.dir, "routines.json")
        self.briefs_file = os.path.join(self.dir, "briefs.json")
        self.settings_file = os.path.join(self.dir, "routines-settings.json")
        self.lock = threading.RLock()
        self.work: queue.Queue = queue.Queue()
        self.running: str | None = None

    def start(self) -> None:
        def clock():
            while True:
                time.sleep(30)
                try:
                    self.tick()
                except Exception:
                    pass

        def worker():
            while True:
                self.run_one(self.work.get())
        threading.Thread(target=clock, name="routines-clock", daemon=True).start()
        threading.Thread(target=worker, name="routines", daemon=True).start()  # one at a time: a phone has room for one model run

    # ---- storage ----

    def _read(self, path: str, default):
        try:
            with open(path) as f:
                return json.load(f)
        except (OSError, ValueError):
            return default

    def _write(self, path: str, o, mode: int = 0o600) -> None:
        os.makedirs(self.dir, exist_ok=True)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w") as f:
            json.dump(o, f)
        os.replace(path + ".tmp", path)

    def all(self) -> list[dict]:
        with self.lock:
            return [r for r in self._read(self.file, []) if isinstance(r, dict)]

    def save(self, items: list[dict]) -> None:
        with self.lock:
            self._write(self.file, items)

    def update(self, rid: str, **fields) -> None:
        with self.lock:
            self.save([{**r, **fields} if r.get("id") == rid else r for r in self.all()])

    def briefs(self) -> list[dict]:
        with self.lock:
            return self._read(self.briefs_file, [])

    def save_briefs(self, items: list[dict]) -> None:
        with self.lock:
            self._write(self.briefs_file, items[:100])

    def settings(self) -> dict:
        return self._read(self.settings_file, {})

    # ---- the clock ----

    def tick(self, now: dt.datetime | None = None) -> None:
        if not self.ai.enabled:
            return
        now = now or dt.datetime.now().astimezone()
        ms = int(now.timestamp() * 1000)
        for r in self.all():
            if not r.get("enabled", True):
                continue
            due = int(r.get("nextRun") or 0)
            if not due or due > ms:
                continue
            try:
                s = schedule_from(r.get("schedule") or {})
            except ValueError:
                continue
            self.update(r["id"], nextRun=int(next_run(s, now).timestamp() * 1000))
            if ms - due > 3 * 3600_000:  # a morning brief at noon is no use: runs missed by hours are skipped
                continue
            self.work.put(r["id"])

    def run_one(self, rid: str) -> dict | None:
        r = next((x for x in self.all() if x.get("id") == rid), None)
        if not r:
            return None
        self.running = rid
        started = int(time.time() * 1000)
        try:
            brief = self.run(r)
        except Exception as e:
            brief = {"error": str(e) or type(e).__name__}
        finally:
            self.running = None
        brief.update({"id": str(started), "routine": rid, "name": r.get("name", ""), "time": started,
                      "seconds": (int(time.time() * 1000) - started) // 1000})
        self.save_briefs([brief] + self.briefs())
        self.update(rid, lastRun=started, lastError=brief.get("error"))
        return brief

    # ---- one run ----

    def run(self, r: dict) -> dict:
        model = r.get("model", "")
        target = self.ai.target(model)
        o = options_from(r.get("options"))
        plan = plan_of(o, int(self.ai.get("contextSize", 4096)) if target["local"] else None)
        deadline = time.time() + o["timeoutSec"] if o["timeoutSec"] else 0

        def chat(msgs, max_tokens):
            wait = None
            if deadline:
                left = deadline - time.time()
                if left <= 0:
                    raise OSError(f"Processing took longer than the timeout of {o['timeoutSec']} seconds")
                wait = max(1.0, left)
            try:
                return self.ai.chat(model, msgs, max_tokens, wait)
            except (socket.timeout, TimeoutError):
                raise OSError(f"Processing took longer than the timeout of {o['timeoutSec']} seconds")
        sections = []
        for s in r.get("sources") or []:
            try:
                sections.append(self.read(s, o))
            except Exception as e:
                sections.append((self.label(s), f"(couldn't read it: {e or type(e).__name__})", False))
        if any(x[2] for x in sections) and not target["local"] and not r.get("cloudEmail"):
            raise OSError("This routine reads email, so it only uses a model on this phone. Allow cloud models for it, or pick a local model.")
        parts = []
        for t, text, _ in sections:  # map: shrink long sources first, so a small model's context holds them all
            if o["skipIntermediate"] or len(text) <= plan["summarizeAbove"]:
                parts.append((t, text))
            else:
                parts.append((t, chat(self.messages(o["intermediatePrompt"] or DEFAULT_INTERMEDIATE,
                                                    f"Source: {t}\n\n{text[:plan['summarizeInput']]}\n\nList its most important points as at most 6 short bullet points."), 400)[0]))
        mat = material(parts, plan)
        now = dt.datetime.now().astimezone().strftime("%A %-d %B %Y, %H:%M")
        text, used = chat(self.messages(final_system(o, now), f"{mat}\n\n---\nUsing every section above ({', '.join(t for t, _ in parts)}): "
                                        + (r.get("instruction") or "Brief me on what matters.")), 700)
        if not text.strip():
            raise OSError("The model returned no text")
        brief = {"text": text, "model": used["id"], "where": "local" if used["local"] else "cloud"}
        if used.get("note"):
            brief["note"] = used["note"]
        brief["delivery"] = self.deliver(r, text)
        return brief

    @staticmethod
    def messages(system: str, user: str) -> list[dict]:
        return [{"role": "system", "content": system}, {"role": "user", "content": user}]

    @staticmethod
    def label(s: dict) -> str:
        t = s.get("type")
        if t in ("rss", "web"):
            return (urllib.parse.urlsplit(s.get("url", "")).hostname or "Source").removeprefix("www.")
        return {"weather": "Weather", "phone": "Phone", "email": "Email"}.get(t, "Source")

    def read(self, s: dict, o: dict) -> tuple[str, str, bool]:
        t = s.get("type")
        if t == "rss":
            items = feed(fetch_url(s["url"]), o["maxArticles"], o["maxChars"])
            if not items:
                raise OSError("not a news feed")
            return self.label(s), "\n".join(f"- {i['title']}" + (f": {i['summary']}" if i["summary"] else "") for i in items), False
        if t == "web":
            html = fetch_url(s["url"]).decode("utf-8", "replace")
            return title(html) or self.label(s), html_text(html)[:12000], False
        if t == "weather":
            q = (f"latitude={s['lat']}&longitude={s['lon']}&timezone=auto&forecast_days=1&current=temperature_2m,weather_code,wind_speed_10m"
                 "&daily=weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max")
            return "Weather", weather(s.get("place", ""), json.loads(fetch_url("https://api.open-meteo.com/v1/forecast?" + q))), False
        if t == "phone":
            return "This phone", self.phone_status(), False
        if t == "email":
            hours = int(self.settings().get("email", {}).get("hours", 12))
            return "Unread email", self.mail() or f"No unread email in the last {hours} hours.", True
        raise OSError("unknown source")

    def phone_status(self) -> str:
        pct, charging = device.battery()
        temp = device.battery_temp_c()
        st = os.statvfs("/")
        free_gb, total_gb = st.f_bavail * st.f_frsize >> 30, st.f_blocks * st.f_frsize >> 30
        mem = device.meminfo(open("/proc/meminfo").read())
        with open("/proc/uptime") as f:
            up = int(float(f.read().split()[0]))
        services = self.modules.services_json()
        bad = [s for s in services if s["state"] != "running" or s["restarts"] > 0]
        out = (f"{device.model()}, battery {pct}%{' (charging)' if charging else ''}, {temp} °C. Free storage {free_gb} GB of {total_gb} GB, "
               f"free memory {mem.get('MemAvailable', 0) // 1024} MB. Up {up // 3600} hours. ")
        return out + (f"All {len(services)} services are running normally." if not bad else
                      "Services needing attention: " + ", ".join(f"{s['name']} ({s['state']}, {s['restarts']} restarts)" for s in bad) + ".")

    def mail(self) -> str:
        e = self.settings().get("email") or {}
        if not e.get("host") or not e.get("user"):
            raise OSError("set up email in AI → Routines first")
        since = (dt.datetime.now() - dt.timedelta(hours=int(e.get("hours", 12)))).strftime("%d-%b-%Y")
        m = Imap(e["host"], int(e.get("port", 993)), e["user"], e.get("password", ""))
        try:
            m.cmd("EXAMINE INBOX")
            found = next((t for t, _ in m.cmd(f"SEARCH UNSEEN SINCE {since}") if t.startswith("* SEARCH")), "* SEARCH")
            ids = [x for x in found[len("* SEARCH"):].split() if x.isdigit()][-15:][::-1]
            out = []
            for i in ids:
                res = next((x for x in m.cmd(f"FETCH {i} (BODY.PEEK[HEADER.FIELDS (FROM SUBJECT DATE CONTENT-TYPE CONTENT-TRANSFER-ENCODING)] "
                                             "BODY.PEEK[TEXT]<0.8000>)") if x[0].startswith(f"* {i} FETCH")), None)
                if not res:
                    continue
                lits = res[1]
                h = headers(lits[0].decode("latin-1") if lits else "")
                b = body(lits[1] if len(lits) > 1 else b"", h.get("content-type", ""), h.get("content-transfer-encoding", ""))
                out.append(f"From: {header(h.get('from', ''))}\nSubject: {header(h.get('subject', ''))}\nDate: {h.get('date', '')}\n{clean(b)[:500]}")
            return "\n\n".join(out)
        finally:
            m.close()

    def deliver(self, r: dict, text: str) -> dict:
        out = {}
        name = r.get("name") or "Homedroid brief"
        cfg = self.settings()

        def attempt(channel, fn):
            try:
                fn()
                out[channel] = "sent"
            except Exception as e:
                out[channel] = f"failed: {e or type(e).__name__}"

        def say():
            err = speak(text)
            if err:
                raise OSError(err)
        if r.get("speak") == "self":
            attempt("speak", say)
        elif r.get("speak"):
            out["speak"] = "failed: speaking on another phone needs the cluster"
        if r.get("ntfy"):
            def ntfy():
                n = cfg.get("ntfy") or {}
                if not n.get("topic"):
                    raise OSError("set up ntfy first")
                h = {"Title": "".join(c for c in name if 32 <= ord(c) <= 126) or "Homedroid"}
                if n.get("token"):
                    h["Authorization"] = "Bearer " + n["token"]
                post(f"{(n.get('server') or 'https://ntfy.sh').rstrip('/')}/{urllib.parse.quote(n['topic'])}", text[:4000].encode(), "text/plain", h)
            attempt("ntfy", ntfy)
        if r.get("telegram"):
            def telegram():
                t = cfg.get("telegram") or {}
                if not t.get("token"):
                    raise OSError("set up Telegram first")
                post(f"https://api.telegram.org/bot{t['token']}/sendMessage",
                     json.dumps({"chat_id": t.get("chat", ""), "text": f"{name}\n\n{text}"[:4000]}).encode(), "application/json")
            attempt("telegram", telegram)
        return out

    # ---- the dashboard ----

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, object]:
        if method == "POST" and seg == ["speak"]:
            text = str(body.get("text") or "").strip()
            if not text or len(text) > 20000:
                return 400, {"error": "Nothing to say"}
            err = speak(text)
            return (409, {"error": err}) if err else (200, {"ok": True})
        if method == "GET" and seg == ["routines"]:
            return 200, self.json()
        if method == "POST" and seg == ["routines"]:
            return self.save_routine(body)
        if method == "POST" and seg == ["routines", "settings"]:
            return self.save_settings(body)
        if method == "POST" and seg == ["routines", "place"]:
            return self.place(str(body.get("name") or ""))
        if method == "POST" and len(seg) == 3 and seg[0] == "routines" and seg[2] == "run":
            if not any(r.get("id") == seg[1] for r in self.all()):
                return 404, {"error": "No such routine"}
            if not self.ai.enabled:
                return 409, {"error": "Turn on AI first"}
            self.work.put(seg[1])
            return 200, {"ok": True}
        if method == "DELETE" and len(seg) == 2 and seg[0] == "routines":
            with self.lock:
                self.save([r for r in self.all() if r.get("id") != seg[1]])
            return 200, {"ok": True}
        if method == "GET" and seg == ["briefs"]:
            return 200, self.briefs()[:50]
        if method == "DELETE" and seg == ["briefs"]:
            self.save_briefs([])
            return 200, {"ok": True}
        if method == "DELETE" and len(seg) == 2 and seg[0] == "briefs":
            with self.lock:
                self.save_briefs([b for b in self.briefs() if b.get("id") != seg[1]])
            return 200, {"ok": True}
        return 404, {"error": "No such routines endpoint"}

    def json(self) -> dict:
        s = self.settings()
        e, n, t = s.get("email") or {}, s.get("ntfy") or {}, s.get("telegram") or {}
        return {"routines": [{**r, "options": options_from(r.get("options")), "running": self.running == r.get("id")} for r in self.all()],
                "defaults": {"systemPrompt": f"{DEFAULT_SYSTEM} {DEFAULT_FORMAT}", "intermediatePrompt": DEFAULT_INTERMEDIATE,
                             "maxArticles": DEFAULT_ARTICLES, "maxChars": DEFAULT_CHARS, "maxPrompt": MAX_PROMPT},
                "settings": {"email": {"host": e.get("host", ""), "port": e.get("port", 993), "user": e.get("user", ""),
                                       "hasPassword": bool(e.get("password")), "hours": e.get("hours", 12)},
                             "ntfy": {"server": n.get("server", "https://ntfy.sh"), "topic": n.get("topic", ""), "hasToken": bool(n.get("token"))},
                             "telegram": {"chat": t.get("chat", ""), "hasToken": bool(t.get("token"))}}}

    def save_routine(self, b: dict) -> tuple[int, object]:
        name = "".join(c for c in str(b.get("name") or "") if ord(c) >= 32).strip()[:60]
        if not name:
            return 400, {"error": "Give the routine a name"}
        try:
            sched = schedule_from(b.get("schedule") or {})
        except ValueError as e:
            return 400, {"error": str(e)}
        model = str(b.get("model") or "")
        try:
            from .ai import resolve
            resolve(model, self.ai.providers(), model[6:] if model.startswith("local/") else None, True, False, "", "")
        except Exception:
            return 400, {"error": "Pick a model for it"}
        given = b.get("sources") or []
        if not isinstance(given, list) or not 1 <= len(given) <= 12:
            return 400, {"error": "Add 1 to 12 sources"}
        sources = []
        for s in given:
            t = s.get("type") if isinstance(s, dict) else None
            if t in ("rss", "web"):
                url = str(s.get("url") or "").strip()
                if not re.fullmatch(r"https?://\S{3,500}", url):
                    return 400, {"error": "Enter a web address like https://example.com/feed"}
                sources.append({"type": t, "url": url})
            elif t == "weather":
                try:
                    lat, lon = float(s["lat"]), float(s["lon"])
                except (KeyError, TypeError, ValueError):
                    return 400, {"error": "Look up the weather place first"}
                sources.append({"type": "weather", "place": "".join(c for c in str(s.get("place") or "") if ord(c) >= 32)[:80], "lat": lat, "lon": lon})
            elif t in ("phone", "email"):
                sources.append({"type": t})
            else:
                return 400, {"error": "Unknown source"}
        try:
            options = options_from(b.get("options"))
        except ValueError as e:
            return 400, {"error": str(e)}
        speak_on = str(b.get("speak") or "")
        if speak_on and speak_on != "self":
            return 400, {"error": "Speaking on another phone needs the cluster, which the Linux version doesn't have yet"}
        with self.lock:
            items = self.all()
            rid = b.get("id") if any(r.get("id") == b.get("id") for r in items) else format(int(time.time() * 1000), "x")
            old = next((r for r in items if r.get("id") == rid), {})
            r = {"id": rid, "name": name, "enabled": b.get("enabled", True) is not False, "schedule": sched, "sources": sources,
                 "instruction": str(b.get("instruction") or "")[:2000], "model": model, "cloudEmail": bool(b.get("cloudEmail")),
                 "speak": speak_on, "ntfy": bool(b.get("ntfy")), "telegram": bool(b.get("telegram")),
                 "nextRun": int(next_run(sched, dt.datetime.now().astimezone()).timestamp() * 1000), "options": options,
                 "lastRun": old.get("lastRun", 0), "lastError": old.get("lastError")}
            self.save([x for x in items if x.get("id") != rid] + [r])
        return 200, r

    def save_settings(self, b: dict) -> tuple[int, object]:
        from .ai import valid_base_url
        with self.lock:
            s = self.settings()
            m = b.get("email")
            if isinstance(m, dict):
                host = str(m.get("host") or "").strip()
                if host and not re.fullmatch(r"[A-Za-z0-9.-]{1,253}", host):
                    return 400, {"error": "Enter the IMAP server, like imap.gmail.com"}
                try:
                    port = int(m.get("port", 993))
                except (TypeError, ValueError):
                    port = 0
                if not 1 <= port <= 65535:
                    return 400, {"error": "Invalid port"}
                e = dict(s.get("email") or {})
                e.update({"host": host, "port": port, "user": str(m.get("user") or "").strip(),
                          "hours": max(1, min(168, int(m.get("hours", 12) or 12)))})
                if m.get("password"):
                    e["password"] = str(m["password"])
                if m.get("clear"):
                    e = {"port": 993, "hours": e["hours"]}
                s["email"] = e
            m = b.get("ntfy")
            if isinstance(m, dict):
                server = (str(m.get("server") or "https://ntfy.sh").strip().rstrip("/")) or "https://ntfy.sh"
                if not valid_base_url(server):
                    return 400, {"error": "Enter the ntfy server address"}
                topic = str(m.get("topic") or "").strip()
                if topic and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", topic):
                    return 400, {"error": "Topics use letters, digits, - and _"}
                n = dict(s.get("ntfy") or {})
                n.update({"server": server, "topic": topic})
                if m.get("token"):
                    n["token"] = str(m["token"])
                s["ntfy"] = n
            m = b.get("telegram")
            if isinstance(m, dict):
                chat = str(m.get("chat") or "").strip()
                if chat and not re.fullmatch(r"-?\d{1,20}|@[A-Za-z0-9_]{4,64}", chat):
                    return 400, {"error": "Enter the chat id, like 123456789"}
                t = dict(s.get("telegram") or {})
                t["chat"] = chat
                tok = str(m.get("token") or "").strip()
                if tok:
                    if not re.fullmatch(r"\d{5,15}:[A-Za-z0-9_-]{20,64}", tok):
                        return 400, {"error": "That bot token doesn't look right"}
                    t["token"] = tok
                s["telegram"] = t
            self._write(self.settings_file, s)
        # Check the email login right away, so mistakes show now rather than at 7 am.
        if isinstance(b.get("email"), dict) and b["email"].get("host"):
            try:
                self.mail()
            except Exception as e:
                return 400, {"error": f"Saved, but reading email failed: {e}"}
        return 200, {"ok": True}

    def place(self, name: str) -> tuple[int, object]:
        if not name.strip():
            return 400, {"error": "Enter a town or city"}
        try:
            o = json.loads(fetch_url("https://geocoding-api.open-meteo.com/v1/search?count=1&name=" + urllib.parse.quote(name.strip())))
        except Exception as e:
            return 502, {"error": f"Couldn't look it up: {e}"}
        p = (o.get("results") or [None])[0]
        if not p:
            return 404, {"error": f"No place called {name}"}
        return 200, {"place": ", ".join(x for x in (p.get("name"), p.get("admin1"), p.get("country")) if x),
                     "lat": p["latitude"], "lon": p["longitude"]}
