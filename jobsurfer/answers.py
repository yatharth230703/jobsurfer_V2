"""Answers to application-form questions, shared by every apply bot.

Order: the user's own answer (questions table, filled in on the dashboard) -> fixed rules from profile.json ->
Gemini with the resume + profile. When Gemini can't answer it says why; the question is then saved for the user
(dashboard -> Questions) and every bot uses their answer from then on.
"""
import base64
import json
import re
import time
import urllib.request

from jobsurfer import HOME, db, env, profile

PHONE = env("PHONE")  # no phone set -> phone questions count as unknown and go to the user
# Tried in order; 429 (quota) skips a model for 10 min, 503/404 falls through. As of Dec 2026 the free tier serves
# gemini-4-hydrogen; the bigger Gemini 4 / 3.1 Pro models answer 429 and gemini-2.5-pro 404.
FLASH = ("gemini-4-hydrogen", "gemini-2.5-flash", "gemini-flash-latest", "gemini-flash-lite-latest")
PRO = ("gemini-4-hydrogen", "gemini-3.1-pro-preview", "gemini-pro-latest", "gemini-2.5-flash")  # one-off: building the profile
CREDENTIAL = re.compile(r"certifi|licen[cs]|registered (with|pharmacist|nurse)|membership|member id", re.I)
# Asking applicants to pay is a classic scam: never answered, so the form is dropped and the question goes to the user.
FEE = re.compile(r"\b(fees?|deposit|refundable|registration (charge|amount)|security (amount|money)|training charges?"
                 r"|pay (an?|the|any|some) (amount|fee|charge))\b", re.I)
LANG_LEVEL = {"native": r"^native", "fluent": r"^(professional|fluent|full|advanced|proficient)",
              "basic": r"^(conversational|basic|elementary|limited|beginner|intermediate)"}
_cooldown = {}  # model -> time it returned 429; skipped for 10 min instead of waiting on it every question


def norm_q(q):
    """Same question despite '*', '0/20' counters, punctuation, case or spacing."""
    q = re.sub(r"\d+\s*(/|of)\s*\d+(\s*characters)?\s*$", "", q.strip(), flags=re.I)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", q.lower()).split())


# ---------------- question bank ----------------
def bank_answer(q, opts=()):
    """The user's answer for q, matched to one of opts when the field has options."""
    r = db.rows("SELECT answer FROM questions WHERE key = ? AND TRIM(COALESCE(answer, '')) != ''", norm_q(q))
    if not r:
        return None
    a = r[0]["answer"].strip()
    if not opts:
        return a
    low = [o.lower().strip() for o in opts]
    if a.lower() in low:
        return opts[low.index(a.lower())]
    starts = [o for o, l in zip(opts, low) if re.match(re.escape(a.lower()) + r"(?![a-z0-9])", l)]  # "1" -> "1 year", not "10"
    return starts[0] if len(starts) == 1 else None  # answer doesn't fit these options -> treated as unknown


def bank_record(q, kind, opts=(), site="", job_url="", answer=None, source="", reason=None):
    """Add a question (no answer = for the user to fill in), or bump its count; fills a blank answer if given one."""
    opts = " | ".join(o for o in opts if o and not re.match(r"select( an)? option", o, re.I))
    db.insert("questions", {"key": norm_q(q), "question": q.strip(), "answer": answer, "kind": kind, "options": opts or None,
                            "site": site, "times_seen": 1, "last_seen": db.now(), "example_job": job_url,
                            "answered_by": source or None, "reason": reason},
              """ON CONFLICT (key) DO UPDATE SET times_seen = times_seen + 1, last_seen = excluded.last_seen,
                 options = COALESCE(options, excluded.options), reason = COALESCE(excluded.reason, reason),
                 answered_by = CASE WHEN TRIM(COALESCE(answer, '')) = '' AND excluded.answer IS NOT NULL
                                    THEN excluded.answered_by ELSE answered_by END,
                 answer = CASE WHEN TRIM(COALESCE(answer, '')) = '' THEN excluded.answer ELSE answer END""")


def bank_unknown(q, kind, opts, job):
    """Save a question no one could answer, with Gemini's reason if it gave one (smart_answer puts it on job)."""
    bank_record(q, kind, opts, job.get("site", ""), job.get("url", ""), reason=job.get("why", {}).get(norm_q(q)))


# ---------------- Gemini ----------------
def gemini_json(prompt, pdfs=(), models=FLASH, timeout=40):
    """Gemini with the PDFs inline (each labelled with its file name); the parsed JSON reply, or None if all failed."""
    key = env("GEMINI_API_KEY")
    if not key:
        return None
    pdfs = [pdfs] if hasattr(pdfs, "read_bytes") else pdfs
    parts = []
    for pdf in pdfs:
        parts += [{"text": f"File: {pdf.name}"},
                  {"inline_data": {"mime_type": "application/pdf", "data": base64.b64encode(pdf.read_bytes()).decode()}}]
    body = {"contents": [{"parts": parts + [{"text": prompt}]}], "generationConfig": {"responseMimeType": "application/json"}}
    for attempt in range(2):
        for model in models:  # 503 "high demand" is common; fall through to the next model
            if time.time() - _cooldown.get(model, 0) < 600:
                continue
            req = urllib.request.Request(
                f"https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent",
                data=json.dumps(body).encode(), headers={"Content-Type": "application/json", "x-goog-api-key": key})
            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    out = json.load(r)["candidates"][0]["content"]["parts"]
                return json.loads("".join(p.get("text", "") for p in out if not p.get("thought")))
            except Exception as e:
                if getattr(e, "code", None) == 429:
                    _cooldown[model] = time.time()
                print(f"     gemini {model} failed: {str(e)[:80]}")
        time.sleep(15)
    return None


AI_PROMPT = """You are filling in a job application form for the candidate whose resume is attached.
Candidate's own answers about themselves (trust these over anything you infer):
{facts}

Job: {title} at {company}
Job description:
{desc}

Form question: {q}
Field type: {kind}
{opts}
Rules:
- Facts (degrees, certifications, licences, tools, skills, employers, sales or revenue numbers, years of experience in a
  specific skill) come ONLY from the resume and the answers above. If neither shows it, answer honestly negative ("No",
  "0", or the lowest option). Never invent experience, credentials or numbers. Years in a specific skill: "1" if the
  resume shows internship or project work in it, else "0".
- The job description describes the employer, never the candidate. Questions about what the candidate sells, their
  clients, revenue, targets, deals or accounts managed get "None", "0", the lowest option or a "not applicable / skip"
  option unless the resume shows such work. Never copy such facts from the job description.
- You may infer obvious facts (e.g. the state from the city, a salary in another unit from the yearly figure).
- Preferences and availability (relocation, shifts, travel, field work, working days, commute, joining date, work
  authorisation, job type): answer from the candidate's answers above. If they don't settle it, answer null.
- Personal details neither source gives and you can't infer (gender, date of birth, ID or member numbers, links,
  references, reasons for gaps): answer null.
- With options, the answer must be exactly one of the option texts. A number question ("how many", "rate out of 10")
  gets digits only. Short factual questions get a few words. Open questions ("why", "describe", "tell us") get a first-
  person answer of 50-100 words (or the length the question asks for): plain text, no greeting, no placeholders.
- job_specific is true when the answer mentions or depends on this company or role, false when the same answer would
  fit any job.
- needs_user: when the answer is null, one short sentence telling the candidate what you need from them
  (e.g. "Your gender isn't in your profile."); otherwise null.
Reply as JSON: {{"answer": string or null, "job_specific": true or false, "needs_user": string or null}}"""

FACT_KEYS = ("location", "experience_years", "salary", "notice_days", "job_types", "work_authorized",
             "needs_sponsorship", "languages", "notes")


def facts():
    p = profile.load()
    return json.dumps({k: p[k] for k in FACT_KEYS if k in p}, ensure_ascii=False)


def ai_answer(q, kind, opts, job):
    """Ask Gemini once; generic answers go into the bank (reused without AI), job-specific ones only to ai_answers.
    No answer -> None, with Gemini's reason left in job["why"] for bank_unknown."""
    why = job.setdefault("why", {})
    choices = [o for o in opts if o and not re.match(r"select( an)? option", o, re.I)]
    reply = gemini_json(AI_PROMPT.format(
        facts=facts(), title=job.get("title", ""), company=job.get("company", ""), desc=(job.get("desc") or "")[:6000],
        q=q, kind=kind, opts=("Options: " + " | ".join(choices) + "\n") if choices else ""),
        HOME / profile.resume_for(job.get("title", "")))
    if reply is None:
        why[norm_q(q)] = "Gemini was unavailable (no key, quota or network)."
        return None
    a = str(reply.get("answer") or "").strip() if isinstance(reply, dict) else ""
    if not a or a.lower() in ("null", "none"):
        why[norm_q(q)] = str(reply.get("needs_user") or "Gemini couldn't answer from your resume and profile.")[:300]
        return None
    if choices:
        low = [o.lower().strip() for o in choices]
        if a.lower() not in low:
            why[norm_q(q)] = f"Gemini's answer {a[:60]!r} isn't one of the options."
            return None
        a = choices[low.index(a.lower())]
    if CREDENTIAL.search(q) and re.match(r"yes\b", a, re.I):
        why[norm_q(q)] = "Asks about a certification or licence: confirm it yourself."
        return None  # second check: never claim a credential, even if the model does
    print(f"     [gemini{' per-job' if reply.get('job_specific') else ''}] {q[:60]!r} -> {a[:70]!r}")
    if reply.get("job_specific"):
        db.insert("ai_answers", {"time": db.now(), "site": job.get("site", ""), "job": f"{job.get('title', '')} @ {job.get('company', '')}",
                                 "question": q, "answer": a, "job_url": job.get("url", "")})
    else:
        bank_record(q, kind, opts, job.get("site", ""), job.get("url", ""), answer=a, source="Gemini")
    return a


def smart_answer(q, kind, opts=(), job=None):
    """Bank -> rules -> Gemini. None = unknown; the caller saves it with bank_unknown()."""
    a = answer(q, kind, opts)
    if a is None and FEE.search(q):
        print(f"     !! asks the applicant to pay money, left unanswered: {q[:80]!r}")
        if job is not None:
            job.setdefault("why", {})[norm_q(q)] = "Asks you to pay money, a common scam sign."
        return None
    if a is None and job is not None:
        a = ai_answer(q, kind, opts, job)
    return a


# ---------------- fixed rules ----------------
def years_option(opts, n):
    """The option that contains n years: "1", "1 year", "0-2", "less than 2", "5+"."""
    for o in opts:
        if [float(x) for x in re.findall(r"\d+(?:\.\d+)?", o)] == [n] and not re.search(r"less|under|more|above|\+", o, re.I):
            return o
    for o in opts:
        m = re.search(r"(\d+)\s*(?:-|to)\s*(\d+)", o)
        if m and int(m[1]) <= n <= int(m[2]):
            return o
        m = re.search(r"(?:less than|under|below)\s*(\d+)", o, re.I)
        if m and n < int(m[1]):
            return o
        m = re.search(r"(\d+)\s*\+|(?:more than|above|over)\s*(\d+)", o, re.I)
        if m and n >= int(m[1] or m[2]):
            return o
    return None


def money(q, amount, currency):
    """A yearly amount in the unit the question asks for: lakhs (LPA), per month, or per year."""
    if currency.upper() == "INR" and re.search(r"lakh|lpa|lacs?\b", q, re.I):
        return f"{amount / 100000:g}"
    if re.search(r"month", q, re.I):
        return str(int(round(amount / 12, -2)))
    return str(int(amount))


def num(n):
    return f"{n:g}"


def answer(q, kind, opts=()):
    """The user's answer or a fixed rule from profile.json; None if neither knows (Gemini's turn)."""
    banked = bank_answer(q, opts)
    if banked is not None:
        return banked
    p = profile.load()
    ql = q.lower()
    choice = kind in ("select", "radio")
    sal = p.get("salary", {})

    def pick(pattern):
        return next((o for o in opts if re.search(pattern, o, re.I)), None)

    if re.search(r"notice period|how soon can you|joining (date|time)|available to (join|start)|when can you (join|start)"
                 r"|availability to (join|start)|start date|join immediately", ql):
        days = p.get("notice_days")
        if days is not None:
            if not choice:
                return num(days)
            if days <= 15:
                hit = pick(r"immediate|^0|\b0 ?(days?|months?)|15 days or less|less than|within") or pick(r"^yes$")
                if hit:
                    return hit
    if re.search(r"current (ctc|salary|compensation|package|annual|fixed|pay)|present (ctc|salary)|last drawn", ql):
        if "current" in sal and not choice:
            return money(q, sal["current"], sal.get("currency", ""))
        return None
    if re.search(r"expect\w*\s+(\w+\s+){0,2}(ctc|salary|compensation|package|pay)|salary expect|desired (salary|pay|compensation)", ql):
        return money(q, sal["expected"], sal.get("currency", "")) if sal.get("expected") and not choice else None
    lang = re.search(r"(?:proficiency|level) (?:in|of) (?!proficiency)(\w+)", ql) or re.search(r"(\w+) (?:language )?(?:proficiency|level)\b", ql)
    if lang and choice:
        name = lang[1]
        level = next((v for k, v in p.get("languages", {}).items() if k.lower() == name), None)
        return pick(LANG_LEVEL.get(str(level).lower(), r"(?!)")) if level else None
    if kind == "text" and re.search(r"\b(phone|mobile|contact number|whatsapp)\b", ql):
        return PHONE or None
    if re.search(r"how many years|years of (work )?experience|experience (do you have|in years)|(total|relevant|work) (work )?experience"
                 r"|experience\W*\(?in years", ql) and p.get("experience_years") is not None:
        if re.search(r"experience\s+(do you have\s+)?(in|with|using|of|on)\s+(?!years?\b|total\b)\w", ql):
            return None  # "experience in Revit" is a skill question -> Gemini, not the total
        n = p["experience_years"]
        return years_option(opts, n) if choice else num(n)
    if kind in ("text", "typeahead") and re.search(r"\b(city|location|where are you (based|located)|current location)\b", ql):
        return p.get("location", {}).get("city") or None
    return None


def selftest():
    """Rules against a small profile and a throwaway database (no Gemini)."""
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.mkdtemp())
    real_path, real_db = profile.PATH, db.DB
    profile.PATH, db.DB, db._conn = tmp / "profile.json", tmp / "t.db", None
    profile.PATH.write_text(json.dumps({
        "location": {"city": "Faridabad", "country": "India"}, "experience_years": 1, "notice_days": 0,
        "salary": {"currency": "INR", "current": 0, "expected": 350000},
        "languages": {"English": "fluent", "Hindi": "native"}, "tracks": []}))
    try:
        assert answer("How many years of experience do you have with Python?*", "text") is None  # skill -> Gemini
        assert answer("What is your total work experience? (in years)*", "text") == "1"
        assert answer("Total years of experience", "select", ["Select", "0", "1", "2-3"]) == "1"
        assert answer("Years of experience in sales", "select", ["0", "1"]) is None  # a skill -> Gemini
        assert years_option(["0-2 years", "3-5 years"], 1) == "0-2 years" and years_option(["Less than 1", "1+"], 4) == "1+"
        assert years_option(["10", "1 year"], 1) == "1 year"
        assert answer("What is your current CTC?", "text") == "0"
        assert answer("Expected CTC (in LPA)", "text") == "3.5"
        assert answer("Expected salary per month", "text") == "29200"
        assert answer("What is your expected CTC?", "text") == "350000"
        assert answer("Please specify your expected monthly salary in INR.*", "text") == "29200"
        assert answer("What is your notice period?", "text") == "0"
        assert answer("What is your availability to start (in days) upon job offer?*", "text") == "0"
        assert answer("Notice period", "select", ["Select an option", "Immediate", "30 days"]) == "Immediate"
        assert answer("Can you join immediately?*", "radio", ["Yes", "No"]) == "Yes"
        assert answer("Why do you want to join us?", "textarea") is None
        lv = ["Select an option", "None", "Conversational", "Professional", "Native or bilingual"]
        assert answer("What is your level of proficiency in English?*", "select", lv) == "Professional"
        assert answer("What is your level of proficiency in Hindi?*", "select", lv) == "Native or bilingual"
        assert answer("What is your level of proficiency in Punjabi?*", "select", lv) is None
        assert answer("Current city", "text") == "Faridabad"
        assert answer("Are you comfortable commuting?", "select", ["Select an option", "Yes", "No"]) is None  # -> Gemini
        job = {"title": "x"}
        assert smart_answer("Are you ok with a minimal commitment fee (fully refunded)?", "radio", ["Yes", "No"], job) is None
        assert "scam" in job["why"][norm_q("Are you ok with a minimal commitment fee (fully refunded)?")]
        assert FEE.search("Are you ready to pay a registration fee of Rs 999?") and not FEE.search("performance-based stipend")
        q = "Are you CPC certified?*"
        assert answer(q, "radio", ["Yes", "No"]) is None
        bank_unknown(q, "radio", ["Yes", "No"], {"site": "Naukri", "url": "u1", "why": {norm_q(q): "Not in profile."}})
        bank_record("are you CPC  certified ?", "radio", ["Yes", "No"], "LinkedIn", "u2")  # same question
        r = db.rows("SELECT * FROM questions")
        assert len(r) == 1 and r[0]["times_seen"] == 2 and r[0]["options"] == "Yes | No" and r[0]["reason"] == "Not in profile."
        db.run("UPDATE questions SET answer = 'no', answered_by = 'you'")
        assert answer("Are you CPC certified?", "radio", ["Yes", "No"]) == "No"  # the user's answer beats every rule
        assert answer("Are you CPC certified?", "radio", ["Certified", "Not yet"]) is None  # doesn't fit these options
        bank_record(q, "radio", ["Yes", "No"], answer="Yes", source="Gemini")  # never overwrites the user's answer
        assert db.rows("SELECT answer FROM questions")[0]["answer"] == "no"
    finally:
        profile.PATH, db.DB, db._conn = real_path, real_db, None
        profile._cache["mtime"] = None
    print("answers selftest ok")


if __name__ == "__main__":
    selftest()
