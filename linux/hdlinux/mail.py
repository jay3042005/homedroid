"""The Mail page (Mail.kt, MailCore.kt): Stalwart's setup wizard, the DNS records to add, health checks, mail app
settings, accounts and certificates. Stalwart itself runs from apps.json in Alpine like on Android; its launcher
applies the files written here, and accounts go through stalwart-cli against the local admin port."""
from __future__ import annotations

import json
import os
import re
import secrets
import shlex
import socket
import ssl
import threading
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

from . import device, units
from .ddns import IPV4_SOURCES, parse_ip

APP = "stalwart"
SMTP, SUBMISSION, SUBMISSIONS, IMAPS, HTTP = 2525, 2587, 4650, 9930, 8825
PUBLIC = {SMTP: 25, SUBMISSION: 587, SUBMISSIONS: 465, IMAPS: 993, HTTP: 80}
MODE_DIRECT, MODE_RELAY, MODE_RECEIVE_ONLY = "direct", "relay", "receive_only"
MODES = [MODE_DIRECT, MODE_RELAY, MODE_RECEIVE_ONLY]
DMARC_POLICIES = ["none", "quarantine", "reject"]
MASK = "***"
_LABEL = re.compile(r"[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?")
_IPV4 = re.compile(r"(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)(\.(25[0-5]|2[0-4]\d|1\d\d|[1-9]?\d)){3}")
_ID = re.compile(r"[A-Za-z0-9]{1,32}")
DAY_MS = 24 * 60 * 60 * 1000


def dns_name(raw: str) -> str | None:
    s = (raw or "").strip().lower().removesuffix(".")
    if len(s) > 253 or "." not in s:
        return None
    labels = s.split(".")
    if not all(_LABEL.fullmatch(x) for x in labels) or labels[-1].isdigit():
        return None
    return s


def is_ipv4(s: str) -> bool:
    return bool(_IPV4.fullmatch(s or ""))


def is_ipv6(s: str) -> bool:
    return ":" in s and len(s) <= 45 and bool(re.fullmatch(r"[0-9a-fA-F:.]+", s)) and 2 <= s.count(":") <= 7 and ":::" not in s


def valid_email(s: str) -> bool:
    return bool(re.fullmatch(r"[A-Za-z0-9._%+-]{1,64}@[A-Za-z0-9.-]{1,253}", s)) and "." in s.split("@", 1)[1]


def _control(s: str) -> bool:
    return any(ord(c) < 32 or 127 <= ord(c) < 160 for c in s)


def setup(o: dict, old: dict | None) -> dict:
    """The wizard's answers, checked; a blank or masked relay password keeps the old one. Raises ValueError."""
    domain = dns_name(str(o.get("domain") or ""))
    if not domain:
        raise ValueError("Enter your domain, like example.com")
    hostname = dns_name(str(o.get("hostname") or "").strip() or f"mail.{domain}")
    if not hostname:
        raise ValueError(f"Enter the mail server's hostname, like mail.{domain}")
    mode = o.get("mode") or MODE_DIRECT
    if mode not in MODES:
        raise ValueError("Choose how mail reaches the phone")
    address = str(o.get("address") or "").strip().lower().removesuffix(".")
    if address and not is_ipv4(address) and not is_ipv6(address) and dns_name(address) is None:
        raise ValueError("The address should be your public IP (like 203.0.113.7) or a dynamic DNS name (like myhome.duckdns.org)")
    v = o.get("spfInclude")
    raw = v if isinstance(v, list) else re.split(r"[,\s]+", v) if isinstance(v, str) else []
    includes = [x for x in (str(i).strip().lower().removeprefix("include:") for i in raw) if x]
    if len(includes) > 5 or any(dns_name(x) is None for x in includes):
        raise ValueError("SPF include should be a domain like spf.example.net")
    dmarc = o.get("dmarcPolicy") or "none"
    if dmarc not in DMARC_POLICIES:
        raise ValueError("DMARC policy must be none, quarantine or reject")
    report = str(o.get("reportEmail") or "").strip()
    if report and not valid_email(report):
        raise ValueError(f"The report address should look like postmaster@{domain}")
    relay = None
    r = o.get("relay")
    if isinstance(r, dict) and str(r.get("host") or "").strip():
        h = str(r["host"]).strip()
        host = dns_name(h) or (h if is_ipv4(h) else None)
        if not host:
            raise ValueError("Enter the relay's server name, like smtp.example.net")
        try:
            port = int(r.get("port") or 587)
        except (TypeError, ValueError):
            port = 0
        if not 1 <= port <= 65535:
            raise ValueError("The relay port should be between 1 and 65535")
        given = str(r.get("password") or "")
        password = ((old or {}).get("relay") or {}).get("password", "") if given in ("", MASK) else given
        user = str(r.get("username") or "").strip()
        if _control(user) or _control(password) or len(user) > 256 or len(password) > 512:
            raise ValueError("The relay user name or password has characters that aren't allowed")
        tls = r.get("implicitTls")
        relay = {"host": host, "port": port, "username": user, "password": password,
                 "implicitTls": bool(tls) if tls is not None else port == 465}
    if mode == MODE_RELAY and relay is None:
        raise ValueError("Enter the relay's server name, port, user and password")
    return {"domain": domain, "hostname": hostname, "mode": mode, "address": address, "relay": relay, "spfInclude": includes,
            "dmarcPolicy": dmarc, "reportEmail": report}


def public_setup(s: dict) -> dict:
    out = dict(s)
    if s.get("relay"):
        out["relay"] = {**s["relay"], "password": MASK if s["relay"]["password"] else ""}
    return out


def bootstrap(s: dict, db: str = "/var/lib/stalwart/data/stalwart.db") -> dict:
    return {"defaultHostname": s["hostname"], "defaultDomain": s["domain"], "requestTlsCertificate": False, "generateDkimKeys": False,
            "dataStore": {"@type": "Sqlite", "path": db, "poolWorkers": 2, "poolMaxConnections": 4},
            "tracer": {"@type": "Stdout", "enable": True, "ansi": False, "level": "info"}}


def _expr(cond, then, otherwise):
    return {"match": ({"0": {"if": cond, "then": then}} if cond is not None else {}), "else": otherwise}


def _op(kind, obj, value, match_on=None):
    o = {"@type": kind, "object": obj}
    if match_on:
        o["matchOn"] = [match_on]
    o["value"] = value
    return json.dumps(o, separators=(",", ":"))


def _listener(name, port, protocol, implicit, tls=True):
    return {"name": name, "bind": {f"0.0.0.0:{port}": True}, "protocol": protocol, "useTls": tls, "implicitTls": implicit}


def plan(s: dict) -> str:
    """Stalwart's settings for `stalwart-cli apply`, one JSON object per line (MailCore.plan)."""
    p = SMTP
    lines = [_op("reconcile", "NetworkListener", {
        "l-smtp": _listener("smtp", p, "smtp", False), "l-submission": _listener("submission", SUBMISSION, "smtp", False),
        "l-submissions": _listener("submissions", SUBMISSIONS, "smtp", True), "l-imaps": _listener("imaps", IMAPS, "imap", True),
        "l-http": _listener("http", HTTP, "http", False, tls=False)}, "name")]
    lines.append(_op("upsert", "Domain", {"dom-0": {
        "name": s["domain"], "certificateManagement": {"@type": "Manual"},
        "dkimManagement": {"@type": "Automatic", "algorithms": {"Dkim1RsaSha256": True}, "selectorTemplate": "v{version}-{algorithm}-{date-%Y%m%d}",
                           "rotateAfter": 3650 * DAY_MS, "retireAfter": 7 * DAY_MS, "deleteAfter": 30 * DAY_MS},
        "dnsManagement": {"@type": "Manual"}, "subAddressing": {"@type": "Enabled"}, "reportAddressUri": "mailto:postmaster"}}, "name"))
    lines.append(_op("update", "SystemSettings", {"defaultHostname": s["hostname"]}))
    r = s.get("relay")
    if r:
        route = {"@type": "Relay", "name": "relay", "host": r["host"], "port": r["port"], "protocol": "smtp", "implicitTls": r["implicitTls"],
                 "allowInvalidCerts": False, "description": "Set by Homedroid's mail setup"}
        if r["username"]:
            route.update({"authUsername": r["username"], "authSecret": {"@type": "Value", "secret": r["password"]}})
        lines.append(_op("upsert", "MtaRoute", {"r-relay": route}, "name"))
    outbound = "relay" if r else "mx"
    lines.append(_op("update", "MtaOutboundStrategy", {"route": _expr("is_local_domain(rcpt_domain)", "'local'", f"'{outbound}'")}))
    lines.append(_op("update", "MtaStageAuth", {"require": _expr(None, "", f"local_port != {p}"),
                                                "saslMechanisms": _expr(f"local_port != {p} && is_tls", "[plain, login, oauthbearer, xoauth2]", "false")}))
    on_smtp = _expr(f"local_port == {p}", "true", "false")
    lines.append(_op("update", "MtaStageData", {k: on_smtp for k in ("addAuthResultsHeader", "addDateHeader", "addMessageIdHeader",
                                                                      "addReceivedHeader", "addReceivedSpfHeader", "addReturnPathHeader")}))
    lines.append(_op("update", "MtaStageEhlo", {"rejectNonFqdn": on_smtp}))
    verify = _expr(f"local_port == {p}", "relaxed", "disable")
    lines.append(_op("update", "SenderAuth", {k: verify for k in ("spfEhloVerify", "spfFromVerify", "dmarcVerify", "reverseIpVerify")}))
    return "\n".join(lines) + "\n"


# ---- DNS records ----

def split_txt(value: str, n: int = 255) -> list[str]:
    return [value[i:i + n] for i in range(0, len(value), n)] or [""]


def zone_txt(value: str) -> str:
    parts = ['"' + p.replace("\\", "\\\\").replace('"', '\\"') + '"' for p in split_txt(value)]
    return parts[0] if len(parts) == 1 else "(" + " ".join(parts) + ")"


def parse_dkim(zone: str) -> list[dict]:
    records, cur, depth = [], [], 0
    for line in zone.splitlines():
        if depth == 0 and not line.strip():
            continue
        cur.append(line.strip())
        depth += line.count("(") - line.count(")")
        if depth <= 0:
            depth = 0
            records.append(" ".join(cur))
            cur = []
    if cur:
        records.append(" ".join(cur))
    out = []
    for rec in records:
        m = re.fullmatch(r"(\S+)\s+(?:\d+\s+)?IN\s+TXT\s+(.*)", rec)
        if not m:
            continue
        name = m.group(1).removesuffix(".").lower()
        if "._domainkey." not in name:
            continue
        value = "".join(re.sub(r"\\(.)", r"\1", q) for q in re.findall(r'"((?:[^"\\]|\\.)*)"', m.group(2)))
        out.append({"selector": name.split("._domainkey.")[0], "name": name, "value": value})
    return out


def _rec(id, type, name, host, value, group, title, note, priority=None, pending=False, extra=None) -> dict:
    v = zone_txt(value) if type == "TXT" else f"{priority or 0} {value}" if type in ("MX", "SRV") else value
    return {"id": id, "type": type, "name": name, "host": host, "value": value, "priority": priority, "group": group, "title": title,
            "note": note, "pending": pending, "zone": f"{name}. IN {type} {v}", "chunks": split_txt(value) if type == "TXT" else None,
            "extra": extra}


def _relative(name: str, domain: str) -> str:
    if name == domain:
        return "@"
    return name[:-len(domain) - 1] if name.endswith("." + domain) else name


def spf(s: dict) -> str:
    if s["mode"] == MODE_RECEIVE_ONLY and not s.get("relay"):
        return "v=spf1 -all"
    parts = ["v=spf1"]
    if s["mode"] == MODE_DIRECT:
        parts.append("mx")
        if is_ipv4(s["address"]):
            parts.append("ip4:" + s["address"])
        elif is_ipv6(s["address"]):
            parts.append("ip6:" + s["address"])
    parts += ["include:" + x for x in s["spfInclude"]] + ["~all"]
    return " ".join(parts)


def dmarc(s: dict) -> str:
    return f"v=DMARC1; p={s['dmarcPolicy']}" + (f"; rua=mailto:{s['reportEmail']}" if s["reportEmail"] else "")


def mta_sts(s: dict) -> str:
    return f"version: STSv1\nmode: testing\nmx: {s['hostname']}\nmax_age: 86400\n"


def dns_records(s: dict, dkim: list[dict]) -> list[dict]:
    d, h, a = s["domain"], s["hostname"], s["address"]
    out = []
    if h == d or h.endswith("." + d):
        title = "Address of the mail server"
        if not a:
            out.append(_rec("address", "A", h, _relative(h, d), "<your public IP address>", "essential", title,
                            "Type your home's public IP address, or fill in the address in the setup. If it changes now and then, use a dynamic DNS name instead.", pending=True))
        elif is_ipv4(a):
            out.append(_rec("address", "A", h, _relative(h, d), a, "essential", title, "Your public IPv4 address. Must stay the same, or be updated by dynamic DNS."))
        elif is_ipv6(a):
            out.append(_rec("address", "AAAA", h, _relative(h, d), a, "essential", title, "Your public IPv6 address."))
        elif a != h:
            out.append(_rec("address", "CNAME", h, _relative(h, d), a + ".", "essential", title,
                            "Points the mail hostname at your dynamic DNS name, which keeps your changing IP up to date."))
    out.append(_rec("mx", "MX", d, "@", h + ".", "essential", f"Where mail for {d} is delivered", f"Tells other mail servers to deliver mail for @{d} to {h}.", priority=10))
    out.append(_rec("spf", "TXT", d, "@", spf(s), "authentication", f"SPF: who may send as {d}",
                    "Your relay provider will tell you the include: value to put here. Without it, mail may be rejected."
                    if s["mode"] == MODE_RELAY and not s["spfInclude"] else "Starts as soft fail (~all). Change to -all once mail flows and you've checked the results."))
    if s["mode"] == MODE_DIRECT:
        out.append(_rec("spf-helo", "TXT", h, _relative(h, d), "v=spf1 a -all", "authentication", "SPF for the server's own name",
                        "Some servers check the name this phone introduces itself with."))
    if not dkim:
        out.append(_rec("dkim", "TXT", f"<selector>._domainkey.{d}", "<selector>._domainkey", "v=DKIM1; k=rsa; h=sha256; p=<key made by the server>",
                        "authentication", "DKIM: signature key", "Created when the mail server first starts. Start it, then reload this list.", pending=True))
    for k in dkim:
        out.append(_rec("dkim-" + k["selector"], "TXT", k["name"], _relative(k["name"], d), k["value"], "authentication", "DKIM: signature key",
                        "Long keys are split into 255-character strings in a zone file; most DNS panels want the whole value in one box."))
    out.append(_rec("dmarc", "TXT", "_dmarc." + d, "_dmarc", dmarc(s), "authentication", "DMARC: what to do with mail that fails",
                    "Starts by only watching (p=none). Move to quarantine, then reject, once your mail passes." if s["dmarcPolicy"] == "none" else
                    f"Receivers will {'reject' if s['dmarcPolicy'] == 'reject' else 'put in spam'} mail from your domain that fails SPF and DKIM."))
    out.append(_rec("autoconfig", "CNAME", "autoconfig." + d, "autoconfig", h + ".", "optional", "Mail app auto-setup (Thunderbird)",
                    f"Only works if port 80 reaches the phone's port {HTTP}. Skip it otherwise; set up mail apps by hand."))
    out.append(_rec("autodiscover", "CNAME", "autodiscover." + d, "autodiscover", h + ".", "optional", "Mail app auto-setup (Outlook)",
                    "Outlook needs HTTPS with a trusted certificate. Skip unless you installed one."))
    out.append(_rec("srv-imaps", "SRV", "_imaps._tcp." + d, "_imaps._tcp", f"1 993 {h}.", "optional", "Finds the IMAP server",
                    f"Lets mail apps find the server from the address alone. 993 is the public port; forward it to {IMAPS}.", priority=0))
    out.append(_rec("srv-submissions", "SRV", "_submissions._tcp." + d, "_submissions._tcp", f"1 465 {h}.", "optional", "Finds the sending server",
                    f"Public port 465, forwarded to {SUBMISSIONS}.", priority=0))
    out.append(_rec("tlsrpt", "TXT", "_smtp._tls." + d, "_smtp._tls", f"v=TLSRPTv1; rua=mailto:{s['reportEmail'] or 'postmaster@' + d}", "optional",
                    "TLS reports", "Other servers email you if they can't deliver securely. Needs a mailbox that exists.", pending=not s["reportEmail"]))
    out.append(_rec("mta-sts", "TXT", "_mta-sts." + d, "_mta-sts", "v=STSv1; id=1", "optional", "MTA-STS: require encrypted delivery",
                    f"Only useful with a trusted HTTPS certificate on mta-sts.{d} (port 443). Skip it unless you have that.", extra=mta_sts(s)))
    return out


def txt_answer(raw: str) -> str:
    quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', raw)
    return "".join(quoted) if quoted else raw.strip()


def compare(rec: dict, answers: list[str]) -> str:
    if not answers:
        return "missing"
    host = lambda x: x.strip().lower().removesuffix(".")
    t = rec["type"]
    if t in ("A", "AAAA", "CNAME"):
        return "ok" if any(host(a) == host(rec["value"]) for a in answers) else "different"
    if t == "MX":
        return "ok" if any(len(p := a.split()) == 2 and host(p[1]) == host(rec["value"]) for a in answers) else "different"
    if t == "SRV":
        w = rec["value"].split(" ")
        return "ok" if any(len(p := a.split()) == 4 and p[2] == w[1] and host(p[3]) == host(w[2]) for a in answers) else "different"
    squash = lambda x: "".join(x.split()).lower()
    want = squash(rec["value"])
    kind = re.match(r"[^;\s]*", rec["value"].strip()).group(0).lower()
    same = [h for h in (squash(txt_answer(a)) for a in answers) if h.startswith(kind)]
    return "missing" if not same else "ok" if want in same else "different"


def hint_for(rec: dict, state: str) -> str:
    if state == "ok":
        return ""
    if state == "missing":
        return "Not found yet. DNS changes can take from a few minutes to a few hours to show up."
    if rec["type"] == "TXT" and rec["id"] == "spf":
        return "There is an SPF record but it differs from the suggested one. That's fine if you changed it on purpose; there must be only one SPF record."
    return "Found, but with a different value. Compare it with the suggestion."


def client_settings(s: dict, email: str, lan: str | None) -> dict:
    def server(host, imap, smtp_tls, smtp_start):
        return {"incoming": {"protocol": "IMAP", "server": host, "port": imap, "security": "SSL/TLS", "authentication": "Normal password", "username": email},
                "outgoing": {"protocol": "SMTP", "server": host, "port": smtp_tls, "security": "SSL/TLS", "authentication": "Normal password",
                             "username": email, "alternative": {"port": smtp_start, "security": "STARTTLS"}}}
    return {"email": email,
            "away": {**server(s["hostname"], 993, 465, 587), "when": "From anywhere, once the router forwards 993, 465 and 587 to the phone."},
            "home": {**(server(lan, IMAPS, SUBMISSIONS, SUBMISSION) if lan else {}), "when": "On your home Wi-Fi, straight to the phone. No router setup needed."},
            "webAdmin": f"http://{lan}:{HTTP}/admin" if lan else None, "jmap": f"http://{lan}:{HTTP}/jmap/session" if lan else None,
            "certificate": "The mail server starts with a self-signed certificate. Your mail app will warn about it once; accept it, or install your own certificate (see the guide).",
            "steps": ["Add an account of type IMAP (not Gmail or Exchange).",
                      f"Incoming: the server and port above, security SSL/TLS, user name {email}.",
                      "Outgoing: the same user name and password, security SSL/TLS (or STARTTLS on the alternative port).",
                      "Accept the certificate warning if you see one."]}


def account_name(raw: str) -> str | None:
    s = (raw or "").strip().lower()
    return s if re.fullmatch(r"[a-z0-9]([a-z0-9._-]{0,62}[a-z0-9])?", s) else None


def valid_password(p: str) -> bool:
    return 8 <= len(p) <= 128 and not _control(p)


def generate_password() -> str:
    alphabet = "abcdefghijkmnpqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
    chars = "".join(secrets.choice(alphabet) for _ in range(16))
    return "-".join(chars[i:i + 4] for i in range(0, 16, 4))


def pem(s: str, kind: str) -> str | None:
    m = re.search(rf"-----BEGIN {kind}-----[\s\S]+?-----END {kind}-----", s)
    return m.group(0) if m else None


def certificate(o: dict) -> tuple[str, str]:
    cert, key = str(o.get("certificate") or "").strip(), str(o.get("privateKey") or "").strip()
    if not pem(cert, "CERTIFICATE"):
        raise ValueError("Paste the certificate (the text starting with -----BEGIN CERTIFICATE-----)")
    if not any(pem(key, k) for k in ("PRIVATE KEY", "RSA PRIVATE KEY", "EC PRIVATE KEY")):
        raise ValueError("Paste the private key (the text starting with -----BEGIN PRIVATE KEY-----)")
    if len(cert) > 64 * 1024 or len(key) > 16 * 1024:
        raise ValueError("That's too long to be a certificate")
    return cert, key


MODES_JSON = [
    {"id": MODE_DIRECT, "title": "Directly from my home internet",
     "summary": "Other mail servers connect to your phone through your router. You forward ports to the phone and your internet provider must allow it.",
     "needs": [f"Router port forwarding: 25 to {SMTP}, 465 to {SUBMISSIONS}, 587 to {SUBMISSION}, 993 to {IMAPS}",
               "A public IP address (not behind carrier-grade NAT), fixed or kept up to date with dynamic DNS",
               "Port 25 open in both directions. Most home providers block it."]},
    {"id": MODE_RELAY, "title": "Send through a relay (smarthost)",
     "summary": "Incoming mail still needs your router, but all outgoing mail goes through a provider's SMTP server, which avoids blocked port 25 and most spam-filter trouble.",
     "needs": ["An account with an SMTP service: server, port, user name and password",
               "The SPF include value the provider tells you (like spf.provider.com)",
               "Port forwarding for incoming mail, as for direct delivery"]},
    {"id": MODE_RECEIVE_ONLY, "title": "Receive only, through a small server (VPS)",
     "summary": "A cheap server with a public address accepts mail on port 25 and forwards it to the phone over a private link such as Tailscale or an SSH tunnel. Nothing needs to be opened at home.",
     "needs": [f"A VPS (or any machine with a public address) that forwards its port 25 to the phone's port {SMTP}",
               "The VPS's public address as the mail server's address, and its name as the hostname",
               "A relay as well if you also want to send mail"]}]

LIMITS = [{"text": t} for t in (
    "Most home internet providers block port 25. If they do, direct delivery cannot work: use a relay for sending and a VPS for receiving.",
    "Phones behind carrier-grade NAT (many mobile and some home connections) have no public address. Nothing can reach them from outside without a VPS or a tunnel.",
    "Reverse DNS (the PTR record for your IP) is set by your internet provider, not by you. Without one that matches your mail hostname, big providers often send your mail to spam.",
    "A home IP address is often on spam lists. Even with perfect setup, mail to Gmail, Outlook and others may land in spam. A relay is the reliable fix.",
    "Mail is only received while the phone is on and connected. Other servers retry for a few days, then give up and bounce the mail.",
    "Nothing here is backed up by itself. Add the mail folder to a backup, or copy it off the phone regularly.",
    "The certificate is self-signed until you install a real one. Mail apps ask you to accept it once.")]

DOH_TYPES = {"A": 1, "NS": 2, "CNAME": 5, "PTR": 12, "MX": 15, "TXT": 16, "AAAA": 28, "SRV": 33}


def doh_answers(name: str, kind: str, opener=urllib.request.urlopen) -> list[str] | None:
    """Answers for [name] as public DNS sees them; None if no service answered, [] if it doesn't exist."""
    for base in ("https://cloudflare-dns.com/dns-query", "https://dns.google/resolve"):
        try:
            req = urllib.request.Request(f"{base}?name={urllib.parse.quote(name)}&type={kind}", headers={"Accept": "application/dns-json"})
            with opener(req, timeout=5) as r:
                j = json.loads(r.read(1 << 20))
            return [a["data"] for a in j.get("Answer") or [] if a.get("type") == DOH_TYPES[kind]]
        except Exception:
            continue
    return None


def listening(port: int, host: str = "127.0.0.1") -> bool:
    try:
        with socket.create_connection((host, port), 0.4):
            return True
    except OSError:
        return False


class Mail:
    def __init__(self, modules, jobs):
        self.modules, self.jobs = modules, jobs
        self.lock = threading.Lock()
        self.pool = ThreadPoolExecutor(6, thread_name_prefix="mail-check")

    @property
    def dir(self) -> str:
        return os.path.join(self.modules.alpine.root, "var/lib/stalwart")

    @property
    def setup_dir(self) -> str:
        return os.path.join(self.dir, "setup")

    def app(self):
        return self.modules.app(APP)

    def installed(self) -> bool:
        a = self.app()
        return a is not None and self.modules.is_installed(a)

    def unit(self) -> str | None:
        a = self.app()
        return units.unit_name(a.service_names[0]) if a and a.service_names else None

    def _read(self, name: str) -> str | None:
        try:
            with open(os.path.join(self.dir, name)) as f:
                return f.read().strip() or None
        except OSError:
            return None

    def saved(self) -> dict | None:
        try:
            with open(os.path.join(self.setup_dir, "setup.json")) as f:
                return setup(json.load(f), None)
        except (OSError, ValueError):
            return None

    def write(self, name: str, text: str) -> None:
        os.makedirs(self.setup_dir, exist_ok=True)
        path = os.path.join(self.setup_dir, name)
        fd = os.open(path + ".tmp", os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.replace(path + ".tmp", path)

    def restart(self) -> None:
        from .modules import systemctl
        u = self.unit()
        if u:
            systemctl("restart", "--no-block", u)

    def state(self) -> str:
        from .modules import unit_states
        u = self.unit()
        return (unit_states([u]).get(u, (None, 0))[0] if u else None) or "stopped"

    def log(self) -> list[str]:
        import subprocess
        u = self.unit()
        if not u:
            return []
        try:
            out = subprocess.run(["journalctl", "-u", u, "-n", "30", "-o", "cat", "--no-pager"], capture_output=True, text=True, timeout=10).stdout
        except (OSError, subprocess.SubprocessError):
            return []
        return out.splitlines()[-30:]

    def status(self) -> dict:
        inst, s = self.installed(), self.saved()
        ready = inst and listening(HTTP)
        state = self.state() if inst else "stopped"
        phase = ("not_installed" if not inst else "needs_setup" if s is None else "ready" if ready
                 else "stopped" if state == "stopped" else "starting")
        lan = device.ipv4s()
        ports = [{"name": n, "protocol": p, "local": port, "public": PUBLIC[port], "listening": inst and listening(port)} for n, port, p in (
            ("SMTP: mail from other servers", SMTP, "smtp"), ("Submission (STARTTLS): sending from mail apps", SUBMISSION, "smtp"),
            ("Submission over TLS: sending from mail apps", SUBMISSIONS, "smtp"), ("IMAP over TLS: reading mail in apps", IMAPS, "imap"),
            ("Web admin, JMAP and auto-setup (plain HTTP)", HTTP, "http"))]
        pw = self._read("admin-password")
        version = self._read("../../../usr/local/share/stalwart.version")
        return {"installed": inst, "enabled": inst and APP not in self.modules.disabled(), "phase": phase, "state": state,
                "version": version.split("/")[0] if version else None, "setup": public_setup(s) if s else None,
                "admin": {"user": self._read("admin-user"), "password": pw, "url": f"http://{lan[0]}:{HTTP}/admin" if lan else None} if pw else None,
                "ports": ports, "lan": lan, "modes": MODES_JSON, "limits": LIMITS, "log": self.log() if inst else []}

    # ---- stalwart-cli ----

    def cli(self, args: list[str]) -> list[str]:
        pw, user = self._read("admin-password"), self._read("admin-user") or ""
        if not pw:
            raise RuntimeError("The mail server hasn't finished its first start yet")
        if not listening(HTTP):
            raise RuntimeError("The mail server isn't running")
        out: list[str] = []
        with self.lock:
            rc = self.modules.alpine.run("exec stalwart-cli --no-color " + " ".join(shlex.quote(a) for a in args), out.append,
                                         env={"STALWART_URL": f"http://127.0.0.1:{HTTP}", "STALWART_USER": user, "STALWART_PASSWORD": pw})
        if rc != 0:
            last = next((x for x in reversed(out) if x.strip()), "The mail server refused the request")
            raise RuntimeError(last.removeprefix("error: "))
        return out

    @staticmethod
    def json_lines(lines: list[str]) -> list[dict]:
        out = []
        for x in lines:
            if x.startswith("{"):
                try:
                    out.append(json.loads(x))
                except ValueError:
                    pass
        return out

    def dkim(self, s: dict) -> list[dict]:
        try:
            if not listening(HTTP):
                return []
            dom = next((r for r in self.json_lines(self.cli(["query", "Domain", "--json", "--fields", "name"])) if r.get("name") == s["domain"]), None)
            if not dom:
                return []
            row = (self.json_lines(self.cli(["get", "Domain", str(dom.get("id")), "--json"])) or [{}])[0]
            return parse_dkim(row.get("dnsZoneFile") or "")
        except Exception:
            return []

    # ---- the API ----

    def handle(self, method: str, seg: list[str], body: dict, query: dict) -> tuple[int, object]:
        try:
            if method == "GET" and not seg:
                return 200, self.status()
            if method == "POST" and seg == ["setup"]:
                return self.save_setup(body)
            if method == "GET" and seg == ["dns"]:
                return self.dns()
            if method == "POST" and seg == ["check"]:
                return self.check()
            if method == "GET" and seg == ["clients"]:
                s = self.saved()
                if not s:
                    return 409, {"error": "Answer the setup questions first"}
                user = (query.get("user") or [""])[0].split("@")[0]
                lan = device.ipv4s()
                return 200, client_settings(s, f"{account_name(user) or 'you'}@{s['domain']}", lan[0] if lan else None)
            if seg and seg[0] == "accounts":
                return self.accounts(method, seg[1:], body)
            if method == "POST" and seg == ["certificate"]:
                return self.certificate(body)
            return 404, {"error": "No such mail endpoint"}
        except ValueError as e:
            return 400, {"error": str(e)}
        except RuntimeError as e:
            return 409, {"error": str(e)}

    def save_setup(self, body: dict) -> tuple[int, object]:
        if not self.installed():
            return 409, {"error": "Install the Mail server (Stalwart) from Modules first"}
        s = setup(body, self.saved())
        first = not os.path.exists(os.path.join(self.dir, "etc/config.json"))
        self.write("setup.json", json.dumps(s))
        self.write("plan.ndjson", plan(s))
        self.write("bootstrap.json", json.dumps(bootstrap(s)))
        self.jobs.line(f"Mail: settings saved for {s['domain']}" + ("; the mail server is creating its database" if first else "; applying them"))
        if not first:
            self.restart()
        return 200, self.status()

    def dns(self) -> tuple[int, object]:
        s = self.saved()
        if not s:
            return 409, {"error": "Answer the setup questions first"}
        keys = self.dkim(s)
        records = dns_records(s, keys)
        return 200, {"domain": s["domain"], "hostname": s["hostname"], "dkimReady": bool(keys), "records": records,
                     "zone": "\n".join(r["zone"] for r in records if not r["pending"] and r["group"] != "optional"),
                     "groups": [{"id": "essential", "title": "Needed to receive mail"},
                                {"id": "authentication", "title": "Needed so your mail isn't treated as spam"},
                                {"id": "optional", "title": "Optional"}]}

    def check(self) -> tuple[int, object]:
        s = self.saved()
        if not s:
            return 409, {"error": "Answer the setup questions first"}
        C = lambda id, group, title, status, detail, fix="": {"id": id, "group": group, "title": title, "status": status, "detail": detail, "fix": fix}
        out = []
        if listening(HTTP):
            out.append(C("server", "server", "Mail server is running", "ok", f"Stalwart answers on port {HTTP}."))
        else:
            out.append(C("server", "server", "Mail server is running", "fail",
                         f"Stalwart isn't answering yet ({self.state()}). The first start takes a minute or two.",
                         "Make sure the Mail server module is on. Look at its log for errors."))
        for port, name in ((SMTP, "SMTP"), (SUBMISSION, "Submission"), (SUBMISSIONS, "Submission over TLS"), (IMAPS, "IMAP over TLS")):
            up = listening(port)
            out.append(C(f"port-{port}", "ports", f"{name} on port {port} (public {PUBLIC[port]})", "ok" if up else "fail",
                         "Listening on the phone." if up else "Nothing is listening.", "" if up else "Wait for the server to finish starting, or check its log."))
        futures = [self.pool.submit(f, s) for f in (self.tls_check, self.network_checks, self.dns_checks)]
        for f in futures:
            try:
                out += f.result(timeout=40)
            except Exception:
                pass
        counts = {k: sum(1 for c in out if c["status"] == k) for k in ("ok", "warn", "fail")}
        return 200, {"checks": out, "summary": counts,
                     "note": "These checks run from the phone. Whether the internet can reach it can only be tested from outside: send a message to this domain from another provider's mailbox."}

    def tls_check(self, s: dict) -> list[dict]:
        title = "TLS certificate"
        if not listening(IMAPS):
            return [{"id": "tls", "group": "tls", "title": title, "status": "fail", "detail": "The server isn't answering, so the certificate can't be read.", "fix": ""}]
        try:
            # Only the certificate is read, to show its details; nothing is sent over this connection.
            ctx = ssl.create_default_context()
            ctx.check_hostname, ctx.verify_mode = False, ssl.CERT_NONE
            with socket.create_connection(("127.0.0.1", IMAPS), 4) as raw, ctx.wrap_socket(raw, server_hostname=s["hostname"]) as tls:
                der = tls.getpeercert(binary_form=True)
            info = _cert_info(der)
        except Exception as e:
            return [{"id": "tls", "group": "tls", "title": title, "status": "fail", "detail": f"Couldn't read the certificate: {e}", "fix": ""}]
        import time as _t
        h = s["hostname"]
        names = info["names"]
        matches = any(n.lower() == h or (n.startswith("*.") and h.endswith(n[1:])) for n in names)
        until = _t.strftime("%Y-%m-%d", _t.gmtime(info["not_after"])) if info["not_after"] else "?"
        if info["not_after"] and info["not_after"] < _t.time():
            c = ("fail", f"The certificate expired on {until}.", "Install a new certificate with the Mail page's certificate form.")
        elif info["self_signed"]:
            c = ("warn", "Self-signed. Mail apps will ask you to trust it, and other mail servers can't verify it (most accept that).",
                 f"For a trusted certificate, get one for {h} elsewhere (for example with a DNS challenge) and install it from the certificate form.")
        elif not matches:
            c = ("warn", f"The certificate isn't issued for {h} (it covers {', '.join(names) or 'other names'}).", f"Install one for {h}.")
        else:
            c = ("ok", f"Issued for {h}, valid until {until}.", "")
        return [{"id": "tls", "group": "tls", "title": title, "status": c[0], "detail": c[1], "fix": c[2]}]

    def network_checks(self, s: dict) -> list[dict]:
        out = []
        C = lambda id, title, status, detail, fix="": {"id": id, "group": "network", "title": title, "status": status, "detail": detail, "fix": fix}
        if s["mode"] == MODE_DIRECT:
            try:
                socket.create_connection(("gmail-smtp-in.l.google.com", 25), 5).close()
                out.append(C("out25", "Sending directly (outbound port 25)", "ok", "This connection can reach other mail servers on port 25."))
            except OSError:
                out.append(C("out25", "Sending directly (outbound port 25)", "fail", "Port 25 is blocked or unreachable from here. Most home providers do this.",
                             'Use "Send through a relay" in the setup. Receiving mail can still work.'))
        r = s.get("relay")
        if r:
            title = f"Relay {r['host']}:{r['port']}"
            try:
                socket.create_connection((r["host"], r["port"]), 5).close()
                out.append(C("relay", title, "ok", "The relay's server answers."))
            except OSError:
                out.append(C("relay", title, "fail", "Can't connect to the relay.",
                             "Check the server name and port. Some networks block port 587; try 2525 or 465 if your provider offers it."))
        ip = None
        for url in IPV4_SOURCES:
            try:
                with urllib.request.urlopen(url, timeout=4) as resp:
                    ip = parse_ip(resp.read(256).decode(errors="replace"), False)
                if ip:
                    break
            except Exception:
                continue
        if not ip:
            out.append(C("public-ip", "Public address", "warn", "Couldn't find out your public IP address (no internet?)."))
            return out
        h = s["hostname"]
        out.append(C("public-ip", "Public address", "info", f"The internet sees this phone's connection as {ip}.",
                     f"If your router's own WAN address differs from {ip} (or starts with 100.64 to 100.127), your provider shares addresses between customers (CGNAT) and incoming mail can't reach you."))
        host_ips = [a.strip() for a in (doh_answers(h, "A") or []) if is_ipv4(a.strip())]
        if s["mode"] == MODE_RECEIVE_ONLY:
            out.append(C("host-ip", f"{h} address", "info", f"In receive-only mode {h} should lead to your VPS: {', '.join(host_ips) or 'not found yet'}."))
        elif not host_ips:
            out.append(C("host-ip", f"{h} points to this connection", "fail", f"{h} has no address in DNS yet.", "Add the address record from the DNS list."))
        elif ip in host_ips:
            out.append(C("host-ip", f"{h} points to this connection", "ok", f"{h} leads to {ip}."))
        else:
            out.append(C("host-ip", f"{h} points to this connection", "fail", f"{h} leads to {', '.join(host_ips)}, but this connection is {ip}.",
                         f"Update the address record, or your dynamic DNS service, to {ip}."))
        if s["mode"] == MODE_DIRECT:
            ptr = [a.strip().removesuffix(".").lower() for a in (doh_answers(".".join(reversed(ip.split("."))) + ".in-addr.arpa", "PTR") or [])]
            t = f"Reverse DNS (PTR) of {ip}"
            if not ptr:
                out.append(C("ptr", t, "warn", "No reverse DNS is set. Big mail providers may reject or junk your mail.",
                             f"Ask your internet provider to set the PTR record of {ip} to {h}. Only they can."))
            elif h in ptr:
                out.append(C("ptr", t, "ok", f"{ip} is named {h}."))
            else:
                out.append(C("ptr", t, "warn", f"{ip} is named {', '.join(ptr)}, not {h}.", f"Ask your internet provider to set it to {h}."))
        return out

    def dns_checks(self, s: dict) -> list[dict]:
        records = dns_records(s, self.dkim(s))
        futures = [(rec, self.pool.submit(doh_answers, rec["name"], rec["type"])) for rec in records]
        out = []
        for rec, f in futures:
            optional = rec["group"] == "optional"
            base = {"id": "dns-" + rec["id"], "group": "dns", "title": f"{rec['type']} {rec['name']}", "fix": ""}
            if rec["pending"]:
                out.append({**base, "status": "info" if optional else "warn", "detail": "Not ready yet: " + rec["note"]})
                continue
            try:
                answers = f.result(timeout=15)
            except Exception:
                answers = None
            if answers is None:
                out.append({**base, "status": "warn", "detail": "Couldn't look this up (no internet, or the DNS service didn't answer)."})
                continue
            st = compare(rec, answers)
            if st == "ok":
                out.append({**base, "status": "ok", "detail": "Found, and it matches."})
            elif st == "missing":
                out.append({**base, "status": "info" if optional else "fail", "detail": hint_for(rec, st),
                            "fix": "" if optional else "Add the record from the DNS list."})
            else:
                out.append({**base, "status": "warn", "detail": hint_for(rec, st), "fix": "Compare it with the suggested record."})
        return out

    def accounts(self, method: str, seg: list[str], body: dict) -> tuple[int, object]:
        if method == "GET" and not seg:
            if not listening(HTTP):
                return 409, {"error": "The mail server isn't running"}
            admin = self._read("admin-user")
            rows = self.json_lines(self.cli(["query", "Account", "--json", "--fields", "name,emailAddress"]))
            return 200, {"accounts": [{"id": str(r.get("id", "")), "name": r.get("name", ""), "email": r.get("emailAddress", ""),
                                       "admin": r.get("emailAddress") == admin} for r in rows]}
        if method == "POST" and not seg:
            s = self.saved()
            if not s:
                return 409, {"error": "Answer the setup questions first"}
            name = account_name(str(body.get("name") or ""))
            if not name:
                return 400, {"error": "Use letters, digits, dots, dashes or underscores for the name, like alice"}
            given = str(body.get("password") or "")
            if given and not valid_password(given):
                return 400, {"error": "The password needs 8 to 128 characters"}
            password = given or generate_password()
            dom = next((r for r in self.json_lines(self.cli(["query", "Domain", "--json", "--fields", "name"])) if r.get("name") == s["domain"]), None)
            if not dom:
                return 409, {"error": f"The domain {s['domain']} isn't in the mail server yet; wait for it to finish starting"}
            account = {"@type": "User", "name": name, "domainId": dom.get("id"), "credentials": {"0": {"@type": "Password", "secret": password}}}
            out = self.cli(["create", "Account", "--json", json.dumps(account)])
            m = next((re.search(r"Created Account (\S+)", x) for x in out if "Created Account" in x), None)
            return 200, {"id": m.group(1) if m else None, "email": f"{name}@{s['domain']}", "password": password, "generated": not given}
        if method == "POST" and len(seg) == 2 and seg[1] == "password":
            if not _ID.fullmatch(seg[0]):
                return 400, {"error": "Invalid account"}
            given = str(body.get("password") or "")
            if given and not valid_password(given):
                return 400, {"error": "The password needs 8 to 128 characters"}
            password = given or generate_password()
            self.cli(["update", "Account", seg[0], "--json", json.dumps({"credentials": {"0": {"@type": "Password", "secret": password}}})])
            return 200, {"password": password, "generated": not given}
        if method == "DELETE" and len(seg) == 1:
            if not _ID.fullmatch(seg[0]):
                return 400, {"error": "Invalid account"}
            rows = self.json_lines(self.cli(["query", "Account", "--json", "--fields", "name,emailAddress"]))
            row = next((r for r in rows if str(r.get("id")) == seg[0]), None)
            if not row:
                return 404, {"error": "No such account"}
            if row.get("emailAddress") == self._read("admin-user"):
                return 409, {"error": "The admin account can't be deleted here"}
            self.cli(["delete", "Account", "--ids", seg[0]])
            return 200, {"ok": True}
        return 404, {"error": "No such mail endpoint"}

    def certificate(self, body: dict) -> tuple[int, object]:
        cert, key = certificate(body)
        path = os.path.join(self.setup_dir, "certificate.json")
        try:
            self.write("certificate.json", json.dumps({"certificate": {"@type": "Text", "value": cert}, "privateKey": {"@type": "Text", "secret": key}}))
            before = [str(r.get("id")) for r in self.json_lines(self.cli(["query", "Certificate", "--json"]))]
            out = self.cli(["create", "Certificate", "--file", "/var/lib/stalwart/setup/certificate.json"])
            m = next((re.search(r"Created Certificate (\S+)", x) for x in out if "Created Certificate" in x), None)
            if not m:
                return 502, {"error": "The mail server didn't report the new certificate"}
            self.cli(["update", "SystemSettings", "--json", json.dumps({"defaultCertificateId": m.group(1)})])
            if before:
                try:
                    self.cli(["delete", "Certificate", "--ids", ",".join(before)])
                except RuntimeError:
                    pass
        finally:
            try:
                os.remove(path)
            except OSError:
                pass
        self.restart()
        return 200, {"ok": True}


def _cert_info(der: bytes) -> dict:
    """Subject alternative names, expiry and whether it's self-signed, read with the system's openssl."""
    import subprocess
    import calendar
    import time as _t
    r = subprocess.run(["openssl", "x509", "-inform", "DER", "-noout", "-subject", "-issuer", "-enddate", "-ext", "subjectAltName"],
                       input=der, capture_output=True, timeout=10)
    text = r.stdout.decode(errors="replace")
    subject = re.search(r"^subject=(.*)$", text, re.M)
    issuer = re.search(r"^issuer=(.*)$", text, re.M)
    end = re.search(r"^notAfter=(.*)$", text, re.M)
    not_after = None
    if end:
        try:
            not_after = calendar.timegm(_t.strptime(end.group(1).strip().replace("  ", " "), "%b %d %H:%M:%S %Y %Z"))
        except ValueError:
            pass
    return {"names": re.findall(r"DNS:([^,\s]+)", text), "not_after": not_after,
            "self_signed": bool(subject and issuer and subject.group(1).strip() == issuer.group(1).strip())}
