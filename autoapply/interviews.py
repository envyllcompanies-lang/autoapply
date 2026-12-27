"""Interview scheduling (2026-12-02, your request): when an employer's email invites you to an interview, the bot

  * books a time through the email's scheduling link (Calendly, cal.com, Google appointment pages, YouCanBookMe and
    similar booking pages): the earliest open time inside your availability (interviews: in settings.yaml), with your
    name, email and phone, and only after the page confirms the booking is it counted as booked;
  * answers an email that asks for your availability (and has no booking link) with a few open times, as a reply in the
    same thread from your application inbox, signed with your name and phone;
  * leaves everything else to you: a link it could not finish, a sender that does not take replies (no-reply), an email
    you already answered yourself (your Sent folder is checked first).

Each invitation is handled once (remembered by its email's id). Every booking, reply and hand-back goes to the top of
your summary email. Times you booked are kept so two interviews never land on top of each other (buffer_minutes), and a
day never gets more than max_per_day. The public log says only what kind of thing was done, never the employer's words.
"""
from __future__ import annotations

import re
import time
from datetime import datetime, timedelta, date
from email.utils import parseaddr

DEFAULTS = {"enabled": True, "book_links": True, "reply_with_times": True, "timezone": "America/Denver",
            "days": ["Mon", "Tue", "Wed", "Thu", "Fri"], "hours": "09:00-17:00", "min_notice_hours": 24,
            "max_days_ahead": 10, "max_per_day": 2, "buffer_minutes": 30, "length_minutes": 30}

# (the history file is public: only a fingerprint of the email, what was done and, for a booking, its start time are kept;
# the employer's words, links and your reply stay in your inbox and your summary email)
SCHEMA = """CREATE TABLE IF NOT EXISTS interviews (msg_id TEXT PRIMARY KEY, job_key TEXT, action TEXT, starts TEXT, at TEXT)"""

# booking pages the bot knows how to read; the first link of these in an invitation is the one used
BOOK_LINK = re.compile(r"https?://(?:www\.)?(?:calendly\.com/[\w./%-]+|cal\.com/[\w./%-]+|app\.cal\.com/[\w./%-]+|[\w-]+\.youcanbook\.me[\w./%-]*|"
                       r"calendar\.app\.google/[\w-]+|calendar\.google\.com/calendar/(?:u/\d+/)?appointments/[\w./?=%-]+|"
                       r"outlook\.office(?:365)?\.com/(?:book|bookwithme|owa/calendar)/[\w./@%?=&-]+|"
                       r"(?:app\.)?goodtime\.io/[\w./?=&%-]+|schedule\.gem\.com/[\w./?=&%-]+|app\.modernloop\.io/[\w./?=&%-]+|"
                       r"(?:app\.)?greenhouse\.io/[\w./-]*(?:schedul|availability)[\w./?=&%-]*|"
                       r"jobs\.ashbyhq\.com/[\w./-]*schedul[\w./?=&%-]*|hire\.lever\.co/[\w./-]*schedul[\w./?=&%-]*)", re.I)
MEETING_LINK = re.compile(r"https?://[\w.-]*(?:zoom\.us/j|teams\.microsoft\.com/l/meetup|meet\.google\.com)/[\w./?=&%-]+", re.I)
ASKS_TIMES = re.compile(r"your availability|availability (for|to|this|next|over)|times? (that )?(work|works) (best |well )?for you|"
                        r"when (are|would) you (be )?(available|free)|what (times?|days?) (work|are good|would work)|"
                        r"(share|send|provide|let (me|us) know) (a few|some|your|two or three|2-3|2 or 3) (times?|availability|windows?|slots?|days?)|"
                        r"(are|would) you (be )?(available|free) (on|this|next|tomorrow|monday|tuesday|wednesday|thursday|friday)", re.I)
NO_REPLY = re.compile(r"no-?reply|do-?not-?reply|donotreply|notifications?@|mailer|bounce", re.I)
DONE_RX = re.compile(r"you are scheduled|you're scheduled|is scheduled|has been scheduled|(booking|meeting|appointment|interview|event) "
                     r"(is )?(confirmed|booked|scheduled)|confirmed|booked!?|you('re| are) (all )?set|added to (your|the) calendar|"
                     r"invitation (has been )?sent|see you (then|soon)", re.I)


def settings(cfg: dict) -> dict:
    out = dict(DEFAULTS)
    out.update((cfg.get("interviews") or {}))
    return out


def ensure(db):
    db.conn.executescript(SCHEMA)
    db.conn.commit()


# ------------------------------------------------------------------------------------------------------- your calendar
def _tz(s: dict):
    from zoneinfo import ZoneInfo
    return ZoneInfo(str(s.get("timezone") or "America/Denver"))


def _hours(s: dict) -> tuple[int, int]:
    m = re.match(r"\s*(\d{1,2})(?::(\d\d))?\s*-\s*(\d{1,2})(?::(\d\d))?", str(s.get("hours") or "09:00-17:00"))
    if not m:
        return 9 * 60, 17 * 60
    return int(m.group(1)) * 60 + int(m.group(2) or 0), int(m.group(3)) * 60 + int(m.group(4) or 0)


def booked_times(db) -> list[datetime]:
    out = []
    for (st,) in db.conn.execute("SELECT starts FROM interviews WHERE action='booked' AND starts != ''"):
        try:
            out.append(datetime.fromisoformat(st))
        except ValueError:
            pass
    return out


def fits(start: datetime, s: dict, booked: list[datetime], now: datetime | None = None) -> bool:
    """Is this start time (timezone-aware) inside your availability, far enough ahead, and clear of your other interviews?"""
    tz = _tz(s)
    now = now or datetime.now(tz)
    t = start.astimezone(tz)
    if t < now + timedelta(hours=float(s.get("min_notice_hours", 24))) or t > now + timedelta(days=int(s.get("max_days_ahead", 10)) + 1):
        return False
    if t.strftime("%a") not in [str(d)[:3].title() for d in s.get("days") or DEFAULTS["days"]]:
        return False
    lo, hi = _hours(s)
    mins = t.hour * 60 + t.minute
    length = int(s.get("length_minutes", 30))
    if mins < lo or mins + length > hi:
        return False
    buf = timedelta(minutes=int(s.get("buffer_minutes", 30)) + length)
    same_day = [b for b in booked if b.astimezone(tz).date() == t.date()]
    if len(same_day) >= int(s.get("max_per_day", 2)):
        return False
    return not any(abs(b - start) < buf for b in booked)


def open_windows(s: dict, booked: list[datetime], n: int = 3, now: datetime | None = None) -> list[str]:
    """A few open stretches of your availability on the next working days, written for an email:
    'Tuesday, Dec 9: 9:00 AM - 5:00 PM MT'."""
    tz = _tz(s)
    now = now or datetime.now(tz)
    lo, hi = _hours(s)
    days = [str(d)[:3].title() for d in s.get("days") or DEFAULTS["days"]]
    abbr = now.strftime("%Z") or ""
    abbr = {"MST": "MST", "MDT": "MST", "PST": "PT", "PDT": "PT", "EST": "ET", "EDT": "ET", "CST": "CT", "CDT": "CT"}.get(abbr, abbr)
    out = []
    d = (now + timedelta(hours=float(s.get("min_notice_hours", 24)))).date()
    for _ in range(int(s.get("max_days_ahead", 10)) + 7):
        if len(out) >= n:
            break
        if d.strftime("%a") in days:
            taken = sorted(b.astimezone(tz) for b in booked if b.astimezone(tz).date() == d)
            if len(taken) < int(s.get("max_per_day", 2)):
                start = datetime(d.year, d.month, d.day, lo // 60, lo % 60, tzinfo=tz)
                if d == (now + timedelta(hours=float(s.get("min_notice_hours", 24)))).date():
                    earliest = now + timedelta(hours=float(s.get("min_notice_hours", 24)))
                    if earliest > start:
                        start = (earliest + timedelta(minutes=59)).replace(minute=0, second=0, microsecond=0)
                end = datetime(d.year, d.month, d.day, hi // 60, hi % 60, tzinfo=tz)
                if not taken and end - start >= timedelta(minutes=60):
                    out.append(f"{start.strftime('%A, %b')} {start.day}: {_clock(start)} - {_clock(end)} {abbr}".strip())
                elif taken and end - start >= timedelta(minutes=60):
                    # around the interview already booked that day
                    buf = timedelta(minutes=int(s.get("buffer_minutes", 30)) + int(s.get("length_minutes", 30)))
                    first = taken[0]
                    if first - buf - start >= timedelta(minutes=60):
                        out.append(f"{start.strftime('%A, %b')} {start.day}: {_clock(start)} - {_clock(first - buf)} {abbr}".strip())
                    elif end - (taken[-1] + buf) >= timedelta(minutes=60):
                        out.append(f"{start.strftime('%A, %b')} {start.day}: {_clock(taken[-1] + buf)} - {_clock(end)} {abbr}".strip())
        d += timedelta(days=1)
    return out


def _clock(t: datetime) -> str:
    return t.strftime("%I:%M %p").lstrip("0")


# ---------------------------------------------------------------------------------------------------- reading invites
def links(m: dict) -> tuple[str | None, str | None]:
    """(booking link, meeting link) in an email: a page to pick a time on, or an interview that is already set."""
    body = m.get("body") or ""
    hrefs = re.findall(r"href=[\"']([^\"']+)[\"']", body, re.I) + re.findall(r"https?://[^\s<>\"')\]]+", body)
    hrefs = [h.replace("&amp;", "&") for h in hrefs]
    book = next((h for h in hrefs if BOOK_LINK.match(h)), None)
    meet = next((h for h in hrefs if MEETING_LINK.match(h)), None)
    return book, meet


def reply_text(s: dict, facts: dict, role: str, company: str, windows: list[str], greeting: str = "") -> str:
    """A short availability reply in your voice: plain thanks, the role, your times, an easy way to reach you."""
    name = str(facts.get("full_name") or "").strip()
    phone = str(facts.get("phone") or "").strip()
    hello = f"Hi {greeting}," if greeting else "Hi there,"
    where = f" at {company}" if company else ""
    lines = [hello, "", f"Thank you for reaching out. I'd love to talk about the {role} role{where}.", ""] + \
            ([str(s.get("availability_note")).strip(), ""] if s.get("availability_note") else []) + \
            ["These times work for me:", ""] + [f"- {w}" for w in windows] + \
            ["", "I'm happy to work around your schedule if another time is easier." +
             (f" My cell is {phone}." if phone else ""), "", "Looking forward to it.", "", "Best,", name]
    return "\n".join(lines).strip() + "\n"


def _first_name(frm: str) -> str:
    disp = parseaddr(frm or "")[0].strip().strip('"')
    if not disp or re.search(r"recruit|talent|careers?|hiring|team|hr\b|people|jobs?|noreply|no-reply|notifications?", disp, re.I):
        return ""
    first = re.split(r"[\s,]+", disp)[0]
    return first if re.fullmatch(r"[A-Za-z][A-Za-z'-]{1,20}", first) else ""


# ------------------------------------------------------------------------------------------------------ booking pages
_SLOT_RX = re.compile(r"^\s*(\d{1,2})(?::(\d{2}))?\s*([ap])\.?\s*m\.?\s*$", re.I)


def _slot_time(text: str, day: date, tz) -> datetime | None:
    m = _SLOT_RX.match(text or "")
    if not m:
        return None
    h, mi, ap = int(m.group(1)), int(m.group(2) or 0), m.group(3).lower()
    if h == 12:
        h = 0
    if ap == "p":
        h += 12
    try:
        return datetime(day.year, day.month, day.day, h, mi, tzinfo=tz)
    except ValueError:
        return None


_DAY_LABEL = re.compile(r"(january|february|march|april|may|june|july|august|september|october|november|december)\s+(\d{1,2})(?:,?\s+(\d{4}))?", re.I)


def _label_day(label: str, today: date) -> date | None:
    m = _DAY_LABEL.search(label or "")
    if not m:
        return None
    month = ["january", "february", "march", "april", "may", "june", "july", "august", "september", "october", "november",
             "december"].index(m.group(1).lower()) + 1
    year = int(m.group(3)) if m.group(3) else (today.year + (1 if month < today.month else 0))
    try:
        return date(year, month, int(m.group(2)))
    except ValueError:
        return None


def book(page, url: str, s: dict, facts: dict, booked: list[datetime], log=print) -> tuple[datetime | None, str]:
    """Book the earliest open time inside your availability on a booking page. Returns (start, '') when the page confirms
    it, else (None, why). The browser runs in your time zone, so the page shows times in it (Calendly, cal.com, Google
    and YouCanBookMe show the visitor's local time)."""
    tz = _tz(s)
    today = datetime.now(tz).date()
    page.goto(url, wait_until="domcontentloaded", timeout=45000)
    page.wait_for_timeout(3500)
    body = page.inner_text("body")[:4000]
    if re.search(r"captcha|verify you are human|are you a robot", body, re.I):
        return None, "the booking page asks for a human check"
    if re.search(r"no (times|availability|slots)|not available|no longer available|page not found|404", body[:600], re.I):
        return None, "the booking page shows no open times"
    # 1) a day to pick (Calendly / cal.com / Google: buttons labelled with the date), then the times of that day
    days = page.locator("button[aria-label], [role=button][aria-label], [data-date], td[aria-label] button").filter(visible=True)
    tried = 0
    for i in range(min(days.count(), 60)):
        el = days.nth(i)
        lab = (el.get_attribute("aria-label") or el.get_attribute("data-date") or el.inner_text() or "")
        if re.search(r"unavailable|no times|disabled", lab, re.I) or el.is_disabled():
            continue
        d = _label_day(lab, today)
        if d is None:
            m = re.match(r"(\d{4})-(\d{2})-(\d{2})", lab)
            d = date(int(m.group(1)), int(m.group(2)), int(m.group(3))) if m else None
        if d is None or d < today:
            continue
        if d.strftime("%a") not in [str(x)[:3].title() for x in s.get("days") or DEFAULTS["days"]]:
            continue
        tried += 1
        if tried > 12:
            break
        try:
            el.click(timeout=4000)
            page.wait_for_timeout(1800)
        except Exception:
            continue
        got = _pick_time(page, d, tz, s, booked, log)
        if got:
            return _finish_form(page, got, facts, log)
    # 2) a page that lists every time at once (YouCanBookMe, some Google pages): buttons whose text is a time, under a date
    got = _pick_time(page, None, tz, s, booked, log)
    if got:
        return _finish_form(page, got, facts, log)
    return None, "no open time on the booking page fits your availability"


def _pick_time(page, day: date | None, tz, s: dict, booked: list, log):
    slots = page.locator("button, [role=button], a, li[role=option]").filter(has_text=re.compile(r"^\s*\d{1,2}(:\d{2})?\s*[ap]\.?\s*m\.?\s*$", re.I)).filter(visible=True)
    for i in range(min(slots.count(), 80)):
        el = slots.nth(i)
        txt = (el.inner_text() or "").strip()
        d = day
        if d is None:
            try:
                ctx = el.evaluate("e => { let p = e; for (let k = 0; k < 6 && p; k++) { p = p.parentElement; "
                                  "const t = (p && (p.getAttribute('aria-label') || p.getAttribute('data-date') || "
                                  "(p.previousElementSibling && p.previousElementSibling.innerText))) || ''; if (t) return t; } return ''; }")
            except Exception:
                ctx = ""
            d = _label_day(ctx or "", datetime.now(tz).date())
            if d is None:
                continue
        start = _slot_time(txt, d, tz)
        if start and fits(start, s, booked):
            try:
                el.click(timeout=4000)
                page.wait_for_timeout(1500)
                nxt = page.get_by_role("button", name=re.compile(r"^\s*(next|confirm|continue|select)\b", re.I)).filter(visible=True)
                if nxt.count():
                    nxt.first.click(timeout=4000)
                    page.wait_for_timeout(2000)
                return start
            except Exception:
                continue
    return None


def _finish_form(page, start: datetime, facts: dict, log) -> tuple[datetime | None, str]:
    full = str(facts.get("full_name") or "").strip()
    first, last = (full.split()[0], " ".join(full.split()[1:])) if full else ("", "")
    vals = [(r"full.?name|^name$|your name", full), (r"first.?name|given", first), (r"last.?name|surname|family", last),
            (r"e-?mail", str(facts.get("email") or __import__("os").environ.get("IMAP_USER", ""))),
            (r"phone|mobile|cell|sms", str(facts.get("phone") or ""))]
    for inp in page.locator("input:not([type=hidden]):not([type=checkbox]):not([type=radio]), textarea").filter(visible=True).all()[:20]:
        try:
            key = " ".join(filter(None, [inp.get_attribute("name"), inp.get_attribute("id"), inp.get_attribute("placeholder"),
                                         inp.get_attribute("aria-label"), inp.get_attribute("autocomplete")])).lower()
            if inp.input_value().strip():
                continue
            val = next((v for rx, v in vals if re.search(rx, key) and v), None)
            if val:
                inp.fill(val, timeout=3000)
            elif inp.evaluate("e => e.required || e.getAttribute('aria-required') === 'true'"):
                return None, "the booking form asks something the bot has no answer for"
        except Exception:
            continue
    btn = page.get_by_role("button", name=re.compile(r"schedule|confirm|book|submit|reserve", re.I)).filter(visible=True)
    if not btn.count():
        return None, "no button to confirm the booking"
    btn.last.click(timeout=5000)
    for _ in range(12):
        page.wait_for_timeout(1000)
        if DONE_RX.search(page.inner_text("body")[:3000]):
            return start, ""
    return None, "the booking page did not confirm the booking"


# --------------------------------------------------------------------------------------------------------- the pipeline
def remote_location(loc: str) -> bool:
    """(2026-12-26) True when a job's listed place says it's remote (and not hybrid or on-site)."""
    from . import sources
    l = sources.norm_location(loc or "")
    return bool(sources.REMOTE_RX.search(l) or re.search(r"work(ing)? from home|\bwfh\b|remote", l, re.I)) \
        and not sources.PART_REMOTE_LOC.search(l) and not sources.foreign_place(loc or "")


def ignore_onsite(db, log=print) -> int:
    """(2026-12-26, your request) Remote only: an interview invitation for a job that isn't remote is set aside, so it's
    never booked, answered or put on your interview list."""
    ensure(db)
    rows = db.conn.execute("SELECT key, title, company, location FROM jobs WHERE outcome='interview' "
                           "AND coalesce(iv_state,'')=''").fetchall()
    n = 0
    for r in rows:
        if not remote_location(r["location"]):
            db.conn.execute("UPDATE jobs SET iv_state='ignored' WHERE key=?", (r["key"],))
            log(f"  interviews: set aside (not remote) {r['title']} @ {r['company']}, {r['location']}")
            n += 1
    db.conn.commit()
    return n


def run(cfg: dict, db, company_name, log=print, notes: list | None = None, dry_run: bool = False, search=None, send=None,
        browser_page=None, now: float | None = None) -> dict:
    """Handle new interview invitations: book through a link, or reply with open times. Returns {action: count}."""
    from . import mailbox, outcomes
    s = settings(cfg)
    if not s.get("enabled") or not mailbox.configured():
        return {}
    ensure(db)
    now = now or time.time()
    try:                      # the inbox is read for this at most every 30 minutes
        if search is None and now - float(db.meta_get("interviews_scanned_at", "0") or 0) < 30 * 60:
            return {}
    except ValueError:
        pass
    db.meta_set("interviews_scanned_at", str(now))
    since = now - 14 * 86400
    if db.once("interviews-start"):
        db.meta_set("interviews_since", str(now - 3 * 86400))     # the first run looks back three days, not two weeks
    try:
        since = max(since, float(db.meta_get("interviews_since", "0") or 0))
    except ValueError:
        pass
    ignore_onsite(db, log)
    rows = db.conn.execute(
        "SELECT key, company, title, status, outcome FROM jobs WHERE status IN ('applied','unconfirmed','manual') "
        "AND outcome='interview' AND coalesce(iv_state,'')!='ignored'").fetchall()
    if not rows:
        return {}
    try:
        msgs = (search or mailbox.search)(since, outcomes.GMAIL_QUERY, ("INBOX",))
    except Exception as e:
        log(f"  interviews: the inbox could not be read ({str(e)[:80]})")
        return {}
    done_ids = {r[0] for r in db.conn.execute("SELECT msg_id FROM interviews")}
    by_co: dict = {}
    for r in rows:
        by_co.setdefault(company_name(r), []).append(r)
    facts = cfg.get("facts") or {}
    booked = booked_times(db)
    tally: dict = {}
    sent_cache: list | None = None
    for m in sorted(msgs, key=lambda x: x["ts"]):
        import hashlib
        mid = hashlib.sha1((m.get("message_id") or f"{m.get('from')}|{m.get('subject')}|{int(m['ts'])}").encode()).hexdigest()[:20]
        if mid in done_ids or outcomes.classify(m.get("subject", ""), m.get("body", "")) != "interview":
            continue
        cands = [r for name, rs in by_co.items() if name and mailbox.names_employer(name, m) for r in rs]
        if not cands:
            continue
        r = cands[-1]
        company, role = company_name(r), r["title"]
        book_url, meet = links(m)
        action, starts, detail = "", "", ""
        later = [x for x in msgs if x["ts"] > m["ts"] and re.search(r"\b(invitation|confirmed|scheduled|booked|accepted|rescheduled)\b",
                                                                     x.get("subject") or "", re.I)
                 and (mailbox.names_employer(company, x) or re.search(r"calendly|goodtime|calendar|cal\.com|youcanbook", x.get("from") or "", re.I))]
        if later:
            action, detail = "set", "a confirmation or calendar invitation came after it: the time looks set already"
        elif meet and not book_url:
            action, detail = "set", "the email already has a meeting link: the time is set (check the email for it)"
        elif book_url and s.get("book_links"):
            if dry_run:
                action, detail = "would_book", book_url
            else:
                page = browser_page() if browser_page else None
                try:
                    if page is None:
                        start, why = _book_in_own_browser(book_url, s, facts, booked, log)
                    else:
                        start, why = book(page, book_url, s, facts, booked, log)
                except Exception as e:
                    start, why = None, f"the booking page failed ({str(e).splitlines()[0][:80]})"
                if start:
                    action, starts = "booked", start.isoformat(timespec="minutes")
                    booked.append(start)
                else:
                    action, detail = "needs_you", f"{why}: {book_url}"
        elif s.get("reply_with_times") and ASKS_TIMES.search(outcomes.plain(m.get("body", ""))[:4000] + " " + (m.get("subject") or "")):
            frm = m.get("from") or ""
            if NO_REPLY.search(parseaddr(frm)[1]):
                action, detail = "needs_you", "they asked for your availability from an address that takes no replies"
            else:
                if sent_cache is None:
                    try:
                        sent_cache = mailbox.search(since, "", ("[Gmail]/Sent Mail",), max_n=200)
                    except Exception:
                        sent_cache = []
                subj = re.sub(r"^\s*(re|fwd?):\s*", "", m.get("subject") or "", flags=re.I).lower()
                already = any(x["ts"] > m["ts"] and ((x.get("in_reply_to") or "") == m.get("message_id")
                                                    or (subj and subj in (x.get("subject") or "").lower())) for x in sent_cache)
                if already:
                    action, detail = "answered", "you already replied"
                else:
                    wins = open_windows(s, booked)
                    text = reply_text(s, facts, role, company, wins, _first_name(frm))
                    if dry_run:
                        action, detail = "would_reply", text
                    else:
                        try:
                            (send or _send)(cfg, frm, m.get("subject") or "", text, m.get("message_id") or "")
                            action, detail = "replied", "; ".join(wins)
                        except Exception as e:
                            action, detail = "needs_you", f"the reply could not be sent ({str(e)[:80]})"
        else:
            action, detail = "needs_you", "the invitation needs your answer"
        db.conn.execute("INSERT OR REPLACE INTO interviews (msg_id, job_key, action, starts, at) VALUES (?,?,?,?,?)",
                        (mid, r["key"], action, starts, datetime.now().isoformat(timespec="seconds")))
        db.conn.commit()
        done_ids.add(mid)
        tally[action] = tally.get(action, 0) + 1
        if notes is not None:
            if action == "booked":
                t = datetime.fromisoformat(starts).astimezone(_tz(s))
                notes.insert(0, f"INTERVIEW BOOKED: {t.strftime('%A, %b')} {t.day} at {_clock(t)} ({s.get('timezone')}) — {role} @ {company}. "
                                f"Their confirmation email has the details; reschedule from it if the time does not work.")
            elif action == "replied":
                notes.insert(0, f"INTERVIEW: replied to {company} with your open times ({detail[:140]}) — {role}. Watch for their answer.")
            elif action == "needs_you":
                notes.insert(0, f"INTERVIEW: {role} @ {company} — {detail[:200]}")
            elif action == "set":
                notes.insert(0, f"INTERVIEW: {role} @ {company} — {detail}")
    if tally:
        log("Interviews: " + ", ".join(f"{n} {k.replace('_', ' ')}" for k, n in tally.items()) + " (details in your email)")
    return tally


def _book_in_own_browser(url: str, s: dict, facts: dict, booked: list, log):
    from playwright.sync_api import sync_playwright
    with sync_playwright() as p:
        b = p.chromium.launch()
        try:
            ctx = b.new_context(timezone_id=str(s.get("timezone") or "America/Denver"), locale="en-US")
            return book(ctx.new_page(), url, s, facts, booked, log)
        finally:
            b.close()


def _send(cfg: dict, to: str, subject: str, text: str, reply_to_id: str = "", new_thread: bool = False, sender: str = ""):
    import os
    import smtplib
    import ssl
    from email.message import EmailMessage
    user, pw = os.environ["IMAP_USER"], os.environ["IMAP_PASS"]
    f = cfg.get("facts") or {}
    msg = EmailMessage()
    shown = sender or f.get("full_name") or ""
    msg["From"] = f"{shown} <{user}>" if shown else user
    msg["To"] = to
    msg["Subject"] = subject if new_thread or subject.lower().startswith("re:") else f"Re: {subject}"
    # Your local time and no Message-ID of our own: Gmail adds its own, so the headers match an email sent from Gmail.
    from email.utils import format_datetime
    from zoneinfo import ZoneInfo
    msg["Date"] = format_datetime(datetime.now(ZoneInfo("America/Denver")))
    if reply_to_id:
        msg["In-Reply-To"] = reply_to_id
        msg["References"] = reply_to_id
    msg.set_content(text)
    with smtplib.SMTP_SSL(os.environ.get("SMTP_HOST", "smtp.gmail.com"), 465, context=ssl.create_default_context(), timeout=30) as smtp:
        smtp.login(user, pw)
        smtp.send_message(msg)


# ------------------------------------------------------------------------------------------- your list to schedule from
def fill_pay(db, rows):
    """The pay of each invitation's posting, read from the posting itself when it was not saved with the application."""
    from .prescreen import fetch_description
    from .level import pay_range
    for r in rows:
        if "pay" in r.keys() and r["pay"]:
            continue
        try:
            desc = fetch_description(r["url"] or r["apply_url"]) or ""
        except Exception:
            desc = ""
        if not desc:
            continue                     # the posting could not be read this time: tried again next time
        lo, hi = pay_range(desc)
        val = (f"${lo:,.0f} - ${hi:,.0f} a year" if hi and hi != lo else f"${lo:,.0f} a year") if lo else "not listed in the posting"
        db.conn.execute("UPDATE jobs SET pay=? WHERE key=?", (val, r["key"]))
    db.conn.commit()


def schedule_list(db, company_name=None) -> list[str]:
    """(2026-12-03, your request) The jobs whose employer asked you to interview, newest first, each as
    'Position @ Company, Location, Wage' and then the link to the listing. You schedule them yourself."""
    q = ("SELECT * FROM jobs WHERE outcome='interview' AND status IN ('applied','unconfirmed','manual') "
         "AND coalesce(iv_state,'')='' ORDER BY outcome_at DESC")
    fill_pay(db, db.conn.execute(q).fetchall())
    rows = db.conn.execute(q).fetchall()
    out = []
    for i, r in enumerate(rows, 1):
        co = company_name(r) if company_name else (r["company"] or "")
        pay = (r["pay"] if "pay" in r.keys() else "") or "pay not listed"
        out.append(f"{i}. {r['title'].strip()} @ {co} — {r['location'] or 'location not listed'} — {pay}\n   {r['url'] or r['apply_url']}")
    return out


WITHDRAW_RX = re.compile(r"withdraw|no longer (interested|pursuing|considering)|decline (the|this|your) (interview|invitation)|"
                         r"accepted (another|a different) (offer|position)|not (be )?moving forward", re.I)


def living_list(cfg: dict, db, company_name, log=print, search=None, send=None, now: float | None = None) -> int:
    """(2026-12-03, your request) A living list of interviews you can schedule, emailed to you whenever a new invitation
    arrives. An invitation leaves the list once you have answered it: an email from you to that employer after the
    invitation (availability sent; one saying you withdraw counts as withdrawn), a booking confirmation or calendar
    invitation from them, or a time booked by the bot. Returns how many are still open."""
    import os
    from . import mailbox, outcomes
    if not mailbox.configured():
        return 0
    now = now or time.time()
    if search is None and now - float(db.meta_get("living_list_at", "0") or 0) < 30 * 60:
        return -1
    db.meta_set("living_list_at", str(now))
    ensure(db)
    ignore_onsite(db, log)
    rows = db.conn.execute("SELECT * FROM jobs WHERE outcome='interview' AND status IN ('applied','unconfirmed','manual') "
                           "AND coalesce(iv_state,'')=''").fetchall()
    if not rows:
        return 0
    oldest = min(datetime.fromisoformat(r["outcome_at"]).timestamp() for r in rows if r["outcome_at"]) - 86400
    srch = search or mailbox.search
    try:
        sent = srch(oldest, "", ("[Gmail]/Sent Mail",), max_n=300)
        inbox = srch(oldest, "invitation OR confirmed OR scheduled OR booked OR accepted", ("INBOX",), max_n=200)
    except Exception as e:
        log(f"  interview list: inbox not read ({str(e)[:80]})")
        return -1
    me = os.environ.get("IMAP_USER", "").lower()
    for r in rows:
        co = company_name(r)
        at = datetime.fromisoformat(r["outcome_at"]).timestamp() if r["outcome_at"] else 0
        mine = [m for m in sent if m["ts"] > at and me not in (m.get("to") or "").lower()
                and mailbox.names_employer(co, {"subject": m.get("subject"), "from": m.get("to"), "body": m.get("body")})]
        state = ""
        if any(WITHDRAW_RX.search(outcomes.plain(m.get("body") or "")[:1500]) for m in mine):
            state = "withdrawn"
        elif any(m["ts"] > at and re.search(r"\b(invitation|confirmed|scheduled|booked|accepted)\b", m.get("subject") or "", re.I)
                 and mailbox.names_employer(co, m) for m in inbox):
            state = "scheduled"
        elif mine:
            state = "replied"
        elif db.conn.execute("SELECT 1 FROM interviews WHERE job_key=? AND action='booked'", (r["key"],)).fetchone():
            state = "scheduled"
        if state:
            db.conn.execute("UPDATE jobs SET iv_state=? WHERE key=?", (state, r["key"]))
    db.conn.commit()
    open_rows = db.conn.execute("SELECT key FROM jobs WHERE outcome='interview' AND status IN ('applied','unconfirmed','manual') "
                                "AND coalesce(iv_state,'')=''").fetchall()
    keys = {r["key"] for r in open_rows}
    told = set(filter(None, (db.meta_get("living_list_told", "") or "").split("|")))
    if keys - told:                       # a new invitation: the whole current list goes to you
        lines = schedule_list(db, company_name)
        text = ("Interviews you can schedule right now (position @ company - place - pay, then the listing):\n\n" +
                "\n".join(lines) + "\n\nEach one leaves this list once you send availability, book a time or withdraw. "
                "Tell me in chat which numbers to schedule.\n")
        (send or _send)(cfg, me, f"Interviews to schedule ({len(lines)})", text, "")
        log(f"  interview list: emailed to you ({len(keys - told)} new)")
    db.meta_set("living_list_told", "|".join(sorted(keys)))
    return len(keys)


# Only a short request you type yourself ('interviews', 'interview list?'). The bot's own emails ('Interviews to schedule
# (6)', 'Re: ...', 'Sent: ...') never match, so it can't answer itself (it did on 2026-12-03).
ASK_SUBJECT = re.compile(r"\s*(fwd?:\s*)?interviews?(\s+list)?\s*[?.!]*\s*", re.I)


def answer_query(cfg: dict, db, company_name, log=print, search=None, send=None) -> bool:
    """(2026-12-03, your request) The numbered list of interviews to schedule is sent only when you ask for it: an email
    from your own address to your application inbox with 'interviews' in the subject. The answer arrives on the next run
    (within about an hour), as a reply to your email."""
    import os
    from . import mailbox
    if not mailbox.configured():
        return False
    me = os.environ.get("IMAP_USER", "").lower()
    since = float(db.meta_get("interview_query_at", "0") or 0) or time.time() - 2 * 86400
    try:
        msgs = (search or mailbox.search)(since, "subject:interviews", ("INBOX",), max_n=20, include_own=True)
    except Exception as e:
        log(f"  interview list request: inbox not read ({str(e)[:80]})")
        return False
    asks = [m for m in msgs if m["ts"] > since and me and me in (m.get("from") or "").lower()
            and ASK_SUBJECT.fullmatch(m.get("subject") or "")]
    if not asks:
        return False
    m = max(asks, key=lambda x: x["ts"])
    lines = schedule_list(db, company_name) or ["No interview invitations right now."]
    text = ("Interviews you can schedule (position @ company - place - pay, then the listing):\n\n" + "\n".join(lines) +
            "\n\nTell me in chat which numbers you want to schedule.\n")
    (send or _send)(cfg, me, m.get("subject") or "interviews", text, m.get("message_id") or "")
    db.meta_set("interview_query_at", str(m["ts"]))
    log("  interview list: sent to you (you asked by email)")
    return True


if __name__ == "__main__":       # python -m autoapply.interviews list
    import sys
    from .db import DB
    for line in schedule_list(DB(sys.argv[2] if len(sys.argv) > 2 else "applications.db")) or ["No interview invitations right now."]:
        print(line)


# --------------------------------------------------------------------------------------------- replies you approved
APPROVED = {   # (2026-12-03) the replies you read and approved in chat; each is sent once, in the employer's own thread
    "id": "2026-12-03-a",
    "schedule": {
        "greenhouse:affirm:8215380003": (
            "Thanks for reaching out, I'm excited to talk about the Licensing Specialist role. Keeping a company's licenses "
            "organized and on schedule across a lot of states is the kind of detail work I like.\n\n"
            "I'm free weekdays after 4:15 PM MST. Monday, Tuesday or Wednesday next week anytime from 4:15 to 7:00 would "
            "work, but I can make another time work if that's easier for you.", "Thanks,"),
        "bamboohr:curtinmaritime:412": (
            "Thank you for getting back to me. I'd really like to learn more about the Associate Project Manager role, "
            "especially how projects are run on the marine construction side.\n\n"
            "I'm available weekdays after 4:15 PM MST (3:15 PM your time). Next Monday through Wednesday are all open for "
            "me after then, and I'm happy to adjust if something else fits better.", "Best,"),
        "greenhouse:branch:8207561003": (
            "Thanks for the note. I'd love to talk about the Compliance Analyst role. My background in industrial and systems "
            "engineering is a lot of process and documentation work, so this felt like a natural fit.\n\n"
            "I'm open weekdays after 4:15 PM MST. Monday, Tuesday or Wednesday next week would all work, and I can move "
            "things around if you need a different time.", "Thanks,"),
        "workday:onni:R-102444": (
            "Thank you for reaching out about the Development Coordinator position. I'm very interested, and the chance to "
            "work on projects in LA is a big part of why I applied.\n\n"
            "I'm available weekdays after 4:15 PM MST, which is 3:15 PM in LA. Next Monday through Wednesday all work for "
            "me after that time, and I'm flexible if another day is better.", "Best,"),
    },
    "withdraw": ["workday:ryder:R186486", "greenhouse:careerteam:4752925005", "greenhouse:spacex:8961601002",
                 "greenhouse:redpeak:4478572009", "workday:mksinst:R21941-1",
                 "greenhouse:freedomcare:jb-https-freedomcare-com-jobs-8046120003-gh_jid-8046120003",
                 "paylocity:Gunnison County:jb-s-recruiting-paylocity-com-recruiting-Jobs-Details-4657268"],
}
ROLE_NAMES = {"workday:ryder:R186486": "Operations Management Trainee", "greenhouse:careerteam:4752925005": "Systems Analyst",
              "greenhouse:spacex:8961601002": "Production Coordinator",
              "greenhouse:redpeak:4478572009": "Resident Services Specialist", "workday:mksinst:R21941-1": "Associate Production Planner",
              "greenhouse:freedomcare:jb-https-freedomcare-com-jobs-8046120003-gh_jid-8046120003": "Credentialing and Office Operations Specialist",
              "paylocity:Gunnison County:jb-s-recruiting-paylocity-com-recruiting-Jobs-Details-4657268": "Administrative Generalist"}


def send_approved(cfg: dict, db, company_name, log=print, search=None, send=None) -> dict:
    """Send the replies in APPROVED once: each as a reply to that employer's interview invitation (found in your inbox),
    opening with the recruiter's first name ('Hi there,' for a team inbox). An employer whose invitation can't be found,
    or whose invitation came from a no-reply address, gets nothing. You get one email saying exactly what went out."""
    import os
    from . import mailbox, outcomes
    if not mailbox.configured() or db.meta_get("approved_sent", "") == APPROVED["id"]:
        return {}
    try:
        msgs = (search or mailbox.search)(time.time() - 45 * 86400, outcomes.GMAIL_QUERY, ("INBOX",), max_n=400)
    except Exception as e:
        log(f"  approved replies: inbox not read ({str(e)[:80]}), tried next run")
        return {}
    full = str((cfg.get("facts") or {}).get("full_name") or "").strip()
    first_me = full.split()[0] if full else ""
    sent, skipped = [], []
    plan = [(k, "schedule") for k in APPROVED["schedule"]] + [(k, "withdraw") for k in APPROVED["withdraw"]]
    for key, kind in plan:
        r = db.conn.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        if not r:
            skipped.append(f"{key}: not in your history")
            continue
        co = company_name(r)
        inv = [m for m in msgs if mailbox.names_employer(co, m) and outcomes.classify(m.get("subject", ""), m.get("body", "")) == "interview"]
        if not inv:
            skipped.append(f"{r['title'].strip()} @ {co}: its invitation email was not found")
            continue
        m = max(inv, key=lambda x: x["ts"])
        if NO_REPLY.search(parseaddr(m.get("from") or "")[1]):
            skipped.append(f"{r['title'].strip()} @ {co}: the invitation came from a no-reply address ({parseaddr(m.get('from'))[1]})")
            continue
        greet = f"Hi {_first_name(m.get('from') or '')}," if _first_name(m.get("from") or "") else "Hi there,"
        if kind == "schedule":
            body, close = APPROVED["schedule"][key]
            text = f"{greet}\n\n{body}\n\n{close}\n{full}\n"
        else:
            role = ROLE_NAMES.get(key) or r["title"].strip()
            text = (f"{greet}\n\nThank you for reaching out about the {role} position. I've decided to withdraw my application, "
                    f"so I don't want to take up a spot on your schedule.\n\nThanks again for considering me.\n\n{first_me}\n")
        try:
            (send or _send)(cfg, m.get("from") or "", m.get("subject") or "", text, m.get("message_id") or "")
        except Exception as e:
            skipped.append(f"{r['title'].strip()} @ {co}: sending failed ({str(e)[:60]})")
            continue
        db.conn.execute("UPDATE jobs SET iv_state=? WHERE key=?", ("replied" if kind == "schedule" else "withdrawn", key))
        sent.append(f"{'Availability' if kind == 'schedule' else 'Withdrawal'}: {r['title'].strip()} @ {co} -> {parseaddr(m.get('from'))[1]}")
    db.conn.commit()
    db.meta_set("approved_sent", APPROVED["id"])
    me = os.environ.get("IMAP_USER", "")
    report = "Sent:\n" + ("\n".join(sent) or "(none)") + "\n\nNot sent (handle these yourself):\n" + ("\n".join(skipped) or "(none)") + "\n"
    try:
        (send or _send)(cfg, me, "Interview replies sent", report, "")
    except Exception:
        pass
    log(f"  approved replies: {len(sent)} sent, {len(skipped)} not sent (report emailed to you)")
    return {"sent": sent, "skipped": skipped}


# ------------------------------------------------------------------------------------- fixing the 2026-12-03 replies
REDO_ID = "approved-redo-2026-12-03"


def business_hours(now: datetime | None = None) -> bool:
    """A weekday between 8:00 AM and 5:30 PM in Denver: emails you approved go out when a person would send them."""
    from zoneinfo import ZoneInfo
    now = now or datetime.now(ZoneInfo("America/Denver"))
    return now.weekday() < 5 and 8 * 60 <= now.hour * 60 + now.minute <= 17 * 60 + 30


def redo_approved(cfg: dict, db, company_name, log=print, search=None, send=None, book_fn=None, now: datetime | None = None) -> dict:
    """(2026-12-03) The approved replies could match the bot's own summary emails as if they were the employer's invitation,
    so some went to your own inbox instead of the employer. This goes through the same list once more:
    - a reply that really reached the employer (your Sent folder has it, to their address) is left alone;
    - otherwise the reply goes to the employer's invitation, now that your own emails can't match;
    - an availability reply whose invitation has a scheduling link books the earliest open time inside your interview hours
      on that page instead of emailing (you approved scheduling these); a page it can't finish is handed to you with the link;
    - an invitation from a no-reply address, or one that can't be found, is handed to you.
    You get one email listing exactly what happened to each. Runs once, on a weekday during business hours."""
    import os
    import time as _t
    from . import mailbox, outcomes
    if not mailbox.configured() or db.meta_get(REDO_ID, ""):
        return {}
    if not business_hours(now):
        return {}
    ensure(db)
    me = os.environ.get("IMAP_USER", "").lower()
    srch = search or mailbox.search
    try:
        sent_box = srch(datetime(2026, 12, 3, 13, 0, tzinfo=__import__("datetime").timezone.utc).timestamp(), "",
                        ("[Gmail]/Sent Mail",), max_n=300)
        inbox = srch(_t.time() - 45 * 86400, outcomes.GMAIL_QUERY, ("INBOX",), max_n=400)
    except Exception as e:
        log(f"  approved replies check: inbox not read ({str(e)[:80]}), tried next run")
        return {}
    inbox = [m for m in inbox if parseaddr(m.get("from") or "")[1].lower() != me]
    s, facts = settings(cfg), cfg.get("facts") or {}
    booked = booked_times(db)
    full = str(facts.get("full_name") or "").strip()
    first_me = full.split()[0] if full else ""
    done: list[str] = []
    plan = [(k, "schedule") for k in APPROVED["schedule"]] + [(k, "withdraw") for k in APPROVED["withdraw"]]
    for key, kind in plan:
        r = db.conn.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        if not r:
            continue
        co, title = company_name(r), r["title"].strip()
        label = f"{'Availability' if kind == 'schedule' else 'Withdrawal'}: {title} @ {co}"
        inv = [m for m in inbox if mailbox.names_employer(co, m)
               and outcomes.classify(m.get("subject", ""), m.get("body", "")) == "interview"]
        m = max(inv, key=lambda x: x["ts"]) if inv else None
        their = parseaddr(m.get("from") or "")[1].lower() if m else ""
        reached = [x for x in sent_box if me not in (x.get("to") or "").lower() and (
            (their and their in (x.get("to") or "").lower())
            or mailbox.names_employer(co, {"subject": x.get("subject"), "from": x.get("to"), "body": x.get("body")}))]
        if reached:
            done.append(f"{label}: already reached them earlier ({parseaddr(reached[0].get('to') or '')[1]}), left alone")
            continue
        db.conn.execute("UPDATE jobs SET iv_state='' WHERE key=?", (key,))
        if not m:
            done.append(f"{label}: NEEDS YOU, the employer's invitation email wasn't found in your inbox")
            continue
        book_url, _ = links(m)
        if kind == "schedule" and book_url:
            try:
                start, why = (book_fn or _book_in_own_browser)(book_url, s, facts, booked, log)
            except Exception as e:
                start, why = None, f"the scheduling page failed ({str(e).splitlines()[0][:80]})"
            if start:
                booked.append(start)
                db.conn.execute("UPDATE jobs SET iv_state='scheduled' WHERE key=?", (key,))
                db.conn.execute("INSERT OR REPLACE INTO interviews (msg_id, job_key, action, starts, at) VALUES (?,?,?,?,?)",
                                (f"redo-{key}"[:60], key, "booked", start.isoformat(timespec="minutes"),
                                 datetime.now().isoformat(timespec="seconds")))
                done.append(f"{label}: BOOKED {start.strftime('%a %b %-d, %-I:%M %p')} MST on their scheduling page ({book_url})")
            else:
                done.append(f"{label}: NEEDS YOU, pick a time on their scheduling page ({why}): {book_url}")
            continue
        if NO_REPLY.search(their):
            extra = f" Their link: {book_url}" if book_url else ""
            done.append(f"{label}: NEEDS YOU, the invitation came from a no-reply address ({their}).{extra}")
            continue
        greet = f"Hi {_first_name(m.get('from') or '')}," if _first_name(m.get("from") or "") else "Hi there,"
        if kind == "schedule":
            body, close = APPROVED["schedule"][key]
            text = f"{greet}\n\n{body}\n\n{close}\n{full}\n"
        else:
            role = ROLE_NAMES.get(key) or title
            text = (f"{greet}\n\nThank you for reaching out about the {role} position. I've decided to withdraw my application, "
                    f"so I don't want to take up a spot on your schedule.\n\nThanks again for considering me.\n\n{first_me}\n")
        try:
            (send or _send)(cfg, m.get("from") or "", m.get("subject") or "", text, m.get("message_id") or "")
        except Exception as e:
            done.append(f"{label}: NEEDS YOU, sending failed ({str(e)[:60]})")
            continue
        db.conn.execute("UPDATE jobs SET iv_state=? WHERE key=?", ("replied" if kind == "schedule" else "withdrawn", key))
        done.append(f"{label}: sent to {their}, as a reply to their email \"{(m.get('subject') or '')[:70]}\"")
    db.conn.commit()
    db.meta_set(REDO_ID, datetime.now().isoformat(timespec="seconds"))
    # only availability that couldn't be scheduled or sent needs you; a withdrawal that couldn't go out doesn't matter
    done = [d for d in done if not (d.startswith("Withdrawal:") and "NEEDS YOU" in d)]
    needs = [d for d in done if "NEEDS YOU" in d]
    rest = [d for d in done if "NEEDS YOU" not in d]
    report = (("COULDN'T SCHEDULE OR SEND (these need you):\n" + "\n".join(needs) + "\n\n" if needs else
               "Everything went through, nothing needs you.\n\n") +
              "Done:\n" + ("\n".join(rest) or "(none)") + "\n\n"
              "Why this email: some of this morning's interview replies went to your own inbox instead of the employer "
              "(the bot mistook its own summary email for their invitation). That's fixed, and this is where each one stands now.\n")
    subject = f"Interview replies: {len(needs)} couldn't be scheduled or sent" if needs else "Interview replies: all done"
    try:
        (send or _send)(cfg, os.environ.get("IMAP_USER", ""), subject, report, new_thread=True)
    except Exception:
        pass
    log(f"  approved replies check: {len(done)} reviewed (report emailed to you)")
    return {"done": done}


# ------------------------------------------------------------------------------------ finding your interview emails
FIND = {   # you asked for these to be found: job key -> Gmail search words for that employer
    "id": "find-2026-12-26",     # (2026-12-26) Instead's interview link and the three remote assessments
    "jobs": {"greenhouse:instead:8034763003": 'from:instead.com OR ("Instead" (interview OR schedule OR availability OR "Executive Assistant"))',
             "greenhouse:instead:8242295003": 'from:instead.com OR ("Instead" (assessment OR "Field Events"))',
             "paylocity:Solaris Health Holdings:jb-s-recruiting-paylocity-com-recruiting-Jobs-Details-4714786": '"Solaris Health" OR from:solarishealth.com',
             "workday:acg:JR18403": '"ACG" (assessment OR "Claim Analyst") OR from:acg.aaa.com'},
}
_TIME = re.compile(r"\b(?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,?\s+[a-z]{3,9}\.?\s+\d{1,2}\b[^.\n]{0,40}?\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?[^.\n]{0,15}"
                   r"|\b\d{1,2}(?::\d{2})?\s*[ap]\.?m\.?\s*(?:[a-z]{2,4}t\b)?", re.I)


def _plain(body: str) -> str:
    t = re.sub(r"(?is)<(script|style).*?</\1>", " ", body or "")
    t = re.sub(r"(?s)<[^>]+>", " ", t).replace("&nbsp;", " ").replace("&amp;", "&")
    return re.sub(r"\s+", " ", t).strip()


_SKIP_LINK = re.compile(r"unsubscribe|optout|opt-out|preferences|privacy|terms|facebook\.com|linkedin\.com/(company|in)|"
                        r"twitter\.com|x\.com/|instagram\.com|youtube\.com|glassdoor|\.(png|jpe?g|gif|svg)(\?|$)|"
                        r"googleusercontent|mailto:|tel:|list-manage|tracking\.|/o/|pixel", re.I)


def action_links(body: str, skip=()) -> list[str]:
    """(2026-12-26) The direct links in an email that lead somewhere to act (assessment, portal, scheduling), at most six."""
    import html as _h
    urls = re.findall(r"https?://[^\s\"'<>)]+", _h.unescape(body or ""))
    out = []
    for u in urls:
        u = u.rstrip(".,;")
        if u in skip or u in out or _SKIP_LINK.search(u) or len(u) > 600:
            continue
        out.append(u)
    rank = re.compile(r"assess|test|hirevue|criteria|testgorilla|codility|questionnaire|survey|schedul|calendly|goodtime|"
                      r"interview|portal|candidate|myworkday|paylocity|greenhouse|lever|ashby", re.I)
    out.sort(key=lambda u: 0 if rank.search(u) else 1)
    return out[:6]


def find_interviews(cfg: dict, db, company_name, log=print, search=None, send=None) -> bool:
    """Once: every email from (and your replies to) the companies in FIND over the last 45 days, inbox and spam, emailed to
    you with the date, sender, subject, any scheduling or meeting link, any time it mentions, and the opening lines."""
    import os
    import time as _t
    from zoneinfo import ZoneInfo
    from . import mailbox
    me = os.environ.get("IMAP_USER", "")
    if not mailbox.configured() or not me or db.meta_get(FIND["id"], ""):
        return False
    srch = search or mailbox.search
    since = _t.time() - 45 * 86400
    found: dict[str, tuple[list, list]] = {}
    try:      # Gmail's own search over all mail (archived included) and spam, one employer at a time
        for key, q in FIND["jobs"].items():
            got = srch(since, q, ("[Gmail]/All Mail", "[Gmail]/Spam"), max_n=60)
            sent = srch(since, q, ("[Gmail]/Sent Mail",), max_n=40)
            found[key] = (got, sent)
    except Exception as e:
        log(f"  finding interview emails: inbox not read ({str(e)[:80]}), tried next run")
        return False
    tz = ZoneInfo("America/Denver")
    when = lambda m: datetime.fromtimestamp(m["ts"], tz).strftime("%a %b %-d, %-I:%M %p") + " MST"
    out = []
    for key in FIND["jobs"]:
        r = db.conn.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()
        co = company_name(r) if r else key.split(":")[1]
        title = r["title"].strip() if r else ""
        got, sent = found.get(key, ([], []))
        seen: set = set()
        theirs = []
        for m in sorted(got, key=lambda m: m["ts"]):
            sig = (m.get("subject"), int(m["ts"]))
            if parseaddr(m.get("from") or "")[1].lower() != me.lower() and sig not in seen:
                seen.add(sig)
                theirs.append(m)
        mine = sorted([m for m in sent if me.lower() not in (m.get("to") or "").lower()], key=lambda m: m["ts"])
        out.append(f"=== {title} @ {co} ===")
        if not theirs:
            out.append("No email from them in the last 45 days (all mail, archived included, or spam).")
        for m in theirs:
            text = _plain(m.get("body") or "")
            book, meet = links(m)
            times = sorted({t.strip() for t in _TIME.findall(text)})[:4]
            out += [f"{when(m)} | from {m.get('from')}" + (" | in SPAM" if "spam" in (m.get("folder") or "").lower() else ""),
                    f"Subject: {m.get('subject')}"]
            if book:
                out.append(f"Scheduling link: {book}")
            if meet:
                out.append(f"Meeting link: {meet}")
            acts = action_links(m.get("body") or "", {book, meet})
            if acts:
                out.append("Links in it: " + "\n  ".join([""] + acts).lstrip("\n"))
            if times:
                out.append("Times mentioned: " + "; ".join(times))
            out += [f"Starts: {text[:400]}", ""]
        for m in mine:
            out.append(f"You replied {when(m)} to {m.get('to')}: {m.get('subject')}")
        out.append("")
    body = ("Every email from these companies in the last 45 days (all mail, archived included, and spam), oldest first, "
            "with your replies, and the direct links in each (interview scheduling, assessments, portals).\n\n" + "\n".join(out))
    try:
        (send or _send)(cfg, me, "Your interview emails, found", body, new_thread=True)
    except Exception as e:
        log(f"  finding interview emails: not emailed ({str(e)[:80]}), tried next run")
        return False
    db.meta_set(FIND["id"], datetime.now().isoformat(timespec="seconds"))
    log("  finding interview emails: emailed to you")
    return True


# ------------------------------------------------------------------------------------------ follow-ups you approved
FOLLOW_UP = {   # (2026-12-08) approved in chat: check in with Onni about the Facilities Supervisor role
    "id": "followup-2026-12-08-onni",
    "query": "from:blo@onni.com",
    "body": ("Hi Brenton,\n\n"
             "I wanted to follow up on the Facilities Supervisor role. I'm still really interested, and I'd love to hear if "
             "there's any update on where things stand.\n\n"
             "Thanks again for your time.\n\n"
             "Best,\nBrian Delgado-Ortega\n"),
}


def send_follow_up(cfg: dict, db, log=print, search=None, send=None, now: datetime | None = None) -> bool:
    """Once, on a weekday during business hours: read the latest email from the contact, and reply to it in the same
    thread with the approved check-in. Held (and you're told why) if their latest email is a rejection, or if they wrote
    after your last reply, since a new message may need a different answer. Either way you get a copy of their latest email."""
    import os
    import time as _t
    from zoneinfo import ZoneInfo
    from . import mailbox, outcomes
    me = os.environ.get("IMAP_USER", "")
    if not mailbox.configured() or not me or db.meta_get(FOLLOW_UP["id"], ""):
        return False
    if not business_hours(now):
        return False
    srch = search or mailbox.search
    since = _t.time() - 120 * 86400
    try:
        theirs = srch(since, FOLLOW_UP["query"], ("[Gmail]/All Mail",), max_n=40)
        mine = srch(since, FOLLOW_UP["query"].replace("from:", "to:"), ("[Gmail]/Sent Mail",), max_n=40)
    except Exception as e:
        log(f"  follow-up: inbox not read ({str(e)[:80]}), tried next run")
        return False
    theirs = [m for m in theirs if parseaddr(m.get("from") or "")[1].lower() != me.lower()]
    if not theirs:
        log("  follow-up: no email from the contact found, held")
        db.meta_set(FOLLOW_UP["id"], "held: none found")
        (send or _send)(cfg, me, "Follow-up not sent", "I couldn't find Brenton's emails, so the Onni follow-up wasn't sent.\n",
                        new_thread=True)
        return False
    last = max(theirs, key=lambda m: m["ts"])
    my_last = max((m["ts"] for m in mine), default=0)
    when = datetime.fromtimestamp(last["ts"], ZoneInfo("America/Denver")).strftime("%a %b %-d, %-I:%M %p") + " MST"
    text = _plain(last.get("body") or "")
    # cut the quoted earlier thread off their reply, so you see what they actually wrote
    text = re.split(r"\bOn (?:mon|tue|wed|thu|fri|sat|sun)[a-z]*,? .{5,80}? wrote:|-{2,} ?Original Message|From: ", text, 1, re.I)[0]
    copy = f"Brenton's latest email ({when}), subject \"{last.get('subject')}\":\n\n{text[:1500]}\n"
    kind = outcomes.classify(last.get("subject", ""), last.get("body", ""))
    if kind == "rejection" or last["ts"] > my_last:
        why = ("it reads like they've moved forward with someone else" if kind == "rejection"
               else "Brenton wrote after your last reply, so his message may need a different answer")
        db.meta_set(FOLLOW_UP["id"], "held")
        (send or _send)(cfg, me, "Onni follow-up held", f"The follow-up wasn't sent: {why}.\n\n{copy}", new_thread=True)
        log(f"  follow-up: held ({why})")
        return False
    (send or _send)(cfg, last.get("from") or "", last.get("subject") or "", FOLLOW_UP["body"], last.get("message_id") or "",
                    sender="Brian Delgado-Ortega")
    db.meta_set(FOLLOW_UP["id"], datetime.now().isoformat(timespec="seconds"))
    (send or _send)(cfg, me, "Sent: Onni follow-up",
                    f"Sent to {last.get('from')} as a reply in the thread:\n\n{FOLLOW_UP['body']}\n---\n{copy}", new_thread=True)
    log("  follow-up: sent to Onni")
    return True


STRIVE = {   # (2026-12-20) approved in chat: answer Strive Pharmacy's interview invitation (Facility Development Coordinator)
    "id": "schedule-2026-12-20-strive",
    "key": "greenhouse:strivepharmacy:5317273007",
    "query": '"Strive" OR from:strivepharmacy.com',
    "body": ("Thank you for reaching out about the Facility Development Coordinator role, and sorry for the slow reply. "
             "I'd love to set up a time to talk.\n\n"
             "I'm available weekdays after 4:15 PM MST, so any day this week or next from 4:15 to 7:00 works for me. "
             "I'm happy to adjust if another time is easier for you.\n\n"
             "Best,\nBrian Delgado-Ortega\n"),
}


def schedule_strive(cfg: dict, db, log=print, search=None, send=None, book_fn=None, now: datetime | None = None) -> str:
    """Once, on a weekday during business hours: find Strive's interview invitation and answer it.
    - a scheduling link in it: book the earliest open time inside your interview hours there (no email goes out);
    - from a person: reply in their thread with the approved text, opening "Hi <first name>," (no greeting line at all
      when their name can't be read from the sender, never "Hi there");
    - no invitation found, a no-reply sender, a booking page it can't finish, or you already replied after their
      invitation: nothing is sent and you're told why, with the link if there is one.
    You get one email saying what happened."""
    import os
    import time as _t
    from . import mailbox, outcomes
    me = os.environ.get("IMAP_USER", "")
    if not mailbox.configured() or not me or db.meta_get(STRIVE["id"], ""):
        return ""
    if not business_hours(now):
        return ""
    ensure(db)
    srch = search or mailbox.search
    since = _t.time() - 60 * 86400
    try:
        theirs = srch(since, STRIVE["query"], ("[Gmail]/All Mail", "[Gmail]/Spam"), max_n=60)
        mine = srch(since, STRIVE["query"].replace('"Strive" OR from:', "to:"), ("[Gmail]/Sent Mail",), max_n=40)
    except Exception as e:
        log(f"  strive: inbox not read ({str(e)[:80]}), tried next run")
        return ""
    theirs = [m for m in theirs if parseaddr(m.get("from") or "")[1].lower() != me.lower()]
    inv = [m for m in theirs if outcomes.classify(m.get("subject", ""), m.get("body", "")) == "interview"
           or links(m)[0] or ASKS_TIMES.search(_plain(m.get("body") or ""))]
    label = "Strive Pharmacy, Facility Development Coordinator"
    key = STRIVE["key"]

    def finish(result: str, subject: str, extra: str = "") -> str:
        db.meta_set(STRIVE["id"], datetime.now().isoformat(timespec="seconds"))
        db.conn.commit()
        try:
            (send or _send)(cfg, me, subject, f"{label}: {result}\n{extra}", new_thread=True)
        except Exception:
            pass
        log(f"  strive: {result[:120]}")
        return result

    if not inv:
        return finish("NEEDS YOU. Their interview invitation wasn't found in your mail, so nothing was sent.",
                      "Strive interview: needs you")
    m = max(inv, key=lambda x: x["ts"])
    their = parseaddr(m.get("from") or "")[1].lower()
    if any(x["ts"] > m["ts"] for x in mine):
        return finish(f"held. You already replied to them after their invitation, so nothing was sent.",
                      "Strive interview: already answered")
    book_url, _ = links(m)
    if book_url:
        s, facts = settings(cfg), cfg.get("facts") or {}
        try:
            start, why = (book_fn or _book_in_own_browser)(book_url, s, facts, booked_times(db), log)
        except Exception as e:
            start, why = None, f"the scheduling page failed ({str(e).splitlines()[0][:80]})"
        if start:
            db.conn.execute("UPDATE jobs SET iv_state='scheduled' WHERE key=?", (key,))
            db.conn.execute("INSERT OR REPLACE INTO interviews (msg_id, job_key, action, starts, at) VALUES (?,?,?,?,?)",
                            (STRIVE["id"], key, "booked", start.isoformat(timespec="minutes"),
                             datetime.now().isoformat(timespec="seconds")))
            return finish(f"BOOKED {start.strftime('%a %b %-d, %-I:%M %p')} MST on their scheduling page.",
                          "Strive interview booked", f"Page: {book_url}\n")
        if NO_REPLY.search(their):
            return finish(f"NEEDS YOU. Pick a time on their scheduling page ({why}): {book_url}",
                          "Strive interview: needs you")
    if NO_REPLY.search(their):
        return finish(f"NEEDS YOU. The invitation came from a no-reply address ({their}), so there's no one to reply to.",
                      "Strive interview: needs you")
    first = _first_name(m.get("from") or "")
    text = (f"Hi {first},\n\n" if first else "") + STRIVE["body"]
    try:
        (send or _send)(cfg, m.get("from") or "", m.get("subject") or "", text, m.get("message_id") or "",
                        sender="Brian Delgado-Ortega")
    except Exception as e:
        return finish(f"NEEDS YOU. Sending failed ({str(e)[:60]}).", "Strive interview: needs you")
    db.conn.execute("UPDATE jobs SET iv_state='replied' WHERE key=?", (key,))
    note = f" (their booking page couldn't be finished, so your availability went by email instead)" if book_url else ""
    return finish(f"sent your availability to {their}, as a reply to \"{(m.get('subject') or '')[:70]}\"{note}.",
                  "Sent: Strive interview reply", f"\nWhat went out:\n\n{text}")


# ------------------------------------------------------------------------------------------ one-off emails you approved
ONE_OFF = {   # (2026-12-03) approved in chat; sent once from your inbox, on a weekday during business hours. {phone} comes from facts.phone in your private config.
    "id": "2026-12-03-audia",
    "to": "baudia@goaudia.com",
    "subject": "Following up from Cornerstone",
    "sender": "Brian Delgado-Ortega",
    "body": (
        "Hi Brian,\n\n"
        "Thank you for coming out to Cornerstone, and for taking a few minutes to talk with me after the presentation. "
        "I'm the USC Industrial and Systems Engineering grad who mentioned I was interested in consulting.\n\n"
        "I really enjoyed the talk. Working with companies that make a positive impact is something I care a lot about, "
        "and I'd love to hear more about what you do and how you got into it.\n\n"
        "You mentioned your assistant could help set up a call, so I'm happy to work around your schedule. I'm usually "
        "free weekdays after 4:15 PM MST, and my cell is {phone}.\n\n"
        "Looking forward to talking.\n\n"
        "Best,\nBrian Delgado-Ortega\n"),
}


def send_one_off(cfg: dict, db, log=print, send=None) -> bool:
    """Send ONE_OFF once, then email you a copy of exactly what went out. Held (and reported) if the phone is missing."""
    import os
    from . import mailbox
    if not mailbox.configured() or db.meta_get("one_off_sent", "") == ONE_OFF["id"]:
        return False
    if not business_hours():
        log("  one-off email: waiting for weekday business hours (8:00 AM to 5:30 PM MST)")
        return False
    phone = str((cfg.get("facts") or {}).get("phone") or "").strip()
    me = os.environ.get("IMAP_USER", "")
    if not phone:
        log("  one-off email: held, facts.phone is missing from your config")
        if me and not db.meta_get("one_off_held_told", ""):
            db.meta_set("one_off_held_told", "1")
            (send or _send)(cfg, me, f"Not sent: {ONE_OFF['subject']}",
                            f"The email to {ONE_OFF['to']} is on hold: your phone number is missing from your config.\n", new_thread=True)
        return False
    text = ONE_OFF["body"].format(phone=phone)
    try:
        (send or _send)(cfg, ONE_OFF["to"], ONE_OFF["subject"], text, new_thread=True, sender=ONE_OFF["sender"])
    except Exception as e:
        log(f"  one-off email: sending failed ({str(e)[:80]}), tried again next run")
        if me and not db.meta_get("one_off_fail_told", ""):
            db.meta_set("one_off_fail_told", "1")
            try:
                (send or _send)(cfg, me, f"Not sent yet: {ONE_OFF['subject']}",
                                f"Sending the email to {ONE_OFF['to']} failed ({str(e)[:120]}). The bot tries again next run.\n",
                                new_thread=True)
            except Exception:
                pass
        return False
    db.meta_set("one_off_sent", ONE_OFF["id"])
    log(f"  one-off email: sent to {ONE_OFF['to']}")
    if me:
        try:
            (send or _send)(cfg, me, f"Sent: {ONE_OFF['subject']}", f"This went to {ONE_OFF['to']}:\n\n{text}", new_thread=True)
        except Exception:
            pass
    return True
