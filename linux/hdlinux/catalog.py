"""apps.json, read the same way as Apps.parse in the Android app (app/src/main/java/dev/homedroid/Apps.kt)."""

import json
from dataclasses import dataclass, field


@dataclass
class Service:
    name: str
    image: str | None
    run: list[str] | None
    args: list[str]
    env: dict[str, str]
    binds: list[tuple[str, str]]
    sysvipc: bool = False


@dataclass
class NoticeField:
    """A value read from a file into `{name}` of a notice (a generated login, never logged)."""
    name: str
    file: str
    pattern: str | None = None


@dataclass
class App:
    id: str
    name: str
    description: str
    port: int
    size: str
    install: str
    uninstall: str
    data: list[str]
    run: list[str]
    env: dict[str, str]
    storage_path: str | None
    storage_label: str | None
    storage_shared: str | None
    images: dict[str, str]
    services: list[Service]
    arches: list[str]
    update_kind: str
    openable: bool = True
    setup_notice: bool = False
    auth_setup_kind: str | None = None
    auth_setup_dir: str | None = None
    after: list[str] = field(default_factory=list)
    has_connection: bool = False
    # Connection details for services without a login page of their own (ModuleConnection in the app).
    connection_user: str | None = None
    connection_file: str | None = None
    # A notice from the module's log ("pattern" with $1 in "text"), or from files ("fields").
    notice_pattern: str | None = None
    notice_text: str | None = None
    notice_fields: list[NoticeField] = field(default_factory=list)
    # The "update" object: how updates are detected (see updates.py).
    update_packages: list[str] = field(default_factory=list)
    update_file: str | None = None
    update_target: str | None = None
    update_source: str | None = None
    update_package: str | None = None
    update_venv: str | None = None

    @property
    def service_names(self) -> list[str]:
        """Supervisor names of the app's processes, as AppDef.serviceNames."""
        if not self.services:
            return [self.id]
        return [f"{self.id}-{s.name}" for s in self.services]

    @property
    def storage_key(self) -> str:
        """Apps with the same "shared" value use one library folder (Jellyfin, qBittorrent, the media stack)."""
        return self.storage_shared or self.id

    def supports(self, arch: str) -> bool:
        """Whether the app runs on registry architecture [arch] ("arm64", "amd64"); no list means all."""
        return not self.arches or arch in self.arches


def _strings(v) -> list[str]:
    return [str(x) for x in (v or [])]


def _service(o: dict) -> Service:
    return Service(
        name=o["name"],
        image=o.get("image") or None,
        run=_strings(o["run"]) if o.get("run") is not None else None,
        args=_strings(o.get("args")),
        env={k: str(v) for k, v in (o.get("env") or {}).items()},
        binds=[(b[0], b[1]) for b in (o.get("binds") or [])],
        sysvipc=bool(o.get("sysvipc")),
    )


def parse(text: str) -> list[App]:
    apps = []
    for o in json.loads(text):
        images = {k: str(v) for k, v in (o.get("images") or {}).items()}
        storage = o.get("storage") or {}
        update = o.get("update") or {}
        apps.append(App(
            id=o["id"],
            name=o["name"],
            description=o["description"],
            port=int(o["port"]),
            size=o.get("size", ""),
            install=o["install"],
            uninstall=o.get("uninstall", "true"),
            data=_strings(o.get("data")),
            run=_strings(o["run"]),
            env={k: str(v) for k, v in (o.get("env") or {}).items()},
            storage_path=storage.get("path"),
            storage_label=storage.get("label"),
            storage_shared=storage.get("shared") or None,
            images=images,
            services=[_service(s) for s in (o.get("services") or [])],
            arches=_strings(o.get("arches")),
            update_kind=update.get("kind") or ("oci" if images else "manual"),
            openable=o.get("openable", True),
            setup_notice=bool(o.get("setupNotice")),
            auth_setup_kind=(o.get("authSetup") or {}).get("kind") or None,
            auth_setup_dir=(o.get("authSetup") or {}).get("dataDir") or None,
            after=_strings(o.get("after")),
            has_connection=bool(o.get("connection")),
            connection_user=(o.get("connection") or {}).get("username"),
            connection_file=(o.get("connection") or {}).get("passwordFile"),
            notice_pattern=(o.get("notice") or {}).get("pattern") or None,
            notice_text=(o.get("notice") or {}).get("text"),
            update_packages=_strings(update.get("packages")),
            update_file=update.get("file") or None,
            update_target=update.get("target") or None,
            update_source=update.get("source") or None,
            update_package=update.get("package") or None,
            update_venv=update.get("venv") or None,
            notice_fields=[NoticeField(k, v["file"], v.get("pattern") or None)
                           for k, v in sorted(((o.get("notice") or {}).get("fields") or {}).items())],
        ))
    return apps


def load(path: str) -> list[App]:
    with open(path, encoding="utf-8") as f:
        return parse(f.read())
