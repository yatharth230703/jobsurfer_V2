"""For each company in a CSV/JSON of LinkedIn company URLs, find the employees who fit a description
("CTO / CEO / founder", "recruiter / HR", ...) and send a connection request to the best K of them.

    jobsurfer linkedin-company-people --file companies.csv --who "CTO / founder" --per-company 3

The file is loaded into the database once; later runs carry on with the stored list (--file only adds to it).

1. Groq turns --who into a few short title keywords (once per run).
2. Each keyword loads <company>/people/?keywords=<kw> (LinkedIn's own employee filter); every card is collected.
3. Groq ranks the full card texts (name, headline, mutuals) against --who, so "Head of Talent" can match "HR"
   even though no keyword said so. Without Groq, cards are ranked by word overlap with --who and the keywords.
4. Down the ranked list: open the profile, Connect (send_request.connect); if the person only offers Follow, follow.
   Stops at K successes per company. People already in the connections table are skipped, whatever bot sent them.
"""
import argparse
import random
import re
from urllib.parse import quote

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

from jobsurfer import PROFILE, db
from jobsurfer.answers import ai_json
from jobsurfer.linkedin import send_request as sr

DONE = ("sent", "sent_unverified", "already_pending", "followed", "follow_unverified", "dry_run_ok", "dry_run_follow")
POOL = 40  # cards per company worth ranking

CARDS_JS = """() => [...document.querySelectorAll('main li')].flatMap(li => {
  const a = li.querySelector('a[aria-label^="View "][href*="/in/"]');
  if (!a) return [];
  const b = li.querySelector('footer button');
  return [{url: a.href, name: a.innerText.trim(), text: li.innerText.trim(), action: b ? b.getAttribute('aria-label') || '' : ''}];
})"""


def keywords_for(who):
    words = [w.strip() for w in re.split(r"[/,;|]| or ", who) if w.strip()]
    out = ai_json(f"""I want to find employees of a company on LinkedIn who are: {who}
Give 3 to 6 short job-title search terms (1-3 words each) that such people put in their LinkedIn headline,
most common first. Include the user's own terms if they are titles. Reply as JSON: {{"keywords": ["..."]}}""")
    kws = [k.strip() for k in (out or {}).get("keywords", []) if isinstance(k, str) and k.strip()]
    return list(dict.fromkeys(kws or words))[:6]


def rank(cards, who, kws):
    """Indexes into cards, best match first, only people who fit."""
    lines = "\n".join(f"{i}: " + re.sub(r"\s+", " ", c["text"])[:300] for i, c in enumerate(cards))
    out = ai_json(f"""Pick the LinkedIn profiles that match this description: {who}
Judge by the role in each headline (title, seniority, function), not by keyword overlap. Leave out people who
clearly don't fit. Order best match first.
Profiles (id: card text):
{lines}
Reply as JSON: {{"ranked": [ids]}}""")
    if out and isinstance(out.get("ranked"), list):
        ids = [i for i in out["ranked"] if isinstance(i, int) and 0 <= i < len(cards)]
        return list(dict.fromkeys(ids))
    # ponytail: word-overlap fallback when Groq is down; misses synonyms ("Head of Talent" for HR)
    terms = {w for w in re.findall(r"[a-z]+", f"{who} {' '.join(kws)}".lower()) if len(w) > 1}
    score = {i: len(terms & set(re.findall(r"[a-z]+", c["text"].lower()))) for i, c in enumerate(cards)}
    return sorted((i for i in score if score[i]), key=lambda i: -score[i])


def collect(page, company, kws, skip):
    """Cards from the company's People tab, one filtered load per keyword, deduped, minus people to skip."""
    found = {}
    for kw in kws:
        page.goto(f"{company}people/?keywords={quote(kw)}", wait_until="domcontentloaded")
        sr.check_session(page)
        if "/people" not in page.url:
            print(f"   no People page ({page.url})")
            return []
        try:
            page.locator('main a[aria-label^="View "]').first.wait_for(timeout=12000)
        except PWTimeout:
            print(f"   '{kw}': no one")
            continue
        sr.read_profile(page)  # skim; also loads the next lazy batch of cards
        n = len(found)
        for c in page.evaluate(CARDS_JS):
            url = (sr.urls_in(c["url"]) or [""])[0]
            if url and url not in skip and not c["action"].startswith("Message"):  # Message = already connected
                found.setdefault(url, {**c, "url": url})
        print(f"   '{kw}': {len(found) - n} new people")
        if len(found) >= POOL:
            break
        sr.pause(2, 6)
    return list(found.values())


def follow(page, name, dry_run):
    q = name.replace('"', '\\"')
    btn = sr.first_visible(page, f'main [aria-label="Follow {q}"]')
    if not btn:
        return "no_connect_option"
    if dry_run:
        sr.wheel_into_view(page, btn)
        return "dry_run_follow"
    sr.human_click(page, btn)
    sr.pause(1.5, 3)
    done = f'main [aria-label="Following {q}"], main [aria-label^="Unfollow {q}"], main [aria-label*="{q}"][aria-label*="ollowing"]'
    return "followed" if sr.first_visible(page, done) else "follow_unverified"


def log(company, who, c, rank_no, status, people=True):
    db.insert("company_people", {"company": company, "who": who, "url": c["url"], "name": c["name"], "card": c["text"],
                                 "rank": rank_no, "status": status, "time": db.now()},
              "ON CONFLICT (company, who, url) DO UPDATE SET status = excluded.status, time = excluded.time")
    if people:
        sr.log(c["url"], c["name"], status)


def add_companies(urls):
    """Load company URLs into the list the bot works through; returns how many were new."""
    before = len(stored_companies())
    for u in urls:
        db.run("INSERT OR IGNORE INTO company_list (url, added) VALUES (?, ?)", u, db.now())
    return len(stored_companies()) - before


def stored_companies():
    return [r["url"] for r in db.rows("SELECT url FROM company_list ORDER BY rowid")]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", help="CSV or JSON with LinkedIn company URLs (any column / shape); loaded once, later runs continue the stored list")
    ap.add_argument("--who", help='who to connect with, e.g. "CTO / CEO / founder" or "recruiter / HR"')
    ap.add_argument("--per-company", type=int, default=3, help="people per company, 1-10")
    ap.add_argument("--daily-cap", type=int, default=sr.DAILY_CAP, help="max sent per day, shared with linkedin-connect")
    ap.add_argument("--rescan", action="store_true", help="look again at companies that ran out of matching people")
    ap.add_argument("--profile", default=PROFILE)
    ap.add_argument("--min-delay", type=float, default=20)
    ap.add_argument("--max-delay", type=float, default=120)
    ap.add_argument("--dry-run", action="store_true", help="find and rank people, hover the button, send nothing, log nothing")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.who:
        ap.error("--who is required")
    if not 1 <= args.per_company <= 10:
        ap.error("--per-company must be 1-10")
    who, k = args.who.strip(), args.per_company

    if args.file:
        print(f"{add_companies(sr.read_urls(args.file, 'company'))} new companies loaded from the file")
    companies = stored_companies()
    if not companies:
        ap.error("no companies loaded yet: give --file with a CSV or JSON of LinkedIn company URLs")
    sent, exhausted = {}, set()
    for r in db.rows("SELECT company, status FROM company_people WHERE who = ?", who):
        sent[r["company"]] = sent.get(r["company"], 0) + (r["status"] in DONE)
        if r["status"] == "exhausted" and not args.rescan:
            exhausted.add(r["company"])
    todo = [c for c in companies if sent.get(c, 0) < k and c not in exhausted]
    left = args.daily_cap - sr.sent_today()
    print(f"{len(companies)} companies loaded: {len(companies) - len(todo)} done "
          f"({len(exhausted)} had too few matches), {len(todo)} to go; {max(left, 0)} of today's {args.daily_cap} left")
    if not todo or left <= 0:
        return
    kws = keywords_for(who)
    print(f"searching for: {', '.join(kws)}")
    sr.prepare_profile(args.profile)

    with sync_playwright() as p:
        ctx, page = sr.launch(p, args.profile)
        page.goto("https://www.linkedin.com/feed/")
        if any(x in page.url for x in ("/login", "/authwall", "/uas/", "/checkpoint/")):
            sr.wait_for_login("LinkedIn")
        sr.read_profile(page)
        actions, next_break, stop = 0, random.randint(4, 8), False

        for ci, company in enumerate(todo, 1):
            print(f"[{ci}/{len(todo)}] {company}")
            need = k - sent.get(company, 0)
            try:
                cards = collect(page, company, kws, sr.load_done())
            except sr.SessionLost as e:
                print(f"   session lost ({e}); stopping")
                break
            except Exception as e:
                print(f"   couldn't read people: {str(e)[:120]}")
                if any(x in str(e).lower() for x in sr.SESSION_ERRORS):
                    break
                continue
            order = rank(cards, who, kws)
            print(f"   {len(cards)} people, {len(order)} fit: " + "; ".join(cards[i]["name"] for i in order[:k + 3]))

            for r, i in enumerate(order, 1):
                if need <= 0:
                    break
                if left <= 0:
                    print(f"   daily cap reached ({args.daily_cap}); the rest waits for tomorrow")
                    stop = True
                    break
                c = cards[i]
                try:
                    page.goto(c["url"], wait_until="domcontentloaded")
                    sr.check_session(page)
                    page.locator("main").first.wait_for(timeout=15000)
                    sr.read_profile(page)
                    status = sr.connect(page, args.dry_run)
                    if status == "no_connect_option":
                        status = follow(page, sr.profile_name(page) or c["name"], args.dry_run)
                except sr.SessionLost as e:
                    print(f"   {c['name']} -> session lost ({e}); stopping")
                    stop = True
                    break
                except PWTimeout:
                    status = "timeout"
                except Exception as e:
                    if any(x in str(e).lower() for x in sr.SESSION_ERRORS):
                        print(f"   network/session error, stopping: {str(e)[:120]}")
                        stop = True
                        break
                    status = f"error: {e.__class__.__name__}"
                print(f"   #{r} {c['name']} -> {status}")
                if status == "weekly_limit":
                    stop = True
                    break
                if not args.dry_run:
                    log(company, who, c, r, status)
                need -= status in DONE
                left -= status in sr.REACHED or status.startswith("dry_run")
                actions += 1
                if actions == next_break:
                    secs = random.uniform(180, 480)
                    print(f"   taking a {secs / 60:.1f} min break")
                    sr.idle_wait(page, secs, secs)
                    next_break += random.randint(4, 8)
                else:
                    sr.idle_wait(page, args.min_delay, args.max_delay)
            if stop:
                break
            if need > 0:  # every candidate tried: don't scan this company again for this "who" (--rescan does)
                print(f"   only found {k - need} of {k} for this company")
                if not args.dry_run:
                    log(company, who, {"url": "", "name": "", "text": ""}, 0, "exhausted", people=False)
        ctx.close()


def selftest():
    g = globals()  # works whether run as __main__ or imported
    g["ai_json"] = lambda prompt: None  # offline: word-overlap fallback
    assert keywords_for("CTO / CEO or founder") == ["CTO", "CEO", "founder"]
    cards = [{"text": "Ann\nProduction Engineer | Lean"}, {"text": "Bob\nCo-Founder & CEO at X"}, {"text": "Cy\nCTO"}]
    assert rank(cards, "CTO / CEO / founder", ["CTO", "CEO", "founder"]) in ([1, 2], [2, 1])
    g["ai_json"] = lambda prompt: {"ranked": [2, 2, 9, "x", 0]}
    assert rank(cards, "x", []) == [2, 0]
    assert sr.urls_in("https://www.linkedin.com/in/kathrinholzfurtner?miniProfileUrn=urn") == \
        ["https://www.linkedin.com/in/kathrinholzfurtner/"]
    import sqlite3
    real, db._conn = db._conn, sqlite3.connect(":memory:", isolation_level=None)
    try:
        db._conn.row_factory = sqlite3.Row
        db._conn.executescript(db.SCHEMA)
        urls = ["https://www.linkedin.com/company/b/", "https://www.linkedin.com/company/a/"]
        assert add_companies(urls) == 2 and add_companies(urls + ["https://www.linkedin.com/company/c/"]) == 1
        assert stored_companies() == [*urls, "https://www.linkedin.com/company/c/"]  # file order, nothing twice
    finally:
        db._conn = real
    print("selftest ok")


if __name__ == "__main__":
    main()
