"""Progress of the running job (JobProgressCore.kt): the throttled, monotonic Tracker and the parser for the lines
the apk and wget shims print (apk's --progress-fd ratios and "@@homedroid-progress bytes <done> <total>")."""
from __future__ import annotations

import re
import threading
import time

PHASE_DOWNLOAD = "download"
PHASE_PACKAGES_DOWNLOAD = "packages-download"
PHASE_PACKAGES_INSTALL = "packages-install"
PHASE_COPY = "copy"
UNIT_BYTES = "bytes"
UNIT_RATIO = "ratio"
MARKER = "@@homedroid-progress"
MIN_INTERVAL_S = 0.25
SHIM_DIR = "/usr/local/lib/homedroid/shim"
SHIM_ENV = "HOMEDROID_JOB"

_APK = re.compile(r"(\d{1,18})/(\d{1,18})(?: ([a-z][a-z-]*))?")
_BYTES = re.compile(re.escape(MARKER) + r" bytes\s+(\d{1,18})\s+(\d{1,18})")


def percent(done: int, total: int | None) -> int | None:
    if not total or total <= 0:
        return None
    return min(100, max(0, done) * 100 // total)


def parse_line(line: str):
    """(phase, unit, done, total) for a progress line, or None for an ordinary log line."""
    s = line.strip()
    m = _BYTES.fullmatch(s)
    if m:
        total = int(m.group(2))
        return PHASE_DOWNLOAD, UNIT_BYTES, int(m.group(1)), total if total > 0 else None
    m = _APK.fullmatch(s)
    if not m:
        return None
    done, total = int(m.group(1)), int(m.group(2))
    if total <= 0 or done > total:
        return None
    return (PHASE_PACKAGES_DOWNLOAD if m.group(3) == "download" else PHASE_PACKAGES_INSTALL), UNIT_RATIO, done, total


class Tracker:
    def __init__(self, now=time.monotonic, min_interval: float = MIN_INTERVAL_S):
        self.now, self.min_interval = now, min_interval
        self.lock = threading.Lock()
        self.current: dict | None = None
        self.latest: dict | None = None
        self.last = 0.0

    def report(self, phase: str, subject: str | None, unit: str, done: int, total: int | None) -> bool:
        with self.lock:
            t = total if total and total > 0 else None
            d = max(0, done)
            if t is not None:
                d = min(d, t)
            b = self.latest
            same = b is not None and (b["phase"], b["subject"], b["unit"]) == (phase, subject, unit)
            if same and d < b["done"]:
                d = b["done"]
            nxt = {"phase": phase, "subject": subject, "unit": unit, "done": d, "total": t, "percent": percent(d, t)}
            self.latest = nxt
            now = self.now()
            if self.current is None or not same or (t is not None and d >= t) or now - self.last >= self.min_interval:
                self.current, self.last = nxt, now
                return True
            return False

    def clear(self) -> None:
        with self.lock:
            self.current = self.latest = None
            self.last = 0.0
