"""Turn job URLs and company job boards into plain job dicts.

A job dict has: url, company, title, location, remote (bool), description, source, posted_at.
"""
import html
import ipaddress
import json
import re
import socket
from urllib.parse import parse_qs, urljoin, urlparse

import requests
from bs4 import BeautifulSoup

HEADERS = {
    "User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/130.0 Safari/537.36",
    "Accept-Language": "en-US,en;q=0.9",
}
TIMEOUT = 20


MAX_REDIRECTS = 5


def _public(url):
    """Refuse addresses that are not on the public internet. Anyone with an account can make the
    server fetch a URL, so it must not reach the server itself or the networks around it."""
    parts = urlparse(url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise ValueError("only http and https addresses can be read")
    try:
        infos = socket.getaddrinfo(parts.hostname, parts.port or (443 if parts.scheme == "https" else 80))
    except socket.gaierror:
        raise ValueError(f"can't find {parts.hostname}") from None
    for info in infos:
        if not ipaddress.ip_address(info[4][0].split("%")[0]).is_global:
            raise ValueError(f"{parts.hostname} is not a public address")


def _get(url, **kw):
    # Redirects are followed here, so that each address on the way is checked too.
    for _ in range(MAX_REDIRECTS + 1):
        _public(url)
        r = requests.get(url, headers=HEADERS, timeout=TIMEOUT, allow_redirects=False, **kw)
        if r.is_redirect:
            url = urljoin(url, r.headers["Location"])
            kw.pop("params", None)  # already part of the address it redirected from
            continue
        r.raise_for_status()
        return r
    raise ValueError("too many redirects")


def html_to_text(s):
    if not s:
        return ""
    text = BeautifulSoup(s, "html.parser").get_text("\n")
    return re.sub(r"\n{3,}", "\n\n", text).strip()


# --------------------------------------------------------------------------- Ashby

def _ashby_job(org, j):
    locs = [j.get("location") or ""] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
    location = "; ".join(l for l in locs if l)
    remote = bool(j.get("isRemote")) or j.get("workplaceType") == "Remote"
    return {
        "url": j["jobUrl"],
        "company": org,
        "title": j.get("title", ""),
        "location": location,
        "remote": remote,
        "description": j.get("descriptionPlain") or html_to_text(j.get("descriptionHtml")),
        "source": "ashby",
        "posted_at": (j.get("publishedAt") or "")[:10],
    }


def ashby_board(slug):
    d = _get(f"https://api.ashbyhq.com/posting-api/job-board/{slug}").json()
    return [_ashby_job(slug, j) for j in d.get("jobs", []) if j.get("isListed", True)]


# --------------------------------------------------------------------- Greenhouse

def _gh_job(slug, j):
    loc = (j.get("location") or {}).get("name", "")
    return {
        "url": j.get("absolute_url", ""),
        "company": slug,
        "title": j.get("title", ""),
        "location": loc,
        "remote": "remote" in loc.lower(),
        "description": html_to_text(html.unescape(j.get("content") or "")),
        "source": "greenhouse",
        "posted_at": (j.get("first_published") or j.get("updated_at") or "")[:10],
    }


def greenhouse_board(slug):
    d = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs", params={"content": "true"}).json()
    return [_gh_job(slug, j) for j in d.get("jobs", [])]


# -------------------------------------------------------------------------- Lever

def _lever_job(slug, j):
    cats = j.get("categories") or {}
    locs = cats.get("allLocations") or [cats.get("location") or ""]
    location = "; ".join(l for l in locs if l)
    desc = [j.get("descriptionPlain") or ""]
    for lst in j.get("lists") or []:
        desc.append(lst.get("text", "") + "\n" + html_to_text(lst.get("content", "")))
    desc.append(j.get("additionalPlain") or "")
    return {
        "url": j.get("hostedUrl", ""),
        "company": slug,
        "title": j.get("text", ""),
        "location": location,
        "remote": j.get("workplaceType") == "remote" or "remote" in location.lower(),
        "description": "\n\n".join(d for d in desc if d).strip(),
        "source": "lever",
        "posted_at": "",
    }


def lever_board(slug):
    d = _get(f"https://api.lever.co/v0/postings/{slug}", params={"mode": "json"}).json()
    return [_lever_job(slug, j) for j in d]


BOARDS = {"ashby": ashby_board, "greenhouse": greenhouse_board, "lever": lever_board}


def parse_board_url(url):
    """'https://jobs.ashbyhq.com/clickhouse' -> ('ashby', 'clickhouse'). None if unknown."""
    p = urlparse(url.strip())
    parts = [x for x in p.path.split("/") if x]
    host = p.netloc.lower()
    if not parts:
        return None
    if host.endswith("ashbyhq.com"):
        return "ashby", parts[0]
    if "greenhouse.io" in host:
        if parts[0] == "embed":  # boards.greenhouse.io/embed/job_board?for=slug
            slug = parse_qs(p.query).get("for", [None])[0]
            return ("greenhouse", slug) if slug else None
        return "greenhouse", parts[0]
    if host.endswith("lever.co"):
        return "lever", parts[0]
    return None


# ------------------------------------------------------------------ Single job URL

def fetch_job(url):
    """Best effort: returns a job dict (possibly with empty fields). Raises on network errors."""
    url = url.strip()
    p = urlparse(url)
    host = p.netloc.lower()
    parts = [x for x in p.path.split("/") if x]

    if host.endswith("ashbyhq.com") and len(parts) >= 2:
        org, job_id = parts[0], parts[1]
        d = _get(f"https://api.ashbyhq.com/posting-api/job-board/{org}").json()
        for j in d.get("jobs", []):
            if j["id"] == job_id:
                return _ashby_job(org, j)

    if "greenhouse.io" in host and "jobs" in parts and ".eu." not in host:
        slug = parts[0]
        job_id = parts[parts.index("jobs") + 1]
        j = _get(f"https://boards-api.greenhouse.io/v1/boards/{slug}/jobs/{job_id}").json()
        return _gh_job(slug, j)

    if host.endswith("lever.co") and len(parts) >= 2:
        api = "api.eu.lever.co" if ".eu." in host else "api.lever.co"
        j = _get(f"https://{api}/v0/postings/{parts[0]}/{parts[1]}").json()
        return _lever_job(parts[0], j)

    if "linkedin.com" in host:
        # Normalise search/collections URLs (…?currentJobId=123) to the public job page.
        job_id = parse_qs(p.query).get("currentJobId", [None])[0]
        m = re.search(r"/jobs/view/(?:[^/]*-)?(\d+)", p.path)
        job_id = job_id or (m and m.group(1))
        if job_id:
            url = f"https://www.linkedin.com/jobs/view/{job_id}/"
        job = _generic(url)
        job["source"] = "linkedin"
        return job

    soup = BeautifulSoup(_get(url).text, "html.parser")
    # Many career sites are a page of their own on top of an applicant tracking system: their
    # "Apply" link goes to the job on Ashby, Greenhouse or Lever, which has it all, exactly.
    if ats_url := _ats_job_link(soup, url):
        try:
            job = fetch_job(ats_url)
        except Exception:
            job = None
        if job and job.get("title"):
            # The tracking system only knows the company by its short name ("monumental").
            if site := _meta(soup, "og:site_name"):
                job["company"] = site
            return job
    return _generic(url, soup)


# Job pages on the tracking systems above, as a career page links to them.
ATS_JOB = re.compile(
    r"https?://(?:jobs\.ashbyhq\.com/[^/\s\"'?#]+/[0-9a-f-]{36}"
    r"|(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/[^/\s\"'?#]+/jobs/\d+"
    r"|jobs(?:\.eu)?\.lever\.co/[^/\s\"'?#]+/[0-9a-f-]{36})", re.I)


def _ats_job_link(soup, url):
    """The first link on the page to a job on Ashby, Greenhouse or Lever, unless the page is one."""
    for a in soup.find_all("a", href=True):
        if (m := ATS_JOB.match(a["href"])) and urlparse(m.group(0)).netloc != urlparse(url).netloc:
            return m.group(0)
    return None


def _meta(soup, prop):
    tag = soup.find("meta", property=prop) or soup.find("meta", attrs={"name": prop})
    return (tag.get("content") or "").strip() if tag else ""


def _generic(url, soup=None):
    """Any page: try schema.org JobPosting JSON-LD, then the page itself and its OpenGraph tags."""
    soup = soup or BeautifulSoup(_get(url).text, "html.parser")
    job = {"url": url, "company": "", "title": "", "location": "", "remote": False,
           "description": "", "source": urlparse(url).netloc, "posted_at": ""}

    for tag in soup.find_all("script", type="application/ld+json"):
        try:
            data = json.loads(tag.string or "")
        except (json.JSONDecodeError, TypeError):
            continue
        items = data if isinstance(data, list) else data.get("@graph", [data])
        for it in items:
            if isinstance(it, dict) and it.get("@type") == "JobPosting":
                _fill_from_jsonld(job, it)
                return job

    page_title = _meta(soup, "og:title") or (soup.title.string.strip() if soup.title and soup.title.string else "")
    summary = _meta(soup, "og:description") or _meta(soup, "description")
    h1 = soup.find("h1")
    heading = h1.get_text(" ", strip=True) if h1 else ""

    # The job's own heading beats the page title, which usually carries the company too.
    job["title"] = heading if 0 < len(heading) <= 120 else page_title
    job["company"] = _meta(soup, "og:site_name") or _company_from(page_title, job["title"], summary)
    job["location"] = _location_from(summary, h1)
    job["remote"] = "remote" in job["location"].lower()
    job["description"] = _main_text(soup) or summary
    _linkedin_extras(job, url, soup)
    return job


def _company_from(page_title, title, summary):
    """"Monumental · Software Engineer", "Engineer | Monumental", "Engineer at Monumental"."""
    for part in re.split(r"\s+[·|–—-]\s+", page_title):
        if part and part.strip() != title and len(part) <= 60:
            return part.strip()
    m = re.search(r"\bat ([A-Z][\w&.' -]{1,40}?)(?: in |[.,]|$)", summary or "")
    return m.group(1).strip() if m else ""


def _location_from(summary, h1):
    """"… at Monumental in Amsterdam." or the short line under the heading ("Amsterdam, Full-time")."""
    m = re.search(r"\bin ([A-Z][\w .'-]{1,40}?)(?:[.,;]| for | as |$)", summary or "")
    if m:
        return m.group(1).strip()
    line = h1.find_next(["p", "div", "span"]) if h1 else None
    text = line.get_text(" ", strip=True) if line else ""
    if 0 < len(text) <= 80 and "," in text:
        return text.split(",")[0].strip()
    return ""


def _main_text(soup):
    """The page's main content as text: <main>, <article> or the element marked as main."""
    for el in (soup.find("main"), soup.find("article"), soup.find(attrs={"role": "main"})):
        if el:
            for junk in el.find_all(["script", "style", "nav", "header", "footer", "form"]):
                junk.decompose()
            text = re.sub(r"\n{3,}", "\n\n", el.get_text("\n", strip=True))
            if len(text) > 200:
                return text
    return ""


def _fill_from_jsonld(job, it):
    job["title"] = it.get("title", "")
    org = it.get("hiringOrganization") or {}
    job["company"] = org.get("name", "") if isinstance(org, dict) else str(org)
    locs = it.get("jobLocation") or []
    locs = locs if isinstance(locs, list) else [locs]
    names = []
    for l in locs:
        a = (l or {}).get("address") or {}
        if isinstance(a, dict):
            country = a.get("addressCountry")
            country = country.get("name") if isinstance(country, dict) else country
            names.append(", ".join(x for x in [a.get("addressLocality"), country] if x))
    job["location"] = "; ".join(n for n in names if n)
    job["remote"] = it.get("jobLocationType") == "TELECOMMUTE"
    if job["remote"]:
        job["location"] = (job["location"] + " (Remote)").strip()
    job["description"] = html_to_text(html.unescape(it.get("description", "")))
    job["posted_at"] = (it.get("datePosted") or "")[:10]


def _linkedin_extras(job, url, soup=None):
    """LinkedIn's logged-out job page has stable-ish CSS classes; use them if present."""
    if "linkedin.com" not in url:
        return
    soup = soup or BeautifulSoup(_get(url).text, "html.parser")
    pick = lambda sel: (el.get_text(" ", strip=True) if (el := soup.select_one(sel)) else "")
    job["title"] = pick(".top-card-layout__title") or job["title"]
    job["company"] = pick(".topcard__org-name-link") or job["company"]
    job["location"] = pick(".topcard__flavor--bullet") or job["location"]
    job["remote"] = job["remote"] or "remote" in job["location"].lower()
    d = soup.select_one(".show-more-less-html__markup")
    if d:
        job["description"] = d.get_text("\n", strip=True)
