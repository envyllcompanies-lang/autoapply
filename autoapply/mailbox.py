"""Read account-verification and confirmation emails from the applicant inbox over IMAP (a Gmail app password).

Secrets (GitHub Actions):  IMAP_USER, IMAP_PASS   optional: IMAP_HOST (default imap.gmail.com)
The bot only ever looks at the newest messages, and only for: account "verify your email" links / codes and
"we received your application" confirmations. It does not answer an employer's human-verification challenges.
"""
from __future__ import annotations

import email
import html
import imaplib
from email.utils import parseaddr
import os
import re
import time
from email.header import decode_header, make_header
from email.utils import parsedate_to_datetime

LINK_RX = re.compile(r"https?://[^\s\"'<>)\]]+", re.I)
GOOD_LINK = re.compile(r"verif|confirm|activate|validate|registration|token|account|reset|password|passwordreset", re.I)
BAD_LINK = re.compile(r"unsubscribe|privacy|terms|facebook|twitter|linkedin\.com/company|instagram|\.(png|jpg|gif)\b", re.I)
HINT = re.compile(r"verif|confirm|activate|validate|welcome|one.?time|passcode|security code|your code|registration|"
                  r"reset (your )?password|password reset|forgot(ten)? password", re.I)
CODE_RX = re.compile(r"(?<!\d)(\d{4,8})(?!\d)")
CONFIRM_SUBJECT = re.compile(r"thank(s| you) for (applying|your (application|interest))|application (received|submitted|confirmation)|"
                             r"(we(?:'ve|\u2019ve| have)? |successfully )received your (application|resume|r\u00e9sum\u00e9)|your application (to|for|with|at)\b|"
                             r"application (has been )?(received|submitted)|you('ve| have) applied", re.I)
NOT_CONFIRM = re.compile(r"security code|verification code|verify your|password|sign[- ]in|welcome to|job alert|newsletter|recommended", re.I)

_DISABLED = ""          # set to a reason once the login has been refused, so we stop hammering the server


def configured() -> bool:
    return bool(os.environ.get("IMAP_USER") and os.environ.get("IMAP_PASS")) and not _DISABLED


def disabled_reason() -> str:
    return _DISABLED


def preflight(log=print) -> bool:
    """Try the mailbox login once at the start of a run. On a refused login, switch mail features off with a clear message."""
    global _DISABLED
    if not (os.environ.get("IMAP_USER") and os.environ.get("IMAP_PASS")):
        _DISABLED = "IMAP_USER / IMAP_PASS are not set"
        log("MAIL OFF: IMAP_USER / IMAP_PASS are not set. No confirmation reading, no summary emails, no email-verified sign-ups.")
        return False
    last = None
    for attempt in range(3):                       # a timeout or a dropped connection is tried again, a little later
        try:
            imap = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.gmail.com"), timeout=30)
            imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
            imap.logout()
            log(f"mail: logged in to {os.environ['IMAP_USER']} OK")
            return True
        except imaplib.IMAP4.error as e:           # the login itself was refused: retrying will not change that
            _DISABLED = str(e)[:120]
            log(f"MAIL OFF: the inbox login for {os.environ['IMAP_USER']} was refused ({_DISABLED}). Use a Google APP PASSWORD "
                "(myaccount.google.com/apppasswords) as IMAP_PASS, and make sure IMAP is enabled in Gmail settings.")
            return False
        except Exception as e:
            last = e
            time.sleep(5 * (attempt + 1))
    # the mail server could not be reached just now: mail stays on, and each later look at the inbox simply tries again
    log(f"mail: the inbox could not be reached at the start of this run ({str(last)[:80]}); it is tried again when needed")
    return False


def _body(msg) -> str:
    parts = []
    for p in (msg.walk() if msg.is_multipart() else [msg]):
        if p.get_content_type() in ("text/plain", "text/html"):
            try:
                raw = p.get_payload(decode=True) or b""
                parts.append(raw.decode(p.get_content_charset() or "utf-8", "replace"))
            except Exception:
                continue
    return html.unescape("\n".join(parts))


def _plain_lines(body: str) -> list[str]:
    txt = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", " ", body)
    txt = re.sub(r"(?i)<br\s*/?>|</(p|div|tr|td|li|h\d|strong|b|span)>", "\n", txt)
    txt = html.unescape(re.sub(r"<[^>]+>", " ", txt))
    return [ln.strip() for ln in txt.splitlines() if ln.strip()]


CODE_WORD = re.compile(r"\b(code|passcode|pass code|otp|one.?time (pass)?(code|password|pin)|pin|verification|security)\b", re.I)
# a code token: 4-8 digits, or 5-10 letters/digits that mix both (e.g. 'X7K2QF'); 'ABC-123' style is joined
ALNUM_RX = re.compile(r"(?<![A-Za-z0-9])([A-Z0-9]{2,5}[- ]?[A-Z0-9]{2,5})(?![A-Za-z0-9])")
NOT_CODE = re.compile(r"^(19|20)\d\d$")          # a year
JOB_MAIL = re.compile(r"application|apply|applying|career|job|candida|hiring|recruit|talent", re.I)
# a line that introduces the code ('Copy and paste this code…', 'Your code is:')
PASTE_LINE = re.compile(r"\b(paste|enter|use|type) (this|the following) (security |verification |one.?time )?code\b"
                        r"|security code field"
                        r"|\byour (security |verification |one.?time )?code is\b", re.I)


def _token(s: str) -> str | None:
    sp = re.search(r"(?<![\d-])(\d{3,4})[ -](\d{3,4})(?![\d-])", s)      # '731 204' / '731-204'
    if sp and not CODE_RX.search(s[:sp.start()]):
        return sp.group(1) + sp.group(2)
    for m in CODE_RX.finditer(s):
        if not NOT_CODE.match(m.group(1)):
            return m.group(1)
    for m in ALNUM_RX.finditer(s):
        t = re.sub(r"[- ]", "", m.group(1))
        if 5 <= len(t) <= 10 and re.search(r"\d", t) and re.search(r"[A-Z]", t):
            return t
    return None


def _looks_like_code(s: str) -> bool:
    """4-12 letters or digits that read as a code, not a word: with a digit, or small letters mixed with a capital after
    the first ('XkAbQwRt'). A word in capitals ('VERIFY', a button) is not taken: the rules after this one still look."""
    if not re.fullmatch(r"[A-Za-z0-9]{4,12}", s):
        return False
    return bool(re.search(r"\d", s)) or (any(c.isupper() for c in s[1:]) and any(c.islower() for c in s))


def find_code(subj: str, body: str) -> str | None:
    """The one-time code in a verification email, or None. Looks next to the word 'code' (same line or the line after)
    first, so a zip code, year or order number elsewhere in the email is not picked up."""
    lines = _plain_lines(body)
    # 'Copy and paste this code into the security code field…' (Greenhouse): the code follows on the same line after ':' or
    # on the next line, and may be letters only ('XkAbQwRt'), which the rules below never read (about one code in four).
    for i, ln in enumerate(lines[:80]):
        if PASTE_LINE.search(ln):
            after_colon = ln.rsplit(":", 1)[1] if ":" in ln else ""
            next_line = lines[i + 1] if i + 1 < len(lines) else ""
            for cand in (after_colon, next_line):
                # the first word, when a sentence or a full stop follows it ('XkAbQwRt After you enter…'); '4829-13' is left to the rules below
                tok = re.match(r"\s*([A-Za-z0-9]{4,12})(?=\s*$|\s+[A-Za-z(]|[.,;!)])", cand)
                if tok and _looks_like_code(tok.group(1)):
                    return tok.group(1)
    if CODE_WORD.search(subj):
        hit = re.search(r"(?:code|passcode|pin)\s*(?:is)?\s*[:\-]?\s*([A-Z0-9][A-Z0-9 -]{3,11})", subj, re.I)
        if hit and (t := _token(hit.group(1).upper())):
            return t
    for i, ln in enumerate(lines[:80]):
        if CODE_WORD.search(ln):
            for cand in (ln[CODE_WORD.search(ln).end():], lines[i + 1] if i + 1 < len(lines) else ""):
                t = _token(cand.strip())
                if t:
                    return t
    mixed = re.compile(r"(?=[A-Za-z0-9]*\d)(?=[A-Za-z0-9]*[A-Za-z])[A-Za-z0-9]{6,10}")     # a mixed-case code such as 'Xk3A9bQ2'
    for i, ln in enumerate(lines[:80]):
        if CODE_WORD.search(ln):
            hit = re.search(r":\s*(" + mixed.pattern + r")\s*$", ln)
            nxt = lines[i + 1].strip() if i + 1 < len(lines) else ""
            if hit:
                return hit.group(1)
            if mixed.fullmatch(nxt):
                return nxt
    for ln in lines[:40]:                             # the code alone on its own line, as most templates show it
        if re.fullmatch(r"\d{4,8}|[A-Z0-9]{5,10}", ln) and _token(ln):
            return _token(ln)
    return None


def parse_message(raw: bytes) -> dict:
    """{'subject','from','to','ts','link','code','hint','body'} for one raw email (link/code may be None)."""
    msg = email.message_from_bytes(raw)
    try:
        subj = str(make_header(decode_header(msg.get("Subject", ""))))
    except Exception:
        subj = msg.get("Subject", "") or ""
    body = _body(msg)
    try:
        ts = parsedate_to_datetime(msg.get("Date")).timestamp()
    except Exception:
        ts = time.time()
    link = None
    links = [u.rstrip(".,;") for u in LINK_RX.findall(body) if not BAD_LINK.search(u)]
    for u in links:
        if GOOD_LINK.search(u):
            link = u
            break
    if not link and links and HINT.search(subj):
        link = links[0]
    code = find_code(subj, body)
    return {"subject": subj, "from": msg.get("From", ""), "to": msg.get("To", ""), "ts": ts, "link": link, "code": code,
            "hint": bool(HINT.search(subj)) or bool(link) or bool(code), "body": body[:6000],
            "message_id": (msg.get("Message-ID") or "").strip(), "in_reply_to": (msg.get("In-Reply-To") or "").strip(),
            "references": (msg.get("References") or "").strip(), "auto": bool(msg.get("Auto-Submitted", "no").lower() != "no"
                                                                                 or msg.get("X-Autoreply") or msg.get("X-Autorespond"))}


_SEEN: dict = {}      # (folder, uidvalidity, uid) -> parsed email: a poll every few seconds downloads only the new ones


def _recent(since_ts: float, n: int = 25, folders=("INBOX",)):
    """Yield parsed messages (newest first) that arrived shortly before since_ts or later. Each email is downloaded once a
    run: waiting for a code polls every few seconds, and used to fetch the same two dozen full emails each time."""
    user, pw = os.environ["IMAP_USER"], os.environ["IMAP_PASS"]
    host = os.environ.get("IMAP_HOST", "imap.gmail.com")
    global _DISABLED
    imap = imaplib.IMAP4_SSL(host, timeout=30)
    try:
        try:
            imap.login(user, pw)
        except imaplib.IMAP4.error as e:
            _DISABLED = str(e)[:120]
            raise
        for folder in folders:
            try:
                typ, _ = imap.select(f'"{folder}"' if " " in folder or "[" in folder else folder, readonly=True)
                if typ != "OK":
                    continue
                validity = (imap.response("UIDVALIDITY")[1] or [None])[0]
                _, data = imap.uid("search", None, "ALL")
                uids = data[0].split()[-n:]
            except Exception:
                continue
            for u in reversed(uids):
                info = _SEEN.get((folder, validity, u))
                if info is None:
                    try:
                        _, d = imap.uid("fetch", u, "(RFC822)")
                        info = parse_message(next(part[1] for part in d if isinstance(part, tuple)))
                    except Exception:
                        continue
                    if len(_SEEN) >= 400:
                        _SEEN.clear()
                    _SEEN[(folder, validity, u)] = info
                if info["ts"] < since_ts - 120:
                    continue
                yield dict(info, folder=folder)
    finally:
        try:
            imap.logout()
        except Exception:
            pass


def search(since_ts: float, gmail_query: str = "", folders=("INBOX",), max_n: int = 400, include_own: bool = False) -> list[dict]:
    """Parsed emails (newest first, at most max_n per folder) that arrived after since_ts. On Gmail, gmail_query (Gmail's
    own search words, e.g. 'interview OR unfortunately') narrows the list on the server first, so a month of mail costs a
    few dozen downloads instead of thousands; elsewhere every email since that day is read.
    Emails from your own address (the bot's summaries and lists, anything you sent yourself) are left out of every folder
    except Sent, so they are never taken for an employer's email; include_own=True keeps them (your 'interviews' request)."""
    user, pw = os.environ["IMAP_USER"], os.environ["IMAP_PASS"]
    imap = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.gmail.com"), timeout=30)
    out: list[dict] = []
    try:
        imap.login(user, pw)
        gmail = b"X-GM-EXT-1" in b" ".join(x if isinstance(x, bytes) else str(x).encode() for x in (imap.capabilities or ()))
        day = time.strftime("%d-%b-%Y", time.gmtime(max(since_ts - 86400, 0)))
        for folder in folders:
            try:
                typ, _ = imap.select(f'"{folder}"' if " " in folder or "[" in folder else folder, readonly=True)
            except Exception:
                continue
            if typ != "OK":
                continue                      # no such folder (a Spam folder under another name): nothing to read there
            if gmail and gmail_query:
                q = f"after:{int(since_ts) - 3600} ({gmail_query})"
                typ, data = imap.uid("search", None, "X-GM-RAW", '"' + q.replace('"', '\\"') + '"')
            else:
                typ, data = imap.uid("search", None, "SINCE", day)
            if typ != "OK":                   # a refused search is not an empty inbox: the caller tries again later
                raise RuntimeError(f"the inbox search was refused in {folder}: {str(data)[:80]}")
            uids = (data[0] or b"").split()[-max_n:]
            for u in reversed(uids):
                try:
                    _, d = imap.uid("fetch", u, "(BODY.PEEK[])")
                    info = parse_message(next(part[1] for part in d if isinstance(part, tuple)))
                except Exception:
                    continue
                own = parseaddr(info.get("from") or "")[1].lower() == user.lower()
                if own and not include_own and "sent" not in folder.lower():
                    continue
                if info["ts"] >= since_ts - 60:
                    out.append(dict(info, folder=folder))
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return out


def recent_subjects(since_ts: float, n: int = 150, folders=("INBOX", "[Gmail]/Spam")) -> list[str]:
    """Subjects of the newest n emails in each folder that arrived after since_ts. Reads headers only."""
    out = []
    imap = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.gmail.com"), timeout=30)
    try:
        imap.login(os.environ["IMAP_USER"], os.environ["IMAP_PASS"])
        for folder in folders:
            typ, _ = imap.select(f'"{folder}"' if " " in folder or "[" in folder else folder, readonly=True)
            if typ != "OK":
                continue
            ids = imap.search(None, "ALL")[1][0].split()[-n:]
            if not ids:
                continue
            _, data = imap.fetch(b",".join(ids), "(BODY.PEEK[HEADER.FIELDS (SUBJECT DATE)])")
            for part in data:
                if not isinstance(part, tuple):
                    continue
                msg = email.message_from_bytes(part[1])
                try:
                    if parsedate_to_datetime(msg.get("Date")).timestamp() < since_ts:
                        continue
                except Exception:
                    pass
                try:
                    out.append(str(make_header(decode_header(msg.get("Subject", "")))))
                except Exception:
                    out.append(msg.get("Subject", "") or "")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return out


def _mentions(hint: str, info: dict) -> bool:
    """The email names the site it is expected from (in its sender, subject or link). A short name ('ms', 'wf') has to
    stand on its own, so it is not found inside ordinary words."""
    if not hint:
        return True
    text = (info["from"] + " " + info["subject"] + " " + (info["link"] or "") + " " + str(info.get("body") or "")[:4000]).lower()
    if len(hint) >= 4:
        return hint in text
    return bool(re.search(r"(?<![a-z0-9])" + re.escape(hint) + r"(?![a-z0-9])", text))


def _is_reset(info: dict) -> bool:
    return bool(re.search(r"reset|forgot", info["subject"], re.I) or re.search(r"reset", info["link"] or "", re.I))


def _other_employer(site_host: str, info: dict) -> bool:
    """A Workday email whose link belongs to a different employer's Workday site than the one being used right now."""
    site = (site_host or "").split(":")[0].lower()
    if not site.endswith("myworkdayjobs.com") or not info.get("link"):
        return False
    try:
        from urllib.parse import urlparse
        lh = (urlparse(info["link"]).hostname or "").lower()
    except Exception:
        return False
    return lh.endswith("myworkdayjobs.com") and lh != site


def _link_host(url: str) -> str:
    try:
        from urllib.parse import urlparse
        return (urlparse(url or "").hostname or "").lower()
    except Exception:
        return ""


def _site_link(info: dict, site: str, kind: str) -> str | None:
    """The link in this email that leads to the given site: the one that reads like a password reset (kind 'reset') or an
    account activation (kind 'verify') when there is one, else the first link to that site."""
    want = re.compile(r"reset|password", re.I) if kind == "reset" else re.compile(r"activat|verif|confirm", re.I)
    links = ([info["link"]] if info.get("link") else []) + \
        [u.rstrip(".,;") for u in LINK_RX.findall(str(info.get("body") or "")) if not BAD_LINK.search(u)]
    on_site = [u for u in links if _link_host(u) == site]
    return next((u for u in on_site if want.search(u)), on_site[0] if on_site else None)


def site_mail(site_host: str, kind: str, max_age_s: float = 86400, limit: int = 3) -> list[dict]:
    """Account emails this very site sent earlier that are still in the inbox, newest first: its password-reset emails
    (kind 'reset') or its verify-your-account emails (kind 'verify'). An email is the site's when a link in it leads to
    the site itself. Such an email is as good as a new one: a career site's email sometimes arrives minutes after the bot
    stopped waiting for it, and a verification email from an earlier run may never have been opened. Using it beats asking
    for another (which only fills the inbox). Each returned email carries 'link' (the link to use) and 'ts' (when it came).
    Only emails whose subject says password / reset / verify / activate are looked at."""
    site = (site_host or "").split(":")[0].lower()
    user, pw = os.environ.get("IMAP_USER"), os.environ.get("IMAP_PASS")
    if not site or not user or not pw or not configured():
        return []
    words = ("password", "reset") if kind == "reset" else ("verify", "activate")
    since = time.strftime("%d-%b-%Y", time.gmtime(time.time() - max_age_s - 86400))      # IMAP's SINCE counts in whole days
    out: list[dict] = []
    try:
        imap = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.gmail.com"), timeout=30)
        imap.login(user, pw)
    except Exception:
        return []
    try:
        for folder in ("INBOX", "[Gmail]/Spam"):
            try:
                typ, _ = imap.select(f'"{folder}"' if " " in folder or "[" in folder else folder, readonly=True)
                if typ != "OK":
                    continue
                validity = (imap.response("UIDVALIDITY")[1] or [None])[0]
                _, data = imap.uid("search", None, "SINCE", since, "OR", "SUBJECT", f'"{words[0]}"', "SUBJECT", f'"{words[1]}"')
                uids = (data[0] or b"").split()[-30:]
            except Exception:
                continue
            for u in reversed(uids):
                info = _SEEN.get((folder, validity, u))
                if info is None:
                    try:
                        _, d = imap.uid("fetch", u, "(RFC822)")
                        info = parse_message(next(part[1] for part in d if isinstance(part, tuple)))
                    except Exception:
                        continue
                    if len(_SEEN) >= 400:
                        _SEEN.clear()
                    _SEEN[(folder, validity, u)] = info
                if info["ts"] < time.time() - max_age_s or (kind == "reset") != _is_reset(info):
                    continue
                link = _site_link(info, site, kind)
                if link:
                    out.append({"link": link, "ts": info["ts"], "subject": info["subject"], "folder": folder})
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return sorted(out, key=lambda m: -m["ts"])[:limit]


_CODE_ASKED: set = set()          # employers (squashed names) whose emailed code this run has waited for


def wait_for_verification(since_ts: float, host_hint: str = "", timeout: int = 150, log=print, require_code: bool = False,
                          kind: str = "", site_host: str = "") -> dict | None:
    """Poll the inbox until the email this site just sent arrives: {'link', 'code'} or None.
    require_code: only messages with a one-time code in them.
    kind: 'verify' never returns a password-reset email, 'reset' only returns one (both can sit in the inbox together).
    site_host: the site being used; another employer's Workday email is never taken for this one's.
    An email that does not name the site at all is only accepted when it has just arrived."""
    deadline = time.time() + timeout
    names = [re.sub(r"[^a-z0-9]", "", x.lower()) for x in (host_hint or "").split("|") if x.strip()]    # company names this application could be called
    hint = (host_hint or "").split("|")[0].lower()
    # An email that does not name the site is only this site's if it arrived because of what was just done here: after
    # since_ts when that is moments ago, else during this wait. (On 2026-10-02 another employer's verification email,
    # ninety seconds old, was taken for this one's and the bot ended up on the other employer's application.)
    start = time.time()
    fresh = since_ts - 5 if since_ts > start - 600 else start - 20
    why = {}                                  # subject -> why it was passed over (logged if nothing is accepted)
    # codes sent after this Submit by an employer named differently ('GLG' for the board 'gersonlehrmangroup') that no
    # earlier application in this run waited for: one of them is used only when no email names this employer by the end
    alias = {}
    if require_code:
        _CODE_ASKED.update(n for n in names if n)

    def passed_over(info, reason):
        if JOB_MAIL.search(info["subject"]):          # the logs are public: only job-site emails are named in them
            why.setdefault(info["subject"][:60], reason)
    alias_at = [0.0]
    while time.time() < deadline and not _DISABLED:
        if alias and time.time() - alias_at[0] > 30:
            break                     # an email naming this employer had half a minute to turn up: use the one that came
        try:
            for info in _recent(since_ts, 12, ("INBOX", "[Gmail]/Spam")):
                if not info["hint"]:
                    continue
                if require_code and not info.get("code"):
                    if CODE_WORD.search(info["subject"]):          # worth reporting only for an email about a code
                        passed_over(info, "no code read from it")
                    continue
                if require_code and names:
                    said = re.search(r"application (?:to|for|at|with)\s+(.+?)\s*$", info["subject"], re.I)
                    if said:
                        other = re.sub(r"[^a-z0-9]", "", said.group(1).lower())
                        if other and not any(n and (n in other or other in n) for n in names):
                            # the email may call the employer something else ('GLG' for the board 'gersonlehrmangroup'). A
                            # code sent after this Submit is still this one's, unless it names an employer whose code the
                            # bot waited for earlier (a late code from that application).
                            earlier = any(n and (n in other or other in n) for n in _CODE_ASKED - set(names))
                            if not earlier and info["ts"] >= since_ts and info.get("code"):
                                if not alias:
                                    alias_at[0] = time.time()
                                alias.setdefault(other, info)     # kept aside: used only if no email names this employer
                            passed_over(info, "other company")
                            continue          # this code was sent for a different company's application: never typed into this one
                if require_code and info["ts"] < since_ts - 5:
                    passed_over(info, "arrived before the request")
                    continue                  # a code mailed before this request is an older application's, never this one's
                if kind == "reset" and not (_is_reset(info) or re.search(r"password", info["subject"], re.I)):
                    continue
                if kind == "verify" and _is_reset(info):
                    continue
                if _other_employer(site_host, info):
                    continue
                if hint and not _mentions(hint, info):
                    # sender/link do not mention the site: still accept a clear message of the wanted kind, if it is new
                    clear = r"reset|password" if kind == "reset" else (r"verif|confirm|activate|security code|code" if require_code else r"verif|confirm|activate")
                    if info["ts"] < fresh or not re.search(clear, info["subject"], re.I):
                        if require_code:
                            passed_over(info, "does not name the site and " + ("arrived before the request" if info["ts"] < fresh else "is not about a code"))
                        continue
                log(f"      mail: found '{info['subject'][:60]}'")
                return {"link": info["link"], "code": info["code"]}
        except Exception as e:
            log(f"      mail: {str(e)[:80]}")
        time.sleep(6)
    if len(alias) == 1:
        info = next(iter(alias.values()))
        log(f"      mail: using '{info['subject'][:60]}': it names the employer differently, came after this Submit, and no "
            "other application in this run waits for a code from it")
        return {"link": info["link"], "code": info["code"]}
    if why:
        log("      mail: passed over: " + "; ".join(f"'{k}' ({v})" for k, v in list(why.items())[:4]))
    return None


# words a company slug or name carries that say nothing about which employer it is
_CO_STOP = {"inc", "llc", "ltd", "corp", "co", "the", "and", "group", "usa", "us", "company", "careers", "jobs", "team", "holdings"}
# 'Thank you for applying to OKX', 'your interest in The New York Times', 'Thank You from Patterson Companies'
_NAMED_CO = re.compile(r"(?i:apply(?:ing)?|application|interest|applied)\s+(?i:to|at|with|in)\s+(?i:the\s+)?([A-Z0-9][^!.,:;()\n]{1,60})|"
                       r"\b(?i:thank you from)\s+([A-Z0-9][^!.,:;()\n]{1,60})|^\s*([A-Z][\w&.'’ -]{1,40}?)\s+[-–|:]\s+(?i:thank)", re.M)
_MAIL_SUFFIX = r"(careers?|jobs|hr|talent|recruit(ing|ment)?|hiring|inc|corp|group|us|usa|hq|team)?"
_ROLE_WORDS = re.compile(r"\b(position|role|job|opening|opportunit|team|program|our|your|this|the following)\b", re.I)


def names_employer(name: str, m: dict) -> bool:
    """True when this email is from / about this employer. The name must stand as whole words in the subject or the
    sender (or, for a longer name, in the body), and a subject that names another employer ('Thank you for applying to
    OKX') never counts. A loose 'the name appears somewhere' match took 'mesa' from 'message', 'equip' from 'equipment' and
    a New York Times email for two other employers' jobs (Oct 20-25)."""
    words = [w for w in re.split(r"[^a-z0-9]+", (name or "").lower()) if w and w not in _CO_STOP]
    flat_key = "".join(words)
    if len(flat_key) < 3:
        return False
    subj, frm, body = m.get("subject") or "", m.get("from") or "", (m.get("body") or "")[:1500]

    def in_words(text: str) -> bool:
        t = text.lower()
        if re.search(r"(?<![a-z0-9])" + r"[^a-z0-9]*".join(map(re.escape, words)) + r"(?![a-z0-9])", t):
            return True                     # 'gerson lehrman', 'gersonlehrman', 'Gerson-Lehrman'
        return len(flat_key) >= 6 and re.search(r"(?<![a-z0-9])" + re.escape(flat_key) + r"(?![a-z0-9])", re.sub(r"[^a-z0-9 @.]", "", t)) is not None

    for g in _NAMED_CO.finditer(subj):
        other = next(x for x in g.groups() if x)
        if not _ROLE_WORDS.search(other) and not in_words(other):
            return False                    # the subject names an employer, and it is another one
    if in_words(subj) or in_words(frm):
        return True
    dom = re.search(r"@([\w.-]+)", frm.lower())
    if dom and len(flat_key) >= 4 and any(re.fullmatch(_MAIL_SUFFIX + re.escape(flat_key) + _MAIL_SUFFIX, re.sub(r"[^a-z0-9]", "", lab))
                                          for lab in dom.group(1).split(".")[:-1]):
        return True                         # careers@acme.com / jobs.acme.com / acmecareers.com for Acme
    if dom and not SHARED_SENDER.search(dom.group(1)):
        return False                        # (2026-12-26) mail from another company's own domain (vailhealth.org) is that
                                            # company's, even when this employer's name is a word in the text ('instead')
    return (len(words) >= 2 or len(flat_key) >= 6) and in_words(body)


# senders many employers share (application systems, job sites, free mail): only these let the body name the employer
SHARED_SENDER = re.compile(r"(^|\.)(greenhouse(-mail)?\.io|lever\.co|ashbyhq\.com|myworkday(jobs)?\.com|workday\.com|"
                           r"smartrecruiters\.com|icims\.com|workable(mail)?\.com|bamboohr\.com|breezy\.hr|recruitee\.com|"
                           r"jazzhr\.com|applytojob\.com|jobvite\.com|paylocity\.com|ultipro\.com|ukg\.com|taleo\.net|"
                           r"successfactors\.(com|eu)|adp\.com|dayforcehcm\.com|indeed(email)?\.com|ziprecruiter\.com|"
                           r"glassdoor\.com|wellfound\.com|dover\.com|rippling(-mail)?\.com|gem\.com|teamtailor\.com|"
                           r"pinpointhq\.com|freshteam\.com|hireology\.com|phenompeople\.com|oraclecloud\.com|careerplug\.com|"
                           r"paradox\.ai|hirevue\.com|calendly\.com|goodtime\.io|gmail\.com|googlemail\.com|outlook\.com|"
                           r"hotmail\.com|yahoo\.com|icloud\.com|corvee\.com|sendgrid\.net|mailgun\.org|amazonses\.com|"
                           r"workablemail\.com|hire\.lever\.co|predictiveindex\.com|criteriacorp\.com|testgorilla\.com)$", re.I)


def find_confirmation(company_hint: str, since_ts: float, timeout: int = 90, log=print) -> str | None:
    """Subject of an 'we received your application' email from this employer that arrived after since_ts, else None."""
    deadline = time.time() + timeout
    while not _DISABLED:
        try:
            for info in _recent(since_ts, 20, ("INBOX",)):
                if info["ts"] < since_ts - 30:
                    continue
                subj, text = info["subject"], info["subject"] + " " + info["from"] + " " + info["body"][:1500]
                if NOT_CONFIRM.search(subj) or not (CONFIRM_SUBJECT.search(subj) or CONFIRM_SUBJECT.search(info["body"][:600])):
                    continue
                if names_employer(company_hint, info):
                    return subj
        except Exception as e:
            log(f"      mail: {str(e)[:80]}")
        if time.time() >= deadline:
            return None
        time.sleep(10)
    return None


def scan_confirmations(companies: dict, since_ts: float, n: int = 60) -> dict:
    """{key: subject} for each company (key -> display name) that has sent an 'application received' email since since_ts."""
    found = {}
    try:
        msgs = [m for m in _recent(since_ts, n, ("INBOX",)) if not NOT_CONFIRM.search(m["subject"])
                and (CONFIRM_SUBJECT.search(m["subject"]) or CONFIRM_SUBJECT.search(m["body"][:600]))]
    except Exception:
        return found
    for key, name in companies.items():
        for m in msgs:
            if names_employer(name, m):
                found[key] = m["subject"]
                break
    return found


def scan_confirmations_after(companies: dict, n: int = 120, raise_errors: bool = False) -> dict:
    """Like scan_confirmations, but each company has its own start time: companies = {key: (display name, since_ts)}.
    Used for the jobs handed to you to apply by hand: an 'application received' email from that employer that arrived
    after the job was handed over means you applied. Returns {key: subject}."""
    if not companies:
        return {}
    since = min(t for _n, t in companies.values())
    found = {}
    try:
        msgs = [m for m in _recent(since, n, ("INBOX",)) if not NOT_CONFIRM.search(m["subject"])
                and (CONFIRM_SUBJECT.search(m["subject"]) or CONFIRM_SUBJECT.search(m["body"][:600]))]
    except Exception:
        if raise_errors:
            raise
        return found
    if raise_errors and not msgs:
        raise RuntimeError("no confirmation emails could be read")    # an unreadable inbox looks like an empty one
    for key, (name, t0) in companies.items():
        for m in msgs:
            if m["ts"] < t0:
                continue
            if names_employer(name, m):
                found[key] = m["subject"]
                break
    return found


FOLLOWUP_SUBJECT = re.compile(r"incomplete application|complete your application|finish your application|additional information|"
                              r"action (required|needed)|assessment|questionnaire|more information (is )?(needed|required)", re.I)


def scan_followups(companies: dict, since_ts: float, n: int = 80) -> dict:
    """{key: subject} for each company (key -> display name) that has emailed asking for something more since since_ts:
    'incomplete application', 'please complete the assessment', 'additional information needed'. These are applications
    the site accepted but the employer does not treat as finished, so you are told about them."""
    found = {}
    try:
        msgs = [m for m in _recent(since_ts, n, ("INBOX",)) if FOLLOWUP_SUBJECT.search(m["subject"])
                and not re.search(r"verify your|security code|verification code|password|job alert|newsletter", m["subject"], re.I)]
    except Exception:
        return found
    for key, name in companies.items():
        for m in msgs:
            if names_employer(name, {"subject": m["subject"], "from": m["from"]}):
                found[key] = m["subject"]
                break
    return found


# (2026-12-26) one pass, asked for in chat: mark your job-search email as read. Only the inbox, only unread mail from the
# last 120 days, and only: the bot's own emails to you, mail from application systems and job sites, and job mail
# (applying, interviews, assessments, decisions, sign-in codes) from an employer you applied to. Everything else is untouched.
JOB_SENDERS = re.compile(r"@([\w-]+\.)*(greenhouse(-mail)?\.io|greenhouse\.io|lever\.co|hire\.lever\.co|ashbyhq\.com|"
                         r"myworkday(jobs)?\.com|workday\.com|smartrecruiters\.com|icims\.com|workablemail\.com|workable\.com|"
                         r"bamboohr\.com|breezy\.hr|recruitee\.com|jazzhr\.com|applytojob\.com|jobvite\.com|paylocity\.com|"
                         r"ultipro\.com|ukg\.com|taleo\.net|successfactors\.(com|eu)|adp\.com|dayforcehcm\.com|indeed\.com|"
                         r"indeedemail\.com|ziprecruiter\.com|glassdoor\.com|wellfound\.com|dover\.com|rippling\.com|"
                         r"rippling-mail\.com|gem\.com|teamtailor\.com|pinpointhq\.com|freshteam\.com|hireology\.com|"
                         r"phenompeople\.com|oraclecloud\.com|myworkdaysite\.com|hirebridge\.com|careerplug\.com|"
                         r"jobs\.workable\.com|personio\.de|join\.com|otta\.com|welcometothejungle\.com|builtin\.com|"
                         r"themuse\.com|linkedin\.com|freelancer\.com|upwork\.com|contra\.com)>?$", re.I)
JOB_SUBJECT = re.compile(r"appl(y|ied|ying|ication)|interview|assessment|candida(te|cy)|your (submission|resume|profile)|"
                         r"position|role\b|opportunit|next steps|unfortunately|update on|thank you for your interest|"
                         r"verif(y|ication)|security code|one.time|confirm your (email|account)|offer", re.I)


def mark_job_mail_read(company_names: list[str], log=print, days: int = 120) -> int:
    user, pw = os.environ["IMAP_USER"], os.environ["IMAP_PASS"]
    imap = imaplib.IMAP4_SSL(os.environ.get("IMAP_HOST", "imap.gmail.com"), timeout=60)
    done = 0
    try:
        imap.login(user, pw)
        typ, _ = imap.select("INBOX")                      # not read-only: this pass sets the read flag
        if typ != "OK":
            return 0
        day = time.strftime("%d-%b-%Y", time.gmtime(time.time() - days * 86400))
        typ, data = imap.uid("search", None, "UNSEEN", "SINCE", day)
        uids = (data[0] or b"").split() if typ == "OK" else []
        names = sorted({n for n in company_names if n and len(n) >= 3})
        hits = []
        for i in range(0, len(uids), 200):
            chunk = b",".join(uids[i:i + 200])
            _, d = imap.uid("fetch", chunk, "(UID BODY.PEEK[HEADER.FIELDS (FROM SUBJECT)])")
            for part in d:
                if not isinstance(part, tuple):
                    continue
                m = re.search(rb"UID (\d+)", part[0])
                if not m:
                    continue
                msg = email.message_from_bytes(part[1])
                frm = str(make_header(decode_header(msg.get("From", ""))))
                subj = str(make_header(decode_header(msg.get("Subject", ""))))
                addr = parseaddr(frm)[1].lower()
                info = {"from": frm, "subject": subj, "body": ""}
                if (addr == user.lower() or JOB_SENDERS.search(addr)
                        or (JOB_SUBJECT.search(subj) and any(names_employer(n, info) for n in names))):
                    hits.append(m.group(1))
        for i in range(0, len(hits), 300):
            imap.uid("store", b",".join(hits[i:i + 300]), "+FLAGS", "(\\Seen)")
        done = len(hits)
        log(f"  marked {done} of {len(uids)} unread inbox emails as read (job search only)")
    finally:
        try:
            imap.logout()
        except Exception:
            pass
    return done
