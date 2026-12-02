"""Job hunt tracker. Run: `flask --app app run` (dev) or `python app.py refresh` (check boards).

Anyone can make an account with a handle and a 6-digit PIN. Every job, company, filter and resume
belongs to one account, and every query below is limited to the signed-in account's own rows.
"""
import os
import re
import secrets
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta

from flask import Flask, g, redirect, render_template, request, session, url_for
from werkzeug.middleware.proxy_fix import ProxyFix
from werkzeug.security import check_password_hash, generate_password_hash

import fetchers
import resume

DB_PATH = os.environ.get("DB_PATH", os.path.join(os.path.dirname(__file__), "jobs.db"))
# Signs the login cookie. Production sets it (see .env.prod.example); without it, a random key is
# made at start, which is fine locally but logs everyone out on each restart.
SECRET_KEY = os.environ.get("SECRET_KEY")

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

# A PIN has only a million values, so guessing is slowed down: an account locks for a while after a
# few wrong PINs, and each address may only try so often.
HANDLE_RE = re.compile(r"^[a-z0-9_-]{3,30}$")
PIN_RE = re.compile(r"^\d{6}$")
TRIES_BEFORE_LOCK = 5
LOCK_FOR = timedelta(minutes=15)
LOGINS_PER_ADDRESS = (20, timedelta(minutes=15))
SIGNUPS_PER_ADDRESS = (5, timedelta(hours=1))

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    handle TEXT UNIQUE COLLATE NOCASE,
    pin_hash TEXT,
    failed INTEGER DEFAULT 0,          -- wrong PINs in a row
    locked_until TEXT DEFAULT '',
    created_at TEXT
);
CREATE TABLE IF NOT EXISTS attempts (  -- logins and signups per address, for the limits above
    ip TEXT, kind TEXT, at TEXT
);
CREATE INDEX IF NOT EXISTS attempts_by_ip ON attempts (ip, kind, at);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    user_id INTEGER REFERENCES users (id),
    url TEXT,
    company TEXT, title TEXT, location TEXT, remote INTEGER DEFAULT 0,
    description TEXT, source TEXT, posted_at TEXT,
    status TEXT DEFAULT 'saved',
    notes TEXT DEFAULT '', salary TEXT DEFAULT '', applied_on TEXT DEFAULT '',
    flagged TEXT DEFAULT '',          -- which exclude filters matched, if any
    resume_id INTEGER,
    run_id INTEGER,                   -- the board check that found it, if one did
    created_at TEXT, updated_at TEXT,
    UNIQUE (user_id, url)
);
CREATE TABLE IF NOT EXISTS runs (     -- each board check, for the Job alerts page
    id INTEGER PRIMARY KEY,
    user_id INTEGER REFERENCES users (id),
    at TEXT,
    boards INTEGER,                   -- boards checked
    seen INTEGER,                     -- jobs on those boards
    matched INTEGER,                  -- of those, in a location you keep
    added INTEGER,                    -- of those, new to you
    errors TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS companies (
    id INTEGER PRIMARY KEY,
    user_id INTEGER REFERENCES users (id),
    name TEXT, ats TEXT, slug TEXT, notes TEXT DEFAULT '', last_checked TEXT DEFAULT '',
    UNIQUE (user_id, ats, slug)
);
CREATE TABLE IF NOT EXISTS filters (
    id INTEGER PRIMARY KEY,
    user_id INTEGER REFERENCES users (id),
    kind TEXT,   -- exclude_title | exclude_any | location_include
    term TEXT,
    UNIQUE (user_id, kind, term)
);
"""

# Tables whose rows belong to an account. A database from before accounts is converted at start,
# its rows kept without an owner until `python app.py adopt <handle>` gives them to one.
OWNED = ["jobs", "companies", "filters", "resumes"]

DEFAULT_FILTERS = {
    # Matched against the title: when there are any, a job whose title has none of them is hidden.
    "include_title": [],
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
app.secret_key = SECRET_KEY or secrets.token_hex(32)
app.config.update(
    # Not sent along when another site posts to this one, which stops forged form posts.
    SESSION_COOKIE_SAMESITE="Lax",
    # Production is HTTPS only (and is where SECRET_KEY is set); locally it is plain HTTP.
    SESSION_COOKIE_SECURE=SECRET_KEY is not None,
    PERMANENT_SESSION_LIFETIME=timedelta(days=90),
)
# Behind the server's Caddy: the visitor's address and scheme come from its headers.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1)


# ------------------------------------------------------------------------------ db

def db():
    if "db" not in g:
        g.db = connect()
    return g.db


def connect():
    conn = sqlite3.connect(DB_PATH, timeout=10)
    conn.row_factory = sqlite3.Row
    return conn


@app.teardown_appcontext
def close_db(_exc):
    if (conn := g.pop("db", None)) is not None:
        conn.close()


def columns(conn, table):
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def init_db():
    conn = connect()
    # From before accounts: set the old tables aside, make the new ones, and copy the rows over
    # without an owner.
    old = [t for t in OWNED if columns(conn, t) and "user_id" not in columns(conn, t)]
    for t in old:
        conn.execute(f"ALTER TABLE {t} RENAME TO {t}_before_accounts")
    # Columns added since: a table made before them gets them here.
    if columns(conn, "jobs") and "run_id" not in columns(conn, "jobs") and "jobs" not in old:
        conn.execute("ALTER TABLE jobs ADD COLUMN run_id INTEGER")
    conn.executescript(SCHEMA + resume.SCHEMA)
    for t in old:
        shared = [c for c in columns(conn, f"{t}_before_accounts") if c in columns(conn, t)]
        conn.execute(f"INSERT INTO {t} ({','.join(shared)}) SELECT {','.join(shared)} FROM {t}_before_accounts")
        conn.execute(f"DROP TABLE {t}_before_accounts")
    conn.commit()
    conn.close()


def ensure_company(conn, user_id, name, url=""):
    """Make sure a company exists in the account's companies. If the job URL is on Ashby,
    Greenhouse or Lever, remember the board too so "Check all boards" picks up its other jobs."""
    name = (name or "").strip()
    if not name:
        return
    board = fetchers.parse_board_url(url) if url and not url.startswith("manual:") else None
    row = conn.execute("SELECT * FROM companies WHERE user_id = ? AND name = ? COLLATE NOCASE",
                       (user_id, name)).fetchone()
    if board and not row:
        row = conn.execute("SELECT * FROM companies WHERE user_id = ? AND ats = ? AND slug = ?",
                           (user_id, *board)).fetchone()
    if row is None:
        conn.execute("INSERT INTO companies (user_id, name, ats, slug) VALUES (?, ?, ?, ?)",
                     (user_id, name, *(board or (None, None))))
    elif board and not row["ats"]:
        conn.execute("UPDATE companies SET ats = ?, slug = ? WHERE id = ?", (*board, row["id"]))


def now():
    return datetime.now().isoformat(timespec="seconds")


# --------------------------------------------------------------------------- filters

def load_filters(conn, user_id):
    f = {k: [] for k in DEFAULT_FILTERS}
    for row in conn.execute("SELECT kind, term FROM filters WHERE user_id = ? ORDER BY term", (user_id,)):
        f.setdefault(row["kind"], []).append(row["term"])
    return f


def has_term(text, terms):
    """Terms that appear in text as whole words (so 'crypto' doesn't match 'cryptography')."""
    text = (text or "").lower()
    return [t for t in terms if re.search(r"(?<![a-z0-9])" + re.escape(t.lower()) + r"(?![a-z0-9])", text)]


def flag_reason(job, f):
    """Why your filters hide a job, or "" when they keep it."""
    hits = has_term(f"{job['company']} {job['title']} {job['description']}", f["exclude_any"])
    hits += has_term(job["title"], f["exclude_title"])
    if f.get("include_title") and not has_term(job["title"], f["include_title"]):
        hits.append("not one of your roles")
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


def save_job(conn, user_id, job, status, run_id=None):
    """Insert a job unless the account already tracks its URL. Returns the row id or None."""
    if conn.execute("SELECT 1 FROM jobs WHERE user_id = ? AND url = ?", (user_id, job["url"])).fetchone():
        return None
    job = {**job, "flagged": flag_reason(job, load_filters(conn, user_id)), "status": status,
           "remote": int(bool(job.get("remote"))), "created_at": now(), "updated_at": now()}
    cols = ["url", "company", "title", "location", "remote", "description", "source", "posted_at",
            "status", "flagged", "created_at", "updated_at", "notes", "salary"]
    job.setdefault("notes", "")
    job.setdefault("salary", "")
    cur = conn.execute(f"INSERT INTO jobs (user_id, run_id, {','.join(cols)}) "
                       f"VALUES (?, ?, {','.join('?' * len(cols))})",
                       [user_id, run_id, *(job.get(c, "") for c in cols)])
    return cur.lastrowid


# --------------------------------------------------------------------------- refresh

def refresh_boards(conn, user_id, company_ids=None):
    """Fetch the account's watched boards; add new jobs that pass its location filter to its inbox."""
    companies = conn.execute("SELECT * FROM companies WHERE user_id = ? AND ats IS NOT NULL AND ats != ''",
                             (user_id,)).fetchall()
    if company_ids:
        companies = [c for c in companies if c["id"] in company_ids]
    f = load_filters(conn, user_id)

    def fetch(c):
        try:
            return c, fetchers.BOARDS[c["ats"]](c["slug"]), None
        except Exception as e:  # one broken board shouldn't stop the rest
            return c, [], str(e)

    run_id = conn.execute("INSERT INTO runs (user_id, at) VALUES (?, ?)", (user_id, now())).lastrowid
    report, matched = [], 0
    with ThreadPoolExecutor(8) as pool:
        for c, jobs, err in pool.map(fetch, companies):
            added = 0
            for job in jobs:
                job["company"] = c["name"]
                if location_ok(job, f):
                    matched += 1
                    if save_job(conn, user_id, job, "inbox", run_id):
                        added += 1
            conn.execute("UPDATE companies SET last_checked = ? WHERE id = ?", (now(), c["id"]))
            report.append((c["name"], len(jobs), added, err))
    conn.execute("UPDATE runs SET boards = ?, seen = ?, matched = ?, added = ?, errors = ? WHERE id = ?",
                 (len(report), sum(r[1] for r in report), matched, sum(r[2] for r in report),
                  "; ".join(f"{name}: {err}" for name, _, _, err in report if err), run_id))
    conn.commit()
    return report


# ---------------------------------------------------------------------------- accounts

def uid():
    """The signed-in account's id."""
    return g.user["id"]


def too_many(kind, limit):
    """Whether this address has used up its tries of `kind` (login, signup); counts this one."""
    times, window = limit
    since = (datetime.now() - window).isoformat(timespec="seconds")
    conn = db()
    conn.execute("DELETE FROM attempts WHERE at < ?", ((datetime.now() - timedelta(days=1)).isoformat(),))
    n = conn.execute("SELECT COUNT(*) FROM attempts WHERE ip = ? AND kind = ? AND at >= ?",
                     (request.remote_addr, kind, since)).fetchone()[0]
    conn.execute("INSERT INTO attempts (ip, kind, at) VALUES (?, ?, ?)", (request.remote_addr, kind, now()))
    conn.commit()
    return n >= times


def local_path(path):
    """`path` if it is a page on this site, else the home page: a link that sends someone on after
    signing in must never lead to another site."""
    return path if path and path.startswith("/") and not path.startswith("//") else url_for("index")


def back(fallback):
    """The page a form was sent from, when it is on this site, else `fallback`."""
    here = request.referrer and request.referrer.removeprefix(request.host_url.rstrip("/"))
    return here if here and here.startswith("/") and not here.startswith("//") else fallback


def sign_in(user_id):
    session.clear()
    session.permanent = True
    session["uid"] = user_id


OPEN_PAGES = {"login", "signup", "static"}


@app.before_request
def require_login():
    g.user = None
    if (user_id := session.get("uid")) is not None:
        g.user = db().execute("SELECT id, handle FROM users WHERE id = ?", (user_id,)).fetchone()
    if g.user is None and request.endpoint not in OPEN_PAGES:
        return redirect(url_for("login", next=request.full_path if request.method == "GET" else None))
    return None


@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    nxt = request.values.get("next", "")
    if request.method == "POST":
        handle = request.form.get("handle", "").strip().lower()
        pin = request.form.get("pin", "").strip()
        user = db().execute("SELECT * FROM users WHERE handle = ?", (handle,)).fetchone()
        if too_many("login", LOGINS_PER_ADDRESS):
            error = "Too many tries from your connection. Wait a few minutes and try again."
        elif user and user["locked_until"] > now():
            error = "Too many wrong PINs for this handle. It is locked for a few minutes."
        elif user and check_password_hash(user["pin_hash"], pin):
            db().execute("UPDATE users SET failed = 0, locked_until = '' WHERE id = ?", (user["id"],))
            db().commit()
            sign_in(user["id"])
            return redirect(local_path(nxt))
        else:
            if user:
                failed = user["failed"] + 1
                locked = (datetime.now() + LOCK_FOR).isoformat(timespec="seconds") if failed >= TRIES_BEFORE_LOCK else ""
                db().execute("UPDATE users SET failed = ?, locked_until = ? WHERE id = ?",
                             (0 if locked else failed, locked, user["id"]))
                db().commit()
            error = "That handle and PIN don't match."
    return render_template("login.html", error=error, next=nxt)


@app.route("/signup", methods=["GET", "POST"])
def signup():
    error = None
    nxt = request.values.get("next", "")
    if request.method == "POST":
        handle = request.form.get("handle", "").strip().lower()
        pin = request.form.get("pin", "").strip()
        if not HANDLE_RE.match(handle):
            error = "A handle is 3 to 30 letters, digits, - or _."
        elif not PIN_RE.match(pin):
            error = "A PIN is 6 digits."
        elif pin != request.form.get("pin2", "").strip():
            error = "The two PINs are not the same."
        elif too_many("signup", SIGNUPS_PER_ADDRESS):
            error = "Too many new accounts from your connection. Try again later."
        elif db().execute("SELECT 1 FROM users WHERE handle = ?", (handle,)).fetchone():
            error = "That handle is taken."
        else:
            cur = db().execute("INSERT INTO users (handle, pin_hash, created_at) VALUES (?, ?, ?)",
                               (handle, generate_password_hash(pin), now()))
            for kind, terms in DEFAULT_FILTERS.items():
                db().executemany("INSERT OR IGNORE INTO filters (user_id, kind, term) VALUES (?, ?, ?)",
                                 [(cur.lastrowid, kind, t) for t in terms])
            db().commit()
            sign_in(cur.lastrowid)
            return redirect(local_path(nxt))
    return render_template("signup.html", error=error, next=nxt)


@app.post("/logout")
def logout():
    session.clear()
    return redirect(url_for("login"))


# ---------------------------------------------------------------------------- routes

# The statuses on the Saved page: every one but the inbox, which is the Job alerts page's.
SAVED_STATUSES = [s for s in STATUSES if s != "inbox"]


@app.route("/")
def index():
    """Saved: the jobs you track, by status, and the companies you track."""
    status = request.args.get("status", "saved")
    q = request.args.get("q", "").strip()
    show_flagged = request.args.get("flagged") == "1"
    sql, args = "SELECT * FROM jobs WHERE user_id = ? AND status != 'inbox'", [uid()]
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
        "SELECT status, COUNT(*) n FROM jobs WHERE user_id = ? AND flagged = '' GROUP BY status", (uid(),))}
    counts["all"] = sum(n for st, n in counts.items() if st != "inbox")
    where = "status != 'inbox'" if status == "all" else "status = ?"
    n_flagged = db().execute(f"SELECT COUNT(*) FROM jobs WHERE user_id = ? AND flagged != '' AND {where}",
                             (uid(),) if status == "all" else (uid(), status)).fetchone()[0]
    companies = db().execute("""SELECT c.*, (SELECT COUNT(*) FROM jobs j WHERE j.user_id = c.user_id
                                             AND j.company = c.name COLLATE NOCASE AND j.status != 'inbox') n_jobs
                                FROM companies c WHERE c.user_id = ? ORDER BY c.name COLLATE NOCASE""",
                             (uid(),)).fetchall()
    return render_template("saved.html", jobs=jobs, status=status, q=q, counts=counts, companies=companies,
                           statuses=SAVED_STATUSES, all_statuses=STATUSES, help=STATUS_HELP,
                           show_flagged=show_flagged, n_flagged=n_flagged)


@app.route("/alerts")
def alerts():
    """Job alerts: the boards checked, the last check and what it found, and the filters."""
    last = db().execute("SELECT * FROM runs WHERE user_id = ? AND boards IS NOT NULL ORDER BY id DESC LIMIT 1",
                        (uid(),)).fetchone()
    inbox = db().execute("SELECT * FROM jobs WHERE user_id = ? AND status = 'inbox' AND flagged = '' "
                         "ORDER BY created_at DESC", (uid(),)).fetchall()
    found = [j for j in inbox if last and j["run_id"] == last["id"]]
    earlier = [j for j in inbox if not (last and j["run_id"] == last["id"])]
    n_hidden = db().execute("SELECT COUNT(*) FROM jobs WHERE user_id = ? AND status = 'inbox' AND flagged != ''",
                            (uid(),)).fetchone()[0]
    sources = db().execute("SELECT * FROM companies WHERE user_id = ? AND ats IS NOT NULL AND ats != '' "
                           "ORDER BY name COLLATE NOCASE", (uid(),)).fetchall()
    rows = db().execute("SELECT * FROM filters WHERE user_id = ? ORDER BY kind, term", (uid(),)).fetchall()
    grouped = {k: [r for r in rows if r["kind"] == k] for k in DEFAULT_FILTERS}
    return render_template("alerts.html", last=last, found=found, earlier=earlier, n_hidden=n_hidden,
                           sources=sources, grouped=grouped, message=request.args.get("msg"),
                           all_statuses=STATUSES)


@app.route("/alerts/hidden")
def alerts_hidden():
    """The new jobs your filters hide, with the reason, in case one is wanted after all."""
    jobs = db().execute("SELECT * FROM jobs WHERE user_id = ? AND status = 'inbox' AND flagged != '' "
                        "ORDER BY created_at DESC", (uid(),)).fetchall()
    return render_template("hidden.html", jobs=jobs, all_statuses=STATUSES)


@app.route("/add", methods=["GET", "POST"])
def add():
    if request.method == "POST":
        job = {k: request.form.get(k, "").strip() for k in
               ["url", "company", "title", "location", "description", "source", "posted_at", "notes", "salary"]}
        job["remote"] = bool(request.form.get("remote"))
        job["url"] = job["url"] or f"manual:{now()}"
        existing = db().execute("SELECT id FROM jobs WHERE user_id = ? AND url = ?", (uid(), job["url"])).fetchone()
        if existing:
            return redirect(url_for("job_detail", job_id=existing["id"]))
        job_id = save_job(db(), uid(), job, request.form.get("status", "saved"))
        ensure_company(db(), uid(), job["company"], job["url"])
        db().commit()
        return redirect(url_for("job_detail", job_id=job_id))

    # GET: optionally prefill from ?url=… (used by the bookmarklet)
    url = request.args.get("url", "").strip()
    job, error = {"url": url, "title": request.args.get("title", "")}, None
    if url:
        existing = db().execute("SELECT id FROM jobs WHERE user_id = ? AND url = ?", (uid(), url)).fetchone()
        if existing:
            return redirect(url_for("job_detail", job_id=existing["id"], dupe=1))
        try:
            fetched = fetchers.fetch_job(url)
            job = {**job, **{k: v for k, v in fetched.items() if v}}
        except Exception as e:
            error = f"Couldn't read that page automatically ({e}). Fill in what you can."
    flags = flag_reason({**{"company": "", "title": "", "description": ""}, **job}, load_filters(db(), uid()))
    return render_template("add.html", job=job, error=error, flags=flags, statuses=STATUSES)


def own_job(job_id, cols="*"):
    """The account's job with this id, or None: another account's job is never found."""
    return db().execute(f"SELECT {cols} FROM jobs WHERE id = ? AND user_id = ?", (job_id, uid())).fetchone()


@app.route("/job/<int:job_id>", methods=["GET", "POST"])
def job_detail(job_id):
    job = own_job(job_id)
    if not job:
        return "Not found", 404
    if request.method == "POST":
        fields = {k: request.form.get(k, "").strip() for k in
                  ["company", "title", "location", "status", "notes", "salary", "applied_on", "url", "resume_id"]}
        rid = int(fields["resume_id"]) if fields["resume_id"].isdigit() else None
        # Only one of the account's own resumes can be linked.
        own = rid and db().execute("SELECT 1 FROM resumes WHERE id = ? AND user_id = ?", (rid, uid())).fetchone()
        fields["resume_id"] = rid if own else None
        fields["remote"] = int(bool(request.form.get("remote")))
        if fields["status"] == "applied" and not fields["applied_on"]:
            fields["applied_on"] = date.today().isoformat()
        if request.form.get("unflag"):  # "keep it anyway"
            fields["flagged"] = ""
            if fields["status"] == "inbox":
                fields["status"] = "saved"
        fields["updated_at"] = now()
        ensure_company(db(), uid(), fields["company"], fields["url"])
        db().execute(f"UPDATE jobs SET {', '.join(f'{k} = ?' for k in fields)} WHERE id = ? AND user_id = ?",
                     [*fields.values(), job_id, uid()])
        db().commit()
        return redirect(url_for("job_detail", job_id=job_id))
    return render_template("job.html", job=job, statuses=STATUSES, dupe=request.args.get("dupe"))


@app.post("/job/<int:job_id>/status")
def set_status(job_id):
    status = request.form["status"]
    if status not in STATUSES:
        return "Unknown status", 400
    # A new job taken out of the inbox is one you chose: your filters no longer hide it.
    db().execute("UPDATE jobs SET status = ?, updated_at = ?, "
                 "applied_on = CASE WHEN ? = 'applied' AND applied_on = '' THEN ? ELSE applied_on END, "
                 "flagged = CASE WHEN status = 'inbox' AND ? != 'inbox' THEN '' ELSE flagged END "
                 "WHERE id = ? AND user_id = ?",
                 (status, now(), status, date.today().isoformat(), status, job_id, uid()))
    db().commit()
    return redirect(back(url_for("index")))


@app.post("/job/<int:job_id>/tailor")
def tailor(job_id):
    """Copy a resume, name it after the job, link it as the resume sent, and open the editor."""
    job = own_job(job_id, "company, title")
    src = db().execute("SELECT * FROM resumes WHERE id = ? AND user_id = ?",
                       (request.form["resume_id"], uid())).fetchone()
    if not job or not src:
        return "Not found", 404
    cur = db().execute("INSERT INTO resumes (user_id, name, markdown, styles, created_at, updated_at) "
                       "VALUES (?,?,?,?,?,?)",
                       (uid(), f"{job['company']} – {job['title']}", src["markdown"], src["styles"], now(), now()))
    db().execute("UPDATE jobs SET resume_id = ?, updated_at = ? WHERE id = ? AND user_id = ?",
                 (cur.lastrowid, now(), job_id, uid()))
    db().commit()
    return redirect(url_for("resume_edit", rid=cur.lastrowid))


@app.post("/job/<int:job_id>/delete")
def delete_job(job_id):
    db().execute("DELETE FROM jobs WHERE id = ? AND user_id = ?", (job_id, uid()))
    db().commit()
    return redirect(url_for("index"))


@app.route("/companies", methods=["GET", "POST"])
def companies():
    """Watch a company's job board (from Job alerts). The old Companies page is part of Saved now."""
    if request.method == "GET":
        return redirect(url_for("index") + "#companies")
    parsed = fetchers.parse_board_url(request.form["board_url"])
    if not parsed:
        return redirect(url_for("alerts", msg="Only Ashby, Greenhouse and Lever board URLs are supported, "
                                               "e.g. https://jobs.ashbyhq.com/clickhouse") + "#sources")
    ats, slug = parsed
    name = request.form.get("name", "").strip() or slug
    existing = db().execute("SELECT id FROM companies WHERE user_id = ? AND name = ? COLLATE NOCASE "
                            "AND ats IS NULL", (uid(), name)).fetchone()
    if existing:  # company you already had a job for: attach the board to it
        db().execute("UPDATE companies SET ats = ?, slug = ? WHERE id = ?", (ats, slug, existing["id"]))
    else:
        db().execute("INSERT OR IGNORE INTO companies (user_id, name, ats, slug, notes) VALUES (?, ?, ?, ?, ?)",
                     (uid(), name, ats, slug, request.form.get("notes", "")))
    db().commit()
    row = db().execute("SELECT id FROM companies WHERE user_id = ? AND ats = ? AND slug = ?",
                       (uid(), ats, slug)).fetchone()
    return redirect(url_for("alerts", msg=format_report(refresh_boards(db(), uid(), [row["id"]]))))


@app.post("/companies/<int:cid>/delete")
def delete_company(cid):
    db().execute("DELETE FROM companies WHERE id = ? AND user_id = ?", (cid, uid()))
    db().commit()
    return redirect(back(url_for("index") + "#companies"))


@app.post("/refresh")
def refresh():
    return redirect(url_for("alerts", msg=format_report(refresh_boards(db(), uid()))))


def format_report(report):
    added = sum(r[2] for r in report)
    errors = [f"{name}: {err}" for name, _, _, err in report if err]
    msg = f"Checked {len(report)} board(s), {added} new matching job(s) added to the inbox."
    return msg + (" Errors: " + "; ".join(errors) if errors else "")


@app.route("/filters", methods=["GET", "POST"])
def filters():
    """Change a filter (from Job alerts). The old Filters page is part of Job alerts now."""
    if request.method == "POST":
        if request.form.get("delete"):
            db().execute("DELETE FROM filters WHERE id = ? AND user_id = ?", (request.form["delete"], uid()))
        elif request.form.get("term", "").strip() and request.form.get("kind") in DEFAULT_FILTERS:
            db().execute("INSERT OR IGNORE INTO filters (user_id, kind, term) VALUES (?, ?, ?)",
                         (uid(), request.form["kind"], request.form["term"].strip().lower()))
        db().commit()
        # Re-evaluate flags on untriaged jobs so filter changes apply retroactively.
        f = load_filters(db(), uid())
        for j in db().execute("SELECT id, company, title, description FROM jobs WHERE user_id = ? AND status = 'inbox'",
                              (uid(),)).fetchall():
            db().execute("UPDATE jobs SET flagged = ? WHERE id = ?", (flag_reason(j, f), j["id"]))
        db().commit()
        return redirect(url_for("alerts") + "#filters")
    return redirect(url_for("alerts") + "#filters")


resume.init(app, db, now, uid)
init_db()


def adopt(handle):
    """Give the rows from before accounts (no owner) to the account `handle`."""
    conn = connect()
    user = conn.execute("SELECT id FROM users WHERE handle = ?", (handle.lower(),)).fetchone()
    if not user:
        sys.exit(f"no account called {handle!r}; make it on the sign-up page first")
    for t in OWNED:
        # OR IGNORE: a row the account already has (the same job URL, filter or board) stays as it is.
        n = conn.execute(f"UPDATE OR IGNORE {t} SET user_id = ? WHERE user_id IS NULL", (user["id"],)).rowcount
        left = conn.execute(f"DELETE FROM {t} WHERE user_id IS NULL").rowcount
        print(f"{t}: {n} given to {handle}" + (f", {left} already there and dropped" if left else ""))
    conn.commit()
    conn.close()


if __name__ == "__main__":
    if sys.argv[1:] == ["refresh"]:
        conn = connect()
        for user in conn.execute("SELECT id, handle FROM users ORDER BY id").fetchall():
            print(f"{user['handle']}: {format_report(refresh_boards(conn, user['id']))}", flush=True)
        conn.close()
    elif sys.argv[1:2] == ["adopt"] and len(sys.argv) == 3:
        adopt(sys.argv[2])
    else:
        app.run(debug=True, port=5000)
