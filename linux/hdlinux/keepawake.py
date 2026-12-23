"""The root feature "keep-alive": keeping the phone awake while the server runs (the app's wake lock).

Off by default, because it costs battery: the owner turns it on in Root. While it is on and homedroidd runs:
- a systemd-logind sleep inhibitor, so `systemctl suspend` and logind's idle and lid actions wait;
- the file /run/homedroid/keep-awake, for the phone's own sleep script (phone-sleep) to check before it suspends.
Both go away when the feature is turned off or homedroidd stops.
"""
import os
import shutil
import subprocess

from .features import OK, Feature

MARKER = "/run/homedroid/keep-awake"


class KeepAwake(Feature):
    id = "keep-alive"
    revert_on_stop = True

    def __init__(self, store, marker: str = MARKER, inhibit=shutil.which):
        super().__init__(store)
        self.marker, self.which = marker, inhibit
        self.proc: subprocess.Popen | None = None

    def apply(self, settings):
        os.makedirs(os.path.dirname(self.marker), mode=0o755, exist_ok=True)
        with open(self.marker, "w") as f:
            f.write(f"{os.getpid()}\n")
        tool = self.which("systemd-inhibit")
        if tool and (self.proc is None or self.proc.poll() is not None):
            try:
                self.proc = subprocess.Popen([tool, "--what=sleep:idle", "--who=Homedroid", "--why=The home server is running",
                                              "--mode=block", "sleep", "infinity"],
                                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
            except OSError:
                self.proc = None
        return OK

    def revert(self, settings):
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
        return OK

    def status(self, settings):
        return {"inhibitor": self.proc is not None and self.proc.poll() is None, "marker": os.path.exists(self.marker)}
