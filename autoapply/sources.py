"""Job discovery from public ATS job-board APIs (no auth, no scraping of HTML)."""
from __future__ import annotations

import html
import json
import random
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path

import requests

TIMEOUT = 20
UA = {"User-Agent": "autoapply/1.0 (personal job search)"}


@dataclass
class Job:
    source: str          # greenhouse | lever | ashby
    company: str
    job_id: str
    title: str
    location: str
    url: str             # public posting page
    apply_url: str       # page that holds the application form
    description: str = ""
    extra: dict = field(default_factory=dict)

    @property
    def key(self) -> str:
        return f"{self.source}:{self.company}:{self.job_id}"


def _iso(v) -> str:
    """A posting date from a job feed (ISO text, or milliseconds since 1970) as a plain UTC date-time; '' when unreadable."""
    from datetime import datetime, timezone
    try:
        if isinstance(v, (int, float)) or str(v).isdigit():
            n = float(v)
            t = datetime.fromtimestamp(n / 1000 if n > 1e11 else n, timezone.utc)
        else:
            t = datetime.fromisoformat(str(v).strip().replace("Z", "+00:00"))
            if t.tzinfo is None:
                t = t.replace(tzinfo=timezone.utc)
        return t.astimezone(timezone.utc).replace(tzinfo=None).isoformat(timespec="seconds")
    except Exception:
        return ""


def _wd_posted(text: str) -> str:
    """Workday's 'Posted Today' / 'Posted Yesterday' / 'Posted 5 Days Ago' / 'Posted 30+ Days Ago' as a date."""
    from datetime import datetime, timedelta
    low = (text or "").lower()
    if "today" in low:
        days = 0
    elif "yesterday" in low:
        days = 1
    else:
        m = re.search(r"(\d+)\s*\+?\s*day", low)
        if not m:
            return ""
        days = int(m.group(1)) + (1 if "+" in low else 0)
    return (datetime.utcnow() - timedelta(days=days)).replace(microsecond=0).isoformat(timespec="seconds")


def _strip_html(s: str) -> str:
    s = html.unescape(s or "")
    s = re.sub(r"<(br|/p|/li|/h\d)[^>]*>", "\n", s, flags=re.I)
    s = re.sub(r"<[^>]+>", "", s)
    s = html.unescape(s)
    return re.sub(r"\n{3,}", "\n\n", s).strip()


_GH_LOCK = threading.Lock()
_GH_PAUSE = [0.0]          # (2026-12-26) when Greenhouse says "too many requests", every board read waits until this time


def _gh_get(url: str, **kw):
    """A Greenhouse board read that waits out "429 Too Many Requests" instead of skipping the board: about 85 boards a day
    were being skipped that way (Dec 23-26). All threads pause together, then try again, up to 5 times."""
    import random
    for attempt in range(5):
        with _GH_LOCK:
            wait = _GH_PAUSE[0] - time.time()
        if wait > 0:
            time.sleep(wait)
        r = requests.get(url, headers=UA, timeout=TIMEOUT, **kw)
        if r.status_code != 429:
            return r
        try:
            after = float(r.headers.get("Retry-After") or 0)
        except ValueError:
            after = 0
        pause = max(after, 5 * 2 ** attempt) + random.uniform(0, 2)
        with _GH_LOCK:
            _GH_PAUSE[0] = max(_GH_PAUSE[0], time.time() + pause)
    return r


def greenhouse(token: str) -> list[Job]:
    r = _gh_get(f"https://boards-api.greenhouse.io/v1/boards/{token}/jobs", params={"content": "true"})
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        url = j.get("absolute_url") or f"https://job-boards.greenhouse.io/{token}/jobs/{j['id']}"
        out.append(Job(
            source="greenhouse", company=token, job_id=str(j["id"]),
            title=j.get("title", ""), location=(j.get("location") or {}).get("name", ""),
            url=url, apply_url=f"https://job-boards.greenhouse.io/{token}/jobs/{j['id']}",
            description=_strip_html(j.get("content", "")),
            extra={**({"company_name": j["company_name"]} if j.get("company_name") else {}),
                   **({"posted": _iso(j.get("first_published") or j.get("updated_at"))} if (j.get("first_published") or j.get("updated_at")) else {})}))
    return out


def lever(company: str) -> list[Job]:
    r = requests.get(f"https://api.lever.co/v0/postings/{company}",
                     params={"mode": "json"}, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json():
        cats = j.get("categories") or {}
        desc = j.get("descriptionPlain") or _strip_html(j.get("description", ""))
        for lst in j.get("lists", []):
            desc += f"\n\n{lst.get('text','')}\n{_strip_html(lst.get('content',''))}"
        desc += "\n\n" + (j.get("additionalPlain") or "")
        out.append(Job(
            source="lever", company=company, job_id=j["id"], title=j.get("text", ""),
            location=cats.get("location", "") or ", ".join(cats.get("allLocations", []) or []),
            url=j.get("hostedUrl", ""), apply_url=j.get("applyUrl") or j.get("hostedUrl", "") + "/apply",
            description=desc.strip(), extra={"workplace": j.get("workplaceType"),
                                             **({"posted": _iso(j["createdAt"])} if j.get("createdAt") else {})}))
    return out


def ashby(org: str) -> list[Job]:
    r = requests.get(f"https://api.ashbyhq.com/posting-api/job-board/{org}",
                     params={"includeCompensation": "true"}, headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json().get("jobs", []):
        if j.get("isListed") is False:
            continue
        loc = j.get("location", "")
        if j.get("isRemote"):
            loc = f"{loc} (Remote)".strip()
        job_url = j.get("jobUrl", "")
        out.append(Job(
            source="ashby", company=org, job_id=j["id"], title=j.get("title", ""),
            location=loc, url=job_url,
            apply_url=j.get("applyUrl") or (job_url.rstrip("/") + "/application"),
            description=j.get("descriptionPlain") or _strip_html(j.get("descriptionHtml", "")),
            extra={"comp": (j.get("compensation") or {}).get("compensationTierSummary"),
                   **({"posted": _iso(j["publishedAt"])} if j.get("publishedAt") else {})}))
    return out


SEARCH: dict = {}          # set by main: the search settings (title/location gates, workday_queries, ...)
KNOWN: dict = {}           # set by main: job key -> status for jobs already in the database (their detail pages need no second look)
DETAIL_CAP = 80            # detail pages read per big board per run


def _needs_detail(job: "Job", gate: dict, any_title: bool = False) -> bool:
    """Only postings that could still be wanted, and that the database has not already decided, get their detail page read.
    any_title: the list did not say where the job is ('2 Locations', or nothing), so every posting that passes the title
    filters is read: its detail page is the only place its cities are named."""
    st = KNOWN.get(job.key)
    if st and st not in ("queued", "new"):
        return False
    if SEARCH and prefilter(job, gate):
        return False
    if any_title:
        return True
    keys = (SEARCH or {}).get("_title_keys")
    return not keys or any(k in job.title.lower() for k in keys)

WD_ROLES = ["operations", "coordinator", "analyst", "associate", "supply chain"]
WD_PLACES = ["Denver", "Los Angeles", "New York", "Remote"]
_MANY_LOCS = re.compile(r"^\s*(\d+|multiple|various)\s+locations?\s*$", re.I)


def unresolved_location(loc: str) -> bool:
    """'3 Locations' / 'Multiple Locations' / nothing at all: the job list did not say where the job is."""
    return bool(_MANY_LOCS.match(loc or "")) or not (loc or "").strip()


_WD_GATES: dict = {}
_WD_LOCK = threading.Lock()
_WD_NEXT: dict = {}        # data centre -> earliest moment (time.monotonic) the next request to it may start
WD_GAP = 0.5               # seconds between the starts of two requests to one Workday data centre
WD_DEADLINE = 0.0          # set by discover(): after this moment (time.monotonic) no new Workday board is started
                           # (the rest are read first at the next search), and a big board's searches stop early
# Workday's career sites sit behind Cloudflare, which at times answers cloud machines with a bot check ('429' with
# 'Cf-Mitigated: challenge') instead of the page. That is a human check: it is never worked around and never retried.
# After one, Workday is left alone for a minute; after WD_MAX_CHECKS in a row, until the next search.
WD_MAX_CHECKS = 3
_WD_CHECKS = 0             # Cloudflare checks in a row (a normal answer resets it)
_WD_HELD_UNTIL = 0.0       # time.monotonic() before which no Workday request starts (after a Cloudflare check)
WD_HELD = False            # Workday kept checking: no more Workday requests in this search


class Deferred(Exception):
    """This board was not read: the search's time for Workday ran out. It is read first at the next search."""


def _wd_key(url: str) -> str:
    m = re.search(r"\.(wd\d+)\.myworkdayjobs\.com", url)
    return m.group(1) if m else "wd"


def _wd_gate(url: str) -> threading.BoundedSemaphore:
    """Workday rate-limits per data centre (wd1, wd5, ...): at most 2 requests at a time to each one."""
    with _WD_LOCK:
        return _WD_GATES.setdefault(_wd_key(url), threading.BoundedSemaphore(2))


def _wd_turn(key: str):
    """Requests to one data centre start at least WD_GAP seconds apart, and none during a pause after a 429."""
    if WD_HELD:
        raise Deferred("Workday keeps answering with a bot check")
    with _WD_LOCK:
        now = time.monotonic()
        start = max(now, _WD_NEXT.get(key, 0.0), _WD_HELD_UNTIL)
        _WD_NEXT[key] = start + WD_GAP
    if start > now:
        time.sleep(start - now)


def _wd_request(method: str, url: str, **kw) -> requests.Response:
    """GET/POST with polite retries on 'Too Many Requests' (429) and temporary errors, honouring Retry-After. Requests to
    one data centre are spaced out, and a 429 pauses every board on that data centre, not just the one that got it (the
    limit is Workday's, per data centre: hammering it with the other boards only made them fail too)."""
    kw.setdefault("timeout", TIMEOUT)
    key = _wd_key(url)
    r = None
    global _WD_CHECKS, _WD_HELD_UNTIL, WD_HELD
    for attempt in range(4):
        _wd_turn(key)
        with _wd_gate(url):
            r = (requests.post if method == "POST" else requests.get)(url, **kw)
        if str((getattr(r, "headers", None) or {}).get("Cf-Mitigated", "")).lower() == "challenge":
            with _WD_LOCK:                    # a bot check, not a rate limit: no retry, and Workday is left alone a while
                _WD_CHECKS += 1
                _WD_HELD_UNTIL = max(_WD_HELD_UNTIL, time.monotonic() + 60)
                if _WD_CHECKS >= WD_MAX_CHECKS:
                    WD_HELD = True
            break
        if r.status_code < 400:
            _WD_CHECKS = 0
        if r.status_code not in (429, 502, 503, 504) or attempt == 3:
            break
        try:
            wait = float((getattr(r, "headers", None) or {}).get("Retry-After") or 0)
        except (TypeError, ValueError):
            wait = 0
        wait = min(wait or 5 * 2 ** attempt, 60) + random.uniform(0, 1.5)
        if r.status_code == 429:          # the whole data centre waits (the next _wd_turn sleeps until then)
            with _WD_LOCK:
                _WD_NEXT[key] = max(_WD_NEXT.get(key, 0.0), time.monotonic() + wait)
        else:
            time.sleep(wait)
    r.raise_for_status()
    return r


def _wd_post(api: str, offset: int, text: str, facets: dict | None = None):
    return _wd_request("POST", f"{api}/jobs", json={"appliedFacets": facets or {}, "limit": 20, "offset": offset, "searchText": text},
                       headers={**UA, "Content-Type": "application/json"}).json()


def wd_la_facets(first: dict) -> dict:
    """{filter name: [ids]} of a Workday board's location filters that are in the Los Angeles area ('Burbank, CA',
    'CA - Santa Monica', 'Los Angeles, California, United States'), from the filters its first page lists."""
    out: dict = {}

    def walk(facets):
        for f in facets or []:
            if not isinstance(f, dict):
                continue
            param = str(f.get("facetParameter") or "")
            vals = f.get("values") or []
            if vals and isinstance(vals[0], dict) and "values" in vals[0]:
                walk(vals)                                    # a group of filters (locationMainGroup -> locations, ...)
            elif re.search(r"location", param, re.I) and not re.search(r"country|region|type|remote", param, re.I):
                for v in vals:
                    if isinstance(v, dict) and v.get("id") and la_area(str(v.get("descriptor") or "")):
                        out.setdefault(param, []).append(v["id"])
    walk(first.get("facets"))
    return out


def workday_search(spec: str, text: str, limit_pages: int = 1) -> list[Job]:
    """Postings on one Workday career site that match a search text (a job title): used to find one posting on a big board."""
    parts = spec.split("/")
    tenant, wd, site = parts[0], parts[1], parts[2]
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    out = []
    for page in range(limit_pages):
        data = _wd_post(api, page * 20, text)
        for p in data.get("jobPostings") or []:
            path = p.get("externalPath", "")
            if path:
                out.append(Job(source="workday", company=tenant, job_id=path.rsplit("_", 1)[-1] or path, title=p.get("title", ""),
                               location=p.get("locationsText", "") or "", url=f"{base}/{site}{path}", apply_url=f"{base}/{site}{path}",
                               description=p.get("title", "")))
        if len(data.get("jobPostings") or []) < 20:
            break
    return out


def workday(spec: str) -> list[Job]:
    """spec = 'tenant/wd5/SiteName' (optionally '/Display Name'). Uses Workday's public career-site JSON.

    A small career site is read in full. A big one (thousands of postings) is searched instead: role word x city word
    (search.workday_queries / workday_places), so the postings you could actually want are not buried under the rest."""
    parts = spec.split("/")
    tenant, wd, site = parts[0], parts[1], parts[2]
    display = parts[3] if len(parts) > 3 else ""
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    s = SEARCH or {}
    seen: set[str] = set()
    posts: list[dict] = []

    def take(data) -> int:
        n = 0
        for p in data.get("jobPostings") or []:
            path = p.get("externalPath", "")
            req = path.rsplit("_", 1)[-1] if "_" in path else path      # the same requisition listed under two cities
            if path and path not in seen and req not in seen:
                seen.add(path)
                seen.add(req)
                posts.append(p)
                n += 1
        return n

    if WD_DEADLINE and time.monotonic() > WD_DEADLINE:
        raise Deferred(spec)
    first = _wd_post(api, 0, "")              # a failure here is the board's error; later failures only cost coverage
    take(first)
    total = int(first.get("total") or 0)      # Workday reports the total on the first page only
    full_pages = int(s.get("workday_full_pages", 10))
    try:
        if total <= 20 * full_pages:
            offset = 20
            while offset < total:
                if not take(_wd_post(api, offset, "")):
                    break
                offset += 20
        else:
            la = wd_la_facets(first) if s.get("la_area") else {}
            if la:
                # every posting this big board lists anywhere in the Los Angeles area (Burbank, Santa Monica, El Segundo...),
                # whatever its title: a search for 'operations Los Angeles' only found the ones that say 'Los Angeles'
                for page in range(int(s.get("workday_la_pages", 10))):
                    if WD_DEADLINE and time.monotonic() > WD_DEADLINE + 120:
                        raise requests.RequestException("time for Workday is up")
                    data = _wd_post(api, page * 20, "", la)
                    take(data)
                    if len(data.get("jobPostings") or []) < 20:
                        break
            roles = s.get("workday_queries") or WD_ROLES
            places = s.get("workday_places") or WD_PLACES
            pages = int(s.get("workday_pages", 2))
            for role in roles:
                for place in places:
                    for page in range(pages):
                        if WD_DEADLINE and time.monotonic() > WD_DEADLINE + 120:
                            raise requests.RequestException("time for Workday is up")   # keep what was found
                        data = _wd_post(api, page * 20, f"{role} {place}".strip())
                        take(data)
                        if len(data.get("jobPostings") or []) < 20:
                            break
    except (requests.RequestException, Deferred):
        pass                                  # what was found before the board stopped answering is kept

    out, details = [], 0
    for p in posts:
        path = p.get("externalPath", "")
        job = Job(source="workday", company=tenant, job_id=path.rsplit("_", 1)[-1] or path, title=p.get("title", ""),
                  location=p.get("locationsText", "") or "", url=f"{base}/{site}{path}", apply_url=f"{base}/{site}{path}",
                  description=p.get("title", ""), extra={**({"company_name": display} if display else {}),
                                                         **({"posted": _wd_posted(p.get("postedOn", ""))} if p.get("postedOn") else {})})
        many = unresolved_location(job.location)
        gate = {**s, "locations_include": [], "_onsite_ok": []} if many else s      # '2 Locations' (or none given): the real cities are in the detail page
        if details < DETAIL_CAP and _needs_detail(job, gate, any_title=many):
            try:
                d = _wd_request("GET", f"{api}{path}", headers=UA).json().get("jobPostingInfo", {})
                job.description = _strip_html(d.get("jobDescription", "")) or job.description
                places = [x for x in [d.get("location")] + list(d.get("additionalLocations") or []) if x]
                if places and (many or not job.location):
                    job.location = "; ".join(dict.fromkeys(places))
                details += 1
            except Exception:
                pass
        out.append(job)
    return out


def _place(*parts) -> str:
    return ", ".join(str(p).strip() for p in parts if p and str(p).strip())


def workable(slug: str) -> list[Job]:
    """apply.workable.com public widget feed (no key)."""
    r = requests.get(f"https://apply.workable.com/api/v1/widget/accounts/{slug}", params={"details": "true"},
                     headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    data = r.json()
    cname = data.get("name") or ""
    for j in data.get("jobs", []) or []:
        code = j.get("shortcode") or j.get("code")
        if not code:
            continue
        loc = _place(j.get("city"), j.get("state"), j.get("country"))
        if j.get("telecommuting"):
            loc = f"{loc} (Remote)".strip()
        url = j.get("url") or f"https://apply.workable.com/j/{code}"
        out.append(Job(source="workable", company=slug, job_id=str(code), title=j.get("title", ""), location=loc, url=url,
                       apply_url=j.get("application_url") or url.rstrip("/") + "/apply",
                       description=_strip_html(j.get("description", "")), extra={"company_name": cname} if cname else {}))
    return out


def bamboohr(slug: str) -> list[Job]:
    """{slug}.bamboohr.com public careers list (no key)."""
    base = f"https://{slug}.bamboohr.com"
    r = requests.get(f"{base}/careers/list", headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out, details = [], 0
    for j in (r.json().get("result") or []):
        jid = j.get("id")
        if jid is None:
            continue
        loc_d = j.get("location") or {}
        loc = _place(loc_d.get("city"), loc_d.get("state")) if isinstance(loc_d, dict) else str(loc_d)
        if j.get("isRemote"):
            loc = f"{loc} (Remote)".strip()
        job = Job(source="bamboohr", company=slug, job_id=str(jid), title=j.get("jobOpeningName", ""), location=loc,
                  url=f"{base}/careers/{jid}", apply_url=f"{base}/careers/{jid}", description=j.get("jobOpeningName", ""))
        if details < 40 and _needs_detail(job, SEARCH):
            try:
                d = requests.get(f"{base}/careers/{jid}/detail", headers=UA, timeout=TIMEOUT).json()
                info = (d.get("result") or {}).get("jobOpening") or {}
                job.description = _strip_html(info.get("description", "")) or job.description
                if info.get("compensation"):
                    job.description += f"\nSalary: {info['compensation']}"
                details += 1
            except Exception:
                pass
        out.append(job)
    return out


def recruitee(slug: str) -> list[Job]:
    """{slug}.recruitee.com public careers API (no key)."""
    r = requests.get(f"https://{slug}.recruitee.com/api/offers/", headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for o in r.json().get("offers", []) or []:
        url = o.get("careers_url") or ""
        if not url:
            continue
        loc = o.get("location") or _place(o.get("city"), o.get("state_code"), o.get("country_code"))
        if o.get("remote"):
            loc = f"{loc} (Remote)".strip()
        out.append(Job(source="recruitee", company=slug, job_id=str(o.get("id") or o.get("slug")), title=o.get("title", ""),
                       location=loc, url=url, apply_url=o.get("careers_apply_url") or url.rstrip("/") + "/c/new",
                       description=_strip_html((o.get("description") or "") + "\n" + (o.get("requirements") or "")),
                       extra={"company_name": o["company_name"]} if o.get("company_name") else {}))
    return out


def breezy(slug: str) -> list[Job]:
    """{slug}.breezy.hr public JSON feed (no key)."""
    r = requests.get(f"https://{slug}.breezy.hr/json", headers=UA, timeout=TIMEOUT)
    r.raise_for_status()
    out = []
    for j in r.json() or []:
        if not isinstance(j, dict) or not j.get("url"):
            continue
        loc = j.get("location") or {}
        name = loc.get("name") if isinstance(loc, dict) else str(loc)
        if isinstance(loc, dict) and loc.get("is_remote"):
            name = f"{name or ''} (Remote)".strip()
        co = (j.get("company") or {}).get("name") if isinstance(j.get("company"), dict) else ""
        out.append(Job(source="breezy", company=slug, job_id=str(j.get("id") or j.get("friendly_id")), title=j.get("name", ""),
                       location=name or "", url=j["url"], apply_url=j["url"], description=_strip_html(j.get("description", "") or ""),
                       extra={"company_name": co} if co else {}))
    return out


def smartrecruiters(slug: str) -> list[Job]:
    """api.smartrecruiters.com public postings feed (no key): US postings at entry-level / associate experience, 100 per page.
    The posting page is jobs.smartrecruiters.com/<company>/<id>-<title>; the application form opens from there."""
    out, offset = [], 0
    while offset < 500:
        r = requests.get(f"https://api.smartrecruiters.com/v1/companies/{slug}/postings",
                         params={"limit": 100, "offset": offset, "country": "us"}, headers=UA, timeout=TIMEOUT)
        r.raise_for_status()
        data = r.json()
        items = data.get("content") or []
        for o in items:
            loc = o.get("location") or {}
            if (loc.get("country") or "us").lower() != "us" or not o.get("name"):
                continue
            lvl = ((o.get("experienceLevel") or {}).get("id") or "").lower()
            if lvl and lvl not in ("entry_level", "associate"):
                continue                                    # mid-senior, director, executive: above your level
            place = loc.get("fullLocation") or _place(loc.get("city"), loc.get("region"), loc.get("country"))
            if loc.get("remote"):
                place = f"{place} (Remote)".strip()
            co = (o.get("company") or {}).get("identifier") or slug
            pid = str(o.get("id") or "")
            if not pid:
                continue
            url = f"https://jobs.smartrecruiters.com/{co}/{pid}-" + (re.sub(r"[^a-z0-9]+", "-", o["name"].lower()).strip("-") or "job")
            desc = ". ".join(x for x in (o["name"], (o.get("function") or {}).get("label"), (o.get("industry") or {}).get("label"),
                                         (o.get("typeOfEmployment") or {}).get("label"),
                                         "Experience: " + (o.get("experienceLevel") or {}).get("label", "") if o.get("experienceLevel") else "") if x)
            out.append(Job(source="smartrecruiters", company=co, job_id=pid, title=o["name"], location=place, url=url, apply_url=url,
                           description=desc, extra={"company_name": (o.get("company") or {}).get("name") or co}))
        offset += 100
        if not items or offset >= int(data.get("totalFound") or 0):
            break
    return out


FETCHERS = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "workday": workday, "workable": workable,
            "bamboohr": bamboohr, "recruitee": recruitee, "breezy": breezy, "smartrecruiters": smartrecruiters}

STATE_FILE = "boards_state.json"
DEAD_AFTER = 2                 # consecutive 'no such board' answers before a board is left alone
NO_SUCH_BOARD = (404, 410, 422)
RETRY_DEAD_DAYS = 21


def dedupe_boards(source: str, names) -> list[str]:
    """Same board listed twice (any case; for Workday, with or without a display name) is fetched once."""
    keep: dict[str, str] = {}
    for n in names or []:
        n = str(n).strip()
        if not n:
            continue
        k = "/".join(n.split("/")[:3]).lower() if source == "workday" else n.lower()
        if k not in keep or (source == "workday" and n.count("/") > keep[k].count("/")):
            keep[k] = n
    return list(keep.values())


def _load_state(base) -> dict:
    try:
        return json.loads((Path(base) / STATE_FILE).read_text())
    except Exception:
        return {}


def discover(companies: dict[str, list[str]], log=print, base=None, workers: int = 16, workday_minutes: float | None = None) -> list[Job]:
    """Fetch every company board in parallel. Boards that 404 twice in a row are skipped for a few weeks (boards_state.json).
    Workday boards go least recently read first, within workday_minutes (search.workday_minutes, default 15): the ones not
    reached in time are read first at the next search."""
    global WD_DEADLINE, WD_HELD, _WD_CHECKS, _WD_HELD_UNTIL
    WD_HELD, _WD_CHECKS, _WD_HELD_UNTIL = False, 0, 0.0           # each search gives Workday a fresh chance
    state = _load_state(base) if base else {}
    now = time.time()
    mins = float(workday_minutes if workday_minutes is not None else (SEARCH or {}).get("workday_minutes", 15))
    WD_DEADLINE = time.monotonic() + mins * 60 if mins > 0 else 0.0
    tasks = []
    for source, names in (companies or {}).items():
        if source not in FETCHERS:
            log(f"  ! unknown source '{source}', skipping")
            continue
        for name in dedupe_boards(source, names):
            st = (state.get(source) or {}).get(name) or {}
            if st.get("dead", 0) >= DEAD_AFTER and now - st.get("last", 0) < RETRY_DEAD_DAYS * 86400:
                continue
            tasks.append((source, name))
    # Workday last, least recently read first: the other boards are quick, and the Workday ones the last search did not
    # reach (or that Workday refused) come first this time
    tasks.sort(key=lambda t: (t[0] == "workday", ((state.get(t[0]) or {}).get(t[1]) or {}).get("last", 0) if t[0] == "workday" else 0))

    def one(t):
        source, name = t
        for attempt in (1, 2):
            try:
                return t, FETCHERS[source](name), None
            except Deferred as e:
                return t, None, e
            except requests.HTTPError as e:
                code = e.response.status_code if e.response is not None else 0
                if code in NO_SUCH_BOARD or attempt == 2 or code in (400, 401, 403, 429):
                    return t, None, e     # (a 429 was already waited out and retried inside the request itself)
            except Exception as e:  # timeouts etc.: one retry
                if attempt == 2:
                    return t, None, e
            time.sleep(1.5)
        return t, None, RuntimeError("failed")

    jobs: list[Job] = []
    with ThreadPoolExecutor(max_workers=workers) as ex:
        results = list(ex.map(one, tasks))
    per_ats: dict[str, list[int]] = {}
    missing: dict[str, list[str]] = {}
    errors: list[str] = []
    deferred = 0
    for (source, name), found, err in results:
        if isinstance(err, Deferred):
            deferred += 1
            continue
        st = state.setdefault(source, {}).setdefault(name, {})
        if err is None:
            st.update(dead=0, last=now, roles=len(found))
            jobs.extend(found)
            per_ats.setdefault(source, []).append(len(found))
            if len(found) >= 100:
                log(f"  {source}/{name}: {len(found)} open roles")
        else:
            code = err.response.status_code if isinstance(err, requests.HTTPError) and err.response is not None else 0
            if code in NO_SUCH_BOARD:
                st.update(dead=st.get("dead", 0) + 1, last=now)
                missing.setdefault(source, []).append(name)
            else:
                errors.append(f"{source}/{name}: {str(err)[:90]}")
    for source, counts in per_ats.items():
        log(f"  {source}: {sum(1 for c in counts if c)} of {len(counts)} boards have openings ({sum(counts)} roles)")
    for source, names in missing.items():
        log(f"  {source}: {len(names)} board names not found (skipped from now on): {', '.join(names[:30])}{' …' if len(names) > 30 else ''}")
    if deferred:
        why = (f"Workday answered {WD_MAX_CHECKS} times in a row with a Cloudflare bot check, which the bot never works "
               "around" if WD_HELD else f"this search's {mins:.0f} min for Workday ran out")
        log(f"  workday: {deferred} career sites left for the next search ({why}); they are read first then")
    n429 = sum(1 for e in errors if " 429 " in e)
    if n429:
        log(f"  workday: {n429} career sites answered with a bot check or 'too many requests' (nothing is done to get around "
            "a check); they are read first at the next search")
    for e in errors[:12]:
        log(f"  ! {e}")
    if len(errors) > 12:
        log(f"  ! …and {len(errors) - 12} more board errors")
    if base:
        try:
            (Path(base) / STATE_FILE).write_text(json.dumps(state, indent=0, sort_keys=True))
        except Exception:
            pass
    return jobs


# Every country except the United States, plus regions and big foreign cities. Used on locations and titles.
_COUNTRIES = (
    r"afghanistan|albania|algeria|andorra|angola|antigua|argentina|armenia|australia|austria|azerbaijan|bahamas|bahrain|bangladesh|"
    r"barbados|belarus|belgium|belize|benin|bhutan|bolivia|bosnia|botswana|brazil|brasil|brunei|bulgaria|burkina faso|burundi|"
    r"cabo verde|cape verde|cambodia|cameroon|canada|central african republic|chad|chile|china|colombia|comoros|congo|costa rica|"
    r"cote d.?ivoire|côte d.?ivoire|ivory coast|croatia|cuba|cyprus|czech republic|czechia|denmark|djibouti|dominica|"
    r"dominican republic|ecuador|egypt|el salvador|equatorial guinea|eritrea|estonia|eswatini|swaziland|ethiopia|fiji|finland|france|"
    r"gabon|gambia|germany|deutschland|ghana|greece|grenada|guatemala|guinea|guinea-bissau|guyana|haiti|honduras|hungary|iceland|india|"
    r"indonesia|iran|iraq|ireland|israel|italy|jamaica|japan|jordan|kazakhstan|kenya|kiribati|kosovo|kuwait|kyrgyzstan|laos|latvia|"
    r"lebanon|lesotho|liberia|libya|liechtenstein|lithuania|luxembourg|madagascar|malawi|malaysia|maldives|mali|malta|marshall islands|"
    r"mauritania|mauritius|mexico|méxico|micronesia|moldova|monaco|mongolia|montenegro|morocco|mozambique|myanmar|namibia|nauru|nepal|"
    r"netherlands|holland|new zealand|nicaragua|niger|nigeria|north korea|north macedonia|macedonia|norway|oman|pakistan|"
    r"palau|palestine|panama|papua new guinea|paraguay|peru|philippines|poland|portugal|qatar|romania|russia|rwanda|saint kitts|"
    r"saint lucia|saint vincent|san marino|sao tome|são tomé|saudi arabia|saudi|senegal|serbia|seychelles|sierra leone|"
    r"singapore|slovakia|slovenia|solomon islands|somalia|south africa|south korea|korea|south sudan|spain|españa|sri lanka|sudan|"
    r"suriname|sweden|switzerland|syria|taiwan|tajikistan|tanzania|thailand|timor-leste|east timor|togo|tonga|trinidad|tobago|tunisia|"
    r"turkey|türkiye|turkiye|turkmenistan|tuvalu|uganda|ukraine|united arab emirates|uae|u\.a\.e|united kingdom|uk|u\.k|england|"
    r"scotland|wales|northern ireland|great britain|britain|uruguay|uzbekistan|vanuatu|vatican|venezuela|vietnam|viet nam|yemen|zambia|"
    r"zimbabwe|hong kong|macau|macao|greenland|bermuda|cayman islands|curacao|curaçao|aruba|bonaire|anguilla|gibraltar|isle of man"
)
_REGIONS = (r"emea|apac|apj|latam|latin america|south america|central america|caribbean|europe|european union|eu|asia|asia pacific|africa|"
            r"middle east|mena|gcc|oceania|nordics|nordic|dach|benelux|anz|balkans|scandinavia")
_FOREIGN_CITIES = (
    r"toronto|vancouver|montreal|montréal|ottawa|calgary|edmonton|winnipeg|mississauga|quebec|"
    r"london|paris|berlin|munich|münchen|hamburg|frankfurt|amsterdam|dublin|madrid|barcelona|lisbon|rome|milan|zurich|zürich|geneva|"
    r"vienna|prague|warsaw|krakow|kraków|wroclaw|budapest|bucharest|sofia|athens|istanbul|stockholm|oslo|copenhagen|helsinki|brussels|"
    r"tel aviv|dubai|abu dhabi|doha|riyadh|jeddah|cairo|lagos|nairobi|johannesburg|cape town|mumbai|bangalore|bengaluru|hyderabad|pune|"
    r"chennai|delhi|new delhi|gurgaon|gurugram|noida|kolkata|karachi|lahore|islamabad|dhaka|colombo|kathmandu|kuala lumpur|jakarta|manila|"
    r"cebu|bangkok|ho chi minh|hanoi|shanghai|beijing|shenzhen|guangzhou|taipei|seoul|tokyo|osaka|sydney|melbourne|brisbane|perth|"
    r"auckland|wellington|mexico city|guadalajara|monterrey|bogota|bogotá|medellin|medellín|lima|santiago|buenos aires|"
    r"sao paulo|são paulo|rio de janeiro|montevideo|quito|caracas|kyiv|kiev|lviv|minsk|moscow|tbilisi|yerevan|baku|almaty|tashkent|"
    r"belgrade|zagreb|ljubljana|bratislava|vilnius|riga|tallinn|reykjavik|valletta|nicosia"
)
FOREIGN = re.compile(rf"(?<![a-z])({_COUNTRIES}|{_REGIONS}|{_FOREIGN_CITIES}|jp|kr)(?![a-z])", re.I)

_US_STATES = (
    r"alabama|alaska|arizona|arkansas|california|colorado|connecticut|delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|"
    r"kansas|kentucky|louisiana|maine|maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|"
    r"new hampshire|new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
    r"south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming|district of columbia|"
    r"puerto rico|guam|american samoa|virgin islands|northern mariana|new england|pacific northwest|midwest|east coast|west coast|"
    r"denver|boulder|aspen|los angeles|nyc|brooklyn|manhattan|queens|bronx|chicago|seattle|san francisco|boston|atlanta|dallas|houston|"
    r"austin|phoenix|philadelphia|miami|salt lake city|minneapolis|detroit|nashville|charlotte|raleigh|pittsburgh|baltimore|jersey city"
)
_US_WORDS = re.compile(rf"united states|(?<![a-z])usa(?![a-z])|(?<![a-z.])u\.s\.?(a\.?)?(?![a-z])|(?<![a-z])us(?![a-z])|north america|"
                       rf"(?<![a-z])americas(?![a-z])|nationwide|(?<![a-z])({_US_STATES})(?![a-z])", re.I)
_US_ABBR = re.compile(r",\s*(al|ak|az|ar|ca|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|la|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|"
                      r"pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc|pr)(?![a-z])", re.I)
_CA_PROVINCE_ABBR = re.compile(r",\s*(on|bc|ab|qc|mb|sk|ns|nb|nl|pe|pei|yt|nt|nu)(?![a-z])", re.I)
REMOTE_RX = re.compile(r"remote|telecommut|work from home|(?<![a-z])wfh(?![a-z])|anywhere|virtual|distributed|home[- ]based|nationwide", re.I)


def us_place(text: str) -> bool:
    """True when the text names the United States, a US state or territory, or a US city ('Denver, CO', 'Remote - US')."""
    low = (text or "").lower()
    if _US_WORDS.search(low):
        return True
    for m in _US_ABBR.finditer(low):
        if m.group(1).lower() == "ca" and (_CA_PROVINCE_ABBR.search(low) or "canada" in low):
            continue                                   # 'Toronto, ON, CA' is Canada
        return True
    return False


def foreign_place(text: str) -> bool:
    """True when the text is tied to another country and not also to the US ('Belize (Remote)', 'Remote - EMEA')."""
    return bool(FOREIGN.search(text or "")) and not us_place(text)


# The posting's own words saying the role is remote in the US ('fully remote within the United States', 'remote-first',
# 'work from anywhere in the US'), whatever city its location field names. Any hybrid / in-office / not-remote wording, or
# remote only in another country, means it is not read as remote: a wrongly kept posting costs a match check, a wrongly
# dropped one costs nothing it did not already cost.
REMOTE_TEXT = re.compile(
    r"\b(fully|100%|completely|entirely|permanently) remote\b|\bremote[- ]first\b|\bwork (from )?anywhere\b|"
    r"\b(this|the) (role|position|job|opportunity) is (a )?(fully |100% )?remote\b|\b(position|role|job) is remote\b|"
    r"\bremote (position|role|opportunity|job)\b|\bremote (within|in|across|anywhere in) the (u\.?s\.?a?|united states)\b", re.I)
NOT_REMOTE_TEXT = re.compile(
    r"\bhybrid\b|\bin[- ]office\b|\bon[- ]?site (role|position|required|\d)|\b(days?|times?) a week in\b|"
    r"\b(not|isn.t|is not|no) (a )?(fully )?remote\b|\bnon[- ]remote\b|\bremote work is not\b|\bnot eligible for remote\b", re.I)


# A daily-snapshot posting its job site marks remote although its location field names a US town outside your places
# (or no place): kept with this note, and only applied to once its own text says it is remote in the US (main.judge).
REMOTE_UNCONFIRMED = "(listed as remote: to be confirmed)"


def remote_in_text(text: str) -> bool:
    """True when a posting's description says it is a remote role open in the US."""
    t = " ".join((text or "").split())[:9000]
    m = REMOTE_TEXT.search(t)
    if not m or NOT_REMOTE_TEXT.search(t):
        return False
    near = t[max(0, m.start() - 120): m.end() + 160]
    return not foreign_place(near)


# a location that names only the country ('United States', 'USA', 'US'): a US-wide posting with no
# city to go by, not one in a city you did not pick (about 3,000 a month in the snapshot were dropped as if it were)
US_WIDE = re.compile(r"(united states( of america)?|usa|u\.s\.a?\.?|us|anywhere in the (us|united states)|nationwide)"
                     r"(\s*\(.*\))?", re.I)


# (2026-12-08) no roles tied to Florida: on-site there, or 'Remote, Florida' (which means living there). Checked on the
# location field and the title ('Account Executive, Miami Ft Lauderdale FL'), never the description.
FLORIDA_RX = re.compile(r"\bflorida\b|,\s*fl\b|\bfl\s*\d{5}\b|\b(miami|ft\.? lauderdale|fort lauderdale|tampa|orlando|"
                        r"jacksonville|boca raton|west palm beach|st\.? petersburg|tallahassee|sarasota|naples, ?fl)\b|\bFL\b", re.I)


def _remote_ish(loc: str) -> bool:
    low = (loc or "").lower().strip()
    return bool(REMOTE_RX.search(low)) or bool(re.fullmatch(r"(united states( of america)?|usa|u\.s\.a?\.?|us)(\s*\(.*\))?", low))


LICENSE_RX = re.compile(r"\(p\.?e\.?\)|(?<![\w.])p\.e\.|professional engineer|(?<![\w-])pe (license|licensed|required|stamp)|(?<![\w-])licensed(?![\w-])|"
                        r"(?<![\w-])(cpa|rn|lpn)(?![\w-])|attorney|(?<![\w-])counsel(?![\w-])|physician|dynamics 365|systems? administrator|sysadmin|"
                        r"erp analyst|devops|(?<![\w-])sdlc(?![\w-])|(?<![\w-])ai engineer|machine learning|data engineer|structural engineer|"
                        r"(?<![\w-])programmer(?![\w-])|salesforce (admin|administrator|developer)|netsuite (admin|administrator|developer)|"
                        r"workday (business )?analyst|workday consultant|sap (consultant|analyst)|hris analyst", re.I)

TECH_RX = re.compile(
    r"\b(software|firmware|asic|silicon|devops|sre|site reliability|machine learning|ml engineer|data scientist|data engineer|backend|"
    r"back-end|frontend|front-end|full[- ]?stack|platform engineer|security engineer|network|cloud|kernel|hardware|rf engineer|"
    r"mobile|ios|android|research (scientist|engineer)|architect|technical program manager|tpm|counsel|attorney|physician|nurse|clinical|"
    r"therapist|pharmac\w*|dentist|driver|cdl|welder|electrician|mechanic|barista|cook|chef|cashier|teacher|professor|"
    r"systems engineer|infrastructure (engineer|&|and)|operations engineer|spacecraft|avionics|propulsion|flight (safety|software)|"
    r"it (support|specialist|technician|systems|analyst|operations|asset)|help ?desk|desktop support|developer|uipath|rpa|"
    r"safeguards|enforcement analyst|fraud investigator|security operations|soc analyst|cyber\w*|infosec|information security|penetration)\b", re.I)
# Engineering 'Systems Engineer' / 'Operations Engineer' roles are your field (a B.S. in Industrial and Systems Engineering):
# the technical-title filter dropped 86 of them in a week (Systems Engineer – MBSE, Spacecraft Systems Engineer, Manufacturing
# Operations Engineer, Test and Launch Operations Engineer I). The IT kind stays out. A role in your field named after its
# product (Supply Chain Engineer, Avionics; Project Engineer, Propulsion; Production Planner, Silicon) is not a technical role.
_IT_WORDS = re.compile(r"\b(it|network\w*|cloud|security|cyber\w*|software|infrastructure|platform|data|database|linux|unix|windows|microsoft|"
                       r"azure|aws|gcp|salesforce|servicenow|sap|oracle|vmware|devops|storage|identity|desktop|help ?desk|crm|erp|hris|"
                       r"enterprise|corporate|business systems|marketing|trading|splunk|citrix|voip|telecom|sharepoint|m365|o365|ai|ml)\b", re.I)
_FIELD_ROLE = re.compile(r"supply chain|procurement|purchasing|sourcing|buyer|planner|planning|production|manufacturing|operations|logistics|"
                         r"project (engineer|coordinator|manager|controls)|program (coordinator|analyst|associate)|quality|industrial|\btest\b|"
                         r"integration|materials?|inventory|scheduler|estimat|\banalyst\b|coordinator|launch|mission", re.I)
_PRODUCT_WORDS = {"avionics", "propulsion", "spacecraft", "silicon", "hardware"}


def _tech_out(t: str) -> bool:
    """A technical or specialist title outside your background (see TECH_RX), with the exceptions above."""
    for m in TECH_RX.finditer(t):
        h = m.group(0).lower()
        if h in ("systems engineer", "operations engineer") and not _IT_WORDS.search(t):
            continue
        if h in _PRODUCT_WORDS and _FIELD_ROLE.search(t) and not _IT_WORDS.search(t):
            continue
        return True
    return False


SENIOR_RX = re.compile(r"\b(iii|iv|v)\s*$|^\s*lead\b|\b(sr|snr)\b\.?|associate director|regional (manager|director)|\bvp\b", re.I)
NOT_A_JOB_RX = re.compile(r"talent (community|pool|network)|general application|future opportunit|join (our|the) (team|talent)|expression of interest|"
                          r"20(26|27|28)\s*(start|class|graduate|summer|intern|program)|summer analyst|graduate (program|scheme)|new grad program", re.I)


_STATE_ABBR = {"co": "colorado", "ny": "new york", "ca": "california"}
_CANADIAN_PROVINCE = re.compile(r"(?<![a-z])(on|bc|ab|qc|mb|sk|ns|nb|nl|pe)(?![a-z])")
_ALT_SENIOR = re.compile(r"\s*(?:/|\bor\b)\s*(?:senior|sr\.?)\s+[\w&-]+", re.I)


def norm_location(loc: str) -> str:
    """Lower-cased location text with 'CO', 'NY' and 'CA' also read as the state names, so 'Westminster, CO' matches 'colorado'."""
    low = (loc or "").lower()
    extra = []
    for tok in re.findall(r"(?<![a-z-])(co|ny|ca)(?![a-z-])", low):
        if tok == "ca" and _CANADIAN_PROVINCE.search(low):
            continue                                            # 'Toronto, ON, CA' is Canada
        extra.append(_STATE_ABBR[tok])
    return low + (" " + " ".join(extra) if extra else "")


# The Los Angeles area (LA County, Orange County and the Conejo Valley): one place for your location rules, so a job in
# Hawthorne, Encino or Irvine counts as Los Angeles. Names that are also towns elsewhere ('Glendale', 'Hollywood',
# 'Wilmington', 'Westminster') only count with California beside them.
LA_UNIQUE = (
    "los angeles", "greater los angeles", "dtla", "downtown la", "santa monica", "culver city", "el segundo", "west hollywood",
    "beverly hills", "playa vista", "playa del rey", "marina del rey", "century city", "studio city", "sherman oaks",
    "north hollywood", "van nuys", "woodland hills", "canoga park", "chatsworth", "northridge", "calabasas", "agoura hills",
    "westlake village", "thousand oaks", "newbury park", "simi valley", "santa clarita", "manhattan beach", "hermosa beach",
    "redondo beach", "torrance", "el monte", "south el monte", "west covina", "city of industry", "santa fe springs",
    "la mirada", "pico rivera", "huntington park", "rancho palos verdes", "palos verdes", "universal city", "toluca lake",
    "irvine", "costa mesa", "newport beach", "huntington beach", "santa ana", "anaheim", "fullerton", "garden grove", "tustin",
    "buena park", "fountain valley", "yorba linda", "lake forest", "mission viejo", "aliso viejo", "laguna hills",
    "laguna niguel", "rancho santa margarita", "foothill ranch", "seal beach", "los alamitos", "la habra", "cerritos",
    "bellflower", "downey", "whittier", "monterey park", "rosemead", "san gabriel", "south pasadena", "la canada flintridge",
    "la cañada flintridge", "altadena", "sylmar", "reseda", "tarzana", "encino", "granada hills", "porter ranch",
    "panorama city", "sun valley", "west los angeles", "hawaiian gardens", "rolling hills estates", "marina del rey")
LA_WITH_CA = (
    "glendale", "burbank", "pasadena", "long beach", "inglewood", "hawthorne", "gardena", "carson", "compton", "commerce",
    "vernon", "industry", "norwalk", "lakewood", "lynwood", "paramount", "bell", "bell gardens", "maywood", "cudahy",
    "south gate", "montebello", "alhambra", "arcadia", "monrovia", "duarte", "azusa", "covina", "glendora", "san dimas",
    "la verne", "pomona", "diamond bar", "walnut", "la puente", "artesia", "lawndale", "lomita", "signal hill", "wilmington",
    "harbor city", "venice", "hollywood", "malibu", "westwood", "orange", "brea", "cypress", "placentia", "westminster",
    "san clemente", "dana point", "san fernando", "temple city", "sierra madre", "san marino", "la crescenta", "eagle rock",
    "valencia", "newhall", "canyon country", "pacoima", "highland park", "silver lake", "echo park", "koreatown", "los feliz",
    "boyle heights", "san pedro", "baldwin park", "rowland heights", "hacienda heights", "la palma", "stanton", "laguna beach")
_LA_UNIQUE_RX = re.compile(r"(?<![a-z])(" + "|".join(sorted(map(re.escape, LA_UNIQUE), key=len, reverse=True)) + r")(?![a-z])")
_LA_CA_RX = re.compile(r"(?<![a-z])(" + "|".join(sorted(map(re.escape, LA_WITH_CA), key=len, reverse=True)) + r")(?![a-z])")
_LA_ALONE = re.compile(r"^\W*(la|l\.a\.)(\s+(area|metro|county|region|basin))?\W*$|(?<![a-z])l\.?a\.? (area|metro|county|region)(?![a-z])|"
                       r"(?<![a-z])la county(?![a-z])|^\W*la\W*[-,(]\s*(remote|hybrid|on-?site)", re.I)
_OTHER_STATE = re.compile(r",\s*(al|ak|az|ar|co|ct|de|fl|ga|hi|id|il|in|ia|ks|ky|me|md|ma|mi|mn|ms|mo|mt|ne|nv|nh|nj|nm|ny|nc|nd|oh|ok|or|"
                          r"pa|ri|sc|sd|tn|tx|ut|vt|va|wa|wv|wi|wy|dc|pr)(?![a-z])|(?<![a-z])(alabama|alaska|arizona|arkansas|colorado|"
                          r"connecticut|delaware|florida|georgia|hawaii|idaho|illinois|indiana|iowa|kansas|kentucky|louisiana|maine|"
                          r"maryland|massachusetts|michigan|minnesota|mississippi|missouri|montana|nebraska|nevada|new hampshire|"
                          r"new jersey|new mexico|new york|north carolina|north dakota|ohio|oklahoma|oregon|pennsylvania|rhode island|"
                          r"south carolina|south dakota|tennessee|texas|utah|vermont|virginia|washington|west virginia|wisconsin|wyoming|"
                          r"district of columbia|puerto rico|italy|spain|venezuela|mexico|canada|united kingdom|philippines)(?![a-z])", re.I)
_CA_HERE = re.compile(r"california|(?<![a-z])ca(?![a-z])|us-ca-|\bcalif\b", re.I)
# California places elsewhere in the state whose names contain an LA-area one (Walnut Creek is in the Bay Area)
_NOT_LA = re.compile(r"walnut (creek|grove)|orange cove|bell canyon road", re.I)


def la_area(loc: str) -> bool:
    """True when this location (or one of the several a posting lists) is in the Los Angeles area."""
    for part in re.split(r"\s*(?:;|\||/|\n|\bor\b|\band\b)\s*", str(loc or "").lower()):
        part = _NOT_LA.sub(" ", part)
        if not part.strip():
            continue
        if _LA_ALONE.search(part):
            return True
        other = _OTHER_STATE.search(part)
        if _LA_UNIQUE_RX.search(part) and not other:
            return True
        if _LA_CA_RX.search(part) and _CA_HERE.search(part) and not other:
            return True
    return False


def level_title(title: str) -> str:
    """'Operations Associate / Senior Associate' is a multi-level posting that includes the junior role: judge the junior part."""
    return _ALT_SENIOR.sub("", title or "")


GOV_NAME_RX = re.compile(
    r"^(the )?(state|city|county|town|village|borough|commonwealth|territory|port|parish)( and county)? of\b|"
    r"\b(city|county|town|village) government\b|"
    r"\b(department|dept\.?|bureau|agency|commission) of\b|"
    r"\bu\.?s\.? (army|navy|air force|marine|coast guard|government|federal|department|dept|forest service|postal)|"
    r"\bfederal (reserve|government|agency|bureau|aviation|emergency)\b|"
    r"\b(school district|unified school|public schools?|board of education|housing authority|transit authority|transportation district|"
    r"water (district|authority)|port authority|sheriff|police department|fire (department|protection district)|municipal|metropolitan district|"
    r"national (laboratory|guard)|veterans affairs|nasa|noaa)\b|"
    # city and county agencies named by their place ('NYC Parks', 'NYC Health + Hospitals', 'Los Angeles County Fire')
    r"\b(nyc|new york city|los angeles( county)?|la county|denver|colorado) (parks|health|housing|police|fire|sanitation|"
    r"department|dept|office|agency|administration)\b|"
    r"\bparks (and|&) rec(reation)?\b", re.I)
GOV_URL_RX = re.compile(r"\.gov(?:[/:?#]|$)|\.mil(?:[/:?#]|$)|\.(?:co|ny|ca|tx)\.us/|governmentjobs\.com|usajobs\.gov|schoolspring|edjoin\.org|neogov|"
                        r"[a-z0-9]gov\.(?:org|com|net|us)\b|//[a-z0-9-]+gov\.wd\d+\.myworkdayjobs\.com", re.I)


def government_employer(job: Job) -> bool:
    """Federal, state, county, city and public-agency employers (by their name or their posting's address). Universities are not dropped."""
    name = re.sub(r"[-_]+", " ", job.company or "")
    return bool(GOV_NAME_RX.search(name) or GOV_URL_RX.search(job.apply_url or "") or GOV_URL_RX.search(job.url or ""))


# Words that only contain an excluded word: 'intern' is not in International / Internal / Internet, 'staff' is not in
# Staffing / Flagstaff (57 + 7 good titles dropped in a month: International Planner, International Logistics Specialist,
# Internal Recruiter, Executive Operations Administrator – Denver International Airport...)
_EXC_INSIDE = {"intern": re.compile(r"intern(al|ation|et)\w*"), "staff": re.compile(r"staff(ing|ed)\w*")}


def _excluded_word(k: str, t: str) -> bool:
    """Does the title contain the excluded word k? It has to start a word ('staff' is not in 'Flagstaff'), and a longer
    word that merely begins with it does not count (see _EXC_INSIDE)."""
    k = k.strip()
    if not k:
        return False
    for m in re.finditer(r"(?<![a-z0-9])" + re.escape(k), t):
        inside = _EXC_INSIDE.get(k)
        if inside and inside.match(t, m.start()):
            continue
        return True
    return False


# (2026-12-23) remote only: a location that says remote, unless it also says hybrid or on-site ('Hybrid - Remote', 'Remote or
# on-site in Denver' is read as not fully remote), or a description that says the role is remote in the US.
PART_REMOTE_LOC = re.compile(r"hybrid|on[- ]?site|in[- ]office|flex", re.I)
ONSITE_TEXT = re.compile(r"\bhybrid (role|position|schedule|work|model|environment)|\bthis (is )?(a |an )?hybrid\b|\bin[- ]office "
                         r"(role|position|requirement|\d)|\bon[- ]?site (role|position|required|\d)|\b(days?|times?) (a|per) week "
                         r"(in|at) (the|our) office\b|\b(not|isn.t|is not) (a )?(fully )?remote\b|\bnot eligible for remote\b", re.I)


def remote_role(job: Job) -> bool:
    """True when the posting is a remote role open in the US, from its location field or its own text."""
    if foreign_place(job.location):
        return False
    if remote_in_text(job.description):
        return True
    loc = norm_location(job.location)
    if not REMOTE_RX.search(loc) or PART_REMOTE_LOC.search(loc):
        return False
    return not ONSITE_TEXT.search(" ".join((job.description or "").split())[:9000])


def prefilter(job: Job, search: dict) -> str | None:
    """Cheap keyword gate before spending tokens. Returns a rejection reason or None."""
    title = level_title(job.title)
    t = title.lower()
    loc = norm_location(job.location)
    if search.get("exclude_government", True) and government_employer(job):
        return "government employer (federal, state, county, city or public agency)"
    inc = [s.lower() for s in search.get("titles_include", [])]
    exc = [s.lower() for s in search.get("titles_exclude", [])]
    locs = [s.lower() for s in search.get("locations_include", [])]
    if inc and not any(k in t for k in inc):
        return "title not in include list"
    if any(_excluded_word(k, t) for k in exc):
        return "title matched exclude list"
    if search.get("smart_title_filter", True):
        if _tech_out(t) or LICENSE_RX.search(title):
            return "technical, licensed or specialist role outside your background"
        if SENIOR_RX.search(title):
            return "senior-level title"
        if NOT_A_JOB_RX.search(t):
            return "talent-pool posting or student program, not an open role"
        if foreign_place(title):
            return "role is based in another country"
    if search.get("us_remote_only", True) and foreign_place(job.location):
        return "role is tied to another country"
    if FLORIDA_RX.search(job.location or "") or FLORIDA_RX.search(title):
        return "tied to Florida (you don't want on-site or Florida-only roles there)"
    if search.get("remote_only") and not remote_role(job):
        return "not a remote role (you're applying to remote jobs only)"
    if remote_in_text(job.description) and not foreign_place(job.location):
        return None          # the posting says it is remote in the US: where its location field puts it does not matter
    in_la = bool(search.get("la_area")) and la_area(job.location)       # anywhere in the Los Angeles area counts as Los Angeles
    remote_loc = "remote" in locs and bool(REMOTE_RX.search(loc)) and not foreign_place(job.location)   # 'Work From Home', 'Home based - Americas'
    if locs and not in_la and not remote_loc and not any(k in loc for k in locs) and not US_WIDE.fullmatch(loc.strip()):
        return f"location '{job.location}' not allowed"
    # On-site / hybrid roles only in the places you said you'd live (facts.relocation_ok_locations, passed in by main);
    # remote and US-wide roles are always fine.
    onsite_ok = [str(x).lower() for x in (search.get("_onsite_ok") or [])]
    if onsite_ok and "*" not in onsite_ok and not in_la and loc.strip() and not _remote_ish(loc) and not US_WIDE.fullmatch(loc.strip()):
        if not any(re.search(r"(?<![a-z])" + re.escape(x) + r"(?![a-z])", loc) for x in onsite_ok):
            return f"on-site in '{job.location[:60]}', outside the cities you'd move to"
    return None
