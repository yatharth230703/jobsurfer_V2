"""`jobsurfer profile`: a few questions + the resume(s) -> Groq -> HOME/profile.json, then open it for editing.

Groq writes the search keywords (tracks), the title filter and the home-area place names; the questions fill in the
facts forms ask about (salary, notice, languages...). LinkedIn location ids come from LinkedIn's own public lookup.
"""
import json
import os
import re
import subprocess
import sys
import time
import urllib.parse as up
import urllib.request

from jobsurfer import HOME, answers, env, knowledge, profile
from jobsurfer.linkedin import own_profile

WORLD_GEO = "92000000"
JOB_TYPES = ["full-time", "part-time", "internship", "contract", "freelance"]

SYSTEM_PROMPT = """You build a job-search campaign for one candidate. Inputs: their resume(s) (the text of each PDF, each
preceded by its file name) and their answers to an intake form (below). Bots will search LinkedIn, Naukri and Wellfound
with your job titles and accept or reject every job by its title, so precise titles matter more than prose.

1. Read the candidate honestly: degree and field, seniority, industries touched, hard skills, tools, soft strengths.
   Never credit them with experience, licences or skills the resume doesn't show.

2. Group target roles into 6-10 TRACKS of 10-25 search queries each, best fit first; aim for 100-150 queries in
   total. Breadth wins: each query only finds the few jobs posted under that exact title. Split their field into its
   specialities (pharmacy -> pharmacovigilance, regulatory affairs, QA/QC, clinical research, medical coding, hospital
   and pharmacy operations, pharma sales) and pair business functions with their industry (healthcare business
   development, healthcare consulting, healthtech customer success). Give every track a fit level:
   - core: directly backed by their degree or experience.
   - adjacent: the same industry in a business function, or the same function in another industry.
   - stretch: roles any industry hires their transferable skills for (operations, founder's office, growth,
     research, assistant roles...). Only if open_to_other_fields is true.
   Also make tracks for the roles they list under "wants" (even if the resume is thin there), and none for "avoid".
   Respect job_types (e.g. freelance roles only if freelance is wanted).
   A track whose roles fit one resume better than the others names that resume's file name; otherwise use the main one.

3. search_queries: real job titles as recruiters post them, 2-4 words. Use the level words recruiters use for the
   candidate's seniority (fresher / under 2 years: Trainee, Intern, Associate, Executive, Analyst, Assistant; never
   Senior, Lead, Head). Add an industry word only to disambiguate a generic title ("QA Executive pharma").
   No Boolean operators, no near-duplicates (plurals, reordered words) anywhere in the list.

4. title_words (per track): lowercase word stems that the titles of jobs in this track contain, matched at word
   starts, e.g. "pharma", "clinical", "copywrit", "business development", "growth". EVERY search query of the track
   must contain at least one of them. Never use bare level words (associate, intern, executive, assistant, analyst
   alone): they would let unrelated titles like "Legal Associate" through.

5. title_exclude: lowercase words that reject a job title: seniority above theirs ("senior", "sr", "lead", "manager",
   "head", "director", "principal", "vp", "5+"); roles that share words with their field but need a qualification they
   lack (for a pharmacy graduate: doctor, nurse, mbbs, scientist); job families they can't do (software, engineer,
   developer for a non-technical candidate); anything under "avoid". Never exclude words of the candidate's own
   field or degree (a pharmacy graduate keeps pharmacist, clinical, pharma). No word here may appear in any search query
   unless title_allow covers it.
   title_allow: junior titles that contain an excluded word, e.g. "chief of staff", "content manager"; only for
   titles in your search queries.

6. post_terms (per track): 3-6 short terms (a role or a skill) to find LinkedIn posts by people hiring, at most two
   "quoted phrases" each, no OR / AND / parentheses, e.g. "content writer", copywriter, "QA executive".
   skill_post_terms: 6-15 such terms for skills or tools posts mention instead of titles (Canva, "cold outreach").

7. home_area: the metro area around their city as job sites name it.
   - name: short label, e.g. "Delhi NCR", "Greater Berlin".
   - metro_search: the shortest common name of the metro area, which LinkedIn's location search turns into its
     "Greater ... Area" entry: "Delhi" for New Delhi or Gurugram, "Berlin", "Bay Area" for San Jose. Never the
     candidate's exact city name when a shorter metro name exists.
   - places: lowercase names of every city/district within commuting distance as they appear in job locations,
     including the city itself (e.g. delhi, new delhi, gurugram, gurgaon, noida, faridabad, ghaziabad).
   - naukri: Naukri's location name for that metro if the country is India (e.g. "delhi ncr"), else "".

8. summary: 1-2 sentences on who the candidate is and what they are aiming for. name: their full name.

Intake answers:
{intake}

Reply as JSON:
{{"name": str, "summary": str,
  "tracks": [{{"name": str, "fit": "core"|"adjacent"|"stretch", "resume": str, "search_queries": [str],
              "title_words": [str], "post_terms": [str]}}],
  "title_exclude": [str], "title_allow": [str], "skill_post_terms": [str],
  "home_area": {{"name": str, "metro_search": str, "places": [str], "naukri": str}}}}"""

REPAIR_PROMPT = """These search queries fail your own title filter (no title_words match, or an excluded word without
a title_allow entry), so the bots would skip every job they find: {bad}
Fix it: add title words or title_allow entries, or replace those queries. Reply with the complete corrected JSON in the
same format as before.
Your previous JSON:
{prev}"""


# ---------------- asking ----------------
def ask(text, default=""):
    a = input(f"{text}{f' [{default}]' if default != '' else ''}: ").strip()
    return a or str(default)


def ask_yes(text, default=True):
    while True:
        a = ask(text + " (y/n)", "y" if default else "n").lower()
        if a in ("y", "yes", "n", "no"):
            return a.startswith("y")


def ask_num(text, default=0):
    while True:
        a = ask(text, default).replace(",", "")
        try:
            return float(a)
        except ValueError:
            print("  a number, please")


def ask_pick(text, options, default=1):
    print(text)
    for i, o in enumerate(options, 1):
        print(f"  {i}. {o}")
    while True:
        a = ask("Number", default)
        if a.isdigit() and 1 <= int(a) <= len(options):
            return int(a) - 1


def questions():
    """The intake form. Answers go into profile.json; all but these never leave the computer except to Groq."""
    print("\nA few questions about the jobs you want (Enter keeps the [default]).\n")
    q = {}
    q["country"] = ask("1. Which country do you live in?")
    q["city"] = ask("   Which city?")
    q["work_mode"] = ["onsite", "remote", "both"][ask_pick("2. Where do you want to work?",
                                                           ["Near where I live", "Remote only", "Both"], 3)]
    q["remote_scope"] = ["country", "worldwide"][ask_pick("3. Remote jobs from companies:", [
        f"in {q['country']} only", "anywhere in the world"], 2)] if q["work_mode"] != "onsite" else ""
    q["relocate_to"] = [c.strip() for c in ask("4. Would you move for a job? Cities, comma-separated (Enter = no)").split(",") if c.strip()]
    q["work_authorized"] = ask_yes(f"5. Are you legally allowed to work in {q['country']}?")
    q["needs_sponsorship"] = ask_yes("   Would you need visa sponsorship?", False)
    q["experience_years"] = ask_num("6. Years of total work experience (internships count, e.g. 0.5)", 0)
    q["currency"] = ask("7. Salary currency", "INR" if q["country"].lower() == "india" else "USD").upper()
    q["current_salary"] = ask_num("8. Current yearly salary (0 if not working)", 0)
    q["expected_salary"] = ask_num("9. Expected yearly salary", 0)
    q["notice_days"] = int(ask_num("10. Days of notice before you can start (0 = immediately)", 0))
    picked = ask("11. Job types, comma-separated numbers: " + ", ".join(f"{i}. {t}" for i, t in enumerate(JOB_TYPES, 1)), "1,3")
    q["job_types"] = [JOB_TYPES[int(n) - 1] for n in re.findall(r"\d", picked) if 1 <= int(n) <= len(JOB_TYPES)] or ["full-time"]
    q["open_to_other_fields"] = ask_yes("12. Open to roles outside your field of study/experience?")
    q["wants"] = ask("13. Roles or industries you especially want (optional)")
    q["avoid"] = ask("14. Roles or industries to avoid (optional)")
    langs = ask("15. Languages and level (native / fluent / basic), e.g. English: fluent, Hindi: native")
    q["languages"] = {k.strip().title(): v.strip().lower() for k, v in re.findall(r"([^:,]+):\s*(native|fluent|basic)", langs, re.I)}
    q["notes"] = ask("16. Anything forms should know? e.g. \"fine with night shifts and travel\" (optional)")
    return q


# ---------------- LinkedIn location ids ----------------
def geo_lookup(text, types="POPULATED_PLACE,ADMIN_DIVISION_2,MARKET_AREA"):
    """[(id, name)] from LinkedIn's public location typeahead (the one its logged-out job search uses)."""
    url = ("https://www.linkedin.com/jobs-guest/api/typeaheadHits?typeaheadType=GEO&"
           + up.urlencode({"geoTypes": types, "query": text}))
    for wait in (5, 15, 30, None):  # LinkedIn rate-limits this public lookup (429) in short bursts
        try:
            with urllib.request.urlopen(urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"}), timeout=20) as r:
                return [(h["id"], h["displayName"]) for h in json.load(r)]
        except Exception as e:
            if getattr(e, "code", None) != 429 or wait is None:
                print(f"  (LinkedIn location lookup failed for {text!r}: {e})")
                return []
            time.sleep(wait)


def pick_geo(city, metro):
    hits = list(dict.fromkeys(geo_lookup(metro)[:4] + geo_lookup(city)[:4]))  # metro areas first, no repeats
    if not hits:
        g = ask(f"LinkedIn location id for {city} (open a LinkedIn job search for it; the URL has geoId=...)")
        return g, city
    best = next((i for i, (_, n) in enumerate(hits) if "area" in n.lower()), 0)
    i = ask_pick(f"Which LinkedIn location covers the jobs near {city}?", [n for _, n in hits], best + 1)
    return hits[i]


# ---------------- building ----------------
def build(q, pdfs):
    intake = {k: v for k, v in q.items()}
    intake["resumes"] = [f.name for f in pdfs]
    print(f"\nAsking the AI (Groq) to build your search from {', '.join(f.name for f in pdfs)} (can take a minute)...")
    prompt = SYSTEM_PROMPT.format(intake=json.dumps(intake, indent=1, ensure_ascii=False))
    g = answers.ai_json(prompt, pdfs, timeout=300)
    if not isinstance(g, dict) or not g.get("tracks"):
        raise SystemExit("The AI didn't return a usable profile. Check the Groq key, then run `jobsurfer profile` again.")
    areas = make_areas(q, g.get("home_area") or {})
    p = assemble(q, g, [f.name for f in pdfs], areas)
    bad = profile.validate(p, [f.name for f in pdfs])
    if bad:
        print(f"Fixing {len(bad)} search queries that the title filter would reject...")
        g2 = answers.ai_json(REPAIR_PROMPT.format(bad=bad, prev=json.dumps(g, ensure_ascii=False)), (), timeout=300)
        if isinstance(g2, dict) and g2.get("tracks"):
            p2 = assemble(q, g2, [f.name for f in pdfs], areas)
            bad2 = profile.validate(p2, [f.name for f in pdfs])
            if len(bad2) < len(bad):
                p, bad = p2, bad2
    for t in p["tracks"]:  # whatever still fails would find jobs only to skip them all
        t["search_queries"] = [s for s in t["search_queries"] if s not in bad]
    if bad:
        print(f"Dropped {len(bad)} queries the title filter rejects: {', '.join(bad)}")
    return p


def make_areas(q, home):
    """Search areas: the home metro, each relocation city, then remote (LinkedIn ids looked up live)."""
    geo_country = geo_lookup(q["country"], "COUNTRY_REGION")[:1]
    areas = []
    if q["work_mode"] != "remote":
        gid, gname = pick_geo(q["city"], home.get("metro_search") or q["city"])
        places = sorted({p.lower() for p in home.get("places", [])} | {q["city"].lower()})
        areas.append({"name": home.get("name") or gname, "linkedin_geo": gid, "naukri": home.get("naukri", ""), "places": places})
    for city in q["relocate_to"]:
        hit = geo_lookup(city)[:1]
        if hit:
            print(f"  {city} -> LinkedIn location {hit[0][1]}")
        areas.append({"name": city, "linkedin_geo": hit[0][0] if hit else "", "naukri": city.lower() if q["country"].lower() == "india" else "",
                      "places": [city.lower()]})
    if q["work_mode"] != "onsite":
        areas.append({"name": "remote", "remote": True,
                      "linkedin_geo": geo_country[0][0] if q["remote_scope"] == "country" and geo_country else WORLD_GEO})
    return areas


def assemble(q, g, pdf_names, areas):
    main = "resume.pdf" if "resume.pdf" in pdf_names else pdf_names[0]
    return {
        "name": g.get("name", ""), "summary": g.get("summary", ""), "resume": main,
        "location": {"country": q["country"], "city": q["city"]}, "areas": areas,
        "experience_years": q["experience_years"],
        "salary": {"currency": q["currency"], "current": q["current_salary"], "expected": q["expected_salary"]},
        "notice_days": q["notice_days"], "job_types": q["job_types"], "work_authorized": q["work_authorized"],
        "needs_sponsorship": q["needs_sponsorship"], "languages": q["languages"],
        "open_to_other_fields": q["open_to_other_fields"], "wants": q["wants"], "avoid": q["avoid"], "notes": q["notes"],
        "tracks": [{"name": t.get("name", ""), "fit": t.get("fit", ""), "resume": t.get("resume") or main, "on": True,
                    "search_queries": t.get("search_queries", []), "title_words": t.get("title_words", []),
                    "post_terms": t.get("post_terms", [])} for t in g["tracks"]],
        "title_exclude": g.get("title_exclude", []), "title_allow": g.get("title_allow", []),
        "skill_post_terms": g.get("skill_post_terms", []),
    }


def open_for_editing(path):
    if sys.platform == "win32":
        subprocess.Popen(["notepad", str(path)])
    else:
        subprocess.run(["open", "-t", str(path)])


def build_record():
    own_profile.refresh()
    knowledge.save(knowledge.build())
    print(f"Saved {knowledge.PATH}: check it on `jobsurfer dashboard` -> Profile & key.")


def refresh_record():
    """build_record, but an existing record (the user may have edited it) is only replaced if they say so."""
    if knowledge.PATH.exists() and not ask_yes(f"Rebuild {knowledge.PATH.name} too? Your edits to it would be replaced", False):
        return
    build_record()


def run(argv=()):
    if "--knowledge" in argv:  # rebuild only the candidate record; profile.json stays as it is
        return build_record()
    if profile.PATH.exists() and not ask_yes(f"{profile.PATH} exists. Build a new one (the old one is kept as profile.old.json)?", False):
        return
    pdfs = sorted(HOME.glob("*.pdf"))
    while not pdfs:
        print(f"Put your resume PDF(s) in {HOME} (several are fine, e.g. one per kind of role).")
        os.startfile(HOME) if sys.platform == "win32" else subprocess.run(["open", str(HOME)])
        input("Press Enter when they're there...")
        pdfs = sorted(HOME.glob("*.pdf"))
    if not env("GROQ_API_KEY"):
        raise SystemExit("Building your search keywords needs a (free) Groq key: rerun `jobsurfer init` and add one.")
    saved = HOME / "intake.json"  # the answers, kept even if building fails, so a rerun needn't ask again
    if saved.exists() and ask_yes(f"Reuse the answers you gave last time ({saved.name})?"):
        q = json.loads(saved.read_text(encoding="utf-8"))
    else:
        q = questions()
        saved.write_text(json.dumps(q, indent=2, ensure_ascii=False), encoding="utf-8")
    p = build(q, pdfs)
    if profile.PATH.exists():
        profile.PATH.replace(profile.PATH.with_name("profile.old.json"))
    profile.PATH.write_text(json.dumps(p, indent=2, ensure_ascii=False), encoding="utf-8")
    n = sum(len(t["search_queries"]) for t in p["tracks"])
    print(f"\nSaved {profile.PATH}: {len(p['tracks'])} tracks, {n} job searches.")
    for t in p["tracks"]:
        print(f"  [{t['fit']:8}] {t['name']} ({len(t['search_queries'])}): {', '.join(t['search_queries'][:4])}...")
    try:
        refresh_record()
    except SystemExit as e:  # the profile is saved; the record can be built later
        print(f"{e}\nRun `jobsurfer profile --knowledge` to try again.")
    print('Opening it now: edit anything, set "on": false on a track to skip it, save. Bots pick up changes on their own.')
    open_for_editing(profile.PATH)
