"""The candidate record, HOME/candidate.json: what the user has studied, done and knows.

Built from every HOME/*.pdf (resumes) plus HOME/knowledge/*.pdf (e.g. LinkedIn's "Save to PDF" of their own profile).
The fit check and form answers read it instead of the resume. Facts from the user's profile.json stay there.
"""


import copy
import json
import re

from jobsurfer import HOME, answers

PATH = HOME / "candidate.json"
EMPTY = {"summary": None, "email": None, "links": [], "achievements": [], "publications": [], "positions": [],
         "education": [], "work": [], "projects": [], "skills": [], "certifications": []}
# list name -> (the fields that identify an item, the shape of one item)
ITEMS = {
    "education": (("degree", "institute"),
                  {"degree": None, "field": None, "institute": None, "start": None, "end": None, "grade": None}),
    "work": (("title", "company"), {"title": None, "company": None, "start": None, "end": None, "skills": [], "highlights": []}),
    "projects": (("name",), {"name": None, "skills": [], "outcome": None}),
    "skills": (("name",), {"name": None, "evidence": []}),
}
PROMPT = """The text below is part of a candidate's resume or LinkedIn profile. Copy what it states into this JSON shape:
{shape}
Rules:
- Report only what this text states. Use null (or an empty list) for anything it doesn't say. Never infer or invent
  skills, dates, employers or numbers.
- skills: one entry for EVERY individual language, framework, library, tool or technique named anywhere. For a line such as
  "Languages: Python, Java" list Python and Java, never the heading.
- work: every job, internship or research post, with its dates; its skills are the tools its own text names. Club,
  society and college roles go in positions, not work, even when listed under Experience. Being a student is not a job.
- publications: every paper or article, with where it appeared. positions: every position of responsibility (club,
  society or college roles). achievements: awards, ranks and other wins. Leave none of these out.
- links: full web addresses only.
- summary: one or two sentences from an About or summary section, if there is one.
Text:
{text}"""


def sources():
    extra = HOME / "knowledge"  # linkedin.txt (linkedin/own_profile.py) and any PDFs the user adds
    return sorted(HOME.glob("*.pdf")) + sorted(extra.glob("*.pdf")) + sorted(extra.glob("*.txt"))


def tidy(text, links):
    """One space between words, no blank lines (fewer tokens), then the web addresses behind the file's links."""
    text = "\n".join(line for line in (" ".join(l.split()) for l in text.splitlines()) if line)
    urls = list(dict.fromkeys(u for u in links if u))
    return text + ("\nLinks in this file: " + " ".join(urls) if text and urls else "")


def document_text(pdf):
    """The file's text and links. Resumes are read by layout, so a date stays on the line of the job it belongs to."""
    # ponytail: files in knowledge/ (LinkedIn's two-column export) are read in stream order, as layout would interleave
    # the columns; a two-column resume has that problem too -> detect columns if one shows up
    if pdf.suffix == ".txt":
        return tidy(pdf.read_text(encoding="utf-8"), [])
    from pypdf import PdfReader
    reader = PdfReader(pdf)
    mode = {} if pdf.parent.name == "knowledge" else {"extraction_mode": "layout"}
    links = [a.get_object().get("/A", {}).get("/URI") for page in reader.pages for a in page.get("/Annots") or []]
    return tidy("\n".join(page.extract_text(**mode) or "" for page in reader.pages), links)


# a record key -> what in the text shows there should be something for it
MENTIONS = {"certifications": r"certification", "projects": r"^projects\b", "publications": r"^publications?\b|published",
            "positions": r"positions? of responsibility|\bpresident\b|\bsecretary\b", "summary": r"^about$",
            "work": r"experience", "skills": r"^skills\b|technical proficiency"}


def skipped(text, reply):
    """Keys the text clearly has something for but the reply left empty (the model drops sections now and then)."""
    return [k for k, rx in MENTIONS.items() if not reply.get(k) and re.search(rx, text, re.I | re.M)]


def chunks(text, size=9000):
    """text in pieces of at most size characters, broken at line ends where a line fits."""
    out = [""]
    for line in text.splitlines(keepends=True):
        while line:
            piece, line = line[:size], line[size:]
            if len(out[-1]) + len(piece) > size:
                out.append("")
            out[-1] += piece
    return [c for c in out if c]


def _text(v):
    """v as a stripped string (the AI writes years and grades as numbers too), or None."""
    if isinstance(v, (int, float)) and not isinstance(v, bool):
        return str(v)
    return v.strip() or None if isinstance(v, str) else None


def _entry(v):
    """A line of a plain list; the AI often sends {"title": ..., "organization": ...} instead of one string."""
    if isinstance(v, dict):
        return ", ".join(s for s in map(_text, v.values()) if s) or None
    return _text(v)


def _strings(old, new):
    """old plus the strings in new it doesn't have yet (case ignored)."""
    out = list(old)
    seen = {s.lower() for s in out}
    for s in map(_entry, new) if isinstance(new, list) else []:
        if s and s.strip() and s.lower() not in seen:
            seen.add(s.lower())
            out.append(s)
    return out


def _fill(target, part, shape):
    """Merge part into target, field by field as shape says: lists grow, a filled value is never overwritten."""
    for k, blank in shape.items():
        if isinstance(blank, list):
            target[k] = _strings(target.get(k) or [], part.get(k))
        else:
            target[k] = target.get(k) or _text(part.get(k))


def _month(v):
    """'July 2024' and 'Jul 2024' -> 'jul2024'."""
    v = str(v or "").lower()
    m = re.search(r"([a-z]{3})[a-z]*\.?\s*(\d{4})", v)
    return m[1] + m[2] if m else ("present" if "present" in v else None)


def _words(v):
    return {w for w in re.findall(r"[a-z]+", str(v or "").lower()) if len(w) >= 4}


def _same(name, a, b):
    """The same job or degree worded differently by two documents. Skills and projects match by name only."""
    if name == "work":
        dates = [(_month(i.get("start")), _month(i.get("end"))) for i in (a, b)]
        if dates[0] != dates[1] or None in dates[0] or not _words(a.get("title")) & _words(b.get("title")):
            return False
        x, y = (re.sub(r"[^a-z]", "", str(i.get("company") or "").lower()) for i in (a, b))
        return bool(x and y and (x.startswith(y) or y.startswith(x) or _words(a.get("company")) & _words(b.get("company"))))
    if name == "education":
        x, y = (re.split(r"[(,]", str(i.get("institute") or "").lower())[0].strip() for i in (a, b))
        degrees = [str(i.get("degree") or "").lower()[:1] for i in (a, b)]  # B(achelor), M(aster), ...
        years = [re.findall(r"\d{4}", str(i.get("end") or "")) for i in (a, b)]
        return bool(x and x == y and degrees[0] and degrees[0] == degrees[1] and (not all(years) or years[0] == years[1]))
    return False


def merge(record, part):
    """A new record holding both; anything in part of the wrong type is ignored."""
    out = copy.deepcopy(record)
    if not isinstance(part, dict):
        return out
    _fill(out, part, {k: v for k, v in EMPTY.items() if k not in ITEMS})
    out["links"] = [u for u in out["links"] if "." in u and " " not in u]  # "LinkedIn" is a link's label, not a link
    for name, (keys, shape) in ITEMS.items():
        def ident(item):
            return tuple(str(item.get(k) or "").strip().lower() for k in keys)
        index = {ident(i): i for i in out[name]}
        for item in part.get(name) if isinstance(part.get(name), list) else []:
            if name == "skills" and isinstance(item, str):
                item = {"name": item}
            if not isinstance(item, dict) or not any(ident(item)):
                continue
            target = index.get(ident(item)) or next((i for i in out[name] if _same(name, i, item)), None)
            if target is None:
                target = copy.deepcopy(shape)
                _fill(target, item, shape)
                if any(ident(target)):
                    out[name].append(target)
                    index[ident(target)] = target
            else:
                _fill(target, item, shape)
    return out


def _str_list(v):
    return isinstance(v, list) and all(isinstance(s, str) for s in v)


def valid(obj):
    """The fixed keys with the right types (hand edits on the dashboard are checked with this)."""
    if not isinstance(obj, dict) or set(obj) != set(EMPTY):
        return False
    if not all(obj[k] is None or isinstance(obj[k], str) for k in ("summary", "email")):
        return False
    if not all(_str_list(obj[k]) for k in ("links", "achievements", "publications", "positions", "certifications")):
        return False
    for name, (_, shape) in ITEMS.items():
        if not isinstance(obj[name], list):
            return False
        for item in obj[name]:
            if not isinstance(item, dict):
                return False
            if any(k in item and not _str_list(item[k]) for k, blank in shape.items() if isinstance(blank, list)):
                return False
    return all(isinstance(s.get("name"), str) for s in obj["skills"])


def build():
    """A fresh record from the PDFs, one AI call per chunk. SystemExit (nothing written) if anything fails."""
    texts = []
    for pdf in sources():
        try:
            text = document_text(pdf)
        except Exception as e:
            raise SystemExit(f"Couldn't read {pdf.name}: {e}")
        if text.strip():
            texts.append(f"=== File: {pdf.name} ===\n{text}\n")
        else:
            print(f"{pdf.name} has no text (a scanned image?); left out.")
    if not texts:
        raise SystemExit("No readable PDF text, so no candidate record was built.")
    shape = {**EMPTY, **{name: [item] for name, (_, item) in ITEMS.items()}}
    parts = chunks("\n".join(texts))
    record = copy.deepcopy(EMPTY)
    for i, text in enumerate(parts, 1):
        print(f"Reading your documents for the candidate record ({i}/{len(parts)})...")
        reply = answers.ai_json(PROMPT.format(shape=json.dumps(shape), text=text), timeout=300)
        if not isinstance(reply, dict):
            raise SystemExit("The AI didn't answer (check the Groq key and quota); the candidate record is unchanged.")
        record = merge(record, reply)
        if missed := skipped(text, reply):
            print(f"  asking again, the first answer had no {', '.join(missed)}...")
            record = merge(record, answers.ai_json(PROMPT.format(shape=json.dumps(shape), text=text), timeout=300))
    if record == EMPTY:
        raise SystemExit("The AI found nothing in your documents; the candidate record is unchanged.")
    return record


def save(record):
    if not valid(record):
        raise ValueError("not a candidate record (same keys, lists of the same shape)")
    PATH.parent.mkdir(parents=True, exist_ok=True)
    if PATH.exists():
        PATH.replace(PATH.with_name("candidate.old.json"))
    PATH.write_text(json.dumps(record, indent=2, ensure_ascii=False), encoding="utf-8")


def read():
    """The record, or None if there is none or it doesn't parse."""
    try:
        record = json.loads(PATH.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return record if valid(record) else None


def skill_key(s):
    return re.sub(r"[\s._-]+", "", s.lower())


def skills():
    """Every skill the record names, including those listed under a job or project."""
    r = read() or EMPTY
    names = [s["name"] for s in r["skills"]] + [n for item in r["work"] + r["projects"] for n in item.get("skills", [])]
    return {skill_key(n) for n in names}


def selftest():
    import tempfile
    from pathlib import Path

    from jobsurfer import answers, intake
    from jobsurfer.linkedin import own_profile

    assert all(len(c) <= 20 for c in chunks("aaaa\n" * 10 + "b" * 50, 20))
    assert "".join(chunks("x\ny\nz", 2)).replace("\n", "") == "xyz"
    before = copy.deepcopy(EMPTY)
    a = merge(EMPTY, {"summary": "first", "skills": [{"name": "Python", "evidence": ["job"]}],
                      "work": [{"title": "DE", "company": "Acme", "start": "2024", "skills": ["SQL"]}]})
    b = merge(a, {"summary": "second", "email": "a@b.c", "skills": [{"name": "python", "evidence": ["project"]}],
                  "work": [{"title": "de", "company": "ACME", "end": "2026", "skills": ["SQL", "Kafka"]}]})
    assert b["summary"] == "first" and b["email"] == "a@b.c" and valid(b)
    assert len(b["skills"]) == 1 and b["skills"][0]["evidence"] == ["job", "project"]
    assert len(b["work"]) == 1 and b["work"][0]["end"] == "2026" and b["work"][0]["skills"] == ["SQL", "Kafka"]
    assert EMPTY == before and a["work"][0]["end"] is None  # merge never mutates its inputs
    extra = merge(a, {"publications": ["A paper, IEEE 2026"], "positions": ["President, Club"]})  # their own slots
    assert extra["publications"] == ["A paper, IEEE 2026"] and extra["positions"] == ["President, Club"] and valid(extra)
    obj = merge(a, {"positions": [{"title": "President", "organization": "Club", "year": 2024, "x": None}, {}]})
    assert obj["positions"] == ["President, Club, 2024"] and valid(obj)  # the AI often sends objects for these
    rule = PROMPT[PROMPT.index("- work:"):PROMPT.index("- publications:")]
    assert "leadership" not in rule and "positions, not work" in rule and "student is not a job" in rule

    def job(title, company, start, end):
        return {"title": title, "company": company, "start": start, "end": end}

    def count(name, *items):
        return len(merge(EMPTY, {name: list(items)})[name])

    # the resume and LinkedIn word the same job differently
    assert count("work", job("Research Intern", "IIT Delhi", "July 2024", "Oct 2024"),
                 job("Research Intern", "Indian Institute of Technology, Delhi", "Jul 2024", "Oct 2024")) == 1
    assert count("work", job("AI Marketing Intern", "NewNative X LabLabAI", "Feb 2025", "Apr 2025"),
                 job("AI Agent Engineering Intern", "New Native", "Feb 2025", "Apr 2025")) == 1
    assert count("work", job("President", "Game Theory Society", "Aug 2024", "Aug 2025"),
                 job("Joint Secretary", "Literary Society", "Aug 2024", "Aug 2025")) == 2
    assert count("work", job("Research Intern", "IIT Delhi", "July 2024", "Oct 2024"),
                 job("Research Intern", "IIT Delhi Labs", "Jan 2023", "Mar 2023")) == 2
    school = {"degree": "B.Tech", "institute": "Delhi Technological University, New Delhi", "end": "2026"}
    other = {"degree": "Bachelor of Technology", "institute": "Delhi Technological University (Formerly DCE)", "end": "Present"}
    assert count("education", school, other) == 1
    assert count("education", school, {**other, "degree": "M.Tech"}) == 2
    assert merge(a, None) == a and merge(a, {"skills": [3, ["Go"]], "work": "x", "unknown": 1}) == a
    assert [s["name"] for s in merge(a, {"skills": ["Go", "python"]})["skills"]] == ["Python", "Go"]  # plain strings count
    got = merge(EMPTY, {"links": ["LinkedIn", "Link", "https://x.dev/me", "github.com/me"]})["links"]
    assert got == ["https://x.dev/me", "github.com/me"]  # a link's label is not a link
    assert tidy("A\t\tB    (2025)  \n\n\n\tC", ["https://a.b", "https://a.b", None]) == "A B (2025)\nC\nLinks in this file: https://a.b"
    assert tidy("  ", []) == ""
    assert all(w in PROMPT for w in ("never the heading", "research", "publications", "positions"))
    assert skipped("Certifications\nX\nAbout\nY", {"certifications": [], "summary": "s"}) == ["certifications"]
    assert skipped("nothing of the sort", {}) == [] and "About" in PROMPT
    n = merge(a, {"work": [{"title": "QA", "skills": "SQL", "start": 2024}], "links": [None, True],
                  "education": [{"degree": "B.Tech", "grade": 8.5}]})
    assert valid(n) and n["work"][1]["start"] == "2024" and n["education"][0]["grade"] == "8.5" and n["links"] == []
    assert not valid({**EMPTY, "skills": ["Python"]}) and not valid({"summary": None}) and valid(EMPTY)
    assert not valid({**EMPTY, "work": [{"title": "x", "skills": "SQL"}]}) and not valid(None)
    assert skill_key("Node.js") == skill_key("nodejs") and skill_key("C++") != skill_key("C")

    g = globals()
    folder, real_home = Path(tempfile.mkdtemp()), g["HOME"]
    (folder / "knowledge").mkdir()
    for name in ("resume.pdf", "knowledge/linkedin.txt", "knowledge/extra.pdf", "notes.txt"):
        (folder / name).write_text("Asha   Rao\n\nGo")
    try:
        g["HOME"] = folder
        assert [p.name for p in sources()] == ["resume.pdf", "extra.pdf", "linkedin.txt"]
        assert document_text(folder / "knowledge" / "linkedin.txt") == "Asha Rao\nGo"
    finally:
        g["HOME"] = real_home

    saved = {k: g[k] for k in ("PATH", "sources", "document_text")}
    real_ai, real_refresh, read_profiles = answers.ai_json, own_profile.refresh, []
    tmp, calls, replies = Path(tempfile.mkdtemp()), [], []
    try:
        g["PATH"], g["sources"] = tmp / "candidate.json", lambda: [tmp / "resume.pdf"]
        answers.ai_json = lambda prompt, *a, **k: (calls.append(prompt), replies.pop(0))[1]

        def fails():
            try:
                save(build())
            except SystemExit:
                return True
            return False

        save(a)
        g["document_text"] = lambda pdf: ""  # image-only PDF
        assert fails() and not calls and read() == a
        g["document_text"] = lambda pdf: ("line of resume\n" * 900)  # two chunks
        replies[:] = [{"summary": "s"}, None]
        assert fails() and len(calls) == 2 and read() == a
        replies[:] = [{}, {}]  # nothing found: keep the old record
        assert fails() and read() == a
        replies[:] = [{"skills": [{"name": "Go"}]}, {"skills": [{"name": "Rust"}], "projects": [{"name": "p", "skills": ["Zig"]}]}]
        own_profile.refresh = lambda: read_profiles.append(1)  # no browser in tests
        intake.run(["--knowledge"])
        assert read_profiles == [1]  # LinkedIn is read before the record is built
        assert skills() == {"go", "rust", "zig"} and json.loads((tmp / "candidate.old.json").read_text()) == a
        try:
            save({"summary": 1})
            raise AssertionError("saved an invalid record")
        except ValueError:
            pass
        real_ask, built = intake.ask_yes, []
        real_build = intake.build_record
        try:
            intake.build_record = lambda: built.append(1)
            intake.ask_yes = lambda text, default=True: default  # Enter
            intake.refresh_record()
            assert not built  # an existing (maybe hand-edited) record is kept unless the user says yes
            intake.ask_yes = lambda text, default=True: True
            intake.refresh_record()
            PATH.unlink()
            intake.ask_yes = None  # nothing to lose: no question
            intake.refresh_record()
            assert len(built) == 2
        finally:
            intake.ask_yes, intake.build_record = real_ask, real_build
        g["document_text"] = lambda pdf: "Certifications\nCloud cert"
        replies[:] = [{"skills": ["Go"]}, {"certifications": ["Cloud cert"]}]  # a section skipped: asked once more
        got = build()
        assert got["certifications"] == ["Cloud cert"] and [s["name"] for s in got["skills"]] == ["Go"] and not replies
        PATH.write_text("{broken")
        assert read() is None and skills() == set()
    finally:
        g.update(saved)
        answers.ai_json, own_profile.refresh = real_ai, real_refresh
    print("knowledge selftest ok")


if __name__ == "__main__":
    from jobsurfer import knowledge  # run as a script this file is a second copy; test the one other modules import
    knowledge.selftest()
