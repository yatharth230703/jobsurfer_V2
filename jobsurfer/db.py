"""Everything the bots record lives in one SQLite file, HOME/jobsurfer.db (shown by `jobsurfer dashboard`).

Bots run as parallel processes; WAL mode + a 30 s busy timeout let them write side by side, so there are no file locks.
On first use, the CSV/XLSX files older versions wrote are imported once (they stay on disk untouched).
"""
import csv
import sqlite3
import time

from jobsurfer import HOME

DB = HOME / "jobsurfer.db"
SCHEMA = """
CREATE TABLE IF NOT EXISTS questions (            -- form questions; a blank answer is waiting for the user
    key TEXT PRIMARY KEY, question TEXT, answer TEXT, kind TEXT, options TEXT, site TEXT, times_seen INTEGER DEFAULT 1,
    last_seen TEXT, example_job TEXT, answered_by TEXT, reason TEXT);
CREATE TABLE IF NOT EXISTS ai_answers (           -- job-specific AI answers: logged for review, never reused
    time TEXT, site TEXT, job TEXT, question TEXT, answer TEXT, job_url TEXT);
CREATE TABLE IF NOT EXISTS jobs (                 -- every application attempt, latest status per job
    site TEXT, job_id TEXT, title TEXT, company TEXT, location TEXT, url TEXT, status TEXT, query TEXT, time TEXT,
    description TEXT, resume TEXT, skills TEXT, PRIMARY KEY (site, job_id));
CREATE TABLE IF NOT EXISTS fit_checks (           -- AI verdicts on job descriptions, see fit.py
    site TEXT, job_id TEXT, input_hash TEXT, apply INTEGER, reason TEXT, time TEXT, PRIMARY KEY (site, job_id));
CREATE TABLE IF NOT EXISTS external_jobs (        -- LinkedIn matches without Easy Apply: apply on the company site
    job_id TEXT PRIMARY KEY, found_on TEXT, title TEXT, company TEXT, location TEXT, query TEXT, url TEXT, resume TEXT,
    applied INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS found_jobs (           -- linkedin-search output
    job_id TEXT PRIMARY KEY, found_on TEXT, title TEXT, company TEXT, location TEXT, easy_apply INTEGER, url TEXT,
    query TEXT, resume TEXT);
CREATE TABLE IF NOT EXISTS posts (                -- goal = 'hiring' (linkedin-hiring-posts) or a linkedin-posts prompt slug
    goal TEXT, id TEXT, found_on TEXT, posted TEXT, age TEXT, author TEXT, headline TEXT, author_url TEXT, link TEXT,
    text TEXT, emails TEXT, query TEXT, cluster TEXT, hire_score INTEGER, hire_signals TEXT, seek_signals TEXT,
    verdict TEXT, reason TEXT, PRIMARY KEY (goal, id));
CREATE TABLE IF NOT EXISTS searches (goal TEXT, term TEXT, time TEXT, cards INTEGER, kept INTEGER);
CREATE TABLE IF NOT EXISTS connections (url TEXT PRIMARY KEY, name TEXT, status TEXT, time TEXT);
CREATE TABLE IF NOT EXISTS company_list (url TEXT PRIMARY KEY, added TEXT);  -- companies loaded from files, worked through over many runs
CREATE TABLE IF NOT EXISTS company_people (       -- linkedin-company-people: who was picked at which company, and how it went
    company TEXT, who TEXT, url TEXT, name TEXT, card TEXT, rank INTEGER, status TEXT, time TEXT,
    PRIMARY KEY (company, who, url));
"""
_conn = None


def now():
    return time.strftime("%Y-%m-%d %H:%M:%S")


def conn():
    global _conn
    if _conn is None:
        new = not DB.exists()
        DB.parent.mkdir(parents=True, exist_ok=True)
        _conn = sqlite3.connect(DB, timeout=30, isolation_level=None, check_same_thread=False)  # autocommit
        _conn.row_factory = sqlite3.Row
        _conn.execute("PRAGMA journal_mode=WAL")
        _conn.executescript(SCHEMA)
        if new:  # all or nothing: a failed import leaves no database behind, so the next run tries again
            try:
                _conn.execute("BEGIN")
                import_old_files()
                _conn.execute("COMMIT")
            except BaseException:
                _conn.execute("ROLLBACK")
                _conn.close()
                _conn = None
                for f in (DB, DB.with_name(DB.name + "-wal"), DB.with_name(DB.name + "-shm")):
                    f.unlink(missing_ok=True)
                raise
    return _conn


def rows(sql, *args):
    return [dict(r) for r in conn().execute(sql, args)]


def run(sql, *args):
    return conn().execute(sql, args)


def insert(table, row, conflict=""):
    """INSERT a dict; `conflict` is an optional 'ON CONFLICT ...' clause."""
    cols = ", ".join(row)
    run(f"INSERT INTO {table} ({cols}) VALUES ({', '.join('?' * len(row))}) {conflict}", *row.values())


# ---------------- shared by the apply bots ----------------
def log_job(site, job_id, status, query, **fields):
    """Upsert the latest attempt; description/resume/skills are only overwritten when given."""
    row = {"site": site, "job_id": str(job_id), "status": status, "query": query, "time": now(), **fields}
    keep = ("description", "resume", "skills")
    sets = ", ".join(f"{c}=COALESCE(excluded.{c}, {c})" if c in keep else f"{c}=excluded.{c}"
                     for c in row if c not in ("site", "job_id"))
    insert("jobs", row, f"ON CONFLICT (site, job_id) DO UPDATE SET {sets}")


def done_ids(site, retry_statuses):
    """Job ids not to try again: every logged attempt except the retryable failures."""
    return {r["job_id"] for r in rows("SELECT job_id, status FROM jobs WHERE site = ?", site)
            if not (r["status"] or "").startswith(tuple(retry_statuses))}


def searched_at(goal):
    """{term: last time searched} for the post bots' rotation."""
    return {r["term"]: r["t"] for r in rows("SELECT term, MAX(time) t FROM searches WHERE goal = ? GROUP BY term", goal)}


def log_search(goal, term, cards, kept):
    insert("searches", {"goal": goal, "term": term, "time": now(), "cards": cards, "kept": kept})


# ---------------- one-time import of the old CSV/XLSX files ----------------
def _csv(path):
    return list(csv.DictReader(open(path, newline="", encoding="utf-8", errors="replace"))) if path.exists() else []


def _xlsx(path):
    """{sheet name: [row dicts keyed by header]}."""
    if not path.exists():
        return {}
    from openpyxl import load_workbook
    out = {}
    for ws in load_workbook(path, read_only=True).worksheets:
        it = ws.iter_rows(values_only=True)
        head = [str(h or "") for h in next(it, [])]
        out[ws.title] = [dict(zip(head, r)) for r in it if any(v is not None for v in r)]
    return out


def _s(v):
    return None if v is None else str(v)


def _id(url):
    return str(url or "").rstrip("/").rsplit("/", 1)[-1]


def import_old_files():
    home = DB.parent  # the old files sit next to the database (HOME), never next to a test database
    li, n = home / "linkedin", 0
    from jobsurfer.answers import norm_q  # imported here: answers imports db
    sheets = _xlsx(home / "question_bank.xlsx")
    for i, (name, rs) in enumerate(sheets.items()):
        for r in rs:
            if i == 0 and r.get("Question"):
                insert("questions", {"key": norm_q(str(r["Question"])), "question": str(r["Question"]).strip(),
                                     "answer": _s(r.get("Answer (fill in)")), "kind": _s(r.get("Type")),
                                     "options": _s(r.get("Options")), "site": _s(r.get("Site")),
                                     "times_seen": r.get("Times seen") or 1, "last_seen": _s(r.get("Last seen")),
                                     "example_job": _s(r.get("Example job")), "answered_by": _s(r.get("Answered by"))},
                       "ON CONFLICT (key) DO NOTHING")
            elif name == "AI per-job answers":
                insert("ai_answers", {"time": _s(r.get("Time")), "site": _s(r.get("Site")), "job": _s(r.get("Job")),
                                      "question": _s(r.get("Question")), "answer": _s(r.get("Answer")),
                                      "job_url": _s(r.get("Job URL"))})
    for site, path in (("LinkedIn", li / "applied_log.csv"), ("Naukri", home / "naukri" / "applied_log.csv"),
                       ("Wellfound", home / "wellfound" / "applied_log.csv")):
        for r in _csv(path):  # several rows per job (retries): the last one wins, like the bots' own reading
            url = r.get("url") or (f"https://www.linkedin.com/jobs/view/{r['job_id']}/" if site == "LinkedIn" else "")
            insert("jobs", {"site": site, "job_id": r["job_id"], "title": r.get("title"), "company": r.get("company"),
                            "location": r.get("location"), "url": url, "status": r.get("status"),
                            "query": r.get("query"), "time": r.get("time")},
                   "ON CONFLICT (site, job_id) DO UPDATE SET status=excluded.status, time=excluded.time")
            n += 1
    for r in next(iter(_xlsx(li / "applied_jobs.xlsx").values()), []):
        jid = _id(r.get("Job URL"))
        insert("jobs", {"site": "LinkedIn", "job_id": jid, "title": _s(r.get("Title")), "company": _s(r.get("Company")),
                        "location": _s(r.get("Location")), "url": _s(r.get("Job URL")), "status": "applied",
                        "query": _s(r.get("Search query")), "time": _s(r.get("Applied on")),
                        "description": _s(r.get("Description")), "resume": _s(r.get("Resume")), "skills": _s(r.get("Skills"))},
               "ON CONFLICT (site, job_id) DO UPDATE SET description=excluded.description, resume=excluded.resume, "
               "skills=excluded.skills")
    for r in next(iter(_xlsx(li / "external_jobs.xlsx").values()), []):
        insert("external_jobs", {"job_id": _id(r.get("Job URL")), "found_on": _s(r.get("Found on")),
                                 "title": _s(r.get("Title")), "company": _s(r.get("Company")),
                                 "location": _s(r.get("Location")), "query": _s(r.get("Search query")),
                                 "url": _s(r.get("Job URL")), "resume": _s(r.get("Resume")),
                                 "applied": int(bool(str(r.get("Applied? (fill in)") or "").strip()))},
               "ON CONFLICT DO NOTHING")
    for r in _csv(li / "found_jobs.csv"):
        insert("found_jobs", {"job_id": _id(r["url"]), "found_on": r["found_on"], "title": r["title"],
                              "company": r["company"], "location": r["location"], "easy_apply": int(r["easy_apply"] == "yes"),
                              "url": r["url"], "query": r["search_query"], "resume": r["resume"]}, "ON CONFLICT DO NOTHING")
    post_sheets = [("hiring", rs) for rs in _xlsx(li / "hiring_posts.xlsx").values()] + list(_xlsx(li / "posts.xlsx").items())
    for goal, rs in post_sheets:
        for r in rs:
            if not r.get("Post ID"):
                continue
            insert("posts", {"goal": goal, "id": str(r["Post ID"]), "found_on": _s(r.get("Found on")),
                             "posted": _s(r.get("Posted (approx)")), "age": _s(r.get("Age")), "author": _s(r.get("Author")),
                             "headline": _s(r.get("Author headline")), "author_url": _s(r.get("Author URL")),
                             "link": _s(r.get("Post link")), "text": _s(r.get("Post text")), "emails": _s(r.get("Emails")),
                             "query": _s(r.get("Search query")), "cluster": _s(r.get("Cluster")),
                             "hire_score": r.get("Hire score"), "hire_signals": _s(r.get("Hire signals")),
                             "seek_signals": _s(r.get("Seeker signals")), "verdict": _s(r.get("AI verdict")),
                             "reason": _s(r.get("AI notes") or r.get("AI reason"))}, "ON CONFLICT DO NOTHING")
    for r in _csv(li / "post_searches.csv"):
        insert("searches", {"goal": "hiring", "term": r["term"], "time": r["time"], "cards": r["cards"], "kept": r["kept"]})
    for d in sorted((li / "prompts").glob("*/")) if (li / "prompts").exists() else []:
        for r in _csv(d / "searches.csv"):
            insert("searches", {"goal": d.name, "term": r["query"], "time": r["time"], "cards": r["cards"], "kept": r["kept"]})
    for r in _csv(li / "sent_log.csv"):
        insert("connections", r, "ON CONFLICT (url) DO UPDATE SET status=excluded.status, time=excluded.time")
    if n or sheets:
        print(f"(imported the old CSV/XLSX files into {DB.name}; the old files can be deleted)")
