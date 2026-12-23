"""An app's data as one stream, for moving it to another phone in the cluster (AppArchive.kt).

The format is the Android app's, so a module can move between an Android phone and a Linux one:
"HDMOVE1\\n", then entries, each a type byte and a name in Java's modified UTF-8 (DataOutputStream.writeUTF):
  D name mode:int32 mtime-ms:int64            a folder
  F name mode:int32 mtime-ms:int64 size:int64 bytes   a file
  L name target:utf                            a symbolic link (never followed)
  E                                            the end
Names start with their root ("data0", "appdata", "library"). Mode is the nine permission bits, or -1.

Between two Linux phones the reader may ask for owners as well (services here run as several users, Android's
all run as one): then an "O name uid:int32 gid:int32" entry follows each entry. Android never asks for it.

Reading refuses anything outside the roots it was given, never follows a link, and (with folders_only) refuses an
entry that would replace a root with a file or link.
"""
import os
import stat
import struct

MAGIC = b"HDMOVE1\n"


class ArchiveError(OSError):
    pass


class Root:
    def __init__(self, name: str, path: str, skip: str | None = None):
        self.name, self.path, self.skip = name, path, skip


# ---- Java's modified UTF-8 --------------------------------------------------------------------------

def encode_utf(s: str) -> bytes:
    out = bytearray()
    for ch in s:
        c = ord(ch)
        units = [c] if c < 0x10000 else [0xD800 + ((c - 0x10000) >> 10), 0xDC00 + ((c - 0x10000) & 0x3FF)]
        for u in units:
            if 0 < u < 0x80:
                out.append(u)
            elif u < 0x800:
                out += bytes((0xC0 | (u >> 6), 0x80 | (u & 0x3F)))
            else:
                out += bytes((0xE0 | (u >> 12), 0x80 | ((u >> 6) & 0x3F), 0x80 | (u & 0x3F)))
    if len(out) > 0xFFFF:
        raise ArchiveError("name too long")
    return struct.pack(">H", len(out)) + bytes(out)


def decode_utf(b: bytes) -> str:
    units, i = [], 0
    while i < len(b):
        x = b[i]
        if x < 0x80:
            units.append(x); i += 1
        elif x >> 5 == 0b110 and i + 1 < len(b):
            units.append(((x & 0x1F) << 6) | (b[i + 1] & 0x3F)); i += 2
        elif x >> 4 == 0b1110 and i + 2 < len(b):
            units.append(((x & 0x0F) << 12) | ((b[i + 1] & 0x3F) << 6) | (b[i + 2] & 0x3F)); i += 3
        else:
            raise ArchiveError("bad name in archive")
    # Pairs of surrogates are one character; a lone one (a file name that isn't UTF-8) stays as Python's escape.
    out, j = [], 0
    while j < len(units):
        u = units[j]
        if 0xD800 <= u < 0xDC00 and j + 1 < len(units) and 0xDC00 <= units[j + 1] < 0xE000:
            out.append(chr(0x10000 + ((u - 0xD800) << 10) + (units[j + 1] - 0xDC00))); j += 2
        else:
            out.append(chr(u)); j += 1
    return "".join(out)


# ---- writing -----------------------------------------------------------------------------------------

def walk(roots: list[Root]):
    """(stream name, path, lstat) for every entry, root first, never following links."""
    for root in roots:
        try:
            st = os.lstat(root.path)
        except OSError:
            continue
        skip = os.path.realpath(root.skip) if root.skip else None
        yield root.name, root.path, st
        if not stat.S_ISDIR(st.st_mode):
            continue
        stack = [(root.name, root.path)]
        while stack:
            name, path = stack.pop()
            try:
                children = sorted(os.listdir(path))
            except OSError:
                continue
            for c in children:
                p = os.path.join(path, c)
                try:
                    cst = os.lstat(p)
                except OSError:
                    continue
                if stat.S_ISDIR(cst.st_mode):
                    if skip and os.path.realpath(p) == skip:
                        continue
                    yield f"{name}/{c}", p, cst
                    stack.append((f"{name}/{c}", p))
                elif stat.S_ISREG(cst.st_mode) or stat.S_ISLNK(cst.st_mode):
                    yield f"{name}/{c}", p, cst


def size(roots: list[Root]) -> int:
    return sum(st.st_size for _, _, st in walk(roots) if stat.S_ISREG(st.st_mode))


def write(roots: list[Root], out, owners: bool = False, progress=None) -> None:
    """Writes the stream to [out] (a file object with write)."""
    out.write(MAGIC)
    sent = 0
    for name, path, st in walk(roots):
        mode = stat.S_IMODE(st.st_mode) & 0o777
        mtime = st.st_mtime_ns // 1_000_000
        if stat.S_ISLNK(st.st_mode):
            out.write(b"L" + encode_utf(name) + encode_utf(os.readlink(path)))
        elif stat.S_ISDIR(st.st_mode):
            out.write(b"D" + encode_utf(name) + struct.pack(">iq", mode, mtime))
        else:
            n = st.st_size
            out.write(b"F" + encode_utf(name) + struct.pack(">iqq", mode, mtime, n))
            try:
                fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
            except OSError:
                fd = None
            left = n
            if fd is not None:
                with os.fdopen(fd, "rb") as f:
                    while left > 0:
                        b = f.read(min(1 << 16, left))
                        if not b:
                            break
                        out.write(b)
                        left -= len(b)
                        sent += len(b)
            # A file that shrank (or vanished) while copying is padded; the app is stopped, so this is rare.
            while left > 0:
                k = min(1 << 16, left)
                out.write(bytes(k))
                left -= k
            if progress:
                progress(sent)
        if owners:
            out.write(b"O" + encode_utf(name) + struct.pack(">ii", st.st_uid, st.st_gid))
    out.write(b"E")


# ---- reading -----------------------------------------------------------------------------------------

class _Reader:
    def __init__(self, f):
        self.f = f

    def exact(self, n: int) -> bytes:
        b = bytearray()
        while len(b) < n:
            chunk = self.f.read(n - len(b))
            if not chunk:
                raise ArchiveError("archive cut off")
            b += chunk
        return bytes(b)

    def utf(self) -> str:
        return decode_utf(self.exact(struct.unpack(">H", self.exact(2))[0]))


def _resolve(by_name: dict[str, Root], name: str) -> str:
    """Where entry [name] goes: inside its root only, and never through a link."""
    parts = name.split("/")
    if any(p in ("", ".", "..") or "\x00" in p for p in parts):
        raise ArchiveError("bad path in archive")
    root = by_name.get(parts[0])
    if root is None:
        raise ArchiveError(f"unexpected data in archive: {parts[0]}")
    path = root.path
    for p in parts[1:]:
        if os.path.islink(path):
            raise ArchiveError("archive writes through a link")
        path = os.path.join(path, p)
    return path


def _makedirs(path: str) -> None:
    missing = []
    while not os.path.lexists(path):
        missing.append(path)
        path = os.path.dirname(path)
    if os.path.islink(path) or not os.path.isdir(path):
        raise ArchiveError("archive writes through a link")
    for d in reversed(missing):
        os.mkdir(d, 0o755)


def _remove(path: str) -> None:
    if os.path.isdir(path) and not os.path.islink(path):
        raise ArchiveError("archive replaces a folder with a file")
    if os.path.lexists(path):
        os.unlink(path)


def read(roots: list[Root], f, folders_only: bool = False, progress=None) -> int:
    """Unpacks a stream from [write] into [roots], matched by name. Returns bytes of file content written."""
    r = _Reader(f)
    if r.exact(len(MAGIC)) != MAGIC:
        raise ArchiveError("not an app archive")
    by_name = {x.name: x for x in roots}
    dir_times: list[tuple[str, int]] = []
    written = 0
    while True:
        t = r.exact(1)
        if t == b"E":
            break
        name = r.utf()
        target = _resolve(by_name, name)
        if folders_only and t in (b"F", b"L") and "/" not in name:
            raise ArchiveError("archive replaces a root")
        if t == b"D":
            mode, mtime = struct.unpack(">iq", r.exact(12))
            if os.path.islink(target):
                raise ArchiveError("archive writes through a link")
            if not os.path.isdir(target):
                if os.path.lexists(target):
                    os.unlink(target)
                _makedirs(target)
            if mode >= 0:
                os.chmod(target, mode & 0o777)
            dir_times.append((target, mtime))
        elif t == b"F":
            mode, mtime, n = struct.unpack(">iqq", r.exact(20))
            if n < 0:
                raise ArchiveError("bad size")
            _makedirs(os.path.dirname(target))
            _remove(target)
            fd = os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
            with os.fdopen(fd, "wb") as out:
                left = n
                while left > 0:
                    b = f.read(min(1 << 16, left))
                    if not b:
                        raise ArchiveError("archive cut off")
                    out.write(b)
                    left -= len(b)
                    written += len(b)
            if mode >= 0:
                os.chmod(target, mode & 0o777, follow_symlinks=False)
            os.utime(target, ns=(mtime * 1_000_000, mtime * 1_000_000), follow_symlinks=False)
            if progress:
                progress(written)
        elif t == b"L":
            link = r.utf()
            _makedirs(os.path.dirname(target))
            _remove(target)
            os.symlink(link, target)
        elif t == b"O":
            uid, gid = struct.unpack(">ii", r.exact(8))
            if os.path.lexists(target) and uid >= 0 and gid >= 0:
                try:
                    os.lchown(target, uid, gid)
                except OSError:
                    pass
        else:
            raise ArchiveError("bad archive entry")
    for d, mtime in reversed(dir_times):  # folders last: writing their contents changed their times
        try:
            os.utime(d, ns=(mtime * 1_000_000, mtime * 1_000_000), follow_symlinks=False)
        except OSError:
            pass
    return written
