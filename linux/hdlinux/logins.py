"""Generated logins that a module keeps in its own files, shown on its card on request.

A port of SecretFileCore, NoticeCore and ModuleConnection from the app. The polled module list only
says that a login exists (masked); the real value is read when the owner opens the card's
Connection button: GET /api/modules/<id>/notice or /connection, never logged and never cached.
"""

import os
import re

MASK = "\u2022" * 6
MAX_PLAIN_BYTES = 129
MAX_SCANNED_BYTES = 65536


def resolve(alpine_root: str, app_data: str | None, path: str) -> str | None:
    """[path] in the Alpine rootfs (/var/lib/x/file) or, with "@data/", in the app's data folder.

    Null for anything that leaves its base, through ".." or a symlink: both bases are real paths and
    the file's real path must stay inside.
    """
    if path.startswith("@data/"):
        if not app_data:
            return None
        base, rel = app_data, path[len("@data/"):]
    else:
        base, rel = alpine_root, path.lstrip("/")
    try:
        root = os.path.realpath(base)
        target = os.path.realpath(os.path.join(root, rel))
    except (OSError, ValueError):
        return None
    if target != root and not target.startswith(root + os.sep):
        return None
    return target


def extract(content: str, pattern: str | None) -> str | None:
    """The whole file (one trailing newline allowed), or the first group of [pattern]; 1..128 printable ASCII."""
    if pattern is None:
        text = content[:-1] if content.endswith("\n") else content
    else:
        m = re.search(pattern, content, re.M)
        if not m or not m.groups():
            return None
        text = m.group(1)
    if not 1 <= len(text) <= 128 or not all("!" <= c <= "~" for c in text):
        return None
    return text


def read(alpine_root: str, app_data: str | None, path: str, pattern: str | None = None) -> str | None:
    f = resolve(alpine_root, app_data, path)
    if f is None or not os.path.isfile(f):
        return None
    limit = MAX_PLAIN_BYTES if pattern is None else MAX_SCANNED_BYTES
    try:
        size = os.path.getsize(f)
        if not 1 <= size <= limit:
            return None
        with open(f, encoding="utf-8", errors="strict") as fh:
            return extract(fh.read(), pattern)
    except (OSError, UnicodeDecodeError):
        return None


def render(text: str, fields, read_field, mask: bool = False) -> str | None:
    """Fills {name} from each field; None while any field can't be read yet, so no half login shows."""
    out = text
    for f in fields:
        value = read_field(f)
        if value is None:
            return None
        out = out.replace("{" + f.name + "}", MASK if mask else value)
    return out


def log_notice(lines: list[str], pattern: str, text: str) -> str | None:
    """The notice from the newest log line matching [pattern], with $1 filled in (Dashboard.modules)."""
    try:
        rx = re.compile(pattern)
    except re.error:
        return None
    for line in reversed(lines):
        m = rx.search(line)
        if m:
            return text.replace("$1", m.group(1) if m.groups() else "")
    return None
