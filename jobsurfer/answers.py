"""Answers to application-form questions, shared by every apply bot.

Order: the user's own answer (questions table, filled in on the dashboard) -> fixed rules from profile.json ->
Groq with the candidate record (the resume until one is built) + profile. When the AI can't answer it says why; the question is then saved for the user
(dashboard -> Questions) and every bot uses their answer from then on.
"""
import functools
import random
import urllib.error
import json
import re
import time
import urllib.request

from jobsurfer import HOME, db, env, knowledge, profile

PHONE = env("PHONE")  # no phone set -> phone questions count as unknown and go to the user
# Groq's free tier (Dec 2026): each model allows 1000 requests/day and 8000 tokens/min (input + output). A 429 is
# nearly always the per-minute token cap (building a profile uses ~5000): the model is skipped for as long as Groq's
# retry-after says. Any other error falls through to the next model.
MODELS = ("openai/gpt-oss-120b", "openai/gpt-oss-20b")  # qwen/qwen3.8-27b invents experience ("3 years of Python")
CREDENTIAL = re.compile(r"certifi|licen[cs]|registered (with|pharmacist|nurse)|membership|member id", re.I)
# Asking applicants to pay is a classic scam: never answered, so the form is dropped and the question goes to the user.
FEE = re.compile(r"\b(fees?|deposit|refundable|registration (charge|amount)|security (amount|money)|training charges?"
                 r"|pay (an?|the|any|some) (amount|fee|charge))\b", re.I)
LANG_LEVEL = {"native": r"^native", "fluent": r"^(professional|fluent|full|advanced|proficient)",
              "basic": r"^(conversational|basic|elementary|limited|beginner|intermediate)"}
_cooldown = {}  # model -> time its 429 wears off; skipped until then instead of waiting on it every question


def norm_q(q):
    """Same question despite '*', '0/20' counters, punctuation, case or spacing."""
    q = re.sub(r"\d+\s*(/|of)\s*\d+(\s*characters)?\s*$", "", q.strip(), flags=re.I)
    return " ".join(re.sub(r"[^a-z0-9]+", " ", q.lower()).split())


# ---------------- years of experience ----------------
NOT_A_SKILL = {"of", "total", "work", "working", "relevant", "professional", "overall", "industry", "prior", "years", "full",
               "time", "hands", "on", "in"}


# words a total-experience question is made of; any other word means it asks about something in particular
TOTAL_WORDS = NOT_A_SKILL | set("how many much what is are your the do you have a an please enter mention specify state share "
                                "number no of experience exp year yrs so far till date now currently all together".split())


def asks_total(q):
    return set(re.findall(r"[a-z]+", re.sub(r"\([^)]*\)", " ", q.lower()))) <= TOTAL_WORDS


def is_years(q):
    return bool(re.search(r"how many years|\byears?\b.*experience|experience.*\byears?\b", q, re.I | re.S))


def skill_phrases(q):
    """The skills a years-of-experience question names; empty when it asks for total experience."""
    ql = re.sub(r"\([^)]*\)", " ", q.lower()).strip(" \t\n*?:.")
    m = (re.search(r"experience\s+(?:do you have\s+)?(?:in|with|using|of|on)\s+(.+)$", ql)
         or re.search(r"\byears?\s+(?:of\s+)?(.+?)\s+experience", ql))
    if not m:
        return []
    parts = (p.strip(" *?:.") for p in re.split(r",|&|\band\b", m[1]))
    return [p for p in parts if p and not set(re.findall(r"[a-z]+", p)) <= NOT_A_SKILL]


def record_rule(q, kind, opts, value):
    """List a rule's answer with the questions (recomputed on every use), never over one the user typed."""
    bank_record(q, kind, opts, answer=value, source="rule")
    db.run("UPDATE questions SET answer = ?, answered_by = 'rule' WHERE key = ? AND "
           "(TRIM(COALESCE(answer, '')) = '' OR answered_by IN ('rule', 'AI', 'AI (per job)'))", value, norm_q(q))


# ---------------- question bank ----------------
def bank_answer(q, opts=()):
    """The user's answer for q, matched to one of opts when the field has options."""
    r = db.rows("SELECT answer, answered_by FROM questions WHERE key = ? AND TRIM(COALESCE(answer, '')) != ''", norm_q(q))
    # rule answers are worked out again each time; AI years answers may follow the older "1 or 0" rule
    # AI answers written for one job are only listed, so the user can turn them into their own
    if not r or r[0]["answered_by"] in ("rule", "AI (per job)") or (r[0]["answered_by"] == "AI" and is_years(q)):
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
    """Save a question no one could answer, with the AI's reason if it gave one (smart_answer puts it on job)."""
    bank_record(q, kind, opts, job.get("site", ""), job.get("url", ""), reason=job.get("why", {}).get(norm_q(q)))


# ---------------- Groq ----------------
@functools.cache
def _pdf_text(path, mtime):
    from pypdf import PdfReader
    return "\n".join(pg.extract_text() or "" for pg in PdfReader(path).pages).strip()


def pdf_text(pdf):
    return _pdf_text(str(pdf), pdf.stat().st_mtime)


def ai_json(prompt, pdfs=(), models=MODELS, timeout=60):
    """Generate JSON with bounded retries, backoff and model fallback."""
    key = env("GROQ_API_KEY")
    if not key:
        return None

    pdfs = [pdfs] if hasattr(pdfs, "read_bytes") else pdfs
    files = "".join(
        f"=== File: {pdf.name} ===\n{pdf_text(pdf)}\n\n"
        for pdf in pdfs
    )

    models = tuple(models)
    disabled = set()
    max_attempts = 6
    base_delay = 2
    max_delay = 120

    for attempt in range(max_attempts):
        for model in models:
            if model in disabled or time.time() < _cooldown.get(model, 0):
                continue

            body = {
                "model": model,
                "reasoning_effort": "low",
                "messages": [
                    {"role": "system",
                     "content": "Reply with one valid JSON object and nothing else."},
                    {"role": "user", "content": files + prompt}
                ]
            }

            req = urllib.request.Request(
                "https://api.groq.com/openai/v1/chat/completions",
                data=json.dumps(body).encode(),
                headers={
                    "Content-Type": "application/json",
                    "Authorization": f"Bearer {key}",
                    "User-Agent": "jobsurfer"
                }
            )

            try:
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    response = json.load(r)

                choice = response["choices"][0]
                text = (choice["message"].get("content") or "").strip()

                if choice.get("finish_reason") == "length":
                    raise ValueError("Response truncated")

                try:
                    result = json.loads(text)
                except ValueError:
                    result = json.loads(
                        text[text.find("{"):text.rfind("}") + 1]
                    )

                if not isinstance(result, dict):
                    raise ValueError("Expected a JSON object")

                return result

            except urllib.error.HTTPError as e:
                if e.code in (401, 403):
                    print(f"     Groq authentication failed: HTTP {e.code}")
                    return None

                if e.code == 429:
                    try:
                        delay = float(e.headers.get("Retry-After") or 60)
                    except (ValueError, TypeError):
                        delay = 60

                    _cooldown[model] = time.time() + max(1, delay)

                elif e.code not in (408, 409, 425) and not 500 <= e.code < 600:
                    disabled.add(model)

                print(f"     [Attempt {attempt + 1}/{max_attempts}] "
                      f"{model}: HTTP {e.code}")

            except (ValueError, KeyError, IndexError, TypeError,
                    urllib.error.URLError, TimeoutError, OSError) as e:
                print(f"     [Attempt {attempt + 1}/{max_attempts}] "
                      f"{model}: {e}")

        remaining = [m for m in models if m not in disabled]

        if not remaining or attempt == max_attempts - 1:
            break

        backoff = min(max_delay, base_delay * (2 ** attempt))
        jitter = random.uniform(0, backoff * 0.25)

        cooldown = min(
            max(0, _cooldown.get(m, 0) - time.time())
            for m in remaining
        )

        delay = max(backoff + jitter, cooldown)

        if delay > max_delay:
            print("     Groq cooldown exceeds retry limit.")
            return None

        print(f"     Retrying in {delay:.1f}s...")
        time.sleep(delay)

    print("     Groq retry attempts exhausted.")
    return None


AI_PROMPT = """You are filling in a job application form for the candidate described below.
{record}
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
  specific skill) come ONLY from the candidate record and the answers above. If neither shows it, answer honestly negative ("No",
  "0", or the lowest option). Never invent experience, credentials or numbers. Years in a specific skill: "{years}" if
  the record shows that skill (synonyms count), else "0".
- The job description describes the employer, never the candidate. Questions about what the candidate sells, their
  clients, revenue, targets, deals or accounts managed get "None", "0", the lowest option or a "not applicable / skip"
  option unless the record shows such work. Never copy such facts from the job description.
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
    """Ask the AI once; the answer is listed with the questions. Generic ones are reused without AI, job-specific ones not.
    No answer -> None, with the AI's reason left in job["why"] for bank_unknown."""
    why = job.setdefault("why", {})
    choices = [o for o in opts if o and not re.match(r"select( an)? option", o, re.I)]
    record, years = knowledge.read(), profile.load().get("experience_years")
    reply = ai_json(AI_PROMPT.format(
        record=("Candidate record:\n" + json.dumps(record, ensure_ascii=False)) if record else
               "The resume above is the candidate record.",
        years=num(years) if years is not None else "1", facts=facts(), title=job.get("title", ""), company=job.get("company", ""), desc=(job.get("desc") or "")[:6000],
        q=q, kind=kind, opts=("Options: " + " | ".join(choices) + "\n") if choices else ""),
        () if record else HOME / profile.resume_for(job.get("title", "")))
    if reply is None:
        why[norm_q(q)] = "The AI was unavailable (no Groq key, quota or network)."
        return None
    a = str(reply.get("answer") or "").strip() if isinstance(reply, dict) else ""
    if not a or a.lower() in ("null", "none"):
        why[norm_q(q)] = str(reply.get("needs_user") or "The AI couldn't answer from your resume and profile.")[:300]
        return None
    if choices:
        low = [o.lower().strip() for o in choices]
        if a.lower() not in low:
            why[norm_q(q)] = f"The AI's answer {a[:60]!r} isn't one of the options."
            return None
        a = choices[low.index(a.lower())]
    if CREDENTIAL.search(q) and re.match(r"yes\b", a, re.I):
        why[norm_q(q)] = "Asks about a certification or licence: confirm it yourself."
        return None  # second check: never claim a credential, even if the model does
    print(f"     [ai{' per-job' if reply.get('job_specific') else ''}] {q[:60]!r} -> {a[:70]!r}")
    # every AI answer is listed with the questions (the latest one, never over the user's own) for the user to change
    source = "AI (per job)" if reply.get("job_specific") and not is_years(q) else "AI"
    bank_record(q, kind, opts, job.get("site", ""), job.get("url", ""), answer=a, source=source)
    db.run("UPDATE questions SET answer = ?, answered_by = ? WHERE key = ? AND answered_by IN ('AI', 'AI (per job)')",
           a, source, norm_q(q))
    if reply.get("job_specific"):  # and logged per job
        db.insert("ai_answers", {"time": db.now(), "site": job.get("site", ""), "job": f"{job.get('title', '')} @ {job.get('company', '')}",
                                 "question": q, "answer": a, "job_url": job.get("url", "")})
    return a


def smart_answer(q, kind, opts=(), job=None):
    """Bank -> rules -> the AI. None = unknown; the caller saves it with bank_unknown()."""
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
    """The user's answer or a fixed rule from profile.json; None if neither knows (the AI's turn)."""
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
    asked = skill_phrases(q) if is_years(q) else []
    if asked and p.get("experience_years") is not None:  # a skill in the record counts as the total experience
        have = knowledge.skills()
        if not all(knowledge.skill_key(s) in have for s in asked):
            return None  # not listed under this name -> the AI (it knows synonyms)
        n = p["experience_years"]
        value = years_option(opts, n) if choice else num(n)
        if value is not None:
            record_rule(q, kind, opts, value)
        return value
    if re.search(r"how many years|years of (work )?experience|experience (do you have|in years)|(total|relevant|work) (work )?experience"
                 r"|experience\W*\(?in years", ql) and p.get("experience_years") is not None:
        if not asks_total(q):
            return None  # "experience as a Salesforce developer" and the like -> the AI, never the total by default
        n = p["experience_years"]
        value = years_option(opts, n) if choice else num(n)
        if value is not None:
            record_rule(q, kind, opts, value)
        return value
    if kind in ("text", "typeahead") and re.search(r"\b(city|location|where are you (based|located)|current location)\b", ql):
        return p.get("location", {}).get("city") or None
    return None


def selftest():
    """Rules against a small profile and a throwaway database (no AI)."""
    import tempfile
    from pathlib import Path
    tmp = Path(tempfile.mkdtemp())
    real_path, real_db, real_record = profile.PATH, db.DB, knowledge.PATH
    profile.PATH, db.DB, db._conn = tmp / "profile.json", tmp / "t.db", None
    knowledge.PATH = tmp / "candidate.json"
    knowledge.save({**knowledge.EMPTY, "skills": [{"name": n} for n in ("Python", "React", "Node.js")]})
    profile.PATH.write_text(json.dumps({
        "location": {"city": "Faridabad", "country": "India"}, "experience_years": 1, "notice_days": 0,
        "salary": {"currency": "INR", "current": 0, "expected": 350000},
        "languages": {"English": "fluent", "Hindi": "native"}, "tracks": []}))
    try:
        assert answer("How many years of experience do you have with Python?*", "text") == "1"  # a listed skill -> total years
        assert answer("How many years of work experience do you have with Python?*", "text") == "1"
        assert answer("How many years of Python experience do you have?", "text") == "1"
        assert answer("Years of experience using Python & React", "select", ["0", "1"]) == "1"
        assert answer("Years of experience with nodejs", "text") == "1"
        assert answer("Years of experience with Python and Revit", "text") is None  # one unlisted -> the AI
        assert answer("How many years of Salesforce experience do you have?", "text") is None
        for q in ("How many years of experience do you have working with Salesforce?",
                  "How many years of experience do you have as a Salesforce developer?",
                  "How many years have you worked with Salesforce?",
                  "Relevant work experience in the Salesforce ecosystem (in years)"):
            assert answer(q, "text") is None, q  # an unrecognised wording never gets the total -> the AI
        for q in ("How many years of experience do you have?", "Total years of relevant work experience",
                  "How many years of work experience do you have? *", "Experience (in years)"):
            assert answer(q, "text") == "1", q
        assert skill_phrases("What is your total work experience? (in years)") == []
        assert skill_phrases("How many years of experience do you have?") == []
        assert skill_phrases("Total years of relevant experience") == []
        assert answer("What is your total work experience? (in years)*", "text") == "1"
        assert answer("Total years of experience", "select", ["Select", "0", "1", "2-3"]) == "1"
        assert answer("Years of experience in sales", "select", ["0", "1"]) is None  # a skill -> the AI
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
        assert answer("Are you comfortable commuting?", "select", ["Select an option", "Yes", "No"]) is None  # -> the AI
        job = {"title": "x"}
        assert smart_answer("Are you ok with a minimal commitment fee (fully refunded)?", "radio", ["Yes", "No"], job) is None
        assert "scam" in job["why"][norm_q("Are you ok with a minimal commitment fee (fully refunded)?")]
        assert FEE.search("Are you ready to pay a registration fee of Rs 999?") and not FEE.search("performance-based stipend")
        q = "Are you CPC certified?*"
        assert answer(q, "radio", ["Yes", "No"]) is None
        bank_unknown(q, "radio", ["Yes", "No"], {"site": "Naukri", "url": "u1", "why": {norm_q(q): "Not in profile."}})
        bank_record("are you CPC  certified ?", "radio", ["Yes", "No"], "LinkedIn", "u2")  # same question
        r = db.rows("SELECT * FROM questions WHERE answered_by IS NOT 'rule'")  # rule answers are listed too
        assert len(r) == 1 and r[0]["times_seen"] == 2 and r[0]["options"] == "Yes | No" and r[0]["reason"] == "Not in profile."
        db.run("UPDATE questions SET answer = 'no', answered_by = 'you' WHERE key = ?", norm_q(q))
        assert answer("Are you CPC certified?", "radio", ["Yes", "No"]) == "No"  # the user's answer beats every rule
        assert answer("Are you CPC certified?", "radio", ["Certified", "Not yet"]) is None  # doesn't fit these options
        bank_record(q, "radio", ["Yes", "No"], answer="Yes", source="AI")  # never overwrites the user's answer
        assert db.rows("SELECT answer FROM questions WHERE key = ?", norm_q(q))[0]["answer"] == "no"

        def row(question):
            return db.rows("SELECT answer, answered_by FROM questions WHERE key = ?", norm_q(question))[0]

        py = "How many years of Python experience do you have?"
        assert row(py) == {"answer": "1", "answered_by": "rule"}  # listed with the other questions
        profile.PATH.write_text(profile.PATH.read_text().replace('"experience_years": 1', '"experience_years": 2'))
        profile._cache["mtime"] = None
        assert answer(py, "text") == "2" and row(py)["answer"] == "2"  # follows the profile
        db.run("UPDATE questions SET answer = '5', answered_by = 'you' WHERE key = ?", norm_q(py))
        assert answer(py, "text") == "5" and row(py) == {"answer": "5", "answered_by": "you"}
        bank_record("Years of experience in Revit", "text", answer="1", source="AI")
        assert answer("Years of experience in Revit", "text") is None  # made under the old rule: ignored
        bank_record("Years of experience with React", "text", answer="0", source="AI")
        assert answer("Years of experience with React", "text") == "2"
        assert row("Years of experience with React") == {"answer": "2", "answered_by": "rule"}
        bank_record("Are you ok with shifts?", "text", answer="Yes", source="AI")
        assert answer("Are you ok with shifts?", "text") == "Yes"

        g, calls = globals(), []
        real_ai = g["ai_json"]
        try:
            g["ai_json"] = lambda prompt, pdfs=(), **k: (calls.append((prompt, pdfs)), {"answer": "0", "job_specific": False})[1]
            q = "Years of experience in AutoCAD"
            assert ai_answer(q, "text", (), {"title": "x"}) == "0"
            assert "Node.js" in calls[0][0] and not calls[0][1]  # the record, not the resume
            assert '"2"' in calls[0][0] and row(q) == {"answer": "0", "answered_by": "AI"}  # listed, so the user can change it
            assert answer(q, "text") is None  # a years answer from the AI is still not reused

            reply = {"answer": "I like Acme", "job_specific": True}
            g["ai_json"] = lambda prompt, pdfs=(), **k: reply
            why = "Why this company?"
            ai_answer(why, "textarea", (), {"title": "x"})
            assert row(why) == {"answer": "I like Acme", "answered_by": "AI (per job)"} and answer(why, "textarea") is None
            reply["answer"] = "I like Globex"
            ai_answer(why, "textarea", (), {"title": "y"})
            assert row(why)["answer"] == "I like Globex"  # shows the latest one
            db.run("UPDATE questions SET answer = 'my own', answered_by = 'you' WHERE key = ?", norm_q(why))
            assert answer(why, "textarea") == "my own"  # edited by the user: used everywhere
            ai_answer(why, "textarea", (), {"title": "z"})
            assert row(why) == {"answer": "my own", "answered_by": "you"}
            g["ai_json"] = lambda prompt, pdfs=(), **k: (calls.append((prompt, pdfs)), {"answer": "0", "job_specific": False})[1]
            knowledge.PATH.unlink()
            ai_answer("Why us?", "textarea", (), {"title": "x"})
            assert calls[1][1].name == "resume.pdf"  # no record yet: the resume as before
        finally:
            g["ai_json"] = real_ai
    finally:
        profile.PATH, db.DB, db._conn, knowledge.PATH = real_path, real_db, None, real_record
        profile._cache["mtime"] = None
    print("answers selftest ok")


if __name__ == "__main__":
    selftest()
