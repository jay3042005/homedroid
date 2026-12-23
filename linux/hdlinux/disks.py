"""The root feature "disks": mounting USB drives for modules (RootDisks and RootDisksCore in the app).

Only block devices whose sysfs path runs through a USB controller are ever listed (sdX), so the phone's own storage
is never a candidate. Disks are mounted at /media/homedroid/<uuid> and only mount points directly there are ever
unmounted; a disk mounted anywhere else is reported and left alone. Mounts are the system's (homedroidd has no
private mount namespace), so modules, Files and SSH all see them; they stay mounted while homedroidd restarts.
"""
import os
import re
import subprocess
import threading
import time

from .features import Feature, Invalid, Outcome, OK, failed

MAX_DISKS = 16
ROOT = "/media/homedroid"
HOME_DIR = "Homedroid"
SUPPORTED = {"ext2", "ext3", "ext4", "f2fs", "ntfs", "ntfs3", "vfat", "exfat", "btrfs", "xfs"}
UNIX_OWNERS = {"ext2", "ext3", "ext4", "f2fs", "btrfs", "xfs"}


def valid_uuid(uuid) -> bool:
    return isinstance(uuid, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9-]{2,39}", uuid) is not None


def settings(posted: dict, current: dict) -> dict:
    if "disks" not in posted:
        return current
    lst = posted["disks"]
    if not isinstance(lst, list):
        raise Invalid("invalid", '"disks" must be a list')
    if len(lst) > MAX_DISKS:
        raise Invalid("too_many", f"At most {MAX_DISKS} disks")
    out, seen = [], set()
    for o in lst:
        if not isinstance(o, dict):
            raise Invalid("invalid", "Each disk must be an object")
        uuid = o.get("uuid")
        if not valid_uuid(uuid):
            raise Invalid("invalid_uuid", f"Not a valid disk UUID: {str(uuid)[:48]}")
        if uuid.lower() in seen:
            raise Invalid("duplicate", f"Disk listed twice: {uuid}")
        seen.add(uuid.lower())
        out.append({"uuid": uuid, "mount": bool(o.get("mount")), "writable": bool(o.get("writable"))})
    return {"disks": out}


def entries(s: dict) -> list[dict]:
    return [e for e in (s.get("disks") or []) if isinstance(e, dict) and valid_uuid(e.get("uuid"))]


def is_usb_path(real: str) -> bool:
    return re.search(r"/usb\d*(/|$)", real) is not None


def parse_blkid(output: str) -> dict[str, dict]:
    """`/dev/sdb1: LABEL="My Disk" UUID="1A2B-3C4D" TYPE="vfat"` by device name (sdb1)."""
    out = {}
    for line in output.splitlines():
        if not line.startswith("/") or ": " not in line:
            continue
        dev, rest = line.split(": ", 1)
        f = dict(re.findall(r'([A-Z_]+)="(.*?)"(?=\s+[A-Z_]+="|\s*$)', rest))
        out[dev.rsplit("/", 1)[-1]] = {"label": f.get("LABEL", ""), "uuid": f.get("UUID", ""), "type": f.get("TYPE", "").lower()}
    return out


def unescape(s: str) -> str:
    return re.sub(r"\\([0-7]{3})", lambda m: chr(int(m.group(1), 8)), s)


def parse_mounts(text: str) -> list[dict]:
    out = []
    for line in text.splitlines():
        f = line.split(" ")
        if len(f) >= 4:
            out.append({"source": unescape(f[0]), "point": unescape(f[1]), "type": f[2], "ro": "ro" in f[3].split(",")})
    return out


def is_ours(point: str, root: str = ROOT) -> bool:
    return point.startswith(root + "/") and valid_uuid(point[len(root) + 1:])


def mount_options(fs: str, writable: bool, uid: int, gid: int) -> list[tuple[str, str]]:
    """(filesystem type, options) to try in order."""
    base = f"{'rw' if writable else 'ro'},nosuid,nodev,noexec,noatime"
    own = f"uid={uid},gid={gid},umask=002"
    if fs in UNIX_OWNERS:
        return [(fs, base)]
    if fs == "vfat":
        return [("vfat", f"{base},{own},iocharset=utf8,shortname=mixed")]
    if fs == "exfat":
        return [("exfat", f"{base},{own}")]
    if fs in ("ntfs", "ntfs3"):
        out = [("ntfs3", f"{base},{own}"), ("ntfs", f"{base},{own}")]
        if writable:
            out.append(("ntfs", f"ro,nosuid,nodev,noexec,noatime,{own}"))
        return out
    return []


def scan(sys_root: str = "/sys", blkid_text: str | None = None, mounts_text: str | None = None, root: str = ROOT) -> list[dict]:
    """The USB partitions on this phone with their state: free, ours (mounted by Homedroid) or other."""
    usb, parts, whole = [], [], {}
    base = os.path.join(sys_root, "block")
    try:
        names = sorted(n for n in os.listdir(base) if re.fullmatch(r"sd[a-z]{1,2}", n))
    except OSError:
        names = []
    for n in names:
        b = os.path.join(base, n)
        if not is_usb_path(os.path.realpath(b)):
            continue
        usb.append(n)
        whole[n] = (int(_read(os.path.join(b, "size")) or 0) * 512, _read(os.path.join(b, "dev")) or "")
        for p in sorted(os.listdir(b)):
            if p.startswith(n) and os.path.isfile(os.path.join(b, p, "partition")):
                parts.append((n, p, int(_read(os.path.join(b, p, "size")) or 0) * 512))
    if blkid_text is None:
        devs = [f"/dev/{p}" for _, p, _ in parts] + [f"/dev/{n}" for n in usb if not any(d == n for d, _, _ in parts)]
        blkid_text = _run(["blkid", *devs])[1] if devs else ""
    if mounts_text is None:
        mounts_text = _read("/proc/self/mounts") or ""
    blk, mounts = parse_blkid(blkid_text), parse_mounts(mounts_text)
    out = []
    for disk in usb:
        mine = [(p, size) for d, p, size in parts if d == disk]
        for name, size in (mine or [(disk, whole[disk][0])]):
            b = blk.get(name, {})
            if not b.get("type") and size < (1 << 20):
                continue
            uuid = b.get("uuid", "")
            state, point, ro = "free", "", False
            for m in mounts:
                if m["source"] == f"/dev/{name}" or (uuid and m["source"] == f"/dev/disk/by-uuid/{uuid}"):
                    state, point, ro = ("ours" if is_ours(m["point"], root) else "other"), m["point"], m["ro"]
                    if state == "ours":
                        break
            fs = b.get("type", "")
            out.append({"name": name, "device": f"/dev/{name}", "size": size, "type": fs, "label": b.get("label", ""),
                        "uuid": uuid, "mountable": valid_uuid(uuid) and fs in SUPPORTED, "state": state,
                        "mounted": state == "ours", "mountPoint": point, "readOnly": ro})
    return out


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read().strip()
    except OSError:
        return None


def _run(argv: list[str], timeout: int = 60) -> tuple[int, str]:
    try:
        p = subprocess.run(argv, capture_output=True, text=True, timeout=timeout)
        return p.returncode, (p.stdout + p.stderr).strip()
    except (OSError, subprocess.TimeoutExpired) as e:
        return 1, str(e)


def mounted_volumes(mounts_text: str | None = None, root: str = ROOT) -> list[dict]:
    """The disks this feature mounted, for Files, Backups and the storage pickers: {uuid, path, label, readOnly}."""
    if mounts_text is None:
        mounts_text = _read("/proc/self/mounts") or ""
    labels = {}
    try:
        for n in os.listdir("/dev/disk/by-label"):
            labels[os.path.realpath(os.path.join("/dev/disk/by-label", n))] = re.sub(
                r"\\x([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), n)
    except OSError:
        pass
    out, seen = [], set()
    for m in parse_mounts(mounts_text):
        if is_ours(m["point"], root) and m["point"] not in seen:
            seen.add(m["point"])
            uuid = m["point"][len(root) + 1:]
            out.append({"uuid": uuid, "path": m["point"], "label": labels.get(os.path.realpath(m["source"])) or uuid, "readOnly": m["ro"]})
    return sorted(out, key=lambda v: v["uuid"])


class Disks(Feature):
    id = "disks"

    def __init__(self, store, modules=None, owner=None, root: str = ROOT, run=_run, scanner=scan):
        super().__init__(store)
        self.modules, self.owner, self.root, self.run, self.scanner = modules, owner, root, run, scanner
        self.parts: list[dict] | None = None
        self.scan_at = 0
        self.notes: dict[str, str] = {}
        self.note_detail: dict[str, str] = {}
        self.ejected: set[str] = set()
        self.lock = threading.Lock()

    def settings(self, posted, current):
        nxt = settings(posted, current)
        if "disks" in posted:
            self.ejected.clear()
        return nxt

    def _scan(self) -> None:
        self.parts = self.scanner(root=self.root)
        self.scan_at = int(time.time())

    def _part(self, uuid: str) -> dict | None:
        return next((p for p in self.parts or [] if p["uuid"].lower() == uuid.lower()), None)

    def _ids(self) -> tuple[int, int]:
        try:
            u = self.owner() if self.owner else None
            return (u.pw_uid, u.pw_gid) if u else (0, 0)
        except Exception:
            return 0, 0

    def _mount(self, p: dict, writable: bool) -> str | None:
        d = os.path.join(self.root, p["uuid"])
        os.makedirs(self.root, mode=0o755, exist_ok=True)
        if os.path.islink(d) or (os.path.exists(d) and not os.path.isdir(d)):
            return "The mount point is not a plain folder"
        os.makedirs(d, mode=0o755, exist_ok=True)
        if os.path.realpath(d) != d:
            return "The mount point is not a plain folder"
        err = "Unsupported filesystem"
        for fs, opts in mount_options(p["type"], writable, *self._ids()):
            rc, out = self.run(["mount", "-t", fs, "-o", opts, p["device"], d])
            if rc == 0:
                return None
            err = out or f"mount exited with {rc}"
        return err

    def _unmount(self, point: str) -> str | None:
        if not is_ours(point, self.root):
            return "Not a Homedroid mount point"
        self.run(["sync"])
        rc, out = self.run(["umount", point])
        if rc != 0:
            rc, out = self.run(["umount", "-l", point])
        if rc == 0:
            try:
                os.rmdir(point)
            except OSError:
                pass
        return None if rc == 0 else (out or f"umount exited with {rc}")

    def _restart_modules_on(self, points: list[str]) -> None:
        m = self.modules
        if not m or not points:
            return
        names = []
        for a in m.installed():
            d = m.storage_dir(a)
            if d and any(d == p or d.startswith(p + "/") for p in points) and a.id not in m.disabled():
                names += [s.name for s in m.specs(a)]
        if names:
            self.run(["systemctl", "restart", "--no-block", *names])

    def apply(self, s):
        with self.lock:
            self._scan()
            failures, mounted, changed = [], [], False
            self.notes.clear(), self.note_detail.clear()
            for e in entries(s):
                p = self._part(e["uuid"])
                if p is None:
                    self.notes[e["uuid"]] = "absent"
                    continue
                name = p["label"] or p["uuid"]
                if not e["mount"]:
                    if p["state"] == "ours":
                        err = self._unmount(p["mountPoint"])
                        if err:
                            failures.append(f"{name}: {err}")
                        changed = True
                elif p["uuid"] in self.ejected:
                    pass
                elif p["state"] == "other":
                    self.notes[e["uuid"]] = "other"
                elif not p["mountable"]:
                    self.notes[e["uuid"]] = "unsupported"
                elif p["state"] == "ours":
                    if p["readOnly"] == e["writable"]:
                        rc, out = self.run(["mount", "-o", "remount," + ("rw" if e["writable"] else "ro"), p["mountPoint"]])
                        if rc != 0:
                            self.notes[e["uuid"]], self.note_detail[e["uuid"]] = "failed", out
                            failures.append(f"{name}: {out}")
                        changed = True
                else:
                    err = self._mount(p, e["writable"])
                    if err:
                        self.notes[e["uuid"]], self.note_detail[e["uuid"]] = "failed", err
                        failures.append(f"{name}: {err}")
                    else:
                        mounted.append(os.path.join(self.root, p["uuid"]))
                    changed = True
            if changed:
                self._scan()
            for e in entries(s):
                p = self._part(e["uuid"])
                if e["mount"] and e["writable"] and p and p["state"] == "ours" and p["readOnly"] and e["uuid"] not in self.notes:
                    self.notes[e["uuid"]] = "readonly_fallback"
            self._restart_modules_on(mounted)
            return OK if not failures else failed("; ".join(failures))

    def revert(self, s):
        with self.lock:
            failures = []
            for v in mounted_volumes(root=self.root):
                err = self._unmount(v["path"])
                if err:
                    failures.append(f"{v['uuid']}: {err}")
            self._scan()
            return OK if not failures else failed("; ".join(failures))

    def status(self, s):
        out = []
        for p in self.parts or []:
            u = p["uuid"]
            out.append({**p, "mountPoint": p["mountPoint"] if p["state"] != "free" else "", "note": self.notes.get(u, ""),
                        "noteDetail": self.note_detail.get(u, ""), "owned": True, "hint": "", "ejected": bool(u) and u in self.ejected})
        return {"scanned": self.parts is not None, "time": self.scan_at, "ns": "same", "disks": out}

    def action(self, name, body, s):
        if name == "scan":
            with self.lock:
                self._scan()
            return OK
        if name not in ("own", "eject"):
            return None
        uuid = body.get("uuid")
        if not valid_uuid(uuid):
            return Outcome(False, "invalid_uuid", "Not a valid disk UUID")
        with self.lock:
            self._scan()
            p = self._part(uuid)
            if p is None or p["state"] != "ours":
                return Outcome(False, "not_ours", "That disk isn't mounted by Homedroid")
            if name == "eject":
                self.ejected.add(p["uuid"])
                err = self._unmount(p["mountPoint"])
                self._scan()
                return failed(err) if err else OK
            if p["readOnly"]:
                return Outcome(False, "read_only", "The disk is mounted read-only")
            # A Homedroid folder for the phone's own user (SSH, SFTP); modules run as root and can write anywhere.
            home = os.path.join(p["mountPoint"], HOME_DIR)
            if os.path.islink(home):
                return failed("Homedroid on the disk is a link; remove it first")
            try:
                os.makedirs(home, mode=0o775, exist_ok=True)
                if p["type"] in UNIX_OWNERS:
                    os.lchown(home, *self._ids())
            except OSError as e:
                return failed(str(e))
            return OK
