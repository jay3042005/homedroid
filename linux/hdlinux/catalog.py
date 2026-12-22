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
    after: list[str] = field(default_factory=list)
    has_connection: bool = False

    @property
    def service_names(self) -> list[str]:
        """Supervisor names of the app's processes, as AppDef.serviceNames."""
        if not self.services:
            return [self.id]
        return [f"{self.id}-{s.name}" for s in self.services]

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
            after=_strings(o.get("after")),
            has_connection=bool(o.get("connection")),
        ))
    return apps


def load(path: str) -> list[App]:
    with open(path, encoding="utf-8") as f:
        return parse(f.read())
