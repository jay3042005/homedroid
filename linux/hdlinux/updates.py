"""Module update checks (AppUpdatesCore + AppUpdates in the app), with the same five drivers.

`apk` and `pypi` are checked online, in the background, when asked; `oci`, `stamp` and `manual` are read
from local files. GET /api/modules only ever reads the cache, so polling never waits on the network.
"""

import json
import os
import re
import threading
import time
import urllib.request

OUTDATED, CURRENT, CHECKING, ERROR, UNKNOWN = "outdated", "current", "checking", "error", "unknown"
ONLINE_KINDS = ("apk", "pypi")
META_FILE = ".homedroid-image-meta.json"

_SHA = re.compile(r"[0-9a-fA-F]{64}")
_MEDIA = re.compile(r'^\s+(\w+)/(\w+)\)\s+v=([\d.]+);\s*echo\s+"(\S+)\s+([0-9a-f]{64})', re.M)
_APK_LINE = re.compile(r"^(\S+)\s+<\s+(\S+)$")
_APK_SPLIT = re.compile(r"^(.+?)-(\d\S*)$")
_DIST_INFO = re.compile(r"^(.+?)-(\d.*)$")
_PEP503 = re.compile(r"[-_.]+")
_CLAUSE = re.compile(r"^(~=|===|==|!=|<=|>=|<|>)\s*(.+)$")
_VERSION = re.compile(r"^(?:\d+!)?(\d+(?:\.\d+)*)(?:[-_.]?(a|alpha|b|beta|rc)(\d*))?(?:[-_.]?dev(\d*))?"
                      r"(?:[-_.]?post(\d*))?(?:\+.*)?$")


def info(status: str, installed=None, available=None, error=None, at: int = 0) -> dict:
    return {"status": status, "installedVersion": installed, "availableVersion": available, "error": error, "checkedAt": at}


# ---- stamp ---------------------------------------------------------------------------------------

def media_stack_targets(script: str) -> dict:
    return {(m.group(1), m.group(2)): (m.group(3), m.group(5)) for m in _MEDIA.finditer(script)}


def check_stamp(installed: str | None, expected: str, display: str | None = None, at: int = 0) -> dict:
    exp = expected.strip()
    inst = (installed or "").strip() or None
    avail = (display or "").strip() or (exp.split("/")[0] if "/" in exp else exp)
    if inst is None:
        return info(OUTDATED, None, avail, at=at)
    if inst == exp:
        return info(CURRENT, avail, avail, at=at)
    shown = None if _SHA.fullmatch(inst) else (inst.split("/")[0] if "/" in inst else inst)
    return info(OUTDATED, shown, avail, at=at)


# ---- oci -----------------------------------------------------------------------------------------

def short_image_version(ref: str) -> str:
    if "@" in ref:
        d = ref.split("@", 1)[1]
        return d.removeprefix("sha256:")[:12]
    slash, colon = ref.rfind("/"), ref.rfind(":")
    return ref[colon + 1:] if colon > slash else ref[slash + 1:]


def check_oci(expected: dict, installed: dict, at: int = 0) -> dict:
    if not expected:
        return info(UNKNOWN, at=at)
    primary = "server" if "server" in expected else next(iter(expected))
    avail = short_image_version(expected[primary])
    inst = installed.get(primary)
    inst_short = short_image_version(inst) if inst else None
    if any(installed.get(k) is not None and installed.get(k) != v for k, v in expected.items()):
        return info(OUTDATED, inst_short, avail, at=at)
    if any(installed.get(k) is None for k in expected):
        return info(UNKNOWN, inst_short, avail, at=at)
    return info(CURRENT, avail, avail, at=at)


# ---- apk -----------------------------------------------------------------------------------------

def parse_apk_installed(db: str) -> dict:
    out, pkg, ver = {}, None, None
    for line in db.splitlines() + [""]:
        line = line.rstrip("\r")
        if not line:
            if pkg and ver:
                out[pkg] = ver
            pkg = ver = None
        elif line.startswith("P:"):
            pkg = line[2:]
        elif line.startswith("V:"):
            ver = line[2:]
    return out


def parse_apk_upgradable(output: str, installed: dict) -> dict:
    out = {}
    for raw in output.splitlines():
        m = _APK_LINE.fullmatch(raw.strip())
        if not m:
            continue
        left, new = m.group(1), m.group(2)
        name = next((p for p, v in installed.items() if left == f"{p}-{v}"), None)
        if name is None:
            s = _APK_SPLIT.fullmatch(left)
            if not s:
                continue
            name = s.group(1)
        out[name] = new
    return out


def check_apk(packages: list, installed: dict, upgradable: dict, at: int = 0) -> dict:
    primary = packages[0] if packages else None
    inst = installed.get(primary) if primary else None
    outdated = next((p for p in packages if p in upgradable), None)
    if outdated:
        ref = primary if primary in upgradable else outdated
        return info(OUTDATED, installed.get(ref) or inst, upgradable[ref], at=at)
    if inst:
        if not all(p in installed for p in packages):
            return info(UNKNOWN, inst, at=at)
        return info(CURRENT, inst, inst, at=at)
    return info(UNKNOWN, at=at)


# ---- pypi ----------------------------------------------------------------------------------------

def _parse(raw: str):
    s = raw.strip().lower()
    m = _VERSION.fullmatch(s)
    if not m:
        return None
    release = [int(x) for x in m.group(1).split(".")]
    pre, pre_n = m.group(2) or "", int(m.group(3) or 0)
    has_dev, dev_n = m.group(4) is not None or ".dev" in s, int(m.group(4) or 0)
    has_post, post_n = m.group(5) is not None or ".post" in s, int(m.group(5) or 0)
    stage = (0 if pre in ("a", "alpha") else 1 if pre in ("b", "beta") else 2 if pre == "rc"
             else -1 if has_dev else 4 if has_post else 3)
    return release, stage, pre_n, post_n, dev_n


def numeric(v: str) -> list[int]:
    m = _VERSION.fullmatch(v.strip().lower())
    if m:
        return [int(x) for x in m.group(1).split(".")]
    return [int(re.match(r"\d*", x).group() or 0) for x in v.strip().split(".") if re.match(r"\d", x)]


def _cmp_tuple(a: list[int], b: list[int]) -> int:
    for i in range(max(len(a), len(b))):
        d = (a[i] if i < len(a) else 0) - (b[i] if i < len(b) else 0)
        if d:
            return d
    return 0


def is_pre(v: str) -> bool:
    p = _parse(v)
    return bool(p) and p[1] < 3


def compare(a: str, b: str) -> int:
    pa, pb = _parse(a), _parse(b)
    if pa and pb:
        d = _cmp_tuple(pa[0], pb[0])
        if d:
            return d
        for x, y in zip(pa[1:], pb[1:]):
            if x != y:
                return x - y
        return 0
    d = _cmp_tuple(numeric(a), numeric(b))
    return d or (a > b) - (a < b)


def python_satisfies(py: str, requires: str | None) -> bool:
    if not requires or not requires.strip():
        return True
    v = numeric(py)
    if not v:
        return True
    for clause in requires.split(","):
        m = _CLAUSE.fullmatch(clause.strip())
        if not m:
            continue
        op, raw = m.group(1), m.group(2).strip()
        wild = raw.endswith(".*")
        t = numeric(raw.removesuffix(".*"))
        if not t:
            continue
        prefix = all((v[i] if i < len(v) else 0) == t[i] for i in range(len(t)))
        c = _cmp_tuple(v, t)
        ok = {"==": prefix if wild else c == 0, "===": prefix if wild else c == 0, "!=": not prefix if wild else c != 0,
              ">=": c >= 0, "<=": c <= 0, ">": c > 0, "<": c < 0,
              "~=": c >= 0 and (len(t) <= 1 or all((v[i] if i < len(v) else 0) == t[i] for i in range(len(t) - 1)))}.get(op, True)
        if not ok:
            return False
    return True


def latest_pypi(pypi_json: str, python: str | None, allow_pre: bool = False) -> str | None:
    root = json.loads(pypi_json)
    i = root.get("info") or {}
    ver = i.get("version") or ""
    if ver and not i.get("yanked") and (allow_pre or not is_pre(ver)) and (python is None or python_satisfies(python, i.get("requires_python"))):
        return ver
    best = None
    for ver, files in (root.get("releases") or {}).items():
        if not allow_pre and is_pre(ver):
            continue
        if any(not f.get("yanked") and (python is None or python_satisfies(python, f.get("requires_python"))) for f in files or []):
            if best is None or compare(ver, best) > 0:
                best = ver
    return best


def check_pypi(installed: str | None, pypi_json: str, python: str | None, at: int = 0) -> dict:
    inst = (installed or "").strip() or None
    latest = latest_pypi(pypi_json, python, bool(inst and is_pre(inst)))
    if inst is None:
        return info(UNKNOWN, None, latest, at=at)
    if latest is None:
        return info(UNKNOWN, inst, None, at=at)
    return info(OUTDATED if compare(latest, inst) > 0 else CURRENT, inst, latest, at=at)


def read_pypi_installed(alpine_root: str, venv: str | None, package: str | None) -> tuple[str | None, str | None]:
    rel = (venv or "").lstrip("/")
    if not rel or not package or any(p in (".", "..") for p in rel.split("/")):
        return None, None
    d = os.path.join(alpine_root, rel)
    if not os.path.isdir(d):
        return None, None
    py = None
    try:
        with open(os.path.join(d, "pyvenv.cfg"), encoding="utf-8") as f:
            fallback = None
            for line in f:
                if "=" in line:
                    k, v = (x.strip() for x in line.split("=", 1))
                    if k.lower() == "version_info" and v:
                        py = v
                    elif k.lower() == "version" and v:
                        fallback = v
            py = py or fallback
    except OSError:
        pass
    lib = os.path.join(d, "lib")
    pydir = next((os.path.join(lib, n) for n in sorted(os.listdir(lib)) if n.startswith("python")), None) if os.path.isdir(lib) else None
    if py is None and pydir:
        py = os.path.basename(pydir).removeprefix("python") or None
    site = os.path.join(pydir, "site-packages") if pydir else None
    if not site or not os.path.isdir(site):
        return None, py
    norm = _PEP503.sub("_", package.lower())
    for n in os.listdir(site):
        if n.endswith(".dist-info"):
            m = _DIST_INFO.fullmatch(n.removesuffix(".dist-info"))
            if m and _PEP503.sub("_", m.group(1).lower()) == norm:
                try:
                    with open(os.path.join(site, n, "METADATA"), encoding="utf-8") as f:
                        for line in f:
                            line = line.rstrip("\r\n")
                            if not line:
                                break
                            if line.lower().startswith("version:"):
                                return line.split(":", 1)[1].strip() or None, py
                except OSError:
                    pass
    return None, py


def batch_summary(total: int, succeeded: list[str], failed: list[tuple[str, str]]) -> str | None:
    if not failed:
        return None
    return f"Updated {len(succeeded)} of {total} apps; failed: " + "; ".join(f"{n} ({e})" for n, e in failed)


# ---- the checker ---------------------------------------------------------------------------------

class Updates:
    """Cached statuses; online checks run once at a time, in the background."""

    def __init__(self, modules):
        self.m = modules
        self.lock = threading.Lock()
        self.online: dict[str, dict] = {}
        self.checking = False
        self.last_check = 0.0

    def _read(self, rel: str | None) -> str | None:
        rel = (rel or "").lstrip("/")
        if not rel or any(p in (".", "..") for p in rel.split("/")):
            return None
        try:
            with open(os.path.join(self.m.alpine.root, rel), encoding="utf-8", errors="replace") as f:
                return f.read()
        except OSError:
            return None

    def _media(self) -> dict:
        try:
            with open(self.m.layout.asset("media-stack.sh"), encoding="utf-8") as f:
                return media_stack_targets(f.read())
        except OSError:
            return {}

    def image_meta(self, app) -> dict:
        try:
            with open(os.path.join(self.m.layout.app_data(app.id), META_FILE), encoding="utf-8") as f:
                return {k: v for k, v in json.load(f).items() if isinstance(v, str)}
        except (OSError, ValueError):
            return {}

    def write_image_meta(self, app) -> None:
        d = self.m.layout.app_data(app.id)
        os.makedirs(d, exist_ok=True)
        tmp = os.path.join(d, META_FILE + ".new")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(dict(app.images), f)
        os.replace(tmp, os.path.join(d, META_FILE))

    def status(self, app) -> dict:
        now = int(time.time())
        kind = app.update_kind
        if kind == "oci":
            return check_oci(app.images, self.image_meta(app), now)
        if kind == "stamp":
            installed = self._read(app.update_file)
            if app.update_source == "media-stack":
                from .alpine import arch
                t = self._media().get((app.id, arch()))
                if not t:
                    return info(UNKNOWN, at=now)
                return check_stamp(installed, t[1], t[0], now)
            if app.update_target:
                return check_stamp(installed, app.update_target, None, now)
            return info(UNKNOWN, at=now)
        if kind in ONLINE_KINDS:
            with self.lock:
                cached = self.online.get(app.id)
                checking = self.checking
            if checking and (cached is None or cached["status"] != OUTDATED):
                return info(CHECKING, cached and cached["installedVersion"], cached and cached["availableVersion"], at=now)
            return cached or info(UNKNOWN, at=now)
        return info(UNKNOWN, at=now)

    def maybe_check(self, max_age_s: int = 6 * 3600) -> None:
        """GET /api/modules?check=1: an online check when the last one is old; never waits for it."""
        if self.m.installed() and time.time() - self.last_check > max_age_s:
            self.check_async()

    def check_async(self) -> bool:
        with self.lock:
            if self.checking:
                return False
            self.checking = True
        threading.Thread(target=self._check, name="update-check", daemon=True).start()
        return True

    def _check(self):
        try:
            installed = self.m.installed()
            now = int(time.time())
            results = {}
            apk_apps = [a for a in installed if a.update_kind == "apk"]
            if apk_apps:
                if not self.m.alpine.installed:
                    for a in apk_apps:
                        results[a.id] = info(ERROR, error="Alpine is not installed", at=now)
                else:
                    lines: list[str] = []
                    rc = self.m.alpine.run("apk update -q && apk version -l '<'", lines.append)
                    db = parse_apk_installed(self._read("lib/apk/db/installed") or "")
                    if rc != 0:
                        reason = next((l.strip() for l in reversed(lines) if l.strip()), f"apk update exited with {rc}")
                        for a in apk_apps:
                            results[a.id] = info(ERROR, db.get(a.update_packages[0]) if a.update_packages else None, error=reason, at=now)
                    else:
                        up = parse_apk_upgradable("\n".join(lines), db)
                        for a in apk_apps:
                            results[a.id] = check_apk(a.update_packages, db, up, now)
            for a in (x for x in installed if x.update_kind == "pypi"):
                inst, py = read_pypi_installed(self.m.alpine.root, a.update_venv, a.update_package)
                try:
                    with urllib.request.urlopen(f"https://pypi.org/pypi/{a.update_package}/json", timeout=20) as r:
                        results[a.id] = check_pypi(inst, r.read().decode("utf-8"), py, now)
                except Exception as e:  # network, JSON
                    results[a.id] = info(ERROR, inst, error=f"PyPI request failed: {e}"[:200], at=now)
            with self.lock:
                self.online.update(results)
                self.last_check = time.time()
        finally:
            with self.lock:
                self.checking = False

    def invalidate(self, app_id: str) -> None:
        with self.lock:
            self.online.pop(app_id, None)
