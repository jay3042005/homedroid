"""The Alpine rootfs that module installs and Alpine-based module processes run in.

Same rootfs, same apk scripts as the app (Alpine.kt), but entered with a real chroot through systemd
(`systemd-run -p RootDirectory=`) instead of proot: Arch already runs as root on the phone.
"""

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import urllib.request

from .layout import Layout
from .units import BASE_ENV

# Keep in step with AlpineBranchCore.TARGET / TARGET_VERSION / MINIROOTFS_SHA256 in the app;
# tests/test_alpine.py fails when they drift.
BRANCH = "3.25"
VERSION = "3.25.0"
MINIROOTFS_SHA256 = {
    "aarch64": "d5b86450b26f7c28fd3a9384615e5b7054d1fb16addcabd8444478598dfb7672",
    "armv7": "0bfc1d72e51e9549422457c6af82d9372bf9eb843da3750a81b74af71b05cc8f",
    "x86_64": "2ca566adec81d9e0002c2a50366c3a139236bfc9b5763165fd02809613bab568",
}

MEDIA_STACK = "usr/local/lib/homedroid/media-stack"
FFMPEG_SHIM = "usr/local/lib/homedroid/ffmpeg"
AUDIOBOOKSHELF_BOOTSTRAP = "audiobookshelf-bootstrap.cjs"

# Jellyfin's catalog entry turns on V4L2 encoding, which the app maps to Android's MediaCodec.
# On Linux V4L2 is real, but only a video encoder will do: the C65's /dev/video0 is "mtk-jpeg-enc",
# a JPEG encoder, and its camera nodes are no encoder at all. Without a video encoder the shim swaps
# in software x264/x265 with a fast preset rather than let the transcode fail.
FFMPEG_SHIM_TEXT = """#!/bin/sh
# Written by homedroidd on every start; edits are overwritten.
ff=${HOMEDROID_FFMPEG:-/usr/lib/jellyfin-ffmpeg/ffmpeg}
[ -x "$ff" ] || ff=/usr/bin/ffmpeg
case " $* " in
*_v4l2m2m*) ;;
*) exec "$ff" "$@" ;;
esac
m2m=0
for d in "${HOMEDROID_V4L2:-/sys/class/video4linux}"/video*; do
	[ -e "$d/name" ] || continue
	n=$(tr 'A-Z' 'a-z' < "$d/name")
	case $n in
	*jpeg* | *jpg* | *cam* | *isp*) ;;
	*vcodec*enc* | *venc* | *h264*enc* | *hevc*enc* | *video*enc* | *vpu*enc* | *enc*) m2m=1 ;;
	esac
done
[ $m2m = 1 ] && exec "$ff" "$@"
# Jellyfin names no preset for a V4L2 encoder; software encoding on a phone needs the fastest one.
for arg do
	shift
	case $arg in
	h264_v4l2m2m) set -- "$@" libx264 -preset veryfast ;;
	hevc_v4l2m2m) set -- "$@" libx265 -preset veryfast ;;
	*) set -- "$@" "$arg" ;;
	esac
done
exec "$ff" "$@"
"""


def arch() -> str:
    m = os.uname().machine
    return {"arm64": "aarch64", "armv8l": "armv7", "armv7l": "armv7", "amd64": "x86_64"}.get(m, m)


def registry_arch() -> str:
    """The architecture name container registries and apps.json "arches" use."""
    return {"aarch64": "arm64", "x86_64": "amd64", "armv7": "arm"}.get(arch(), arch())


class Alpine:
    def __init__(self, layout: Layout):
        self.layout = layout
        self.root = layout.alpine

    @property
    def installed(self) -> bool:
        return os.path.exists(os.path.join(self.root, "etc/alpine-release"))

    def ensure(self, log) -> None:
        """Downloads and unpacks the pinned minirootfs if needed, then refreshes per-boot files."""
        if not self.installed:
            a = arch()
            want = MINIROOTFS_SHA256.get(a)
            if not want:
                raise RuntimeError(f"No pinned Alpine checksum for {a}")
            name = f"alpine-minirootfs-{VERSION}-{a}.tar.gz"
            url = f"https://dl-cdn.alpinelinux.org/alpine/v{BRANCH}/releases/{a}/{name}"
            os.makedirs(self.layout.state, exist_ok=True)
            log(f"Downloading Alpine {VERSION} ({a})…")
            with tempfile.TemporaryDirectory(dir=self.layout.state) as tmp:
                tgz = os.path.join(tmp, name)
                h = hashlib.sha256()
                with urllib.request.urlopen(url, timeout=60) as r, open(tgz, "wb") as out:
                    while chunk := r.read(1 << 16):
                        h.update(chunk)
                        out.write(chunk)
                if h.hexdigest() != want:
                    raise RuntimeError("Alpine download is corrupt (checksum mismatch)")
                log("Unpacking…")
                partial = os.path.join(tmp, "rootfs")
                os.makedirs(partial)
                subprocess.run(["tar", "-xzpf", tgz, "-C", partial, "--numeric-owner"], check=True)
                if os.path.lexists(self.root):
                    # rm(1), not shutil: never follow the rootfs's absolute symlinks out to the host.
                    subprocess.run(["rm", "-rf", "--one-file-system", self.root], check=True)
                os.rename(partial, self.root)
            log(f"Alpine {VERSION} installed")
        for d in ("cdrom", "floppy", "usb"):
            try:
                os.rmdir(os.path.join(self.root, "media", d))
            except OSError:
                pass
        self.refresh()

    def refresh(self) -> None:
        """Per-start files in the rootfs: DNS, hosts and Homedroid's helper scripts (Alpine.refresh in the app)."""
        if not self.installed:
            return
        etc = os.path.join(self.root, "etc")
        resolv = os.path.join(etc, "resolv.conf")
        if os.path.lexists(resolv):
            os.remove(resolv)
        try:
            with open("/etc/resolv.conf", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            text = ""
        if "nameserver" not in text or "127.0.0.53" in text and not _resolved_stub_reachable():
            text = "nameserver 1.1.1.1\nnameserver 9.9.9.9\n"
        custom = apps_dns(self.layout)
        if custom:  # Settings → DNS for apps
            text = "".join(f"nameserver {a}\n" for a in custom)
        with open(resolv, "w", encoding="utf-8") as f:
            f.write(text)
        hosts = os.path.join(etc, "hosts")
        if not os.path.exists(hosts) or os.path.getsize(hosts) == 0:
            with open(hosts, "w", encoding="utf-8") as f:
                f.write("127.0.0.1 localhost\n::1 localhost\n")
        self._install_file(self.layout.asset("media-stack.sh"), os.path.join(self.root, MEDIA_STACK), 0o755)
        shim = os.path.join(self.root, FFMPEG_SHIM)
        os.makedirs(os.path.dirname(shim), exist_ok=True)
        with open(shim, "w", encoding="utf-8") as f:
            f.write(FFMPEG_SHIM_TEXT)
        os.chmod(shim, 0o755)
        probe = os.path.join(os.path.dirname(shim), "ffprobe")
        if os.path.lexists(probe):
            os.remove(probe)
        os.symlink("/usr/lib/jellyfin-ffmpeg/ffprobe", probe)
        for name in ("apk", "wget"):
            src = self.layout.asset(os.path.join("shims", name))
            if os.path.exists(src):
                with open(src, encoding="utf-8") as f:
                    text = f.read().replace("\r\n", "\n")
                dst = os.path.join(self.root, "usr/local/lib/homedroid/shim", name)
                os.makedirs(os.path.dirname(dst), exist_ok=True)
                with open(dst, "w", encoding="utf-8") as f:
                    f.write(text)
                os.chmod(dst, 0o755)
        os.makedirs(self.layout.helpers, exist_ok=True)
        self._install_file(self.layout.asset(AUDIOBOOKSHELF_BOOTSTRAP),
                           os.path.join(self.layout.helpers, AUDIOBOOKSHELF_BOOTSTRAP), 0o755)

    @staticmethod
    def _install_file(src: str, dst: str, mode: int) -> None:
        if not os.path.exists(src):
            return
        os.makedirs(os.path.dirname(dst), exist_ok=True)
        tmp = dst + ".new"
        shutil.copyfile(src, tmp)
        os.chmod(tmp, mode)
        os.replace(tmp, dst)

    def command(self, script: str, env: dict[str, str] | None = None, binds: list[tuple[str, str]] | None = None,
                unit: str | None = None) -> list[str]:
        """argv that runs [script] with /bin/sh inside the rootfs, as root, on the host network. With [unit], the
        transient service has that name, so `systemctl stop` can end it."""
        argv = ["systemd-run", "--wait", "--pipe", "--quiet", "--collect", "--service-type=exec",
                *([f"--unit={unit}"] if unit else []),
                "-p", f"RootDirectory={self.root}", "-p", "MountAPIVFS=yes", "-p", "WorkingDirectory=/root",
                # Installs and updates run at the lowest priority, so the phone stays smooth meanwhile.
                "-p", "Slice=homedroid.slice", "-p", "CPUWeight=10", "-p", "IOWeight=10", "-p", "Nice=10"]
        for host, guest in binds or []:
            argv += ["-p", f"BindPaths={host}:{guest}"]
        base = dict(BASE_ENV)
        if (env or {}).get("HOMEDROID_JOB"):  # install and update jobs: the apk and wget shims report progress
            base["PATH"] = "/usr/local/lib/homedroid/shim:" + base["PATH"]
        for k, v in {**base, **(env or {})}.items():
            argv += [f"--setenv={k}={v}"]
        return argv + ["/bin/sh", "-c", script]

    def run(self, script: str, log, env: dict[str, str] | None = None, binds: list[tuple[str, str]] | None = None) -> int:
        """Runs [script] in Alpine and sends every output line to [log]; returns the exit status."""
        p = subprocess.Popen(self.command(script, env, binds), stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                             stderr=subprocess.STDOUT, text=True, errors="replace")
        assert p.stdout is not None
        for line in p.stdout:
            log(line.rstrip("\n"))
        return p.wait()


IPV4 = re.compile(r"\d{1,3}(\.\d{1,3}){3}")
IPV6 = re.compile(r"[0-9a-f:]{2,39}(\d{1,3}(\.\d{1,3}){3})?")


def dns_usable(address: str) -> bool:
    """DnsConfig.usable: a literal IPv4 or global IPv6 address that works without an interface scope."""
    a = address.strip().lower()
    if IPV4.fullmatch(a):
        p = [int(x) for x in a.split(".")]
        return all(x <= 255 for x in p) and p[0] != 0 and not (p[0] == 169 and p[1] == 254)
    if ":" not in a or "%" in a or not IPV6.fullmatch(a):
        return False
    return not a.startswith(("fe8", "fe9", "fea", "feb")) and a not in ("::", "::1")


def parse_dns(text: str) -> list[str] | None:
    """DnsConfig.parseCustom: up to three addresses split by commas, spaces or lines; None when one isn't usable."""
    items = [x.strip() for x in re.split(r"[,\s]+", text or "") if x.strip()]
    return items if len(items) <= 3 and all(dns_usable(x) for x in items) else None


def apps_dns(layout: Layout) -> list[str]:
    try:
        with open(layout.config, encoding="utf-8") as f:
            return parse_dns(str(json.load(f).get("appsDns") or "")) or []
    except (OSError, ValueError, AttributeError):
        return []


def _resolved_stub_reachable() -> bool:
    # The host network is shared, so systemd-resolved's stub answers inside the chroot as well.
    return os.path.exists("/run/systemd/resolve/stub-resolv.conf")
