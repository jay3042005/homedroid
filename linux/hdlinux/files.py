"""The dashboard's file browser (FileBrowser.kt): list, download with ranges, folders as zip, upload,
new folder, rename and delete, inside a few roots and nothing outside them.

Paths are relative to a root. Reading or writing through a symlink is allowed only when it points
inside the same root; renames and deletes act on the link itself, and zips skip links.
"""

import mimetypes
import os
import re
import shutil
import stat
import threading
import urllib.parse
import zipfile
from urllib.parse import quote

from . import apparchive

RANGE = re.compile(r"bytes=(\d*)-(\d*)")
_ROOT_ID = re.compile(r"[a-z0-9]{1,40}")


class Root:
    def __init__(self, rid: str, label: str, path: str):
        self.id, self.label, self.path = rid, label, path


def resolve(root: Root, rel: str, follow: bool) -> str | None:
    """[rel] inside [root], or None if it leads outside through ".." or a symlink. Without [follow], a
    symlink named by [rel] is returned as is (only its folder is resolved)."""
    base = os.path.realpath(root.path)

    def inside(p: str) -> bool:
        return p == base or p.startswith(base + os.sep)

    path = os.path.normpath(os.path.join(base, rel.lstrip("/")))
    if not inside(path):
        return None
    if path == base:
        return base
    f = os.path.join(os.path.realpath(os.path.dirname(path)), os.path.basename(path))
    if not inside(f):
        return None
    if not follow:
        return f
    real = os.path.realpath(f)
    return real if inside(real) else None


def roots(modules, extra_home: str = "/home") -> list[Root]:
    out = []
    groups: dict[str, list] = {}
    for a in modules.installed():
        if a.storage_path:
            groups.setdefault(a.storage_key, []).append(a)
    for key, group in groups.items():
        a = group[0]
        d = modules.storage_dir(a) or (os.path.join(modules.alpine.root, a.storage_path.lstrip("/")) if not a.services
                                       else os.path.join(modules.layout.app_data(a.id), "storage"))
        out.append(Root(re.sub(r"[^a-z0-9]", "", key.lower())[:40] or a.id, f"{a.storage_label} ({', '.join(x.name for x in group)})", d))
    out.append(Root("home", "Home folders", extra_home))
    if os.path.isdir("/srv/homedroid"):
        out.append(Root("srv", "Homedroid folders (/srv/homedroid)", "/srv/homedroid"))
    # USB drives the Disks feature mounted.
    from .disks import mounted_volumes
    for v in mounted_volumes():
        out.append(Root("usb" + re.sub(r"[^a-z0-9]", "", v["uuid"].lower())[:30], f"USB disk {v['label']}", v["path"]))
    # USB drives and cards that udisks or the owner mounted.
    for base in ("/run/media", "/media", "/mnt"):
        try:
            for user_or_dev in sorted(os.listdir(base)):
                p = os.path.join(base, user_or_dev)
                if base == "/run/media" and os.path.isdir(p):
                    for dev in sorted(os.listdir(p)):
                        if os.path.ismount(os.path.join(p, dev)):
                            out.append(Root(re.sub(r"[^a-z0-9]", "", dev.lower())[:30] or "drive", f"Drive {dev}", os.path.join(p, dev)))
                elif os.path.ismount(p):
                    out.append(Root(re.sub(r"[^a-z0-9]", "", user_or_dev.lower())[:30] or "drive", f"Drive {user_or_dev}", p))
        except OSError:
            continue
    seen, unique = set(), []
    for r in out:
        if os.path.isdir(r.path) and r.id not in seen:
            seen.add(r.id)
            unique.append(r)
    return unique


def match_owner(path: str) -> None:
    """Gives a new file or folder its folder's owner, so files uploaded into /home/<user> stay that user's."""
    try:
        st = os.stat(os.path.dirname(path))
        os.lchown(path, st.st_uid, st.st_gid)
    except OSError:
        pass


def disk(path: str) -> tuple[int, int]:
    try:
        st = os.statvfs(path)
        return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize
    except OSError:
        return 0, 0


def delete_tree(path: str) -> None:
    """Removes a link as a link, never what it points to."""
    if os.path.islink(path) or not os.path.isdir(path):
        os.remove(path)
    else:
        shutil.rmtree(path)


def mime(name: str) -> str:
    return mimetypes.guess_type(name)[0] or "application/octet-stream"


def disposition(name: str, inline: bool) -> str:
    return ("inline" if inline else "attachment") + "; filename*=UTF-8''" + quote(name, safe="")


class Transfers:
    """Copies from other phones into this one, running and recent, for the dashboard (Transfers in the app)."""

    def __init__(self):
        self.lock = threading.Lock()
        self.items: list[dict] = []
        self.next = 1

    def start(self, name: str, src: str, move: bool) -> dict:
        with self.lock:
            t = {"id": self.next, "name": name, "from": src, "move": move, "total": 0, "done": 0, "state": "running", "error": None}
            self.next += 1
            self.items = (self.items + [t])[-20:]
            return t

    def json(self) -> list[dict]:
        with self.lock:
            return [dict(t) for t in self.items]


class FileBrowser:
    def __init__(self, modules, home: str = "/home", cluster=lambda: None):
        self.m = modules
        self.home = home
        self.cluster = cluster
        self.transfers = Transfers()

    def roots(self) -> list[Root]:
        return roots(self.m, self.home)

    def handle(self, h, method: str, seg: list[str], query: dict):
        if not seg:
            return h.json([{"id": r.id, "label": r.label, "free": disk(r.path)[0], "total": disk(r.path)[1]} for r in self.roots()])
        if seg == ["transfers"] and method == "GET":
            return h.json(self.transfers.json())
        root = next((r for r in self.roots() if r.id == seg[0]), None)
        if root is None:
            return h.error(404, "no such location")
        sub = seg[1] if len(seg) > 1 else None
        if (method, sub) == ("GET", "pack"):
            return self.pack(h, root, query)
        if (method, sub) == ("POST", "fetch"):
            return self.fetch(h, root, query)
        rel = (query.get("path") or [""])[0]
        on_link = (method, sub) in (("POST", "move"), ("DELETE", None))
        f = resolve(root, rel, follow=not on_link)
        if f is None:
            return h.error(403, f"outside {root.label}")
        base = os.path.realpath(root.path)
        if (method, sub) == ("GET", None):
            if not os.path.isdir(f):
                return h.error(404, f"no folder {os.path.basename(f)}")
            entries = []
            for n in os.listdir(f):
                p = os.path.join(f, n)
                try:
                    st = os.stat(p)
                except OSError:
                    continue
                d = stat.S_ISDIR(st.st_mode)
                entries.append({"name": n, "dir": d, "size": 0 if d else st.st_size, "modified": int(st.st_mtime * 1000)})
            entries.sort(key=lambda e: (not e["dir"], e["name"].lower()))
            return h.json({"root": root.id, "label": root.label, "free": disk(f)[0], "entries": entries})
        if (method, sub) == ("GET", "download"):
            return self.download(h, f, query.get("inline") == ["1"])
        if (method, sub) == ("PUT", None):
            return self.upload(h, base, f, query.get("overwrite") == ["1"])
        if (method, sub) == ("POST", "mkdir"):
            if os.path.lexists(f):
                return h.error(409, f"{os.path.basename(f)} already exists")
            os.makedirs(f)
            match_owner(f)
            return h.ok()
        if (method, sub) == ("POST", "move"):
            to = resolve(root, str(h.body_json().get("to", "")), follow=False)
            if to is None:
                return h.error(403, f"outside {root.label}")
            if f == base or not os.path.lexists(f):
                return h.error(404, "nothing to move")
            if os.path.lexists(to):
                return h.error(409, f"{os.path.basename(to)} already exists")
            os.makedirs(os.path.dirname(to), exist_ok=True)
            os.rename(f, to)
            return h.ok()
        if (method, sub) == ("DELETE", None):
            if f == base:
                return h.error(403, f"can't delete {root.label}")
            if not os.path.lexists(f):
                return h.error(404, "nothing to delete")
            delete_tree(f)
            return h.ok()
        return h.error(404, "no such endpoint")

    def download(self, h, f: str, inline: bool):
        name = os.path.basename(f)
        if os.path.isdir(f):
            h.send_response(200)
            h.send_header("Content-Type", "application/zip")
            h.send_header("Content-Disposition", disposition(name + ".zip", False))
            h.send_header("Connection", "close")
            h.end_headers()
            h.close_connection = True
            # Stored, not deflated: media doesn't shrink and phones are slow. Links are skipped.
            with zipfile.ZipFile(h.wfile, "w", compression=zipfile.ZIP_STORED, allowZip64=True) as z:
                for dirpath, dirnames, filenames in os.walk(f):
                    dirnames[:] = [d for d in dirnames if not os.path.islink(os.path.join(dirpath, d))]
                    for fn in filenames:
                        p = os.path.join(dirpath, fn)
                        if os.path.islink(p) or not os.path.isfile(p):
                            continue
                        try:
                            z.write(p, os.path.relpath(p, f))
                        except OSError:
                            continue
            return None
        if not os.path.isfile(f):
            return h.error(404, f"no file {name}")
        size = os.path.getsize(f)
        ctype = mime(name)
        playable = ctype.startswith(("video/", "audio/"))
        headers = {
            "Content-Disposition": disposition(name, inline),
            "Accept-Ranges": "bytes",
            # Files are the owner's, not the dashboard's: never let one run script on this origin.
            "Content-Security-Policy": ("" if playable else "sandbox; ") + "default-src 'none'; img-src 'self'; media-src 'self'; style-src 'unsafe-inline'",
            "X-Content-Type-Options": "nosniff",
        }
        start, end, status = 0, size - 1, 200
        m = RANGE.fullmatch((h.headers.get("Range") or "").strip())
        if m and (m.group(1) or m.group(2)):
            a, b = m.group(1), m.group(2)
            if not a:
                start = max(0, size - int(b))
            else:
                start = int(a)
                if b:
                    end = min(end, int(b))
            if start > end or start >= size:
                h.send_response(416)
                h.send_header("Content-Range", f"bytes */{size}")
                h.send_header("Content-Length", "0")
                h.end_headers()
                return None
            status = 206
            headers["Content-Range"] = f"bytes {start}-{end}/{size}"
        count = 0 if size == 0 else end - start + 1
        h.send_response(status)
        h.send_header("Content-Type", ctype)
        h.send_header("Content-Length", str(count))
        for k, v in headers.items():
            h.send_header(k, v)
        h.end_headers()
        if h.command == "HEAD":
            return None
        with open(f, "rb") as fh:
            fh.seek(start)
            left = count
            while left > 0:
                chunk = fh.read(min(1 << 16, left))
                if not chunk:
                    break
                h.wfile.write(chunk)
                left -= len(chunk)
        return None

    def upload(self, h, base: str, f: str, overwrite: bool):
        """Streams the body into [f] through a hidden temporary file, so a broken upload leaves nothing."""
        name = os.path.basename(f)
        length = int(h.headers.get("Content-Length") or -1)
        if f == base or os.path.isdir(f):
            h.close_connection = True
            return h.error(409, f"{name} is a folder")
        if os.path.lexists(f) and not overwrite:
            h.close_connection = True
            return h.error(409, f"{name} already exists")
        parent = os.path.dirname(f)
        os.makedirs(parent, exist_ok=True)
        if length < 0:
            h.close_connection = True
            return h.error(411, "the upload needs a length")
        if length > disk(parent)[0]:
            h.close_connection = True
            return h.error(507, f"not enough space for {name}")
        part = os.path.join(parent, f".{name}.upload")
        left = length
        try:
            with open(part, "wb") as out:
                while left > 0:
                    chunk = h.rfile.read(min(1 << 16, left))
                    if not chunk:
                        break
                    out.write(chunk)
                    left -= len(chunk)
        except OSError:
            if os.path.exists(part):
                os.remove(part)
            raise
        if left > 0:
            os.remove(part)
            h.close_connection = True
            return h.error(400, f"upload of {name} was cut off")
        os.replace(part, f)
        match_owner(f)
        return h.json({"ok": True}, 201)

    # ---- between phones in a cluster (FileBrowser.pack and fetch in the app) -------------------------

    def pack(self, h, root: Root, query: dict):
        """A file or folder as an app archive, for the phone copying it (?size=1 measures it)."""
        if not getattr(h, "peer", None):
            return h.error(403, "Only other phones in the cluster can do this")
        f = resolve(root, (query.get("path") or [""])[0], follow=False)
        if f is None:
            return h.error(403, f"outside {root.label}")
        if f == os.path.realpath(root.path) or not os.path.lexists(f):
            return h.error(404, "nothing to copy")
        parts = [apparchive.Root("f", f)]
        if query.get("size") == ["1"]:
            return h.json({"bytes": apparchive.size(parts), "dir": os.path.isdir(f) and not os.path.islink(f)})
        h.send_response(200)
        h.send_header("Content-Type", "application/octet-stream")
        h.send_header("Connection", "close")
        h.end_headers()
        h.close_connection = True
        apparchive.write(parts, h.wfile)
        h.wfile.flush()

    def fetch(self, h, root: Root, query: dict):
        """Copies (with "move", moves) a file or folder from another phone into [root] at ?path=, in the background."""
        cl = self.cluster()
        if cl is None:
            return h.error(409, "The cluster isn't running")
        try:
            body = h.body_json()
        except ValueError as e:
            return h.error(400, str(e))
        src = cl.state.peer(str(body.get("from") or ""))
        if not src:
            return h.error(404, "That phone isn't in the cluster")
        src_root = str(body.get("root") or "")
        if not re.fullmatch(r"[a-z0-9]{1,40}", src_root):
            return h.error(400, "invalid location")
        src_path = str(body.get("path") or "").strip("/")
        if not src_path:
            return h.error(400, "pick something to copy")
        dest = resolve(root, (query.get("path") or [""])[0], follow=False)
        if dest is None:
            return h.error(403, f"outside {root.label}")
        if dest == os.path.realpath(root.path):
            return h.error(400, "pick a name for the copy")
        if os.path.lexists(dest):
            return h.error(409, f"{os.path.basename(dest)} already exists here")
        move = bool(body.get("move"))
        t = self.transfers.start(os.path.basename(dest), src["name"], move)

        def run():
            tmp = os.path.join(os.path.dirname(dest), f".{os.path.basename(dest)}.transfer")
            try:
                q = "?path=" + urllib.parse.quote(src_path, safe="")
                st, size = cl.peer_json(src, "GET", f"/api/files/{src_root}/pack{q}&size=1")
                if st != 200:
                    raise OSError(size.get("error") or f"{src['name']} answered {st}")
                t["total"] = int(size.get("bytes") or 0)
                os.makedirs(os.path.dirname(dest), exist_ok=True)
                if t["total"] > shutil.disk_usage(os.path.dirname(dest)).free:
                    raise OSError(f"not enough space here for {os.path.basename(dest)}")
                res = cl.peer_stream(src, f"/api/files/{src_root}/pack{q}")
                try:
                    if res.status != 200:
                        raise OSError(f"{src['name']} answered {res.status}")
                    apparchive.read([apparchive.Root("f", tmp)], res.body, progress=lambda n: t.__setitem__("done", n))
                finally:
                    res.close()
                if os.path.lexists(dest):
                    raise OSError(f"could not save {os.path.basename(dest)}")
                os.rename(tmp, dest)
                if move:
                    st, o = cl.peer_json(src, "DELETE", f"/api/files/{src_root}{q}")
                    if st != 200:
                        raise OSError(f"copied, but couldn't delete it on {src['name']}: {o.get('error', '')}")
                t["state"] = "done"
            except Exception as e:
                if os.path.lexists(tmp):
                    delete_tree(tmp)
                t["error"], t["state"] = str(e) or type(e).__name__, "failed"
        threading.Thread(target=run, name="file-transfer", daemon=True).start()
        return h.json(dict(t))
