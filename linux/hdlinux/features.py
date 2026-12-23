"""Root features of the C65 branch, for Linux: charge current limit, thermal guard, Wi-Fi watchdog and zram.

The app runs these through `su` (Root*.kt); homedroidd already runs as root, so they write /sys and
/proc directly. Settings, validation and the /api/root JSON keep the app's shapes, so the dashboard's
Root page works unchanged. Pure decisions live in plain functions with tests in tests/test_features.py.
"""

import glob
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time

from . import device


class Invalid(Exception):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


class Outcome:
    def __init__(self, ok: bool, code: str = "ok", detail: str = ""):
        self.ok, self.code, self.detail = ok, code, detail[:300]

    def json(self, at: float) -> dict:
        return {"ok": self.ok, "code": self.code, "detail": self.detail, "time": int(at)}


OK = Outcome(True)


def unsupported(detail: str) -> Outcome:
    return Outcome(False, "unsupported", detail)


def failed(detail: str) -> Outcome:
    return Outcome(False, "failed", detail)


def _whole(v) -> int | None:
    if isinstance(v, bool) or not isinstance(v, (int, float)) or v != int(v):
        return None
    return int(v)


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _write(path: str, text: str) -> bool:
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
        return True
    except OSError:
        return False


class Feature:
    id = ""
    revert_on_stop = False
    disable_on_apply_failure = False

    def __init__(self, store):
        # store: (feature id) -> dict persisted beside the config, for values to restore.
        self.store = store

    def settings(self, posted: dict, current: dict) -> dict:
        return current

    def apply(self, settings: dict) -> Outcome:
        return OK

    def revert(self, settings: dict) -> Outcome:
        return OK

    def status(self, settings: dict) -> dict:
        return {}

    def action(self, name: str, body: dict, settings: dict) -> Outcome | None:
        return None

    def stop(self) -> None:
        pass


# ---- charge current limit (RootChargeCurrentCore) -----------------------------------------------

CC_MIN_MA, CC_MAX_MA, CC_DEFAULT_MA = 100, 6000, 1000
CC_RECHECK_S = 300
CC_NONE = "This phone has no charge current control that Homedroid may use: charging is managed by the system"
UNLIMITED_U32 = 4294967295
# The same controls the app probes: MediaTek downstream kernels (the C65's Helio G85 included) first.
CC_CONTROLS = [
    ("/sys/class/power_supply/battery/constant_charge_current_max", "decimal_ua"),
    ("/sys/class/power_supply/mtk-master-charger/constant_charge_current_max", "decimal_ua"),
    ("/sys/devices/platform/charger/chg1_current", "hex_ua"),
    ("/sys/bus/platform/drivers/charger/*/chg1_current", "hex_ua"),
    ("/sys/class/power_supply/main/constant_charge_current_max", "decimal_ua"),
]


def cc_settings(posted: dict, current: dict) -> dict:
    if "ma" in posted:
        ma = _whole(posted["ma"])
        if ma is None:
            raise Invalid("invalid_ma", "The limit is a whole number of milliamps")
    else:
        ma = current.get("ma", CC_DEFAULT_MA)
    if not CC_MIN_MA <= ma <= CC_MAX_MA:
        raise Invalid("invalid_ma", f"The limit is {CC_MIN_MA} to {CC_MAX_MA} mA")
    return {"ma": ma}


def cc_encode(fmt: str, ua: int) -> str:
    if fmt == "hex_ua":
        return "ffffffff" if ua < 0 or ua >= UNLIMITED_U32 else format(ua, "x")
    return str(ua)


def cc_parse(text: str | None) -> int | None:
    if text is None:
        return None
    t = text.split()[0] if text.split() else ""
    try:
        return int(t)
    except ValueError:
        try:
            return int(t, 16)
        except ValueError:
            return None


def cc_shown_ma(value: int | None) -> int | None:
    if value is None or value < 0 or value >= UNLIMITED_U32:
        return None
    return value // 1000


def cc_detect(root: str = "/") -> list[tuple[str, str, int | None]]:
    found = []
    for pattern, fmt in CC_CONTROLS:
        for path in sorted(glob.glob(os.path.join(root, pattern.lstrip("/")))):
            if os.path.exists(path):
                found.append((path, fmt, cc_parse(_read(path))))
    return found


class ChargeCurrent(Feature):
    id = "charge-current"
    disable_on_apply_failure = True

    def __init__(self, store, root: str = "/"):
        super().__init__(store)
        self.root = root
        self.found = None
        self.scanned = 0.0
        self.applied_ma = None
        self.timer = None
        self.lock = threading.Lock()

    def settings(self, posted, current):
        return cc_settings(posted, current)

    def scan(self):
        found = cc_detect(self.root)
        self.found = found[0] if found else None
        self.scanned = time.time()

    def _set(self, path: str, fmt: str, ua: int) -> int | None:
        _write(path, cc_encode(fmt, ua) + "\n")
        return cc_parse(_read(path))

    def _apply_once(self, ma: int) -> Outcome:
        if self.found is None:
            self.scan()
        if self.found is None:
            return unsupported(CC_NONE)
        path, fmt, before = self.found
        prev = self.store.get(self.id) or {}
        if "value" not in prev:
            self.store.set(self.id, {"path": path, "format": fmt, "value": before})
        ua = ma * 1000
        learned = (self.store.get(self.id) or {}).get("learned")
        order = [learned] if learned else ["decimal_ua", "hex_ua"]
        for f in order:
            back = self._set(path, f, ua)
            if back == ua:
                s = self.store.get(self.id) or {}
                s["learned"] = f
                self.store.set(self.id, s)
                self.found = (path, f, back)
                self.applied_ma = ma
                return OK
        # Nothing took: put the old value back so the charger isn't left at 0 mA.
        restore = before if before else UNLIMITED_U32
        for f in (fmt, "hex_ua" if fmt == "decimal_ua" else "decimal_ua"):
            if self._set(path, f, restore) == restore:
                break
        self.found = (path, fmt, cc_parse(_read(path)))
        return failed(f"The kernel did not take {ma} mA on {path}")

    def apply(self, settings):
        with self.lock:
            o = self._apply_once(settings.get("ma", CC_DEFAULT_MA))
            if o.ok:
                self._schedule(settings)
            return o

    def _schedule(self, settings):
        if self.timer:
            self.timer.cancel()
        # Chargers reset the limit on replug; set it again every few minutes while it's on.
        self.timer = threading.Timer(CC_RECHECK_S, lambda: self.apply(settings))
        self.timer.daemon = True
        self.timer.start()

    def revert(self, settings):
        with self.lock:
            if self.timer:
                self.timer.cancel()
                self.timer = None
            prev = self.store.get(self.id)
            self.applied_ma = None
            if not prev or "path" not in prev:
                return OK
            value = prev.get("value") or UNLIMITED_U32
            fmt = prev.get("learned") or prev.get("format", "decimal_ua")
            back = self._set(prev["path"], fmt, value)
            self.store.set(self.id, {"learned": prev.get("learned")} if prev.get("learned") else {})
            self.scan()
            return OK if back == value or (value >= UNLIMITED_U32 and back in (UNLIMITED_U32, -1)) else failed("Could not restore the earlier limit")

    def status(self, settings):
        path, fmt, value = self.found or (None, None, None)
        return {"control": path, "format": fmt, "currentMa": cc_shown_ma(value), "scanned": int(self.scanned),
                "appliedMa": self.applied_ma, "recheckS": CC_RECHECK_S}

    def action(self, name, body, settings):
        if name != "scan":
            return None
        self.scan()
        return OK if self.found else unsupported(CC_NONE)

    def stop(self):
        if self.timer:
            self.timer.cancel()


# ---- thermal guard (RootThermalGuardCore) ---------------------------------------------------------

TG_HIGH, TG_LOW, TG_MIN, TG_MAX, TG_GAP = 45, 40, 30, 60, 3
TG_CHECK_S = 30
_MODULE_ID = re.compile(r"[a-z0-9][a-z0-9._-]{0,63}")


def tg_settings(posted: dict, current: dict) -> dict:
    base = tg_lenient(current)
    high, low, modules = base["high"], base["low"], base["modules"]
    if "high" in posted:
        high = _whole(posted["high"])
        if high is None or not TG_MIN <= high <= TG_MAX:
            raise Invalid("invalid_temp", f"Temperatures are whole degrees from {TG_MIN} to {TG_MAX} °C")
    if "low" in posted:
        low = _whole(posted["low"])
        if low is None or not TG_MIN <= low <= TG_MAX:
            raise Invalid("invalid_temp", f"Temperatures are whole degrees from {TG_MIN} to {TG_MAX} °C")
    if high - low < TG_GAP:
        raise Invalid("invalid_band", f"Resume at least {TG_GAP} °C below the pause temperature")
    if "modules" in posted:
        a = posted["modules"]
        if not isinstance(a, list) or len(a) > 64:
            raise Invalid("invalid_modules", "modules is a list of module ids")
        modules = []
        for m in a:
            if not isinstance(m, str) or not _MODULE_ID.fullmatch(m.strip()):
                raise Invalid("invalid_modules", "modules is a list of module ids")
            if m.strip() not in modules:
                modules.append(m.strip())
    return {"high": high, "low": low, "modules": modules}


def tg_lenient(j: dict) -> dict:
    high = j.get("high", TG_HIGH)
    high = high if isinstance(high, int) and TG_MIN <= high <= TG_MAX else TG_HIGH
    low = j.get("low", TG_LOW)
    low = low if isinstance(low, int) and TG_MIN <= low <= TG_MAX and high - low >= TG_GAP else high - (TG_HIGH - TG_LOW)
    mods = [m for m in j.get("modules", []) if isinstance(m, str) and _MODULE_ID.fullmatch(m)]
    return {"high": high, "low": low, "modules": mods}


def tg_decide(temp: float | None, paused: bool, s: dict) -> str | None:
    """PAUSE at high, RESUME at low; a missing reading never pauses and releases a hold."""
    if temp is None:
        return "resume" if paused else None
    if not paused and temp >= s["high"] and s["modules"]:
        return "pause"
    if paused and temp <= s["low"]:
        return "resume"
    return None


class ThermalGuard(Feature):
    id = "thermal-guard"
    revert_on_stop = True

    def __init__(self, store, modules, log, root: str = "/"):
        """[modules]: the module manager (installed(), hold(key, ids), release(key))."""
        super().__init__(store)
        self.modules, self.log, self.root = modules, log, root
        self.thread = None
        self.stop_event = threading.Event()
        self.held: list[str] = []
        self.since = 0.0
        self.last_temp = None
        self.current = tg_lenient({})

    def settings(self, posted, current):
        return tg_settings(posted, current)

    def _check(self):
        s = self.current
        temp = device.battery_temp_c(self.root)
        self.last_temp = temp
        d = tg_decide(temp, bool(self.held), s)
        if d == "pause":
            installed = {a.id for a in self.modules.installed()}
            ids = [m for m in s["modules"] if m in installed]
            if ids:
                self.held, self.since = ids, time.time()
                self.log(f"Thermal guard: battery at {temp:.1f} °C, pausing {', '.join(ids)}")
                self.modules.hold("thermal-guard", ids)
        elif d == "resume":
            self.log("Thermal guard: no battery temperature, starting the paused modules again" if temp is None
                     else f"Thermal guard: battery down to {temp:.1f} °C, starting the paused modules again")
            self.held, self.since = [], 0.0
            self.modules.release("thermal-guard")

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self._check()
            except Exception as e:  # a broken read must not end the guard
                self.log(f"Thermal guard: {e}")
            self.stop_event.wait(TG_CHECK_S)

    def apply(self, settings):
        self.current = tg_lenient(settings)
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._loop, name="thermal-guard", daemon=True)
            self.thread.start()
        if device.battery_temp_c(self.root) is None:
            return unsupported("This phone reports no battery temperature in /sys/class/power_supply")
        return OK

    def revert(self, settings):
        self.stop_event.set()
        if self.held:
            self.held = []
            self.modules.release("thermal-guard")
        return OK

    def stop(self):
        self.revert({})

    def status(self, settings):
        s = tg_lenient(settings)
        t = self.last_temp if self.last_temp is not None else device.battery_temp_c(self.root)
        return {"high": s["high"], "low": s["low"], "tempC": round(t, 1) if t is not None else None, "paused": self.held,
                "since": int(self.since), "modules": [{"id": a.id, "name": a.name} for a in self.modules.installed()]}


# ---- Wi-Fi watchdog (RootWifiWatchdogCore) --------------------------------------------------------

WW_CHECK_S, WW_DEFAULT_FAILURES, WW_MIN, WW_MAX = 60, 3, 2, 10
WW_IFACE = "wlan0"
WW_BASE_BACKOFF_S, WW_MAX_BACKOFF_S = 300, 3600
_IFACE = re.compile(r"[A-Za-z0-9_.-]{1,15}")


def valid_ipv4(s: str) -> bool:
    try:
        ipaddress.IPv4Address(s)
        return s.count(".") == 3
    except ValueError:
        return False


def ww_settings(posted: dict, current: dict) -> dict:
    base = ww_lenient(current)
    if "failures" in posted:
        f = _whole(posted["failures"])
        if f is None or not WW_MIN <= f <= WW_MAX:
            raise Invalid("invalid_failures", f"Failed checks before a restart is {WW_MIN} to {WW_MAX}")
        base["failures"] = f
    if "target" in posted:
        t = posted["target"]
        if not isinstance(t, str) or (t.strip() and not valid_ipv4(t.strip())):
            raise Invalid("invalid_target", "The address to check is an IPv4 address, or empty for the gateway")
        base["target"] = t.strip()
    if "iface" in posted:
        i = posted["iface"].strip() if isinstance(posted["iface"], str) else ""
        if not _IFACE.fullmatch(i):
            raise Invalid("invalid_iface", "The interface is a name like wlan0")
        base["iface"] = i
    return base


def ww_lenient(j: dict) -> dict:
    f = j.get("failures", WW_DEFAULT_FAILURES)
    t = j.get("target", "")
    i = j.get("iface", WW_IFACE)
    return {
        "failures": f if isinstance(f, int) and WW_MIN <= f <= WW_MAX else WW_DEFAULT_FAILURES,
        "target": t.strip() if isinstance(t, str) and (not t.strip() or valid_ipv4(t.strip())) else "",
        "iface": i.strip() if isinstance(i, str) and _IFACE.fullmatch(i.strip()) else WW_IFACE,
    }


def ww_parse_probe(addr_text: str, route_text: str, iface: str) -> tuple[str | None, str | None]:
    """(address, gateway) of [iface] from `ip -4 -o addr show dev X` and `ip -4 route show table all`."""
    address = gateway = None
    m = re.search(r"\binet (\d+\.\d+\.\d+\.\d+)/", addr_text)
    if m and valid_ipv4(m.group(1)):
        address = m.group(1)
    for line in route_text.splitlines():
        t = line.split()
        if not t or t[0] != "default":
            continue
        dev = t[t.index("dev") + 1] if "dev" in t and t.index("dev") + 1 < len(t) else None
        via = t[t.index("via") + 1] if "via" in t and t.index("via") + 1 < len(t) else None
        if dev == iface and via and valid_ipv4(via):
            gateway = via
            break
    return address, gateway


def ww_backoff_s(restarts: int) -> int:
    s = WW_BASE_BACKOFF_S
    for _ in range(max(0, restarts - 1)):
        s = min(s * 2, WW_MAX_BACKOFF_S)
    return s


def ww_step(state: dict, health: str, now_ms: int, s: dict) -> tuple[dict, bool]:
    """The state after a check that found [health], and whether to restart Wi-Fi now (RootWifiWatchdogCore.step)."""
    if health == "wifi_off":
        return {**state, "failures": 0}, False
    if health == "up":
        return {"failures": 0, "restarts": 0, "lastRestartAt": 0, "nextAllowedAt": 0}, False
    failures = state["failures"] + 1
    if failures >= s["failures"] and now_ms >= state["nextAllowedAt"]:
        restarts = state["restarts"] + 1
        return {"failures": 0, "restarts": restarts, "lastRestartAt": now_ms,
                "nextAllowedAt": now_ms + ww_backoff_s(restarts) * 1000}, True
    return {**state, "failures": failures}, False


def _run(argv: list[str], timeout: int = 15) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 127, str(e)


class WifiWatchdog(Feature):
    id = "wifi-watchdog"

    def __init__(self, store, log):
        super().__init__(store)
        self.log = log
        self.thread = None
        self.stop_event = threading.Event()
        self.current = ww_lenient({})
        self.state = {"failures": 0, "restarts": 0, "lastRestartAt": 0, "nextAllowedAt": 0}
        self.health = None
        self.address = self.gateway = None
        self.checked = 0.0

    def settings(self, posted, current):
        return ww_settings(posted, current)

    @staticmethod
    def wifi_on() -> bool | None:
        """NetworkManager's radio switch, else rfkill; None when neither tells."""
        if shutil.which("nmcli"):
            rc, out = _run(["nmcli", "-t", "radio", "wifi"])
            if rc == 0:
                return out.strip() == "enabled"
        for d in glob.glob("/sys/class/rfkill/rfkill*"):
            if _read(os.path.join(d, "type")) == "wlan":
                return _read(os.path.join(d, "soft")) == "0" and _read(os.path.join(d, "hard")) == "0"
        return None

    def restart_wifi(self, iface: str) -> bool:
        """Off and on again in one go, so Wi-Fi is never left off."""
        if shutil.which("nmcli"):
            _run(["nmcli", "radio", "wifi", "off"])
            time.sleep(3)
            return _run(["nmcli", "radio", "wifi", "on"])[0] == 0
        if shutil.which("iwctl"):
            _run(["iwctl", "device", iface, "set-property", "Powered", "off"])
            time.sleep(3)
            return _run(["iwctl", "device", iface, "set-property", "Powered", "on"])[0] == 0
        _run(["ip", "link", "set", "dev", iface, "down"])
        time.sleep(3)
        return _run(["ip", "link", "set", "dev", iface, "up"])[0] == 0

    def _check(self):
        s = self.current
        iface = s["iface"]
        on = self.wifi_on()
        _, addr = _run(["ip", "-4", "-o", "addr", "show", "dev", iface])
        _, routes = _run(["ip", "-4", "route", "show", "table", "all"])
        self.address, self.gateway = ww_parse_probe(addr, routes, iface)
        if on is False:
            health = "wifi_off"
        elif self.address is None:
            health = "no_address"
        elif self.gateway is None and not s["target"]:
            health = "no_gateway"
        else:
            target = s["target"] or self.gateway
            ok = _run(["ping", "-c", "1", "-W", "2", "-I", iface, target])[0] == 0
            if not ok and self.gateway:
                _, neigh = _run(["ip", "neigh", "show", self.gateway, "dev", iface])
                ok = any(w in neigh.split() for w in ("REACHABLE", "DELAY", "PERMANENT", "NOARP"))
            health = "up" if ok else "unreachable"
        self.health, self.checked = health, time.time()
        self.state, restart = ww_step(self.state, health, int(time.time() * 1000), s)
        if restart:
            self.log(f"Wi-Fi watchdog: {iface} is {health.replace('_', ' ')}, restarting Wi-Fi")
            self.restart_wifi(iface)

    def _loop(self):
        while not self.stop_event.is_set():
            try:
                self._check()
            except Exception as e:
                self.log(f"Wi-Fi watchdog: {e}")
            self.stop_event.wait(WW_CHECK_S)

    def apply(self, settings):
        self.current = ww_lenient(settings)
        if not os.path.exists(f"/sys/class/net/{self.current['iface']}"):
            return unsupported(f"There is no network interface named {self.current['iface']}")
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._loop, name="wifi-watchdog", daemon=True)
            self.thread.start()
        return OK

    def revert(self, settings):
        self.stop_event.set()
        return OK

    def stop(self):
        self.stop_event.set()

    def status(self, settings):
        s = ww_lenient(settings)
        return {"iface": s["iface"], "health": self.health, "address": self.address, "gateway": self.gateway,
                "target": s["target"] or self.gateway or "", "failures": self.state["failures"], "threshold": s["failures"],
                "restarts": self.state["restarts"], "lastRestart": self.state["lastRestartAt"] // 1000,
                "nextAllowed": self.state["nextAllowedAt"] // 1000, "checked": int(self.checked), "checkS": WW_CHECK_S,
                "running": bool(self.thread and self.thread.is_alive())}


# ---- zram (RootZramCore) -------------------------------------------------------------------------

Z_SYSFS = "/sys/block/zram0"
Z_DEVICE = "/dev/zram0"
Z_SWAPPINESS = "/proc/sys/vm/swappiness"
Z_MIN_MB, Z_MAX_MB, Z_MAX_SWAPPINESS = 128, 16384, 200
Z_RAM_MARGIN_KB = 200 * 1024
MIB = 1024 * 1024
_ALGO = re.compile(r"[a-z0-9-]{1,24}")


def z_settings(posted: dict, current: dict) -> dict:
    base = z_lenient(current)
    if "sizeMb" in posted:
        v = _whole(posted["sizeMb"])
        if v is None or not (v == 0 or Z_MIN_MB <= v <= Z_MAX_MB):
            raise Invalid("invalid_size", f"The size is {Z_MIN_MB} to {Z_MAX_MB} MB, or 0 to leave it")
        base["sizeMb"] = v
    if "algorithm" in posted:
        v = posted["algorithm"]
        if not isinstance(v, str) or (v.strip() and not _ALGO.fullmatch(v.strip())):
            raise Invalid("invalid_algorithm", "Unknown compression algorithm")
        base["algorithm"] = v.strip()
    if "swappiness" in posted:
        v = _whole(posted["swappiness"])
        if v is None or not (v == -1 or 0 <= v <= Z_MAX_SWAPPINESS):
            raise Invalid("invalid_swappiness", f"Swappiness is 0 to {Z_MAX_SWAPPINESS}, or -1 to leave it")
        base["swappiness"] = v
    return base


def z_lenient(j: dict) -> dict:
    size = j.get("sizeMb", 0)
    algo = j.get("algorithm", "")
    sw = j.get("swappiness", -1)
    return {
        "sizeMb": size if isinstance(size, int) and (size == 0 or Z_MIN_MB <= size <= Z_MAX_MB) else 0,
        "algorithm": algo.strip() if isinstance(algo, str) and (not algo.strip() or _ALGO.fullmatch(algo.strip())) else "",
        "swappiness": sw if isinstance(sw, int) and (sw == -1 or 0 <= sw <= Z_MAX_SWAPPINESS) else -1,
    }


def z_algorithms(text: str | None) -> tuple[list[str], str | None]:
    """`comp_algorithm` lists every algorithm and marks the one in use as [name]."""
    algos, current = [], None
    for w in (text or "").split():
        if w.startswith("[") and w.endswith("]"):
            w = w[1:-1]
            current = w
        algos.append(w)
    return algos, current


def z_swap(swaps_text: str) -> tuple[int, int] | None:
    """(size kB, used kB) of zram0 in /proc/swaps."""
    for line in swaps_text.splitlines()[1:]:
        f = line.split()
        if len(f) >= 4 and (f[0] == Z_DEVICE or f[0].endswith("/zram0")):
            return int(f[2]), int(f[3])
    return None


class Zram(Feature):
    id = "zram"
    disable_on_apply_failure = True

    def __init__(self, store, root: str = "/"):
        super().__init__(store)
        self.root = root
        self.last = None
        self.scanned = 0.0

    def p(self, path: str) -> str:
        return os.path.join(self.root, path.lstrip("/"))

    def settings(self, posted, current):
        return z_settings(posted, current)

    def scan(self) -> dict:
        if not os.path.exists(self.p(Z_SYSFS)) and self.root == "/":
            _run(["modprobe", "zram", "num_devices=1"])
        present = os.path.exists(self.p(Z_SYSFS + "/disksize"))
        algos, algo = z_algorithms(_read(self.p(Z_SYSFS + "/comp_algorithm")))
        disk = int(_read(self.p(Z_SYSFS + "/disksize")) or 0) if present else 0
        sw = _read(self.p(Z_SWAPPINESS))
        mem = device.meminfo(_read(self.p("/proc/meminfo")) or "")
        swap = z_swap(_read(self.p("/proc/swaps")) or "")
        self.last = {"present": present, "disksize": disk, "algorithms": algos, "algorithm": algo,
                     "swappiness": int(sw) if sw and sw.isdigit() else None, "memTotalKb": mem.get("MemTotal"),
                     "memAvailableKb": mem.get("MemAvailable"), "swap": swap}
        self.scanned = time.time()
        return self.last

    def _resize(self, disksize: int, algorithm: str | None, swap_on: bool) -> Outcome:
        _run(["swapoff", Z_DEVICE])
        if not _write(self.p(Z_SYSFS + "/reset"), "1"):
            return failed("Could not reset zram0 (is it still in use?)")
        if algorithm and not _write(self.p(Z_SYSFS + "/comp_algorithm"), algorithm):
            return failed(f"The kernel has no {algorithm} compression for zram")
        if disksize > 0:
            if not _write(self.p(Z_SYSFS + "/disksize"), str(disksize)):
                return failed("The kernel did not take the zram size")
            if swap_on:
                rc, out = _run(["mkswap", Z_DEVICE])
                if rc != 0:
                    return failed(out)
                rc, out = _run(["swapon", "-p", "100", Z_DEVICE])
                if rc != 0:
                    return failed(out)
        return OK

    def managed_by(self) -> str | None:
        """zram that the system sets up (zram-generator) is left alone; this card then only shows it."""
        for f in ("/etc/systemd/zram-generator.conf", "/usr/lib/systemd/zram-generator.conf",
                  "/run/systemd/zram-generator.conf"):
            if os.path.exists(self.p(f)):
                return f
        if glob.glob(self.p("/etc/systemd/zram-generator.conf.d/*.conf")):
            return "/etc/systemd/zram-generator.conf.d"
        return None

    def apply(self, settings):
        managed = self.managed_by()
        if managed:
            self.scan()
            return unsupported(f"zram is set up by zram-generator on this phone ({managed}); change it there")
        s = z_lenient(settings)
        scan = self.scan()
        if not scan["present"]:
            return unsupported("This phone has no zram device")
        if not self.store.get(self.id):
            self.store.set(self.id, {"disksize": scan["disksize"], "algorithm": scan["algorithm"] or "",
                                     "swappiness": scan["swappiness"] if scan["swappiness"] is not None else -1,
                                     "swapOn": scan["swap"] is not None})
        want_size = s["sizeMb"] * MIB if s["sizeMb"] else scan["disksize"]
        want_algo = s["algorithm"] or None
        if want_size != scan["disksize"] or (want_algo and want_algo != scan["algorithm"]) or scan["swap"] is None and want_size:
            used = scan["swap"][1] if scan["swap"] else 0
            if used and (scan["memAvailableKb"] or 0) < used + Z_RAM_MARGIN_KB:
                return failed("zram holds more than free memory can take back right now; try again later")
            o = self._resize(want_size, want_algo, True)
            if not o.ok:
                return o
        if s["swappiness"] >= 0 and not _write(self.p(Z_SWAPPINESS), str(s["swappiness"])):
            return failed("Could not set swappiness")
        self.scan()
        return OK

    def revert(self, settings):
        prev = self.store.get(self.id)
        if not prev or self.managed_by():
            return OK
        scan = self.scan()
        if scan["present"]:
            o = self._resize(prev.get("disksize", 0), prev.get("algorithm") or None, prev.get("swapOn", False))
            if not o.ok:
                return o
        if prev.get("swappiness", -1) >= 0:
            _write(self.p(Z_SWAPPINESS), str(prev["swappiness"]))
        self.store.set(self.id, {})
        self.scan()
        return OK

    def status(self, settings):
        s = self.last
        return {
            "present": bool(s and s["present"]),
            "sizeMb": s["disksize"] // MIB if s else None,
            "algorithm": s["algorithm"] if s else None,
            "algorithms": s["algorithms"] if s else [],
            "swappiness": s["swappiness"] if s else None,
            "usedMb": s["swap"][1] // 1024 if s and s["swap"] else None,
            "swapOn": bool(s and s["swap"]),
            "memTotalMb": s["memTotalKb"] // 1024 if s and s["memTotalKb"] else None,
            "memAvailableMb": s["memAvailableKb"] // 1024 if s and s["memAvailableKb"] else None,
            "scanned": int(self.scanned),
            "managedBy": self.managed_by(),
        }

    def action(self, name, body, settings):
        if name != "scan":
            return None
        return OK if self.scan()["present"] else unsupported("This phone has no zram device")


# ---- standard ports 80, 443 and 53 (RootPortsCore, without NAT) ----------------------------------
#
# The app redirects 80 and 53 with iptables nat. The C65's own kernel has neither nf_tables nor the
# iptables nat table, so homedroidd (root) listens on the low ports itself and relays each
# connection or query to the real server. That needs nothing from the kernel, leaves AdGuard Home's
# own settings (DNS on 1053) as they are, and never touches systemd-resolved, which keeps
# 127.0.0.53:53: DNS listens only on the phone's private addresses. As in the app, only clients with
# private addresses are served, so the phone's public IPv6 addresses never answer DNS.

HTTP, HTTPS, DNS = 80, 443, 53
WEB_PORT = 8080       # the web server's port in the app (Caddy); used when something listens there
DNS_PORT = 1053       # AdGuard Home's DNS port in apps.json (Tailscale.DNS_PORT in the app)
PORTS_RECHECK_S = 60
PRIVATE_NETS = [ipaddress.ip_network(n) for n in (
    "10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "169.254.0.0/16", "127.0.0.0/8",
    "fc00::/7", "fe80::/10", "::1/128")]


def ports_defaults() -> dict:
    return {"http": True, "https": False, "dns": False}


def ports_parse(j: dict) -> dict:
    d = ports_defaults()
    return {k: j[k] if isinstance(j.get(k), bool) else d[k] for k in d}


def ports_validate(posted: dict, current: dict) -> dict:
    for k, v in posted.items():
        if k not in ("http", "https", "dns"):
            raise Invalid("invalid", f'Unknown setting "{str(k)[:40]}"')
        if not isinstance(v, bool):
            raise Invalid("invalid", f'"{k}" must be true or false')
    return {**ports_parse(current), **posted}


def ports_plan(s: dict, web: int | None, https: int | None, dns: int | None) -> tuple[list[tuple[str, int, int]], list[dict]]:
    """(mappings as (proto, from, to), skipped) for the settings and the ports that have a server."""
    maps, skipped = [], []
    if s["http"]:
        if web:
            maps.append(("tcp", HTTP, web))
        else:
            skipped.append({"key": "http", "reason": "web_off"})
    if s["https"]:
        if https:
            maps.append(("tcp", HTTPS, https))
        else:
            skipped.append({"key": "https", "reason": "no_https"})
    if s["dns"]:
        if dns:
            maps += [("udp", DNS, dns), ("tcp", DNS, dns)]
        else:
            skipped.append({"key": "dns", "reason": "dns_off"})
    return maps, skipped


def private_source(addr: str) -> bool:
    """Whether a client address may use the relays: private, link-local or loopback (v4-mapped included)."""
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in n for n in PRIVATE_NETS if n.version == ip.version)


def dns_addresses(ip_json: str) -> list[str]:
    """The phone's own private addresses to serve DNS on, from `ip -j addr`: never loopback (systemd-resolved
    keeps 127.0.0.53) and never a public address. IPv6 link-local needs a scope, so only ULA addresses."""
    try:
        ifaces = json.loads(ip_json or "[]")
    except ValueError:
        return []
    out = []
    for iface in ifaces:
        for a in iface.get("addr_info", []):
            local = a.get("local", "")
            try:
                ip = ipaddress.ip_address(local)
            except ValueError:
                continue
            if ip.is_loopback or ip.is_link_local or a.get("scope") == "host":
                continue
            if any(ip in n for n in PRIVATE_NETS if n.version == ip.version) and local not in out:
                out.append(local)
    return out


def listening_tcp(port: int, root: str = "/") -> bool:
    """Whether anything listens on TCP [port], from /proc/net/tcp and tcp6 (state 0A), without connecting."""
    want = f":{port:04X}"
    for name in ("proc/net/tcp", "proc/net/tcp6"):
        text = _read(os.path.join(root, name)) or ""
        for line in text.splitlines()[1:]:
            f = line.split()
            if len(f) > 3 and f[1].endswith(want) and f[3] == "0A":
                return True
    return False


def _pipe(a: socket.socket, b: socket.socket) -> None:
    try:
        while True:
            data = a.recv(65536)
            if not data:
                break
            b.sendall(data)
    except OSError:
        pass
    finally:
        for s, how in ((b, socket.SHUT_WR), (a, socket.SHUT_RD)):
            try:
                s.shutdown(how)
            except OSError:
                pass


class TcpRelay:
    """Accepts on [sock] and pipes each private client to 127.0.0.1:[target()]."""

    def __init__(self, sock: socket.socket, target, client_ok=lambda addr: True):
        self.sock, self.target, self.closed, self.client_ok = sock, target, False, client_ok
        threading.Thread(target=self._accept, name=f"relay-{sock.getsockname()[1]}", daemon=True).start()

    def _accept(self):
        while not self.closed:
            try:
                client, addr = self.sock.accept()
            except OSError:
                return
            if not private_source(addr[0]) or not self.client_ok(addr[0]):
                client.close()
                continue
            threading.Thread(target=self._serve, args=(client,), daemon=True).start()

    def _serve(self, client: socket.socket):
        try:
            upstream = socket.create_connection(("127.0.0.1", self.target()), timeout=5)
        except OSError:
            client.close()
            return
        upstream.settimeout(None)
        t = threading.Thread(target=_pipe, args=(upstream, client), daemon=True)
        t.start()
        _pipe(client, upstream)
        t.join(600)
        client.close()
        upstream.close()

    def close(self):
        self.closed = True
        _close(self.sock)


class UdpRelay:
    """DNS over UDP: each query from a private client goes to 127.0.0.1:[port] and the answer back."""

    def __init__(self, sock: socket.socket, port: int):
        self.sock, self.port, self.closed = sock, port, False
        self.slots = threading.BoundedSemaphore(64)
        threading.Thread(target=self._loop, name=f"relay-udp-{sock.getsockname()[0]}", daemon=True).start()

    def _loop(self):
        while not self.closed:
            try:
                data, addr = self.sock.recvfrom(65535)
            except OSError:
                return
            if self.closed or not addr:
                return
            if not private_source(addr[0]) or not self.slots.acquire(blocking=False):
                continue
            threading.Thread(target=self._one, args=(data, addr), daemon=True).start()

    def _one(self, data: bytes, addr):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as up:
                up.settimeout(4)
                up.sendto(data, ("127.0.0.1", self.port))
                answer = up.recv(65535)
            self.sock.sendto(answer, addr)
        except OSError:
            pass
        finally:
            self.slots.release()

    def close(self):
        self.closed = True
        _close(self.sock)


def _close(sock: socket.socket) -> None:
    """shutdown() first: a plain close() leaves a thread blocked in accept() or recvfrom() holding the port."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass
    try:
        sock.close()
    except OSError:
        pass


def _listen(proto: str, host: str, port: int) -> socket.socket:
    family = socket.AF_INET6 if ":" in host else socket.AF_INET
    s = socket.socket(family, socket.SOCK_STREAM if proto == "tcp" else socket.SOCK_DGRAM)
    try:
        s.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        if family == socket.AF_INET6 and host == "::":
            s.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        s.bind((host, port))
        if proto == "tcp":
            s.listen(128)
    except OSError:
        s.close()
        raise
    return s


class Ports(Feature):
    """Port 80 to the web server on 8080 when one runs, else to the dashboard; 53 to AdGuard Home's 1053."""
    id = "ports"

    def __init__(self, store, log, dashboard_port: int, adguard_on, root: str = "/", http_port: int = HTTP,
                 dns_port: int = DNS, addresses=None, dns_target: int = DNS_PORT):
        super().__init__(store)
        self.log, self.dashboard_port, self.adguard_on, self.root = log, dashboard_port, adguard_on, root
        self.http_port, self.dns_port, self.dns_target = http_port, dns_port, dns_target
        self.addresses = addresses or self._addresses
        self.web_client_ok = lambda addr: True  # the Firewall page's "web" rules, set by homedroidd
        self.http = None
        self.dns: dict[str, list] = {}
        self.shown = ([], [])
        self.errors: list[str] = []
        self.settings_now = None
        self.lock = threading.Lock()
        self.stop_event = threading.Event()
        self.thread = None

    def settings(self, posted, current):
        return ports_validate(posted, current)

    def web_target(self) -> int:
        return WEB_PORT if listening_tcp(WEB_PORT, self.root) else self.dashboard_port

    def targets(self) -> tuple[int | None, int | None, int | None]:
        return self.web_target(), None, self.dns_target if self.adguard_on() else None

    @staticmethod
    def _addresses() -> list[str]:
        return dns_addresses(_run(["ip", "-j", "addr", "show"])[1])

    def _close_http(self):
        if self.http:
            self.http.close()
            self.http = None

    def _close_dns(self, keep: set[str] = frozenset()):
        for addr in [a for a in self.dns if a not in keep]:
            for r in self.dns.pop(addr):
                r.close()

    def _apply(self, settings) -> Outcome:
        with self.lock:
            s = ports_parse(settings)
            maps, skipped = ports_plan(s, *self.targets())
            errors = []
            if any(p == HTTP for _, p, _ in maps):
                if self.http is None:
                    try:
                        try:
                            sock = _listen("tcp", "::", self.http_port)
                        except OSError:
                            sock = _listen("tcp", "0.0.0.0", self.http_port)
                        self.http = TcpRelay(sock, self.web_target, lambda a: self.web_client_ok(a))
                    except OSError as e:
                        errors.append(f"port {self.http_port}: {e.strerror or e}")
            else:
                self._close_http()
            if any(p == DNS for _, p, _ in maps):
                want = self.addresses()
                self._close_dns(set(want))
                for addr in want:
                    if addr in self.dns:
                        continue
                    try:
                        udp = _listen("udp", addr, self.dns_port)
                        try:
                            tcp = _listen("tcp", addr, self.dns_port)
                        except OSError:
                            udp.close()
                            raise
                        self.dns[addr] = [UdpRelay(udp, self.dns_target), TcpRelay(tcp, lambda: self.dns_target)]
                        self.log(f"Ports: DNS on {addr}:{self.dns_port} goes to AdGuard Home")
                    except OSError as e:
                        errors.append(f"port {self.dns_port} on {addr}: {e.strerror or e}")
                if not want:
                    errors.append("port 53: the phone has no private network address yet")
            else:
                self._close_dns()
            active = [m for m in maps if (m[1] != HTTP or self.http) and (m[1] != DNS or self.dns)]
            self.shown, self.errors = (active, skipped), errors
            if errors:
                return failed("; ".join(errors))
            if skipped:
                return unsupported("; ".join({"web_off": "port 80: nothing to send it to", "no_https": "port 443: no HTTPS listener",
                                              "dns_off": "port 53: AdGuard Home isn't installed or is switched off"}[x["reason"]]
                                             for x in skipped))
            return OK

    def _loop(self):
        # Follows the network (a new DHCP address) and AdGuard Home being switched on or off.
        while not self.stop_event.wait(PORTS_RECHECK_S):
            if self.settings_now is not None:
                try:
                    self._apply(self.settings_now)
                except Exception as e:
                    self.log(f"Ports: {e}")

    def apply(self, settings):
        self.settings_now = settings
        o = self._apply(settings)
        if self.thread is None or not self.thread.is_alive():
            self.stop_event.clear()
            self.thread = threading.Thread(target=self._loop, name="ports", daemon=True)
            self.thread.start()
        return o

    def refresh(self) -> None:
        """Called after a module change, so the mapping follows at once instead of within a minute."""
        if self.settings_now is not None:
            threading.Thread(target=self._apply, args=(self.settings_now,), daemon=True).start()

    def revert(self, settings):
        self.stop_event.set()
        self.settings_now = None
        with self.lock:
            self._close_http()
            self._close_dns()
            self.shown, self.errors = ([], []), []
        return OK

    def stop(self):
        self.revert({})

    def status(self, settings):
        maps, skipped = self.shown
        return {"mappings": [{"proto": p, "from": a, "to": (self.web_target() if a == HTTP else b)} for p, a, b in maps],
                "skipped": skipped, "applied": bool(maps), "https": False, "method": "relay",
                "dnsAddresses": sorted(self.dns), "errors": self.errors}


# ---- the /api/root switchboard (Root.kt) ----------------------------------------------------------

class Store:
    """Values a feature must restore later, kept in one JSON file."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()

    def _all(self) -> dict:
        try:
            with open(self.path, encoding="utf-8") as f:
                return json.load(f)
        except (OSError, ValueError):
            return {}

    def get(self, key: str):
        with self.lock:
            return self._all().get(key)

    def set(self, key: str, value) -> None:
        with self.lock:
            d = self._all()
            d[key] = value
            tmp = self.path + ".new"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f)
            os.replace(tmp, self.path)


class Root:
    """GET/POST /api/root. homedroidd is root already, so the master switch only turns the features on or off."""

    def __init__(self, config, features: list[Feature]):
        self.config = config
        self.features = {f.id: f for f in features}
        self.last: dict[str, tuple[float, Outcome]] = {}
        self.lock = threading.Lock()

    def _cfg(self, fid: str) -> dict:
        return self.config.get("rootFeatures", {}).get(fid, {"enabled": False, "settings": {}})

    def _save(self, fid: str, entry: dict) -> None:
        rf = dict(self.config.get("rootFeatures", {}))
        rf[fid] = entry
        self.config.set("rootFeatures", rf)

    def start(self) -> None:
        """Reapplies every feature that's on, after a boot or a restart of homedroidd."""
        if not self.config.get("rootEnabled", True):
            return
        for fid, f in self.features.items():
            c = self._cfg(fid)
            if c.get("enabled"):
                self._record(fid, f.apply(c.get("settings", {})))

    def stop(self) -> None:
        for fid, f in self.features.items():
            c = self._cfg(fid)
            if c.get("enabled") and f.revert_on_stop:
                f.revert(c.get("settings", {}))
            f.stop()

    def _record(self, fid: str, o: Outcome) -> Outcome:
        self.last[fid] = (time.time(), o)
        return o

    def json(self) -> dict:
        out = {}
        for fid, f in self.features.items():
            c = self._cfg(fid)
            try:
                st = f.status(c.get("settings", {}))
            except Exception:
                st = {}
            last = self.last.get(fid)
            out[fid] = {"enabled": bool(c.get("enabled")), "settings": c.get("settings", {}), "status": st,
                        "last": last[1].json(last[0]) if last else None}
        enabled = self.config.get("rootEnabled", True)
        return {"state": "granted" if enabled else "off", "enabled": enabled, "suFound": True,
                "detail": "homedroidd runs as root on Linux", "features": out}

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, dict]:
        with self.lock:
            if method == "GET" and not seg:
                return 200, self.json()
            if method != "POST":
                return 404, {"error": "No such root endpoint", "code": "not_found"}
            if not seg:
                if "enabled" not in body:
                    return 400, {"error": 'Send "enabled"', "code": "invalid"}
                on = bool(body["enabled"])
                if not on:
                    for fid, f in self.features.items():
                        if self._cfg(fid).get("enabled"):
                            self._record(fid, f.revert(self._cfg(fid).get("settings", {})))
                self.config.set("rootEnabled", on)
                if on:
                    self.start()
                return 200, self.json()
            f = self.features.get(seg[0])
            if f is None:
                return 404, {"error": "No such root feature", "code": "no_feature"}
            c = self._cfg(f.id)
            ready = self.config.get("rootEnabled", True)
            if len(seg) == 1:
                settings = c.get("settings", {})
                if "settings" in body:
                    try:
                        settings = f.settings(body.get("settings") or {}, settings)
                    except Invalid as e:
                        return 400, {"error": str(e), "code": e.code}
                was = bool(c.get("enabled"))
                on = bool(body["enabled"]) if "enabled" in body else was
                if on and not ready:
                    return 409, {"error": "Turn on root features first", "code": "no_root"}
                self._save(f.id, {"enabled": on, "settings": settings})
                o = None
                if on:
                    o = self._record(f.id, f.apply(settings))
                elif was:
                    o = self._record(f.id, f.revert(settings))
                if on and o and not o.ok and (o.code == "unsupported" or f.disable_on_apply_failure and o.code == "failed"):
                    self._save(f.id, {"enabled": False, "settings": settings})
                out = self.json()
                if o and not o.ok:
                    return 502, {**out, "error": o.detail or o.code, "code": o.code}
                return 200, out
            if len(seg) == 2:
                o = f.action(seg[1], body, c.get("settings", {}))
                if o is None:
                    return 404, {"error": "No such action", "code": "not_found"}
                self._record(f.id, o)
                out = self.json()
                if not o.ok:
                    return 502, {**out, "error": o.detail or o.code, "code": o.code}
                return 200, out
            return 404, {"error": "No such root endpoint", "code": "not_found"}


# ---- scheduled reboot (RootRebootCore) -----------------------------------------------------------

R_DEFAULT = {"time": "04:00", "days": [0, 1, 2, 3, 4, 5, 6], "minUptimeHours": 12}
R_MAX_UPTIME_HOURS = 720
R_GRACE_S = 600
_R_TIME = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


def r_lenient(j: dict) -> dict:
    m = _R_TIME.fullmatch(str(j.get("time", "")))
    days = sorted({d for d in (j.get("days") or []) if isinstance(d, int) and not isinstance(d, bool) and 0 <= d <= 6})
    up = j.get("minUptimeHours")
    up = up if isinstance(up, int) and not isinstance(up, bool) and 1 <= up <= R_MAX_UPTIME_HOURS else R_DEFAULT["minUptimeHours"]
    return {"time": m.group(0) if m else R_DEFAULT["time"], "days": days or R_DEFAULT["days"], "minUptimeHours": up}


def r_settings(posted: dict, current: dict) -> dict:
    s = r_lenient(current)
    if "time" in posted:
        if not isinstance(posted["time"], str) or not _R_TIME.fullmatch(posted["time"].strip()):
            raise Invalid("invalid_time", "The time is HH:MM, 00:00 to 23:59")
        s["time"] = posted["time"].strip()
    if "days" in posted:
        a = posted["days"]
        if not isinstance(a, list) or any(_whole(d) is None or not 0 <= _whole(d) <= 6 for d in a):
            raise Invalid("invalid_days", "days is a list of 0 (Sunday) to 6 (Saturday)")
        if not a:
            raise Invalid("invalid_days", "Choose at least one day")
        s["days"] = sorted({_whole(d) for d in a})
    if "minUptimeHours" in posted:
        n = _whole(posted["minUptimeHours"])
        if n is None or not 1 <= n <= R_MAX_UPTIME_HOURS:
            raise Invalid("invalid_uptime", f"minUptimeHours is a whole number of hours from 1 to {R_MAX_UPTIME_HOURS}")
        s["minUptimeHours"] = n
    return s


def _r_at(day: float, s: dict) -> float:
    """The scheduled time on the local calendar day that holds [day] (epoch seconds)."""
    t = time.localtime(day)
    h, m = (int(x) for x in s["time"].split(":"))
    return time.mktime((t.tm_year, t.tm_mon, t.tm_mday, h, m, 0, 0, 0, -1))


def _r_weekday(day: float) -> int:
    return (time.localtime(day).tm_wday + 1) % 7  # 0 = Sunday, as in the app


def r_next(now: float, s: dict) -> float | None:
    for i in range(9):
        d = now + i * 86400
        if _r_weekday(d) in s["days"]:
            t = _r_at(d, s)
            if t > now:
                return t
    return None


def r_last(now: float, s: dict) -> float | None:
    for i in range(9):
        d = now - i * 86400
        if _r_weekday(d) in s["days"]:
            t = _r_at(d, s)
            if t <= now:
                return t
    return None


def r_due(now: float, uptime_s: float, last_request: float, s: dict) -> bool:
    t = r_last(now, s)
    return t is not None and now - t < R_GRACE_S and last_request < t and uptime_s >= s["minUptimeHours"] * 3600


class Reboot(Feature):
    """Restarts the phone with `systemctl reboot` on the chosen days, never sooner than the minimum uptime after the
    last start, so a reboot that lands inside the grace window can't loop. Off unless turned on in Root."""
    id = "reboot"
    revert_on_stop = True

    def __init__(self, store, log, root: str = "/", reboot=lambda: _run(["systemctl", "reboot"])):
        super().__init__(store)
        self.log, self.root, self.reboot = log, root, reboot
        self.settings_now = None
        self.thread = None
        self.stop_event = threading.Event()
        self.last_request = 0.0

    def settings(self, posted, current):
        return r_settings(posted, current)

    def uptime(self) -> float:
        try:
            return float((_read(os.path.join(self.root, "proc/uptime")) or "0").split()[0])
        except ValueError:
            return 0.0

    def tick(self, now: float | None = None) -> bool:
        s = r_lenient(self.settings_now or {})
        now = time.time() if now is None else now
        if not r_due(now, self.uptime(), self.last_request, s):
            return False
        self.last_request = now
        self.log("Scheduled reboot: restarting the phone now")
        rc, out = self.reboot()
        if rc:
            self.log(f"Scheduled reboot: the reboot command failed ({out.strip()[:120] or f'status {rc}'})")
        return True

    def apply(self, settings):
        self.settings_now = settings
        if self.thread is None or not self.thread.is_alive():
            self.stop_event = threading.Event()

            def loop(ev=self.stop_event):
                while not ev.wait(60):
                    try:
                        self.tick()
                    except Exception as e:
                        self.log(f"Scheduled reboot: {e}")
            self.thread = threading.Thread(target=loop, name="root-reboot", daemon=True)
            self.thread.start()
        return OK

    def revert(self, settings):
        self.stop_event.set()
        self.thread = None
        return OK

    def stop(self):
        self.stop_event.set()

    def status(self, settings):
        s = r_lenient(settings)
        nxt = r_next(time.time(), s)
        return {**s, "nextRun": int(nxt) if nxt else None, "running": self.thread is not None and self.thread.is_alive(),
                "autostart": True}


# ---- CPU power profile (RootCpuCore) -------------------------------------------------------------

CPU_BASE = "/sys/devices/system/cpu/cpufreq"
_GOV = re.compile(r"[a-z0-9_]{1,32}")
_POLICY = re.compile(r"policy[0-9]{1,3}")


def cpu_settings(posted: dict, current: dict) -> dict:
    g = str(posted.get("governor", current.get("governor", "")) or "").strip()
    if g and not _GOV.fullmatch(g):
        raise Invalid("invalid_governor", "A governor name is lower case letters, digits and _")
    return {"governor": g}


class Cpu(Feature):
    """Sets the cpufreq governor of every policy that offers it; the governors found before the first change are
    kept and restored when turned off. Off unless turned on in Root."""
    id = "cpu"

    def __init__(self, store, root: str = "/"):
        super().__init__(store)
        self.root = root
        self.policies: list[dict] = []
        self.scanned = 0.0
        self.applied = ""

    def p(self, path: str) -> str:
        return os.path.join(self.root, path.lstrip("/"))

    def settings(self, posted, current):
        return cpu_settings(posted, current)

    def scan(self) -> list[dict]:
        out = []
        for d in sorted(glob.glob(self.p(CPU_BASE + "/policy*"))):
            name = os.path.basename(d)
            if not _POLICY.fullmatch(name) or not os.path.isdir(d):
                continue
            avail = [g for g in (_read(d + "/scaling_available_governors") or "").split() if _GOV.fullmatch(g)]
            out.append({"name": name, "available": avail, "current": _read(d + "/scaling_governor") or ""})
        self.policies, self.scanned = out, time.time()
        return out

    def _write(self, name: str, governor: str) -> bool:
        f = self.p(f"{CPU_BASE}/{name}/scaling_governor")
        _write(f, governor)
        return _read(f) == governor

    def apply(self, settings):
        self.scan()
        g = settings.get("governor", "")
        if not g:
            self.applied = ""
            return OK
        targets = [p for p in self.policies if g in p["available"]]
        if not targets:
            self.applied = ""
            offered = list(dict.fromkeys(x for p in self.policies for x in p["available"]))
            return unsupported(f'This phone doesn\'t offer "{g}"' + (f" (available: {', '.join(offered)})" if offered else ""))
        prev = dict((self.store.get(self.id) or {}).get("previous") or {})
        for p in targets:
            if p["name"] not in prev and _GOV.fullmatch(p["current"]):
                prev[p["name"]] = p["current"]
        self.store.set(self.id, {"previous": prev})
        bad = [p["name"] for p in targets if not self._write(p["name"], g)]
        self.scan()
        if bad:
            return failed(f'The kernel refused "{g}" on {", ".join(bad)}')
        self.applied = g
        return OK

    def revert(self, settings):
        prev = dict((self.store.get(self.id) or {}).get("previous") or {})
        self.applied = ""
        bad = [n for n, g in prev.items() if _POLICY.fullmatch(n) and _GOV.fullmatch(g) and not self._write(n, g)]
        self.scan()
        if bad:
            return failed(f"Could not restore {', '.join(bad)}")
        self.store.set(self.id, {"previous": {}})
        return OK

    def status(self, settings):
        if not self.policies:
            self.scan()
        return {"governors": list(dict.fromkeys(x for p in self.policies for x in p["available"])), "policies": self.policies,
                "scanned": int(self.scanned), "applied": self.applied}

    def action(self, name, body, settings):
        if name != "scan":
            return None
        return OK if self.scan() else unsupported("No CPU frequency policies found")
