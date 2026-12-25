"""Whether things can be started in systemd scopes of their own in the user's manager (each card host with its MemoryMax,
outliving a restart of this service). 2026-11-30: after a reboot this service started while the user's manager was still
"starting"; the answer was taken as no and kept for the service's life, so a card opened later ran inside the service and
ended with its next restart (a go-live). A manager that is starting up starts scopes like a running one, and a "no" is
never kept: it is asked again the next time."""
import shutil
import subprocess

USABLE = ("running", "degraded", "starting", "initializing")


def usable(env=None):
    """True when systemd-run is there and the user's manager answers in a state that starts scopes."""
    if not shutil.which("systemd-run"):
        return False
    try:
        state = subprocess.run(["systemctl", "--user", "is-system-running"], env=env, capture_output=True, text=True,
                               timeout=10).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        return False
    return state in USABLE
