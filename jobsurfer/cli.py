"""`jobsurfer` command: one-time setup, then each bot runs in the background with its own log."""
import json
import os
import signal
import subprocess
import sys
import time

from jobsurfer import HOME, env

# command: (module, browser copy it drives, fixed args, what it does)
BOTS = {
    "linkedin-apply": ("jobsurfer.linkedin.apply_jobs", "linkedin", [], "Easy Apply to matching LinkedIn jobs"),
    "linkedin-search": ("jobsurfer.linkedin.apply_jobs", "linkedin", ["--search-only", "--limit", "100"],
                        "search LinkedIn with your keywords and save matching jobs (applies to nothing)"),
    "naukri": ("jobsurfer.naukri.apply_jobs", "naukri", [], "apply to matching Naukri jobs (India only)"),
    "wellfound": ("jobsurfer.wellfound.apply_jobs", "wellfound", [], "apply to matching Wellfound jobs"),
    "linkedin-connect": ("jobsurfer.linkedin.send_request", "linkedin", [],
                         "send connection requests to the people in a CSV/JSON of profile URLs (default profile_data/*.csv)"),
    "linkedin-company-people": ("jobsurfer.linkedin.company_people", "linkedin", [],
                                "connect with the right people (e.g. CTO, recruiter) at each company in a CSV/JSON"),
    "linkedin-posts": ("jobsurfer.linkedin.find_posts", "linkedin", [], 'find LinkedIn posts for a goal: --prompt "Zomato referral"'),
    "linkedin-hiring-posts": ("jobsurfer.linkedin.find_hiring_posts", "linkedin", [],
                              "find posts from people hiring for your kind of roles"),
}
# asked in the terminal before a bot goes to the background (it has no terminal there): flag, question, required
ASK = {
    "linkedin-connect": [("--file", "CSV or JSON of LinkedIn profile URLs (Enter = every CSV in profile_data/)", False)],
    "linkedin-company-people": [
        ("--file", "Path to a CSV or JSON of LinkedIn company URLs", True),
        ("--who", "What kind of employees do you want to connect with? (e.g. CTO / CEO / founder, or recruiter / HR)", True),
        ("--per-company", "How many people per company, 1-10", True)],
}
SITES = {"linkedin": "https://www.linkedin.com/feed/", "naukri": "https://www.naukri.com/mnjuser/homepage",
         "wellfound": "https://wellfound.com/jobs"}
WIN = sys.platform == "win32"
RUN = HOME / "run"
LOGS = HOME / "logs"

USAGE = f"""jobsurfer: job-search bots. Your files live in {HOME}

  jobsurfer init                 one-time setup: copies your logged-in Chrome profile, asks for phone + Groq key,
                                 then builds your job-search profile
  jobsurfer profile              rebuild your job-search profile (keywords, filters, form answers) from your resume
  jobsurfer profile --knowledge  rebuild only the candidate record (resume + knowledge/*.pdf)
  jobsurfer dashboard            open the dashboard: answer questions, see posts, applications and jobs to apply to by hand
  jobsurfer <bot> [options]      start a bot in the background, e.g.  jobsurfer linkedin-apply --limit 10
  jobsurfer status               which bots are running, how the last runs ended
  jobsurfer logs <bot>           watch a bot's progress (Ctrl+C stops watching, not the bot)
  jobsurfer stop <bot|all>       stop a bot
  jobsurfer wait [bot]           wait until that bot (or every bot) has finished, to run bots one after another:
                                 jobsurfer linkedin-apply; jobsurfer wait; jobsurfer linkedin-hiring-posts
  jobsurfer login <site>         log in again if a bot says you're logged out (linkedin, naukri, wellfound)

Bots (add --dry-run to try one without submitting anything, --help for its options):
""" + "\n".join(f"  {name:22} {b[3]}" for name, b in BOTS.items())


def die(msg):
    raise SystemExit(msg)


def alive(pid):
    if WIN:  # os.kill(pid, 0) would terminate the process on Windows
        out = subprocess.run(["tasklist", "/FI", f"PID eq {pid}", "/NH"], capture_output=True, text=True).stdout
        return str(pid) in out.split()
    try:
        os.kill(pid, 0)  # ponytail: a reused pid after a reboot reads as alive; `jobsurfer stop` clears it
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def runs():
    """{bot: run info} for every bot started before, newest state from its run file."""
    out = {}
    for f in RUN.glob("*.json") if RUN.exists() else []:
        info = json.loads(f.read_text())
        info["running"] = alive(info["pid"])
        out[f.stem] = info
    return out


def running_on(site):
    return [b for b, i in runs().items() if i["running"] and BOTS.get(b, (0, None))[1] == site]


def last_line(log):
    lines = [l for l in open(log, encoding="utf-8", errors="replace").read().splitlines() if l.strip()] if os.path.exists(log) else []
    return lines[-1].strip() if lines else "(empty log)"


def start(bot, extra):
    module, site, fixed, _ = BOTS[bot]
    if not env("CHROME_PROFILE"):
        die("Run `jobsurfer init` first.")
    if busy := running_on(site):
        die(f"{busy[0]} is already using the {site} browser. Wait for it, or `jobsurfer stop {busy[0]}`.")
    if "--help" in extra or "-h" in extra:
        os.execv(sys.executable, [sys.executable, "-m", module, *extra])
    check_cap(bot, extra)
    extra = ask_args(bot, extra)
    LOGS.mkdir(parents=True, exist_ok=True)
    RUN.mkdir(parents=True, exist_ok=True)
    log = LOGS / f"{bot}-{time.strftime('%Y%m%d-%H%M%S')}.log"
    cmd = [sys.executable, "-u", "-m", module, *fixed, *extra]
    # keep the computer awake while the bot runs; detach so closing the terminal doesn't kill it
    detach = ({"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.DETACHED_PROCESS} if WIN
              else {"start_new_session": True})
    proc = subprocess.Popen(cmd if WIN else ["caffeinate", "-i", *cmd], stdout=open(log, "w"), stderr=subprocess.STDOUT,
                            stdin=subprocess.DEVNULL, env={**os.environ, "PYTHONUTF8": "1", "JOBSURFER_AWAKE": "1"}, **detach)
    (RUN / f"{bot}.json").write_text(json.dumps({"pid": proc.pid, "log": str(log), "started": time.strftime("%Y-%m-%d %H:%M")}))
    time.sleep(6)
    if proc.poll() is not None:
        die(f"{bot} stopped right away:\n  {last_line(log)}\nFull log: {log}")
    print(f"{bot} is running in the background. A Chrome window will open: leave it open, you can keep using your computer.\n"
          f"  watch progress:  jobsurfer logs {bot}\n"
          f"  results:         jobsurfer dashboard\n"
          f"  stop it:         jobsurfer stop {bot}")


def check_cap(bot, extra):
    """The connect bots share a daily cap: refuse up front instead of asking questions and opening Chrome for nothing."""
    if bot not in ("linkedin-connect", "linkedin-company-people") or "--selftest" in extra:
        return
    import argparse
    from jobsurfer.linkedin.send_request import DAILY_CAP, sent_today
    ap = argparse.ArgumentParser(prog=f"jobsurfer {bot}", add_help=False)
    ap.add_argument("--daily-cap", type=int, default=DAILY_CAP)
    cap = ap.parse_known_args(extra)[0].daily_cap
    try:
        n = sent_today()
    except Exception as e:  # unreadable database: let the bot run and report it
        print(f"(couldn't check today's connection count: {e})")
        return
    if n >= cap:
        die(f"Daily cap reached: {n} connection requests/follows sent today (linkedin-connect and linkedin-company-people "
            f"share the cap of {cap}).\nRun it again tomorrow (the count resets at midnight), or raise the cap with "
            f"--daily-cap {cap + 10}; LinkedIn may restrict accounts that send too many.")


def company_default(flag, question, required):
    """What Enter means for the company bot's questions: the list already loaded, the last 'who', 3 people."""
    from jobsurfer import db
    try:
        n = db.rows("SELECT COUNT(*) AS n FROM company_list")[0]["n"]
        last = (db.rows("SELECT who FROM company_people ORDER BY time DESC LIMIT 1") or [{}])[0].get("who")
    except Exception:
        return "", required, question
    if flag == "--file" and n:
        return "", False, f"{question}\n  ({n} companies are already loaded; Enter = carry on with them, or give a file to add more)"
    if flag == "--who" and last:
        return last, required, f"{question}\n  (Enter = {last!r})"
    if flag == "--per-company":
        return "3", required, f"{question} (Enter = 3)"
    return "", required, question


def ask_args(bot, extra):
    if "--selftest" in extra:
        return extra
    for flag, question, required in ASK.get(bot, []):
        if flag in extra or not sys.stdin.isatty():
            continue  # given on the command line, or no one to ask: the bot itself says what's missing
        default = ""
        if bot == "linkedin-company-people":
            default, required, question = company_default(flag, question, required)
        while True:
            v = input(f"{question}: ").strip().strip("'\"")
            if flag == "--file" and v:
                v = os.path.abspath(os.path.expanduser(v))  # the bot may run from another folder
                if not os.path.isfile(v):
                    print(f"  no file at {v}")
                    continue
            if flag == "--per-company" and not (v.isdigit() and 1 <= int(v) <= 10):
                print("  a number from 1 to 10")
                continue
            v = v or default
            if v or not required:
                break
        if v:
            extra = [*extra, flag, v]
    return extra


def status():
    print(f"Files: {HOME}")
    if not env("CHROME_PROFILE"):
        print("Not set up yet: run `jobsurfer init`.")
    info = runs()
    for bot in BOTS:
        i = info.get(bot)
        if not i:
            print(f"  {bot:22} never run")
        elif i["running"]:
            print(f"  {bot:22} RUNNING since {i['started']}   ->  {last_line(i['log'])[:90]}")
        else:
            print(f"  {bot:22} last run {i['started']}, finished: {last_line(i['log'])[:90]}")


def stop(bot):
    info = runs()
    bots = [b for b, i in info.items() if i["running"]] if bot == "all" else [bot]
    for b in bots:
        i = info.get(b)
        if not i or not i["running"]:
            print(f"{b} isn't running.")
            continue
        if WIN:  # /T takes the bot's Chrome and Playwright driver with it
            subprocess.run(["taskkill", "/T", "/F", "/PID", str(i["pid"])], capture_output=True)
        else:
            try:
                os.killpg(i["pid"], signal.SIGTERM)  # the bot, its Playwright driver and caffeinate share one group
            except ProcessLookupError:
                pass
        print(f"stopped {b}")


def wait(bot=None):
    while busy := [b for b, i in runs().items() if i["running"] and bot in (None, b)]:
        print(f"waiting for {', '.join(busy)}...", end="\r", flush=True)
        time.sleep(30)
    print()


def logs(bot):
    i = runs().get(bot) or die(f"{bot} has no runs yet.")
    if not WIN:
        os.execvp("tail", ["tail", "-n", "40", "-f", i["log"]])
    try:
        subprocess.run(["powershell", "-NoProfile", "-Command", f"Get-Content -Encoding UTF8 -Tail 40 -Wait -LiteralPath '{i['log']}'"])
    except KeyboardInterrupt:
        pass


def set_env(key, value):
    f = HOME / ".env"
    lines = [l for l in (f.read_text().splitlines() if f.exists() else []) if l.partition("=")[0].strip() != key]
    f.write_text("\n".join(lines + [f"{key}={value}"]) + "\n")
    f.chmod(0o600)


def pick_profile(want):
    from jobsurfer.linkedin import send_request as sr
    state = sr.CHROME_DIR / "Local State"
    if not state.exists():
        die(f"Google Chrome isn't set up on this Mac ({state} is missing). Install Chrome and log in to your sites first.")
    profiles = {d: i.get("name", d) for d, i in json.loads(state.read_text())["profile"]["info_cache"].items()}
    if want:
        hit = [d for d, n in profiles.items() if want in (d, n)]
        return hit[0] if hit else die(f"No Chrome profile called {want!r}. Have: " + ", ".join(f"{n} ({d})" for d, n in profiles.items()))
    if len(profiles) == 1:
        return next(iter(profiles))
    items = list(profiles.items())
    print("Which Chrome profile is logged in to LinkedIn, Naukri and Wellfound?")
    for k, (d, n) in enumerate(items, 1):
        print(f"  {k}. {n}")
    while True:
        a = input("Number: ").strip()
        if a.isdigit() and 1 <= int(a) <= len(items):
            return items[int(a) - 1][0]


def init(argv):
    import argparse
    from jobsurfer.linkedin import send_request as sr
    ap = argparse.ArgumentParser(prog="jobsurfer init")
    ap.add_argument("--profile", help="Chrome profile name or folder (asked if not given)")
    ap.add_argument("--again", action="store_true", help="redo the Chrome setup even though it's done")
    args = ap.parse_args(argv)
    if busy := [b for b, i in runs().items() if i["running"]]:
        die(f"Stop the running bots first: jobsurfer stop all   (running: {', '.join(busy)})")
    HOME.mkdir(parents=True, exist_ok=True)
    if env("CHROME_PROFILE") and not (args.profile or args.again):  # an update reruns init: ask only what's missing
        print("Chrome is already set up (`jobsurfer init --again` redoes it, `jobsurfer login <site>` fixes one login).")
        ask_keys()
        return
    if WIN:
        win_init()
        return
    profile = pick_profile(args.profile)
    if subprocess.run(["pgrep", "-x", "Google Chrome"], capture_output=True).returncode == 0:
        input("Chrome is open. Quit it (Cmd+Q) so the copy gets every login, then press Enter...")
    print("macOS may ask to let `security` use the \"Chrome Safe Storage\" keychain item: enter your Mac password, click Allow.")
    for site in SITES:
        sr.LOCAL_DATA = HOME / site / "chrome_data"
        if (sr.LOCAL_DATA / profile).exists():  # rerun of init: refresh the logins, keep the copy
            print(f"Updating logins in {sr.LOCAL_DATA}")
            sr.import_cookies(profile)
        else:
            sr.prepare_profile(profile)
    set_env("CHROME_PROFILE", profile)
    ask_keys()


def win_init():
    """Windows: logins can't be copied out of Chrome, so log in once per site in each bot's own browser."""
    set_env("CHROME_PROFILE", "Default")
    for site in SITES:
        if input(f"\nLog in to {site} now? A Chrome window opens: log in, then close that window. [Y/n] ").strip().lower() != "n":
            login(site)
    ask_keys()


def ask_keys():
    for key, ask in (("PHONE", "Phone number for application forms"),
                     ("GROQ_API_KEY", "Groq API key (free at console.groq.com/keys). Builds your search keywords and answers\n"
                                      "  form questions. Your resume's text and answers are sent to Groq")):
        if not env(key) and (v := input(f"{ask}, or Enter to skip: ").strip()):
            set_env(key, v)
    from jobsurfer import intake
    print("\nNow your job-search profile. LinkedIn's saved resumes must use the same file names as the PDFs you put here.")
    intake.run()
    print(f"\nSetup done. Start a bot with e.g.:  jobsurfer linkedin-search\n\n{USAGE}")


def login(site):
    from playwright.sync_api import sync_playwright
    from jobsurfer import PROFILE
    from jobsurfer.linkedin import send_request as sr
    if site not in SITES:
        die(f"Sites: {', '.join(SITES)}")
    if busy := running_on(site):
        die(f"Stop {busy[0]} first: jobsurfer stop {busy[0]}")
    sr.LOCAL_DATA = HOME / site / "chrome_data"
    sr.prepare_profile(PROFILE)
    with sync_playwright() as p:
        ctx, page = sr.launch(p, PROFILE)
        page.goto(SITES[site])
        print(f"Log in to {site} in the Chrome window, then close that window.")
        page.wait_for_event("close", timeout=0)
        try:
            ctx.close()
        except Exception:
            pass  # Windows: closing the last window already shut the browser down
    print("Saved. Start the bot again.")


def main():
    cmd, rest = (sys.argv[1], sys.argv[2:]) if len(sys.argv) > 1 else ("help", [])
    arg = rest[0] if rest else None
    if cmd == "init":
        init(rest)
    elif cmd in BOTS:
        start(cmd, rest)
    elif cmd == "profile":
        from jobsurfer import intake
        intake.run(rest)
    elif cmd == "dashboard":
        from jobsurfer import dashboard
        dashboard.serve()
    elif cmd == "status":
        status()
    elif cmd == "stop" and (arg in BOTS or arg == "all"):
        stop(arg)
    elif cmd == "wait" and (arg is None or arg in BOTS):
        wait(arg)
    elif cmd == "logs" and arg in BOTS:
        logs(arg)
    elif cmd == "login" and arg:
        login(arg)
    else:
        print(USAGE)


if __name__ == "__main__":
    main()
