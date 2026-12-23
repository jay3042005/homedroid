"""Network tools (NetworkTools.kt, NetworkCore.kt, NetworkDiscovery.kt): the phone's network, device discovery,
DNS, TCP scans and speed tests. The tools (nmap, iperf3, dig, whois, traceroute, ping, curl) are installed in
Alpine when the module is turned on and each run is a transient unit, so Cancel can stop it. Discovery probes the
phone's own /24 over TCP, asks SSDP, and reads the kernel's neighbour table (mDNS needs Android's NsdManager)."""
from __future__ import annotations

import ipaddress
import json
import re
import shlex
import socket
import subprocess
import threading
import time
import urllib.parse

TOOLS = ("ping", "traceroute", "dns", "scan", "http", "whois", "iperf", "speed", "tcp")
DISCOVERY_PORTS = (22, 80, 443, 445, 554, 8080, 8443, 9100)
PACKAGES = "nmap iperf3 bind-tools whois traceroute iputils-ping curl"
MAX_OUTPUT = 128 * 1024
CURL_FORMAT = ("\\nDNS=%{time_namelookup}\\nConnect=%{time_connect}\\nTLS=%{time_appconnect}\\nFirstByte=%{time_starttransfer}"
               "\\nTotal=%{time_total}\\nStatus=%{response_code}\\nDownload=%{speed_download}\\nUpload=%{speed_upload}\\n")
CURL = ["curl", "--silent", "--show-error", "--connect-timeout", "10", "--max-time", "50", "--proto", "=http,https",
        "--output", "/dev/null", "--write-out", CURL_FORMAT]
_LABEL = re.compile(r"[a-zA-Z0-9]([a-zA-Z0-9-]{0,61}[a-zA-Z0-9])?")


def ipv4(s: str) -> bool:
    return bool(re.fullmatch(r"[0-9]{1,3}(\.[0-9]{1,3}){3}", s)) and all(int(x) <= 255 for x in s.split("."))


def host(s: str) -> str:
    if not 1 <= len(s) <= 253 or s.startswith("-"):
        raise ValueError("Enter a hostname, IPv4 or IPv6 address")
    if ":" in s:
        lit = s.split("%", 1)[0]
        ok = bool(re.fullmatch(r"[0-9a-fA-F:.]+(%[a-zA-Z0-9_.-]{1,32})?", s))
        try:
            ok = ok and isinstance(ipaddress.ip_address(lit), ipaddress.IPv6Address)
        except ValueError:
            ok = False
    elif re.fullmatch(r"[0-9.]+", s):
        ok = ipv4(s)
    else:
        ok = all(_LABEL.fullmatch(x) for x in s.removesuffix(".").split("."))
    if not ok:
        raise ValueError("Enter a valid hostname, IPv4 or IPv6 address")
    return s


def port(s) -> int:
    s = str(s)
    if not re.fullmatch(r"[0-9]{1,5}", s) or not 1 <= int(s) <= 65535:
        raise ValueError("Port must be between 1 and 65535")
    return int(s)


def ports(s: str) -> str:
    if not 1 <= len(s) <= 256:
        raise ValueError("Enter ports or ranges, like 22,80,8000-8080")
    for part in s.split(","):
        r = part.split("-")
        if len(r) not in (1, 2):
            raise ValueError("Use comma-separated ports or ranges")
        if len(r) == 2 and port(r[1]) < port(r[0]):
            raise ValueError("Port range must be in ascending order")
        port(r[0])
    return s


def subnet(s: str) -> list[str]:
    parts = s.split("/")
    if len(parts) != 2 or not ipv4(parts[0]) or not re.fullmatch(r"[0-9]{2}", parts[1]) or not 24 <= int(parts[1]) <= 32:
        raise ValueError("Scan one IPv4 subnet of /24 or smaller")
    net = ipaddress.ip_network(s, strict=False)
    return [str(a) for a in (net.hosts() if net.prefixlen < 31 else net)]


def target(s: str) -> str:
    subnet(s) if "/" in s else host(s)
    return s


def url(s: str) -> str:
    if not 1 <= len(s) <= 2048 or any(c.isspace() or ord(c) < 32 for c in s):
        raise ValueError("Enter an HTTP or HTTPS URL (up to 2048 characters)")
    u = urllib.parse.urlsplit(s)
    if u.scheme not in ("http", "https") or not u.hostname or "@" in u.netloc:
        raise ValueError("Enter an HTTP or HTTPS URL without credentials")
    host(u.hostname)
    try:
        u.port
    except ValueError:
        raise ValueError("Invalid URL port")
    return s


def command(kind: str, b: dict) -> list[str]:
    if kind not in TOOLS:
        raise ValueError("Unknown network tool")
    h = host(str(b.get("host") or "").strip()) if kind in ("ping", "traceroute", "dns", "whois", "iperf", "tcp") else ""
    if kind == "ping":
        return ["ping", "-c", "5", "-W", "2", h]
    if kind == "traceroute":
        return ["traceroute", "-n", "-m", "20", "-w", "1", "-q", "1", h]
    if kind == "dns":
        typ = b.get("type") or "A"
        if typ not in ("A", "AAAA", "MX", "TXT", "NS", "SOA", "PTR", "SRV", "CNAME"):
            raise ValueError("Unknown DNS record type")
        server = str(b.get("server") or "").strip()
        return ["dig", "+time=3", "+tries=1", *([f"@{host(server)}"] if server else []), "-p", str(port(b.get("port") or "53")), h, typ]
    if kind == "scan":
        p = str(b.get("ports") or "")
        hs = str(b.get("host") or "").strip()
        return ["nmap", "--unprivileged", "-sT", "-Pn", "-n", "--disable-arp-ping", "--host-timeout", "15s", "--max-retries", "1",
                "--max-parallelism", "16", *(["--top-ports", "100"] if not p.strip() else ["-p", ports(p)]),
                *(["-6"] if ":" in hs else []), target(hs)]
    if kind == "http":
        return CURL + ["--write-out", CURL_FORMAT + "%{certs}\\n", "--head", url(str(b.get("url") or "").strip())]
    if kind == "whois":
        return ["whois", h]
    if kind == "iperf":
        return ["iperf3", "-c", h, "-p", str(port(b.get("port") or "5201")), "-t", "10", "-J"]
    if kind == "speed":
        return CURL + ["https://speed.cloudflare.com/__down?bytes=10000000"]
    port(b.get("port") or "443")
    return []


def speed_upload() -> list[str]:
    return CURL + ["--data-binary", "@-", "https://speed.cloudflare.com/__up"]


def ssdp(text: str) -> dict:
    if not text.startswith("HTTP/1.1 200"):
        return {}
    out = {}
    for line in text[:8192].splitlines()[1:]:
        k, sep, v = line.partition(":")
        if sep and k.strip():
            out[k.strip().lower()] = v.strip()[:512]
    return out


def nmap(text: str) -> list[dict]:
    out, ip, found = [], "", []
    for line in text.splitlines():
        if line.startswith("Nmap scan report for "):
            if ip:
                out.append({"ip": ip, "ports": found})
            ip, found = line.split("for ", 1)[1].strip(), []
        m = re.match(r"^(\d+)/tcp\s+open\s", line)
        if m:
            found.append(int(m.group(1)))
    if ip:
        out.append({"ip": ip, "ports": found})
    return out


def dig(text: str) -> list[str]:
    return [x for x in text.splitlines() if x.strip() and not x.startswith(";")][:100]


def curl(text: str) -> dict:
    out = {}
    for line in text.splitlines():
        k, sep, v = line.partition("=")
        if sep and k in ("DNS", "Connect", "TLS", "FirstByte", "Total", "Status", "Download", "Upload"):
            try:
                f = float(v)
            except ValueError:
                continue
            if f == f and abs(f) != float("inf"):
                out[k] = f
        if line.startswith("Expire date:"):
            out["certExpiry"] = line.split(":", 1)[1].strip()
    return out


def iperf(text: str) -> dict:
    j = json.loads(text)
    end = j.get("end") or {}
    out = {"sentMbps": (end.get("sum_sent") or {}).get("bits_per_second", 0.0) / 1e6,
           "receivedMbps": (end.get("sum_received") or {}).get("bits_per_second", 0.0) / 1e6}
    if "error" in j:
        out["error"] = j["error"]
    return out


def ping_denied(text: str) -> bool:
    t = text.lower()
    return any(x in t for x in ("operation not permitted", "permission denied", "socket: permission", "cannot create socket",
                                "can't create raw socket"))


def _run(argv: list[str], timeout: float = 5) -> str:
    try:
        return subprocess.run(argv, capture_output=True, text=True, timeout=timeout).stdout
    except (OSError, subprocess.SubprocessError):
        return ""


class Job:
    def __init__(self, kind: str, alpine):
        self.kind, self.alpine = kind, alpine
        self.running, self.cancelled, self.fallback = True, False, False
        self.result = None
        self.error = None
        self.output = ""
        self.capped = False
        self.lock = threading.Lock()
        self.unit = f"homedroid-net-{kind}-{int(time.time() * 1000)}"
        self.proc = None
        self.sock = None

    def add(self, s: str) -> None:
        with self.lock:
            self._append(s + "\n")

    def _append(self, s: str) -> None:
        if self.capped:
            return
        self.output += s[:max(0, MAX_OUTPUT - len(self.output))]
        if len(self.output) >= MAX_OUTPUT:
            self.output += "\nOutput limit reached\n"
            self.capped = True

    def text(self) -> str:
        with self.lock:
            return self.output

    def scrub(self, pattern: str, repl: str) -> None:
        with self.lock:
            self.output = re.sub(pattern, repl, self.output)

    def cancel(self, reason: str = "Cancelled") -> None:
        self.cancelled = True
        self.add(reason)
        if self.sock:
            try:
                self.sock.close()
            except OSError:
                pass
        subprocess.run(["systemctl", "stop", f"{self.unit}.service"], capture_output=True)

    def run(self, argv: list[str], upload: bool = False) -> int:
        if self.cancelled:
            return -1
        self.unit = f"homedroid-net-{self.kind}-{int(time.time() * 1000)}"
        cmd = self.alpine.command("exec " + shlex.join(argv), unit=self.unit)
        p = self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE if upload else subprocess.DEVNULL, stdout=subprocess.PIPE,
                                         stderr=subprocess.STDOUT)
        writer = None
        if upload:
            def feed():
                try:
                    for _ in range(250):
                        if self.cancelled:
                            break
                        p.stdin.write(b"\0" * 8000)
                    p.stdin.close()
                except OSError:
                    pass
            writer = threading.Thread(target=feed, daemon=True)
            writer.start()
        while True:
            chunk = p.stdout.read1(2048) if hasattr(p.stdout, "read1") else p.stdout.read(2048)
            if not chunk:
                break
            with self.lock:
                self._append(chunk.decode("utf-8", "replace"))
        rc = p.wait()
        if writer:
            writer.join(1)
        self.proc = None
        return rc

    def json(self) -> dict:
        return {"kind": self.kind, "running": self.running, "cancelled": self.cancelled, "output": self.text(),
                "result": self.result, "error": self.error, "tcpFallback": self.fallback}


class Discovery:
    def __init__(self, ip_json=lambda: _run(["ip", "-j", "addr"])):
        self.ip_json = ip_json
        self.lock = threading.Lock()
        self.devices: dict[str, dict] = {}
        self.started = 0.0
        self.active = False
        self.sockets: set = set()

    def json(self) -> dict:
        with self.lock:
            return {"running": self.active, "devices": [
                {"ip": d["ip"], "name": d["name"], "sources": sorted(d["sources"]), "ports": sorted(d["ports"]),
                 "lastSeen": int(d["at"] * 1000), "found": d["at"] >= self.started} for d in self.devices.values()]}

    def own_subnet(self) -> list[str]:
        try:
            ifaces = json.loads(self.ip_json() or "[]")
        except ValueError:
            ifaces = []
        for i in sorted(ifaces, key=lambda i: not i.get("ifname", "").startswith("wl")):
            if "UP" not in i.get("flags", []) or i.get("ifname") == "lo":
                continue
            for a in i.get("addr_info", []):
                if a.get("family") == "inet" and not a.get("local", "").startswith("127."):
                    return subnet(f"{a['local']}/{max(24, int(a.get('prefixlen', 24)))}")
        raise ValueError("No local IPv4 network is available")

    def found(self, ip: str, name: str, source: str, p: int = 0) -> None:
        with self.lock:
            if not self.active or (len(self.devices) >= 512 and ip not in self.devices):
                return
            fresh = ip not in self.devices
            d = self.devices.setdefault(ip, {"ip": ip, "name": "", "sources": set(), "ports": set(), "at": 0})
            if d["at"] < self.started:
                d["sources"].clear()
                d["ports"].clear()
            if name.strip():
                d["name"] = name[:128]
            d["sources"].add(source)
            if 1 <= p <= 65535:
                d["ports"].add(p)
            d["at"] = time.time()
        if fresh:
            def reverse():
                try:
                    n = socket.gethostbyaddr(ip)[0]
                except OSError:
                    return
                with self.lock:
                    if not d["name"] and n != ip:
                        d["name"] = n[:128]
            threading.Thread(target=reverse, daemon=True).start()

    def scan(self) -> None:
        with self.lock:
            if self.active:
                raise RuntimeError("Discovery is already running")
        hosts = self.own_subnet()
        with self.lock:
            self.active, self.started = True, time.time()
        threading.Thread(target=self._run, args=(hosts,), name="network-discovery", daemon=True).start()

    def stop(self) -> None:
        with self.lock:
            self.active = False
        for s in list(self.sockets):
            try:
                s.close()
            except OSError:
                pass

    def _run(self, hosts: list[str]) -> None:
        try:
            threading.Thread(target=self._ssdp, daemon=True).start()
            self._neighbours()
            from concurrent.futures import ThreadPoolExecutor
            with ThreadPoolExecutor(16) as pool:
                for ip in hosts:
                    pool.submit(self._probe, ip)
            self._neighbours()
            left = 10 - (time.time() - self.started)
            if self.active and left > 0:
                time.sleep(left)
        finally:
            self.stop()

    def _probe(self, ip: str) -> None:
        for p in DISCOVERY_PORTS:
            if not self.active or time.time() - self.started > 45:
                return
            s = socket.socket()
            self.sockets.add(s)
            s.settimeout(0.25)
            try:
                s.connect((ip, p))
                self.found(ip, "", "TCP", p)
            except OSError:
                pass
            finally:
                self.sockets.discard(s)
                s.close()

    def _neighbours(self) -> None:
        try:
            for n in json.loads(_run(["ip", "-j", "neigh"]) or "[]"):
                if n.get("dst") and "lladdr" in n and "FAILED" not in n.get("state", []) and ":" not in n["dst"]:
                    self.found(n["dst"], "", "ARP")
        except ValueError:
            pass

    def _ssdp(self) -> None:
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
                self.sockets.add(s)
                s.settimeout(0.5)
                s.sendto(b'M-SEARCH * HTTP/1.1\r\nHOST: 239.255.255.250:1900\r\nMAN: "ssdp:discover"\r\nMX: 2\r\nST: ssdp:all\r\n\r\n',
                         ("239.255.255.250", 1900))
                end = time.time() + 5
                while self.active and time.time() < end:
                    try:
                        data, addr = s.recvfrom(8192)
                    except socket.timeout:
                        continue
                    h = ssdp(data.decode("utf-8", "replace"))
                    if h:
                        self.found(addr[0], h.get("server", ""), "SSDP")
        except OSError:
            pass


class NetworkTools:
    def __init__(self, config, alpine, jobs, metrics):
        self.config, self.alpine, self.jobs_log, self.metrics = config, alpine, jobs, metrics
        self.jobs: dict[str, Job] = {}
        self.discovery = Discovery()
        self.installing = False
        self.lock = threading.Lock()
        self.server_until = 0.0

    @property
    def enabled(self) -> bool:
        return bool(self.config.get("networkEnabled", False))

    def module(self) -> dict:
        return {"id": "network", "name": "Network tools", "description": "Phone network, device discovery, DNS, TCP scans and speed tests.",
                "port": 0, "kind": "core", "installed": True, "enabled": self.enabled,
                "state": "installing" if self.installing else "ready" if self.enabled else "stopped"}

    def enable(self, on: bool) -> str | None:
        with self.lock:
            if self.installing:
                return "Network packages are still installing"
            if not on:
                self.config.set("networkEnabled", False)
                for j in self.jobs.values():
                    j.cancel()
                self.discovery.stop()
                return None
            if self.enabled:
                return None
            self.installing = True

        def work():
            try:
                self.alpine.ensure(self.jobs_log.line)
                if self.alpine.run(f"apk add --no-cache {PACKAGES}", self.jobs_log.line, env={"HOMEDROID_JOB": "1"}) != 0:
                    return "Network package installation failed"
                self.config.set("networkEnabled", True)
                return None
            finally:
                self.installing = False
        if not self.jobs_log.start("Install Network tools", work, "Network tools"):
            self.installing = False
            return "Another install is running"
        return None

    def state(self) -> dict:
        try:
            ifaces = json.loads(_run(["ip", "-j", "addr"]) or "[]")
        except ValueError:
            ifaces = []
        interfaces = [{"name": i.get("ifname"), "addresses": [f"{a.get('local')}/{a.get('prefixlen')}" for a in i.get("addr_info", [])]}
                      for i in ifaces]
        try:
            gw = [r["gateway"] for r in json.loads(_run(["ip", "-j", "route", "show", "default"]) or "[]") if r.get("gateway")]
        except ValueError:
            gw = []
        ssid = None
        for line in _run(["nmcli", "-t", "-f", "active,ssid", "dev", "wifi"]).splitlines():
            if line.startswith("yes:"):
                ssid = line[4:].replace("\\:", ":") or None
                break
        dns = []
        try:
            with open("/run/systemd/resolve/resolv.conf") as f:
                dns = [l.split()[1] for l in f if l.startswith("nameserver ") and len(l.split()) > 1]
        except OSError:
            pass
        return {"enabled": self.enabled, "interfaces": interfaces, "ssid": ssid, "gateway": gw, "dns": dns,
                "metrics": self.metrics.sample(), "discovery": self.discovery.json(),
                "jobs": [j.json() for _, j in sorted(self.jobs.items())]}

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, object]:
        if method == "GET" and seg == ["enabled"]:
            return 200, {"enabled": self.enabled}
        if method == "GET" and not seg:
            return 200, self.state()
        if not self.enabled:
            return 409, {"error": "Turn on Network tools in Modules first"}
        try:
            if method == "POST" and seg == ["discover"]:
                self.discovery.scan()
                return 200, {"ok": True}
            if method == "POST" and seg == ["discover", "cancel"]:
                self.discovery.stop()
                return 200, {"ok": True}
            if method == "POST" and seg == ["server"]:
                return self.server(bool(body.get("enabled")))
            if method == "POST" and len(seg) == 2 and seg[0] == "run":
                kind = seg[1]
                argv = command(kind, body)
                return self.start(kind, 180 if kind == "scan" else 60, lambda job: self._tool(job, kind, argv, body))
            if method == "POST" and len(seg) == 2 and seg[0] == "cancel":
                j = self.jobs.get(seg[1])
                if j:
                    j.cancel()
                return 200, {"ok": True}
        except ValueError as e:
            return 400, {"error": str(e)}
        except RuntimeError as e:
            return 409, {"error": str(e)}
        return 404, {"error": "No such network endpoint"}

    def start(self, kind: str, seconds: int, block) -> tuple[int, dict]:
        with self.lock:
            if self.jobs.get(kind) and self.jobs[kind].running:
                return 409, {"error": "This tool is already running"}
            job = self.jobs[kind] = Job(kind, self.alpine)
        timer = threading.Timer(seconds, lambda: job.running and job.cancel(f"Timed out after {seconds} seconds"))
        timer.daemon = True
        timer.start()

        def run():
            try:
                block(job)
            except Exception as e:
                if not job.cancelled:
                    job.error = str(e) or "Tool failed"
                    job.add(job.error)
            finally:
                timer.cancel()
                job.running = False
        threading.Thread(target=run, name=f"network-{kind}", daemon=True).start()
        return 200, {"ok": True}

    def _tool(self, job: Job, kind: str, argv: list[str], body: dict) -> None:
        if kind == "tcp":
            return self._tcp(job, body)
        rc = job.run(argv)
        if kind in ("ping", "traceroute") and ping_denied(job.text()):
            job.add("This phone doesn't allow ping here; use the TCP check instead.")
            job.fallback = True
        if rc != 0 and not job.cancelled:
            raise RuntimeError(f"Tool exited with code {rc}")
        if kind == "scan":
            job.result = nmap(job.text())
        elif kind == "dns":
            job.result = dig(job.text())
        elif kind == "iperf":
            job.result = iperf(job.text())
        elif kind == "http":
            job.result = curl(job.text())
            job.scrub(r"-----BEGIN CERTIFICATE-----[\s\S]*?-----END CERTIFICATE-----", "(certificate)")
        elif kind == "speed":
            down = curl(job.text())
            if not 200 <= down.get("Status", 0) < 300:
                raise RuntimeError(f"Cloudflare download returned HTTP {int(down.get('Status', 0))}")
            job.add("Uploading 2 MB to Cloudflare…")
            if job.run(speed_upload(), upload=True) != 0 and not job.cancelled:
                raise RuntimeError("Upload failed")
            up = curl(job.text().rsplit("Uploading 2 MB to Cloudflare…", 1)[-1])
            if not 200 <= up.get("Status", 0) < 300:
                raise RuntimeError(f"Cloudflare upload returned HTTP {int(up.get('Status', 0))}")
            d, u, c = down.get("Download", 0) * 8 / 1e6, up.get("Upload", 0) * 8 / 1e6, down.get("Connect", 0) * 1000
            job.result = {"downloadMbps": d, "uploadMbps": u, "latencyMs": c}
            job.add(f"Download {d:.1f} Mbps; upload {u:.1f} Mbps; connection latency {c:.0f} ms")

    def _tcp(self, job: Job, b: dict) -> None:
        h = host(str(b.get("host") or "").strip())
        p = port(b.get("port") or "443")
        for _ in range(5):
            if job.cancelled:
                return
            at = time.monotonic()
            try:
                s = socket.create_connection((h, p), timeout=2)
                job.sock = s
                s.close()
                job.add(f"{h}:{p} connected in {(time.monotonic() - at) * 1000:.1f} ms")
            except OSError as e:
                if not job.cancelled:
                    job.add(f"{h}:{p} not found: {e}")
            finally:
                job.sock = None

    def server(self, on: bool) -> tuple[int, dict]:
        if not on:
            j = self.jobs.get("server")
            if j:
                j.cancel()
            return 200, {"ok": True}
        self.server_until = time.time() + 15
        if self.jobs.get("server") and self.jobs["server"].running:
            return 200, {"ok": True}

        def serve(job: Job):
            def lease():
                while job.running and not job.cancelled:
                    if time.time() >= self.server_until:
                        job.cancel("Server stopped: page lease expired")
                        return
                    time.sleep(1)
            threading.Thread(target=lease, daemon=True).start()
            rc = job.run(["iperf3", "-s", "-p", "5201"])
            if rc != 0 and not job.cancelled:
                raise RuntimeError(f"iperf3 server exited with code {rc}")
        return self.start("server", 3600, serve)
