"""The phone's own figures for /api/status, read from Linux's /proc and /sys.

On Android these come from BatteryManager, ActivityManager and TrafficStats (Device.kt, Metrics.kt);
here every figure is a file. Paths can be pointed elsewhere with [root] for tests.
"""

import os
import re
import socket
import subprocess
import threading
import time

# ---- ThermalCore, ported as is -------------------------------------------------------------------

_CPU_SENSOR = ["cpu", "tsens", "soc", "big", "little", "mtktscpu", "exynos"]
_NOT_THE_CHIP = ["batt", "bms", "charg", "fuel", "gauge", "capacity"]
_SPLIT = re.compile(r"[^a-z0-9]+")


def _words(t: str) -> list[str]:
    return [w for w in _SPLIT.split(t.strip().lower()) if w]


def _has_thermal_word(words: list[str]) -> bool:
    return any("therm" in w or "temp" in w or "thm" in w or "sensor" in w or w in ("tz", "usr") for w in words)


def is_cpu_sensor(zone_type: str) -> bool:
    t = zone_type.strip().lower()
    return any(c in t for c in _CPU_SENSOR) and not any(n in t for n in _NOT_THE_CHIP)


def _ambiguous_soc(zone_type: str) -> bool:
    w = _words(zone_type)
    return "soc" in w and not _has_thermal_word(w)


def _celsius(raw: float) -> float | None:
    v = raw / 1000 if raw > 1000 else raw
    return v if 5.0 <= v <= 130.0 else None


def hottest(zones: list[tuple[str, str]]) -> float | None:
    """The hottest CPU sensor among (zone type, temp text) pairs, to one decimal."""
    best = None
    for zone_type, raw in zones:
        if not is_cpu_sensor(zone_type):
            continue
        try:
            value = float(raw.strip())
        except ValueError:
            continue
        if value <= 1000 and _ambiguous_soc(zone_type):
            continue
        c = _celsius(value)
        if c is not None and (best is None or c > best):
            best = c
    return round(best, 1) if best is not None else None


def thermal_label(cpu_temp: float | None) -> str:
    """Android's thermal status, from the CPU temperature since Linux has no PowerManager."""
    if cpu_temp is None:
        return "unknown"
    if cpu_temp >= 90:
        return "critical"
    if cpu_temp >= 80:
        return "throttling"
    if cpu_temp >= 70:
        return "hot"
    if cpu_temp >= 60:
        return "warm"
    return "normal"


# ---- files ---------------------------------------------------------------------------------------

def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def battery_dir(root: str = "/") -> str | None:
    """The phone's battery in /sys/class/power_supply: "battery" on MediaTek kernels, else the first of type Battery."""
    base = os.path.join(root, "sys/class/power_supply")
    preferred = os.path.join(base, "battery")
    if os.path.isdir(preferred):
        return preferred
    try:
        names = sorted(os.listdir(base))
    except OSError:
        return None
    for n in names:
        if _read(os.path.join(base, n, "type")) == "Battery":
            return os.path.join(base, n)
    return None


def battery_temp_c(root: str = "/") -> float | None:
    """Battery temperature: power_supply reports tenths of a degree (0 means no reading), as Android's does."""
    d = battery_dir(root)
    raw = _read(os.path.join(d, "temp")) if d else None
    try:
        tenths = int(raw)
    except (TypeError, ValueError):
        return None
    c = tenths / 10.0
    return c if tenths != 0 and -20.0 <= c <= 100.0 else None


def battery(root: str = "/") -> tuple[int | None, bool]:
    d = battery_dir(root)
    if not d:
        return None, False
    try:
        pct = int(_read(os.path.join(d, "capacity")) or "")
    except ValueError:
        pct = None
    status = (_read(os.path.join(d, "status")) or "").lower()
    charging = status in ("charging", "full")
    return pct, charging


def cpu_temp_c(root: str = "/") -> float | None:
    base = os.path.join(root, "sys/class/thermal")
    zones = []
    try:
        names = os.listdir(base)
    except OSError:
        return None
    for n in names:
        if not n.startswith("thermal_zone"):
            continue
        t = _read(os.path.join(base, n, "type"))
        if t is None or not is_cpu_sensor(t):
            continue
        v = _read(os.path.join(base, n, "temp"))
        if v is not None:
            zones.append((t, v))
    return hottest(zones)


def meminfo(text: str) -> dict[str, int]:
    """/proc/meminfo as kB values."""
    out = {}
    for line in text.splitlines():
        m = re.match(r"(\w+):\s+(\d+)", line)
        if m:
            out[m.group(1)] = int(m.group(2))
    return out


def model(root: str = "/") -> str:
    for p in ("proc/device-tree/model", "sys/firmware/devicetree/base/model", "sys/devices/virtual/dmi/id/product_name"):
        v = _read(os.path.join(root, p))
        if v:
            return v.rstrip("\x00")
    return socket.gethostname()


def os_name(root: str = "/") -> str:
    text = _read(os.path.join(root, "etc/os-release")) or ""
    m = re.search(r'^PRETTY_NAME="?([^"\n]*)"?', text, re.M)
    return m.group(1) if m else "Linux"


def kernel() -> str:
    return os.uname().release


def ipv4s() -> list[str]:
    try:
        out = subprocess.run(["ip", "-4", "-o", "addr", "show", "scope", "global"], capture_output=True, text=True, timeout=3).stdout
    except (OSError, subprocess.SubprocessError):
        return []
    return [m.group(1) for m in re.finditer(r"\binet (\d+\.\d+\.\d+\.\d+)/", out)]


def cpu_ticks(stat_text: str) -> tuple[int, int]:
    """(busy, total) jiffies from the first line of /proc/stat. On Linux the whole system is visible, unlike in the app."""
    f = stat_text.splitlines()[0].split()[1:]
    v = [int(x) for x in f[:8]]
    idle = v[3] + (v[4] if len(v) > 4 else 0)
    total = sum(v)
    return total - idle, total


def net_bytes(dev_text: str) -> tuple[int, int]:
    """Received and sent bytes over every interface but loopback, from /proc/net/dev."""
    rx = tx = 0
    for line in dev_text.splitlines()[2:]:
        if ":" not in line:
            continue
        name, rest = line.split(":", 1)
        if name.strip() == "lo":
            continue
        f = rest.split()
        if len(f) >= 9:
            rx += int(f[0])
            tx += int(f[8])
    return rx, tx


class Metrics:
    """Rates between two polls, like Metrics.sample: several browsers polling don't divide tiny deltas."""

    def __init__(self, root: str = "/"):
        self.root = root
        self.lock = threading.Lock()
        self.last_at = 0.0
        self.last_cpu = (0, 0)
        self.last_net = (0, 0)
        self.cpu = 0.0
        self.rx = 0
        self.tx = 0

    def sample(self) -> dict:
        now = time.monotonic()
        stat = _read(os.path.join(self.root, "proc/stat")) or "cpu 0 0 0 0"
        busy, total = cpu_ticks(stat)
        rx_total, tx_total = net_bytes(_read(os.path.join(self.root, "proc/net/dev")) or "")
        with self.lock:
            dt = now - self.last_at
            if self.last_at and dt >= 1:
                dbusy, dtotal = busy - self.last_cpu[0], total - self.last_cpu[1]
                self.cpu = max(0.0, min(100.0, dbusy * 100.0 / dtotal)) if dtotal > 0 else 0.0
                self.rx = int(max(0, rx_total - self.last_net[0]) / dt)
                self.tx = int(max(0, tx_total - self.last_net[1]) / dt)
            if not self.last_at or dt >= 1:
                self.last_at, self.last_cpu, self.last_net = now, (busy, total), (rx_total, tx_total)
            cpu_t = cpu_temp_c(self.root)
            return {
                "cpu": round(self.cpu, 1),
                "cores": os.cpu_count() or 1,
                "rxBps": self.rx,
                "txBps": self.tx,
                "cpuTemp": cpu_t,
                "thermal": thermal_label(cpu_t),
            }


def status(metrics: Metrics, state_dir: str, version: str, node_id: str, node_name: str, root: str = "/") -> dict:
    """GET /api/status, in the shape Dashboard.status() gives."""
    mem = meminfo(_read(os.path.join(root, "proc/meminfo")) or "")
    pct, charging = battery(root)
    btemp = battery_temp_c(root)
    try:
        st = os.statvfs(state_dir)
        free_mb = st.f_bavail * st.f_frsize // (1024 * 1024)
        total_mb = st.f_blocks * st.f_frsize // (1024 * 1024)
    except OSError:
        free_mb = total_mb = 0
    try:
        uptime = int(float((_read(os.path.join(root, "proc/uptime")) or "0").split()[0]))
    except ValueError:
        uptime = 0
    return {
        "model": model(root),
        # The dashboard shows "Android <android>"; it shows "os" instead when it's there.
        "android": kernel(),
        "os": f"{os_name(root)} · Linux {kernel()}",
        "battery": pct if pct is not None else 0,
        "batteryTemp": btemp if btemp is not None else 0.0,
        "charging": charging,
        "hot": btemp is not None and btemp >= 45,
        "ramFreeMb": mem.get("MemAvailable", mem.get("MemFree", 0)) // 1024,
        "ramTotalMb": mem.get("MemTotal", 0) // 1024,
        "storageFreeMb": free_mb,
        "storageTotalMb": total_mb,
        "ips": ipv4s(),
        "uptime": uptime,
        "running": True,
        "platform": "linux",
        "version": version,
        "metrics": metrics.sample(),
        "node": {"id": node_id, "name": node_name},
    }
