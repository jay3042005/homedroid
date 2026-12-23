"""Keeping the phone awake while the server runs (the app's wake lock).

Two signals, both only while homedroidd runs and "keepAwake" in config.json isn't false:
- a systemd-logind sleep inhibitor, so `systemctl suspend` and logind's idle and lid actions wait;
- the file /run/homedroid/keep-awake, for a sleep script of the phone's own to check before it suspends.
"""
import os
import shutil
import subprocess

MARKER = "/run/homedroid/keep-awake"


class KeepAwake:
    def __init__(self, config, marker: str = MARKER, inhibit=shutil.which):
        self.config, self.marker, self.which = config, marker, inhibit
        self.proc: subprocess.Popen | None = None

    @property
    def wanted(self) -> bool:
        return self.config.get("keepAwake", True) is not False

    def start(self) -> None:
        if not self.wanted:
            self.stop()
            return
        os.makedirs(os.path.dirname(self.marker), mode=0o755, exist_ok=True)
        with open(self.marker, "w") as f:
            f.write(f"{os.getpid()}\n")
        tool = self.which("systemd-inhibit")
        if tool and self.proc is None:
            try:
                self.proc = subprocess.Popen([tool, "--what=sleep:idle", "--who=Homedroid", "--why=The home server is running",
                                              "--mode=block", "sleep", "infinity"],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.proc = None

    def stop(self) -> None:
        if self.proc is not None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
            self.proc = None
        try:
            os.remove(self.marker)
        except OSError:
            pass

    def json(self) -> dict:
        return {"enabled": self.wanted, "inhibitor": self.proc is not None and self.proc.poll() is None,
                "marker": os.path.exists(self.marker)}
