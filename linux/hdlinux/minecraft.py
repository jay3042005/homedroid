"""The Minecraft (Paper) module's settings, versions and plugins (MinecraftCore.kt, MinecraftPaper.kt): files in the
module's folder inside Alpine (or its storage folder), changed the same way the app changes them."""
from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import urllib.request

EULA_URL = "https://aka.ms/MinecraftEULA"
FILL_BASE = "https://fill.papermc.io/v3"
DEFAULT_MEMORY_MB, MEMORY_MIN_MB, MEMORY_MAX_MB = 1024, 512, 2048
DEFAULT_PLAYERS, PLAYERS_MAX, MOTD_MAX = 5, 100, 59
LOW_RAM_PHONE_MB = 4096
PROFILE_LOW_RAM, PROFILE_BALANCED, PROFILE_CUSTOM = "low-ram", "balanced", "custom"
PERFORMANCE_PROFILES = (PROFILE_LOW_RAM, PROFILE_BALANCED, PROFILE_CUSTOM)
VIEW_MIN, VIEW_MAX, SIM_MIN, SIM_MAX = 2, 10, 2, 8
NET_UNSET, NET_MIN, NET_MAX, NET_DEFAULT = -1, 64, 1024, 256
GC_DEFAULT, GC_LOW = "default", "low-ram-g1gc"
GC_PROFILES = (GC_DEFAULT, GC_LOW)
DENSITY_MINIMAL, DENSITY_REDUCED, DENSITY_DEFAULT = "minimal", "reduced", "default"
DENSITIES = (DENSITY_MINIMAL, DENSITY_REDUCED, DENSITY_DEFAULT)
PACK_URL_MAX, PACK_PROMPT_MAX = 512, 120
PLUGIN_MAX_BYTES = 64 << 20
DEFAULT_JAVA, JAVA_MAJORS, MIN_VERSION = 25, (17, 21, 25), "1.17.1"

PROFILE_ERROR = "The performance profile must be low-ram, balanced or custom"
VIEW_ERROR = "View distance must be between 2 and 10"
SIM_ERROR = "Simulation distance must be between 2 and 8"
NET_ERROR = "Network compression must be -1 or between 64 and 1024"
GC_ERROR = "The GC profile must be default or low-ram-g1gc"
DENSITY_ERROR = "Entity density must be minimal, reduced or default"
PACK_URL_ERROR = "The resource pack link must start with http:// or https:// and be 512 characters or fewer"
PACK_SHA1_ERROR = "The resource pack SHA-1 must be 40 lowercase hex characters"
PACK_PROMPT_ERROR = "The resource pack prompt must be 120 characters or fewer"
PLUGIN_NAME_ERROR = "Plugin name must be a .jar file name"
PLUGIN_SIZE_ERROR = "Plugins must be 64 MB or smaller"
PLUGIN_CONTENT_ERROR = "That file isn't a plugin .jar"

_VERSION = re.compile(r"^[0-9]+\.[0-9]+(?:\.[0-9]+)?$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_DOWNLOAD = re.compile(r"^https://fill-data\.papermc\.io/v1/objects/[0-9a-f]{64}/[A-Za-z0-9._-]+\.jar$")
_SHA1 = re.compile(r"^[0-9a-f]{40}$")
_PLUGIN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.jar$")
_YAML = re.compile(r"^( *)([A-Za-z0-9_.-]+):(?:\s*(.*))?$")
DEFAULT_PROPERTIES = ["online-mode=true", "enable-rcon=false", f"max-players={DEFAULT_PLAYERS}", "view-distance=6", "simulation-distance=4"]
PRESETS = {
    PROFILE_LOW_RAM: {"viewDistance": 4, "simulationDistance": 3, "allowNether": False, "networkCompressionThreshold": 512,
                      "gcProfile": GC_LOW, "entityDensity": DENSITY_REDUCED},
    PROFILE_BALANCED: {"viewDistance": 6, "simulationDistance": 4, "allowNether": True, "networkCompressionThreshold": NET_DEFAULT,
                       "gcProfile": GC_DEFAULT, "entityDensity": DENSITY_DEFAULT},
}


def mc_dir(root: str, storage: str | None = None) -> str:
    return storage if storage and storage.strip() else os.path.join(root, "srv/minecraft")


def paper_dir(root: str) -> str:
    return os.path.join(root, "opt/homedroid-paper")


def _read(path: str) -> str | None:
    try:
        with open(path, encoding="utf-8", errors="replace") as f:
            return f.read()
    except OSError:
        return None


def _lines(path: str) -> list[str] | None:
    t = _read(path)
    return None if t is None else t.splitlines()


def _write_lines(path: str, lines: list[str]) -> None:
    with open(path, "w", encoding="utf-8") as f:
        f.write("".join(x + "\n" for x in lines))


def is_valid_version(v: str) -> bool:
    return bool(_VERSION.match(v.strip()))


def version_parts(v: str) -> list[int] | None:
    v = v.strip()
    return [int(x) for x in v.split(".")] if _VERSION.match(v) else None


def compare_versions(a: str, b: str) -> int:
    pa, pb = version_parts(a), version_parts(b)
    if pa is None or pb is None:
        raise ValueError(f"Invalid version: {a if pa is None else b}")
    n = max(len(pa), len(pb))
    pa, pb = pa + [0] * (n - len(pa)), pb + [0] * (n - len(pb))
    return (pa > pb) - (pa < pb)


def supported(v: str) -> bool:
    return is_valid_version(v) and compare_versions(v.strip(), MIN_VERSION) >= 0


def minecraft_version(stamp: str | None) -> str | None:
    raw = (stamp or "").strip()
    if not raw:
        return None
    mc = raw.split("-", 1)[0]
    return mc if is_valid_version(mc) else None


def java_package(min_java: int) -> tuple[int, str]:
    if 1 <= min_java <= 17:
        return 17, "openjdk17-jre-headless"
    if 18 <= min_java <= 21:
        return 21, "openjdk21-jre-headless"
    if 22 <= min_java <= 25:
        return 25, "openjdk25-jre-headless"
    raise ValueError(f"Unsupported Java version {min_java} required by Paper")


def parse_project_versions(text: str) -> list[str]:
    versions = json.loads(text).get("versions")
    if not isinstance(versions, dict):
        raise ValueError("Missing versions object in PaperMC response")
    seen = []
    for group in versions.values():
        for v in group if isinstance(group, list) else []:
            v = str(v).strip()
            if supported(v) and v not in seen:
                seen.append(v)
    import functools
    return sorted(seen, key=functools.cmp_to_key(lambda a, b: compare_versions(b, a)))


def parse_java_minimum(text: str) -> int:
    try:
        m = int(json.loads(text)["version"]["java"]["version"]["minimum"])
    except (KeyError, TypeError, ValueError):
        m = -1
    if m <= 0:
        raise ValueError("Missing Java requirement in PaperMC version metadata")
    return m


def parse_build(version: str, min_java: int, text: str) -> dict:
    v = version.strip()
    if not supported(v):
        raise ValueError(f"Unsupported Paper version: {version}")
    o = json.loads(text)
    build = o.get("id") if isinstance(o.get("id"), int) else -1
    if build <= 0:
        raise ValueError("Invalid PaperMC build id")
    d = ((o.get("downloads") or {}).get("server:default")) or None
    if not isinstance(d, dict):
        raise ValueError("Missing server download in PaperMC build")
    url = str(d.get("url") or "").strip()
    sha = str((d.get("checksums") or {}).get("sha256") or "").strip().lower()
    if not _SHA256.match(sha):
        raise ValueError("Invalid SHA-256 checksum from PaperMC")
    if not _DOWNLOAD.match(url):
        raise ValueError(f"Unexpected PaperMC download URL: {url}")
    if f"/objects/{sha}/" not in url:
        raise ValueError("PaperMC URL does not match its SHA-256 checksum")
    major, pkg = java_package(min_java)
    return {"mcVersion": v, "build": build, "stamp": f"{v}-{build}", "sha256": sha, "downloadUrl": url, "javaMajor": major, "javaPackage": pkg}


def install_script(b: dict) -> str:
    if not supported(b["mcVersion"]) or b["build"] <= 0 or b["stamp"] != f"{b['mcVersion']}-{b['build']}":
        raise ValueError("Invalid Paper build")
    if not _SHA256.match(b["sha256"]) or not _DOWNLOAD.match(b["downloadUrl"]) or b["javaMajor"] not in JAVA_MAJORS \
            or b["javaPackage"] != f"openjdk{b['javaMajor']}-jre-headless":
        raise ValueError("Invalid Paper build")
    return f"""set -eu
apk add --no-cache {b['javaPackage']} ca-certificates
dir=/opt/homedroid-paper
mkdir -p "$dir" /srv/minecraft
chmod u+w "$dir" 2>/dev/null || true
tmp=$(mktemp -d "$dir/.download.XXXXXX")
trap 'rm -rf "$tmp"' EXIT
wget -q -O "$tmp/paper.jar" '{b['downloadUrl']}'
printf '%s  %s\\n' '{b['sha256']}' "$tmp/paper.jar" | sha256sum -c -
mv "$tmp/paper.jar" "$dir/paper.jar"
printf '%s' '{b['stamp']}' > "$dir/.version.new"
printf '%s' '{b['javaMajor']}' > "$dir/.java.new"
rm -rf "$tmp"
trap - EXIT
mv "$dir/.java.new" "$dir/.java"
mv "$dir/.version.new" "$dir/.version"
"""


def _one_line(s: str) -> str:
    return re.sub(r"[\r\n]+", " ", s.strip())


def clean_pack(raw: str) -> str:
    if not raw:
        return raw
    if len(raw) > PACK_URL_MAX or not raw.startswith(("http://", "https://")) or any(c < " " or c in "\x7f\\" for c in raw):
        raise ValueError(PACK_URL_ERROR)
    return raw


def clean_sha1(raw: str) -> str:
    if not raw:
        return raw
    s = raw.strip().lower()
    if not _SHA1.match(s):
        raise ValueError(PACK_SHA1_ERROR)
    return s


def clean_prompt(raw: str) -> str:
    s = _one_line(raw)
    if len(s) > PACK_PROMPT_MAX:
        raise ValueError(PACK_PROMPT_ERROR)
    return s


def parse_patch(body: dict) -> dict:
    """The server dialog's body, checked; keys it didn't send stay out."""
    out = {}

    def boolean(k):
        if body.get(k) is not None:
            if not isinstance(body[k], bool):
                raise ValueError(f"{k} must be true or false")
            out[k] = body[k]

    def whole(k, ok=None, message=None):
        v = body.get(k)
        if v is None:
            return
        if isinstance(v, bool) or not isinstance(v, (int, float)) or (isinstance(v, float) and not v.is_integer()):
            raise ValueError(f"{k} must be a whole number")
        v = int(v)
        if ok and not ok(v):
            raise ValueError(message)
        out[k] = v

    def choice(k, allowed, message):
        if body.get(k) is not None:
            if body[k] not in allowed:
                raise ValueError(message)
            out[k] = body[k]

    def clearable(k, message, clean):
        if k in body:
            if body[k] is None:
                out[k] = ""
            elif not isinstance(body[k], str):
                raise ValueError(message)
            else:
                out[k] = clean(body[k])
    boolean("acceptEula")
    whole("memoryMb")
    whole("players")
    boolean("onlineMode")
    if "motd" in body:
        if body["motd"] is None:
            out["motd"] = ""
        elif not isinstance(body["motd"], str):
            raise ValueError("Server name must be text")
        else:
            out["motd"] = body["motd"]
    choice("performanceProfile", PERFORMANCE_PROFILES, PROFILE_ERROR)
    whole("viewDistance", lambda v: VIEW_MIN <= v <= VIEW_MAX, VIEW_ERROR)
    whole("simulationDistance", lambda v: SIM_MIN <= v <= SIM_MAX, SIM_ERROR)
    boolean("allowNether")
    whole("networkCompressionThreshold", lambda v: v == NET_UNSET or NET_MIN <= v <= NET_MAX, NET_ERROR)
    choice("gcProfile", GC_PROFILES, GC_ERROR)
    choice("entityDensity", DENSITIES, DENSITY_ERROR)
    clearable("resourcePack", PACK_URL_ERROR, clean_pack)
    clearable("resourcePackSha1", PACK_SHA1_ERROR, clean_sha1)
    boolean("requireResourcePack")
    clearable("resourcePackPrompt", PACK_PROMPT_ERROR, clean_prompt)
    return out


SETTINGS_KEYS = ("memoryMb", "players", "onlineMode", "motd", "performanceProfile", "viewDistance", "simulationDistance", "allowNether",
                 "networkCompressionThreshold", "gcProfile", "entityDensity", "resourcePack", "resourcePackSha1", "requireResourcePack",
                 "resourcePackPrompt")


def _key(line: str) -> str | None:
    t = line.strip()
    if not t or t.startswith("#"):
        return None
    i = t.find("=")
    return t[:i].strip() if i > 0 else None


def read_properties(path: str) -> dict:
    out = {}
    for line in _lines(path) or []:
        k = _key(line)
        if k:
            t = line.strip()
            out[k] = t[t.index("=") + 1:]
    return out


def write_properties(path: str, changes: dict) -> None:
    """Changes keys where they are, appends missing ones, None removes the line; comments and other keys stay."""
    written = {k: False for k in changes}
    out = []
    for line in (_lines(path) if os.path.isfile(path) else DEFAULT_PROPERTIES):
        k = _key(line)
        if k is not None and k in changes:
            if changes[k] is None or written[k]:
                continue
            written[k] = True
            out.append(f"{k}={changes[k]}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in changes.items() if v is not None and not written[k]]
    _write_lines(path, out)


def setting(path: str, key: str) -> str | None:
    for line in _lines(path) or []:
        t = line.rstrip("\r").strip()
        if _key(t) == key:
            return t[t.index("=") + 1:].strip()
    return None


def write_settings(path: str, settings: dict) -> None:
    written = {k: False for k in settings}
    out = []
    for line in _lines(path) or []:
        k = _key(line)
        if k is not None and k in settings:
            if written[k]:
                continue
            written[k] = True
            out.append(f"{k}={settings[k]}")
        else:
            out.append(line)
    out += [f"{k}={v}" for k, v in settings.items() if not written[k]]
    _write_lines(path, out)


def match_profile(view, sim, nether, net, gc, density) -> str:
    for name in (PROFILE_LOW_RAM, PROFILE_BALANCED):
        p = PRESETS[name]
        if (p["viewDistance"], p["simulationDistance"], p["allowNether"], p["networkCompressionThreshold"], p["gcProfile"],
                p["entityDensity"]) == (view, sim, nether, net, gc, density):
            return name
    return PROFILE_CUSTOM


def _int(v, default):
    try:
        return int(v)
    except (TypeError, ValueError):
        return default


def _java_major(path: str, stamp: str | None) -> int:
    rec = _int((_read(path) or "").strip(), None)
    if rec in JAVA_MAJORS:
        return rec
    mc = minecraft_version(stamp)
    if not mc:
        return DEFAULT_JAVA
    return 17 if compare_versions(mc, "1.20.5") < 0 else 21 if compare_versions(mc, "26.0") < 0 else 25


def has_world(d: str) -> bool:
    return any(os.path.isdir(os.path.join(d, w)) for w in ("world", "world_nether", "world_the_end")) or os.path.isfile(os.path.join(d, "level.dat"))


def eula_accepted(d: str) -> bool:
    return any(x.rstrip("\r") == "eula=true" for x in (_lines(os.path.join(d, "eula.txt")) or []))


def read_memory(path: str) -> int:
    for line in _lines(path) or []:
        m = re.match(r"^xmx-mb=(\d{1,7})$", line.rstrip("\r"))
        if m:
            return max(MEMORY_MIN_MB, min(MEMORY_MAX_MB, int(m.group(1))))
    return DEFAULT_MEMORY_MB


def state(root: str, storage: str | None = None) -> dict:
    d = mc_dir(root, storage)
    props = read_properties(os.path.join(d, "server.properties"))
    settings = os.path.join(d, "homedroid.txt")
    version = ((_read(os.path.join(paper_dir(root), ".version")) or "").strip()) or None
    view = max(VIEW_MIN, min(VIEW_MAX, _int(props.get("view-distance"), 6)))
    sim = max(SIM_MIN, min(SIM_MAX, _int(props.get("simulation-distance"), 4)))
    nether = props.get("allow-nether", "true").lower() == "true"
    net = _int(props.get("network-compression-threshold"), None)
    if net is None or not (net == NET_UNSET or NET_MIN <= net <= NET_MAX):
        net = NET_DEFAULT
    gc = setting(settings, "gc-profile")
    gc = gc if gc in GC_PROFILES else GC_DEFAULT
    density = setting(settings, "entity-density")
    density = density if density in DENSITIES else DENSITY_DEFAULT
    profile = setting(settings, "performance-profile")
    if profile not in PERFORMANCE_PROFILES:
        profile = match_profile(view, sim, nether, net, gc, density)
    return {"eula": eula_accepted(d), "version": version, "javaMajor": _java_major(os.path.join(paper_dir(root), ".java"), version),
            "hasWorld": has_world(d), "memoryMb": read_memory(settings),
            "players": max(1, min(PLAYERS_MAX, _int(props.get("max-players"), DEFAULT_PLAYERS))),
            "onlineMode": props.get("online-mode", "true").lower() == "true", "motd": props.get("motd") or None,
            "performanceProfile": profile, "viewDistance": view, "simulationDistance": sim, "allowNether": nether,
            "networkCompressionThreshold": net, "gcProfile": gc, "entityDensity": density,
            "resourcePack": props.get("resource-pack") or None, "resourcePackSha1": props.get("resource-pack-sha1") or None,
            "requireResourcePack": props.get("require-resource-pack", "false").lower() == "true",
            "resourcePackPrompt": props.get("resource-pack-prompt") or None, "memoryMin": MEMORY_MIN_MB, "memoryMax": MEMORY_MAX_MB}


def apply(root: str, storage: str | None, p: dict) -> dict:
    """Applies a parsed patch; every field is checked before anything is written."""
    if "memoryMb" in p and not MEMORY_MIN_MB <= p["memoryMb"] <= MEMORY_MAX_MB:
        raise ValueError(f"Memory must be between {MEMORY_MIN_MB} and {MEMORY_MAX_MB} MB")
    if "players" in p and not 1 <= p["players"] <= PLAYERS_MAX:
        raise ValueError(f"Players must be between 1 and {PLAYERS_MAX}")
    if "motd" in p and len(_one_line(p["motd"])) > MOTD_MAX:
        raise ValueError(f"The server name must be {MOTD_MAX} characters or fewer")
    profile = p.get("performanceProfile")
    preset = PRESETS.get(profile, {}) if profile and profile != PROFILE_CUSTOM else {}
    val = lambda k: p[k] if k in p else preset.get(k)
    d = mc_dir(root, storage)
    os.makedirs(d, exist_ok=True)
    if p.get("acceptEula") is True:
        with open(os.path.join(d, "eula.txt"), "w") as f:
            f.write(f"# {EULA_URL}\neula=true\n")
    settings = {}
    if "memoryMb" in p:
        settings["xmx-mb"] = str(p["memoryMb"])
    if val("gcProfile"):
        settings["gc-profile"] = val("gcProfile")
    if val("entityDensity"):
        settings["entity-density"] = val("entityDensity")
    if profile:
        settings["performance-profile"] = profile
    if settings:
        write_settings(os.path.join(d, "homedroid.txt"), settings)
    changes = {}
    if "players" in p:
        changes["max-players"] = str(p["players"])
    if "onlineMode" in p:
        changes["online-mode"] = str(p["onlineMode"]).lower()
    if "motd" in p:
        changes["motd"] = _one_line(p["motd"]) or None
    for key, prop in (("viewDistance", "view-distance"), ("simulationDistance", "simulation-distance"),
                      ("networkCompressionThreshold", "network-compression-threshold")):
        if val(key) is not None:
            changes[prop] = str(val(key))
    if val("allowNether") is not None:
        changes["allow-nether"] = str(val("allowNether")).lower()
    if "requireResourcePack" in p:
        changes["require-resource-pack"] = str(p["requireResourcePack"]).lower()
    if "resourcePack" in p:
        changes["resource-pack"] = p["resourcePack"] or None
        if not p["resourcePack"]:  # its checksum and prompt go with it
            changes["resource-pack-sha1"] = None
            changes["resource-pack-prompt"] = None
    if "resourcePackSha1" in p:
        changes["resource-pack-sha1"] = p["resourcePackSha1"] or None
    if "resourcePackPrompt" in p:
        changes["resource-pack-prompt"] = p["resourcePackPrompt"] or None
    if changes:
        write_properties(os.path.join(d, "server.properties"), changes)
    if val("entityDensity"):
        write_entity_density(d, val("entityDensity"))
    if not profile and any(k in p for k in ("viewDistance", "simulationDistance", "allowNether", "networkCompressionThreshold",
                                            "gcProfile", "entityDensity")):
        s = state(root, storage)
        write_settings(os.path.join(d, "homedroid.txt"), {"performance-profile": match_profile(
            s["viewDistance"], s["simulationDistance"], s["allowNether"], s["networkCompressionThreshold"], s["gcProfile"], s["entityDensity"])})
    return state(root, storage)


def estimate_load(s: dict, low_ram: bool) -> dict:
    v, sim = s["viewDistance"], s["simulationDistance"]
    score = (0 if v <= 3 else 1 if v <= 5 else 2 if v <= 7 else 3) + (0 if sim <= 3 else 1 if sim <= 5 else 2)
    score += {DENSITY_MINIMAL: 0, DENSITY_REDUCED: 1}.get(s["entityDensity"], 2) + (1 if s["allowNether"] else 0)
    score += 0 if s["players"] <= 5 else 1 if s["players"] <= 12 else 2
    score += 1 if s["networkCompressionThreshold"] == NET_UNSET else 0
    tips = []
    if low_ram:
        if s["memoryMb"] > 1280:
            tips.append("memory")
        if s["allowNether"]:
            tips.append("nether")
        if v > 5:
            tips.append("viewDistance")
    return {"estimatedMb": s["memoryMb"] + 256, "cpuTier": "high" if score >= 7 else "medium" if score >= 4 else "low", "tips": tips}


# ---- plugins ----

def plugins_dir(root: str, storage: str | None) -> str:
    return os.path.join(mc_dir(root, storage), "plugins")


def _inside(base: str, path: str) -> bool:
    b, p = os.path.realpath(base), os.path.realpath(path)
    return p == b or p.startswith(b + os.sep)


def list_plugins(root: str, storage: str | None = None) -> list[dict]:
    d = plugins_dir(root, storage)
    out = []
    for n in os.listdir(d) if os.path.isdir(d) else []:
        f = os.path.join(d, n)
        if not os.path.isfile(f):
            continue
        enabled = not n.endswith(".disabled")
        jar = n if enabled else n[:-len(".disabled")]
        if _PLUGIN.match(jar):
            out.append({"name": jar, "enabled": enabled, "sizeBytes": os.path.getsize(f)})
    return sorted(out, key=lambda x: x["name"].lower())


def check_plugin_name(name: str) -> str:
    n = (name or "").strip()
    if not n or "/" in n or "\\" in n or ".." in n or not _PLUGIN.match(n):
        raise ValueError(PLUGIN_NAME_ERROR)
    return n


def toggle_plugin(root: str, storage: str | None, name: str, enabled: bool) -> dict:
    d = plugins_dir(root, storage)
    jar = name.strip().removesuffix(".disabled")
    if not _PLUGIN.match(jar):
        raise ValueError(PLUGIN_NAME_ERROR)
    src = os.path.join(d, f"{jar}.disabled" if enabled else jar)
    dst = os.path.join(d, jar if enabled else f"{jar}.disabled")
    if not _inside(d, src) or not _inside(d, dst):
        raise ValueError(PLUGIN_NAME_ERROR)
    if os.path.isfile(dst):
        return {"name": jar, "enabled": enabled, "sizeBytes": os.path.getsize(dst)}
    if not os.path.isfile(src):
        raise ValueError(f"Plugin not found: {jar}")
    os.rename(src, dst)
    return {"name": jar, "enabled": enabled, "sizeBytes": os.path.getsize(dst)}


def save_plugin(root: str, storage: str | None, filename: str, stream, length: int) -> dict:
    name = check_plugin_name(filename)
    if length > PLUGIN_MAX_BYTES:
        raise ValueError(PLUGIN_SIZE_ERROR)
    d = plugins_dir(root, storage)
    os.makedirs(d, exist_ok=True)
    target = os.path.join(d, name)
    if not _inside(d, target):
        raise ValueError(PLUGIN_NAME_ERROR)
    fd, tmp = tempfile.mkstemp(prefix="homedroid-plugin-", suffix=".part", dir=d)
    try:
        with os.fdopen(fd, "wb") as out:
            left = length
            head = stream.read(min(4, left)) if left > 0 else b""
            left -= len(head)
            if head != b"PK\x03\x04":  # every jar is a ZIP
                raise ValueError(PLUGIN_CONTENT_ERROR)
            out.write(head)
            written = len(head)
            while left > 0:
                chunk = stream.read(min(1 << 16, left))
                if not chunk:
                    raise OSError("Upload interrupted")
                left -= len(chunk)
                written += len(chunk)
                if written > PLUGIN_MAX_BYTES:
                    raise ValueError(PLUGIN_SIZE_ERROR)
                out.write(chunk)
        try:
            os.remove(target + ".disabled")  # a replaced plugin comes back enabled
        except OSError:
            pass
        os.replace(tmp, target)
        return {"name": name, "enabled": True, "sizeBytes": os.path.getsize(target)}
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def delete_plugin(root: str, storage: str | None, name: str) -> dict:
    jar = check_plugin_name(name.strip().removesuffix(".disabled"))
    d = plugins_dir(root, storage)
    on, off = os.path.join(d, jar), os.path.join(d, jar + ".disabled")
    if not _inside(d, on) or not _inside(d, off):
        raise ValueError(PLUGIN_NAME_ERROR)
    removed = None
    for f, enabled in ((on, True), (off, False)):
        if os.path.isfile(f):
            size = os.path.getsize(f)
            os.remove(f)
            removed = removed or {"name": jar, "enabled": enabled, "sizeBytes": size}
    if not removed:
        raise ValueError(f"Plugin not found: {jar}")
    return removed


# ---- entity density in bukkit.yml and spigot.yml ----

def _yaml(line: str):
    m = _YAML.match(line)
    return (len(m.group(1)), m.group(2), (m.group(3) or "").strip()) if m else None


def _header(lines, start, end, indent, key):
    for i in range(start, end):
        y = _yaml(lines[i])
        if y and y[0] == indent and y[1] == key:
            return i
    return -1


def _section_end(lines, header):
    indent = (_yaml(lines[header]) or (0,))[0]
    end = header + 1
    for i in range(header + 1, len(lines)):
        t = lines[i].strip()
        if not t or t.startswith("#"):
            end = i + 1
            continue
        y = _yaml(lines[i])
        if y and y[0] <= indent:
            break
        end = i + 1
    return end


def write_yaml_section(path: str, keys: list[str], values: dict) -> None:
    lines = _lines(path) or []
    start, end = 0, len(lines)
    for level, k in enumerate(keys):
        h = _header(lines, start, end, level * 2, k)
        if h >= 0:
            start, end = h + 1, _section_end(lines, h)
        else:
            lines.insert(end, "  " * level + k + ":")
            start, end = end + 1, end + 1
    for k, v in values.items():
        line = "  " * len(keys) + f"{k}: {v}"
        at = _header(lines, start, end, len(keys) * 2, k)
        if at >= 0:
            lines[at] = line
        else:
            lines.insert(end, line)
            end += 1
    _write_lines(path, lines)


def write_entity_density(d: str, density: str) -> None:
    limits, activation, spawn = {DENSITY_MINIMAL: ((20, 4, 4), (16, 16, 8), 3), DENSITY_REDUCED: ((45, 8, 8), (24, 24, 12), 4)}.get(
        density, ((70, 10, 15), (32, 32, 16), 4))
    write_yaml_section(os.path.join(d, "bukkit.yml"), ["spawn-limits"], dict(zip(("monsters", "animals", "ambient"), limits)))
    write_yaml_section(os.path.join(d, "spigot.yml"), ["world-settings", "default", "entity-activation-range"],
                       dict(zip(("animals", "monsters", "misc"), activation)))
    write_yaml_section(os.path.join(d, "spigot.yml"), ["world-settings", "default"], {"mob-spawn-range": spawn})


# ---- PaperMC ----

class Paper:
    def __init__(self, opener=urllib.request.urlopen):
        self.opener = opener
        self.lock = threading.Lock()
        self.cached: tuple[float, list[str]] | None = None

    def fetch(self, url: str) -> str:
        class NoRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, *a, **k):
                return None
        opener = urllib.request.build_opener(NoRedirect)
        req = urllib.request.Request(url, headers={"User-Agent": "Homedroid", "Accept": "application/json"})
        try:
            with opener.open(req, timeout=10) as r:
                return r.read(4 << 20).decode()
        except urllib.error.HTTPError as e:
            raise OSError(f"PaperMC Fill API returned HTTP {e.code}")

    def versions(self, force: bool = False) -> list[str]:
        with self.lock:
            if not force and self.cached and time.time() - self.cached[0] < 600:
                return self.cached[1]
        parsed = parse_project_versions(self.fetch(f"{FILL_BASE}/projects/paper"))
        if not parsed:
            raise OSError("PaperMC Fill API returned no supported Paper versions")
        with self.lock:
            self.cached = (time.time(), parsed)
        return parsed

    def latest(self, version: str) -> dict:
        v = version.strip()
        if not supported(v):
            raise ValueError(f"Unsupported Paper version: {version}")
        min_java = parse_java_minimum(self.fetch(f"{FILL_BASE}/projects/paper/versions/{v}"))
        return parse_build(v, min_java, self.fetch(f"{FILL_BASE}/projects/paper/versions/{v}/builds/latest"))


import urllib.error  # noqa: E402  (used by Paper.fetch)
