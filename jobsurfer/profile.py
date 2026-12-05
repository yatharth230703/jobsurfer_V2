"""The user's job-search profile, HOME/profile.json: search keywords, title filter, locations and form facts.

Written by `jobsurfer profile` (questions + Groq), then edited by hand; bots re-read it whenever it changes.
Set "on": false on a track to stop searching it.
"""
import json
import re

from jobsurfer import HOME

PATH = HOME / "profile.json"
_cache = {"mtime": None}


def _kw(words):
    """Case-insensitive match of any word at a word start ("copywrit" matches "Copywriter")."""
    words = [w for w in words if w]
    return re.compile(r"(?<![a-z0-9])(" + "|".join(re.escape(w) for w in words) + r")", re.I) if words else re.compile(r"(?!)")


def load():
    try:
        mtime = PATH.stat().st_mtime
    except FileNotFoundError:
        raise SystemExit(f"No profile yet ({PATH}). Run `jobsurfer profile` first.")
    if mtime != _cache["mtime"]:
        try:
            p = json.loads(PATH.read_text(encoding="utf-8"))
        except ValueError as e:
            raise SystemExit(f"{PATH} isn't valid JSON ({e}). Fix the edit, or rerun `jobsurfer profile`.")
        tracks = on_tracks(p)
        _cache.update(mtime=mtime, p=p,
                      ok=_kw([w for t in tracks for w in t.get("title_words", [])]),
                      bad=_kw(p.get("title_exclude", [])),
                      allow=_kw(p.get("title_allow", [])),
                      routes=[(t["resume"], _kw(t.get("title_words", []))) for t in tracks
                              if t.get("resume") and t["resume"] != main_resume(p)])
    return _cache["p"]


def on_tracks(p=None):
    return [t for t in (p or load()).get("tracks", []) if t.get("on", True)]


def main_resume(p=None):
    return (p or load()).get("resume") or "resume.pdf"


def title_matches(title, words=True):
    """No excluded word and, unless words=False (the AI judges the job instead), one of the tracks' title words."""
    load()
    c = _cache
    return (not words or bool(c["ok"].search(title))) and not c["bad"].search(c["allow"].sub(" ", title))


def resume_for(title):
    """The resume of the first track with its own resume whose title words match, else the main resume."""
    load()
    return next((r for r, rx in _cache["routes"] if rx.search(title)), main_resume())


def search_queries():
    return [q for t in on_tracks() for q in t.get("search_queries", [])]


def post_terms():
    """[(cluster, term)] for the hiring-posts bot."""
    p = load()
    return [(t["name"], term) for t in on_tracks(p) for term in t.get("post_terms", [])] + \
           [("skills", term) for term in p.get("skill_post_terms", [])]


def areas():
    return load().get("areas", [])


def location_ok(loc, area):
    """A job's location fits the area it was searched in. Remote jobs fit any search if the user wants remote."""
    loc = loc.lower()
    if "remote" in loc:
        return any(a.get("remote") for a in areas())
    return not area.get("remote") and any(pl.lower() in loc for pl in area.get("places", []))


VALID_POST_TERM = re.compile(r'^(?!.*\b(OR|AND)\b)[^()]{1,60}$')


def validate(p, pdfs):
    """Clean p in place (dedupe, drop bad post terms, fix unknown resumes); return the search queries that would be
    thrown away by p's own title filter (every job they find would be skipped)."""
    seen, main = set(), p.get("resume")
    if main not in pdfs:
        p["resume"] = main = (pdfs or ["resume.pdf"])[0]
    for t in p.get("tracks", []):
        t["search_queries"] = [q for q in (" ".join(str(q).split()) for q in t.get("search_queries", []))
                               if q and q.lower() not in seen and not seen.add(q.lower())]
        t["post_terms"] = [s for s in t.get("post_terms", []) if VALID_POST_TERM.match(s) and s.count('"') in (0, 2, 4)]
        t["title_words"] = sorted({w.lower().strip() for w in t.get("title_words", []) if w.strip()})
        if t.get("resume") not in pdfs:
            t["resume"] = main
    ok = _kw([w for t in p.get("tracks", []) for w in t["title_words"]])
    bad, allow = _kw(p.get("title_exclude", [])), _kw(p.get("title_allow", []))
    return [q for t in p.get("tracks", []) for q in t["search_queries"]
            if not (ok.search(q) and not bad.search(allow.sub(" ", q)))]


def selftest():
    import tempfile
    from pathlib import Path
    global PATH
    real = PATH
    PATH = Path(tempfile.mkdtemp()) / "profile.json"
    p = {"resume": "resume.pdf", "title_exclude": ["senior", "manager", "engineer"], "title_allow": ["content manager"],
         "tracks": [{"name": "QA", "search_queries": ["QA Trainee", "qa trainee", "Test Engineer"],
                     "title_words": ["qa", "Quality "], "post_terms": ['"QA executive"', "QA OR QC"]},
                    {"name": "Content", "resume": "content.pdf", "search_queries": ["Content Manager"],
                     "title_words": ["content", "writer"], "post_terms": []},
                    {"name": "Off", "on": False, "search_queries": ["Driver"], "title_words": ["driver"]}],
         "areas": [{"name": "Delhi NCR", "places": ["delhi", "noida"]}, {"name": "remote", "remote": True}]}
    try:
        assert validate(p, ["resume.pdf", "content.pdf"]) == ["Test Engineer"]
        assert p["tracks"][0]["search_queries"] == ["QA Trainee", "Test Engineer"] and p["tracks"][0]["post_terms"] == ['"QA executive"']
        PATH.write_text(json.dumps(p))
        assert title_matches("QA Executive") and title_matches("Content Manager") and title_matches("Quality Trainee")
        assert not title_matches("Senior Content Manager") and not title_matches("Driver") and not title_matches("Legal Associate")
        assert resume_for("Content Writer") == "content.pdf" and resume_for("QA Executive") == "resume.pdf"
        assert search_queries() == ["QA Trainee", "Test Engineer", "Content Manager"]
        assert post_terms() == [("QA", '"QA executive"')]
        ncr, remote = areas()
        assert location_ok("Noida (On-site)", ncr) and location_ok("India (Remote)", ncr) and location_ok("Remote", remote)
        assert not location_ok("Mumbai (On-site)", ncr) and not location_ok("New Delhi (On-site)", remote)
    finally:
        PATH = real
        _cache["mtime"] = None
    print("profile selftest ok")


if __name__ == "__main__":
    selftest()
