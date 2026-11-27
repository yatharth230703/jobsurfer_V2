"""Job-search bots (LinkedIn, Naukri, Wellfound). All data lives in HOME, never inside the installed package."""
import os
from pathlib import Path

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
