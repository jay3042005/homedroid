"""The web terminal and the SSH page (Terminal.kt, SshAdmin.kt).

The browser opens a WebSocket on /api/terminal. Binary messages are keystrokes, text messages are JSON {cols, rows}
resizes; terminal output goes back as binary messages. On Linux the shell runs on a pty in homedroidd itself:
"Phone shell" is the login shell of the phone's own user (the first normal account, or "terminalUser" in the
config), and "Alpine" is /bin/sh inside the module rootfs through systemd-run. SSH itself is the system's sshd;
the page lists the keys in that user's ~/.ssh/authorized_keys and the logins sshd wrote to the journal.
"""
from __future__ import annotations

import base64
import fcntl
import hashlib
import json
import os
import pwd
import re
import select
import signal
import socket
import struct
import subprocess
import termios
import threading
import time

GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_MESSAGE = 1 << 20
MAX_TERMINALS = 4
KEY_TYPES = ("ssh-ed25519", "ssh-rsa", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")


# ---- WebSocket (just enough of RFC 6455) -----------------------------------------------------------------------

def accept_key(key: str) -> str:
    return base64.b64encode(hashlib.sha1((key + GUID).encode()).digest()).decode()


def valid_key(key: str | None) -> bool:
    try:
        return key is not None and len(base64.b64decode(key, validate=True)) == 16
    except ValueError:
        return False


class WebSocket:
    def __init__(self, rfile, wfile):
        self.rfile, self.wfile = rfile, wfile
        self.lock = threading.Lock()
        self.closed = False

    def _read(self, n: int) -> bytes:
        b = self.rfile.read(n)
        if len(b) != n:
            raise EOFError
        return b

    def receive(self) -> tuple[bool, bytes] | None:
        """(text, payload) of the next data message, or None once the browser closed the socket."""
        text, payload, started = False, b"", False
        while True:
            b0, b1 = self._read(2)
            fin, op = b0 & 0x80, b0 & 0x0F
            if b0 & 0x70 or not b1 & 0x80:
                raise EOFError("invalid client frame")
            n = b1 & 0x7F
            if n == 126:
                n = struct.unpack(">H", self._read(2))[0]
            elif n == 127:
                n = struct.unpack(">Q", self._read(8))[0]
            if n > MAX_MESSAGE or (op == 0 and len(payload) + n > MAX_MESSAGE):
                raise EOFError("message too large")
            if op >= 8 and (not fin or n > 125):
                raise EOFError("invalid control frame")
            mask = self._read(4)
            data = bytes(c ^ mask[i & 3] for i, c in enumerate(self._read(n))) if n else b""
            if op == 0x8:
                self.close()
                return None
            if op == 0x9:
                self._frame(0xA, data)
                continue
            if op == 0xA:
                continue
            if op in (1, 2):
                if started:
                    raise EOFError("unexpected data frame")
                started, text, payload = True, op == 1, data
            elif op == 0:
                if not started:
                    raise EOFError("unexpected continuation")
                payload += data
            else:
                raise EOFError("unsupported frame")
            if fin:
                return text, payload

    def send(self, data: bytes) -> None:
        self._frame(0x2, data)

    def close(self) -> None:
        try:
            self._frame(0x8, b"")
        except OSError:
            pass
        self.closed = True

    def _frame(self, op: int, data: bytes) -> None:
        with self.lock:
            if self.closed:
                return
            n = len(data)
            head = bytes([0x80 | op, n]) if n < 126 else bytes([0x80 | op, 126]) + struct.pack(">H", n) if n < 65536 \
                else bytes([0x80 | op, 127]) + struct.pack(">Q", n)
            self.wfile.write(head + data)
            self.wfile.flush()


# ---- whose shell -----------------------------------------------------------------------------------------------

def terminal_user(config) -> pwd.struct_passwd:
    """The phone's own user: "terminalUser" from the config, else the first account with uid 1000-59999 and a
    home under /home, else root."""
    name = config.get("terminalUser") if config else None
    if name:
        try:
            return pwd.getpwnam(name)
        except KeyError:
            pass
    users = sorted((p for p in pwd.getpwall() if 1000 <= p.pw_uid < 60000 and p.pw_dir.startswith("/home/")
                    and not p.pw_shell.endswith(("nologin", "false"))), key=lambda p: p.pw_uid)
    return users[0] if users else pwd.getpwuid(0)


def _winsize(fd: int, cols: int, rows: int) -> None:
    fcntl.ioctl(fd, termios.TIOCSWINSZ, struct.pack("HHHH", max(1, min(rows, 1000)), max(1, min(cols, 1000)), 0, 0))


def spawn(argv: list[str], env: dict, cwd: str, cols: int, rows: int, user: pwd.struct_passwd | None = None):
    """Starts [argv] on a new pty as [user]; returns (process, master fd). setsid -c makes the pty the controlling
    terminal, so job control and Ctrl-C work; subprocess's own child code never runs Python after the fork."""
    master, slave = os.openpty()
    _winsize(slave, cols, rows)
    kw = {}
    if user is not None and os.getuid() == 0 and user.pw_uid != 0:
        kw = {"user": user.pw_uid, "group": user.pw_gid, "extra_groups": os.getgrouplist(user.pw_name, user.pw_gid)}
    if not os.path.isdir(cwd):
        cwd = "/"
    try:
        p = subprocess.Popen(["setsid", "-c", *argv], stdin=slave, stdout=slave, stderr=slave, env=env, cwd=cwd,
                             close_fds=True, **kw)
    finally:
        os.close(slave)
    return p, master


def phone_shell(user: pwd.struct_passwd) -> tuple[list[str], dict, str]:
    shell = user.pw_shell or "/bin/sh"
    env = {"HOME": user.pw_dir, "USER": user.pw_name, "LOGNAME": user.pw_name, "SHELL": shell, "TERM": "xterm-256color",
           "LANG": os.environ.get("LANG", "C.UTF-8"), "PATH": "/usr/local/sbin:/usr/local/bin:/usr/bin"}
    return [shell, "-l"], env, user.pw_dir


def alpine_shell(root: str) -> tuple[list[str], dict, str]:
    argv = ["systemd-run", "--pty", "--quiet", "--collect", "--service-type=exec", "-p", f"RootDirectory={root}",
            "-p", "MountAPIVFS=yes", "-p", "WorkingDirectory=/root", "-p", "Slice=homedroid.slice",
            "--setenv=TERM=xterm-256color", "--setenv=HOME=/root", "--setenv=PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
            "/bin/sh", "-l"]
    return argv, {"PATH": "/usr/bin:/bin", "TERM": "xterm-256color"}, "/"


# ---- the SSH page and sessions ---------------------------------------------------------------------------------

def parse_key(line: str):
    """(type, blob, comment, line) for an authorized_keys line, or None."""
    t = line.strip()
    if not t or t.startswith("#"):
        return None
    parts = t.split()
    i = next((k for k, p in enumerate(parts) if p in KEY_TYPES), -1)
    if i < 0 or i + 1 >= len(parts):
        return None
    try:
        blob = base64.b64decode(parts[i + 1], validate=True)
    except ValueError:
        return None
    return parts[i], blob, " ".join(parts[i + 2:]), line


def fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


ACCEPTED = re.compile(r"Accepted (\S+) for (\S+) from (\S+) port \d+(?: \w+)?(?:: (\S+) (SHA256:\S+))?")
FAILED = re.compile(r"(?:Failed (\S+) for (?:invalid user )?(\S+)|Invalid user (\S+)) from (\S+)")


def journal_sessions(lines: list[str], keys: dict[str, str], since: float) -> list[dict]:
    """sshd's logins from `journalctl -o json` lines, oldest first; [keys] maps fingerprints to key names."""
    out = []
    for line in lines:
        try:
            e = json.loads(line)
        except ValueError:
            continue
        msg = e.get("MESSAGE")
        if not isinstance(msg, str):
            continue
        try:
            t = int(e.get("__REALTIME_TIMESTAMP", "0")) / 1e6
        except ValueError:
            continue
        if t < since:
            continue
        m = ACCEPTED.search(msg)
        if m:
            how, user, ip, _, fp = m.groups()
            out.append({"via": "ssh", "user": user, "ip": ip, "start": int(t), "key": keys.get(fp or "") or (fp if fp else how)})
            continue
        m = FAILED.search(msg)
        if m:
            how, user, invalid, ip = m.groups()
            out.append({"via": "ssh", "user": user or invalid, "ip": ip, "start": int(t),
                        "failed": "unknown user" if invalid else f"{how} refused"})
    return out


def read_history(path: str, limit: int = 200) -> list[dict]:
    """Newest first. bash writes "#<epoch>" lines before commands when HISTTIMEFORMAT is set."""
    try:
        with open(path, errors="replace") as fh:
            lines = fh.read().splitlines()[-limit * 2:]
    except OSError:
        return []
    out, t = [], None
    for line in lines:
        m = re.fullmatch(r"#(\d{9,11})", line)
        if m:
            t = int(m.group(1))
            continue
        if line.strip():
            out.append({"time": t, "command": line})
        t = None
    return out[::-1][:limit]


class Ssh:
    def __init__(self, layout, config, journal=None):
        self.layout, self.config = layout, config
        self.log_path = os.path.join(layout.state, "terminal-sessions.jsonl")
        self.cleared_path = os.path.join(layout.state, "ssh-sessions-cleared")
        self.journal = journal or self._journal
        self.lock = threading.Lock()

    def user(self):
        return terminal_user(self.config)

    def _keys_file(self) -> str:
        return os.path.join(self.user().pw_dir, ".ssh", "authorized_keys")

    def keys(self) -> list[tuple]:
        try:
            with open(self._keys_file()) as fh:
                return [k for k in map(parse_key, fh.read().splitlines()) if k]
        except OSError:
            return []

    @staticmethod
    def _journal() -> list[str]:
        try:
            return subprocess.run(["journalctl", "-o", "json", "-n", "400", "--no-pager", "_COMM=sshd", "+", "_COMM=sshd-session"],
                                  capture_output=True, text=True, timeout=10).stdout.splitlines()
        except (OSError, subprocess.SubprocessError):
            return []

    def record(self, entry: dict) -> None:
        with self.lock:
            try:
                with open(self.log_path, "a") as fh:
                    fh.write(json.dumps(entry) + "\n")
                with open(self.log_path) as fh:
                    lines = fh.readlines()
                if len(lines) > 300:
                    with open(self.log_path, "w") as fh:
                        fh.writelines(lines[-200:])
            except OSError:
                pass

    def sessions(self) -> list[dict]:
        try:
            since = os.path.getmtime(self.cleared_path)
        except OSError:
            since = 0
        names = {fingerprint(k[1]): k[2] or None for k in self.keys()}
        out = journal_sessions(self.journal(), names, since)
        try:
            with open(self.log_path) as fh:
                for line in fh:
                    try:
                        out.append(json.loads(line))
                    except ValueError:
                        pass
        except OSError:
            pass
        return sorted(out, key=lambda x: x.get("start", 0), reverse=True)[:200]

    def _write_keys(self, lines: list[str]) -> None:
        u = self.user()
        d = os.path.join(u.pw_dir, ".ssh")
        os.makedirs(d, mode=0o700, exist_ok=True)
        path = os.path.join(d, "authorized_keys")
        tmp = path + ".homedroid"
        with open(tmp, "w") as fh:
            fh.write("".join(x + "\n" for x in lines))
        os.chmod(tmp, 0o600)
        if os.getuid() == 0:
            os.chown(d, u.pw_uid, u.pw_gid)
            os.chown(tmp, u.pw_uid, u.pw_gid)
        os.replace(tmp, path)

    def handle(self, method: str, seg: list[str], body: dict, query: dict) -> tuple[int, object]:
        if method == "GET" and seg == ["keys"]:
            return 200, [{"type": k[0], "fingerprint": fingerprint(k[1]), "name": k[2]} for k in self.keys()]
        if method == "POST" and seg == ["keys"]:
            key = parse_key(str(body.get("key", "")).replace("\r", " ").replace("\n", " "))
            if not key:
                return 400, {"error": "That isn't an SSH public key (it starts with ssh-ed25519, ssh-rsa or ecdsa-sha2-…)"}
            name = re.sub(r"[\x00-\x1f]", "", str(body.get("name") or key[2])).strip()[:80]
            fp = fingerprint(key[1])
            with self.lock:
                current = self.keys()
                if any(fingerprint(k[1]) == fp for k in current):
                    return 409, {"error": "That key is already added"}
                try:
                    with open(self._keys_file()) as fh:
                        lines = fh.read().splitlines()
                except OSError:
                    lines = []
                lines.append(" ".join(x for x in (key[0], base64.b64encode(key[1]).decode(), name) if x))
                self._write_keys(lines)
            return 200, {"ok": True}
        if method == "DELETE" and seg == ["keys"]:
            fp = (query.get("fingerprint") or [""])[0]
            with self.lock:
                try:
                    with open(self._keys_file()) as fh:
                        lines = fh.read().splitlines()
                except OSError:
                    lines = []
                keep = [x for x in lines if not ((k := parse_key(x)) and fingerprint(k[1]) == fp)]
                if len(keep) == len(lines):
                    return 404, {"error": "No such key"}
                self._write_keys(keep)
            return 200, {"ok": True}
        if method == "GET" and seg == ["sessions"]:
            return 200, self.sessions()
        if method == "DELETE" and seg == ["sessions"]:
            with self.lock:
                for p in (self.log_path,):
                    try:
                        os.remove(p)
                    except OSError:
                        pass
                with open(self.cleared_path, "w"):
                    pass
            return 200, {"ok": True}
        if method == "GET" and seg == ["history"]:
            u = self.user()
            return 200, {"phone": read_history(os.path.join(u.pw_dir, ".bash_history")),
                         "alpine": [{"command": x["command"]} for x in read_history(os.path.join(self.layout.alpine, "root/.ash_history"))]}
        if method == "DELETE" and seg == ["history"]:
            for p in (os.path.join(self.user().pw_dir, ".bash_history"), os.path.join(self.layout.alpine, "root/.ash_history")):
                try:
                    with open(p, "w"):
                        pass
                except OSError:
                    pass
            return 200, {"ok": True}
        return 404, {"error": "no such endpoint"}


class Terminals:
    def __init__(self, layout, config, ssh: Ssh):
        self.layout, self.config, self.ssh = layout, config, ssh
        self.open = 0
        self.lock = threading.Lock()

    def command(self, alpine: bool):
        if alpine:
            return alpine_shell(self.layout.alpine) + (None,)
        u = terminal_user(self.config)
        return phone_shell(u) + (u,)

    def run(self, ws: WebSocket, cols: int, rows: int, alpine: bool, ip: str) -> None:
        with self.lock:
            if self.open >= MAX_TERMINALS:
                ws.send(f"Already {MAX_TERMINALS} terminals open. Close one and connect again.\r\n".encode())
                ws.close()
                return
            self.open += 1
        start = int(time.time())
        argv, env, cwd, user = self.command(alpine)
        if alpine and not os.path.exists(os.path.join(self.layout.alpine, "bin/sh")):
            ws.send(b"Alpine Linux isn't set up yet: install a module first.\r\n")
            ws.close()
            with self.lock:
                self.open -= 1
            return
        try:
            proc, master = spawn(argv, env, cwd, cols, rows, user)
        except OSError as e:
            ws.send(f"The shell couldn't start: {e}\r\n".encode())
            ws.close()
            with self.lock:
                self.open -= 1
            return
        pid = proc.pid
        done = threading.Event()

        def pump():
            try:
                while True:
                    r, _, _ = select.select([master], [], [], 1)
                    if r:
                        data = os.read(master, 16384)
                        if not data:
                            break
                        ws.send(data)
                    elif done.is_set():
                        break
            except OSError:
                pass
            done.set()
            ws.close()

        out = threading.Thread(target=pump, name="terminal-out", daemon=True)
        out.start()
        try:
            while not done.is_set():
                msg = ws.receive()
                if msg is None:
                    break
                text, data = msg
                if text:
                    try:
                        o = json.loads(data)
                        _winsize(master, int(o.get("cols", cols)), int(o.get("rows", rows)))
                        os.killpg(pid, signal.SIGWINCH)
                    except (ValueError, TypeError, OSError):
                        pass
                else:
                    os.write(master, data)
        except (EOFError, OSError):
            pass
        done.set()
        try:
            os.killpg(pid, signal.SIGHUP)
        except OSError:
            pass
        out.join(3)
        try:
            os.close(master)
        except OSError:
            pass
        try:
            proc.wait(3)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait()
        with self.lock:
            self.open -= 1
        self.ssh.record({"via": "web", "user": "alpine" if alpine else (user.pw_name if user else "root"), "ip": ip,
                         "start": start, "end": int(time.time()), "shells": 1})
