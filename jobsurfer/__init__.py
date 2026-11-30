"""Job-search bots (LinkedIn, Naukri, Wellfound). All data lives in HOME, never inside the installed package."""
import os
import sys
from pathlib import Path

if sys.platform == "win32" and os.environ.get("JOBSURFER_AWAKE"):  # set by `jobsurfer <bot>`; Windows' caffeinate
    import ctypes
    ctypes.windll.kernel32.SetThreadExecutionState(0x80000001)  # ES_CONTINUOUS | ES_SYSTEM_REQUIRED, until exit

HOME = Path(os.environ.get("JOBSURFER_HOME", "~/jobsurfer")).expanduser()


def env(key):
    """KEY=value from HOME/.env (written by `jobsurfer init`), falling back to the real environment."""
    f = HOME / ".env"
    for line in (f.read_text().splitlines() if f.exists() else []):
        k, _, v = line.partition("=")
        if k.strip() == key:
            return v.strip().strip("'\"")
    return os.environ.get(key, "")


PROFILE = env("CHROME_PROFILE") or "Default"  # Chrome profile folder picked by `jobsurfer init`
