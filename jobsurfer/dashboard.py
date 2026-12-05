"""`jobsurfer dashboard`: a local web page over jobsurfer.db. Answer questions, browse posts, applications and the
LinkedIn jobs to apply to by hand, edit profile.json and the Groq key. Listens on 127.0.0.1 only, on a free port;
Ctrl+C stops it."""
import json
import urllib.request
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from jobsurfer import HOME, db, env, fit, knowledge, profile

PAGE = Path(__file__).with_name("dashboard.html")


def data():
    return {
        "questions": db.rows("SELECT key, question, answer, kind, options, site, times_seen, last_seen, example_job, "
                             "answered_by, reason FROM questions ORDER BY times_seen DESC, last_seen DESC"),
        "ai_answers": db.rows("SELECT * FROM ai_answers ORDER BY time DESC LIMIT 500"),
        "jobs": db.rows("SELECT j.site, j.job_id, title, company, location, url, status, query, j.time, resume, f.reason "
                        "FROM jobs j LEFT JOIN fit_checks f ON f.site = j.site AND f.job_id = j.job_id "
                        "ORDER BY j.time DESC"),
        "match_prompt": fit.prompt(),
        "match_default": fit.DEFAULT_PROMPT,
        "external": db.rows("SELECT * FROM external_jobs ORDER BY found_on DESC"),
        "posts": db.rows("SELECT * FROM posts ORDER BY COALESCE(posted, found_on) DESC"),
        "connections": db.rows("SELECT * FROM connections ORDER BY time DESC"),
        "company_people": db.rows("SELECT company, who, url, card, rank FROM company_people"),
        "profile": json.loads(profile.PATH.read_text(encoding="utf-8")) if profile.PATH.exists() else None,
        "candidate": knowledge.read(),
        "pdfs": sorted(f.name for f in HOME.glob("*.pdf")),
        "key": ("…" + env("GROQ_API_KEY")[-4:]) if env("GROQ_API_KEY") else "",  # the page never sees the whole key
    }


def save_profile(p):
    """Write the edited profile (previous one kept as profile.old.json); returns the queries the title filter rejects."""
    if not isinstance(p, dict) or not isinstance(p.get("tracks"), list):
        raise ValueError("not a profile")
    bad = profile.validate(p, sorted(f.name for f in HOME.glob("*.pdf")))  # also tidies: dedupe, unknown resumes
    if profile.PATH.exists():
        profile.PATH.replace(profile.PATH.with_name("profile.old.json"))
    profile.PATH.write_text(json.dumps(p, indent=2, ensure_ascii=False), encoding="utf-8")
    return bad


def save_key(key):
    """Check the key against Groq, then store it in HOME/.env. Returns an error message, or None."""
    from jobsurfer.cli import set_env
    req = urllib.request.Request("https://api.groq.com/openai/v1/models",
                                 headers={"Authorization": f"Bearer {key}", "User-Agent": "jobsurfer"})
    try:
        urllib.request.urlopen(req, timeout=20).close()
    except Exception as e:
        return "Groq rejected this key." if getattr(e, "code", None) == 401 else f"Couldn't reach Groq to check it: {e}"
    set_env("GROQ_API_KEY", key)
    return None


class Handler(BaseHTTPRequestHandler):
    def send(self, code, body, ctype="application/json"):
        body = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        if self.path == "/":
            return self.send(200, PAGE.read_bytes(), "text/html; charset=utf-8")
        if self.path == "/api/data":
            return self.send(200, data())
        self.send(404, {"error": "not found"})

    def do_POST(self):
        if self.headers.get("Origin") not in (None, f"http://{self.headers.get('Host')}"):
            return self.send(403, {"error": "cross-site request"})  # other web pages can't write to the database
        try:
            req = json.loads(self.rfile.read(int(self.headers.get("Content-Length") or 0)) or b"{}")
            if self.path == "/api/answer":
                a = str(req.get("answer") or "").strip()
                cur = db.run("UPDATE questions SET answer = ?, answered_by = ? WHERE key = ?",
                             a or None, "you" if a else None, str(req["key"]))
            elif self.path == "/api/external":
                cur = db.run("UPDATE external_jobs SET applied = ? WHERE job_id = ?", int(bool(req["applied"])), str(req["job_id"]))
            elif self.path == "/api/profile":
                p = req["profile"]
                return self.send(200, {"ok": True, "bad": save_profile(p), "profile": p})
            elif self.path == "/api/candidate":
                knowledge.save(req["record"])
                return self.send(200, {"ok": True})
            elif self.path == "/api/match_prompt":
                fit.save_prompt(req["text"])
                return self.send(200, {"ok": True, "prompt": fit.prompt()})
            elif self.path == "/api/key":
                key = str(req["key"]).strip()
                err = save_key(key) if key else "Paste a key first."
                return self.send(200, {"ok": not err, "error": err, "key": "" if err else "…" + key[-4:]})
            else:
                return self.send(404, {"error": "not found"})
            self.send(200, {"ok": cur.rowcount == 1})
        except (KeyError, ValueError) as e:
            self.send(400, {"error": str(e)})

    def log_message(self, *args):
        pass  # quiet terminal


def serve(port=0):
    db.conn()  # create / import before the first request
    server = HTTPServer(("127.0.0.1", port), Handler)
    url = f"http://127.0.0.1:{server.server_port}/"
    print(f"Dashboard: {url}  (Ctrl+C to stop)")
    webbrowser.open(url)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
