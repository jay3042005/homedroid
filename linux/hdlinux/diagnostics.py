"""The diagnostics report (DiagnosticsCore.kt): plain text for bug reports, every log line redacted first.
Redaction is best effort, so the dashboard tells people to read the report before sharing it."""
from __future__ import annotations

import re
import time

MASK = "***"
MAX_SERVICE_LINES = 60
MAX_JOB_LINES = 100
MAX_BYTES = 256 * 1024
MAX_LINE_CHARS = 1000
MAX_INPUT_CHARS = 8000

SECRET_WORDS = {"password", "passwd", "passphrase", "secret", "token", "apikey", "key", "auth", "authorization",
                "bearer", "cookie", "credential", "credentials", "psk", "signature"}
SECRET_SUFFIXES = ("password", "passwd", "passphrase", "secret", "token", "apikey", "secretkey", "privatekey", "accesskey")
NAME_SPLIT = re.compile(r"[_.\-]+|(?<=[a-z0-9])(?=[A-Z])")
NAME_JOIN = re.compile(r"[_.\-]")
VALUE = r""""(?:[^"\\]|\\.)*"|'[^']*'|[^\s,;&)}\]"']+"""
KEY_VALUE = re.compile(r"""(?<![\w.])(["']?)([A-Za-z_][\w.-]*)\1(\s*[=:]\s*)(""" + VALUE + ")")
FLAG = re.compile(r"""(?i)(--(?:[a-z0-9]+-)*(?:[a-z0-9]*(?:password|passwd|secret|token|apikey)|key|auth))(\s+|=)(?!-)(""" + VALUE + ")")
WHOLE_LINE_HEADER = re.compile(r"""(?i)(?<![\w.])((?:proxy-)?authorization|(?:set-)?cookie)(\s*[=:]\s*)(?!["'])(.+)$""")
URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)([^/\s:@]*):([^/\s@]+)@")
BEARER = re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}")
TOKEN_SHAPES = [re.compile(p) for p in (r"\btskey-[A-Za-z0-9_-]+", r"\beyJ[A-Za-z0-9_=-]{16,}(?:\.[A-Za-z0-9_=-]+){0,2}",
                                        r"\bgh[pousr]_[A-Za-z0-9]{20,}", r"\bgithub_pat_[A-Za-z0-9_]{20,}",
                                        r"\bsk-[A-Za-z0-9_-]{20,}", r"\bAKIA[0-9A-Z]{16}\b")]
LOGIN_PAIR = re.compile(r"(?i)(\blogin:\s*\S+\s*/\s*).+$")
TEMP_PASSWORD = re.compile(r"(?i)(temporary password[^\n:]*:\s*)\S+")
ARR_KEY = re.compile(r"(?i)\b(prowlarr|radarr|sonarr|lidarr|readarr|bazarr|seerr):\s*[0-9A-Za-z+/=_-]{20,}")
PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*")

IP, EMAIL, ID = "[ip]", "[email]", "[id]"
EMAIL_ADDRESS = re.compile(r"(?i)\b[a-z0-9._%+-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)*\.[a-z]{2,}\b")
MAC = re.compile(r"(?i)(?<![\w:])(?:[0-9a-f]{2}[-:]){5}[0-9a-f]{2}(?![\w:])")
UUID = re.compile(r"(?i)\b[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}\b")
TAILSCALE_KEY = re.compile(r"(?i)\b(nodekey|discokey|machinekey|nlpub|privkey|mkey|dkey|nkey):\[?[0-9a-z]+\]?")
TAILSCALE_NODE_ID = re.compile(r"\bn[A-Za-z0-9]{5,}CNTRL\b")
TAILNET_NAME = re.compile(r"(?i)\b(?:[a-z0-9-]+\.)+ts\.net\b")
IPV4 = re.compile(r"(?<![\w.])(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})(?!\w|\.\d)")
IPV6 = re.compile(r"(?<![\w:.])[0-9A-Fa-f]{0,4}(?::[0-9A-Fa-f]{0,4}){2,7}(?![\w:])")
ANSI = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f]")


def _local_ipv4(o: list[int]) -> bool:
    return o[0] in (0, 10, 127) or (o[0] == 169 and o[1] == 254) or (o[0] == 172 and 16 <= o[1] <= 31) \
        or (o[0] == 192 and o[1] == 168) or o[0] >= 224


def _ipv6(c: str) -> bool:
    g = c.split(":")
    if any(len(x) > 4 for x in g) or all(not x for x in g):
        return False
    return "::" in c or len(g) == 8


def redact_identifiers(line: str) -> str:
    s = EMAIL_ADDRESS.sub(EMAIL, line)
    s = TAILSCALE_KEY.sub(lambda m: f"{m.group(1)}:{ID}", s)
    s = TAILSCALE_NODE_ID.sub(ID, s)
    s = TAILNET_NAME.sub("[tailnet host]", s)
    s = UUID.sub(ID, s)
    s = MAC.sub("[mac]", s)

    def v4(m):
        o = [int(x) for x in m.groups()]
        return m.group(0) if any(x > 255 for x in o) or _local_ipv4(o) else IP
    s = IPV4.sub(v4, s)
    return IPV6.sub(lambda m: IP if _ipv6(m.group(0)) and m.group(0) not in ("::1", "::") else m.group(0), s)


def _secret_name(name: str) -> bool:
    if any(p.lower() in SECRET_WORDS for p in NAME_SPLIT.split(name)):
        return True
    return NAME_JOIN.sub("", name).lower().endswith(SECRET_SUFFIXES)


def _masked(v: str) -> str:
    return f"{v[0]}{MASK}{v[0]}" if v and v[0] in "\"'" else MASK


def _mask_key_values(s: str) -> str:
    out, copied, pos = [], 0, 0
    while (m := KEY_VALUE.search(s, pos)) is not None:
        if _secret_name(m.group(2)):
            out.append(s[copied:m.start(4)] + _masked(m.group(4)))
            copied = pos = m.end(4)
        else:
            pos = m.start(4)
            if pos <= m.start():
                pos = m.start() + 1
    return "".join(out) + s[copied:]


def redact(line: str) -> str:
    s = line[:MAX_INPUT_CHARS]
    s = PRIVATE_KEY.sub("[private key removed]", s)
    s = URL_USERINFO.sub(lambda m: f"{m.group(1)}{m.group(2)}:{MASK}@", s)
    for shape in TOKEN_SHAPES:
        s = shape.sub(MASK, s)
    s = BEARER.sub(lambda m: f"{m.group(1)} {MASK}", s)
    s = LOGIN_PAIR.sub(lambda m: m.group(1) + MASK, s)
    s = TEMP_PASSWORD.sub(lambda m: m.group(1) + MASK, s)
    s = ARR_KEY.sub(lambda m: f"{m.group(1)}: {MASK}", s)
    s = WHOLE_LINE_HEADER.sub(lambda m: m.group(1) + m.group(2) + MASK, s)
    s = FLAG.sub(lambda m: m.group(1) + m.group(2) + _masked(m.group(3)), s)
    return redact_identifiers(_mask_key_values(s))


def redact_all(lines: list[str]) -> list[str]:
    out, in_key = [], False
    for line in lines:
        if in_key:
            in_key = "-----END" not in line
            out.append(MASK)
        elif PRIVATE_KEY.search(line):
            in_key = "-----END" not in line
            out.append(redact(line))
        else:
            out.append(redact(line))
    return out


def _clean(line: str) -> str:
    s = CONTROL.sub("", ANSI.sub("", line))
    return s[:MAX_LINE_CHARS] + " [line truncated]" if len(s) > MAX_LINE_CHARS else s


def _tail(lines: list[str], n: int) -> list[str]:
    kept = [_clean(x) for x in redact_all(lines)[-n:]]
    dropped = len(lines) - len(kept)
    return ([f"[truncated: {dropped} earlier lines omitted]"] if dropped > 0 else []) + (kept or ["(no output)"])


def _field(v) -> str:
    return _clean(redact(str(v)))


def duration(s: int) -> str:
    s = max(0, int(s))
    d, h, m = s // 86400, s % 86400 // 3600, s % 3600 // 60
    return f"{d}d {h}h {m}m" if d else f"{h}h {m}m" if h else f"{m}m"


def file_name(stamp: str) -> str:
    return "homedroid-diagnostics-" + "".join(c for c in stamp if c.isascii() and (c.isalnum() or c == "-"))[:32] + ".txt"


def format_report(r: dict, max_bytes: int = MAX_BYTES) -> str:
    out: list[str] = ["Homedroid diagnostics", f"Generated: {_field(r['generatedAt'])}",
                      "Passwords, keys, tokens, public IP addresses, emails and device IDs are removed from the logs. "
                      "Read the report before you share it."]

    def section(t):
        out.extend(["", f"== {t} =="])
    section("App")
    out.append(f"Version: {_field(r['version'])} (Homedroid for Linux)")
    section("Device")
    out.append(f"Model: {_field(r['model'])}")
    out.append(f"System: {_field(r['os'])}, kernel {_field(r['kernel'])}")
    out.append(f"Architecture: {_field(r['arch'])}")
    out.append(f"RAM: {r['ramFreeMb']} MB free of {r['ramTotalMb']} MB")
    out.append(f"Storage: {r['storageFreeMb']} MB free of {r['storageTotalMb']} MB")
    b = r.get("battery") or {}
    if b:
        out.append(f"Battery: {b.get('percent')}%, {'charging' if b.get('charging') else 'not charging'}, {float(b.get('tempC') or 0):.1f} C")
    section("Server")
    out.append(f"Uptime: {duration(r['uptimeS'])}")
    out.append("Logs: systemd journal")
    section("Modules")
    out.extend([f"{_field(m['id'])}: {_field(m['state'])}" + (f", update: {_field(m['update'])}" if m.get("update") else "")
                for m in r["modules"]] or ["(none installed)"])
    section("Job")
    j = r.get("job")
    if not j:
        out.append("(none)")
    else:
        out += [f"Title: {_field(j['title']) if j.get('title') else '(none)'}", f"Running: {'yes' if j.get('running') else 'no'}",
                f"Error: {_field(j['error']) if j.get('error') else '(none)'}", "Log:"]
        out += ["  " + x for x in _tail(j.get("log") or [], MAX_JOB_LINES)]
    section("Services")
    if not r["services"]:
        out.append("(none running)")
    for s in r["services"]:
        out.append(f"-- {_field(s['name'])}: {_field(s['state'])}, {s['restarts']} restarts --")
        out += ["  " + x for x in _tail(s["log"], MAX_SERVICE_LINES)]
    section("Homedroid log")
    out += ["  " + x for x in _tail(r.get("daemonLog") or [], MAX_SERVICE_LINES)]
    return _cap(out, max_bytes)


def _cap(lines: list[str], max_bytes: int) -> str:
    sizes = [len(x.encode()) + 1 for x in lines]
    if sum(sizes) <= max_bytes:
        return "\n".join(lines) + "\n"
    marker = f"[truncated: the report is limited to {max_bytes // 1024} KB]"
    budget, used, keep = max_bytes - len(marker.encode()) - 1, 0, []
    for line, n in zip(lines, sizes):
        if used + n > budget:
            break
        keep.append(line)
        used += n
    return "\n".join(keep + [marker]) + "\n"


def stamp(fmt: str) -> str:
    return time.strftime(fmt, time.gmtime())
