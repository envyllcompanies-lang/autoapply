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
EXTRA_COLS = {"contact": "TEXT", "draft": "TEXT", "replied_at": "TEXT", "body": "TEXT"}
EMAIL_RX = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")
NOT_CONTACT = re.compile(r"no-?reply|noreply|example\.com|@(reddit|freelancer|remotive|jobicy|remoteok|himalayas)\.", re.I)


def _ensure(db):
    db.conn.execute(SCHEMA)
    have = {r[1] for r in db.conn.execute("PRAGMA table_info(projects)")}
    for c, t in EXTRA_COLS.items():
        if c not in have:
            db.conn.execute(f"ALTER TABLE projects ADD COLUMN {c} {t}")


def contact_of(body: str) -> str:
    """An email address the poster gave to reply to, if the post has one."""
    for e in EMAIL_RX.findall(body or ""):
        if not NOT_CONTACT.search(e):
            return e.rstrip(".")
    return ""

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


FREELANCER_QUERIES = ["workflow automation", "zapier", "make.com", "n8n", "process improvement", "operations consultant",
                      "business process", "google sheets automation", "excel automation", "airtable", "notion setup",
                      "data pipeline", "dashboard", "reporting automation", "web scraping", "API integration", "AI automation",
                      "AI agent", "chatgpt automation", "SOP", "standard operating procedures", "inventory management",
                      "scheduling system", "bookkeeping system", "invoice automation", "CRM automation", "lead generation automation",
                      "project management setup", "supply chain", "social media growth", "content repurposing"]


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
    try:
        for j in _get("https://remoteok.com/api").json():
            if isinstance(j, dict) and j.get("position") and any(t in ("contract", "freelance", "contractor", "part time")
                                                                  for t in (x.lower() for x in (j.get("tags") or []))):
                out.append(_lead("remoteok", j.get("id"), j.get("position") or "", j.get("url") or "", j.get("description") or ""))
    except Exception:
        pass
    try:
        for j in _get("https://himalayas.app/jobs/api", params={"limit": 100}).json().get("jobs", []):
            if re.search(r"contract|freelance|part", str(j.get("employmentType") or ""), re.I):
                out.append(_lead("himalayas", j.get("guid") or j.get("title"), j.get("title") or "",
                                 j.get("applicationLink") or j.get("guid") or "", j.get("description") or j.get("excerpt") or ""))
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
FX = {"USD": 1, "EUR": 1.08, "GBP": 1.27, "AUD": 0.65, "CAD": 0.73, "NZD": 0.6, "SGD": 0.74, "INR": 0.012, "HKD": 0.13,
      "PHP": 0.017, "PKR": 0.0036, "BRL": 0.18, "JPY": 0.0067, "AED": 0.27, "ZAR": 0.055, "MXN": 0.055}


def budget_usd(budget: str) -> tuple[float, bool] | None:
    """(top of the budget in USD, hourly?) from 'USD 250-750 fixed' / 'EUR 30-50 /hr'; None when there's no usable budget."""
    m = re.match(r"\s*([A-Z]{3})\s*([\d,.]+)\s*-\s*([\d,.]+)", budget or "")
    if not m or m.group(1) not in FX:
        return None
    return float(m.group(3).replace(",", "")) * FX[m.group(1)], "/hr" in budget


def under_threshold(budget: str, min_hourly: float = 40, min_fixed: float = 150) -> bool:
    """(2026-12-26, your request) Below your pricing: an hourly top under $40/hr, or a fixed budget under the lowest price on
    your menu ($150). A post with no budget is kept."""
    b = budget_usd(budget)
    if not b:
        return False
    top, hourly = b
    return top < (min_hourly if hourly else min_fixed)


MIN_HOURLY, MIN_FIXED = [40.0], [150.0]   # run() sets them from projects.min_hourly / min_fixed


def keep(lead: dict, min_score: int = 3) -> tuple[bool, int]:
    from .sources import foreign_place
    text = f"{lead['title']} {lead['body']}"
    if under_threshold(lead.get("budget") or "", MIN_HOURLY[0], MIN_FIXED[0]):
        return False, 0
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


# --------------------------------------------------------------------------------------------- AI ranking and drafts
RANK_PROMPT = ("You screen freelance and consulting project posts for {name}, a solo operations and automation consultant. "
               "His services: workflow and process improvement, SOPs, automations and integrations between business "
               "applications (Zapier, APIs, Google Sheets, AI tools), data pipelines, dashboards and reporting, scheduling and "
               "planning, back-office setup (invoicing, bookkeeping systems), project controls, marketplace listing management "
               "and social media growth. He does not build websites, apps, logos or design work, and does not do sales.\n\n"
               "For each numbered post, give a fit score from 0 to 10 (10: squarely his services, a real business, a clear "
               "scope and a budget worth the work) and one short reason. Reply with one line per post, exactly like:\n"
               "1 | 8 | reason\n\nPOSTS:\n{posts}")


def ai_rank(writer, leads: list[dict], log=print) -> None:
    """Score each lead 0-10 with the free writer models, ten at a time; leads keep their keyword score when it can't."""
    for i in range(0, len(leads), 10):
        chunk = leads[i:i + 10]
        posts = "\n".join(f"{n}. {x['title']} | {x.get('budget') or 'budget not listed'} | {_summary(x.get('body', ''), 500)}"
                          for n, x in enumerate(chunk, 1))
        try:
            text = writer._complete([{"role": "user", "content": RANK_PROMPT.format(name=writer.name, posts=posts)}],
                                    max_tokens=60 * len(chunk), log=lambda *a: None, match=True)
        except Exception as e:
            log(f"  consulting leads: AI ranking skipped ({str(e)[:60]})")
            return
        for line in (text or "").splitlines():
            m = re.match(r"\s*(\d+)\s*[|.)]\s*(\d+)\s*\|\s*(.+)", line)
            if m and 1 <= int(m.group(1)) <= len(chunk):
                x = chunk[int(m.group(1)) - 1]
                x["ai"] = min(10, int(m.group(2)))
                x["why"] = m.group(3).strip()[:160]


DRAFT_PROMPT = ("Write a short reply {first} could send to this project post, as {first}, in his voice. Say plainly how he'd "
                "approach this specific job and the relevant experience he actually has (only from the facts you were "
                "given, never invented). Mention a quick call or a few questions about scope if that fits naturally. "
                "Concise but not oversimplified, no subject line, no greeting placeholder, sign off with his first name.\n\n"
                "PROJECT POST:\nTitle: {title}\nBudget: {budget}\n{body}")


def draft_reply(writer, lead: dict) -> str:
    try:
        text = writer._complete([{"role": "system", "content": writer.system},
                                 {"role": "user", "content": DRAFT_PROMPT.format(first=writer.first, title=lead["title"],
                                                                                 budget=lead.get("budget") or "not listed",
                                                                                 body=_summary(lead.get("body", ""), 2500))}],
                                max_tokens=450, log=lambda *a: None, prefer=getattr(writer, "write_prefer", ()))
        return writer._clean(text or "").strip()
    except Exception:
        return ""


# ----------------------------------------------------------------------------------------------------------- the run
def run(cfg: dict, db, log=print, fetch=None, send=None, now: float | None = None, writer=None) -> int:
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
    _ensure(db)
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
    MIN_HOURLY[0], MIN_FIXED[0] = float(p.get("min_hourly", 40)), float(p.get("min_fixed", 150))
    low = [r[0] for r in db.conn.execute("SELECT id, budget FROM projects WHERE sent_at='' AND coalesce(budget,'')!=''")
           if under_threshold(r[1], MIN_HOURLY[0], MIN_FIXED[0])]
    db.conn.executemany("UPDATE projects SET sent_at='below your pricing' WHERE id=?", [(i,) for i in low])
    new = []
    for lead in found:
        if lead["posted"] and now - lead["posted"] > max_age:
            continue
        if db.conn.execute("SELECT 1 FROM projects WHERE id=?", (lead["id"],)).fetchone():
            continue
        ok, s = keep(lead, int(p.get("min_score", 3)))
        db.conn.execute("INSERT OR IGNORE INTO projects (id, source, title, url, budget, summary, score, found_at, sent_at, "
                        "contact, body) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (lead["id"], lead["source"], lead["title"], lead["url"], lead["budget"], _summary(lead["body"]), s,
                         datetime.now().isoformat(timespec="seconds"), "" if ok else "not a fit", contact_of(lead["body"]),
                         lead["body"][:4000]))
        if ok:
            new.append({**lead, "score": s})
    db.conn.commit()
    # (2026-12-26) fits that didn't make an earlier email (more than max_per_email found that day) wait for the next one,
    # instead of being dropped
    cutoff = datetime.fromtimestamp(now - max_age).isoformat(timespec="seconds")
    seen_ids = {x["id"] for x in new}
    for r in db.conn.execute("SELECT id, source, title, url, budget, coalesce(body, summary), score FROM projects WHERE sent_at='' "
                             "AND score >= ? AND found_at >= ?", (int(p.get("min_score", 3)), cutoff)).fetchall():
        if r[0] not in seen_ids:
            new.append({"id": r[0], "source": r[1], "title": r[2], "url": r[3], "budget": r[4] or "", "body": r[5] or "",
                        "posted": 0, "score": r[6]})
    if not new:
        log("  consulting leads: nothing new that fits")
        return 0
    new.sort(key=lambda x: (-x["score"], -(x["posted"] or 0)))
    if writer is not None and p.get("ai_rank", True):
        ai_rank(writer, new[: int(p.get("ai_rank_max", 120))], log)
        min_ai = int(p.get("min_ai_score", 4))
        dropped = [x for x in new if "ai" in x and x["ai"] < min_ai]
        if dropped:
            db.conn.executemany("UPDATE projects SET sent_at='not a fit (AI)' WHERE id=?", [(x["id"],) for x in dropped])
            db.conn.commit()
        new = [x for x in new if not ("ai" in x and x["ai"] < min_ai)]
        new.sort(key=lambda x: (-(x.get("ai", -1)), -x["score"], -(x["posted"] or 0)))
        if not new:
            log("  consulting leads: nothing new that fits")
            return 0
    waiting = max(0, len(new) - int(p.get("max_per_email", 25)))
    new = new[: int(p.get("max_per_email", 25))]
    drafts = {}
    if writer is not None:
        for x in new[: int(p.get("drafts", 8))]:
            d = draft_reply(writer, x)
            if d:
                drafts[x["id"]] = d
    names = {"hn": "Hacker News", "reddit": "Reddit", "freelancer": "Freelancer.com", "remotive": "Remotive", "jobicy": "Jobicy",
             "remoteok": "Remote OK", "himalayas": "Himalayas"}
    lines = []
    for i, x in enumerate(new, 1):
        when = datetime.fromtimestamp(x["posted"], ZoneInfo("America/Denver")).strftime("%b %-d") if x["posted"] else ""
        meta = " | ".join(v for v in (names.get(x["source"], x["source"]), x["budget"], when) if v)
        fit = f"Fit {x['ai']}/10: {x.get('why', '')}\n   " if "ai" in x else ""
        contact = db.conn.execute("SELECT contact FROM projects WHERE id=?", (x["id"],)).fetchone()
        contact = (contact[0] if contact else "") or ""
        how = (f"   Reply by email to {contact}: pick it and I send the draft\n" if contact
               else "   Reply on the site (open the link)\n")
        draft = how + (("   Draft reply:\n" + "\n".join("     " + ln for ln in drafts[x["id"]].splitlines()) + "\n")
                       if x["id"] in drafts else "")
        lines.append(f"{i}. {x['title']}\n   {meta}\n   {fit}{_summary(x['body'])}\n   {x['url']}\n{draft}")
    text = ("New consulting and freelance projects that match your services, best fits first. Nothing has been sent.\n\n"
            "To act on them, reply to this email:\n"
            "  send 1 3   sends those drafts from your alumni email to posters who gave an email address\n"
            "  draft 9 12   writes drafts for those and emails them to you first\n"
            "Leads without an email address are answered on their site: open the link and paste the draft.\n\n"
            + "\n".join(lines)
            + (f"\n{waiting} more that fit are saved for the next email.\n" if waiting else ""))
    me = os.environ.get("IMAP_USER", "")
    if not (me and mailbox.configured()):
        log(f"  consulting leads: {len(new)} found, but email isn't set up")
        return 0
    from .interviews import _send
    for x in new:
        if x["id"] in drafts:
            db.conn.execute("UPDATE projects SET draft=? WHERE id=?", (drafts[x["id"]], x["id"]))
    tag = datetime.fromtimestamp(now, ZoneInfo("America/Denver")).strftime("%b %-d %-I%p").replace("AM", "am").replace("PM", "pm")
    db.meta_set(f"leads:{tag}", json.dumps([x["id"] for x in new]))
    try:
        (send or _send)(cfg, me, f"Consulting leads: {len(new)} new ({tag})", text, new_thread=True)
    except Exception as e:
        log(f"  consulting leads: email failed ({str(e)[:80]})")
        return 0
    stamp = datetime.now().isoformat(timespec="seconds")
    db.conn.executemany("UPDATE projects SET sent_at=? WHERE id=?", [(stamp, x["id"]) for x in new])
    db.conn.commit()
    log(f"  consulting leads: {len(new)} emailed to you")
    return len(new)


# ---------------------------------------------------------------------------------------- your answers to a leads email
PICK_RX = re.compile(r"^\s*(send|draft)\b([\d ,and&]+)", re.I | re.M)
TAG_RX = re.compile(r"Consulting leads: \d+ new \(([^)]+)\)", re.I)


def handle_replies(cfg: dict, db, log=print, writer=None, search=None, send=None) -> int:
    """Your reply to a 'Consulting leads' email: 'send 1 3' emails those drafts to posters who gave an address (once each),
    'draft 9 12' writes drafts for those and emails them to you. You get one email saying what happened."""
    import os
    from . import mailbox
    from .interviews import _send
    if not mailbox.configured():
        return 0
    _ensure(db)
    me = os.environ.get("IMAP_USER", "")
    since = float(db.meta_get("leads_reply_at", "0") or 0) or time.time() - 3 * 86400
    try:
        msgs = (search or mailbox.search)(since, 'subject:"Consulting leads"', ("INBOX", "[Gmail]/Sent Mail"), max_n=30,
                                          include_own=True)
    except Exception as e:
        log(f"  consulting leads: your replies not read ({str(e)[:80]})")
        return 0
    mine = sorted([m for m in msgs if m["ts"] > since and me.lower() in (m.get("from") or "").lower()
                   and (m.get("subject") or "").lower().startswith("re:")], key=lambda m: m["ts"])
    done = 0
    seen_ids = set()
    for m in mine:
        if m.get("message_id") in seen_ids:
            continue
        seen_ids.add(m.get("message_id"))
        t = TAG_RX.search(m.get("subject") or "")
        ids = json.loads(db.meta_get(f"leads:{t.group(1)}", "[]") or "[]") if t else []
        body = (m.get("body") or "").split("\nOn ")[0]            # your words, not the quoted email
        report = []
        for kind, nums in PICK_RX.findall(body):
            for n in [int(x) for x in re.findall(r"\d+", nums)]:
                if not 1 <= n <= len(ids):
                    report.append(f"{n}: no lead with that number in that email")
                    continue
                r = db.conn.execute("SELECT id, title, url, contact, draft, replied_at, coalesce(body, summary), budget "
                                    "FROM projects WHERE id=?", (ids[n - 1],)).fetchone()
                lid, title, url, contact, draft, replied, lbody, budget = r
                if kind.lower() == "draft" or not draft:
                    if writer is None:
                        report.append(f"{n}. {title}: no writer available this run, try again later")
                        continue
                    d = draft_reply(writer, {"title": title, "budget": budget, "body": lbody or ""})
                    if d:
                        db.conn.execute("UPDATE projects SET draft=? WHERE id=?", (d, lid))
                        report.append(f"{n}. {title}\n   {url}\n   Draft (reply 'send {n}' to send it" +
                                      (f" to {contact}" if contact else ", or paste it on the site") + "):\n" +
                                      "\n".join("     " + ln for ln in d.splitlines()))
                    continue
                if replied:
                    report.append(f"{n}. {title}: already sent on {replied[:10]}")
                elif not contact:
                    report.append(f"{n}. {title}: no email address in the post, answer it on the site: {url}\n" +
                                  "\n".join("     " + ln for ln in draft.splitlines()))
                else:
                    try:
                        clean = re.sub(r"^\s*(\[?\s*hiring\s*\]?|seeking freelancers?)\s*[-:|]*\s*", "", title, flags=re.I)
                        (send or _send)(cfg, contact, f"Re: {clean[:90]}", draft, new_thread=True,
                                        sender=(cfg.get("facts") or {}).get("full_name") or "")
                        db.conn.execute("UPDATE projects SET replied_at=? WHERE id=?",
                                        (datetime.now().isoformat(timespec="seconds"), lid))
                        report.append(f"{n}. {title}: sent to {contact}")
                        done += 1
                    except Exception as e:
                        report.append(f"{n}. {title}: sending failed ({str(e)[:60]})")
        db.meta_set("leads_reply_at", str(m["ts"]))
        db.conn.commit()
        if report:
            try:
                (send or _send)(cfg, me, m.get("subject") or "Consulting leads", "What happened with your picks:\n\n" +
                                "\n\n".join(report) + "\n", m.get("message_id") or "")
            except Exception:
                pass
            log(f"  consulting leads: handled your reply ({len(report)} picks)")
    return done
