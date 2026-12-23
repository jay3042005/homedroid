"""Battery guard (BatteryGuard.kt, BatteryGuardCore.kt, BatteryGuardPlug.kt), smart plug control only.

A smart plug's "off" address is called when a charging phone reaches the upper level and its "on" address when a
discharging one falls to the lower level, so the battery cycles inside the band. The Android app can also stop
charging through a kernel file as root; on this phone charging belongs to charge-guard.service, so that control
isn't offered here. Saved addresses can hold a token: the API only ever shows scheme, host and port.
"""
from __future__ import annotations

import threading
import time
import urllib.error
import urllib.parse
import urllib.request

DEFAULT_LOW, DEFAULT_HIGH, MIN_GAP = 30, 80, 10
RETRY_S = 120
METHODS = ("GET", "POST")
TICK_S = 60


class Invalid(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code


def decide(level: int | None, charging: bool, low: int, high: int) -> str | None:
    if level is None or not 0 <= level <= 100:
        return None
    if charging and level >= high:
        return "off"
    if not charging and level <= low:
        return "on"
    return None


def due(action: str, last: str | None, last_at: float, now: float) -> bool:
    return action != last or now - last_at >= RETRY_S or now < last_at


def clean_url(s: str) -> str | None:
    url = str(s or "").strip()
    if not url or len(url) > 2000 or any(c.isspace() or ord(c) < 32 for c in url):
        return None
    try:
        u = urllib.parse.urlsplit(url)
    except ValueError:
        return None
    if u.scheme.lower() not in ("http", "https") or not u.hostname:
        return None
    return url


def mask(url: str) -> str:
    if not url:
        return ""
    try:
        u = urllib.parse.urlsplit(url)
        port = u.port
    except ValueError:
        return "…"
    if not u.hostname:
        return "…"
    host = f"[{u.hostname}]" if ":" in u.hostname else u.hostname
    origin = f"{u.scheme.lower()}://{host}" + (f":{port}" if port is not None else "")
    rest = (u.path and u.path != "/") or u.query or u.fragment or "@" in u.netloc
    return origin + "/…" if rest else origin


def outcome(status: int) -> dict:
    if 200 <= status < 300:
        return {"ok": True, "code": "answered", "status": status}
    return {"ok": False, "code": "redirect" if 300 <= status < 400 else "refused", "status": status}


TEXT = {"answered": "The plug answered HTTP {s}", "refused": "The plug answered HTTP {s}, so it did not switch",
        "redirect": "The plug answered with a redirect (HTTP {s}), which is not followed",
        "timeout": "The plug did not answer in time", "tls": "The secure connection to the plug failed",
        "unreachable": "Couldn't reach the plug"}


def text(o: dict) -> str:
    return TEXT.get(o["code"], TEXT["unreachable"]).format(s=o.get("status", 0))


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a, **k):
        return None  # a redirect could send the token in the address somewhere else


def request(url: str, method: str, timeout: float = 8) -> dict:
    """Sends [method] to [url]; the outcome never holds the address or an exception's text."""
    opener = urllib.request.build_opener(_NoRedirect)
    req = urllib.request.Request(url, method=method, data=b"" if method == "POST" else None, headers={"User-Agent": "Homedroid"})
    try:
        with opener.open(req, timeout=timeout) as r:
            return outcome(r.status)
    except urllib.error.HTTPError as e:
        return outcome(e.code)
    except TimeoutError:
        return {"ok": False, "code": "timeout", "status": 0}
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        if isinstance(reason, TimeoutError):
            return {"ok": False, "code": "timeout", "status": 0}
        import ssl
        return {"ok": False, "code": "tls" if isinstance(reason, ssl.SSLError) else "unreachable", "status": 0}
    except OSError:
        return {"ok": False, "code": "unreachable", "status": 0}


def settings(o: dict, cur: dict) -> dict:
    """The form laid over [cur]; absent fields keep their value, an empty address clears it."""
    if o.get("control", "plug") != "plug":
        raise Invalid("control", "On this phone charging is managed by its own charge-guard service, so only a smart plug can be used")
    def num(k):
        v = o.get(k, cur[k])
        return v if isinstance(v, int) and not isinstance(v, bool) else -1
    low, high = num("low"), num("high")
    if not 5 <= low <= 90:
        raise Invalid("low_range", "Start charging between 5% and 90%")
    if not 20 <= high <= 100:
        raise Invalid("high_range", "Stop charging between 20% and 100%")
    if high - low < MIN_GAP:
        raise Invalid("gap", f"Leave at least {MIN_GAP}% between the two levels, so the plug isn't switched every few minutes")
    method = str(o.get("method", cur["method"])).upper()
    if method not in METHODS:
        raise Invalid("method", "The request method must be GET or POST")
    out = {"low": low, "high": high, "method": method}
    for key, what in (("onUrl", "on"), ("offUrl", "off")):
        if key not in o or o[key] is None:
            out[key] = cur[key]
            continue
        raw = str(o[key]).strip()
        if not raw:
            out[key] = ""
        elif clean_url(raw):
            out[key] = raw
        else:
            raise Invalid(f"{what}_url", f'The "{what}" address should be a web address, like http://192.168.1.50/relay/0?turn={what}')
    return out


def state(enabled: bool, configured: bool, level, charging: bool, low: int, high: int) -> str:
    if not enabled:
        return "off"
    if not configured:
        return "needs_setup"
    if decide(level, charging, low, high):
        return "waiting"
    return "charging" if charging else "holding"


class BatteryGuard:
    KEYS = {"low": ("batteryGuardLow", DEFAULT_LOW), "high": ("batteryGuardHigh", DEFAULT_HIGH),
            "method": ("batteryGuardMethod", "GET"), "onUrl": ("batteryGuardOnUrl", ""), "offUrl": ("batteryGuardOffUrl", "")}

    def __init__(self, config, battery, log=lambda line: None, send=request):
        self.config, self.battery, self.log, self.send_request = config, battery, log, send
        self.lock = threading.Lock()
        self.last = None  # {"action", "time", ...outcome}
        self.generation = 0

    def enabled(self) -> bool:
        return bool(self.config.get("batteryGuardEnabled", False))

    def current(self) -> dict:
        return {k: self.config.get(key, d) for k, (key, d) in self.KEYS.items()}

    def start(self):
        def loop():
            while True:
                time.sleep(TICK_S)
                try:
                    self.tick()
                except Exception:
                    pass
        threading.Thread(target=loop, name="battery-guard", daemon=True).start()

    def _send(self, action: str):
        with self.lock:
            s, made = self.current(), self.generation
        url = s["onUrl"] if action == "on" else s["offUrl"]
        if not url:
            return None
        o = {"action": action, "time": int(time.time()), **self.send_request(url, s["method"])}
        with self.lock:
            if made == self.generation:
                self.last = o
        return o

    def tick(self):
        if not self.enabled():
            return
        s = self.current()
        if not (s["onUrl"] and s["offUrl"]):
            return
        level, charging = self.battery()
        action = decide(level, charging, s["low"], s["high"])
        if action is None:
            return
        before = self.last
        if not due(action, before and before["action"], (before or {}).get("time", 0), time.time()):
            return
        sent = self._send(action)
        if sent and ((before or {}).get("action") != action or not sent["ok"]):
            self.log(f"Battery guard: {level}%, asked the plug to switch {action}" + ("" if sent["ok"] else f" ({text(sent)})"))

    def set_enabled(self, on: bool):
        was = self.enabled()
        self.config.set("batteryGuardEnabled", on)
        if was and not on:
            self._release(self.current())

    def _release(self, before: dict):
        """Turning the guard off, or changing its "on" address, could leave the charger cut: switch it on once."""
        if before["onUrl"]:
            threading.Thread(target=self.send_request, args=(before["onUrl"], before["method"]), daemon=True).start()

    def json(self) -> dict:
        s = self.current()
        level, charging = self.battery()
        l = self.last
        from . import device
        return {"enabled": self.enabled(),
                "state": state(self.enabled(), bool(s["onUrl"] and s["offUrl"]), level, charging, s["low"], s["high"]),
                "control": "plug", "rootReady": False, "controlFile": None, "platform": "linux",
                "battery": {"level": level if level is not None else 0, "charging": charging, "tempC": device.battery_temp_c() or 0.0},
                "low": s["low"], "high": s["high"], "method": s["method"], "onUrl": mask(s["onUrl"]), "offUrl": mask(s["offUrl"]),
                "last": None if l is None else {"action": l["action"], "time": l["time"], "ok": l["ok"], "code": l["code"],
                                                "status": l["status"]}}

    def handle(self, method: str, seg: list[str], body: dict) -> tuple[int, dict]:
        if method == "GET" and not seg:
            return 200, self.json()
        if method == "POST" and not seg:
            with self.lock:
                before, was = self.current(), self.enabled()
                try:
                    s = settings(body, before)
                except Invalid as e:
                    return 400, {"error": str(e), "code": e.code}
                if "enabled" in body:
                    self.config.set("batteryGuardEnabled", bool(body["enabled"]))
                for k, (key, _) in self.KEYS.items():
                    if self.config.get(key, None) != s[k]:
                        self.config.set(key, s[k])
                self.generation += 1
                self.last = None
                now_on = self.enabled()
            if was and before["onUrl"] and (not now_on or s["onUrl"] != before["onUrl"]):
                self._release(before)
            return 200, self.json()
        if method == "POST" and seg == ["test"]:
            action = body.get("action")
            if action not in ("on", "off"):
                return 400, {"error": 'Test "on" or "off"', "code": "action"}
            sent = self._send(action)
            if sent is None:
                return 409, {"error": f'Save the "{action}" address first', "code": f"no_{action}_url"}
            if sent["ok"]:
                return 200, self.json()
            return 502, {**self.json(), "error": text(sent), "code": sent["code"]}
        return 404, {"error": "No such battery guard endpoint", "code": "not_found"}
