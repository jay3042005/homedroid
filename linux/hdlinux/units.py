"""systemd units for module processes. Pure: builds text, never touches the system.

This is the Linux counterpart of Services.kt + Alpine.daemonCommand: where the app starts each
process under proot with -b binds, a unit here uses RootDirectory= and BindPaths= for Alpine
processes, and podman for processes in a container image.
"""

import json
import os
import re
from dataclasses import dataclass

from .catalog import App, Service
from .layout import Layout

UNIT_PREFIX = "homedroid-mod-"
HOMEDROIDD = "/usr/bin/homedroidd"
SLICE = "homedroid.slice"

# Alpine.BASE_ENV in the app.
BASE_ENV = {
    "HOME": "/root",
    "USER": "root",
    "LANG": "C.UTF-8",
    "TERM": "xterm-256color",
    "TMPDIR": "/tmp",
    "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin",
}

_NAME = re.compile(r"[A-Za-z0-9._-]{1,80}")
_ENV_KEY = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def unit_name(service: str) -> str:
    if not _NAME.fullmatch(service):
        raise ValueError(f"bad service name {service!r}")
    return f"{UNIT_PREFIX}{service}.service"


def container_name(service: str) -> str:
    return f"homedroid-{service}"


def systemd_quote(arg: str) -> str:
    """One ExecStart= argument: double-quoted, with systemd's C escapes and its % and $ expansion disabled."""
    out = []
    for ch in arg:
        if ch == "\\":
            out.append("\\\\")
        elif ch == '"':
            out.append('\\"')
        elif ch == "\n":
            out.append("\\n")
        elif ch == "\t":
            out.append("\\t")
        elif ch == "%":
            out.append("%%")
        elif ch == "$":
            out.append("$$")
        elif ord(ch) < 0x20:
            out.append(f"\\x{ord(ch):02x}")
        else:
            out.append(ch)
    return '"' + "".join(out) + '"'


def _plain(text: str) -> str:
    """Text for Description= and the like: one line, specifiers escaped."""
    return text.replace("\n", " ").replace("%", "%%")


def env_file_systemd(env: dict[str, str]) -> str:
    """An EnvironmentFile= for systemd. Values are double-quoted, so newlines survive."""
    lines = []
    for k, v in env.items():
        if not _ENV_KEY.fullmatch(k):
            raise ValueError(f"bad environment variable name {k!r}")
        escaped = v.replace("\\", "\\\\").replace('"', '\\"').replace("`", "\\`").replace("$", "\\$")
        lines.append(f'{k}="{escaped}"')
    return "\n".join(lines) + "\n"


def env_file_podman(env: dict[str, str]) -> str:
    """podman's --env-file: KEY=VALUE taken literally, one per line, so a value can't hold a newline."""
    lines = []
    for k, v in env.items():
        if not _ENV_KEY.fullmatch(k):
            raise ValueError(f"bad environment variable name {k!r}")
        if "\n" in v:
            raise ValueError(f"{k} holds a newline, which podman's env file can't carry")
        lines.append(f"{k}={v}")
    return "\n".join(lines) + "\n"


@dataclass
class UnitSpec:
    """One module process: its service name, unit text, environment file and the host folders it binds."""
    service: str
    app_id: str
    unit: str
    env_file: str
    env_text: str
    binds: list[tuple[str, str]]
    image: str | None = None

    @property
    def name(self) -> str:
        return unit_name(self.service)


def resolve_binds(app: App, binds: list[tuple[str, str]], layout: Layout, storage_dir: str | None) -> list[tuple[str, str]]:
    """apps.json bind sources to host folders, as Services.serviceSpec does."""
    out = []
    data = layout.app_data(app.id)
    for host, guest in binds:
        if host == "@storage":
            path = storage_dir or os.path.join(data, "storage")
        elif host == "@helpers":
            path = layout.helpers
        elif host.startswith("@data/"):
            rel = host[len("@data/"):]
            if ".." in rel.split("/"):
                raise ValueError(f"bad data folder {host!r}")
            path = os.path.join(data, rel)
        else:
            path = host
        out.append((path, guest))
    return out


def _unit_head(app: App, service: str) -> list[str]:
    return [
        "# Written by homedroidd from apps.json on every start; edits are overwritten.",
        "[Unit]",
        f"Description=Homedroid module {_plain(app.name)} ({service})",
        "PartOf=homedroid.service",
        "After=homedroid.service network-online.target",
        "Wants=network-online.target",
        # The supervisor in the app retries forever with a growing delay; so does this.
        "StartLimitIntervalSec=0",
        "",
        "[Service]",
        f"Slice={SLICE}",
    ]


def _wait(service: str) -> str:
    # "+": outside the chroot and with full rights; waits for the modules this one starts after (startorder.py).
    return f"ExecStartPre=+{HOMEDROIDD} --wait-for {service}"


_RESTART = [
    "Restart=on-failure",
    "RestartSec=3s",
    "RestartSteps=8",
    "RestartMaxDelaySec=5min",
]


def alpine_unit(app: App, service: str, argv: list[str], env_file: str, binds: list[tuple[str, str]],
                layout: Layout, workdir: str = "/root") -> str:
    """A process in the shared Alpine rootfs: a real chroot through systemd, with the binds proot would make."""
    if not argv:
        raise ValueError(f"{service} has nothing to run")
    if not argv[0].startswith("/"):
        argv = ["/usr/bin/env", *argv]
    lines = _unit_head(app, service) + [
        "Type=exec",
        f"RootDirectory={layout.alpine}",
        "MountAPIVFS=yes",
        f"EnvironmentFile={env_file}",
        f"WorkingDirectory={workdir}",
    ]
    for host, guest in binds:
        lines.append(f"BindPaths={host}:{guest}")
    lines.append(_wait(service))
    lines.append("ExecStart=" + " ".join(systemd_quote(a) for a in argv))
    lines += _RESTART
    return "\n".join(lines) + "\n"


def podman_unit(app: App, service: str, image: str, run: list[str] | None, args: list[str], env_file: str,
                binds: list[tuple[str, str]]) -> str:
    """A process in its container image, through podman on the host network (as the app shares the phone's)."""
    name = container_name(service)
    # --cgroups=split keeps the container inside this unit's cgroup (as quadlet does), so stopping the unit
    # and any limit on it reach the container too.
    cmd = ["/usr/bin/podman", "run", "--rm", "--replace", "--name", name, "--pull=never", "--cgroups=split",
           "--network=host", "--log-driver=passthrough", "--env-file", env_file]
    for host, guest in binds:
        cmd += ["--volume", f"{host}:{guest}"]
    if run is not None:
        # apps.json "run" replaces the image's entrypoint and command; "args" are appended.
        full = run + args
        cmd += ["--entrypoint", json.dumps(full[:1]), image, *full[1:]]
    else:
        # Without "run", the image's own command runs with "args" after it. podman replaces the
        # image's CMD with args (Homedroid appends them); every catalog entry that has args also has run.
        cmd += [image, *args]
    lines = _unit_head(app, service) + [
        "Type=exec",
        "KillMode=mixed",
        _wait(service),
        "ExecStart=" + " ".join(systemd_quote(a) for a in cmd),
        "ExecStop=" + " ".join(systemd_quote(a) for a in ["/usr/bin/podman", "stop", "--ignore", "-t", "20", name]),
        "TimeoutStopSec=40s",
    ] + _RESTART
    return "\n".join(lines) + "\n"


def specs(app: App, layout: Layout, secret: str | None, storage_dir: str | None = None) -> list[UnitSpec]:
    """Every process of [app] as a unit. [secret] is the app's generated password, for {{secret}} in env values."""

    def fill(env: dict[str, str]) -> dict[str, str]:
        if any("{{secret}}" in v for v in env.values()):
            if not secret:
                raise ValueError(f"{app.id} needs its secret")
            return {k: v.replace("{{secret}}", secret) for k, v in env.items()}
        return dict(env)

    out = []
    if not app.services:
        binds = [(storage_dir, app.storage_path)] if storage_dir and app.storage_path else []
        env = {**BASE_ENV, **fill(app.env)}
        env_file = os.path.join(layout.envdir, f"{app.id}.env")
        out.append(UnitSpec(app.id, app.id, alpine_unit(app, app.id, app.run, env_file, binds, layout), env_file,
                            env_file_systemd(env), binds))
        return out
    for svc in app.services:
        service = f"{app.id}-{svc.name}"
        binds = resolve_binds(app, svc.binds, layout, storage_dir)
        env_file = os.path.join(layout.envdir, f"{service}.env")
        env = fill(svc.env)
        if svc.image:
            ref = app.images.get(svc.image)
            if not ref:
                raise ValueError(f"{service} names image {svc.image!r}, which {app.id} doesn't list")
            unit = podman_unit(app, service, ref, svc.run, svc.args, env_file, binds)
            out.append(UnitSpec(service, app.id, unit, env_file, env_file_podman(env), binds, ref))
        else:
            argv = (svc.run or []) + svc.args
            unit = alpine_unit(app, service, argv, env_file, binds, layout)
            out.append(UnitSpec(service, app.id, unit, env_file, env_file_systemd({**BASE_ENV, **env}), binds))
    return out
