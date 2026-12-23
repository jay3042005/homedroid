"""Scheduled backups of chosen modules (Backups.kt and BackupsCore.kt in the app), same settings and page.

A backup is a plain tar archive (the app writes its own .hdmove format; Linux has tar) named
`<module>-<UTC time>.tar` under `<destination>/Homedroid backups/<module>/`. It holds the folders
`data0`, `data1`… (the module's settings and database paths in Alpine), `appdata` and, when chosen,
`library`. Only this module is stopped while its archive is written. Retention only ever deletes
files with exactly our names.
"""

import datetime as dt
import json
import os
import re
import shutil
import tarfile
import threading
import time

FOLDER = "Homedroid backups"
EXT = "tar"
PARTIAL_EXT = "partial"
MIN_KEEP, MAX_KEEP, DEFAULT_KEEP = 1, 50, 7
DEFAULT_TIME = "03:00"
MARGIN_BYTES = 64 << 20
_MODULE = re.compile(r"[a-z0-9][a-z0-9-]{0,63}")
_TIME = re.compile(r"([01]?\d|2[0-3]):([0-5]\d)")


def valid_module(i: str) -> bool:
    return bool(_MODULE.fullmatch(i or ""))


def stamp(at: float) -> str:
    return time.strftime("%Y%m%dT%H%M%SZ", time.gmtime(int(at)))


def file_name(module: str, at: float) -> str:
    return f"{module}-{stamp(at)}.{EXT}"


def parse_name(name: str, module: str) -> float | None:
    if not valid_module(module):
        return None
    m = re.fullmatch(re.escape(module) + r"-(\d{8}T\d{6}Z)\." + EXT, name)
    if not m:
        return None
    try:
        return dt.datetime.strptime(m.group(1), "%Y%m%dT%H%M%SZ").replace(tzinfo=dt.timezone.utc).timestamp()
    except ValueError:
        return None


def is_partial(name: str, module: str) -> bool:
    return name.endswith("." + PARTIAL_EXT) and parse_name(name[: -len(PARTIAL_EXT) - 1], module) is not None


def pre_restore_name(module: str, at: float) -> str:
    return f"{module}-{stamp(at)}.pre-restore.{EXT}"


def parse_pre_restore(name: str, module: str) -> float | None:
    suffix = f".pre-restore.{EXT}"
    return parse_name(name[: -len(suffix)] + "." + EXT, module) if name.endswith(suffix) else None


def own_files(d: str) -> list[str]:
    try:
        base = os.path.realpath(d)
        return [n for n in os.listdir(base) if os.path.isfile(os.path.join(base, n)) and not os.path.islink(os.path.join(base, n))]
    except OSError:
        return []


def listing(d: str, module: str) -> list[dict]:
    out = []
    for n in own_files(d):
        t, pre = parse_name(n, module), False
        if t is None:
            t, pre = parse_pre_restore(n, module), True
        if t is not None:
            out.append({"name": n, "time": int(t * 1000), "bytes": os.path.getsize(os.path.join(d, n)), "preRestore": pre})
    return sorted(out, key=lambda e: (e["time"], e["name"]), reverse=True)


def restore_source(d: str, module: str, name: str) -> str | None:
    if "/" in name or "\\" in name or "\x00" in name:
        return None
    return os.path.join(os.path.realpath(d), name) if any(e["name"] == name for e in listing(d, module)) else None


def deletable(d: str, module: str, keep: int) -> list[str]:
    files = own_files(d)
    finished = sorted(((parse_name(n, module), n) for n in files if parse_name(n, module) is not None), reverse=True)
    partials = [n for n in files if is_partial(n, module)]
    return [os.path.join(d, n) for n in partials + [n for _, n in finished[max(keep, MIN_KEEP):]]]


def check_roots(found: set[str], data_count: int, has_library: bool) -> str | None:
    if not found:
        return "This backup is empty"
    allowed = {f"data{i}" for i in range(data_count)} | {"appdata"} | ({"library"} if has_library else set())
    extra = sorted(found - allowed)
    return f"This backup doesn't belong to this module (it holds {extra[0]})" if extra else None


def confirms(text, name: str) -> bool:
    return isinstance(text, str) and text.strip().lower() == name.strip().lower() and bool(name.strip())


def estimate(n: int) -> int:
    return n + n // 50 + (1 << 20)


def is_inside(child: str, parent: str) -> bool:
    c, p = os.path.realpath(child), os.path.realpath(parent)
    return c == p or c.startswith(p.rstrip("/") + "/")


# ---- schedule ------------------------------------------------------------------------------------

class Schedule:
    def __init__(self, weekly: bool, days: set[int], hour: int, minute: int):
        self.weekly = weekly
        self.days = days if weekly else set(range(1, 8))
        self.hour, self.minute = hour, minute

    def _slot(self, date: dt.date) -> float:
        return dt.datetime(date.year, date.month, date.day, self.hour, self.minute).timestamp()  # local time

    def latest(self, now: float) -> float | None:
        today = dt.date.fromtimestamp(now)
        for back in range(9):
            d = today - dt.timedelta(days=back)
            if d.isoweekday() in self.days and self._slot(d) <= now:
                return self._slot(d)
        return None

    def next(self, after: float) -> float | None:
        today = dt.date.fromtimestamp(after)
        for ahead in range(9):
            d = today + dt.timedelta(days=ahead)
            if d.isoweekday() in self.days and self._slot(d) > after:
                return self._slot(d)
        return None

    def due(self, last_slot_ms: int, now: float) -> float | None:
        s = self.latest(now)
        return s if s is not None and s * 1000 > last_slot_ms else None

    def json(self) -> dict:
        return {"kind": "weekly" if self.weekly else "daily", "days": sorted(self.days), "time": f"{self.hour:02d}:{self.minute:02d}"}


def parse_schedule(o) -> Schedule:
    if not isinstance(o, dict):
        raise ValueError("Choose when to back up")
    kind = o.get("kind", "daily")
    if kind not in ("daily", "weekly"):
        raise ValueError("Choose daily or weekly")
    m = _TIME.fullmatch(str(o.get("time", DEFAULT_TIME)).strip())
    if not m:
        raise ValueError("Enter a time like 03:00")
    days = o.get("days") or []
    if not isinstance(days, list) or any(not isinstance(d, int) or not 1 <= d <= 7 for d in days):
        raise ValueError("Pick days of the week")
    if kind == "weekly" and not days:
        raise ValueError("Pick at least one day of the week")
    return Schedule(kind == "weekly", set(days), int(m.group(1)), int(m.group(2)))


def parse_settings(o: dict, known: set[str]) -> dict:
    enabled = bool(o.get("enabled"))
    ids = list(dict.fromkeys(str(x) for x in (o.get("modules") or [])))
    bad = next((i for i in ids if not valid_module(i) or i not in known), None)
    if bad:
        raise ValueError(f"There is no module called {bad}")
    keep = o.get("keep", DEFAULT_KEEP)
    if not isinstance(keep, int) or not MIN_KEEP <= keep <= MAX_KEEP:
        raise ValueError(f"Keep between {MIN_KEEP} and {MAX_KEEP} backups of each module")
    schedule = parse_schedule(o.get("schedule") or {"kind": "daily", "time": DEFAULT_TIME})
    dest = str(o.get("destination") or "").strip()
    if enabled and not ids:
        raise ValueError("Pick at least one module to back up")
    if enabled and not dest:
        raise ValueError("Pick where to keep the backups")
    return {"enabled": enabled, "modules": ids, "destination": dest, "keep": keep, "library": bool(o.get("library")),
            "schedule": schedule.json()}


def summary(total: int, failed: list[tuple[str, str]]) -> str | None:
    if not failed:
        return None
    if len(failed) == 1 and total == 1:
        return failed[0][1]
    return f"{len(failed)} of {total} backups failed: " + "; ".join(f"{n}: {e}" for n, e in failed)


def mb(n: int) -> str:
    return f"{n / 1073741824:.1f} GB" if n >= 1 << 30 else f"{max(n >> 20, 1 if n > 0 else 0)} MB"


def tree_size(paths: list[str]) -> int:
    total = 0
    for p in paths:
        for dirpath, _, files in os.walk(p):
            for f in files:
                try:
                    total += os.lstat(os.path.join(dirpath, f)).st_size
                except OSError:
                    pass
    return total


# ---- the feature ---------------------------------------------------------------------------------

class Backups:
    def __init__(self, modules, state_file: str):
        self.m = modules
        self.file = state_file
        self.lock = threading.RLock()
        self.running = False
        self.stop_event = threading.Event()

    # saved state
    def state(self) -> dict:
        try:
            with open(self.file, encoding="utf-8") as f:
                st = json.load(f)
            s = st.get("settings", {})
            parsed = parse_settings({**s, "enabled": False, "modules": [i for i in s.get("modules", []) if valid_module(i)]},
                                    {i for i in s.get("modules", []) if valid_module(i)})
            parsed["enabled"] = bool(s.get("enabled"))
            return {"settings": parsed, "lastSlot": int(st.get("lastSlot", 0)), "results": st.get("results", {}),
                    "restores": st.get("restores", {})}
        except (OSError, ValueError, TypeError):
            return {"settings": parse_settings({}, set()), "lastSlot": 0, "results": {}, "restores": {}}

    def save(self, st: dict) -> None:
        with self.lock:
            tmp = self.file + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(st, f)
            os.replace(tmp, self.file)

    def _record(self, key: str, r: dict) -> None:
        with self.lock:
            st = self.state()
            st[key][r["module"]] = r
            self.save(st)

    # where backups may go: the home folders, /srv and mounted drives
    @staticmethod
    def volumes() -> list[dict]:
        out = []
        for label, p in (("Home folders", "/home"), ("Server folders (/srv)", "/srv")):
            if os.path.isdir(p):
                out.append({"label": label, "path": p, "removable": False})
        from .disks import mounted_volumes
        for v in mounted_volumes():
            out.append({"label": f"USB disk {v['label']}", "path": v["path"], "removable": True})
        for base in ("/run/media", "/mnt", "/media"):
            try:
                for n in sorted(os.listdir(base)):
                    p = os.path.join(base, n)
                    cands = [os.path.join(p, x) for x in sorted(os.listdir(p))] if base == "/run/media" and os.path.isdir(p) else [p]
                    for c in cands:
                        if os.path.ismount(c):
                            out.append({"label": f"Drive {os.path.basename(c)}", "path": c, "removable": True})
            except OSError:
                continue
        for v in out:
            try:
                st = os.statvfs(v["path"])
                v["free"] = st.f_bavail * st.f_frsize
            except OSError:
                v["free"] = 0
            v["needsAccess"] = False
        return out

    def destination(self, path: str) -> str:
        p = (path or "").strip()
        if not p:
            raise ValueError("Pick where to keep the backups")
        if not p.startswith("/") or "\x00" in p:
            raise ValueError("That folder isn't on a drive Homedroid can see")
        real = os.path.realpath(p)
        if not any(is_inside(real, v["path"]) for v in self.volumes()):
            raise ValueError("That folder isn't on a drive Homedroid can see; is the drive connected?")
        if is_inside(real, self.m.layout.state):
            raise ValueError("Backups can't go inside Homedroid's own folder")
        return real

    def roots(self, app, library: bool) -> list[tuple[str, str]]:
        """(name, folder) pairs of what a backup holds, as Apps.archiveRoots."""
        lib = self.m.storage_dir(app) or (os.path.join(self.m.alpine.root, app.storage_path.lstrip("/"))
                                          if app.storage_path and not app.services else
                                          os.path.join(self.m.layout.app_data(app.id), "storage") if app.storage_path else None)
        out = [(f"data{i}", os.path.join(self.m.alpine.root, p.strip("/"))) for i, p in enumerate(app.data)]
        out.append(("appdata", self.m.layout.app_data(app.id)))
        if library and lib:
            out.append(("library", lib))
        return out

    def _write(self, roots: list[tuple[str, str]], target: str, lib: str | None) -> None:
        with tarfile.open(target, "w", format=tarfile.PAX_FORMAT) as tar:
            for name, folder in roots:
                if not os.path.isdir(folder):
                    continue

                def skip_library(ti, folder=folder, name=name):
                    # The library is its own part: never copied twice inside appdata.
                    if name != "library" and lib and is_inside(os.path.join(folder, ti.name.split("/", 1)[1]) if "/" in ti.name else folder, lib):
                        return None
                    return ti
                tar.add(folder, arcname=name, recursive=True, filter=skip_library)
            tar.fileobj.flush()
            os.fsync(tar.fileobj.fileno())

    # running
    def run(self, ids: list[str], scheduled: bool) -> str | None:
        st = self.state()
        s = st["settings"]
        self.running = True
        failed = []
        try:
            try:
                dest = self.destination(s["destination"])
            except ValueError as e:
                for i in ids:
                    a = self.m.app(i)
                    failed.append((a.name if a else i, str(e)))
                    self._record("results", {"module": i, "time": int(time.time() * 1000), "ok": False, "error": str(e),
                                             "file": None, "bytes": 0, "scheduled": scheduled})
                return summary(len(ids), failed)
            for n, i in enumerate(ids):
                a = self.m.app(i)
                name = a.name if a else i
                self.m.jobs.line(f"Backing up ({n + 1}/{len(ids)}): {name}")
                try:
                    if a is None:
                        raise ValueError(f"There is no module called {i}")
                    r = self._back_up(a, s, dest, scheduled)
                except Exception as e:
                    r = {"module": i, "time": int(time.time() * 1000), "ok": False, "error": str(e) or type(e).__name__,
                         "file": None, "bytes": 0, "scheduled": scheduled}
                self._record("results", r)
                if not r["ok"]:
                    self.m.jobs.line(f"{name} failed: {r['error']}")
                    failed.append((name, r["error"]))
            return summary(len(ids), failed)
        finally:
            self.running = False

    def _back_up(self, app, s: dict, dest: str, scheduled: bool) -> dict:
        if not self.m.is_installed(app):
            raise ValueError(f"{app.name} isn't installed")
        roots = self.roots(app, s["library"])
        d = os.path.join(dest, FOLDER, app.id)
        if any(is_inside(d, folder) for _, folder in roots if os.path.exists(folder)):
            raise ValueError(f"The backup folder is inside {app.name}'s own data; pick another destination")
        os.makedirs(d, exist_ok=True)
        size = tree_size([f for _, f in roots])
        free = shutil.disk_usage(d).free
        if free < estimate(size) + MARGIN_BYTES:
            raise ValueError(f"Not enough space: {app.name} needs about {mb(estimate(size))} and the drive has {mb(free)} free")
        self.m.jobs.line(f"{app.name}: {mb(size)} of {'settings, data and library' if s['library'] else 'settings and data'} to {d}")
        at = time.time()
        while os.path.exists(os.path.join(d, file_name(app.id, at))):
            at += 1
        final = os.path.join(d, file_name(app.id, at))
        partial = final + "." + PARTIAL_EXT
        lib = dict(roots).get("library")
        self.m.hold(f"backup:{app.id}", [app.id])  # only this module stops, and only while its archive is written
        try:
            self._write(roots, partial, lib)
            os.replace(partial, final)
        except Exception:
            if os.path.exists(partial):
                os.remove(partial)
            raise
        finally:
            self.m.release(f"backup:{app.id}")
        self.m.jobs.line(f"Wrote {os.path.basename(final)} ({mb(os.path.getsize(final))})")
        for f in deletable(d, app.id, s["keep"]):
            try:
                os.remove(f)
                self.m.jobs.line(f"Removed old backup {os.path.basename(f)}")
            except OSError:
                self.m.jobs.line(f"Couldn't remove {os.path.basename(f)}")
        return {"module": app.id, "time": int(time.time() * 1000), "ok": True, "error": None, "file": os.path.basename(final),
                "bytes": os.path.getsize(final), "scheduled": scheduled}

    def restore(self, module: str, name: str) -> str | None:
        app = self.m.app(module)
        self.running = True
        src, err = None, None
        try:
            if app is None:
                raise ValueError(f"There is no module called {module}")
            d = os.path.join(self.destination(self.state()["settings"]["destination"]), FOLDER, module)
            src = restore_source(d, module, name)
            if not src:
                raise ValueError("That backup isn't in the backup folder")
            with tarfile.open(src) as tar:
                found = {m.name.split("/", 1)[0] for m in tar.getmembers()}
            has_lib = bool(app.storage_path)
            problem = check_roots(found, len(app.data), has_lib)
            if problem:
                raise ValueError(problem)
            fresh = not self.m.is_installed(app)
            if fresh:
                self.m.jobs.line(f"Installing {app.name} first")
                e = self.m.install(app)
                if e:
                    raise ValueError(e)
                self.m.set_disabled(app.id, True)
            roots = dict(self.roots(app, "library" in found))
            pre = None if fresh else os.path.join(d, pre_restore_name(module, time.time()))
            self.m.jobs.line(f"Restoring {name} ({mb(os.path.getsize(src))})")
            self.m.hold(f"backup:{module}", [module])
            try:
                if pre:
                    self.m.jobs.line(f"Keeping the current state as {os.path.basename(pre)}")
                    part = pre + "." + PARTIAL_EXT
                    self._write(list(roots.items()), part, roots.get("library"))
                    os.replace(part, pre)
                try:
                    # Settings and database are replaced; a library is merged, never emptied.
                    for key, folder in roots.items():
                        if key != "library" and os.path.isdir(folder):
                            lib = roots.get("library")
                            for n in os.listdir(folder):
                                p = os.path.join(folder, n)
                                if lib and is_inside(p, lib):
                                    continue
                                shutil.rmtree(p) if os.path.isdir(p) and not os.path.islink(p) else os.remove(p)
                    with tarfile.open(src) as tar:
                        for member in tar.getmembers():
                            top, _, rest = member.name.partition("/")
                            if top not in roots or not rest:
                                continue
                            member.name = rest
                            os.makedirs(roots[top], exist_ok=True)
                            tar.extract(member, roots[top], filter="data")
                except Exception as e:
                    raise ValueError(f"{e}" + (f"; the state from before is kept in {os.path.basename(pre)}" if pre else ""))
            finally:
                self.m.release(f"backup:{module}")
            if fresh:
                self.m.set_disabled(app.id, False)
                self.m.reconcile()
            self.m.jobs.line(f"{app.name} restored")
        except Exception as e:
            err = str(e) or type(e).__name__
        finally:
            self.running = False
        self._record("restores", {"module": module, "time": int(time.time() * 1000), "ok": err is None, "error": err,
                                  "file": name, "bytes": os.path.getsize(src) if src and os.path.exists(src) else 0, "scheduled": False})
        return err

    # schedule clock
    def due(self, now: float | None = None) -> list[str]:
        now = time.time() if now is None else now
        with self.lock:
            st = self.state()
            s = st["settings"]
            if not s["enabled"] or not s["modules"]:
                return []
            slot = parse_schedule(s["schedule"]).due(st["lastSlot"], now)
            if slot is None:
                return []
            st["lastSlot"] = int(slot * 1000)
            self.save(st)
            return s["modules"]

    def start_clock(self) -> None:
        def loop():
            while not self.stop_event.wait(60):
                try:
                    ids = [i for i in self.due() if self.m.app(i) and self.m.is_installed(self.m.app(i))]
                    if ids:
                        self.m.jobs.start(f"Backing up {len(ids)} module{'s' if len(ids) != 1 else ''}", lambda: self.run(ids, True))
                except Exception:
                    pass
        threading.Thread(target=loop, name="backups", daemon=True).start()

    # the dashboard
    def json(self) -> dict:
        st = self.state()
        s = st["settings"]
        try:
            err = None if not s["destination"] else (self.destination(s["destination"]) and None)
        except ValueError as e:
            err = str(e)
        nxt = parse_schedule(s["schedule"]).next(time.time()) if s["enabled"] and s["modules"] else None
        return {"settings": s, "names": {a.id: a.name for a in self.m.catalog},
                "modules": [{"id": a.id, "name": a.name, "library": a.storage_path is not None} for a in self.m.installed()],
                "volumes": self.volumes(), "results": st["results"], "restores": st["restores"],
                "nextRun": int(nxt * 1000) if nxt else None, "destinationError": err, "running": self.running,
                "folder": FOLDER, "ext": EXT, "minKeep": MIN_KEEP, "maxKeep": MAX_KEEP}

    def handle(self, method: str, seg: list[str], body: dict, query: dict) -> tuple[int, dict]:
        jobs = self.m.jobs
        if method == "GET" and not seg:
            return 200, self.json()
        if method == "POST" and not seg:
            try:
                s = parse_settings(body, {a.id for a in self.m.catalog})
                if s["destination"]:
                    s["destination"] = self.destination(s["destination"])
            except ValueError as e:
                return 400, {"error": str(e)}
            with self.lock:
                st = self.state()
                st["settings"], st["lastSlot"] = s, int(time.time() * 1000)  # a slot already passed isn't owed
                self.save(st)
            return 200, self.json()
        if method == "GET" and seg == ["files"]:
            module = (query.get("module") or [""])[0]
            if not valid_module(module):
                return 400, {"error": "Pick a module"}
            dest = self.state()["settings"]["destination"]
            if not dest:
                return 200, {"files": []}
            try:
                d = os.path.join(self.destination(dest), FOLDER, module)
            except ValueError as e:
                return 409, {"error": str(e)}
            return 200, {"files": listing(d, module)}
        if method == "POST" and seg == ["restore"]:
            module, name = str(body.get("module", "")), str(body.get("file", ""))
            app = self.m.app(module)
            if app is None:
                return 404, {"error": f"There is no module called {module}"}
            if not confirms(body.get("confirm"), app.name):
                return 400, {"error": "Type the module's name to confirm"}
            if not self.state()["settings"]["destination"]:
                return 400, {"error": "Pick where the backups are kept first"}
            if jobs.running:
                return 409, {"error": "Another job is running; wait for it to finish"}
            if not jobs.start(f"Restoring {app.name}", lambda: self.restore(module, name)):
                return 409, {"error": "Another job is running; wait for it to finish"}
            return 200, {"ok": True}
        if method == "POST" and seg == ["run"]:
            s = self.state()["settings"]
            installed = {a.id for a in self.m.installed()}
            asked = body.get("modules") if isinstance(body.get("modules"), list) else None
            ids = [i for i in dict.fromkeys(asked if asked is not None else s["modules"]) if i in installed]
            if not s["destination"]:
                return 400, {"error": "Pick where to keep the backups first"}
            if not ids:
                return 400, {"error": "Pick at least one installed module to back up"}
            if jobs.running:
                return 409, {"error": "Another job is running; wait for it to finish"}
            try:
                self.destination(s["destination"])
            except ValueError as e:
                return 409, {"error": str(e)}
            title = f"Backing up {self.m.app(ids[0]).name}" if len(ids) == 1 else f"Backing up {len(ids)} modules"
            jobs.start(title, lambda: self.run(ids, False))
            return 200, {"ok": True}
        return 404, {"error": "no such endpoint"}
