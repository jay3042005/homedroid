"""Installed modules and their processes: ServerService + Supervisor of the app, on systemd.

Each module process is a generated unit (units.py). homedroidd writes the units on start and after
every change, then starts and stops them so the set running matches what's installed and on; systemd
does the supervising (restarts with a growing delay, logs in the journal).
"""

import json
import os
import re
import secrets
import shutil
import subprocess
import threading
import time

from . import appauth, catalog, jobprogress, logins, startorder, units, updates
from .alpine import Alpine, registry_arch
from .layout import Layout


class Config:
    """config.json: small settings that change at run time."""

    def __init__(self, path: str):
        self.path = path
        self.lock = threading.Lock()
        try:
            with open(path, encoding="utf-8") as f:
                self.data = json.load(f)
        except (OSError, ValueError):
            self.data = {}

    def get(self, key, default=None):
        with self.lock:
            return self.data.get(key, default)

    def set(self, key, value) -> None:
        with self.lock:
            self.data[key] = value
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            tmp = self.path + ".new"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(self.data, f, indent=1)
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)


class Jobs:
    """The one install/update job at a time, shown by the dashboard (GET /api/job)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.title = None
        self.subject = None
        self.running = False
        self.error = None
        self.log: list[str] = []
        self.tracker = jobprogress.Tracker()

    def line(self, text: str) -> None:
        """A line of job output; progress lines from the apk and wget shims move the bar instead."""
        p = jobprogress.parse_line(text) if len(text) < 80 else None
        if p is not None:
            if self.running:
                self.tracker.report(p[0], self.subject, *p[1:])
            return
        with self.lock:
            self.log.append(text)
            if len(self.log) > 2000:
                del self.log[:1000]

    def report_bytes(self, done: int, total: int | None, phase: str = jobprogress.PHASE_DOWNLOAD) -> None:
        if self.running:
            self.tracker.report(phase, self.subject, jobprogress.UNIT_BYTES, done, total)

    def step(self, subject: str | None) -> None:
        """The next thing the job works on (a module's name in Update all); the bar starts over."""
        self.subject = subject
        self.tracker.clear()

    def json(self) -> dict:
        with self.lock:
            return {"title": self.title, "running": self.running, "error": self.error,
                    "progress": self.tracker.current if self.running else None, "log": self.log[-200:]}

    def start(self, title: str, work, subject: str | None = None) -> bool:
        with self.lock:
            if self.running:
                return False
            self.title, self.running, self.error, self.log = title, True, None, []
            self.subject = subject
            self.tracker.clear()

        def run():
            try:
                err = work()
            except Exception as e:
                err = str(e) or type(e).__name__
            with self.lock:
                self.running = False
                self.error = err
                self.log.append(f"==> {err}" if err else "==> Done")
            self.tracker.clear()

        threading.Thread(target=run, name="job", daemon=True).start()
        return True


def kernel_has_overlayfs(filesystems: str | None = None) -> bool:
    if filesystems is None:
        try:
            with open("/proc/filesystems", encoding="utf-8") as f:
                filesystems = f.read()
        except OSError:
            return True
    return any(line.split()[-1:] == ["overlay"] for line in filesystems.splitlines())


def storage_conf_uses_fuse(text: str) -> bool:
    """Whether a containers storage.conf sends podman's overlay driver through fuse-overlayfs."""
    return bool(re.search(r'^\s*mount_program\s*=\s*"[^"]*fuse-overlayfs"', text, re.M))


def podman_storage_problem(filesystems: str | None = None, conf_paths=("/etc/containers/storage.conf",)) -> str | None:
    """What to do when podman can't store images on this kernel; None when it can. Never edits storage.conf."""
    if kernel_has_overlayfs(filesystems):
        return None
    for p in conf_paths:
        try:
            with open(p, encoding="utf-8") as f:
                if storage_conf_uses_fuse(f.read()):
                    return None if shutil.which("fuse-overlayfs") else "fuse-overlayfs is set in storage.conf but not installed (pacman -S fuse-overlayfs)"
        except OSError:
            continue
    return ("This kernel has no overlayfs, so podman needs fuse-overlayfs: install it (pacman -S fuse-overlayfs) and set "
            'mount_program = "/usr/bin/fuse-overlayfs" under [storage.options.overlay] in /etc/containers/storage.conf')


def systemctl(*args: str, timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(["systemctl", *args], capture_output=True, text=True, timeout=timeout)
        return p.returncode, p.stdout + p.stderr
    except (OSError, subprocess.SubprocessError) as e:
        return 1, str(e)


def unit_states(names: list[str]) -> dict[str, tuple[str, int]]:
    """Each unit as the app's supervisor would name its state, with its restart count."""
    if not names:
        return {}
    rc, out = systemctl("show", "--property=Id,LoadState,ActiveState,SubState,NRestarts", *names)
    states = {}
    for block in out.strip().split("\n\n"):
        p = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
        uid = p.get("Id")
        if not uid:
            continue
        states[uid] = (supervisor_state(p.get("LoadState", ""), p.get("ActiveState", ""), p.get("SubState", "")),
                       int(p.get("NRestarts") or 0))
    return states


def supervisor_state(load: str, active: str, sub: str) -> str | None:
    """systemd's unit state as Supervisor.State (lower case); None when the unit doesn't run."""
    if load != "loaded":
        return None
    if active == "active":
        return "running"
    if active == "activating":
        return "backoff" if sub == "auto-restart" else "starting"
    if active == "deactivating":
        return "stopping"
    if active == "failed":
        return "backoff"
    return None


def aggregate(states: list[str | None]) -> str:
    """SupervisorCore.aggregateAppState: the least healthy process wins."""
    if not states or all(s is None for s in states):
        return "stopped"
    if any(s in (None, "stopped", "stopping") for s in states):
        return "stopping"
    if "backoff" in states:
        return "backoff"
    if "starting" in states:
        return "starting"
    return "running"


LOG_NOTICE_S = 30

# Folders a library may never be put in: the system's own, and Homedroid's state (the rootfs, the logins).
FORBIDDEN_STORAGE = ["/bin", "/boot", "/dev", "/etc", "/lib", "/lib64", "/proc", "/run", "/sbin", "/sys", "/usr",
                     "/var/lib/pacman", "/var/cache/pacman"]


def check_storage_dir(path: str, layout: Layout) -> str | None:
    """Why [path] can't be a library folder, or None. Absolute, no "..", not the root, not a system or state folder."""
    if not path.startswith("/") or "\x00" in path or len(path) > 300:
        return "Enter an absolute folder, like /srv/homedroid/media"
    if ".." in path.split("/"):
        return "The folder can't contain .."
    norm = os.path.normpath(path)
    real = os.path.realpath(norm)
    if norm == "/" or real == "/":
        return "Choose a folder, not the whole file system"
    for p in (norm, real):
        for bad in FORBIDDEN_STORAGE + [layout.state]:
            if p == bad or p.startswith(bad + "/"):
                return f"{bad} belongs to the system; choose another folder"
    if os.path.exists(real) and not os.path.isdir(real):
        return f"{norm} is a file, not a folder"
    return None

# Built-in modules: on Linux these are the distribution's own services, switched with systemctl.
CORE = [
    {"id": "ssh", "name": "SSH & SFTP", "description": "OpenSSH from Arch Linux ARM (pacman -S openssh).",
     "port": 22, "unit": "sshd.service"},
    {"id": "tailscale", "name": "Tailscale", "description": "Private access from your own devices, anywhere (pacman -S tailscale).",
     "port": 0, "unit": "tailscaled.service"},
]


# Built-in modules that are only a switch in config.json.
SIMPLE_CORE = {"wol": "wolEnabled", "battery": "batteryGuardEnabled"}


class Modules:
    def __init__(self, layout: Layout, config: Config, jobs: Jobs):
        self.layout = layout
        self.config = config
        self.jobs = jobs
        self.alpine = Alpine(layout)
        self.core_hooks: dict = {}
        self.extra_core: list = []
        self.core_switches: dict = {}
        self.tailscale = None  # tailscale.Tailscale, set by the App
        self.extra_specs: list = []  # built-in modules that run units of their own (web hosting, tunnel)  # id -> switch(on) returning an error or None  # built-in modules that report themselves (network tools)  # built-in switches with work to do, like the battery guard releasing its plug
        self.catalog = catalog.load(layout.asset("apps.json"))
        try:
            with open(layout.asset("resources.json"), encoding="utf-8") as f:
                self.resources = json.load(f)
        except (OSError, ValueError):
            self.resources = {}
        self.arch = registry_arch()
        self.updates = updates.Updates(self)
        self.holds: dict[str, set[str]] = {}
        # Log notices, read from the journal at most every LOG_NOTICE_S per module (the list is polled every 5 s).
        self.log_notices: dict[str, tuple[float, str | None]] = {}
        # Called after every reconcile (the ports feature follows AdGuard Home being on or off).
        self.after_reconcile: list = []
        self.lock = threading.RLock()
        for d in (layout.markers, layout.appdata, layout.envdir):
            os.makedirs(d, exist_ok=True)
        os.chmod(layout.envdir, 0o700)

    # ---- what's installed ------------------------------------------------------------------------

    def app(self, app_id: str) -> catalog.App | None:
        return next((a for a in self.catalog if a.id == app_id), None)

    def is_installed(self, app: catalog.App) -> bool:
        return os.path.exists(os.path.join(self.layout.markers, app.id))

    def installed(self) -> list[catalog.App]:
        return [a for a in self.catalog if self.is_installed(a)]

    def disabled(self) -> set[str]:
        return set(self.config.get("disabled", []))

    def set_disabled(self, app_id: str, off: bool) -> None:
        d = self.disabled()
        d.discard(app_id)
        if off:
            d.add(app_id)
        self.config.set("disabled", sorted(d))

    def secret(self, app: catalog.App) -> str:
        """A random password for [app], made on first use (Apps.secret)."""
        d = self.layout.app_data(app.id)
        os.makedirs(d, exist_ok=True)
        f = os.path.join(d, ".secret")
        if not os.path.exists(f):
            alphabet = "abcdefghijkmnopqrstuvwxyzABCDEFGHJKLMNPQRSTUVWXYZ23456789"
            fd = os.open(f, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as out:
                out.write("".join(secrets.choice(alphabet) for _ in range(24)))
        with open(f, encoding="utf-8") as fh:
            return fh.read().strip()

    def specs(self, app: catalog.App) -> list[units.UnitSpec]:
        needs = any("{{secret}}" in v for v in app.env.values()) or any(
            "{{secret}}" in v for s in app.services for v in s.env.values())
        return units.specs(app, self.layout, self.secret(app) if needs else None, self.storage_dir(app))

    # ---- library folders (Config.storageDir in the app) ------------------------------------------

    def storage_dir(self, app: catalog.App) -> str | None:
        """The folder the owner chose for [app]'s library, shared by apps with the same storage key; None: inside the app."""
        if not app.storage_path:
            return None
        return self.config.get("storage", {}).get(app.storage_key)

    def sharing(self, app: catalog.App) -> list[catalog.App]:
        if not app.storage_shared:
            return []
        return [a for a in self.installed() if a.id != app.id and a.storage_key == app.storage_key]

    def set_storage_dir(self, app: catalog.App, path: str | None) -> str | None:
        """Saves the library folder for [app] (and the apps sharing it); existing files are not moved. Error text or None."""
        if not app.storage_path:
            return f"{app.name} has no library folder"
        if path:
            err = check_storage_dir(path, self.layout)
            if err:
                return err
            os.makedirs(path, mode=0o755, exist_ok=True)
        storage = dict(self.config.get("storage", {}))
        if path:
            storage[app.storage_key] = os.path.normpath(path)
        else:
            storage.pop(app.storage_key, None)
        self.config.set("storage", storage)
        return None

    def install_binds(self, app: catalog.App) -> list[tuple[str, str]]:
        """The library folder for install and update scripts, so they write into it as the process will."""
        d = self.storage_dir(app)
        return [(d, app.storage_path)] if d and app.storage_path and not app.services else []

    # ---- holds (thermal guard) -------------------------------------------------------------------

    def hold(self, key: str, ids: list[str]) -> None:
        with self.lock:
            self.holds[key] = set(ids)
        self.reconcile()

    def release(self, key: str) -> None:
        with self.lock:
            self.holds.pop(key, None)
        self.reconcile()

    def held(self) -> set[str]:
        return set().union(*self.holds.values()) if self.holds else set()

    # ---- reconcile -------------------------------------------------------------------------------

    def desired(self) -> list[units.UnitSpec]:
        extra = [s for f in self.extra_specs for s in f()]
        if not self.alpine.installed:
            return extra
        off = self.disabled() | self.held()
        out = list(extra)
        for app in self.installed():
            if app.id in off or not app.supports(self.arch):
                continue
            out.extend(self.specs(app))
        return out

    def _write(self, path: str, text: str, mode: int) -> bool:
        try:
            with open(path, encoding="utf-8") as f:
                if f.read() == text:
                    return False
        except OSError:
            pass
        tmp = path + ".new"
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "w") as f:
            f.write(text)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
        return True

    def reconcile(self) -> None:
        """Makes the module units match what's installed and on; restarts only those whose unit changed."""
        with self.lock:
            self.alpine.refresh()
            want = {s.name: s for s in self.desired()}
            os.makedirs(self.layout.units, exist_ok=True)
            changed, reload = [], False
            for s in want.values():
                env_changed = self._write(s.env_file, s.env_text, 0o600)
                unit_changed = self._write(os.path.join(self.layout.units, s.name), s.unit, 0o644)
                reload |= unit_changed
                if env_changed or unit_changed:
                    changed.append(s.name)
                for host, guest in s.binds:
                    os.makedirs(host, exist_ok=True)
                    if s.image is None:
                        os.makedirs(os.path.join(self.alpine.root, guest.lstrip("/")), exist_ok=True)
            stale = [n for n in os.listdir(self.layout.units)
                     if n.startswith(units.UNIT_PREFIX) and n.endswith(".service") and n not in want]
            if stale:
                systemctl("stop", *stale, timeout=120)
                for n in stale:
                    os.remove(os.path.join(self.layout.units, n))
                reload = True
            if reload:
                systemctl("daemon-reload")
            self._write_waits(want)
            states = unit_states(list(want))
            restart = [n for n in changed if states.get(n, (None, 0))[0] is not None]
            start = [n for n in want if n not in restart and states.get(n, (None, 0))[0] is None]
            if restart:
                systemctl("restart", "--no-block", *restart)
            if start:
                systemctl("start", "--no-block", *start)
        for hook in self.after_reconcile:
            try:
                hook()
            except Exception:
                pass

    def app_enabled(self, app_id: str) -> bool:
        a = self.app(app_id)
        return a is not None and self.is_installed(a) and app_id not in self.disabled()

    # ---- start order ----------------------------------------------------------------------------

    def start_after(self, app_id: str) -> list[str]:
        return list(self.config.get("startAfter", {}).get(app_id, []))

    def set_start_after(self, app: catalog.App, wanted) -> str | None:
        known = {a.id for a in self.catalog}
        lst, problem, culprit = startorder.check(app.id, wanted, known, {a.id: a.after for a in self.catalog},
                                                 self.config.get("startAfter", {}))
        name = lambda i: (self.app(i).name if self.app(i) else i)
        if problem == "self":
            return f"{app.name} can't start after itself"
        if problem == "unknown":
            return f"No module {culprit}"
        if problem == "cycle":
            return f"{name(culprit)} already starts after {app.name}, directly or through other modules"
        sa = dict(self.config.get("startAfter", {}))
        if lst:
            sa[app.id] = lst
        else:
            sa.pop(app.id, None)
        self.config.set("startAfter", sa)
        return None

    def _write_waits(self, want: dict) -> None:
        running = {a.id: [s.service for s in self.specs(a)] for a in self.installed()
                   if any(units.unit_name(n) in want for n in a.service_names)}
        known = {a.id for a in self.catalog}
        edges = startorder.effective({a.id: a.after for a in self.catalog}, self.config.get("startAfter", {}), known)
        data = startorder.waits(edges, running, {a.id: a.port for a in self.catalog})
        try:
            startorder.write_waits(self.layout.waits_file, data)
        except OSError:
            pass

    def stop_all(self) -> None:
        names = [n for n in os.listdir(self.layout.units) if n.startswith(units.UNIT_PREFIX)] if os.path.isdir(self.layout.units) else []
        if names:
            systemctl("stop", *names, timeout=120)

    # ---- install, update, remove -----------------------------------------------------------------

    def _pull(self, app: catalog.App) -> None:
        if not app.images:
            return
        if not shutil.which("podman"):
            raise RuntimeError(f"{app.name} runs from container images: install podman first (pacman -S podman)")
        problem = podman_storage_problem()
        if problem:
            raise RuntimeError(problem)
        for ref in app.images.values():
            self.jobs.line(f"Pulling {ref}")
            p = subprocess.Popen(["podman", "pull", "--arch", self.arch, ref], stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                 text=True, errors="replace")
            assert p.stdout is not None
            for line in p.stdout:
                self.jobs.line(line.rstrip("\n"))
            if p.wait() != 0:
                raise RuntimeError(f"Could not pull {ref}")
        self.updates.write_image_meta(app)

    def install(self, app: catalog.App) -> str | None:
        if not app.supports(self.arch):
            return f"{app.name} isn't available for this phone's CPU ({self.arch})"
        self.jobs.line(f"==> Installing {app.name}")
        self.alpine.ensure(self.jobs.line)
        self._pull(app)
        rc = self.alpine.run(app.install, self.jobs.line, env={"HOMEDROID_JOB": "1"}, binds=self.install_binds(app))
        if rc != 0:
            return f"install script exited with {rc}"
        open(os.path.join(self.layout.markers, app.id), "w").close()
        self.reconcile()
        return None

    def update(self, app: catalog.App) -> str | None:
        self.jobs.line(f"==> Updating {app.name}")
        self.alpine.ensure(self.jobs.line)
        if app.update_kind == "apk":
            rc = self.alpine.run("apk update && apk upgrade --no-cache", self.jobs.line, env={"HOMEDROID_JOB": "1"})
            if rc != 0:
                return f"apk upgrade exited with {rc}"
        self._pull(app)
        if app.update_kind in ("stamp", "pypi", "manual"):
            # These install scripts are written to update in place (see AGENTS.md: stamp/pypi drivers).
            rc = self.alpine.run(app.install, self.jobs.line, env={"HOMEDROID_JOB": "1"}, binds=self.install_binds(app))
            if rc != 0:
                return f"install script exited with {rc}"
        names = [s.name for s in self.specs(app)]
        self.updates.invalidate(app.id)
        self.reconcile()
        systemctl("restart", "--no-block", *names)
        if app.update_kind in updates.ONLINE_KINDS:
            self.updates.check_async()
        return None

    def update_all(self, ids: set[str] | None = None) -> str | None:
        """Updates every installed app that is outdated (or the chosen ones), one by one, past failures."""
        todo = [a for a in self.installed() if self.updates.status(a)["status"] == updates.OUTDATED and (ids is None or a.id in ids)]
        if not todo:
            self.jobs.line("Every module is up to date")
            return None
        done, failed = [], []
        for a in todo:
            self.jobs.step(a.name)
            try:
                err = self.update(a)
            except Exception as e:
                err = str(e) or type(e).__name__
            (failed.append((a.name, err)) if err else done.append(a.name))
        return updates.batch_summary(len(todo), done, failed)

    def remove(self, app: catalog.App, delete_data: bool) -> str | None:
        self.jobs.line(f"==> Removing {app.name}")
        names = [s.name for s in self.specs(app)]
        os.remove(os.path.join(self.layout.markers, app.id))
        systemctl("stop", *names, timeout=120)
        self.reconcile()
        if self.alpine.installed:
            rc = self.alpine.run(app.uninstall, self.jobs.line)
            if rc != 0:
                self.jobs.line(f"uninstall script exited with {rc}")
        if delete_data:
            self.clear(app)
        if app.images and shutil.which("podman"):
            for ref in app.images.values():
                subprocess.run(["podman", "rmi", "--ignore", ref], capture_output=True)
        for s in names:
            env = os.path.join(self.layout.envdir, s.removeprefix(units.UNIT_PREFIX).removesuffix(".service") + ".env")
            if os.path.exists(env):
                os.remove(env)
        return None

    def clear(self, app: catalog.App) -> None:
        """Deletes the app's settings and database (its "data" paths in Alpine and its appdata folder)."""
        for p in app.data:
            rel = p.strip("/")
            if not rel or ".." in rel.split("/"):
                continue
            path = os.path.join(self.alpine.root, rel)
            if os.path.lexists(path):
                subprocess.run(["rm", "-rf", "--one-file-system", path], check=False)
        d = self.layout.app_data(app.id)
        if os.path.isdir(d):
            subprocess.run(["rm", "-rf", "--one-file-system", d], check=False)

    # ---- logins ------------------------------------------------------------------------------------

    def file_notice(self, app: catalog.App, mask: bool = False) -> str | None:
        """The app's generated login filled into its notice text (Apps.fileNotice); masked for the polled list."""
        if not app.notice_text or not app.notice_fields:
            return None
        data = self.layout.app_data(app.id)
        return logins.render(app.notice_text, app.notice_fields,
                             lambda f: logins.read(self.alpine.root, data, f.file, f.pattern), mask)

    def connection(self, app: catalog.App) -> dict | None:
        """Port, user name and generated password of an app with "connection" in apps.json."""
        if not app.connection_user or not app.connection_file:
            return None
        pw = logins.read(self.alpine.root, self.layout.app_data(app.id), app.connection_file)
        if pw is None:
            return None
        return {"port": app.port, "username": app.connection_user, "password": pw}

    def log_notice(self, app: catalog.App) -> str | None:
        """A notice the module printed (a pattern in apps.json), from the last lines of its journal."""
        if not app.notice_pattern or app.notice_fields:
            return None
        cached = self.log_notices.get(app.id)
        if cached and time.monotonic() - cached[0] < LOG_NOTICE_S:
            return cached[1]
        names = [units.unit_name(n) for n in app.service_names]
        try:
            out = subprocess.run(["journalctl", "--no-pager", "-o", "cat", "-n", "400", *[a for n in names for a in ("-u", n)]],
                                 capture_output=True, text=True, errors="replace", timeout=5).stdout
        except (OSError, subprocess.SubprocessError):
            out = ""
        notice = logins.log_notice(out.splitlines(), app.notice_pattern, app.notice_text or "")
        self.log_notices[app.id] = (time.monotonic(), notice)
        return notice

    # ---- dashboard JSON --------------------------------------------------------------------------

    def _core_json(self) -> list[dict]:
        names = [c["unit"] for c in CORE]
        rc, out = systemctl("show", "--property=Id,LoadState,ActiveState,SubState,NRestarts,UnitFileState", *names)
        info = {}
        for block in out.strip().split("\n\n"):
            p = dict(line.split("=", 1) for line in block.splitlines() if "=" in line)
            if p.get("Id"):
                info[p["Id"]] = p
        result = []
        for c in CORE:
            p = info.get(c["unit"], {})
            present = p.get("LoadState") == "loaded"
            enabled = p.get("UnitFileState") == "enabled"
            st = supervisor_state(p.get("LoadState", ""), p.get("ActiveState", ""), p.get("SubState", ""))
            o = {"id": c["id"], "name": c["name"], "description": c["description"], "port": c["port"], "kind": "core",
                 "installed": present, "enabled": enabled,
                 "state": (st or "stopped") if present else "not installed", "restarts": int(p.get("NRestarts") or 0)}
            if c["id"] == "tailscale":
                o["tailscale"] = self.tailscale.json(st == "running") if self.tailscale else \
                    {"status": {"state": "Running" if st == "running" else "Stopped"}}
            if c["id"] in self.resources:
                o["resources"] = self.resources[c["id"]]
            result.append(o)
        wol = self.config.get("wolEnabled", False)
        result.append({"id": "wol", "name": "Wake on LAN", "kind": "core", "installed": True, "enabled": wol, "port": 0,
                       "description": "Wake computers at home from anywhere: the phone sends the magic packet on your network.",
                       "state": "ready" if wol else "stopped"})
        for extra in self.extra_core:
            got = extra()
            result.extend(got if isinstance(got, list) else [got])
        guard = self.config.get("batteryGuardEnabled", False)
        result.append({"id": "battery", "name": "Battery guard", "kind": "core", "installed": True, "enabled": guard, "port": 0,
                       "description": "Keeps the battery between two levels by switching a smart plug on and off.",
                       "state": "ready" if guard else "stopped"})
        return result

    def set_core(self, core_id: str, on: bool, body: dict | None = None) -> str | None:
        if core_id in self.core_switches:
            return self.core_switches[core_id](on, body or {})
        if core_id in SIMPLE_CORE:
            hook = self.core_hooks.get(core_id)
            if hook:
                hook(on)
            else:
                self.config.set(SIMPLE_CORE[core_id], on)
            return None
        c = next((x for x in CORE if x["id"] == core_id), None)
        if c is None:
            return f"no module {core_id}"
        if on and core_id == "tailscale" and self.tailscale and body:
            err = self.tailscale.save(body)
            if err:
                return err
        rc, out = systemctl("enable" if on else "disable", "--now", c["unit"])
        if rc != 0:
            return (out.strip().splitlines() or ["systemctl failed"])[-1]
        if on and core_id == "tailscale" and self.tailscale:
            threading.Thread(target=self.tailscale.apply, name="tailscale-up", daemon=True).start()
        return None

    def modules_json(self) -> dict:
        all_specs = {}
        installed = set(a.id for a in self.installed())
        for app in self.catalog:
            if app.id in installed:
                try:
                    all_specs[app.id] = [s.name for s in self.specs(app)]
                except ValueError:
                    all_specs[app.id] = []
        states = unit_states([n for names in all_specs.values() for n in names])
        off, held = self.disabled(), self.held()
        apps = []
        for app in self.catalog:
            inst = app.id in installed
            o = {"id": app.id, "name": app.name, "description": app.description, "port": app.port,
                 "openable": app.openable, "size": app.size, "kind": "app", "installed": inst,
                 "enabled": inst and app.id not in off, "hasConnection": inst and app.has_connection,
                 "storageLabel": app.storage_label, "storageDir": self.storage_dir(app),
                 "sharedWith": [a.name for a in self.sharing(app)],
                 "setupNotice": appauth.notice_visible(app.setup_notice, inst, self.layout.app_data(app.id)),
                 "startAfterCatalog": app.after, "startAfterUser": self.start_after(app.id),
                 "services": app.service_names}
            if not app.supports(self.arch):
                o["unavailable"] = f"Not available for {self.arch}"
            eula = False
            if inst:
                o["update"] = self.updates.status(app)
                if app.id == "minecraft":
                    from . import minecraft
                    o["server"] = minecraft.state(self.alpine.root, self.storage_dir(app))
                    eula = o["server"]["eula"]
                auth_dir = self.auth_config_dir(app)
                if auth_dir:
                    st = appauth.status(auth_dir)
                    if st:
                        o["loginSetup"] = st
                ss = [states.get(n, (None, 0)) for n in all_specs.get(app.id, [])]
                o["state"] = aggregate([s for s, _ in ss])
                o["restarts"] = sum(r for _, r in ss)
                if app.id not in off:
                    # Generated logins are masked here: the real text only comes from /notice when asked.
                    masked = self.file_notice(app, mask=True)
                    if masked is not None:
                        o["notice"], o["hasLoginNotice"] = masked, True
                    elif not eula:  # a stale "accept the EULA" line is hidden once it's accepted
                        n = self.log_notice(app)
                        if n:
                            o["notice"] = n
                if app.id in held:
                    o["notice"] = "Paused by the thermal guard until the phone cools down"
            else:
                o["state"] = "stopped"
            if app.id in self.resources:
                o["resources"] = self.resources[app.id]
            apps.append(o)
        return {"core": self._core_json(), "apps": apps, "job": self.jobs.json(), "updateChecking": self.updates.checking,
                "alpineMigration": {"pending": False, "from": None, "to": None, "apkApps": [], "jumps": []}}

    def auth_config_dir(self, app: catalog.App) -> str | None:
        """The folder an app with first-run login setup keeps its database in (authSetup.dataDir in apps.json)."""
        if app.auth_setup_kind != appauth.KIND_AUDIOBOOKSHELF or not app.auth_setup_dir:
            return None
        return os.path.join(self.layout.app_data(app.id), app.auth_setup_dir)

    def services_json(self) -> list[dict]:
        names = [s.name for s in self.desired()]
        out = []
        for n, (st, restarts) in unit_states(names).items():
            short = n.removeprefix(units.UNIT_PREFIX).removesuffix(".service")
            out.append({"name": short, "state": st or "stopped", "restarts": restarts})
        return out
