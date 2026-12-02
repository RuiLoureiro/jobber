"""Markdown resume builder.

The Markdown flavour, default styles and CSS are ported from junian/markdown-resume
(https://github.com/junian/markdown-resume, MIT License, (c) 2024-2026 Junian Triajianto).
"""
import json
import re

import markdown
from flask import abort, jsonify, redirect, render_template, request, url_for

DEFAULT_STYLES = {
    "font": "Verdana, Geneva, sans-serif",
    "fontSize": 12,
    "lineHeight": 1.3,
    "themeColor": "#000000",
    "margin": 48,       # px, all sides
    "paragraphSpace": 5,
    "paper": "A4",      # or "Letter"
}

FONTS = {
    "Verdana": "Verdana, Geneva, sans-serif",
    "Helvetica / Arial": "Helvetica, Arial, sans-serif",
    "Georgia": "Georgia, 'Times New Roman', serif",
    "Times": "'Times New Roman', Times, serif",
    "Garamond": "Garamond, 'EB Garamond', Georgia, serif",
    "System UI": "system-ui, -apple-system, 'Segoe UI', sans-serif",
}

DEFAULT_MARKDOWN = """# Firstname Lastname

::tabler:mail:: [you@example.com](mailto:you@example.com)
  : ::tabler:brand-github:: [github.com/you](https://github.com/you)
  : ::tabler:brand-linkedin:: [linkedin.com/in/you](https://linkedin.com/in/you)

::ic:outline-location-on:: Amsterdam, Netherlands
  : ::tabler:world:: [yoursite.dev](https://yoursite.dev)
  : ::tabler:phone:: +31 6 1234 5678

## Experience

**Senior Backend / Data Engineer**
  : **Company Name**
  : **Jan 2022 – Present**

- Designed and built X, which reduced Y by Z% (numbers beat adjectives)
- Owned the ingestion pipeline processing N events/day; migrated it from A to B
- Led the investigation into a recurring production issue and fixed the root cause in C

**Backend Engineer**
  : **Previous Company**
  : **Sep 2018 – Dec 2021**

- Built and operated services in Python/Go handling N requests/s
- Something showing depth: profiling, query plans, storage internals, concurrency…

## Projects

**Project name** — [github.com/you/project](https://github.com/you/project)
  : 2024

- One line on what it is and the interesting technical problem it solves

## Education

**M.Sc. in Computer Science**
  : **2016 – 2018**

University Name
  : City, Country

## Skills

**Languages:** Python, Go, SQL, Rust (learning)

**Data & infra:** PostgreSQL, ClickHouse, Kafka, Airflow, dbt, Docker, Kubernetes, AWS

**Spoken:** English (fluent), Portuguese (native), Dutch (basic)
"""

SCHEMA = """
CREATE TABLE IF NOT EXISTS resumes (
    id INTEGER PRIMARY KEY,
    user_id INTEGER REFERENCES users (id),
    name TEXT,
    markdown TEXT,
    styles TEXT,
    created_at TEXT, updated_at TEXT
);
"""

ICON_RE = re.compile(r"::([a-z0-9-]+):([a-z0-9-]+)(?:\s*=(\d+))?(?:\s*/([#\w]+))?::")


def _icon(m):
    prefix, name, size, color = m.groups()
    src = f"https://api.iconify.design/{prefix}/{name}.svg?height={size or 16}"
    if color:
        src += "&color=" + color.replace("#", "%23")
    style = f' style="height:{size}px"' if size else ""
    return f'<img class="icon" alt="" src="{src}"{style}>'


def render(md_text):
    """Resume Markdown -> HTML, compatible with markdown-resume's syntax (minus KaTeX and cross-refs)."""
    md_text = re.sub(r"\A---\s*\n.*?\n---\s*\n", "", md_text or "", flags=re.S)  # front matter
    md_text = ICON_RE.sub(_icon, md_text)
    md_text = re.sub(r"^\\newpage\s*$", '<div class="page-break"></div>', md_text, flags=re.M)
    md_text = re.sub(r"\\\\\[(\d+)px\]", r'<div style="height:\1px"></div>', md_text)
    html = markdown.markdown(md_text, extensions=["def_list", "tables", "md_in_html", "sane_lists"])
    # Each "term : def : def" group becomes its own flex row (same trick as the original).
    html = re.sub(r"<dl>(.*?)</dl>", lambda m: "<dl>" + m.group(1).replace("</dd>\n<dt>", "</dd>\n</dl>\n<dl>\n<dt>") + "</dl>",
                  html, flags=re.S)
    return html


def style_css(s):
    """Per-resume CSS: the user's styles applied to .resume."""
    s = {**DEFAULT_STYLES, **(s or {})}
    lh = float(s["lineHeight"])
    return (f".resume {{ font-family: {s['font']}; font-size: {int(s['fontSize'])}px; }}\n"
            f".resume a, .resume h1, .resume h2, .resume h3 {{ color: {s['themeColor']}; }}\n"
            f".resume h1, .resume h2 {{ border-bottom-color: {s['themeColor']}; }}\n"
            f".resume h2 {{ margin-top: {int(s['paragraphSpace']) + 10}px; }}\n"
            f".resume p, .resume li {{ line-height: {lh:.2f}; }}\n"
            f".resume h2, .resume h3 {{ line-height: {lh * 1.154:.2f}; }}\n"
            f".resume dl {{ line-height: {lh * 1.038:.2f}; }}\n"
            f".page {{ padding: {int(s['margin'])}px; }}\n"
            f"@page {{ size: {s['paper']}; margin: {int(s['margin'])}px; }}\n")


def init(app, db, now, uid):
    """Register resume routes on the Flask app. `uid()` is the signed-in account's id: every query
    is limited to that account's resumes."""
    def styles_of(r):
        try:
            return {**DEFAULT_STYLES, **json.loads(r["styles"] or "{}")}
        except json.JSONDecodeError:
            return dict(DEFAULT_STYLES)

    def get(rid):
        r = db().execute("SELECT * FROM resumes WHERE id = ? AND user_id = ?", (rid, uid())).fetchone()
        if not r:
            abort(404)
        return r

    def create(name, md_text, styles):
        cur = db().execute("INSERT INTO resumes (user_id, name, markdown, styles, created_at, updated_at) "
                           "VALUES (?,?,?,?,?,?)", (uid(), name, md_text, json.dumps(styles), now(), now()))
        db().commit()
        return cur.lastrowid

    @app.context_processor
    def inject_resumes():
        return {"all_resumes": lambda: db().execute("SELECT id, name FROM resumes WHERE user_id = ? ORDER BY name",
                                                    (uid(),)).fetchall()}

    @app.route("/resumes", methods=["GET", "POST"])
    def resumes():
        if request.method == "POST":
            rid = create(request.form.get("name") or "My resume", DEFAULT_MARKDOWN, DEFAULT_STYLES)
            return redirect(url_for("resume_edit", rid=rid))
        rows = db().execute("""SELECT r.*, (SELECT COUNT(*) FROM jobs j WHERE j.resume_id = r.id) n_jobs
                               FROM resumes r WHERE r.user_id = ? ORDER BY r.updated_at DESC""", (uid(),)).fetchall()
        return render_template("resumes.html", resumes=rows)

    @app.route("/resume/<int:rid>")
    def resume_edit(rid):
        r = get(rid)
        jobs = db().execute("SELECT id, company, title, description FROM jobs WHERE resume_id = ? AND user_id = ?",
                            (rid, uid())).fetchall()
        return render_template("resume_edit.html", r=r, styles=styles_of(r), fonts=FONTS,
                               html=render(r["markdown"]), css=style_css(styles_of(r)), jobs=jobs)

    @app.post("/resume/<int:rid>/save")
    def resume_save(rid):
        get(rid)
        data = request.get_json()
        styles = {**DEFAULT_STYLES, **(data.get("styles") or {})}
        db().execute("UPDATE resumes SET markdown = ?, styles = ?, name = COALESCE(NULLIF(?, ''), name), updated_at = ? "
                     "WHERE id = ? AND user_id = ?",
                     (data.get("markdown", ""), json.dumps(styles), data.get("name", ""), now(), rid, uid()))
        db().commit()
        return jsonify(html=render(data.get("markdown", "")), css=style_css(styles))

    @app.route("/resume/<int:rid>/pdf")
    def resume_pdf(rid):
        r = get(rid)
        return render_template("resume_print.html", r=r, html=render(r["markdown"]), css=style_css(styles_of(r)))

    @app.post("/resume/<int:rid>/duplicate")
    def resume_duplicate(rid):
        r = get(rid)
        new = create(f"{r['name']} (copy)", r["markdown"], styles_of(r))
        return redirect(url_for("resume_edit", rid=new))

    @app.post("/resume/<int:rid>/delete")
    def resume_delete(rid):
        get(rid)
        db().execute("UPDATE jobs SET resume_id = NULL WHERE resume_id = ? AND user_id = ?", (rid, uid()))
        db().execute("DELETE FROM resumes WHERE id = ? AND user_id = ?", (rid, uid()))
        db().commit()
        return redirect(url_for("resumes"))
