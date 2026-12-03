"""Find LinkedIn posts matching a free-text goal, as a funnel: Groq writes broad keywords, Groq filters the results.

    .venv/bin/python find_posts.py --prompt "hackathons in Delhi" --searches 15
    .venv/bin/python find_posts.py --prompt "hackathons in Delhi" --within month --searches 5 --dry-run
    .venv/bin/python find_posts.py --prompt "hackathons in Delhi" --refilter   # judge posts a failed AI call left blank
    .venv/bin/python find_posts.py --selftest

1. First run of a prompt: Groq writes ~30 queries in broad/medium/narrow tiers, all with the prompt's heavy words
   -> prompts/<slug>/keywords.csv (edit it freely;
   --regen asks Groq again). Queries searched longest ago go first.
2. Each search: the browser loop from find_hiring_posts.py collects the result cards.
3. Groq judges that search's new cards against the prompt while they're still on screen, so only relevant
   posts get their link copied (3 clicks each). Rejected posts are kept too, marked "no", for auditing.
Output: the posts table, one topic per prompt (dashboard -> Posts).
"""
import argparse
import csv
import json
import random
import re
import urllib.parse as up
from datetime import datetime, timedelta

from playwright.sync_api import TimeoutError as PWTimeout, sync_playwright

from . import find_hiring_posts as fhp  # CARDS_JS, skim_results, copy_link, age_minutes, post_id, EMAILS
from . import send_request as sr

from jobsurfer import HOME, PROFILE, db
from jobsurfer.answers import ai_json

HERE = HOME / "linkedin"
PROMPTS_DIR = HERE / "prompts"
WITHIN = {"day": ('"past-24h"', 1440), "week": ('"past-week"', 10080), "month": ('"past-month"', 43200)}
JUDGE_BATCH = 8  # posts per Groq call: 8 x 1500 chars stays well under the free 8000 tokens/min

KEYWORDS_PROMPT = """You write LinkedIn post-search queries for this goal: {goal}

LinkedIn post search returns only posts containing EVERY word of the query, so each extra word narrows the results.
First weigh the goal's words:
- heavy: as few words as possible that a matching post can't do without. Usually just the company, place or event
  the goal names (e.g. Stripe); only if it names none, the core subject (e.g. hackathon).
- light: everything else, words only some matching posts use (referral, hiring, role titles, synonyms, abbreviations,
  hashtags as plain words, typical phrasing such as "can refer", "drop your resume", "DM me").
Then write queries in three groups. Every query contains the heavy words, so none is generic:
- broad (8-12 queries, 2 words): the heavy words plus exactly one light word. These catch the most posts.
- medium (10-15 queries, 3-4 words): heavy words plus one or two light words.
- narrow (6-10 queries, 4-6 words): the precise phrasing such posts use.
Example, for "referrals for data science jobs at Stripe" (heavy: Stripe):
  broad: Stripe referral | Stripe hiring | Stripe "data scientist"
  medium: Stripe referral "data scientist" | Stripe hiring ML engineer
  narrow: "can refer" Stripe data science role | Stripe referral "drop your resume" analytics
Rules: at most 2 "quoted phrases" per query; no OR, AND or parentheses.
Search ignores word order and plurals, so never repeat the same words reordered or pluralised.
Reply as JSON: {{"heavy": [string, ...], "broad": [string, ...], "medium": [string, ...], "narrow": [string, ...]}}"""

TIERS = ("broad", "medium", "narrow")

JUDGE_PROMPT = """Goal: {goal}

These LinkedIn posts were found by keyword search, so many only contain the keywords by chance.
For each post decide whether it is genuinely what the goal is looking for. Be strict.
Posts: {posts}
Reply as JSON: {{"verdicts": [{{"id": string, "relevant": true or false, "reason": "a few words"}}, ...]}}"""


def search_url(query, date_param):
    q = {"keywords": query, "datePosted": date_param, "sortBy": '"date_posted"'}
    return "https://www.linkedin.com/search/results/content/?" + up.urlencode(q)


def items(reply, key):
    """Groq sometimes drops the wrapper object and replies with the bare list."""
    return reply if isinstance(reply, list) else (reply or {}).get(key, []) if isinstance(reply, dict) else []


# ---------------- keywords ----------------
def slug(goal):
    return re.sub(r"[^a-z0-9]+", "-", goal.lower()).strip("-")[:31] or "prompt"  # 31: matches folders made by older versions


def valid_query(q):
    return (0 < len(q) <= 60 and len(q.split()) <= 7 and q.count('"') % 2 == 0 and q.count('"') <= 4
            and not re.search(r"\b(OR|AND)\b|[()]", q))


def query_key(q):
    """'Delhi hackathons' and 'hackathon delhi' search the same: compare word sets, case and plural 's' ignored."""
    return frozenset(re.sub(r"s$", "", w) for w in re.findall(r"[a-z0-9']+", q.lower()))


def clean_queries(qs):
    out, seen = [], set()
    for q in qs:
        q = " ".join(str(q).split())
        if valid_query(q) and query_key(q) not in seen:
            seen.add(query_key(q))
            out.append(q)
    return out


def tiered_queries(reply):
    """Groq's {broad: [...], medium: [...], narrow: [...]} -> [(query, tier)], cleaned and de-duplicated across tiers."""
    pairs = [(q, t) for t in TIERS for q in items(reply, t)] if isinstance(reply, dict) else [(q, "") for q in items(reply, "")]
    kept, out = set(clean_queries(q for q, _ in pairs)), []
    for q, t in pairs:
        q = " ".join(str(q).split())
        if q in kept:
            kept.discard(q)  # first tier wins
            out.append((q, t))
    return out


def load_keywords(goal, regen):
    d = PROMPTS_DIR / slug(goal)
    f = d / "keywords.csv"
    if f.exists() and not regen:
        return [r["query"] for r in csv.DictReader(open(f)) if r["query"].strip()]
    reply = ai_json(KEYWORDS_PROMPT.format(goal=goal))
    pairs = tiered_queries(reply)
    if not pairs:
        raise SystemExit("Groq returned no usable queries (check GROQ_API_KEY: rerun `jobsurfer init`)")
    d.mkdir(parents=True, exist_ok=True)
    (d / "prompt.txt").write_text(goal + "\n")
    with open(f, "w", newline="") as fh:
        w = csv.writer(fh)
        w.writerow(["query", "tier"])
        w.writerows(pairs)
    counts = ", ".join(f"{sum(t == x for _, t in pairs)} {x}" for x in TIERS)
    heavy = items(reply, "heavy") if isinstance(reply, dict) else []
    print(f"Groq wrote {len(pairs)} queries ({counts}; heavy words: {', '.join(map(str, heavy))}) -> {f.relative_to(HERE)}")
    return [q for q, _ in pairs]


def by_staleness(goal, queries):
    last = db.searched_at(slug(goal))
    queries = queries[:]
    random.shuffle(queries)
    return sorted(queries, key=lambda q: last.get(q, ""))  # never-searched first, then oldest


# ---------------- AI filter ----------------
def judge(goal, posts, ask=None):
    """posts: [{id, headline, age, text}] -> {id: ("yes"/"no", reason)}; ids Groq didn't answer are left out."""
    ask = ask or ai_json
    out = {}
    for i in range(0, len(posts), JUDGE_BATCH):
        chunk = [{"id": p["id"], "author_headline": p["headline"], "age": p["age"], "text": p["text"][:1500]}
                 for p in posts[i:i + JUDGE_BATCH]]
        reply = ask(JUDGE_PROMPT.format(goal=goal, posts=json.dumps(chunk, ensure_ascii=False)))
        ids = {p["id"] for p in chunk}
        for v in items(reply, "verdicts"):
            if isinstance(v, dict) and v.get("id") in ids:
                out[v["id"]] = ("yes" if v.get("relevant") is True else "no", str(v.get("reason", ""))[:300])
    return out


# ---------------- storage ----------------
def refilter(goal):
    todo = db.rows("SELECT id, headline, age, text FROM posts WHERE goal = ? AND COALESCE(verdict, '') = ''", slug(goal))
    print(f"{len(todo)} unjudged posts")
    verdicts = judge(goal, [{"id": r["id"], "headline": r["headline"] or "", "age": r["age"] or "", "text": r["text"] or ""}
                            for r in todo])
    for pid, (verdict, reason) in verdicts.items():
        db.run("UPDATE posts SET verdict = ?, reason = ? WHERE goal = ? AND id = ?", verdict, reason, slug(goal), pid)
    print(f"judged {len(verdicts)}, {sum(v == 'yes' for v, _ in verdicts.values())} relevant")


# ---------------- main ----------------
def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--prompt", help='what to look for, e.g. "hackathons in Delhi"')
    ap.add_argument("--profile", default=PROFILE)
    ap.add_argument("--searches", type=int, default=10)
    ap.add_argument("--scrolls", type=int, default=6, help="scroll rounds per search (~10 posts each)")
    ap.add_argument("--within", choices=WITHIN, default="week", help="LinkedIn's date-posted filter")
    ap.add_argument("--min-delay", type=float, default=15)
    ap.add_argument("--max-delay", type=float, default=60)
    ap.add_argument("--regen", action="store_true", help="ask Groq for a fresh keyword list")
    ap.add_argument("--refilter", action="store_true", help="only judge rows with an empty AI verdict; no browser")
    ap.add_argument("--dry-run", action="store_true", help="search and judge, but don't copy links or write the sheet")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if not args.prompt:
        ap.error("--prompt is required")
    goal = args.prompt.strip()
    if args.refilter:
        return refilter(goal)

    queries = load_keywords(goal, args.regen)
    date_param, max_age = WITHIN[args.within]
    known = {r["id"] for r in db.rows("SELECT id FROM posts WHERE goal = ?", slug(goal))}
    print(f"{len(queries)} queries, {len(known)} posts already saved for this prompt")
    sr.prepare_profile(args.profile)
    added = relevant = 0
    next_break = random.randint(4, 7)

    with sync_playwright() as p:
        ctx = p.chromium.launch_persistent_context(
            str(sr.LOCAL_DATA), channel="chrome", headless=False,
            args=[f"--profile-directory={args.profile}"], no_viewport=True,
            ignore_default_args=["--use-mock-keychain"],
        )
        ctx.grant_permissions(["clipboard-read", "clipboard-write"], origin="https://www.linkedin.com")
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://www.linkedin.com/feed/")
        if any(k in page.url for k in ("/login", "/authwall", "/uas/", "/checkpoint/")):
            sr.wait_for_login("LinkedIn")
        sr.read_profile(page)

        try:
            for n, query in enumerate(by_staleness(goal, queries)[: args.searches], 1):
                page.goto(search_url(query, date_param), wait_until="domcontentloaded")
                sr.check_session(page)
                try:
                    page.locator('[role=listitem][componentkey^="update-card-focus"]').first.wait_for(timeout=15000)
                except PWTimeout:
                    print(f"[{n}] {query}: no results")
                    if not args.dry_run:
                        db.log_search(slug(goal), query, 0, 0)
                    continue
                sr.pause(2, 4)
                fhp.skim_results(page, args.scrolls)
                cards = page.evaluate(fhp.CARDS_JS)
                fresh = []
                for c in cards:
                    age = fhp.age_minutes(c["stamp"])
                    if not c["text"] or age is None or age >= max_age:
                        continue
                    c["id"], c["age_min"], c["age"] = fhp.post_id(c), age, c["stamp"].split("•")[0].strip()
                    if c["id"] not in known:
                        known.add(c["id"])
                        fresh.append(c)
                verdicts = judge(goal, fresh) if fresh else {}
                kept = 0
                for c in fresh:
                    verdict, reason = verdicts.get(c["id"], ("", "Groq failed; run --refilter"))
                    mark = {"yes": "+", "no": "-"}.get(verdict, "?")
                    print(f"   {mark} {c['author']} ({c['age']}): {c['text'][:80]!r}  [{reason[:50]}]")
                    if verdict != "no":
                        kept += 1
                    if args.dry_run:
                        continue
                    link = fhp.copy_link(page, c["key"]) if verdict != "no" else ""  # unjudged: may be relevant, keep its link
                    posted = (datetime.now() - timedelta(minutes=c["age_min"])).strftime("%Y-%m-%d %H:%M")
                    db.insert("posts", {"goal": slug(goal), "id": c["id"], "found_on": db.now(), "posted": posted,
                                        "age": c["age"], "author": c["author"], "headline": c["headline"],
                                        "author_url": c["author_url"], "link": link, "text": c["text"],
                                        "emails": ", ".join(sorted(set(fhp.EMAILS.findall(c["text"])))), "query": query,
                                        "cluster": goal, "verdict": verdict, "reason": reason if verdict else ""},
                              "ON CONFLICT DO NOTHING")
                    added += 1
                    relevant += verdict == "yes"
                print(f"[{n}] {query}: {len(cards)} cards, {len(fresh)} new, {kept} kept (total relevant {relevant})")
                if not args.dry_run:
                    db.log_search(slug(goal), query, len(cards), kept)
                if n == next_break:
                    secs = random.uniform(180, 420)
                    print(f"   taking a {secs / 60:.1f} min break")
                    sr.idle_wait(page, secs, secs)
                    next_break += random.randint(4, 7)
                else:
                    sr.idle_wait(page, args.min_delay, args.max_delay)
        except sr.SessionLost as e:
            print(f"Session lost ({e}); stopping.")
        except Exception as e:
            if not any(k in str(e).lower() for k in sr.SESSION_ERRORS):
                raise
            print(f"Network/session error, stopping: {str(e)[:120]}")
        finally:
            print(f"\nDone: {added} posts added ({relevant} relevant); see `jobsurfer dashboard`.")
            ctx.close()


def selftest():
    assert slug("Hackathons happening in Delhi / NCR!") == "hackathons-happening-in-delhi-n"
    assert len(slug("x" * 80)) == 31
    good = ['hackathon', '"hackathon" Delhi', '"devfolio" "registrations open"', '#hackathon']
    bad = ['hackathon OR ideathon', '(hackathon)', '"a" "b" "c"', '"unclosed', 'one two three four five six seven eight', '']
    assert all(valid_query(q) for q in good), [q for q in good if not valid_query(q)]
    assert not any(valid_query(q) for q in bad), [q for q in bad if valid_query(q)]
    assert clean_queries(["Hackathon", "hackathon ", "  hackathon  Delhi", "Delhi hackathons", "x OR y", 7]) == \
        ["Hackathon", "hackathon Delhi", "7"]

    posts = [{"id": f"p{i}", "headline": "", "age": "1d", "text": "t"} for i in range(60)]
    calls = []
    def fake(prompt):
        chunk = json.loads(prompt.split("Posts: ", 1)[1].split("\nReply as JSON", 1)[0])
        calls.append(len(chunk))
        if len(calls) == 2:
            return None  # one failed batch -> its posts stay unjudged
        wrap = (lambda vs: vs) if len(calls) == 3 else (lambda vs: {"verdicts": vs})  # bare list must work too
        return wrap([{"id": p["id"], "relevant": int(p["id"][1:]) % 2 == 0, "reason": "r"} for p in chunk]
                    + [{"id": "intruder", "relevant": True}, "junk"])
    v = judge("goal", posts, ask=fake)
    assert calls == [8] * 7 + [4], calls
    assert items("junk", "verdicts") == [] and items(None, "queries") == []
    assert len(v) == 52 and "intruder" not in v and "p10" not in v
    assert v["p0"] == ("yes", "r") and v["p1"] == ("no", "r") and v["p50"][0] == "yes"

    assert tiered_queries({"heavy": ["Zomato"], "broad": ["Zomato referral", "Zomato hiring"],
                           "medium": ["Zomato referral SDE", "zomato  hiring"], "narrow": ["x OR y"]}) == \
        [("Zomato referral", "broad"), ("Zomato hiring", "broad"), ("Zomato referral SDE", "medium")]
    assert tiered_queries(["Zomato referral"]) == [("Zomato referral", "")]
    assert search_url("hackathon", WITHIN["week"][0]) == fhp.search_url("hackathon")  # same URL shape as the hiring bot
    print("selftest ok")


if __name__ == "__main__":
    main()
