"""Job hunt tracker. Run: `flask --app app run` (dev) or `python app.py refresh` (check boards)."""
import os
import re
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime
from functools import wraps

from flask import Flask, Response, g, redirect, render_template, request, url_for

import fetchers
import resume

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "jobs.db"))
APP_USER = os.environ.get("APP_USER", "me")
APP_PASSWORD = os.environ.get("APP_PASSWORD")  # unset = no auth (only for local use!)

STATUSES = ["inbox", "saved", "applied", "interviewing", "offer", "rejected", "archived"]
STATUS_HELP = {
    "inbox": "New matches from watched companies, not looked at yet",
    "saved": "Interesting, want to apply",
    "applied": "Application sent",
    "interviewing": "In the process",
    "offer": "Offer received",
    "rejected": "They said no",
    "archived": "Not for me",
}

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    url TEXT UNIQUE,
    company TEXT, title TEXT, location TEXT, remote INTEGER DEFAULT 0,
    description TEXT, source TEXT, posted_at TEXT,
    status TEXT DEFAULT 'saved',
    notes TEXT DEFAULT '', salary TEXT DEFAULT '', applied_on TEXT DEFAULT '',
    flagged TEXT DEFAULT '',          -- which exclude filters matched, if any
    created_at TEXT, updated_at TEXT
);
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    name TEXT, ats TEXT, slug TEXT, notes TEXT DEFAULT '', last_checked TEXT DEFAULT '',
    UNIQUE (ats, slug)
);
CREATE TABLE IF NOT EXISTS filters (
    id INTEGER PRIMARY KEY,
    kind TEXT,   -- exclude_title | exclude_any | location_include
    term TEXT,
    UNIQUE (kind, term)
);
"""

DEFAULT_FILTERS = {
    # Matched against company + title + description: hides whole industries.
    "exclude_any": ["adtech", "ad tech", "advertising", "fintech", "crypto", "blockchain", "web3",
                    "defi", "martech", "marketing automation"],
    # Matched against the title only: roles you don't want.
    "exclude_title": ["marketing", "sales", "account executive", "account manager", "recruiter", "recruiting",
                      "talent", "customer success", "business development", "enablement", "legal", "counsel",
                      "accountant", "intern"],
    # Board refresh keeps a job if any of its locations mentions one of these, or is just "Remote"
    # with no country attached. ("Remote - US" or "Germany (Remote)" usually mean you must live there.)
    "location_include": ["netherlands", "amsterdam", "rotterdam", "utrecht", "eindhoven", "the hague",
                         "den haag", "delft", "europe", "emea", "anywhere", "worldwide", "global"],
}
NL_TERMS = ["netherlands", "amsterdam", "rotterdam", "utrecht", "eindhoven", "the hague", "den haag", "delft"]

app = Flask(__name__)


# ------------------------------------------------------------------------------ db

def db():
    if "db" not in g:
        g.db = connect()
    return g.db


def connect():
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    return conn


@app.teardown_appcontext
def close_db(_exc):
    if (conn := g.pop("db", None)) is not None:
        conn.close()


def init_db():
    conn = connect()
    fresh = conn.execute("SELECT name FROM sqlite_master WHERE name='filters'").fetchone() is None
    conn.executescript(SCHEMA + resume.SCHEMA)
    if "resume_id" not in [r[1] for r in conn.execute("PRAGMA table_info(jobs)")]:
        conn.execute("ALTER TABLE jobs ADD COLUMN resume_id INTEGER")
    # Every company you have a job for shows up on the Companies page.
    for r in conn.execute("SELECT company, url FROM jobs").fetchall():
        ensure_company(conn, r["company"], r["url"])
    if fresh:
        for kind, terms in DEFAULT_FILTERS.items():
            conn.executemany("INSERT OR IGNORE INTO filters (kind, term) VALUES (?, ?)", [(kind, t) for t in terms])
    conn.commit()
    conn.close()


def ensure_company(conn, name, url=""):
    """Make sure a company exists in the companies table. If the job URL is on Ashby, Greenhouse or
    Lever, remember the board too so "Check all boards" picks up the company's other jobs."""
    name = (name or "").strip()
    if not name:
        return
    board = fetchers.parse_board_url(url) if url and not url.startswith("manual:") else None
    row = conn.execute("SELECT * FROM companies WHERE name = ? COLLATE NOCASE", (name,)).fetchone()
    if board and not row:
        row = conn.execute("SELECT * FROM companies WHERE ats = ? AND slug = ?", board).fetchone()
    if row is None:
        conn.execute("INSERT INTO companies (name, ats, slug) VALUES (?, ?, ?)",
                     (name, *(board or (None, None))))
    elif board and not row["ats"]:
        conn.execute("UPDATE companies SET ats = ?, slug = ? WHERE id = ?", (*board, row["id"]))


def now():
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- filters

def load_filters(conn):
    f = {k: [] for k in DEFAULT_FILTERS}
    for row in conn.execute("SELECT kind, term FROM filters ORDER BY term"):
        f.setdefault(row["kind"], []).append(row["term"])
    return f


def has_term(text, terms):
    """Terms that appear in text as whole words (so 'crypto' doesn't match 'cryptography')."""
    text = (text or "").lower()
    return [t for t in terms if re.search(r"(?<![a-z0-9])" + re.escape(t.lower()) + r"(?![a-z0-9])", text)]


def flag_reason(job, f):
    hits = has_term(f"{job['company']} {job['title']} {job['description']}", f["exclude_any"])
    hits += has_term(job["title"], f["exclude_title"])
    return ", ".join(dict.fromkeys(hits))


def location_ok(job, f):
    parts = [p for p in re.split(r"[;|/]", job["location"] or "") if p.strip()] or [""]
    for p in parts:
        if has_term(p, NL_TERMS + f["location_include"]):
            return True
        leftover = re.sub(r"remote|fully|home[- ]based|[^a-z]", "", p.lower())
        if not leftover and ("remote" in p.lower() or job["remote"]):
            return True
    return False


def save_job(conn, job, status):
    """Insert a job unless its URL is already tracked. Returns the row id or None."""
    if conn.execute("SELECT 1 FROM jobs WHERE url = ?", (job["url"],)).fetchone():
        return None
    job = {**job, "flagged": flag_reason(job, load_filters(conn)), "status": status,
           "remote": int(bool(job.get("remote"))), "created_at": now(), "updated_at": now()}
    cols = ["url", "company", "title", "location", "remote", "description", "source", "posted_at",
            "status", "flagged", "created_at", "updated_at", "notes", "salary"]
    job.setdefault("notes", "")
    job.setdefault("salary", "")
    cur = conn.execute(f"INSERT INTO jobs ({','.join(cols)}) VALUES ({','.join('?' * len(cols))})",
                       [job.get(c, "") for c in cols])
    return cur.lastrowid


# --------------------------------------------------------------------------- refresh

def refresh_boards(conn, company_ids=None):
    """Fetch watched boards; add new jobs that pass the location filter to the inbox."""
    companies = conn.execute("SELECT * FROM companies WHERE ats IS NOT NULL AND ats != ''").fetchall()
    if company_ids:
        companies = [c for c in companies if c["id"] in company_ids]
    f = load_filters(conn)

    def fetch(c):
        try:
            return c, fetchers.BOARDS[c["ats"]](c["slug"]), None
        except Exception as e:  # one broken board shouldn't stop the rest
            return c, [], str(e)

    report = []
    with ThreadPoolExecutor(8) as pool:
        for c, jobs, err in pool.map(fetch, companies):
            added = 0
            for job in jobs:
                job["company"] = c["name"]
                if location_ok(job, f) and save_job(conn, job, "inbox"):
                    added += 1
            conn.execute("UPDATE companies SET last_checked = ? WHERE id = ?", (now(), c["id"]))
            report.append((c["name"], len(jobs), added, err))
    conn.commit()
    return report


# ------------------------------------------------------------------------------ auth

@app.before_request
def require_auth():
    if not APP_PASSWORD:
        return None
    a = request.authorization
    if a and a.username == APP_USER and a.password == APP_PASSWORD:
        return None
    return Response("Login required", 401, {"WWW-Authenticate": 'Basic realm="jobs"'})


# ---------------------------------------------------------------------------- routes

@app.route("/")
def index():
    status = request.args.get("status", "saved")
    q = request.args.get("q", "").strip()
    show_flagged = request.args.get("flagged") == "1"
    sql, args = "SELECT * FROM jobs WHERE 1=1", []
    if status != "all":
        sql += " AND status = ?"
        args.append(status)
    if q:
        sql += " AND (company LIKE ? OR title LIKE ? OR location LIKE ? OR notes LIKE ?)"
        args += [f"%{q}%"] * 4
    sql += " AND flagged != ''" if show_flagged else " AND flagged = ''"
    sql += " ORDER BY updated_at DESC"
    jobs = db().execute(sql, args).fetchall()

    counts = {r["status"]: r["n"] for r in db().execute(
        "SELECT status, COUNT(*) n FROM jobs WHERE flagged = '' GROUP BY status")}
    n_flagged = db().execute("SELECT COUNT(*) FROM jobs WHERE flagged != '' AND status = ?"
                             if status != "all" else "SELECT COUNT(*) FROM jobs WHERE flagged != ''",
                             [status] if status != "all" else []).fetchone()[0]
    return render_template("index.html", jobs=jobs, status=status, q=q, counts=counts,
                           statuses=STATUSES, help=STATUS_HELP, show_flagged=show_flagged, n_flagged=n_flagged)


@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        job = {k: request.form.get(k, "").strip() for k in
               ["url", "company", "title", "location", "description", "source", "posted_at", "notes", "salary"]}
        job["remote"] = bool(request.form.get("remote"))
        job["url"] = job["url"] or f"manual:{now()}"
        existing = db().execute("SELECT id FROM jobs WHERE url = ?", (job["url"],)).fetchone()
        if existing:
            return redirect(url_for("job_detail", job_id=existing["id"]))
        job_id = save_job(db(), job, request.form.get("status", "saved"))
        ensure_company(db(), job["company"], job["url"])
        db().commit()
        return redirect(url_for("job_detail", job_id=job_id))

    # GET: optionally prefill from ?url=… (used by the bookmarklet)
    url = request.args.get("url", "").strip()
    job, error = {"url": url, "title": request.args.get("title", "")}, None
    if url:
        existing = db().execute("SELECT id FROM jobs WHERE url = ?", (url,)).fetchone()
        if existing:
            return redirect(url_for("job_detail", job_id=existing["id"], dupe=1))
        try:
            fetched = fetchers.fetch_job(url)
            job = {**job, **{k: v for k, v in fetched.items() if v}}
        except Exception as e:
            error = f"Couldn't read that page automatically ({e}). Fill in what you can."
    flags = flag_reason({**{"company": "", "title": "", "description": ""}, **job}, load_filters(db()))
    return render_template("add.html", job=job, error=error, flags=flags, statuses=STATUSES)


@app.route("/job/<int:job_id>", methods=["GET", "POST"])
def job_detail(job_id):
    job = db().execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if not job:
        return "Not found", 404
    if request.method == "POST":
        fields = {k: request.form.get(k, "").strip() for k in
                  ["company", "title", "location", "status", "notes", "salary", "applied_on", "url", "resume_id"]}
        fields["resume_id"] = int(fields["resume_id"]) if fields["resume_id"] else None
        fields["remote"] = int(bool(request.form.get("remote")))
        if fields["status"] == "applied" and not fields["applied_on"]:
            fields["applied_on"] = date.today().isoformat()
        if request.form.get("unflag"):  # "keep it anyway"
            fields["flagged"] = ""
            if fields["status"] == "inbox":
                fields["status"] = "saved"
        fields["updated_at"] = now()
        ensure_company(db(), fields["company"], fields["url"])
        db().execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ?",
                     [*fields.values(), job_id])
        db().commit()
        return redirect(url_for("job_detail", job_id=job_id))
    return render_template("job.html", job=job, statuses=STATUSES, dupe=request.args.get("dupe"))


@app.post("/job/<int:job_id>/status")
def set_status(job_id):
    status = request.form["status"]
    db().execute("UPDATE jobs SET status = ?, updated_at = ?, "
                 "applied_on = CASE WHEN ? = 'applied' AND applied_on = '' THEN ? ELSE applied_on END "
                 "WHERE id = ?", (status, now(), status, date.today().isoformat(), job_id))
    db().commit()
    return redirect(request.referrer or url_for("index"))


@app.post("/job/<int:job_id>/tailor")
def tailor(job_id):
    """Copy a resume, name it after the job, link it as the resume sent, and open the editor."""
    job = db().execute("SELECT company, title FROM jobs WHERE id = ?", (job_id,)).fetchone()
    src = db().execute("SELECT * FROM resumes WHERE id = ?", (request.form["resume_id"],)).fetchone()
    if not job or not src:
        return "Not found", 404
    cur = db().execute("INSERT INTO resumes (name, markdown, styles, created_at, updated_at) VALUES (?,?,?,?,?)",
                       (f"{job['company']} – {job['title']}", src["markdown"], src["styles"], now(), now()))
    db().execute("UPDATE jobs SET resume_id = ?, updated_at = ? WHERE id = ?", (cur.lastrowid, now(), job_id))
    db().commit()
    return redirect(url_for("resume_edit", rid=cur.lastrowid))


@app.post("/job/<int:job_id>/delete")
def delete_job(job_id):
    db().execute("DELETE FROM jobs WHERE id = ?", (job_id,))
    db().commit()
    return redirect(url_for("index"))


@app.route("/companies", methods=["GET", "POST"])
def companies():
    message = None
    if request.method == "POST":
        parsed = fetchers.parse_board_url(request.form["board_url"])
        if not parsed:
            message = "Only Ashby, Greenhouse and Lever board URLs are supported, e.g. https://jobs.ashbyhq.com/clickhouse"
        else:
            ats, slug = parsed
            name = request.form.get("name", "").strip() or slug
            existing = db().execute("SELECT id FROM companies WHERE name = ? COLLATE NOCASE AND ats IS NULL",
                                    (name,)).fetchone()
            if existing:  # company you already had a job for: attach the board to it
                db().execute("UPDATE companies SET ats = ?, slug = ? WHERE id = ?", (ats, slug, existing["id"]))
            else:
                db().execute("INSERT OR IGNORE INTO companies (name, ats, slug, notes) VALUES (?, ?, ?, ?)",
                             (name, ats, slug, request.form.get("notes", "")))
            db().commit()
            row = db().execute("SELECT id FROM companies WHERE ats = ? AND slug = ?", (ats, slug)).fetchone()
            return redirect(url_for("companies", msg=format_report(refresh_boards(db(), [row["id"]]))))
    message = message or request.args.get("msg")
    rows = db().execute("""SELECT c.*, (SELECT COUNT(*) FROM jobs j WHERE j.company = c.name COLLATE NOCASE) n_jobs
                           FROM companies c ORDER BY c.name COLLATE NOCASE""").fetchall()
    return render_template("companies.html", companies=rows, message=message)


@app.post("/companies/<int:cid>/delete")
def delete_company(cid):
    db().execute("DELETE FROM companies WHERE id = ?", (cid,))
    db().commit()
    return redirect(url_for("companies"))


@app.post("/refresh")
def refresh():
    return redirect(url_for("companies", msg=format_report(refresh_boards(db()))))


def format_report(report):
    added = sum(r[2] for r in report)
    errors = [f"{name}: {err}" for name, _, _, err in report if err]
    msg = f"Checked {len(report)} board(s), {added} new matching job(s) added to the inbox."
    return msg + (" Errors: " + "; ".join(errors) if errors else "")


@app.route("/filters", methods=["GET", "POST"])
def filters():
    if request.method == "POST":
        if request.form.get("delete"):
            db().execute("DELETE FROM filters WHERE id = ?", (request.form["delete"],))
        elif request.form.get("term", "").strip():
            db().execute("INSERT OR IGNORE INTO filters (kind, term) VALUES (?, ?)",
                         (request.form["kind"], request.form["term"].strip().lower()))
        db().commit()
        # Re-evaluate flags on untriaged jobs so filter changes apply retroactively.
        f = load_filters(db())
        for j in db().execute("SELECT id, company, title, description FROM jobs WHERE status = 'inbox'").fetchall():
            db().execute("UPDATE jobs SET flagged = ? WHERE id = ?", (flag_reason(j, f), j["id"]))
        db().commit()
        return redirect(url_for("filters"))
    rows = db().execute("SELECT * FROM filters ORDER BY kind, term").fetchall()
    grouped = {k: [r for r in rows if r["kind"] == k] for k in DEFAULT_FILTERS}
    return render_template("filters.html", grouped=grouped)


resume.init(app, db, now)
init_db()

if __name__ == "__main__":
    if sys.argv[1:] == ["refresh"]:
        conn = connect()
        print(format_report(refresh_boards(conn)))
        conn.close()
    else:
        app.run(debug=True, port=5000)
