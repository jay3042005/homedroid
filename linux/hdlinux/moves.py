"""Moving a module or a deployment from another phone in the cluster to this one (ServerService.runMoveApp and
runMoveDeploy, Dashboard.exportApp and startMove in the app).

The phone that takes a module over runs the job: it asks the other phone how much there is, installs the module here
(off), turns it off there and waits until it has stopped, copies its settings, database and (if asked) library in the
app's own archive format, turns it on here, and with "remove from the other phone" removes it there. If anything
fails after it was turned off there, it is turned back on there.
"""
import os
import shutil
import subprocess
import time
import urllib.parse

from . import apparchive, jobprogress, units
from .modules import unit_states

# Paths that are never a module's library, however its storage setting reads (LibraryDeleteCore.refuseWipe).
SYSTEM_ROOTS = ["/", "/home", "/root", "/mnt", "/media", "/run", "/run/media", "/srv", "/var", "/var/lib", "/opt", "/usr",
                "/etc", "/boot", "/tmp", "/data"]
SHARED_TOP = {"android", "dcim", "pictures", "download", "downloads", "documents", "music", "movies", "videos", "podcasts",
              "audiobooks", "ringtones", "alarms", "notifications", "recordings", "desktop", "public", "templates"}
LIBRARY_FIELD, LIBRARY_PHRASE = "confirmLibrary", "delete"
LIBRARY_REFUSED = f'Type "{LIBRARY_PHRASE}" to confirm deleting everything in the library'


def library_confirmed(typed) -> bool:
    return isinstance(typed, str) and typed.strip().lower() == LIBRARY_PHRASE


def mounts(text: str | None = None) -> list[str]:
    """Mount points of real filesystems (a drive, a card), from /proc/self/mounts."""
    if text is None:
        try:
            with open("/proc/self/mounts") as f:
                text = f.read()
        except OSError:
            return []
    out = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) > 2 and parts[0].startswith("/dev/"):
            out.append(parts[1].replace("\\040", " "))
    return out


def refuse_wipe(library: str, volume_roots: list[str], extra: list[str] = ()) -> str | None:
    """Why emptying [library] is refused, or None when it is safe: never a volume, a folder holding one, a home
    folder, or a volume's shared top-level folder (DCIM, Downloads, ...)."""
    if not library.startswith("/"):
        return "The library path is not absolute"
    path = os.path.normpath(library)
    path = "/" if path == "//" else path
    roots = list(dict.fromkeys(SYSTEM_ROOTS + [os.path.normpath(r) for r in [*volume_roots, *extra] if r.startswith("/")]))
    for root in roots:
        if path == root:
            return f"The library is the whole folder {root}"
        if root.startswith("/" if path == "/" else path + "/"):
            return f"The library {path} contains {root}"
    if os.path.dirname(path) == "/home":
        return f"The library is the home folder {path}"
    parent = os.path.dirname(path)
    if os.path.dirname(parent) == "/home" and os.path.basename(path).lower() in SHARED_TOP:
        return f"The library is the shared folder {path}"
    for root in roots:
        if root != "/" and path.startswith(root + "/") and "/" not in path[len(root) + 1:] \
                and path[len(root) + 1:].lower() in SHARED_TOP:
            return f"The library is the shared folder {path}"
    return None


def remove_tree(path: str) -> None:
    if os.path.islink(path) or os.path.isfile(path):
        os.unlink(path)
    elif os.path.isdir(path):
        subprocess.run(["rm", "-rf", "--one-file-system", path], check=False)


class Moves:
    def __init__(self, app):
        self.app = app

    @property
    def m(self):
        return self.app.modules

    # ---- where a module's data lives -------------------------------------------------------------

    def library_dir(self, a) -> str | None:
        if not a.storage_path:
            return None
        d = self.m.storage_dir(a)
        if d:
            return d
        if a.services:
            return os.path.join(self.app.layout.app_data(a.id), "storage")
        return os.path.join(self.m.alpine.root, a.storage_path.strip("/"))

    def roots(self, a, library: bool) -> list[apparchive.Root]:
        lib = self.library_dir(a)
        out = [apparchive.Root(f"data{i}", os.path.join(self.m.alpine.root, p.strip("/")), lib)
               for i, p in enumerate(a.data) if p.strip("/") and ".." not in p.split("/")]
        out.append(apparchive.Root("appdata", self.app.layout.app_data(a.id), lib))
        if library and lib:
            out.append(apparchive.Root("library", lib))
        return out

    def wipe(self, a, delete_library: bool, line) -> None:
        """Deletes [a]'s settings and database and, with [delete_library], what is in its library (the folder stays)."""
        lib = self.library_dir(a)
        real_lib = os.path.realpath(lib) if lib else None
        for p in a.data:
            rel = p.strip("/")
            if not rel or ".." in rel.split("/"):
                continue
            path = os.path.join(self.m.alpine.root, rel)
            if os.path.lexists(path) and os.path.realpath(path) != real_lib:
                line(f"Deleting {p}")
                remove_tree(path)
        d = self.app.layout.app_data(a.id)
        if os.path.isdir(d):
            for c in os.listdir(d):
                p = os.path.join(d, c)
                if real_lib and os.path.realpath(p) == real_lib:
                    continue
                remove_tree(p)
        if delete_library and lib and os.path.isdir(lib) and not os.path.islink(lib):
            refused = refuse_wipe(lib, mounts(), [self.app.layout.state, self.m.alpine.root])
            if refused:
                line(f"Kept the library: {refused}")
                return
            sharing = [x.name for x in self.m.sharing(a)]
            line(f"Deleting everything in the library {lib}" + (f" (also used by {', '.join(sharing)})" if sharing else ""))
            for c in os.listdir(lib):
                remove_tree(os.path.join(lib, c))

    def stopped(self, a) -> bool:
        return all(st is None for st, _ in unit_states([s.name for s in self.m.specs(a)]).values())

    # ---- the phone giving it away ----------------------------------------------------------------

    def export(self, h, a, query: dict):
        """GET /api/modules/<id>/export, for another phone in the cluster only."""
        if not self.m.is_installed(a):
            return h.error(409, f"{a.name} isn't installed on {self.app.cluster.name}")
        library = query.get("library") == ["1"]
        roots = self.roots(a, library)
        if query.get("size") == ["1"]:
            lib = [r for r in roots if r.name == "library"]
            return h.json({"bytes": apparchive.size([r for r in roots if r.name != "library"]),
                           "libraryBytes": apparchive.size(lib) if lib else 0,
                           "sharedWith": [x.name for x in self.m.sharing(a)], "owners": True})
        if a.id not in self.m.disabled() or not self.stopped(a):
            return h.error(409, f"Turn {a.name} off on {self.app.cluster.name} first")
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Connection", "close")
        h.end_headers()
        h.close_connection = True
        apparchive.write(roots, h.wfile, owners=query.get("owners") == ["1"])
        h.wfile.flush()

    # ---- the phone taking it over ----------------------------------------------------------------

    def start(self, kind: str, item_id: str, body: dict) -> tuple[int, dict]:
        """POST /api/modules/<id>/move and /api/deploys/<id>/move."""
        cl = self.app.cluster
        src = cl.state.peer(str(body.get("from") or "")) if cl else None
        if not src:
            return 404, {"error": "Pick a phone in the cluster to move it from"}
        if self.app.jobs.running:
            return 409, {"error": f"Another job is running on {cl.name}; wait for it to finish"}
        library, remove_source = bool(body.get("library")), bool(body.get("removeSource"))
        if kind == "modules":
            a = self.m.app(item_id)
            if a is None:
                return 404, {"error": f"no module {item_id}"}
            ok = self.app.jobs.start(f"Moving {a.name} from {src['name']}", lambda: self.move_module(a, src, library, remove_source), a.name)
        else:
            import re
            if not re.fullmatch(r"[a-z0-9-]{1,64}", item_id):
                return 400, {"error": "invalid deployment"}
            if self.app.deploys.get(item_id):
                return 409, {"error": f"{cl.name} already has a deployment called {item_id}"}
            ok = self.app.jobs.start(f"Moving deployment {item_id}", lambda: self.move_deploy(item_id, src, remove_source), item_id)
        return (200, {"ok": True}) if ok else (409, {"error": "another install is running"})

    def move_module(self, a, src: dict, library: bool, remove_source: bool) -> str | None:
        cl, jobs, line = self.app.cluster, self.app.jobs, self.app.jobs.line
        mb = lambda n: f"{n / (1 << 20):.1f} MB"

        def call(method: str, path: str, body: dict | None = None) -> dict:
            st, o = cl.peer_json(src, method, path, body)
            if st != 200:
                raise OSError(o.get("error") or f"{src['name']} answered {st}")
            return o
        stopped_there = False
        try:
            lib_q = "1" if library else "0"
            size = call("GET", f"/api/modules/{a.id}/export?size=1&library={lib_q}")
            nbytes, lib_bytes = int(size.get("bytes") or 0), (int(size.get("libraryBytes") or 0) if library else 0)
            line(f"{a.name} has {mb(nbytes)} of settings and data" + (f" and {mb(lib_bytes)} in its library" if library else ""))
            room = shutil.disk_usage(self.app.layout.state).free - (256 << 20)
            lib = self.library_dir(a)
            lib_free = None
            if lib:
                p = lib
                while not os.path.exists(p):
                    p = os.path.dirname(p)
                lib_free = shutil.disk_usage(p).free
            same_disk = lib_free is None or (lib and os.stat(p).st_dev == os.stat(self.app.layout.state).st_dev)
            if nbytes + (lib_bytes if same_disk else 0) > room:
                raise OSError(f"Not enough space here: needs {mb(nbytes + (lib_bytes if same_disk else 0))}, {mb(max(room, 0))} free")
            if not same_disk and lib_bytes > lib_free:
                raise OSError(f"Not enough space for the library here: needs {mb(lib_bytes)}, {mb(lib_free)} free")

            if not self.m.is_installed(a):
                line(f"Installing {a.name} on this phone first")
                err = self.m.install(a)
                if err:
                    raise OSError(err)
            # Off here too, so the copy doesn't race the fresh install.
            self.m.set_disabled(a.id, True)
            self.m.reconcile()

            line(f"Turning {a.name} off on {src['name']}")
            call("POST", f"/api/modules/{a.id}/disable")
            stopped_there = True
            deadline = time.time() + 120
            names = {s.name.removeprefix(units.UNIT_PREFIX).removesuffix(".service") for s in self.m.specs(a)} | set(a.service_names)
            while True:
                ov = call("GET", "/api/overview")
                mod = next((x for x in (ov.get("modules") or {}).get("apps", []) if x.get("id") == a.id), {})
                active = any((s.get("name") in names) for s in ov.get("services") or [] if s.get("state") not in ("stopped", None))
                if mod.get("state") == "stopped" and not active:
                    break
                if time.time() > deadline:
                    raise OSError(f"{a.name} didn't stop on {src['name']}")
                time.sleep(2)

            line(f"Copying from {src['name']}…")
            roots = self.roots(a, library)
            total, shown = nbytes + lib_bytes, [0]
            owners = "&owners=1" if size.get("owners") else ""
            while True:
                res = cl.peer_stream(src, f"/api/modules/{a.id}/export?library={lib_q}{owners}")
                try:
                    if res.status == 409 and time.time() < deadline:
                        time.sleep(1)
                        continue
                    if res.status != 200:
                        raise OSError(res.json().get("error") or f"{src['name']} answered {res.status}")
                    # Replace this phone's settings and database; a library is merged, never emptied.
                    self.wipe(a, False, lambda _t: None)

                    def progress(done):
                        jobs.report_bytes(done, total or None, jobprogress.PHASE_COPY)
                        if done - shown[0] >= max(total // 20, 32 << 20):
                            shown[0] = done
                            line(f"  {mb(done)} of {mb(total)}")
                    apparchive.read(roots, res.body, folders_only=True, progress=progress)
                    break
                finally:
                    res.close()
            line(f"Copied {mb(total)}")
            self.m.set_disabled(a.id, False)
            self.m.reconcile()
            line(f"{a.name} now runs on this phone")
            if remove_source:
                delete_library = library and not size.get("sharedWith")
                line(f"Removing {a.name} from {src['name']}" + (" (its library stays: other apps there use it)" if library and not delete_library else ""))
                body = {"deleteData": True, "deleteLibrary": delete_library}
                if delete_library:  # the user chose to move the library here, so the copy left behind may go
                    body[LIBRARY_FIELD] = LIBRARY_PHRASE
                try:
                    call("POST", f"/api/modules/{a.id}/remove", body)
                except Exception as e:
                    line(f"Couldn't remove it there: {e}. Remove it from {src['name']}'s Modules page.")
            return None
        except Exception as e:
            if stopped_there:
                line(f"Turning {a.name} back on on {src['name']}")
                try:
                    cl.peer_json(src, "POST", f"/api/modules/{a.id}/enable")
                except Exception:
                    pass
            return str(e) or type(e).__name__

    def move_deploy(self, did: str, src: dict, remove_source: bool) -> str | None:
        cl, line = self.app.cluster, self.app.jobs.line
        st, o = cl.peer_json(src, "GET", f"/api/deploys/{urllib.parse.quote(did)}/config")
        if st != 200:
            return o.get("error") or f"{src['name']} answered {st}"
        if o.get("source") == "upload":
            return "Uploaded deployments can't be moved yet: create it here and upload the project"
        status, out = self.app.deploys.import_config(did, o)
        if status != 200:
            return out.get("error")
        err = self.app.deploys.deploy(did)
        if err:
            return err
        if remove_source:
            try:
                st, o = cl.peer_json(src, "DELETE", f"/api/deploys/{urllib.parse.quote(did)}")
                if st != 200:
                    raise OSError(o.get("error") or f"status {st}")
            except Exception as e:
                line(f"Couldn't delete it on {src['name']}: {e}")
            line(f"{out['name']} moved from {src['name']}")
        return None
