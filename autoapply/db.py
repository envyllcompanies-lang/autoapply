"""SQLite log of every job seen and what happened to it. Guarantees we never apply twice."""
from __future__ import annotations

import sqlite3
from datetime import datetime, date, timedelta

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    key TEXT PRIMARY KEY,
    source TEXT, company TEXT, title TEXT, location TEXT,
    url TEXT, apply_url TEXT,
    first_seen TEXT,
    status TEXT,          -- filtered | low_score | queued | applied | dry_run | blocked | skipped | failed | unconfirmed
    score INTEGER,
    reason TEXT,
    resume_path TEXT, cover_path TEXT, screenshot TEXT,
    attempts INTEGER DEFAULT 0,
    updated TEXT
);
"""

# Statuses that end a job's life in the queue. 'unconfirmed' = Submit was clicked and no confirmation was seen: it is never
# submitted again; later runs only look in the inbox for the employer's confirmation email.
FINAL = ("applied", "filtered", "low_score", "blocked", "skipped", "unconfirmed")


class DB:
    def __init__(self, path: str):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(SCHEMA)
        self.conn.execute("CREATE TABLE IF NOT EXISTS meta (k TEXT PRIMARY KEY, v TEXT)")
        for col, kind in (("fit", "INTEGER"),          # match % of your résumé against the posting (prescreen.py)
                          ("stage", "TEXT"),           # how far the last attempt got: 'account', 'My Information', 'Review' ...
                          ("submitted_at", "TEXT"),    # when Submit was clicked; set BEFORE the click, never cleared by a retry rule
                          ("followup", "TEXT"),        # an email from the employer asking for something more
                          ("posted", "TEXT"),          # when the posting went up, where the source says so (newer ones are checked first)
                          ("pay", "TEXT"),
                          ("iv_state", "TEXT")):       # an interview invitation: '' open, replied / scheduled / withdrawn            # the pay the posting names ('$70,000 - $85,000 a year'), kept for your interview list         # when the posting went up, where the source says so (newer ones are checked first)
            try:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {kind}")
            except sqlite3.OperationalError:
                pass
        # a submit that showed no confirmation may still have gone through: never retry it automatically
        self.conn.execute("UPDATE jobs SET status='unconfirmed' WHERE status='failed' AND reason LIKE 'no confirmation after submit%'")
        self.conn.commit()

    def requeue_if_new_version(self, version: str) -> int:
        """Jobs skipped/blocked only because of a bug that a newer version fixed get another chance (once per version)."""
        row = self.conn.execute("SELECT v FROM meta WHERE k='requeue'").fetchone()
        if row and row[0] == version:
            return 0
        cur = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0 WHERE status IN ('skipped','blocked') AND ("
            " reason LIKE 'can''t truthfully answer%' OR reason LIKE 'no application form%' OR reason LIKE 'could not find the employer%'"
            " OR reason LIKE 'login required%' OR reason LIKE 'unsupported application site%' OR reason LIKE 'not a real application form%'"
            " OR reason LIKE 'form requires a cover letter%' OR reason LIKE 'account:%'"
            " OR reason LIKE 'stuck on Workday%number entered is too large%')")   # the salary box fixed 2026-10-11
        # submits the site bounced back with 'X is required' (e.g. the résumé upload didn't register): nothing was sent
        cur2 = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0, submitted_at=NULL WHERE status='unconfirmed' AND reason LIKE 'no confirmation after submit; page errors:%'"
            " AND (lower(reason) LIKE '%required%' OR lower(reason) LIKE '%please enter a valid%' OR lower(reason) LIKE '%couldn''t submit%'"
            " OR lower(reason) LIKE '%could not submit%' OR lower(reason) LIKE '%must be%' OR lower(reason) LIKE '%invalid%')"
            " AND lower(reason) NOT LIKE '%thank%' AND lower(reason) NOT LIKE '%flagged%'")      # the page showed an error and nothing was sent: it must really come back (submitted_at cleared); a spam flag would only repeat
        # Workable submits that sat on the form (a YES/NO question the bot could not see, or 'Submitting…' held by a hidden
        # check) and got no confirmation email: almost certainly never sent. One more try; the inbox is checked first.
        cur3 = self.conn.execute(
            "UPDATE jobs SET status='queued', reason='recheck-inbox: ' || reason WHERE status='unconfirmed' AND attempts <= 1"
            " AND (apply_url LIKE '%workable.com%' OR source LIKE '%workab%') AND reason LIKE 'no confirmation after submit; page ends:%'")
        # jobs listed 'by hand' only because their whole site or employer was paused: the bot tries them itself now
        cur4 = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0 WHERE status='manual' AND (reason LIKE 'apply by hand: % stopped the bot at a human check on its last%'"
            " OR reason LIKE 'apply by hand: %application already stopped at a human check%'"
            " OR reason LIKE 'apply by hand: %emailed code%')")      # parked when emailed codes could not be handled: the bot types them now
        cur5 = self.conn.execute("UPDATE jobs SET status='queued', attempts=0 WHERE status='blocked' AND reason LIKE '%Password must include%'")
        # parked only because their site was paused, or stopped by things the bot now handles (Workday accounts, start
        # pages, footer buttons): the bot does them itself. Real human checks (hCaptcha, emailed codes) stay as they are.
        cur6 = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0 WHERE status='blocked' AND (reason LIKE 'account:%' OR reason LIKE 'not a real application form%' OR reason LIKE 'no Next or Submit%'"
            " OR reason LIKE 'no application form found%')")
        # set aside only because their posting text could not be read ahead of time: it is now read from the page itself
        cur7 = self.conn.execute("UPDATE jobs SET status='queued', fit=NULL WHERE status='low_score' AND fit = -1")
        # Workday applications that got stuck part-way under the old page-by-page guessing (a date box, a pop-up list, a
        # block behind 'Add') or ran out of time. The Workday driver handles those pages now, and Submit was never clicked.
        cur8 = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0 WHERE status IN ('skipped','failed') AND apply_url LIKE '%myworkdayjobs.com%'"
            " AND (submitted_at IS NULL OR submitted_at = '') AND (status='failed' OR reason LIKE 'stuck on step%')")
        # held at the emailed security code after Submit: nothing was sent, and the bot now reads that code from the inbox
        cur9 = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0, submitted_at=NULL WHERE status IN ('blocked','failed','manual') AND (reason LIKE '%asked for a security code%' OR reason LIKE '%asked for an emailed code%' OR reason LIKE '%emailed security code%')")
        # set aside only because an employer already had 3 applications: there is no such limit any more (2026-10-07)
        cur10 = self.conn.execute(
            "UPDATE jobs SET status='queued', attempts=0 WHERE status='skipped' AND reason LIKE 'already applied to % roles at this company'"
            " AND (submitted_at IS NULL OR submitted_at = '')")
        # a job whose Submit was clicked is never queued again by any of the rules above, except the inbox re-check
        self.conn.execute("UPDATE jobs SET status='unconfirmed' WHERE status='queued' AND submitted_at IS NOT NULL AND submitted_at != ''"
                          " AND reason NOT LIKE 'recheck-inbox%'")
        # what came back is marked 'retry: ' so the queue tries it after fresh jobs (it failed once; fresh jobs apply more often)
        self.conn.execute(
            "UPDATE jobs SET reason='retry: ' || reason WHERE status='queued' AND reason NOT LIKE 'retry:%' AND reason NOT LIKE 'recheck-inbox%' AND ("
            " reason LIKE 'can''t truthfully answer%' OR reason LIKE 'no application form%' OR reason LIKE 'could not find the employer%'"
            " OR reason LIKE 'login required%' OR reason LIKE 'unsupported application site%' OR reason LIKE 'not a real application form%'"
            " OR reason LIKE 'form requires a cover letter%' OR reason LIKE 'account:%' OR reason LIKE 'stuck on%' OR reason LIKE 'no Next or Submit%'"
            " OR reason LIKE 'no confirmation after submit%' OR reason LIKE 'apply by hand:%' OR reason LIKE '%Password must include%'"
            " OR reason LIKE 'already applied to % roles at this company' OR reason LIKE '%security code%' OR reason LIKE '%emailed code%')")
        self.conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('requeue', ?)", (version,))
        self.conn.commit()
        return sum(c.rowcount for c in (cur, cur2, cur3, cur4, cur5, cur6, cur7, cur8, cur9, cur10))

    def compact(self, slim_after_days: int = 3, drop_after_days: int = 60) -> tuple[int, int]:
        """Keep the history file small enough to be saved forever (GitHub refuses a file over 100 MB; it was 57 MB and
        growing 1.5 MB a day on 2026-10-13). A posting dropped by the title / location / level rules only needs its key
        (so it is not looked at again) and the start of its reason: after a few days the rest of its row is emptied, and
        after two months the row goes (such postings have closed by then). Returns (rows slimmed, rows removed)."""
        now = datetime.now()
        slim_cut = (now - timedelta(days=slim_after_days)).isoformat(timespec="seconds")
        drop_cut = (now - timedelta(days=drop_after_days)).isoformat(timespec="seconds")
        gone = self.conn.execute("DELETE FROM jobs WHERE status='filtered' AND first_seen < ? AND updated < ?"
                                 " AND (submitted_at IS NULL OR submitted_at = '')", (drop_cut, drop_cut)).rowcount
        slim = self.conn.execute(
            "UPDATE jobs SET url='', apply_url='', location='', company='', title=substr(COALESCE(title,''),1,60),"
            " reason=substr(COALESCE(reason,''),1,80) WHERE status='filtered' AND updated < ?"
            " AND (url != '' OR apply_url != '' OR location != '' OR company != '')", (slim_cut,)).rowcount
        self.conn.commit()
        if slim or gone:
            self.conn.execute("VACUUM")
        return slim, gone

    def requeue_fixed(self, flag: str) -> dict:
        """Jobs that were set aside by a fault that has since been fixed get one more try, once per flag. Each rule names
        the fault; none of them brings back a job whose Submit button was ever clicked. Returns how many each rule found."""
        # A new flag tries every rule again; a rule added later runs once on its own, without bringing back the jobs the
        # older rules' retries have just failed again (a flag bumped for one new rule re-ran them all on 2026-10-20).
        flag_new = self.once("requeue:" + flag)
        seeding = self.once("requeue-rules-seeded")       # rules that existed before each one was tracked: done already
        never_sent = " AND (submitted_at IS NULL OR submitted_at = '')"
        wd = " AND apply_url LIKE '%myworkdayjobs.com%'"
        rules = {
            # Workday pages the driver could not get past: a school's From / To asked as bare years, a pay box that only
            # takes a number, a 'pay rate type' list. The driver fills those now.
            "stuck on a Workday page": "status='skipped' AND reason LIKE 'stuck on Workday%'" + wd,
            # required questions the answer rules had nothing for and now do (a pay-rate-type list, race boxes drawn one
            # per choice, a 'None of the above' box)
            "a question the bot can answer now": "status='skipped' AND reason LIKE 'can''t truthfully answer%' AND ("
                "reason LIKE '%Pay Rate%' OR reason LIKE '%Rate Type%' OR reason LIKE '%None of the above%' OR reason LIKE '%(United States%'"
                " OR reason LIKE '%Annual Pay%' OR reason LIKE '%Year Attended%')",
            # Workday drew its form later than the bot waited, and the page was written off as 'not a real form'
            "Workday's form came up late": "status IN ('blocked','skipped') AND (reason LIKE '%could not reach Workday''s form%'"
                " OR reason LIKE '%Workday''s sign-in page stayed empty%')" + wd,
            # sign-ins that went round in circles because a late 'already exists' answer was read as a new account
            "a Workday sign-in that went in circles": "status='blocked' AND (reason LIKE 'account: still at Workday''s sign-in%'"
                " OR reason LIKE 'account: still on Workday''s sign-in%' OR reason LIKE 'account: Workday keeps returning%')" + wd,
            # set aside only because the same title at the same employer had just failed in that run
            "same role as one that had just failed": "status='skipped' AND reason = 'same role at same company already skipped this run'"
                " AND COALESCE(attempts, 0) = 0",
            # called 'no longer listed' only because one search did not return them, although their employer's list of
            # openings was never read (postings from the daily snapshot and from aggregators): their own page decides now
            "wrongly called no longer listed": "status='skipped' AND reason = 'posting no longer listed' AND COALESCE(attempts, 0) = 0",
            # forms the site bounced back before anything was sent (a Country / start-month list, a name box)
            "a form the site bounced back": "status='failed' AND reason LIKE 'the form was rejected, not sent%'",
            # Paylocity pages the site sent back (pay range as two numbers, a start date it accepts, job dates in order)
            # and Workday tick-box lists / terms boxes the bot reads now (2026-10-18)
            "a Paylocity page the site sent back": "status='skipped' AND reason LIKE 'stuck on step%' AND apply_url LIKE '%paylocity%'",
            # Greenhouse forms on an employer's own career page ('?gh_jid='): opened on Greenhouse itself now
            "a Greenhouse form that did not load on the employer's page": "status='blocked' AND reason LIKE 'no application form found%'"
                " AND apply_url LIKE '%gh_jid=%'",
            # SmartRecruiters pages that were DataDome's human check, and closed Paylocity postings, both written off as
            # 'no form': the first now go to your apply-by-hand list, the second are skipped as closed (2026-10-20)
            "a human check or closed posting read as 'no form'": "status='blocked' AND reason LIKE 'no application form found%'"
                " AND (apply_url LIKE '%smartrecruiters.com%' OR apply_url LIKE '%paylocity.com%')",
            # a salary box taken for a spam trap ('Please do not enter 0'), S&P's HiredScore date, Ashby's 'Which option best
            # describes your situation?' (2026-10-20)
            "a salary box, HiredScore date or sponsorship choice the bot reads now": "status IN ('skipped','failed') AND ("
                "reason LIKE '%Please do not enter 0%' OR reason LIKE '%HiredScore%' OR reason LIKE '%Which option best describes your situation%')",
            # Ashby forms sent back with 'Missing entry for required field': required yes/no questions read as optional, and
            # answers on screen that the site's own record had lost (2026-10-20)
            "an Ashby form that lost answers or hid required questions": "status='failed' AND reason LIKE '%Missing entry for required field%'"
                " AND apply_url LIKE '%ashbyhq.com%'",
            # a veteran self-ID whose definitions say 'compensation' was read as a pay question (2026-10-20)
            "a veteran question read as a pay question": "status='skipped' AND reason LIKE 'can''t truthfully answer%Protected Veterans are defined%'",
            # a Workday list of licenses with 'I do not possess any FINRA licenses' left unticked (2026-10-25)
            # a pay-expectation question that says 'do not list your salary history', a work-authorization question that adds
            # 'such documents cannot be expired', Ashby's 'Where are you currently located?' / 'Which state ... do you live in?'
            "a pay, work-authorization or location question the bot reads now": "status='skipped' AND reason LIKE 'can''t truthfully answer%' AND ("
                "reason LIKE '%What is your compensation expectation with respect to salary%' OR reason LIKE '%Are you authorized to work in the country in which%'"
                " OR reason LIKE '%Where are you currently located%' OR reason LIKE '%Which state, province, or region do you currently live in%')",
            # handed to you with 'résumé match not checked': BambooHR postings carry no text in the daily snapshot, and the
            # job went to your list before its page was read. The feed gives the text now, so the match check comes first
            "a hand-off made before its résumé match": "status='manual' AND reason LIKE '%stops every automated application%'"
                " AND reason LIKE '%résumé match not checked%'",
            "a license list with a 'none' box": "status='skipped' AND reason LIKE 'can''t truthfully answer%' AND reason LIKE '%I do not possess any%'",
            # (2026-11-25) set aside by the 3-per-employer cap of Nov 24, now 8: looked at again (an employer over 8 is set aside again)
            "set aside by the per-employer cap of 3": "status='skipped' AND reason LIKE 'already applied to % roles at this company%'",
            # (2026-11-25) questions answered now: references, 'how did you hear' (any choice), phone type, desired hours, shifts,
            # ACT ('did not take'), a candidate-pool consent, 'what attracted you', employment type and weekday boxes, a security
            # clearance 'none', work authorization worded with 'without sponsorship', drug test / background check / transportation /
            # driver's license, and commute questions
            "an everyday question the bot answers now (Nov 25)": "status='skipped' AND (reason LIKE 'can''t truthfully answer%' OR "
                "reason LIKE 'stuck on%') AND (reason LIKE '%Reference%' OR reason LIKE '%Hear About%' OR reason LIKE '%hear about%' OR "
                "reason LIKE '%Phone Device%' OR reason LIKE '%Phone Type%' OR reason LIKE '%Desired Hours%' OR reason LIKE '%Shift%' OR "
                "reason LIKE '%ACT Score%' OR reason LIKE '%candidate pool%' OR reason LIKE '%attracted you%' OR reason LIKE '%Temporary%' OR "
                "reason LIKE '%Saturday%' OR reason LIKE '%Monday%' OR reason LIKE '%clearance%' OR reason LIKE '%Top Secret%' OR "
                "reason LIKE '%authorized to work%' OR reason LIKE '%sponsorship%' OR reason LIKE '%drug%' OR reason LIKE '%background%' OR "
                "reason LIKE '%transportation%' OR reason LIKE '%driver%' OR reason LIKE '%commut%' OR reason LIKE '%Full-Time%' OR "
                "reason LIKE '%full time%')",
        }
        found = {}
        for name, where in rules.items():
            rule_new = self.once("requeue-rule:" + name) and not seeding
            if not (flag_new or rule_new):
                continue
            n = self.conn.execute(f"UPDATE jobs SET status='queued', attempts=0 WHERE {where}{never_sent}").rowcount
            if n:
                found[name] = n
        self.conn.commit()
        return found

    def once(self, flag: str) -> bool:
        """True the first time it is asked about this flag, False ever after (one-off clean-ups of the history)."""
        if self.meta_get("once:" + flag, ""):
            return False
        self.meta_set("once:" + flag, datetime.now().isoformat(timespec="seconds"))
        return True

    def forget_unresolved_locations(self) -> int:
        """Workday lists a posting open in several cities as '2 Locations'. Those used to be dropped for their location
        without their cities ever being looked up. Forget them (once), so the next search reads their detail page."""
        n = self.conn.execute(
            "DELETE FROM jobs WHERE status='filtered' AND attempts = 0 AND (reason LIKE 'location ''% Locations'' not allowed'"
            " OR reason LIKE 'location '''' not allowed') AND apply_url LIKE '%myworkdayjobs.com%'").rowcount
        self.conn.commit()
        return n

    def reset_title_filter(self, token: str) -> int:
        """When the list of allowed job titles changes, postings that were dropped only because of their title are looked at
        again (once per list). Anything that still does not fit is filtered again right away."""
        if self.meta_get("title_filter", "") == token:
            return 0
        n = self.conn.execute("DELETE FROM jobs WHERE status='filtered' AND reason LIKE 'title not in include list%'").rowcount
        self.conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES ('title_filter', ?)", (token,))
        self.conn.commit()
        return n

    def meta_get(self, k: str, default: str = "") -> str:
        row = self.conn.execute("SELECT v FROM meta WHERE k=?", (k,)).fetchone()
        return row[0] if row else default

    def meta_set(self, k: str, v: str):
        self.conn.execute("INSERT OR REPLACE INTO meta (k, v) VALUES (?, ?)", (k, v))
        self.conn.commit()

    def seen(self, key: str) -> bool:
        return self.conn.execute("SELECT 1 FROM jobs WHERE key=?", (key,)).fetchone() is not None

    def get(self, key: str):
        return self.conn.execute("SELECT * FROM jobs WHERE key=?", (key,)).fetchone()

    def add(self, job, status: str, **kw):
        now = datetime.now().isoformat(timespec="seconds")
        self.conn.execute(
            "INSERT OR IGNORE INTO jobs (key, source, company, title, location, url, apply_url, first_seen, status, updated)"
            " VALUES (?,?,?,?,?,?,?,?,?,?)",
            (job.key, job.source, job.company, job.title, job.location, job.url, job.apply_url, now, status, now))
        self.update(job.key, status=status, **kw)

    def update(self, key: str, **kw):
        kw["updated"] = datetime.now().isoformat(timespec="seconds")
        cols = ", ".join(f"{k}=?" for k in kw)
        self.conn.execute(f"UPDATE jobs SET {cols} WHERE key=?", (*kw.values(), key))
        self.conn.commit()

    def applied_today(self) -> int:
        return self.conn.execute(
            "SELECT COUNT(*) FROM jobs WHERE status IN ('applied','unconfirmed') AND updated LIKE ?",
            (date.today().isoformat() + "%",)).fetchone()[0]

    def retryable(self, max_attempts: int):
        """Scored-high jobs that failed transiently and deserve another go. A job whose Submit button was ever clicked is
        never among them, whatever its status says: the only way back in is the inbox re-check of a submit that provably
        never reached the employer (reason 'recheck-inbox: ...')."""
        return self.conn.execute(
            "SELECT * FROM jobs WHERE status IN ('queued','failed','dry_run') AND attempts < ?"
            " AND (submitted_at IS NULL OR submitted_at = '' OR reason LIKE 'recheck-inbox%') ORDER BY score DESC",
            (max_attempts,)).fetchall()

    def mark_submit(self, key: str, attempts: int):
        """Write-ahead record of a Submit click: from here on a crash, a timeout or a cancelled run must never lead to a
        second submit of the same application."""
        self.update(key, status="unconfirmed", reason="submit clicked; outcome not yet known", attempts=attempts,
                    submitted_at=datetime.now().isoformat(timespec="seconds"))

    def since(self, iso_ts: str):
        return self.conn.execute(
            "SELECT * FROM jobs WHERE updated >= ? ORDER BY status, score DESC", (iso_ts,)).fetchall()
