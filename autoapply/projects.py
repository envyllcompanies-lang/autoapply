"""Consulting project leads (2026-12-23).

One-time consulting and freelance projects rarely show up on job boards, so this reads the places where businesses post
them and emails you the ones that fit your services, once a day, only when something new turned up. Nothing is bid on or
sent for you: each lead links to the post, and you decide whether to answer it.

Sources (all public, no account or key, read-only):
- Hacker News' monthly "Freelancer? Seeking freelancer?" thread (Algolia's public API): the SEEKING FREELANCER posts.
- Reddit hiring communities (r/forhire, r/hiring, r/freelance_forhire, r/jobbit): posts marked [Hiring].
- Freelancer.com's public project search: open projects matching your service words.
- Remote job feeds already read by the bot (Remotive, Jobicy, Himalayas, We Work Remotely): their contract and freelance
  listings that read like a project rather than a job.

A lead is kept when it names at least one of your service areas, is remote or doesn't name a place, isn't tied to another
country, and isn't one of the things you don't offer (websites, logos, app builds and the like).
"""
from __future__ import annotations

import html
import json
import re
import time
from datetime import datetime
from zoneinfo import ZoneInfo

import requests

UA = {"User-Agent": "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) "
                    "Chrome/124.0 Safari/537.36 autoapply-leads/1.0"}
TIMEOUT = 25

SCHEMA = """CREATE TABLE IF NOT EXISTS projects (id TEXT PRIMARY KEY, source TEXT, title TEXT, url TEXT, budget TEXT,
            summary TEXT, score INTEGER, found_at TEXT, sent_at TEXT)"""

# Your service areas (from your consulting services): a lead must hit at least one. Weighted: the first group counts most.
SERVICES = {
    3: [r"automat\w*", r"workflow", r"zapier", r"make\.com", r"\bn8n\b", r"integrat\w*", r"\bapi\b", r"no[- ]?code", r"low[- ]?code",
        r"process (improvement|mapping|design|optimi[sz]ation)", r"\bsops?\b", r"standard operating procedure",
        r"operations (consult\w*|support|help|improvement)", r"back[- ]?office", r"\bai (agent|assistant|automation|workflow)s?\b",
        r"chatgpt|openai|claude|\bllm\b", r"inbox|email triage", r"data (pipeline|entry automation|cleanup|clean[- ]up)",
        r"dashboard", r"report(ing)? automation", r"\bkpi", r"google sheets|excel (automation|model|expert)|spreadsheet",
        r"scrap(e|er|ing)", r"crm (setup|cleanup|automation|integration)", r"airtable|notion (setup|automation|workspace)"],
    2: [r"operations", r"process", r"scheduling|schedule optimi[sz]ation|staff(ing)? schedul\w*", r"inventory", r"supply chain",
        r"procurement|purchasing", r"pricing (model|strategy|analysis)", r"job cost\w*|cost (analysis|model)", r"bookkeep\w*",
        r"invoic\w*", r"reconcil\w*", r"project (management|controls|coordinat\w*|plan\w*)", r"forecast\w*", r"data analy\w*",
        r"lead (scoring|generation automation|list)", r"intake|onboarding (flow|process|automation)", r"booking system",
        r"social media (growth|management|automation|manager)", r"content (repurpos\w*|automation|clipp\w*)", r"short[- ]form",
        r"bilingual|spanish", r"marketplace (listing|management)|cross[- ]?list\w*|ebay|depop"],
}
# What you don't offer: a lead that is mainly one of these is left out.
NOT_OFFERED = re.compile(
    r"\b(website (design|build|development|redesign)|web design|wordpress|shopify (theme|store build)|landing page|logo|"
    r"graphic design|illustrat\w*|ui/?ux|figma|mobile app|ios app|android app|game dev\w*|unity|unreal|blockchain|smart contract|"
    r"solidity|nft|seo (expert|specialist|backlinks)|backlinks|ghostwrit\w*|essay|homework|thesis|dissertation|"
    r"video editor wanted|voice ?over|tutor\w*|cold call\w*|appointment setter|commission only|sales rep\w*|"
    r"onlyfans|adult|crypto (trading|signals)|forex|day ?trad\w*|data entry clerk|virtual assistant \$\d+/hr)\b", re.I)
SEEKING_WORK = re.compile(r"\[\s*for\s*hire\s*\]|\bseeking work\b|\bavailable for (work|hire)\b|^\s*for hire\b", re.I)
ONSITE = re.compile(r"\b(on[- ]?site|in[- ]person|in office|must be local|locals? only)\b", re.I)


def _clean(s: str) -> str:
    s = html.unescape(re.sub(r"(?s)<[^>]+>", " ", s or ""))
    return re.sub(r"\s+", " ", s).strip()


def _get(url, **kw):
    r = requests.get(url, headers=UA, timeout=TIMEOUT, **kw)
    r.raise_for_status()
    return r


def score(text: str) -> int:
    t = (text or "").lower()
    return sum(w for w, pats in SERVICES.items() for p in pats if re.search(p, t))


def _lead(source, lid, title, url, body, budget="", posted=0.0) -> dict:
    return {"id": f"{source}:{lid}", "source": source, "title": _clean(title)[:140], "url": url, "body": _clean(body)[:4000],
            "budget": budget, "posted": posted}


# ------------------------------------------------------------------------------------------------------------ sources
def hn_freelancer(base="https://hn.algolia.com") -> list[dict]:
    hits = _get(base + "/api/v1/search_by_date", params={"tags": "story,author_whoishiring", "hitsPerPage": 30}).json().get("hits", [])
    story = next((h for h in hits if re.search(r"freelancer", h.get("title", ""), re.I)), None)
    if not story:
        return []
    out = []
    for page in range(4):
        data = _get(base + "/api/v1/search", params={"tags": f"comment,story_{story['objectID']}", "hitsPerPage": 200,
                                                     "page": page}).json()
        for c in data.get("hits", []):
            if str(c.get("parent_id")) != str(story["objectID"]):
                continue
            body = _clean(c.get("comment_text") or "")
            if not re.search(r"seeking freelancers?\b", body[:200], re.I):
                continue
            first = re.sub(r"^\s*seeking freelancers?\s*[-:|]?\s*", "", body, flags=re.I)[:110]
            out.append(_lead("hn", c.get("objectID"), first, f"https://news.ycombinator.com/item?id={c.get('objectID')}", body,
                             posted=float(c.get("created_at_i") or 0)))
        if page + 1 >= int(data.get("nbPages", 1)):
            break
    return out


REDDIT_SUBS = ["forhire", "hiring", "freelance_forhire", "jobbit"]


def reddit(subs=REDDIT_SUBS) -> list[dict]:
    out = []
    for sub in subs:
        try:
            data = _get(f"https://www.reddit.com/r/{sub}/new.json", params={"limit": 100, "raw_json": 1}).json()
        except Exception:
            continue                      # Reddit sometimes refuses cloud machines: that sub is just skipped this run
        for ch in (data.get("data") or {}).get("children", []):
            p = ch.get("data") or {}
            title = p.get("title") or ""
            if SEEKING_WORK.search(title) or not re.search(r"\[\s*hiring\s*\]|\bhiring\b", title, re.I):
                continue
            out.append(_lead("reddit", p.get("id"), title, "https://www.reddit.com" + (p.get("permalink") or ""),
                             p.get("selftext") or "", posted=float(p.get("created_utc") or 0)))
        time.sleep(2)
    return out


FREELANCER_QUERIES = ["workflow automation", "zapier", "process improvement", "operations consultant", "google sheets automation",
                      "data pipeline", "dashboard", "AI automation", "SOP", "inventory management", "scheduling", "bookkeeping system",
                      "CRM automation", "social media growth"]


def freelancer(queries=FREELANCER_QUERIES, base="https://www.freelancer.com") -> list[dict]:
    out, seen = [], set()
    for q in queries:
        try:
            data = _get(base + "/api/projects/0.1/projects/active/",
                        params={"query": q, "limit": 25, "full_description": "true", "compact": "true",
                                "sort_field": "time_updated"}).json()
        except Exception:
            continue
        for p in ((data.get("result") or {}).get("projects") or []):
            pid = p.get("id")
            if pid in seen or p.get("type") == "hourly" and not p.get("budget"):
                continue
            seen.add(pid)
            b = p.get("budget") or {}
            cur = ((p.get("currency") or {}).get("code") or "USD")
            budget = (f"{cur} {b.get('minimum', 0):,.0f}-{b.get('maximum', 0):,.0f}" + (" /hr" if p.get("type") == "hourly" else " fixed")
                      if b.get("maximum") else "")
            out.append(_lead("freelancer", pid, p.get("title") or "", f"{base}/projects/{p.get('seo_url') or pid}",
                             p.get("description") or p.get("preview_description") or "", budget,
                             float(p.get("time_submitted") or 0)))
        time.sleep(1)
    return out


def remote_contract() -> list[dict]:
    """Contract and freelance listings on the public remote job feeds, read as projects."""
    out = []
    try:
        for j in _get("https://remotive.com/api/remote-jobs", params={"limit": 300}).json().get("jobs", []):
            if (j.get("job_type") or "").lower() in ("contract", "freelance"):
                out.append(_lead("remotive", j.get("id"), j.get("title") or "", j.get("url") or "", j.get("description") or "",
                                 j.get("salary") or ""))
    except Exception:
        pass
    for jt in ("contract", "freelance"):
        try:
            for j in _get("https://jobicy.com/api/v2/remote-jobs", params={"count": 100, "jobType": jt, "geo": "usa"}).json().get("jobs", []):
                out.append(_lead("jobicy", j.get("id"), j.get("jobTitle") or "", j.get("url") or "", j.get("jobDescription") or ""))
        except Exception:
            pass
    return out


SOURCES = {"hn": hn_freelancer, "reddit": reddit, "freelancer": freelancer, "remote_contract": remote_contract}


# --------------------------------------------------------------------------------------------------------- filtering
def keep(lead: dict, min_score: int = 3) -> tuple[bool, int]:
    from .sources import foreign_place
    text = f"{lead['title']} {lead['body']}"
    if NOT_OFFERED.search(lead["title"]) or SEEKING_WORK.search(lead["title"]):
        return False, 0
    if ONSITE.search(text[:1500]) and not re.search(r"\bremote\b", text[:1500], re.I):
        return False, 0
    if foreign_place(lead["title"]):
        return False, 0
    s = score(text)
    if NOT_OFFERED.search(text[:600]):
        s -= 3                            # mainly about something you don't offer
    return s >= min_score, s


def _summary(body: str, n: int = 260) -> str:
    b = re.sub(r"\s+", " ", body or "").strip()
    return b if len(b) <= n else b[:n].rsplit(" ", 1)[0] + "..."


# ----------------------------------------------------------------------------------------------------------- the run
def run(cfg: dict, db, log=print, fetch=None, send=None, now: float | None = None) -> int:
    """Read the sources, keep what fits, and email you the new leads (at most once every 20 hours). Returns how many
    new leads went out."""
    import os
    from . import mailbox
    p = cfg.get("projects") or {}
    if p.get("enabled", True) is False:
        return 0
    now = now or time.time()
    last = float(db.meta_get("projects_last_run", "0") or 0)
    if now - last < float(p.get("every_hours", 20)) * 3600:
        return 0
    db.conn.execute(SCHEMA)
    db.meta_set("projects_last_run", str(now))
    found: list[dict] = []
    for name, fn in (fetch or SOURCES).items():
        if name in (p.get("skip") or []):
            continue
        try:
            got = fn()
            found += got
            log(f"  consulting leads: {name} read ({len(got)} posts)")
        except Exception as e:
            log(f"  consulting leads: {name} skipped this run ({str(e)[:80]})")
    max_age = float(p.get("max_age_days", 21)) * 86400
    new = []
    for lead in found:
        if lead["posted"] and now - lead["posted"] > max_age:
            continue
        if db.conn.execute("SELECT 1 FROM projects WHERE id=?", (lead["id"],)).fetchone():
            continue
        ok, s = keep(lead, int(p.get("min_score", 3)))
        db.conn.execute("INSERT OR IGNORE INTO projects (id, source, title, url, budget, summary, score, found_at, sent_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?)", (lead["id"], lead["source"], lead["title"], lead["url"], lead["budget"],
                                                      _summary(lead["body"]), s, datetime.now().isoformat(timespec="seconds"),
                                                      "" if ok else "not a fit"))
        if ok:
            new.append({**lead, "score": s})
    db.conn.commit()
    # (2026-12-26) fits that didn't make an earlier email (more than max_per_email found that day) wait for the next one,
    # instead of being dropped
    cutoff = datetime.fromtimestamp(now - max_age).isoformat(timespec="seconds")
    seen_ids = {x["id"] for x in new}
    for r in db.conn.execute("SELECT id, source, title, url, budget, summary, score FROM projects WHERE sent_at='' "
                             "AND score >= ? AND found_at >= ?", (int(p.get("min_score", 3)), cutoff)).fetchall():
        if r[0] not in seen_ids:
            new.append({"id": r[0], "source": r[1], "title": r[2], "url": r[3], "budget": r[4] or "", "body": r[5] or "",
                        "posted": 0, "score": r[6]})
    if not new:
        log("  consulting leads: nothing new that fits")
        return 0
    new.sort(key=lambda x: (-x["score"], -(x["posted"] or 0)))
    waiting = max(0, len(new) - int(p.get("max_per_email", 25)))
    new = new[: int(p.get("max_per_email", 25))]
    names = {"hn": "Hacker News", "reddit": "Reddit", "freelancer": "Freelancer.com", "remotive": "Remotive", "jobicy": "Jobicy"}
    lines = []
    for i, x in enumerate(new, 1):
        when = datetime.fromtimestamp(x["posted"], ZoneInfo("America/Denver")).strftime("%b %-d") if x["posted"] else ""
        meta = " | ".join(v for v in (names.get(x["source"], x["source"]), x["budget"], when) if v)
        lines.append(f"{i}. {x['title']}\n   {meta}\n   {_summary(x['body'])}\n   {x['url']}\n")
    text = ("New consulting and freelance projects that match your services, best fits first. Nothing was sent or bid on: "
            "open the ones you like and answer them yourself, or tell me the numbers and I'll draft replies.\n\n" + "\n".join(lines)
            + (f"\n{waiting} more that fit are saved for the next email.\n" if waiting else ""))
    me = os.environ.get("IMAP_USER", "")
    if not (me and mailbox.configured()):
        log(f"  consulting leads: {len(new)} found, but email isn't set up")
        return 0
    from .interviews import _send
    try:
        (send or _send)(cfg, me, f"Consulting leads: {len(new)} new", text, new_thread=True)
    except Exception as e:
        log(f"  consulting leads: email failed ({str(e)[:80]})")
        return 0
    stamp = datetime.now().isoformat(timespec="seconds")
    db.conn.executemany("UPDATE projects SET sent_at=? WHERE id=?", [(stamp, x["id"]) for x in new])
    db.conn.commit()
    log(f"  consulting leads: {len(new)} emailed to you")
    return len(new)
