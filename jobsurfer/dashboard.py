"""`jobsurfer dashboard`: a local web page over jobsurfer.db. Answer questions, browse posts, applications and the
LinkedIn jobs to apply to by hand. Listens on 127.0.0.1 only, on a free port; Ctrl+C stops it."""
import json
import webbrowser
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

from jobsurfer import db

PAGE = Path(__file__).with_name("dashboard.html")


def data():
    return {
        "questions": db.rows("SELECT key, question, answer, kind, options, site, times_seen, last_seen, example_job, "
                             "answered_by, reason FROM questions ORDER BY times_seen DESC, last_seen DESC"),
        "ai_answers": db.rows("SELECT * FROM ai_answers ORDER BY time DESC LIMIT 500"),
        "jobs": db.rows("SELECT site, job_id, title, company, location, url, status, query, time, resume FROM jobs "
                        "ORDER BY time DESC"),
        "external": db.rows("SELECT * FROM external_jobs ORDER BY found_on DESC"),
        "posts": db.rows("SELECT * FROM posts ORDER BY COALESCE(posted, found_on) DESC"),
        "connections": db.rows("SELECT * FROM connections ORDER BY time DESC"),
        "company_people": db.rows("SELECT company, who, url, card, rank FROM company_people"),
    }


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
