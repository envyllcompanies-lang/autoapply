"""How senior a posting really is, from everything it says, not just keywords in the title.

classify(title, description, pay_low, pay_high) -> Level(level, reasons, eligible)
  level 0 = entry (new grad, 0-1 yrs), 1 = early (1-2 yrs), 2 = mid (3-5 yrs), 3 = senior (6+ yrs, manager, lead)
  eligible = False for things Brian can't apply to at any level (part-time, internships, veterans-only programs,
             MBA/PhD programs, security clearance required)

Signals, strongest first:
  1. years of experience the posting REQUIRES (preferred / nice-to-have years are ignored; 'X or Y years' takes the smaller)
  2. managing people (direct reports, 'manage a team of')
  3. title rank words (senior, lead, principal, manager, director, II/III, junior, associate, coordinator, entry level)
  4. pay (a range that starts at $100K+ is almost never entry level)
  5. explicit entry-level wording ('entry level', 'new grad', 'recent graduate', '0-2 years')
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field

NUM = {"one": 1, "two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9, "ten": 10,
       "twelve": 12, "fifteen": 15}
_N = r"(\d{1,2}|one|two|three|four|five|six|seven|eight|nine|ten|twelve|fifteen)"


def _n(s: str) -> int:
    s = s.lower()
    return NUM[s] if s in NUM else int(s)


# -------------------------------------------------------------------------------------------------------- title
# 'Staff' is the entry title in accounting and consulting (Staff Accountant, Staff Auditor, Staff Consultant: the step
# before Senior), and a senior title elsewhere (Staff Engineer)
T_SENIOR = re.compile(r"\b(senior|sr\.?|snr|principal|staff(?!\s+(accountant|auditor|accounting|assurance|tax|consultant|"
                      r"assistant|associate)\b)|lead|head|director|vp|vice president|chief|executive director|"
                      r"partner|architect|supervisor|superintendent)\b", re.I)
T_MANAGER = re.compile(r"\bmanager\b", re.I)
T_MANAGER_OK = re.compile(r"\b(associate|assistant|junior|jr\.?|entry[- ]level)\s+([\w&/-]+\s+){0,3}manager\b|"
                          r"\bmanager\s+(trainee|in training)\b|\baccount manager\b", re.I)
T_NUMERAL = re.compile(r"(?:\b|\s)(ii|iii|iv|v|2|3|4|5)\s*(?:$|[-,(/|:])|\blevel\s*(2|3|4|5|ii|iii|iv)\b", re.I)
T_ONE = re.compile(r"(?:\b|\s)(i|1)\s*(?:$|[-,(/|:])|\blevel\s*(1|i)\b", re.I)
T_ENTRY = re.compile(r"\b(junior|jr\.?|entry[- ]level|entry|new grad(uate)?|graduate|early career|trainee|apprentice|"
                     r"assistant|associate|coordinator|rotational|rotation program|analyst program)\b", re.I)
T_MID = re.compile(r"\b(intermediate|experienced|mid[- ]level|specialist iii|consultant|advisor|expert)\b", re.I)

# -------------------------------------------------------------------------------------------------------- eligibility
ALLOW_CONTRACT = False      # main sets it from search.allow_contract: contract and contract-to-hire office roles are applied to
ALLOW_FREELANCE = False     # main sets it from search.allow_freelance: freelance / 1099 consulting projects are applied to
                            # (gig work like delivery or rideshare is still left out), and 'Consultant' is not read as mid-level
NOT_ELIGIBLE = [
    # ('full-time and part-time openings', 'benefits for part-time employees' in the fine print of a full-time job: not part-time)
    (re.compile(r"(?<!full[- ]time and )(?<!full[- ]time or )(?<!full[- ]time/)(?<!full[- ]time & )(?<!full[- ]time, )"
                r"\bpart[- ]time\b(?!\s*(or|/|and|&)\s*full)(?!\s+(employees?|team members?|staff|associates?|workers?|colleagues|"
                r"positions? (are|is) (also )?available|benefits|eligib))", re.I), "part-time"),
    (re.compile(r"\b(intern|internship|co-?op|summer (associate|analyst|program))\b", re.I), "internship / summer program"),
    (re.compile(r"\bveterans?\b.{0,40}\b(program|transition|only|fellowship)|\b(transition(ing)?|separating) (service ?members?|military)|"
                r"\bskillbridge\b|\bmilitary spouse", re.I), "veterans / military program"),
    (re.compile(r"\b(mba|phd|ph\.d|doctoral|jd|law student)\b.{0,30}\b(program|track|candidate|student|required|intern)|"
                r"\b(pursuing|enrolled in) an? (mba|master|phd)", re.I), "MBA / PhD / grad-school program"),
    (re.compile(r"\b(active|current|existing|must (have|hold|possess))\b[^.]{0,40}\b(secret|ts/sci|top secret|security clearance|clearance)\b|"
                r"\b(ts/sci|top secret)\b[^.]{0,30}\b(required|clearance)", re.I), "needs a security clearance"),
]
TITLE_NOT_ELIGIBLE = [
    (re.compile(r"\bpart[- ]time\b", re.I), "part-time"),
    (re.compile(r"\b(seasonal|temporary|temp)\b(?![- ]to[- ](hire|perm))|\bper diem\b", re.I), "seasonal / temporary"),
    (re.compile(r"\b(intern|internship|co-?op|summer associate|summer analyst)\b", re.I), "internship / summer program"),
    (re.compile(r"\bveterans?\b|\bmilitary\b|skillbridge", re.I), "veterans / military program"),
    (re.compile(r"\b(mba|phd|ph\.d|doctoral)\b", re.I), "MBA / PhD program"),
    (re.compile(r"\bfreelance\b|\bgig\b|\b1099\b", re.I), "freelance / gig work"),
    (re.compile(r"\(contract\)|\bcontract(-to-hire| to hire)?\b(?! (manager|administrator|specialist|analyst|negotiat|management))|"
                r"\bcontractor\b|\btemp[- ]to[- ](hire|perm)\b", re.I), "contract role"),
    (re.compile(r"\b(retail|store|restaurant|hotel|hospitality|front desk|cashier|crew|barista|server|host(ess)?|"
                r"warehouse associate|picker|packer|forklift|material handler|call center|customer service representative|"
                r"stocker|merchandiser|brand ambassador|sales associate|plant operations|custodian|janitor|maintenance technician|"
                # (a construction TRADE, not every title with the word in it: 'Construction Project Coordinator', 'Project
                #  Engineer - Construction' and 'FP&A Coordinator, Construction Services' are office roles you are looking for)
                r"construction (labou?rer|worker|helper|crew|technician|tech|apprentice|installer|operator|foreman|carpenter|electrician)|"
                r"labou?rer|superintendent|foreman|tradesman|carpenter|plumber|hvac)\b", re.I),
     "hourly retail / hospitality / warehouse / trades role"),
    (re.compile(r"\bassistant (store|plant|general|restaurant|branch|shift) manager\b|\bshift (lead|supervisor)\b|\bsupervisor\b", re.I),
     "shift / store supervisor role"),
]

# -------------------------------------------------------------------------------------------------------- description
PREFERRED = re.compile(r"prefer|nice to have|nice-to-have|\bbonus\b|\bplus\b|ideal(ly)?|desired|a plus|advantage|beneficial|"
                       r"would be great|not required|optional", re.I)
REQUIRED_HDR = re.compile(r"(requirements|required|qualifications|what you.ll need|what we.re looking for|you have|must have|"
                          r"minimum|basic qualifications|who you are|about you)", re.I)
PREF_HDR = re.compile(r"(preferred|nice to have|bonus|pluses|extra credit|desired qualifications)", re.I)
YEARS = re.compile(
    rf"(?:(?:at least|minimum(?: of)?|min\.?|over|more than|a minimum of)\s+)?"
    rf"{_N}\s*(?:\+|plus)?\s*(?:(?:-|–|—|to)\s*{_N}\s*\+?\s*)?(?:\(\s*\d+\s*\)\s*)?\+?\s*(?:years?|yrs?)\b", re.I)
EXP_CONTEXT = re.compile(r"experience|work(ing)?|professional|industry|background|role|position|track record|"
                         r"relevant|related|progressive|hands-on|in (a|an) ", re.I)
NOT_EXP_CONTEXT = re.compile(r"years? old|age|anniversary|founded|over the (past|last|next)|in the (past|last|next)|"
                             r"within \w+ years|years? (ago|from now|of age)|per year|a year\b|each year|every year|"
                             r"year[- ]round|multi-year|\d+ years? (in business|of history)|for (over|more than) \d+ years|"
                             r"we('ve| have) been|company|history|grown|growth|retention|warranty|degree (program|in \w+ years)", re.I)
MANAGES = re.compile(r"direct reports|people manage|manage (a|the)? ?team(s)? of|managing (a|the)? ?team|lead (a|the)? ?team of|"
                     r"leading a team of|supervis(e|ing|ion of) (a )?(team|staff|\d+)|hire,? (train|develop|and)|"
                     r"responsible for (hiring|managing (a|the)? ?team)|build and (lead|manage) (a|the)? ?team|"
                     r"performance (reviews|management) (of|for) (your )?(team|direct)", re.I)
ENTRY_WORDS = re.compile(r"entry[- ]level|new grad|recent (college )?grad|recent graduate|early[- ]career|no (prior )?experience (is )?(required|necessary)|"
                         r"0\s*(-|–|to)\s*[12]\s*(\+\s*)?years|less than (1|one|2|two) years?|up to (1|one|2|two) years|"
                         r"(1|one)\s*(-|–|to)\s*(2|two)\s*years|class of 20(25|26)|graduat(ed|ing) (in|by) 20(25|26)|"
                         r"launch your career|start your career|first (job|role) out of", re.I)
ADV_DEGREE_REQ = re.compile(r"(mba|master'?s|ph\.?d|juris doctor|\bjd\b)[^.]{0,40}\brequired\b|requires? (an? )?(mba|master'?s|ph\.?d)", re.I)


@dataclass
class Level:
    level: int
    eligible: bool = True
    reasons: list = field(default_factory=list)
    years: int | None = None

    @property
    def name(self) -> str:
        return ["entry", "early", "mid", "senior"][max(0, min(3, self.level))]

    def why(self) -> str:
        return f"{self.name}" + (f" ({'; '.join(self.reasons)})" if self.reasons else "")


def _sentences(desc: str) -> list[tuple[str, bool]]:
    """(sentence, in a 'preferred' section) pairs. Bullets and line breaks count as sentence ends."""
    out, pref = [], False
    for line in re.split(r"[\n\r]+|(?<=[.;!?])\s+(?=[A-Z•\-*])|•|·|•", desc or ""):
        s = line.strip(" \t-*•:")
        if not s:
            continue
        header = len(s) < 60 and not re.search(r"\d|\byears?\b", s, re.I)
        if header and PREF_HDR.search(s):
            pref = True
            continue
        if header and REQUIRED_HDR.search(s) and not PREF_HDR.search(s):
            pref = False
            continue
        out.append((s, pref))
    return out


def required_years(desc: str) -> int | None:
    """The years of experience the posting insists on: the largest 'required' requirement, where each requirement that offers
    alternatives ('2 years, or 4 years without a degree') counts at its smallest. None when it names no number."""
    reqs = []
    for s, in_pref in _sentences(desc):
        if in_pref or PREFERRED.search(s):
            continue
        low = s.lower()
        found = []
        for m in YEARS.finditer(low):
            a = _n(m.group(1))
            if a > 20:
                continue
            around = low[max(0, m.start() - 60): m.end() + 80]
            if NOT_EXP_CONTEXT.search(low[max(0, m.start() - 25): m.end() + 25]) or not EXP_CONTEXT.search(around):
                continue
            if re.search(r"(substitut\w*|count\w* (as|toward|towards|for)|in (lieu|place) of|replac\w*)[^.;]{0,25}$", low[max(0, m.start() - 45): m.start()]):
                continue         # 'a degree can count toward two years': what the degree is worth, not a requirement
            found.append(a)
        if found and _degree_alternative(low):
            found.append(0)      # 'a bachelor's degree or 4 years of related experience': your B.S. meets it
        if found:
            reqs.append(min(found))
    if reqs:
        sub = DEGREE_COUNTS.search((desc or "").lower())
        if sub:                  # 'a bachelor's degree may substitute for 2 years of the experience'
            return max(0, max(reqs) - _n(sub.group(1)))
    return max(reqs) if reqs else None


BACHELOR = re.compile(r"bachelor|\bb\.?\s?[sa]\.?(?![a-z])|\bbs\b|\bba\b|undergraduate degree|(four|4)[- ]year (college |university )?degree|college degree|"
                      r"university degree|\bdegree\b", re.I)
NOT_BACHELOR = re.compile(r"master|graduate degree|\bmba\b|ph\.?\s?d|doctor|\bjd\b|juris|associate'?s? degree|high school|\bged\b|diploma", re.I)
DEGREE_COUNTS = re.compile(r"(?:bachelor'?s?|degree)[^.;]{0,60}?\b(?:may|can|will)?\s*(?:substitute[sd]? for|count[s]? (?:as|toward|towards|for)|"
                           r"(?:be )?(?:accepted|considered) in (?:lieu|place) of|replace[sd]?)\b[^.;]{0,25}?\b(\d+|one|two|three|four|five)\+?\s*years?", re.I)


def _degree_alternative(low: str) -> bool:
    """Does this requirement offer a bachelor's degree (with no years of its own) as an alternative to its years?
    'Bachelor's degree or 4 years of related experience', '4 years of experience, or a bachelor's degree in lieu of it',
    'High school diploma and 3 years, or a bachelor's degree'. Not when the alternative is a master's or other degree you
    don't hold, when the degree comes with its own years ('a bachelor's and 2 years, or 6 years'), or when the 'or' is
    inside the degree ('a degree in Business or a related field. 3+ years...')."""
    num = r"\b(?:\d+|one|two|three|four|five|six|seven|eight|ten)\+?\s*(?:years?|yrs)\b"
    for m in re.finditer(r"(bachelor[^.;]{0,80}?|\bdegree[^.;]{0,60}?)\b(?:or|in lieu of|instead of)\b([^.;]{0,50})", low):
        deg, rest = m.group(1), m.group(2)
        before = low[max(0, m.start() - 50): m.start()]
        if re.search(num, rest) and not re.search(num, deg) and not NOT_BACHELOR.search(before[-25:] + deg) \
                and not re.search(r"\band\b[^.;]{0,30}" + num, deg):
            return True                  # 'bachelor's degree ... or N years'
    for m in re.finditer(num + r"([^.;]{0,80}?)\b(?:or|in lieu of|instead of)\b([^.;]{0,30}?)(bachelor|\bdegree\b|\bb\.?\s?[sa]\b)", low):
        tail = low[m.start(3): m.start(3) + 40]
        if not NOT_BACHELOR.search(m.group(2) + " " + tail) and not re.search(num, m.group(2) + tail):
            return True                  # 'N years of experience, or a bachelor's degree'
    return False


def classify(title: str, desc: str = "", pay_low: float | None = None, pay_high: float | None = None) -> Level:
    t = re.sub(r"\s*(?:/|\bor\b)\s*(?:senior|sr\.?)\s+[\w&-]+", "", title or "", flags=re.I)      # 'Associate / Senior Associate'
    lv = Level(level=1)
    reasons = lv.reasons

    for rx, why in TITLE_NOT_ELIGIBLE:
        if why.startswith("hourly retail") and re.search(r"\b(analyst|planner|planning|strategy|buyer)\b", t, re.I):
            continue                                   # corporate retail roles (store operations analyst, retail planner)
        if why == "freelance / gig work" and ALLOW_FREELANCE and not re.search(r"\bgig\b", t, re.I):
            continue                                   # one-time consulting / freelance projects are fine (search.allow_freelance)
        if why == "contract role" and ALLOW_CONTRACT:
            continue                                   # contract / contract-to-hire office roles are fine (search.allow_contract)
        if rx.search(t):
            lv.eligible = False
            reasons.append(why)
    body = (desc or "")[:12000]
    head = body[:2500]
    title_full = bool(re.search(r"\bfull[- ]?time\b", title or "", re.I))
    for rx, why in NOT_ELIGIBLE:
        if why == "part-time" and title_full:
            continue                                   # 'Grant Finance Specialist | Full-Time': the title settles it
        if (rx.search(body) if "clearance" in why else rx.search(head)) and why not in reasons:
            lv.eligible = False
            reasons.append(why)

    # title rank
    title_lvl = None
    if T_SENIOR.search(t):
        title_lvl = 3
        reasons.append(f"title says '{T_SENIOR.search(t).group(0)}'")
    elif T_MANAGER.search(t) and not T_MANAGER_OK.search(t):
        title_lvl = 3
        reasons.append("manager title")
    elif (m := T_NUMERAL.search(t)):
        title_lvl = 2
        reasons.append(f"level {m.group(1) or m.group(2)} title")
    elif (mid := T_MID.search(t)) and not (ALLOW_FREELANCE and mid.group(0).lower() == "consultant"):
        title_lvl = 2
        reasons.append(f"title says '{T_MID.search(t).group(0)}'")
    elif T_ENTRY.search(t) or T_ONE.search(t):
        title_lvl = 0

    yrs = required_years(body) if body else None
    lv.years = yrs
    manages = bool(MANAGES.search(body)) if body else False
    entry_words = bool(ENTRY_WORDS.search(body)) if body else False
    adv_degree = bool(ADV_DEGREE_REQ.search(body)) if body else False

    # combine: years decide when the posting states them; otherwise the title
    if yrs is not None:
        y_lvl = 0 if yrs <= 1 else 1 if yrs <= 2 else 2 if yrs <= 5 else 3
        reasons.append(f"requires {yrs}+ yrs")
        level = y_lvl
        if title_lvl == 3 and y_lvl <= 1:
            level = 2                     # 'Senior Analyst, 2+ years' is still not entry level
        elif title_lvl is not None and title_lvl > level and title_lvl >= 2 and y_lvl >= 1:
            level = title_lvl
    else:
        level = title_lvl if title_lvl is not None else 1
    if manages:
        level = max(level, 3)
        reasons.append("manages people")
    if adv_degree:
        level = max(level, 2)
        reasons.append("requires a graduate degree")
    lo = pay_low or 0
    # (2026-12-02, your answer) pay that starts at $100K+ no longer marks a posting as above entry level: entry-level
    # engineering and analyst roles in LA and NYC often start there (Industrial Engineer $125K, Supply Chain Analyst $120K).
    # Only pay starting at $175K+ still reads as a senior role.
    if lo >= 175000:
        level = max(level, 3)
        reasons.append(f"pay starts at ${lo:,.0f}")
    if entry_words and not manages and (yrs is None or yrs <= 2) and title_lvl != 3:
        level = min(level, 0)
        reasons.append("says entry level / new grad")
    lv.level = level
    return lv


PAY = re.compile(r"\$\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?([kK])?\s*(?:-|–|—|to)\s*\$?\s?(\d{1,3}(?:,\d{3})+(?:\.\d+)?|\d+(?:\.\d+)?)\s?([kK])?", re.I)


def pay_range(desc: str) -> tuple[float | None, float | None]:
    """Yearly pay range named in the posting: '$70,000 - $85,000', '$70k-$85k', '$1,500-$1,800 per month' (x12) or
    '$22 - $25 / hour' (x2080). (None, None) when there is none."""
    for m in PAY.finditer(desc or ""):
        lo = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
        hi = float(m.group(3).replace(",", "")) * (1000 if m.group(4) else 1)
        if not (0 < lo <= hi):
            continue
        after = (desc or "")[m.end(): m.end() + 30].lower()
        if re.search(r"bonus|stipend|relocation|signing|sign-on|equity|reimburs|allowance|credit", after):
            continue
        if re.search(r"^\W*(usd|us dollars|dollars)?\W*(/|per|an|a|each)\s*(hour|hr\b)|^\W*(usd)?\W*hourly", after):
            lo, hi = lo * 2080, hi * 2080
        elif re.search(r"^\W*(usd|us dollars|dollars)?\W*(/|per|a|each)\s*(month|mo\b)|^\W*(usd)?\W*monthly", after):
            lo, hi = lo * 12, hi * 12
        if 15000 <= lo <= hi <= 900000:
            return lo, hi
    return None, None
