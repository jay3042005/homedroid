"""Where Homedroid for Linux keeps its files. Mirrors the app's files dir (Paths.kt) on a normal Linux layout."""

import os
from dataclasses import dataclass


@dataclass(frozen=True)
class Layout:
    # Everything that has to survive reboots and updates.
    state: str = "/var/lib/homedroid"
    # Read-only assets shipped by the package: dashboard.html, apps.json, helper scripts.
    assets: str = "/usr/share/homedroid/assets"
    # Generated module units: under /run, so a removed package leaves none behind and every
    # start of homedroidd writes them fresh from apps.json (like Supervisor's Specs).
    units: str = "/run/systemd/system"
    # Run-time files: the start-order waits each unit reads before it starts.
    run: str = "/run/homedroid"

    @property
    def alpine(self) -> str:
        return os.path.join(self.state, "alpine")

    @property
    def helpers(self) -> str:
        return os.path.join(self.state, "helpers")

    @property
    def appdata(self) -> str:
        return os.path.join(self.state, "appdata")

    @property
    def markers(self) -> str:
        return os.path.join(self.state, "apps")

    @property
    def envdir(self) -> str:
        return os.path.join(self.state, "env")

    @property
    def waits_file(self) -> str:
        return os.path.join(self.run, "waits.json")

    @property
    def config(self) -> str:
        return os.path.join(self.state, "config.json")

    @property
    def password_file(self) -> str:
        return os.path.join(self.state, "password")

    def app_data(self, app_id: str) -> str:
        return os.path.join(self.appdata, app_id)

    def asset(self, name: str) -> str:
        return os.path.join(self.assets, name)

    @staticmethod
    def from_env() -> "Layout":
        return Layout(
            state=os.environ.get("HOMEDROID_STATE", Layout.state),
            assets=os.environ.get("HOMEDROID_ASSETS", Layout.assets),
            units=os.environ.get("HOMEDROID_UNITS", Layout.units),
            run=os.environ.get("HOMEDROID_RUN", Layout.run),
        )
