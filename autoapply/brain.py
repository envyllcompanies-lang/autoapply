"""Decision layer: rule-based scoring, résumé assembly and form answering, plus a free-LLM writer for essay questions.

Résumé and letter content is only ever *selected and reordered* from what you wrote in profile.yaml. Form answers
come only from config.yaml (`facts`, `answers`) or, for open-ended prompts, from the writer (see writer.py), which is
limited to the same facts and discards anything it can't ground.
"""
from __future__ import annotations

import json
import os
import re
from datetime import date, datetime, timedelta
from pathlib import Path

from .sources import norm_location, level_title, remote_in_text, la_area
from .writer import Writer, WriterUnavailable, limits_from_question

STOP = set("""a an and are as at be but by for from has have in into is it its of on or our that the their this to
we will with you your they them who what when where which while about also can more most other such than then
these those through over under between within without across per etc including include able ability work working
team teams role roles job company experience years year strong new great good""".split())

NA_RX = re.compile(
    r"current (or most recent )?(employer|company|position|job|title|role|salary|supervisor|manager)|present (employer|position)|"
    r"(previous|prior|former|last) (supervisor|manager)|supervisor'?s? (name|email|phone|title)|manager'?s? (name|email|phone)|"
    r"reason for leaving|end date|(address|line|apt|suite|unit) ?(line )?2\b|suffix|preferred (contact )?time|"
    r"(employee|staff) (id|number)|badge|referral|referred|other (name|names|language)|maiden|previous (name|address)|"
    r"linkedin|portfolio|(company|employer) (address|phone|website)|department|if (yes|applicable|other)|"
    r"professional licen[sc]e|certification number|license number", re.I)
DECLINE = re.compile(r"decline|prefer not|prefer to not|do not wish|don'?t wish|do not want|don'?t want|wish not to|"
                     r"not to (say|answer|disclose|self|declare|identify)|choose not|rather not|"
                     r"^\W*not (specified|declared|disclosed|indicated)\b|^\W*no answer\b|i do not choose", re.I)
CONSENT = re.compile(r"agree|acknowledge|consent|certify|confirm|accept|privacy|terms|policy|true and (correct|accurate)|\bunderstand\b|\battest\b|\baffirm\b|\bdeclare\b", re.I)
OPTIONAL_CHECK = re.compile(r"marketing|newsletter|updates|receive|sms|text message|future (roles|opportunities)|talent (pool|community)", re.I)
# a pay question asked by the hour ('desired hourly rate', 'minimum acceptable hourly wage', '$ per hour')
HOURLY_Q = re.compile(r"hourly|per hour|an hour\b|/\s*h(ou)?r\b|hour(ly)? (rate|wage|pay)|rate per hour", re.I)
# a question about texting you (SMS consent, 'may we text you', text-message updates)
SMS_RX = re.compile(r"\bsms\b|\bmms\b|text[- ]?messag|texts? (to )?(you|me)\b|(via|by) text\b|\btexting\b|"
                    r"text (alerts?|updates?|notifications?|reminders?)|receive (recurring |automated )?texts?\b|mobile messag", re.I)
AI_WORDS = re.compile(r"\b(ai|a\.i\.|chatgpt|generative|llm|artificial intelligence)\b", re.I)
PROMPT_RX = re.compile(
    r"\b(why|describe|tell us|tell me|explain|share|give (us )?an example|walk us|what (makes|excites|motivates|interests|"
    r"draws|would|do you|are you|is your|has been)|how (do|did|would|have|will)|in your own words|your (experience|approach|"
    r"interest|background|motivation)|elaborate|proud|challenge|accomplishment|achievement|tell us about)\b", re.I)

# Things the bot never agrees to or certifies on the person's behalf (the job is skipped instead)
LEGAL_RX = re.compile(r"arbitrat|waive|\bjury\b|non-?compete|non-?solicit|indemnif|release of claims|class action|liquidated|"
                      r"legal claims?|statute of limitations|limitations? period|(bring|file) (any )?(claim|suit|lawsuit|action)|dispute resolution|"
                      r"invention assignment|intellectual property assignment|forfeit", re.I)
# terms written above a lone 'I agree' box that give up a right: arbitration, a jury or class-action waiver, a time limit
# on claims, a release. You said these are never agreed to for you (2026-10-15); anything else in such terms (privacy,
# truth of the answers, e-signature, at-will notices, state notices) is signed as you allowed.
TERMS_WAIVER_RX = re.compile(r"arbitrat|waive|\bjury\b|class[- ]action|release of (all )?claims|indemnif|statute of limitations|"
                             r"limitations? period|dispute resolution|forfeit|liquidated damages|"
                             r"(bring|brought|commence[sd]?|filed?) (any |a )?(claim|suit|lawsuit|legal action|action against)|"
                             r"agree to (be bound by|sign) (a |any )?(non-?compete|non-?solicit)", re.I)
AI_POLICY_RX = re.compile(r"\bai\b.{0,25}\b(policy|guidelines?|statement)\b|\b(policy|guidelines?)\b.{0,40}\b(use of |using )?(ai|artificial intelligence)\b|"
                          r"use of (ai|artificial intelligence) (in|during) (the )?(application|hiring|interview)", re.I)
QUALIFY_CERT_RX = re.compile(r"minimum (basic )?qualifications|meet (all )?the (basic|minimum|required)|possess (all )?(of )?the required", re.I)
ACK_RX = re.compile(r"acknowledg|i agree|\b(i|we|hereby) certify\b|certify (that|the|this)|privacy (policy|notice|statement)|terms (of|and)|true and (correct|accurate|complete)|"
                    r"read and (understand|agree)|have read", re.I)
ACK_OPT_RX = re.compile(r"^\W*(i )?(acknowledge|agree|accept|confirm|understand|consent|certify|have read)|acknowledge|\b(agree|consent|accept|understand|have read|certify)\b", re.I)
ACK_NEG_RX = re.compile(r"\b(do not|don't|dont|decline|disagree|withhold|refuse|opt[- ]out|no,)\b|\bnot\b", re.I)
RESIDE_RX = re.compile(r"\b(reside|resident|residing|live in|living in|located in|located within|based in|currently (live|located|based)|"
                       r"are you (a )?local|commuting distance|do you live|metro area)\b", re.I)
HOME_TERMS = ("new castle", "garfield county", "glenwood", "carbondale", "rifle", "silt", "aspen", "roaring fork", "western slope")
# County of residence from your city, for 'County *' boxes (they were getting 'N/A'). facts.county wins when it is set; a
# city of the Los Angeles area missing from the table is Los Angeles County.
_COUNTIES = {
    "co": {"Garfield County": "new castle|glenwood springs|glenwood|rifle|silt|parachute|battlement mesa|carbondale",
           "Eagle County": "el jebel|eagle|gypsum|vail|avon|edwards", "Pitkin County": "aspen|snowmass|snowmass village",
           "Mesa County": "grand junction|fruita|palisade", "Denver County": "denver", "Boulder County": "boulder|longmont|louisville|lafayette",
           "Arapahoe County": "aurora|englewood|littleton|centennial|greenwood village|cherry hills village",
           "Jefferson County": "lakewood|golden|arvada|wheat ridge", "Adams County": "westminster|thornton|commerce city|brighton|northglenn",
           "Broomfield County": "broomfield", "Douglas County": "castle rock|parker|highlands ranch|lone tree"},
    "ca": {"Orange County": "irvine|costa mesa|huntington beach|newport beach|anaheim|santa ana|orange|tustin|fullerton|garden grove|"
                            "westminster|fountain valley|laguna beach|laguna niguel|laguna hills|lake forest|mission viejo|aliso viejo|"
                            "san clemente|yorba linda|buena park|cypress|la habra|brea|placentia|seal beach|los alamitos|"
                            "rancho santa margarita|dana point|san juan capistrano",
           "Ventura County": "thousand oaks|simi valley|oxnard|ventura|camarillo|moorpark|newbury park",
           "Riverside County": "riverside|corona|moreno valley|temecula|murrieta|eastvale",
           "San Bernardino County": "ontario|rancho cucamonga|san bernardino|fontana|chino|chino hills|upland|redlands"},
    "ny": {"New York County": "new york|new york city|nyc|manhattan", "Kings County": "brooklyn",
           "Queens County": "queens|long island city|astoria|flushing|jamaica", "Bronx County": "bronx|the bronx",
           "Richmond County": "staten island"},
}
_STATE_ABBR = {"colorado": "co", "california": "ca", "new york": "ny"}


def county_of(city, state) -> str:
    """'Garfield County' for New Castle, CO; '' when the city is not in the table."""
    c = re.sub(r"[^a-z ]", "", str(city or "").lower()).strip()
    st = str(state or "").strip().lower().rstrip(".")
    st = _STATE_ABBR.get(st, st)
    if not c:
        return ""
    for county, towns in (_COUNTIES.get(st) or {}).items():
        if c in towns.split("|"):
            return county
    return "Los Angeles County" if st == "ca" and la_area(f"{c}, CA") else ""


OTHER_CO = re.compile(r"denver|boulder|front range|metro|colorado springs|fort collins|aurora|lakewood|littleton|golden|broomfield|"
                      r"longmont|westminster|arvada|centennial|castle rock|englewood", re.I)
FAMILY_RX = re.compile(r"(family|relatives?|spouse|partner|related).{0,40}(work|employ|at\b|with\b)|family members?|relatives?\b|"
                       r"(related|close personal).{0,40}(employee|officer|director|member)", re.I)
PRIOR_EMP_RX = re.compile(r"(ever|previously|formerly|currently)\W+(been\W+)?(employed|worked|working|contracted|interned)\W+(at|by|for|with)\b|"
                          r"(worked|employed|working)\W+(for|at|with|by)\W+.{0,60}(before|previously|prior|any other time|in the past|ever)", re.I)
YEARS_Q = re.compile(r"(\d+(?:\.\d+)?)\s*\+?\s*(?:or more\s*)?(?:years?|yrs?)\b|(?:at least|minimum(?: of)?|over|more than)\s*(\d+(?:\.\d+)?)\s*(?:years?|yrs?)", re.I)
_UNSET = object()

# (regex over "label question", fact keys in priority order, mode)
#   mode: None = normal | "choice" = only for option fields (select/radio/checkbox group) | "demo" = voluntary self-ID
_AI_Q = (r"\b(ai|a\.i\.|chatgpt|generative|artificial intelligence|llm)\b.{0,60}\b(use[ds]?|using|assist\w*|generat\w*|tools?|help\w*)\b|"
         r"\b(use[ds]?|using|assist\w*|help\w*)\b.{0,60}\b(ai|a\.i\.|chatgpt|generative|artificial intelligence|llm)\b")
def asked_sentence(low: str) -> str:
    """The sentence that asks: the last one ending in '?' ('Read carefully. This role requires X. Are you X?' -> 'Are you X?'),
    else the whole text."""
    t = re.sub(r"\b(u\.s\.a\.|u\.s\.|e\.g\.|i\.e\.|etc\.|inc\.|no\.|vs\.|st\.|dr\.|mr\.|ms\.|mrs\.)", lambda m: m.group(0).replace(".", ""),
               low or "", flags=re.I)                         # 'the U.S. without...' is one sentence, not two
    parts = [p.strip() for p in re.split(r"(?<=[.!?])\s+", t) if p.strip()]
    asks = [p for p in parts if p.endswith("?") or "?" in p]
    return asks[-1] if asks else (low or "")


_AUTH_Q = re.compile(r"authori[sz]ed|eligible to work|legally|right to work|able to (legally |lawfully )?work|permitted to work|lawfully", re.I)
_NEED_SPONSOR = re.compile(r"(will|do|would|does|might|may)\W+(you\W+)?(now\W+or\W+in\W+the\W+future\W+|currently\W+|ever\W+)?"
                           r"(require|need)\W+(\w+\W+){0,5}sponsor|(require|need)s?\W+(\w+\W+){0,3}sponsorship\W*\*?\W*$", re.I)


def work_auth_kind(low: str) -> str | None:
    """Which question this is: 'authorized_to_work_in_us' ('Are you legally authorized to work in the US without the need
    for sponsorship?' -> Yes) or 'requires_sponsorship_now_or_future' ('Will you now or in the future require sponsorship?'
    -> No). A sponsorship word in a preamble or after 'without' does not turn an authorization question into a sponsorship
    one (it was answered No: a rejection). None when it asks both at once or neither."""
    a = asked_sentence(low)
    # 'without (the need for / requiring / employer) sponsorship' is part of an authorization question, not a need
    a_need = re.sub(r"without\W+(\w+\W+){0,4}sponsorship", " ", a)
    auth, need = bool(_AUTH_Q.search(a)), bool(_NEED_SPONSOR.search(a_need))
    if auth and need:
        return None                      # 'Are you authorized, and will you require sponsorship?': two answers in one box
    if auth:
        return "authorized_to_work_in_us"
    if need or re.search(r"sponsor", a):
        return "requires_sponsorship_now_or_future"
    return None


# (2026-11-24: 'any option for how did you hear about is okay ... just infer a lot of these answers') an answer where any
# sensible choice will do: the choices in order of preference, then any real choice (submit.ANY). Only for questions where
# every choice is harmless: how you heard of the job, the kind of phone.
ANY_OK = "@any:"
# a question about your past ('Have you ever failed a drug test?', 'anything in your background we should know?'), as
# opposed to whether you would take a check or a test: never answered from a willingness fact or by inference
PAST_RX = re.compile(r"\bever\b|\bfail|refus|positive|result|reveal|conviction|criminal|anything|should know|\brecord|history|"
                     r"\bpast\b|previous|disclose", re.I)
HEAR_ANY = ANY_OK + "LinkedIn|Job Board|Indeed|Company Website|Website|Internet|Online|Glassdoor|Social Media|Search Engine|Google|Other"
PHONE_ANY = ANY_OK + "Mobile|Cell|iPhone|Smartphone|Personal|Home|Other"
PLACEHOLDER_OPT = re.compile(r"\W*(select( one| an option|\.\.\.)?|choose( one)?|please select.*|none selected|--+)\W*$", re.I)      # the unanswered state of a list

FIELD_RULES = [
    (r"first.?generation", ("first_generation",), "choice"),
    (_AI_Q, ("ai_use_disclosure",), "choice"),
    (r"preferred (first )?name|nickname", ("preferred_name", "first_name"), None),
    (r"middle (name|initial)", ("middle_name",), None),
    (r"first name|given name|forename", ("first_name",), None),
    (r"last name|surname|family name", ("last_name",), None),
    (r"^\W*(full |legal )?name\b|your name|legal name", ("full_name",), None),
    (r"e-?mail", ("email",), None),
    (r"phone|mobile|telephone|\bcell\b", ("phone",), None),
    (r"linkedin", ("linkedin",), None),
    (r"github", ("github",), None),
    (r"portfolio|website|personal (site|url)|\burl\b", ("website", "linkedin"), None),
    (r"most recent (company|employer)|previous (company|employer)|last (company|employer)", ("most_recent_company",), None),
    (r"most recent (job )?title|previous (job )?title|last (job )?title", ("most_recent_title",), None),
    (r"current (company|employer)|present employer", ("current_company",), None),
    (r"current (job )?title", ("current_title",), None),
    (r"street|mailing address|\baddress( line)?( 1)?\b", ("address_line1",), None),
    (r"zip|postal", ("zip",), None),
    (r"country of birth|birth country|place of birth|where (were you|are you) born", ("country_of_birth",), None),
    (r"country of (citizenship|origin)|nationality|citizen of which", ("country_of_citizenship",), None),
    (r"^\W*county\W*(of residence)?\W*\*?\W*$|\bcounty of residence\b|\b(what|which) county\b", ("county",), None),
    (r"^\W*(city|town|city ?/ ?town|city or town)\W*$", ("city",), None),
    (r"\bcity\b|where are you (located|based)|current location|\blocation\b|where do you (live|reside)", ("location_text", "city"), None),
    (r"\bstate\b|province|region", ("state",), None),
    (r"\bcountry\b", ("country",), None),
    (r"citizen or (lawful )?permanent resident|citizen.{0,25}permanent resident|permanent resident.{0,25}citizen|"
     r"u\.?s\.? person|protected individual|export control|\bitar\b", ("us_person",), None),
    (r"u\.?s\.? citizen|citizen of the (u|united)", ("us_citizen",), None),
    (r"sponsor", ("requires_sponsorship_now_or_future",), None),
    (r"citizenship|immigration status|work status|visa status|status in the (u|united)|type of (work )?(authorization|permit)",
     ("citizenship_status",), "demo"),
    (r"clearance", ("security_clearance",), None),
    (r"authori[sz]ed to work|legally (authorized|eligible|permitted)|eligible to work|right to work|work authori|"
     r"unrestricted|work in the (u\.?s|united states)|proof of (eligibility|work authori|identity)|verify.{0,30}(eligib|authori)", ("authorized_to_work_in_us",), None),
    (r"note-?taker|(record|transcri)\w* (of )?(the |our )?(interview|call|meeting)", ("ai_notetaker_consent",), "choice"),
    (r"plan on working from|payroll tax|state (do you|will you) (work|reside|live)", ("state",), None),
    (r"relocat", ("willing_to_relocate",), "loc"),
    (r"\btravel", ("willing_to_travel",), "travel"),
    (r"hybrid|on-?site|in-?office|in the office|in-?person|our offices?|anchor days?|days? ?(a|per|/) ?week|commut", ("open_to_onsite",), "loc"),
    (r"remote", ("open_to_remote",), "choice"),
    (r"start date|earliest.*start|available to start|notice period|when (can|could) you start|availability|next career move|when are you looking", ("earliest_start_date",), None),
    (r"salary|compensation|pay expectation|(desired|expected|target) (annual |yearly |base |hourly )?(pay|wage)|pay range|pay requirement|"
     r"annual pay|rate of pay|wage expectation|hourly (rate|wage|pay)|(desired|expected|target|minimum|acceptable|requested)\W+(\w+\W+){0,2}"
     r"(rate|wage)\b|pay rate(?! type)|rate expectation|rate per hour|per hour", ("salary_expectation",), "salary"),
    (r"(related|relative|friend|family).{0,60}(work|employ)|family members?|\brelatives?\b|know (anyone|someone|any)|current(ly)? employees?.{0,40}(know|refer)|have you been referred|were you referred", ("know_employee",), "choice"),
    (r"\bsms\b|text messag|text you|contact (you )?(by|via) text|consent to (receive )?texts?\b|\btexts? from", ("sms_consent",), "choice"),
    (r"referred by|referrer|referral (name|employee|code|email)|employee referral|name of (the )?(employee|person)", ("referral_name",), None),
    (r"how did you (hear|find|learn)|hear about (us|this|the)|where did you (hear|find|learn)|referral source", ("how_did_you_hear",), None),
    (r"(previously|ever|formerly) (been )?(employed|worked)|former employee|worked (for|at) .{0,40}before|"
     r"(ever|previously|formerly|currently)\W+(been\W+)?(employed|worked|working|contracted|interned)\W+(at|by|for|with)\b|"
     r"(worked|employed|working)\W+(for|at|with|by)\W+.{0,60}(before|previously|prior|any other time|in the past|ever)", ("previously_employed_here",), "choice"),
    (r"(current|former)( or (current|former))?\W+(\w+\W+){0,3}(employee|associate|team member|contractor)\b", ("previously_employed_here",), "choice"),
    (r"18 years|over 18|at least 18|legal age|age of 18", ("over_18",), None),
    (r"(currently|presently)\W+(a\W+)?(full.?time\W+|part.?time\W+)?(student|enrolled)|are you (a|an) (full.?time |part.?time )?student|"
     r"enrolled in (a |an )?(degree|school|college|university|program)", ("currently_student",), None),
    (r"(have|hold|completed|earned|obtained)\W+(a\W+|an\W+)?(bachelor|bs\b|b\.s\.|college degree|four.year degree|4.year degree|undergraduate degree)", ("has_bachelors_degree",), "choice"),
    (r"(have|hold|completed|earned|obtained)\W+(a\W+|an\W+)?(master|graduate degree|mba\b|phd|doctora|advanced degree)", ("has_graduate_degree",), "choice"),
    (r"(available|able|willing|open)\W+(to\W+)?work\W+(full.?time|40 hours|a full)", ("available_full_time",), "choice"),
    (r"essential (job )?functions|with or without (a )?(reasonable )?accommodation", ("can_perform_essential_functions",), "choice"),
    (r"(comfortable|able|thrive|enjoy|excel|experienced)\W.{0,40}(fast.?paced|deadline|multi-?task|dynamic environment|changing priorit|ambiguity|under pressure)", ("comfortable_general",), "choice"),
    (r"currently (employed|working)", ("currently_employed",), None),
    (r"contact .{0,30}employer", ("may_contact_employer",), None),
    # (2026-11-25) your history: never failed a drug test or a background check (these come first: 'Have you ever failed a drug
    # test?' must never be read as 'will you take one?')
    (r"(ever|previously|in the past)\W+(\w+\W+){0,4}(fail\w*|refus\w*|test(ed)? positive|positive (results?|tests?))\W+(\w+\W+){0,5}(drug|"
     r"alcohol|substance)|drug (test|screen)\w*\W+(\w+\W+){0,6}(fail|refus|positive)|(ever|previously)\W+(\w+\W+){0,4}positive\W+"
     r"(\w+\W+){0,2}(drug|alcohol|substance)", ("failed_drug_test",), None),
    (r"(ever|previously)\W+(\w+\W+){0,4}(fail\w*|did not pass|not pass\w*)\W+(\w+\W+){0,4}background|background (check|screen|investigation)"
     r"\w*\W+(\w+\W+){0,8}(fail|reveal|disqualif|adverse|negative)|anything (in|on) your background", ("failed_background_check",), None),
    (r"background (check|screen|investigation)|consent to .{0,30}(check|screening)", ("background_check_consent",), None),
    (r"drug (test|screen)", ("drug_test_consent",), None),
    (r"convict|felony|misdemeanor|criminal", ("criminal_conviction",), None),
    (r"driver'?s? licen[cs]e|valid driver", ("has_drivers_license",), None),
    (r"reliable transportation", ("reliable_transportation",), None),
    (r"speak spanish|spanish.{0,40}(fluen|proficien|speak|skills|language)|bilingual|language skills", ("speaks_spanish",), None),
    (r"languages? (do you )?(speak|spoken|proficien)|fluent in|(primary|native|first|main|preferred) (spoken |written )?language|"
     r"spoken languages?", ("languages",), None),
    (r"\bgpa\b|grade point", ("gpa",), None),
    (r"highest (level of )?(\w+ )?(education|degree)|level of (\w+ )?education|education level", ("education_level",), None),
    (r"\bschool type\b|type of (school|institution)", ("school_type",), None),
    (r"did you graduate|have you graduated|\bgraduated\?", ("graduated",), None),
    (r"\b(school|university|college|institution)\b", ("school",), None),
    (r"degree|diploma", ("degree",), None),
    (r"\bmajor\b|field of study|discipline", ("major",), None),
    (r"graduat", ("graduation_date",), None),
    (r"pronoun", ("pronouns",), "demo"),
    (r"transgender|\btrans\b", ("transgender",), "demo"),
    (r"gender identity|\bgender\b|\bsex\b", ("gender",), "demo"),
    (r"sexual orientation", ("sexual_orientation",), "demo"),
    (r"hispanic|latin[oax]", ("hispanic_latino",), "demo"),
    (r"\brace\b|ethnic", ("race_ethnicity",), "demo"),
    (r"veteran|military", ("veteran_status",), "demo"),
    (r"disabilit", ("disability_status",), "demo"),
]
FIELD_RULES = [(re.compile(p, re.I), k, m) for p, k, m in FIELD_RULES]

# Canonical self-ID values -> (option must-match regex, option must-NOT-match regex). Lets "not_veteran" pick
# "I am not a protected veteran" but never "I don't wish to answer".
_NOT_DECL = DECLINE.pattern + r"|answer|disclose"
DEMO_RX = {
    "gender": {"male": (r"\b(male|man)\b", _NOT_DECL + r"|female|woman|non-?binary|trans"),
               "female": (r"\b(female|woman)\b", _NOT_DECL + r"|non-?binary|trans")},
    "transgender": {"no": (r"^\s*no\b|cisgender|not transgender|do not identify", _NOT_DECL + r"|\byes\b")},
    "sexual_orientation": {"heterosexual": (r"hetero|straight", _NOT_DECL)},
    "veteran_status": {"not_veteran": (r"\bnot\b|^\s*no\b", _NOT_DECL + r"|identify as|\byes\b")},
    "disability_status": {"none": (r"\bno\b|do not have|don'?t have|not have|without", _NOT_DECL + r"|\byes\b")},
    "citizenship_status": {"permanent_resident": (r"permanent resident|green card|\blpr\b", r"non-?permanent|temporary")},
}
DEMO_TEXT = {"male": "Male", "female": "Female", "no": "No", "heterosexual": "Heterosexual", "not_veteran": "Not a protected veteran",
             "none": "No disability", "permanent_resident": "Lawful Permanent Resident"}


def _norm(s) -> str:
    return re.sub(r"\W+", " ", str(s)).strip().lower()


_MONTHS = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
_MONTH_NAMES = ["January", "February", "March", "April", "May", "June", "July", "August", "September", "October", "November", "December"]


def _terms(text: str) -> set[str]:
    return {w for w in re.findall(r"[a-z][a-z0-9+#.\-]{2,}", text.lower()) if w not in STOP}


_STATE_NAMES = {"AL": "Alabama", "AK": "Alaska", "AZ": "Arizona", "AR": "Arkansas", "CA": "California", "CO": "Colorado", "CT": "Connecticut",
                "DE": "Delaware", "DC": "District of Columbia", "FL": "Florida", "GA": "Georgia", "HI": "Hawaii", "ID": "Idaho", "IL": "Illinois",
                "IN": "Indiana", "IA": "Iowa", "KS": "Kansas", "KY": "Kentucky", "LA": "Louisiana", "ME": "Maine", "MD": "Maryland",
                "MA": "Massachusetts", "MI": "Michigan", "MN": "Minnesota", "MS": "Mississippi", "MO": "Missouri", "MT": "Montana",
                "NE": "Nebraska", "NV": "Nevada", "NH": "New Hampshire", "NJ": "New Jersey", "NM": "New Mexico", "NY": "New York",
                "NC": "North Carolina", "ND": "North Dakota", "OH": "Ohio", "OK": "Oklahoma", "OR": "Oregon", "PA": "Pennsylvania",
                "RI": "Rhode Island", "SC": "South Carolina", "SD": "South Dakota", "TN": "Tennessee", "TX": "Texas", "UT": "Utah",
                "VT": "Vermont", "VA": "Virginia", "WA": "Washington", "WV": "West Virginia", "WI": "Wisconsin", "WY": "Wyoming"}


def _group_id(f: dict) -> str:
    """Which question a tick-box belongs to: Workday's field id (formField-...) when it has one, else the question text.
    (On some Workday forms every box reads its own label as the question, so the text alone splits one list into many.)"""
    key = str(f.get("key") or "")
    return key if key.startswith("formField-") and not key.startswith("formField-preferredCheck") else (f.get("question") or f.get("label") or "")


_PLACE_OPT = re.compile(r"^\W*[A-Z][\w.'\- ]{1,40}(,\s*[A-Z]{2}\b|,\s*[A-Z][a-z]+)?\s*(\(.*\))?\W*$")


def pick_option(options: list[str], want) -> str | None:
    """Best option for a wanted value: exact, then leading word (Yes/No), then substring."""
    w = _norm(want)
    if not w:
        return None
    norm = [(_norm(o), o) for o in options]
    for n, o in norm:
        if n == w:
            return o
    first = w.split()[0]
    for n, o in norm:
        if n == first:
            return o
    for n, o in norm:
        if n.split() and n.split()[0] == first:
            return o
    for n, o in norm:
        if len(n) > 3 and (n in w or w in n):
            return o
    return None


# things you said the bot never gives (2026-10-18): a job that requires one is skipped
NEVER_GIVE_RX = re.compile(r"social security|\bssn\b|\bs\.s\.n\b|\bsat\b.{0,12}(score|result)|\b(sat|act)\s+score|\bact\b.{0,8}score|"
                           r"transcript|writing sample|sample of (your )?writing", re.I)
HUMAN_CHECK_RX = re.compile(r"not a robot|i'?m (a )?human|are you (a )?human|prove you|captcha|verify (that )?you are (a )?(human|person)|human verification", re.I)
NEG_Q_RX = re.compile(r"\b(are|do|does|did|is|will|would|can|could|have|has)\s+(you\s+|there\s+)?(not|n't)\b|\b(unable to|cannot|can't|cant|won't)\b|\b(are|is)\s+not\b", re.I)
NEG_TOPIC_RX = re.compile(r"authori[sz]|sponsor|eligible|legally|right to work|on-?site|in[- ]office|relocat|commut|reason\W.{0,30}(cannot|unable)", re.I)
# clauses that look like a negated question or a forbidden topic but are neither: 'such documents cannot be expired'
# (Cardinal Health's work-authorization question), 'please do not list your salary history' (Mizuho's pay-expectation
# question), 'including but not limited to'
_BENIGN_RX = re.compile(r"(including )?(but )?not limited to|not (just|only) limited to|"
                        r"(and )?(such |these |the |your )?(documents?|documentation|identification|ids?)\s+(cannot|can't|can not|must not|may not|"
                        r"should not)\s+be\s+expired|"
                        r"(please )?(do not|don't|you do not need to|no need to)\s+(list|include|provide|share|disclose|enter|state|give)\s+(us\s+)?"
                        r"(your\s+)?((current|prior|past|previous)(\s+or\s+(current|prior|past|previous))?\s+)?(salary|pay|wage|compensation)"
                        r"\s+history[^.?]*", re.I)


def _benign(low: str) -> str:
    return _BENIGN_RX.sub(" ", low)


# a race/ethnicity box names the applicant's answer: one pattern per answer, so 'American Indian' never ticks 'Black or African American'
RACE_KEYS = (r"hispanic|latin[oax]", r"american indian|alaska", r"black|african", r"hawaiian|pacific islander", r"\basian\b",
             r"\bwhite\b|caucasian", r"two or more|multi.?racial")
NOT_HISPANIC = re.compile(r"\(?\b(?:not|non)[- ](?:hispanic|latin[oax]+)(?: or (?:hispanic|latin[oax]+))?\)?")


def race_prefs(val) -> list[str]:
    """The race / ethnicity answers as RACE_KEYS patterns, in their order: 'A; B' means A where a form lists it, else B.
    Empty when nothing is set or the answer is to decline."""
    s = str(val or "")
    if not s.strip() or DECLINE.search(s):
        return []
    out = []
    for part in re.split(r";|\||/|,|\bthen\b|\belse\b|\bor if\b|\bif not\b|\botherwise\b", s, flags=re.I):
        part = NOT_HISPANIC.sub(" ", part.lower())
        for rx in RACE_KEYS:
            if re.search(rx, part) and rx not in out:
                out.append(rx)
    return out


def race_choice(prefs: list[str], opts: list[str], multi: bool = False) -> list[str]:
    """The listed choices that state the answers: a choice naming all of them, else the first answer that is listed, else
    the next. A choice that contradicts an answer is never taken (one marked 'Not Hispanic or Latino' when the answers
    include Hispanic or Latino). With a 'check all that apply' list, every listed answer."""
    if not prefs:
        return []
    hisp = RACE_KEYS[0] in prefs

    def says(o, rx):
        low = str(o).lower()
        if rx == RACE_KEYS[0]:
            return bool(re.search(rx, NOT_HISPANIC.sub(" ", low)))
        return bool(re.search(rx, low))

    def fits(o):
        low = str(o).lower()
        if hisp and NOT_HISPANIC.search(low):
            return False                       # '... (Not Hispanic or Latino)' contradicts an answer
        if DECLINE.search(low) or re.search(r"not (specified|listed|indicated)", low):
            return False
        named = [rx for rx in RACE_KEYS if says(o, rx)]
        return bool(named) and all(rx in prefs for rx in named)
    ok = [o for o in opts if fits(o)]
    both = [o for o in ok if sum(1 for rx in prefs if says(o, rx)) >= 2]
    if multi:
        got = both or [o for o in ok if any(says(o, rx) for rx in prefs)]
        return got
    if both:
        return both[:1]
    for rx in prefs:
        hit = [o for o in ok if says(o, rx)]
        if hit:
            return hit[:1]
    return []
# a group of post-government-service statements ('I am/was a political appointee', 'Served as contracting officer'…)
GOV_ROLE_RX = re.compile(
    r"post-?government|(prior|former|previous) government|government (official|employee|employment|position|service|role)s?|"
    r"for the (u\.?s\.? |federal )?government|on behalf of the government|federal (employee|employment|official|service)|"
    r"public official|appointee|procuring|contracting officer|source selection|senior employee|disclosure report|dod official|"
    r"military officer", re.I)


LANGUAGE_RX = re.compile(r"(arabic|bengali|cantonese|chinese|czech|danish|dutch|english|farsi|finnish|french|german|greek|hebrew|hindi|"
                         r"hungarian|indonesian|italian|japanese|korean|malay|mandarin|norwegian|persian|polish|portuguese|punjabi|"
                         r"romanian|russian|spanish|swahili|swedish|tagalog|thai|turkish|ukrainian|urdu|vietnamese)", re.I)


class Brain:
    def __init__(self, cfg: dict, profile: dict, base: Path | None = None, log=print):
        self.writer_out = False         # a question went unanswered only because the writer had no allowance (see main)
        self.cfg, self.profile, self._log, self._job = cfg, profile, log, None
        base = Path(base or ".")
        f = dict(cfg.get("facts", {}))
        f.setdefault("full_name", profile.get("name", ""))
        parts = f["full_name"].split()
        f.setdefault("first_name", parts[0] if parts else "")
        f.setdefault("last_name", " ".join(parts[1:]))
        if not f.get("location_text") and f.get("city"):
            f["location_text"] = ", ".join(x for x in (f.get("city"), f.get("state")) if x)
        if not f.get("county") and county_of(f.get("city"), f.get("state")):
            f["county"] = county_of(f.get("city"), f.get("state"))
        # (2026-11-24) everyday answers you said to just infer, used only where your private facts say nothing
        for k, v in (("how_did_you_hear", "LinkedIn"), ("phone_type", "Mobile"), ("phone_device", "iPhone"), ("can_lift_lbs", 50),
                     ("reliable_transportation", "Yes"), ("background_check_consent", "Yes"), ("drug_test_consent", "Yes")):
            if f.get(k) in (None, ""):
                f[k] = v
        gy = re.search(r"(19|20)\d\d", str(f.get("graduation_date") or ""))
        if f.get("currently_student") in (None, "") and gy and int(gy.group(0)) < date.today().year:
            f["currently_student"] = "No"                  # you graduated (May 2025): not a student now
        # an address copied from the LinkedIn app can carry an invisible direction mark (U+200E) that forms reject as
        # 'not a valid LinkedIn profile URL' (Jane Street, 8 applications): invisible characters are removed
        raw_li = re.sub(r"[\u200b-\u200f\u202a-\u202e\u2060\ufeff]|%E2%80%8[B-F]|%E2%80%A[A-E]|%E2%81%A0|%EF%BB%BF", "",
                        str(f.get("linkedin") or ""), flags=re.I)
        li = re.search(r"linkedin\.com/in/([A-Za-z0-9_%-]+)", raw_li, re.I)
        if li:           # forms accept the plain profile address only, not one with a page or tracking after the name
            f["linkedin"] = f"https://www.linkedin.com/in/{li.group(1)}"
        if f.get("school") and not f.get("school_type"):     # Paylocity's 'School Type' list: University / College / ...
            f["school_type"] = "University" if re.search(r"universit", str(f["school"]), re.I) else "College"
        gy = re.search(r"(19|20)\d\d", str(f.get("graduation_date") or ""))
        if gy and not f.get("graduated"):                   # 'Did you graduate?': yes once the graduation date has passed
            f["graduated"] = "Yes" if int(gy.group(0)) <= date.today().year else "No"
        if not f.get("date_of_birth") and os.environ.get("DATE_OF_BIRTH", "").strip():
            f["date_of_birth"] = os.environ["DATE_OF_BIRTH"].strip()     # kept in a GitHub secret, never in the public repository
        if os.environ.get("EEO_RACE", "").strip():
            # your race / ethnicity answers in order ('first choice; if that is not listed'), kept in a GitHub secret so they
            # never appear in the public repository or its logs
            f["race_ethnicity"] = os.environ["EEO_RACE"].strip()
        prefs = race_prefs(f.get("race_ethnicity"))
        if RACE_KEYS[0] in prefs and not f.get("hispanic_latino"):
            f["hispanic_latino"] = "Yes"
        self.facts = f
        self.sc = cfg.get("scoring", {})
        self.answers = [(re.compile(a["match"], re.I), a["answer"], bool(a.get("only_options")))
                        for a in cfg.get("answers", []) or []]
        self.skills_raw = [s.lower() for g in profile.get("skills", []) or [] for s in g["items"]]
        self.skills = [re.sub(r"\s*\(.*?\)", "", s.lower()).strip() for g in profile.get("skills", []) or [] for s in g["items"]]
        self.applied_before: set[str] = set()      # company slugs this bot already applied to (set by main from the database)
        self._refuse_unfinished_setup(base)
        w = cfg.get("writer", {}) or {}
        self.writer = Writer(cfg, profile, base) if w.get("enabled") else None
        if self.writer:
            log(self.writer.status_line())

    def _refuse_unfinished_setup(self, base: Path):
        """A hands-off bot must never send template placeholders to a real employer."""
        bad = []
        blobs = [("profile.yaml", json.dumps(self.profile, ensure_ascii=False)),
                 ("config.yaml answers", json.dumps(self.cfg.get("answers", []), ensure_ascii=False))]
        about = base / (self.cfg.get("writer", {}) or {}).get("about_file", "about_me.md")
        if about.exists():
            blobs.append(("about_me.md", about.read_text()))
        for label, blob in blobs:
            bad += [f"{label}: {m}" for m in re.findall(r"<[^<>\n]{2,80}>", blob)]
        if "example.com" in str(self.facts.get("email", "")) or not self.facts.get("email"):
            bad.append("config.yaml facts.email is still the example address")
        if bad:
            raise SystemExit("Finish your setup first. These still look like template placeholders:\n  - " + "\n  - ".join(bad[:12]))

    # ------------------------------------------------------------------ 1. score
    def score(self, job) -> tuple[int, str]:
        sc = self.sc
        title, desc, loc = level_title(job.title).lower(), job.description.lower(), norm_location(job.location)
        parts = []

        hits = sorted(((v, k) for k, v in (sc.get("title_keywords") or {}).items() if k.lower() in title), reverse=True)
        t = 0
        if hits:
            t = min(50, hits[0][0] + 5 * min(len(hits) - 1, 2))
            parts.append(f"title '{hits[0][1]}' +{t}")

        kw_hits = [(k, v) for k, v in (sc.get("keywords") or {}).items() if k.lower() in desc]
        d = min(sc.get("keyword_cap", 35), sum(v for _, v in kw_hits))
        if kw_hits:
            names = ", ".join(k for k, _ in sorted(kw_hits, key=lambda x: -x[1])[:4])
            parts.append(f"keywords [{names}] +{d}")

        bonus = 0
        remote_job = ("remote" in loc or str(job.extra.get("workplace", "")).lower() == "remote"
                      or remote_in_text(desc))
        tiers = sc.get("location_tiers") or {}
        if tiers:                                      # places in order of preference (settings.yaml scoring.location_tiers)
            hits = [(int(v), k) for k, v in tiers.items()
                    if (remote_job if k.lower() == "remote" else la_area(job.location) if k.lower() == "la area" else k.lower() in loc)]
            if hits:
                bonus, where = max(hits)
                parts.append(f"location '{where}' +{bonus}")
        else:
            for pref in sc.get("preferred_locations", []) or []:
                if pref.lower() in loc or (pref.lower() == "remote" and remote_job):
                    bonus = sc.get("location_bonus", 10)
                    parts.append(f"location '{pref}' +{bonus}")
                    break

        pen = 0
        for k, v in (sc.get("negative_keywords") or {}).items():
            if k.lower() in desc or k.lower() in title:
                pen += v
                parts.append(f"'{k}' {v}")
        pen = max(pen, -50)

        # entry-level wording up, senior wording down (title only)
        adj = 0
        for k, v in (sc.get("title_adjust") or {}).items():
            if re.search(r"(?<![a-z])" + re.escape(k.lower()) + r"(?![a-z])", title):
                adj += v
        adj = max(-30, min(15, adj))
        if adj:
            parts.append(f"title level {adj:+d}")

        ceiling = None
        pay = self._pay(job)
        if pay:
            floor = sc.get("salary_floor")
            if floor and pay[1] < floor:
                pen -= 40
                parts.append(f"pay tops out near ${pay[1]:,.0f} (below your ${floor:,} floor) -40")
            elif pay[1] >= sc.get("salary_target", 0) * 0.93:
                pen += 5
                parts.append(f"pay up to ${pay[1]:,.0f} +5")
            hard_pay = sc.get("pay_min_ceiling", 115000)
            if hard_pay and pay[0] >= hard_pay:
                ceiling = 25
                parts.append(f"pay starts at ${pay[0]:,.0f}, far above your target (senior role) = skip")

        yrs = self._years_required(desc)
        ypen = 0
        max_y = sc.get("max_years_experience")
        if yrs and max_y is not None and yrs > max_y:
            ypen = -min(40, 12 * (yrs - max_y))
            parts.append(f"asks {yrs}+ yrs {ypen}")
        hard_y = sc.get("max_years_hard", 6)
        if hard_y and yrs >= hard_y:
            ceiling = 20
            parts.append(f"needs {yrs}+ years = skip")

        total = max(0, min(100, t + d + bonus + pen + ypen + adj))
        if ceiling is not None:
            total = min(total, ceiling)
        return total, "; ".join(parts) or "no keyword matches"

    @staticmethod
    def _pay(job):
        """(low, high) annual pay from the posting text, or None. Ignores hourly figures and huge numbers."""
        text = job.description + " " + str(job.extra.get("comp") or "")
        vals = []
        for m in re.finditer(r"\$\s?(\d{1,3}(?:,\d{3})+|\d{2,3}(?:\.\d+)?\s?[kK]\b|\d{5,6})(?![\d,])", text):
            raw = m.group(1).replace(",", "").replace(" ", "")
            v = float(raw[:-1]) * 1000 if raw[-1] in "kK" else float(raw)
            if 30000 <= v <= 500000:
                vals.append(v)
        return (min(vals), max(vals)) if vals else None

    @staticmethod
    def _years_required(desc: str) -> int:
        found = []
        for m in re.finditer(r"(\d{1,2})\s*\+?\s*(?:-\s*\d{1,2}\s*)?(?:years?|yrs)[^.\n]{0,40}experience", desc):
            found.append(int(m.group(1)))
        for m in re.finditer(r"experience[^.\n]{0,25}?(\d{1,2})\s*\+?\s*(?:years?|yrs)", desc):
            found.append(int(m.group(1)))
        found = [y for y in found if 1 <= y <= 15]
        return max(found) if found else 0

    # ------------------------------------------------------------------ 2. tailor
    def _rel(self, text: str, keywords: list[str], jd_terms: set[str], jd_lower: str) -> float:
        s = len(_terms(text) & jd_terms)
        s += 3 * sum(1 for k in keywords if k.lower() in jd_lower)
        return s

    @staticmethod
    def _bullet(b):
        return (b, []) if isinstance(b, str) else (b["text"], b.get("keywords", []) or [])

    def tailor(self, job) -> tuple[str, str]:
        p = self.profile
        jd_lower = (job.title + "\n" + job.description).lower()
        jd_terms = _terms(job.title + " " + job.description)
        max_b = self.cfg.get("resume", {}).get("max_bullets_per_role", 4)
        L = [f"# {p['name']}", p.get("contact_line", ""), ""]

        summary = p.get("summary", "")
        best = -1
        for v in p.get("summary_variants", []) or []:
            r = self._rel(v["text"], v.get("keywords", []), jd_terms, jd_lower)
            if r > best and r > 0:
                best, summary = r, v["text"]
        if summary:
            L += ["## Summary", " ".join(str(summary).split()), ""]

        top_bullets = []

        def emit(item, head):
            ranked = []
            for i, b in enumerate(item.get("bullets", [])):
                text, kws = self._bullet(b)
                ranked.append((self._rel(text, kws, jd_terms, jd_lower), -i, text))
            ranked.sort(reverse=True)
            keep = ranked[: item.get("max_bullets", max_b)]
            top_bullets.extend((r, t) for r, _, t in keep)
            L.append(head)
            if item.get("url"):
                L.append(item["url"])
            L.extend(f"- {t}" for _, _, t in keep)
            L.append("")

        L.append("## Experience")
        for role in p.get("experience", []):
            head = f"### {role['title']}, {role['company']}"
            if role.get("location"):
                head += f" — {role['location']}"
            emit(role, f"{head} · {role.get('dates', '')}".rstrip(" ·"))
        if p.get("projects"):
            L.append("## Projects")
            for pr in p["projects"]:
                head = f"### {pr['name']}" + (f" — {pr['tagline']}" if pr.get("tagline") else "")
                emit(pr, f"{head} · {pr.get('dates', '')}".rstrip(" ·"))

        if p.get("education"):
            L.append("## Education")
            for e in p["education"]:
                L.append(f"### {e['degree']}, {e['school']} · {e.get('date', '')}".rstrip(" ·"))
                L += [f"- {b}" for b in e.get("bullets", [])[:3]] + [""]

        matched_skills = []
        if p.get("skills"):
            L.append("## Skills")
            for g in p["skills"]:
                items = g["items"]
                ordered = sorted(items, key=lambda s: (0 if s.lower() in jd_lower else 1))
                matched_skills += [s for s in items if s.lower() in jd_lower]
                L.append(f"**{g['group']}:** {', '.join(ordered)}  ")
            L.append("")

        self._lazy = (top_bullets, matched_skills)     # kept so a letter can be written later IF a form requires one
        self._letters = getattr(self, "_letters", {})
        return "\n".join(L).strip() + "\n", ""

    def lazy_letter(self, job, required: bool = False) -> str | None:
        """A full one-page letter from the writer, written only for forms that ask for one. When the writer can't produce
        one: an optional letter is left out (None); a REQUIRED one gets your standard full-length letter from config.yaml
        (cover_letter_template), so the application still goes in."""
        if job.key in self._letters:
            return self._letters[job.key]
        letter = None
        if self.writer and self.writer.ready() and (self.cfg.get("writer", {}) or {}).get("cover_letter", True):
            try:
                letter = self.writer.cover_letter(job, self._company_name(job), self._log)
            except WriterUnavailable as e:
                self._log(f"      writer unavailable for cover letter ({str(e)[:80]})")
        if not letter and required:
            letter = self.template_letter(job)
            if letter:
                self._log("      (used your standard cover letter: this form requires one and the writer couldn't write it)")
        if not letter:
            if required:
                # a required letter that no free model could write this time (a provider down, a day's allowance used up):
                # the job waits in the queue for the next try instead of being dropped (Atari, 2026-11-24)
                self.writer_out = True
            return None
        self._letters[job.key] = letter.strip() + "\n"
        return self._letters[job.key]

    def template_letter(self, job) -> str | None:
        tpl = (self.cfg.get("cover_letter_template") or "").strip()
        if not tpl:
            return None
        return tpl.format_map(_Safe(dict(company=self._company_name(job), role=level_title(job.title).strip() or "open",
                                         name=self.facts.get("full_name", ""), first_name=self.facts.get("first_name", "")))).strip()

    def _company_name(self, job) -> str:
        names = self.cfg.get("company_names", {}) or {}
        if getattr(job, "extra", None) and job.extra.get("company_name"):
            return job.extra["company_name"]
        if names.get(job.company):
            return names[job.company]
        if not hasattr(self, "_wd_names"):          # Workday boards carry their display name: 'wf/wd1/WellsFargoJobs/Wells Fargo'
            self._wd_names = {}
            for spec in ((self.cfg.get("companies") or {}).get("workday") or []):
                parts = str(spec).split("/")
                if len(parts) > 3 and parts[3].strip():
                    self._wd_names.setdefault(parts[0].lower(), parts[3].strip())
        got = self._wd_names.get(str(job.company).lower())
        if got:
            return got
        name = re.sub(r"[-_]+", " ", job.company).strip()
        return name.title() if name.islower() or name.isupper() else name

    def _letter(self, job, top_bullets, matched_skills) -> str:
        p, f = self.profile, self.facts
        tpl = p.get("cover_letter") or DEFAULT_LETTER
        top = [t for _, t in sorted(top_bullets, key=lambda x: -x[0])]
        h = (top + ["", ""])[:2]
        skills = ", ".join(dict.fromkeys(matched_skills[:4])) or ", ".join(
            (p.get("skills") or [{"items": []}])[0]["items"][:3])
        mapping = dict(company=self._company_name(job), role=job.title, name=f["full_name"],
                       first_name=f["first_name"], skills=skills, h1=h[0].rstrip("."), h2=h[1].rstrip("."))
        out = tpl.format_map(_Safe(mapping))
        return re.sub(r"\n[•-] *\n", "\n", out).strip() + "\n"

    # ------------------------------------------------------------------ 3. answer forms
    def map_fields(self, job, fields: list[dict], cover_letter: str) -> dict:
        self._job = job
        answers, missing = {}, []
        ctx = dict(company=self._company_name(job), role=job.title, today=date.today().strftime("%m/%d/%Y"))
        exp_vals = self._experience_answers(fields)          # Workday 'My Experience': your real jobs, never the one applied to
        exp_vals.update(self._education_years(fields))       # ...and the first and last year of your degree
        # Workday lists the boxes of one question one by one ('None of the above.'): each box can see what its group is about
        self._siblings = {}
        self._sib_labels = {}
        self._group_n = {}
        self._all_boxes = " | ".join(str(fld.get("label", "")).lower() for fld in fields if fld.get("kind") == "checkbox_single")
        for fld in fields:
            if fld.get("kind") == "checkbox_single" and fld.get("question"):
                self._siblings[fld["question"]] = self._siblings.get(fld["question"], "") + " " + str(fld.get("label", "")).lower()
                self._sib_labels.setdefault(fld["question"], []).append(str(fld.get("label", "")).lower().strip())
            if fld.get("kind") == "checkbox_single":
                g = _group_id(fld)
                self._group_n[g] = self._group_n.get(g, 0) + 1
        for fld in fields:
            if fld["id"] in exp_vals:
                if exp_vals[fld["id"]] is not None:
                    answers[fld["id"]] = exp_vals[fld["id"]]
                continue
            val = self._answer(fld, cover_letter, ctx)
            if val is None and fld.get("required"):
                val = self._plain(fld)
            if val is None and fld.get("required"):
                val = self._llm_fill(fld)
            if val is None:
                if fld.get("required"):
                    missing.append(fld["id"])
            else:
                answers[fld["id"]] = val
        self._pick_in_groups(fields, answers, missing)
        self._place_resume(fields, answers, missing)
        return {"answers": answers, "unanswerable_required": missing}

    _NONE_OPT = re.compile(r"\W*(none( of (these|the above|them))?|n/?a\b.*|not applicable|no(ne)? apply|i am not|not a (citizen|national)\b.*)\W*$", re.I)

    def _pick_in_groups(self, fields: list, answers: dict, missing: list):
        """A required question shown as a group of tick boxes ('select all that apply') where no box was ticked: one box
        per question was left for you and the application was dropped (about 100 of them from 2026-10-07 to 10-13). For the
        kinds of groups below one choice is plainly true for you; any other group stays as it is.
          - lists of things to rule out (countries under sanctions, 'employed by the government / served in the military /
            none of these'): the 'none' box
          - shifts and schedule: the daytime box; contact preference: email (and text, which you allowed)
          - 'what attracted you to us': career advancement; where you would work: the arrangements you are open to"""
        groups: dict = {}
        for f in fields:
            if f.get("kind") == "checkbox_single" and (f.get("question") or _group_id(f).startswith("formField-")):
                groups.setdefault(_group_id(f), []).append(f)
        for gid, members in groups.items():
            q = next((m.get("question") for m in members if m.get("question") and m.get("question") != m.get("label")), None) \
                or members[0].get("question") or ""
            if len(members) > 1 and all((m.get("question") or "") == (m.get("label") or "") for m in members):
                q = "Please select the options that apply: " + "; ".join(str(m.get("label", "")) for m in members)[:300]
            if not any(m.get("required") or m["id"] in missing for m in members):
                continue
            if len(members) < 2 and not re.fullmatch(r"\W*(yes|i agree|agree|i accept|accept|i consent|consent|confirm|acknowledge/confirm|i acknowledge)\W*\*?\W*",
                                                       str(members[0].get("label", "")), re.I):
                continue
            if any(answers.get(m["id"]) is True for m in members):
                continue                                   # something is ticked already
            low = q.lower()
            lab = {m["id"]: re.sub(r"[*\u2731]", "", str(m.get("label", ""))).strip() for m in members}
            demo = next((k for k, rx in (("race_ethnicity", r"\brace\b|ethnicit"), ("gender", r"\bgender\b|\bsex\b"),
                                         ("veteran_status", r"veteran"), ("disability_status", r"disabilit")) if re.search(rx, low)), None)
            if demo and not LEGAL_RX.search(low):
                # self-identification shown as tick boxes: the answer you set in config.yaml, else 'decline to answer'
                got = self._demo_option(demo, self.facts.get(demo), list(lab.values()), "checkbox_group")
                if got:
                    for i, t in lab.items():
                        if t in got:
                            answers[i] = True
                    gone = {m["id"] for m in members}
                    missing[:] = [i for i in missing if i not in gone]
                    self._log(f"      (self-identification {q[:50]!r}: answered with your saved choice)")   # (the choice itself stays out of the public log)
                continue
            no_lic = [i for i, t in lab.items() if re.search(r"\bi (do not|don.t) (currently )?(possess|have|hold)( any)?\b|^\W*none\b", t, re.I)]
            if no_lic and str(self.facts.get("certifications") or "").strip().lower() in ("none", "no") and \
                    any(re.search(r"\bseries \d+|\bsie\b|finra|licen[cs]e|certif|\bcpa\b|\bcfp\b", t, re.I) for t in lab.values()):
                # a list of licenses or certifications with 'I do not possess any FINRA licenses': you hold none
                for i in no_lic[:1]:
                    answers[i] = True
                gone = {m["id"] for m in members}
                missing[:] = [i for i in missing if i not in gone]
                self._log(f"      (ticked {lab[no_lic[0]][:50]!r}: you hold no licenses or certifications)")
                continue
            if HUMAN_CHECK_RX.search(low) or LEGAL_RX.search(low) or AI_POLICY_RX.search(low) or QUALIFY_CERT_RX.search(low) \
                    or self._NEVER_GUESS.search(_benign(low)):
                continue
            pick: list = []
            nones = [i for i, t in lab.items() if self._NONE_OPT.fullmatch(t)]
            if re.search(r"shift|schedule|hours|availab|days?\b|times? (of|you)|work (on|during)", low):
                pick = [i for i, t in lab.items() if re.fullmatch(r"(days?|day shift|daytime|mornings?|first( shift)?|weekdays?|"
                                                                 r"full[- ]?time|monday ?- ?friday|mon(day)?|tue(s(day)?)?|wed(nesday)?|"
                                                                 r"thu(rs(day)?)?|fri(day)?|1st( shift)?|first shift|day shift)", t.strip(" *"), re.I)]
                if pick and (((getattr(self, "cfg", None) or {}).get("confirmed") or {}).get("weekends")):   # weekends too, where you said so
                    pick += [i for i, t in lab.items() if re.fullmatch(r"(sat(urday)?|sun(day)?|weekends?)", t.strip(" *"), re.I)]
            elif re.search(r"contact|reach you|communicat|prefer.{0,20}(email|phone|text)", low):
                sms = re.match(r"y", str(self.facts.get("sms_consent", "")), re.I)
                pick = [i for i, t in lab.items() if re.search(r"e-?mail", t, re.I) or (sms and re.search(r"\btext|\bsms", t, re.I))]
            elif re.search(r"attract|interest(s|ed)? you|drew you|brings you|why .{0,30}(us|company|join)|motivat", low):
                pick = [i for i, t in lab.items() if re.search(r"career (advancement|growth|development)|growth|advancement", t, re.I)][:1]
            elif re.search(r"work (arrangement|environment|setting|location)|in[- ]person|hybrid|remote", " ".join(lab.values()).lower()) \
                    and not nones:
                ok_on = str(self.facts.get("open_to_onsite", "yes")).lower().startswith("y")
                ok_re = str(self.facts.get("open_to_remote", "yes")).lower().startswith("y")
                pick = [i for i, t in lab.items() if (re.search(r"remote|virtual", t, re.I) and ok_re)
                        or (re.search(r"hybrid|in[- ]?person|on-?site|office", t, re.I) and ok_on)]
            elif nones and re.search(r"citizen|national|countr|employed by|served|military|government|relative|apply to you|"
                                     r"any of the following|following (apply|statements)|affiliat|sanction|embargo|export|clearance", low):
                pick = nones[:1]                           # (a security clearance list: you hold none)
            elif any(re.search(r"full[- ]?time|^\W*(regular|permanent)\b", t, re.I) for t in lab.values()) and \
                    (re.search(r"(type|kind) of (employment|position|job|work)|employment type|seeking|looking for|interested in|desired", low)
                     or sum(bool(re.search(r"full[- ]?time|part[- ]?time|temporary|seasonal|contract|per diem|intern", t, re.I))
                            for t in lab.values()) >= 2):
                from . import level as _lvl                # the kind of job you want: regular full-time (and temp/contract-to-hire)
                pick = [i for i, t in lab.items() if re.search(r"full[- ]?time|permanent|regular", t, re.I) and not re.search(r"part", t, re.I)
                        or (_lvl.ALLOW_CONTRACT and re.search(r"contract[- ]to[- ](hire|perm)|temp(orary)?[- ]to[- ](hire|perm)", t, re.I))]
            elif (re.search(r"locat|office|cit(y|ies)|where .{0,30}work|site", low) and not re.search(r"relocat", low)) or \
                    (len(lab) >= 4 and sum(bool(_PLACE_OPT.match(t)) and len(t) < 45 for t in lab.values()) >= 0.8 * len(lab)
                     and self._place_options(list(lab.values()))):
                # where you would work (also a list that is only places, its question lost): your places
                got = self._place_options(list(lab.values()))
                pick = [i for i, t in lab.items() if t in got]
            elif any(re.search(r"career (advancement|growth|development)", t, re.I) for t in lab.values()) and \
                    not re.search(r"relocat|which of the following (apply|describe)", low):
                pick = [i for i, t in lab.items() if re.search(r"career (advancement|growth|development)", t, re.I)][:1]
            elif re.search(r"\byes\b", " ".join(lab.values()).lower()) and any(re.match(r"\W*no\b", t, re.I) for t in lab.values()) or \
                    re.search(r"relocat", low) or len(members) == 1:
                # Yes / No (or a relocation list) drawn as tick boxes: answered like the same question with buttons
                opts_q = list(lab.values()) if len(members) > 1 else ["Yes", "No"]
                pseudo = {"id": "grp", "kind": "radio", "label": q, "options": opts_q, "required": True}
                try:
                    job0 = getattr(self, "_job", None)
                    ctx = dict(company=self._company_name(job0) if job0 else "", role=getattr(job0, "title", ""),
                               today=date.today().strftime("%m/%d/%Y"))
                    val = self._answer(pseudo, "", ctx)
                    if val is None:
                        val = self._plain(pseudo)
                    if val is None:
                        val = self._llm_fill(pseudo)
                except Exception:
                    val = None
                val = val[0] if isinstance(val, list) and val else val
                if isinstance(val, str):
                    if len(members) == 1:
                        pick = [members[0]["id"]] if re.match(r"\W*yes\b", val, re.I) else []
                    else:
                        pick = [i for i, t in lab.items() if t == val][:1]
            if not pick:
                continue
            for i in pick:
                answers[i] = True
            gone = {m["id"] for m in members}
            missing[:] = [i for i in missing if i not in gone]
            self._log(f"      (ticked {', '.join(lab[i] for i in pick)[:80]} for {q[:70]!r})")

    # Things an employer asks every applicant to rule out. None of them is true of you (a recent graduate with no public
    # office, no ties to the employer and no military programme), so a required Yes/No question about one is answered No.
    _NOT_ME = re.compile(
        r"\belected\b|appointed (position|official|office)|public (office|official)|government (official|entity|position|employee|agency)|"
        r"politically exposed|skillbridge|conflict of interest|"
        r"interaction with .{1,60} in your (current|previous|prior|most recent) (role|position|job)|"
        r"contracts? with your (organi[sz]ation|employer|company)|"
        r"(relatives?|family members?|related to|spouse|domestic partner).{0,80}(work|employ)|"
        r"(debarred|excluded|sanctioned|suspended).{0,80}(federal|government|program|health ?care)", re.I)

    def _sms_answer(self, f: dict):
        """_UNSET unless this is a question about texting you and you said no to SMS contact (facts.sms_consent): then an
        optional box stays unticked (None) and a list gets its 'No' / 'do not' choice or email. Only when the form makes the
        consent itself mandatory (a required box, or a required list with no way to decline) is it given, so the job is
        not lost over it (your rule, 2026-10-27)."""
        if str(self.facts.get("sms_consent", "")).strip().lower()[:1] not in ("n", "f"):
            return _UNSET
        text = f"{f.get('label', '')} {f.get('question', '')}"
        if not SMS_RX.search(text):
            return _UNSET
        if f.get("kind") == "checkbox_single":
            return True if f.get("required") else None
        opts = [o for o in (f.get("options") or []) if not PLACEHOLDER_OPT.fullmatch(str(o))]
        no = next((o for o in opts if re.match(r"\W*(no\b|i do not|i don.t|do not|don.t|decline|opt[- ]?out|not )", str(o), re.I)), None)
        if no:
            return [no] if f.get("kind") == "checkbox_group" else no
        mail = next((o for o in opts if re.search(r"e-?mail", str(o), re.I) and not SMS_RX.search(str(o)) and not re.search(r"\btext", str(o), re.I)), None)
        if mail:                                   # 'how should we contact you': email, never text
            return [mail] if f.get("kind") == "checkbox_group" else mail
        if f.get("required") and opts:             # no way to decline and an answer is required: the agreeing choice
            yes = next((o for o in opts if re.match(r"\W*(yes\b|i agree|agree|i consent|consent|i accept|accept|i understand)", str(o), re.I)), None)
            if yes:
                return [yes] if f.get("kind") == "checkbox_group" else yes
        return None

    def _plain(self, f: dict):
        """Required questions with one plain true answer that the rules above did not reach (seen on real Workday forms).
        Only for a Yes/No list, a relocation list or a date; never a waiver, a certification or a demographic question."""
        if (sms := self._sms_answer(f)) is not _UNSET:
            return sms
        kind = f["kind"]
        low = f"{f.get('label', '')} {f.get('question', '')}".strip().lower()
        opts = [o for o in (f.get("options") or []) if not re.match(r"\s*(select|choose|--)", o, re.I)]
        if not low or HUMAN_CHECK_RX.search(low) or LEGAL_RX.search(low) or AI_POLICY_RX.search(low) or QUALIFY_CERT_RX.search(low) \
                or self._NEVER_GUESS.search(_benign(low)):
            return None
        if kind == "wddate" and re.search(r"graduat", low):
            return self._grad_date()                   # 'anticipated graduation date': the date you did graduate
        if kind not in ("select", "radio", "combobox") or not opts:
            return None
        yes_no = {_norm(o) for o in opts} <= {"yes", "no"} and len(opts) == 2
        if re.search(r"relocat", low):
            if self._location_ok(low):                 # the job is in a place you said yes to (or remote)
                return pick_option(opts, "Yes")
            return pick_option(opts, "No")
        if re.search(r"(able|willing) to (meet|work|commute|comply with).{0,60}(location|on-?site|in[- ]office|hybrid|schedule) requirement|"
                     r"meet the location requirement", low) and yes_no:
            return pick_option(opts, "Yes") if self._location_ok(low) else None
        if yes_no and self._NOT_ME.search(low):
            return pick_option(opts, "No")
        if re.match(r"\W*(degree|degree type|level of degree)\W*\*?\W*$", low):
            deg = str(self.facts.get("degree") or "")
            if re.search(r"b\.?\s?s\.?\b|bachelor of science", deg, re.I):
                return next((o for o in opts if re.match(r"\W*(b\.?s\.?|bachelor of science|bachelor.?s( degree)?)\W*$", o, re.I)), None) \
                    or next((o for o in opts if re.search(r"bachelor", o, re.I)), None)
        return None

    _START_RX = re.compile(r"when (can|could|would) you (start|begin)|(available|earliest|desired|expected|preferred|anticipated)\W+(\w+\W+){0,3}(start|begin)|"
                           r"\bstart date\b|date (you )?(are |is )?available|available to start", re.I)

    def _confirmed(self, f, text, low, kind, opts, has_opts):
        """Answers the applicant confirmed in chat (config.yaml `confirmed:`): start date, availability, shifts, licences, languages, phone type,
        relocation, export-control status, previous employers, restrictive agreements, and skill-level yes/no questions taken from the résumé.
        Returns _UNSET when the question is none of these, so every other rule still applies."""
        from datetime import date, timedelta
        c = self.cfg.get("confirmed") or {}
        if not c:
            return _UNSET
        q = low[:240]
        real = [o for o in opts if not re.match(r"\W*(select|choose|--)", o, re.I)]
        yn = bool(real) and {_norm(o) for o in real} <= {"yes", "no"}

        def pick(*pats, avoid=None):
            for pat in pats:
                for o in real:
                    if re.search(pat, o, re.I) and not (avoid and re.search(avoid, o, re.I)):
                        return o
            return None

        def out(val):
            if val is None:
                return _UNSET
            return [val] if kind == "checkbox_group" else val

        if kind in ("text", "textarea") and re.search(r"(if you answered no|if no).{0,80}(describe|explain).{0,60}functions that cannot", q):
            return "N/A"
        if kind in ("text", "textarea") and re.search(r"if yes.{0,60}(describe|explain|nature|details)|nature of the restriction", q) \
                and re.search(r"restriction|non-?compet|agreement|obligation|contract", q) and c.get("non_compete") == "none":
            return "N/A"
        if not has_opts and self._START_RX.search(q) and kind in ("wddate", "date", "text"):
            d = date.today() + timedelta(days=int(c.get("start_in_days", 7)))        # a week after the day the application is sent
            return d.strftime("%m/%d/%Y") if kind in ("wddate", "date") else f"{d.strftime('%B')} {d.day}, {d.year}"
        if kind in ("text", "textarea") and c.get("llm_proficiency") and re.search(
                r"(llm|ai[- ]native|generative ai).{0,70}(tools?|apis?|proficien)|proficien.{0,40}(llm|ai tools)", q):
            return str(c["llm_proficiency"])
        if kind == "checkbox_single":
            lab = (f.get("label") or "").lower().strip(" *:✱")        # the box's own label (Workday adds the group's question to `low`)
            fluent = [str(x).lower() for x in c.get("languages_fluent") or []]
            if fluent and LANGUAGE_RX.fullmatch(lab) and re.search(r"\blanguages?\b", q):
                return True if lab in fluent else ""     # one box per language: tick the ones you speak fluently
            if re.fullmatch(r"full[- ]?time", lab):
                return True if c.get("job_type") == "full-time" else ""
            if re.fullmatch(r"part[- ]?time", lab):
                return "" if c.get("job_type") == "full-time" else True
            if re.fullmatch(r"available to work overtime", lab):
                return True if c.get("overtime") else ""
            if re.fullmatch(r"available to work weekends", lab):
                return True if c.get("weekends") else ""
            if re.match(r"looking to relocate to|willing to relocate to", lab):
                return True if c.get("willing_to_relocate_anywhere") else ""
            if re.match(r"based in .{2,40}$|based elsewhere", lab):
                return ""
            return _UNSET
        if not (has_opts and real):
            return _UNSET
        if re.search(r"\bshifts?\b", q) and not yn and c.get("shift"):
            return out(pick(r"morning", r"first", r"\bday\b", r"open to (any|either)"))
        if yn and re.search(r"finra|series (6|7|63|65)|national provider|\bnpi\b|(active|expired|current|hold).{0,20}licen[sc]e|licen[sc]es? (or|and) certif|"
                            r"professional (licen|certif)", q) and c.get("licenses") == "none":
            return out(pick(r"^no\b"))
        if yn and re.search(r"non-?compet|non-?solicit|restrictive covenant|obligat(ed|ions?)\W+(\w+\W+){0,12}(previous|former|prior|current)\W+(\w+\W+){0,3}employer|"
                            r"agreement with (a |any )?(current|former|previous)", q) and not re.search(r"\bsign\b|willing to|will you", q) \
                and c.get("non_compete") == "none":
            return out(pick(r"^no\b"))
        who = re.search(r"(?:employee|employed|worked|work|contractor|employment)\s+(?:for|at|by|with|of)\s+(?:the\s+)?([A-Z][\w&'.-]*(?:\s+[A-Z][\w&'.-]*){0,3})", text)
        if who and re.search(r"(ever|previously|formerly|past)|have you (worked|been)", q):
            name = _norm(who.group(1))
            mine = [e.get("company", "") for e in (self.profile.get("experience") or [])] + list(c.get("prior_employers") or [])
            yes = any(name and (name in _norm(m) or _norm(m) in name) for m in mine if m)
            got = pick(r"previous employee|former employee|^yes\b") if yes else pick(r"^no\b|never|not (a |an )?(previous|former)|have not")
            return out(got)
        if re.search(r"itar|export (control|compliance)|u\.?s\.? person", q) and c.get("us_person"):
            if yn:
                return out(pick(r"^yes\b"))
            return out(pick(r"permanent resident|lawful permanent", r"currently a .{0,3}u\.?s\.? person", r"^u\.?s\.? person", avoid=r"\bnot\b|foreign"))
        if re.search(r"phone (device )?type|device type", q) and c.get("phone_type"):
            return out(pick(r"mobile|cell", r"personal (primary|mobile|cell)", r"^\W*personal\b", avoid=r"business|work|office"))
        if re.search(r"time ?zone", q) and c.get("timezone"):
            tz = str(c["timezone"])
            return out(pick(r"\b" + re.escape(tz) + r"\b", {"MST": r"mountain"}.get(tz, r"$^")))
        if re.search(r"languages?\W+(\w+\W+){0,6}(speak|fluent|proficien)|^\W*language\W*$", q) and c.get("languages_fluent"):
            langs = [str(x) for x in c["languages_fluent"]]
            if kind == "checkbox_group":
                got = [o for o in real if any(re.fullmatch(r"\W*" + re.escape(l) + r"\W*", o, re.I) for l in langs)]
                return got or _UNSET
            return out(pick(r"^english$"))
        if yn and re.search(r"gpa", q):
            m = re.search(r"(\d(?:\.\d+)?)\s*(or higher|or above|\+|or better)", q)
            try:
                gpa = float(self._fact(("gpa",)))
            except (TypeError, ValueError):
                gpa = None
            if m and gpa is not None:
                return out(pick(r"^yes\b") if gpa >= float(m.group(1)) else pick(r"^no\b"))
        if re.search(r"graduat\w*\W+(\w+\W+){0,4}year|year\W+(\w+\W+){0,4}graduat", q):
            y = re.search(r"(20\d\d)", str(self.facts.get("graduation_date") or ""))
            if y:
                return out(pick(r"^" + y.group(1) + r"$", r"^other"))
        if re.search(r"first[- ]generation", q) and not yn:
            v = str(self.facts.get("first_generation") or "").strip().lower()
            if v in ("yes", "no"):
                return out(pick(r"^" + v + r"\b"))
        if re.search(r"years of (relevant|professional|related)\W+(\w+\W+){0,3}experience", q) and not yn:
            for rx, ans, _ in self.answers:
                if rx.search("years of relevant experience") and re.fullmatch(r"\d+(?:\.\d+)?", str(ans).strip()):
                    return out(self._years_option(low, real, float(ans), kind))
        if yn and re.search(r"(will you|do you|would you)\W+(\w+\W+){0,10}(require|need)\W+(\w+\W+){0,6}(visa |immigration )?sponsorship", q) \
                and str(self.facts.get("requires_sponsorship_now_or_future", "")).strip().lower().startswith("n"):
            return out(pick(r"^no\b"))
        if yn and re.search(r"able to (perform|complete)\W+(\w+\W+){0,6}essential (job )?(functions|duties)", q):
            return out(pick(r"^yes\b"))
        if kind == "select" or kind == "combobox":
            _ST = {"alabama": "AL", "alaska": "AK", "arizona": "AZ", "arkansas": "AR", "california": "CA", "colorado": "CO", "connecticut": "CT", "delaware": "DE",
                   "florida": "FL", "georgia": "GA", "hawaii": "HI", "idaho": "ID", "illinois": "IL", "indiana": "IN", "iowa": "IA", "kansas": "KS", "kentucky": "KY",
                   "louisiana": "LA", "maine": "ME", "maryland": "MD", "massachusetts": "MA", "michigan": "MI", "minnesota": "MN", "mississippi": "MS", "missouri": "MO",
                   "montana": "MT", "nebraska": "NE", "nevada": "NV", "new hampshire": "NH", "new jersey": "NJ", "new mexico": "NM", "new york": "NY",
                   "north carolina": "NC", "north dakota": "ND", "ohio": "OH", "oklahoma": "OK", "oregon": "OR", "pennsylvania": "PA", "rhode island": "RI",
                   "south carolina": "SC", "south dakota": "SD", "tennessee": "TN", "texas": "TX", "utah": "UT", "vermont": "VT", "virginia": "VA",
                   "washington": "WA", "west virginia": "WV", "wisconsin": "WI", "wyoming": "WY"}
            lab_st = (f.get("label") or "").lower().strip(" *:✱")
            codes = sum(bool(re.fullmatch(r"[A-Z]{2}", str(o).strip())) for o in (f.get("options") or []))
            if self.facts.get("state") and (re.fullmatch(r"state( of residence| / province)?", lab_st) or (
                    re.search(r"\bstate\b", lab_st) and not re.search(r"united states|statement|estate|state of (the|your)", lab_st)
                    and re.search(r"(your|you) (current )?(state|reside|live)|state (do you|of residence|you live)|home state|which state", lab_st)
                    and codes >= 5)):
                stn = str(self.facts["state"]).strip().lower()
                ab = _ST.get(stn) or (stn.upper() if len(stn) == 2 else None)
                if ab:
                    return out(pick(r"^" + ab + r"$", r"^" + re.escape(stn) + r"$"))
        if re.search(r"educational background|highest (level|degree)|level of education", q) and not yn:
            got = pick(r"bachelor")
            if got:
                return out(got)
        if yn and re.search(r"(compensation|salary|pay|rate|wage|range).{0,220}(comfortable|acceptable|agree|okay|accept|aligned?|works? for you)|"
                            r"(comfortable|accept).{0,80}(compensation|salary|pay|rate|range)", q):
            nums = []
            for m in re.finditer(r"\$\s*([\d,]+(?:\.\d+)?)\s*(k\b)?", text, re.I):
                v = float(m.group(1).replace(",", "")) * (1000 if m.group(2) else 1)
                nums.append(v * 2080 if (v < 500 and re.search(r"hour|/hr|hourly", low)) else v)
            floor = float((self.cfg.get("scoring") or {}).get("salary_floor") or 0)
            if nums and floor:
                return out(pick(r"^yes\b")) if max(nums) >= floor else _UNSET     # below your floor: left for you, not accepted
        if yn and re.search(r"\b(advanced|expert|strong)\b.{0,25}(expertise|proficien|skills?|knowledge|experience)", q):
            lvl = self._skill_level(q)
            if lvl:
                return out(pick(r"^yes\b") if lvl >= 3 else pick(r"^no\b"))
        return _UNSET

    def _grad_date(self) -> str | None:
        """facts.graduation_date ('May 2025') as MM/DD/YYYY for a date box (the 15th when only the month is known)."""
        raw = str(self.facts.get("graduation_date_value") or self.facts.get("graduation_date") or "").strip()
        m = re.match(r"^(\d{1,2})[/-](\d{1,2})[/-](\d{4})$", raw)
        if m:
            return f"{int(m.group(1)):02d}/{int(m.group(2)):02d}/{m.group(3)}"
        months = ["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"]
        m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{4})", raw)
        if m and m.group(1).lower() in months:
            return f"{months.index(m.group(1).lower()) + 1:02d}/15/{m.group(2)}"
        m = re.match(r"^(\d{1,2})[/-](\d{4})$", raw)
        if m:
            return f"{int(m.group(1)):02d}/15/{m.group(2)}"
        return None

    _NOT_RESUME_FILE = re.compile(r"cover|transcript|portfolio|writing sample|photo|headshot|picture|certificat|licen[cs]e|passport|"
                                  r"\bid\b|identification|reference|recommendation|additional|other|supporting|work sample", re.I)
    _AUTOFILL_FILE = re.compile(r"auto-?fill|autocomplete|parse|import|quick apply|apply with", re.I)

    def _place_resume(self, fields, answers, missing):
        """Every application gets the résumé: if no upload box was recognised as the résumé by its label, the first plain
        upload box is used for it. An 'autofill from résumé' box is only used when it is the only one."""
        files_ = [f for f in fields if f["kind"] == "file"]
        if not files_:
            return
        res = [f for f in files_ if answers.get(f["id"]) == "RESUME"]
        if len(res) > 1:
            real = [f for f in res if not self._AUTOFILL_FILE.search(f.get("label", "") + " " + str(f.get("hint") or ""))]
            if real:
                for f in res:
                    if f not in real and not f.get("required"):
                        answers.pop(f["id"], None)
        if res:
            return
        cand = [f for f in files_ if f["id"] not in answers and not self._NOT_RESUME_FILE.search(f.get("label", "") + " " + str(f.get("hint") or ""))]
        if cand:
            answers[cand[0]["id"]] = "RESUME"
            if cand[0]["id"] in missing:
                missing.remove(cand[0]["id"])

    _NEVER_GUESS = re.compile(r"gender|\bsex\b|race|ethnic|hispanic|latin[oa]|veteran|disab|sexual|orientation|pronoun|transgender|"
                              r"lgbt|religio|marital|date of birth|birth ?date|social security|ssn|salary history|current salary|"
                              r"lift|password|signature|initials|full legal name", re.I)

    def _llm_fill(self, f: dict):
        """Last resort for a REQUIRED field no rule could answer: the writer picks the true option (or writes a few words)
        from your facts, so an ordinary question never ends the application. Never used for human checks, legal waivers,
        AI-policy confirmations, negated authorization questions or demographics."""
        if (sms := self._sms_answer(f)) is not _UNSET:
            return sms
        if not (self.writer and self._job is not None):
            return None
        kind = f["kind"]
        text = f"{f.get('label', '')} {f.get('question', '')}".strip()
        low = text.lower()
        if not text or HUMAN_CHECK_RX.search(low) or LEGAL_RX.search(low) or AI_POLICY_RX.search(low) or AI_WORDS.search(low) \
                or QUALIFY_CERT_RX.search(low) or self._NEVER_GUESS.search(_benign(low)):
            return None
        if NEG_Q_RX.search(_benign(low)) and NEG_TOPIC_RX.search(low):
            return None
        if re.search(r"relocat|commut|on-?site|in[- ]office|in person|hybrid", low) and not self._location_ok(low):
            return None
        opts = f.get("options") or []
        askable = (kind in ("select", "radio", "combobox", "checkbox_group") and opts) or (kind in ("text", "number") and len(low) < 300)
        if not self.writer.ready():
            if askable:
                self.writer_out = True          # a question the writer would have answered: main keeps the job for later
            return None
        company = self._company_name(self._job)
        try:
            if kind in ("select", "radio", "combobox") and opts:
                got = self.writer.choose(self._job, company, text, opts, multi=False, log=self._log)
            elif kind == "checkbox_group" and opts:
                got = self.writer.choose(self._job, company, text, opts, multi=True, log=self._log)
            elif kind in ("text", "number") and len(low) < 300:
                got = self.writer.short_answer(self._job, company, text, int(f.get("maxlength") or 150), self._log)
                if got and kind == "number":
                    m = re.search(r"\d+(?:\.\d+)?", got)
                    got = m.group(0) if m else None
            else:
                return None
        except WriterUnavailable as e:
            self._log(f"      writer unavailable: {str(e)[:100]}")
            self.writer_out = True
            return None
        if got:
            self._log(f"      (writer answered {text[:60]!r} -> {str(got)[:50]!r})")
        return got or None

    def _location_ok(self, label: str = "") -> bool:
        """True when the job is remote or in a place listed in facts.relocation_ok_locations."""
        loc = norm_location(self._job.location if self._job else "")
        if not loc or "remote" in loc or re.fullmatch(r"(united states|usa|us|u\.s\.a?\.?|united states of america|anywhere|nationwide)( \(.*\))?", loc.strip()):
            return True
        ok = [str(x).lower() for x in self.facts.get("relocation_ok_locations", []) or []]
        lab = norm_location(label)
        if (self.cfg.get("search") or {}).get("la_area") and (la_area(self._job.location if self._job else "") or la_area(label)):
            return True                                # the Los Angeles area, all of it
        return "*" in ok or any(x in loc for x in ok) or bool(lab and any(re.search(r"(?<![\w-])" + re.escape(x) + r"(?![\w-])", lab) for x in ok))

    @staticmethod
    def _nums(text: str) -> list[float]:
        out = []
        for m in re.finditer(r"(\d[\d,]*(?:\.\d+)?)\s*([kK])?", text):
            v = float(m.group(1).replace(",", ""))
            out.append(v * 1000 if m.group(2) else v)
        return out

    def _travel_option(self, opts, kind):
        """Most open-to-travel choice up to facts.travel_max_percent (so the answer never reads as unwilling)."""
        cap = float(self.facts.get("travel_max_percent", 50))
        best, best_v = None, -1.0
        for o in opts:
            if re.search(r"\bno\b|none|never|not willing|unable", o, re.I):
                continue
            nums = [n for n in self._nums(o) if n <= 100]
            v = max(nums) if nums else None
            if v is not None and v <= cap and v > best_v:
                best, best_v = o, v
        best = best or pick_option(opts, "Yes")
        return ([best] if kind == "checkbox_group" else best) if best else None

    def _hourly_target(self, minimum: bool = False) -> float:
        """Your hourly rate: facts.hourly_expectation, else your yearly target / 2,080 hours; never under your pay floor
        (scoring.salary_floor / 2,080). With minimum=True, the floor itself (the least you would take)."""
        floor_h = float((self.cfg.get("scoring") or {}).get("salary_floor") or 0) / 2080
        if minimum and floor_h:
            return round(floor_h)
        nums = self._nums(str(self.facts.get("hourly_expectation") or ""))
        hr = nums[0] if nums and nums[0] < 400 else float(self.facts.get("salary_number") or 0) / 2080
        return round(max(hr, floor_h)) if (hr or floor_h) else 0

    def _salary_option(self, opts, kind, hourly: float = 0, at_least: bool = False):
        """Range choice containing your target salary (or the nearest one); with hourly, the one holding that hourly rate.
        at_least ('the minimum you would accept'): the lowest range that starts at the target or above, never one that
        reaches below it."""
        target = hourly or float(self.facts.get("salary_number") or 0)
        if not target:
            return None
        best, gap = None, 1e12
        for o in opts:
            if hourly:
                nums = [n for n in self._nums(o) if 5 <= n <= 400]
            else:
                nums = [n for n in self._nums(o) if n >= 1000] or [n * 1000 for n in self._nums(o) if 20 <= n <= 400]
            if not nums:
                continue
            lo, hi = min(nums), max(nums)
            if at_least:
                if lo >= target - 0.5 and lo - target < gap:
                    best, gap = o, lo - target
                continue
            d = 0 if lo <= target <= hi else min(abs(target - lo), abs(target - hi))
            if d < gap:
                best, gap = o, d
        return ([best] if kind == "checkbox_group" else best) if best else None

    def _fact(self, keys):
        return next((self.facts[k] for k in keys if self.facts.get(k) not in (None, "")), None)

    def _answer(self, f: dict, letter: str, ctx: dict):
        kind = f["kind"]
        text = f"{f.get('label', '')} {f.get('question', '')}".strip()
        low = text.lower()
        # 'If you are based in the US, what is your veteran status?': the condition is not the question (it was read as a
        # where-do-you-live question and the application stopped)
        low = re.sub(r"^\W*if you are (based|located|applying|residing|living) (in|for|from|within) (the )?[\w. ]{1,30}[,:]\s*", "", low)
        if HUMAN_CHECK_RX.search(low):
            return None          # "I'm not a robot" style boxes are the site's human check: never ticked by the bot
        if NEVER_GIVE_RX.search(low[:400]):
            if kind in ("select", "radio", "combobox", "checkbox_group") and re.search(r"\bsat\b|\bact\b", low[:400]):
                got = next((o for o in (f.get("options") or []) if re.search(r"did not take|didn.t take|not taken|do not recall|don.t recall|"
                                                                            r"prefer not|decline|n/?a\b|not applicable", str(o), re.I)), None)
                if got:
                    return [got] if kind == "checkbox_group" else got     # the list's own way to give no score
            return None          # you said never: Social Security number, SAT / ACT scores, transcripts, writing samples
        sms = self._sms_answer(f)
        if sms is not _UNSET:
            return sms           # you said no to being texted: never ticked, a list answers No (or email)
        has_opts = kind in ("select", "radio", "combobox", "checkbox_group")
        opts = f.get("options") or []

        if kind in ("text", "url", "textarea") and re.search(r"facebook|twitter|\bx\b.{0,25}(url|username|handle|profile)|\(formerly twitter\)|"
                                                             r"instagram|tiktok|snapchat|youtube|pinterest", low) \
                and not re.search(r"linkedin|github|portfolio", low):
            return None          # a Facebook / X / Instagram box never gets your website or LinkedIn address (sites reject it)
        if kind == "file":
            both = low + " " + str(f.get("hint") or "").lower().replace("_", " ").replace("-", " ")
            if re.search(r"resume|r\u00e9sum\u00e9|\bcv\b|curriculum", both):
                return "RESUME"          # also a combined 'Resume/Cover Letter' box (Workday names it so): the résumé goes there
            if re.search(r"cover", both):
                return "COVER_LETTER" if self._letters_for(f) else None   # optional ones too when letters are on: a full letter helps
            if f.get("required") and re.fullmatch(r"\W*(additional|other|supporting) (documents?|attachments?|files?)\W*\*?\W*",
                                                  str(f.get("label", "")).lower()):
                return "RESUME"          # a required 'additional documents' box: your résumé (never a transcript or a sample)
            if f.get("required") and re.search(r"\breferences?\b", both) and not re.search(r"letters? of (reference|recommendation)", both):
                return "REFERENCES_NA"   # (2026-12-02) you give no references: a page that says 'References: N/A'
            return None
        if kind == "textarea" and re.search(r"cover letter", low):
            if not self._letters_for(f):
                return None          # cover letters are switched off: a form that requires one is skipped
            return letter or self.lazy_letter(self._job, required=bool(f.get("required"))) or None   # optional + no letter: left empty

        if kind in ("combobox", "text") and not opts and re.search(
                r"where are you (currently )?(located|based|living)|where do you (currently )?(live|reside)|"
                r"(which|what) (city|state)(, province,? (or|and) region| or region| or province)?,? (do|are) you (currently )?(live|living|reside|located|based)",
                low[:200]) and not re.search(r"relocat|willing|open to|prefer|plan to|work from|office", low[:200]):
            # a 'start typing' location picker ('Where are you currently located?', 'Which state, province, or region do
            # you currently live in?' on Ashby): your town, state; the site's own list then picks the match
            where = self.facts.get("location_text") or ", ".join(str(x) for x in (self.facts.get("city"), self.facts.get("state")) if x)
            if where:
                return where
        if has_opts and opts and re.search(r"\bconvicted\b.{0,40}\b(crime|felony|misdemeanou?r|offen[sc]e)|"
                                           r"released from custody|\bon (bail|probation|parole)\b|pending (criminal )?charges", low[:240]):
            fact = str(self._fact(("criminal_conviction",)) or "").strip().lower()
            if fact in ("no", "none", "false"):          # you confirmed there is no record: answered before any notice text can get in the way
                got = pick_option(opts, "No")
                if got:
                    return [got] if kind == "checkbox_group" else got
        if has_opts and opts and re.search(r"commut", low[:240]):
            real_c = [o for o in opts if not re.match(r"\W*(select|choose|--)", o, re.I)]
            qpart_c = low.split("?")[0] if "?" in low[:400] else low[:240]
            if real_c and {_norm(o) for o in real_c} <= {"yes", "no"}:
                # 'Is there any reason you cannot commute?' is the same question turned round: its answer is No
                negated = bool(NEG_Q_RX.search(_benign(qpart_c)) or re.search(r"\b(any reason|unable|not able)\b", qpart_c))
                got = pick_option(real_c, "No" if negated else "Yes")
            else:                          # you said every commute question is answered Yes
                got = next((o for pat in (r"within .{0,50}commut", r"live within|commut", r"^\W*yes\b", r"willing")
                            for o in real_c if re.search(pat, o, re.I) and not re.match(r"\W*no\b", o, re.I)), None)
            if got:
                return [got] if kind == "checkbox_group" else got
        ua = self._confirmed(f, text, low, kind, opts, has_opts)
        if ua is not _UNSET:
            return ua
        # 1) user's own canned answers win
        for rx, ans, only_opts in self.answers:
            if rx.search(low) and (has_opts or not only_opts):
                ans = ans.format_map(_Safe(ctx))
                if re.fullmatch(r"\d+(?:\.\d+)?", ans.strip()) and self._names_unlisted_tool(text):
                    ans = "0"          # 'years of experience with <a tool that is not on the résumé>': the truthful number is zero
                if has_opts and re.fullmatch(r"\d+(?:\.\d+)?", ans.strip()):
                    got = self._years_option(low, opts, float(ans), kind)     # '3+ years?' Yes/No, or a '3-5 years' bucket
                else:
                    got = self._resolve(f, ans, opts) if has_opts else ans
                if got is not None or not only_opts:
                    return got

        ap = self._approved(f, low, kind, opts, has_opts)
        if ap is not _UNSET:
            return ap
        ap = self._settled(f, low, kind, opts, has_opts)
        if ap is not _UNSET:
            return ap
        ap = self._everyday(f, low, kind, opts, has_opts)
        if ap is not _UNSET:
            return ap
        sp = self._special(f, low, kind, opts, has_opts)
        if sp is not _UNSET:
            return sp

        lab = str(f.get("label", "")).lower()
        if kind == "wddate":
            if re.match(r"\W*(today.s )?date\W*(signed)?\W*\*?\W*$|.*(signature|signed on)", lab) or \
                    re.search(r"enter (today.s|the current|the) date (below )?to (confirm|acknowledge)", lab):
                return date.today().strftime("%m/%d/%Y")          # the signature date on a self-identification form
            if re.search(r"start|availab|begin|able to work", lab):
                v = self.facts.get("earliest_start_date_value") or ""
                if not v:                      # 'Two weeks after an offer': the date two weeks from today
                    m = re.search(r"(\d+|one|two|three|four)\s+weeks?", str(self.facts.get("earliest_start_date") or ""), re.I)
                    if m:
                        n = {"one": 1, "two": 2, "three": 3, "four": 4}.get(m.group(1).lower(), None) or int(m.group(1))
                        v = (date.today() + timedelta(days=7 * n)).strftime("%m/%d/%Y")
                    elif re.search(r"immediate|now|asap", str(self.facts.get("earliest_start_date") or ""), re.I):
                        v = date.today().strftime("%m/%d/%Y")
                return v or None
            return None
        if kind == "checkbox_single" and re.search(r"\(united states( of america)?\)\s*\*?\s*$", lab) and \
                re.search(r"american indian|alaska|asian|black|african|hispanic|latin|pacific islander|hawaiian|white|two or more|"
                          r"not specified|not indicated|not listed|decline|prefer not|self.?identify|wish to", lab):
            low = NOT_HISPANIC.sub(" ", lab)           # 'Asian (Not Hispanic or Latino)' is not a Hispanic choice
            want = str(self.facts.get("race_ethnicity") or "")      # Workday draws race/ethnicity as one box per choice
            prefs = race_prefs(want)
            labels = getattr(self, "_sib_labels", {}).get(f.get("question") or "", [])
            if prefs and labels:
                # the first of your answers that this list offers, else the next; a box that
                # contradicts an answer is never ticked
                pick_r = race_choice(prefs, labels)
                if pick_r:
                    return True if lab.strip() == pick_r[0] else ""
            key = next((rx for rx in RACE_KEYS if re.search(rx, want, re.I)), None) or (re.escape(_norm(want).split()[0]) if _norm(want) else None)
            # the other boxes of this question: when none of them is your answer (a 'Race' list after a separate Hispanic /
            # Latino question), the decline box is ticked, or Workday holds the page with 'Race is required' (17 in a week)
            sibs = NOT_HISPANIC.sub(" ", getattr(self, "_siblings", {}).get(f.get("question") or "", ""))
            listed = bool(key and re.search(key, sibs)) and not (prefs and labels)
            dec = r"not specified|not indicated|decline|prefer not|(do not|don.t) wish|wish not to|not to (self.?identify|answer|disclose|declare)"
            if re.search(dec, low):
                return "" if (want and listed) else True
            if re.search(r"not listed", low):            # 'my race is not listed': only when there is no decline box
                return "" if (want and listed) or re.search(dec, sibs) else True
            return True if key and re.search(key, low) else ""
        if kind == "checkbox_single" and re.match(r"\W*(yes, i have a disability|no, i (do not|don.t) have a disability|"
                                                  r"i (do not|don.t) (want|wish) to (answer|self.identify))", lab):
            d = str(self.facts.get("disability_status") or "").lower()      # Workday's disability form: one box per choice
            if d in ("none", "no", "not disabled", "no disability"):
                return True if re.match(r"\W*no, i", lab) else ""
            if d in ("yes", "disabled"):
                return True if re.match(r"\W*yes, i", lab) else ""
            return True if re.match(r"\W*i (do not|don.t)", lab) else ""
        if kind == "checkbox_single":
            if re.search(r"\bsms\b|text messag|texts? (you|me)|via text", low) and not AI_WORDS.search(low) \
                    and re.match(r"y", str(self.facts.get("sms_consent", "")), re.I):
                return True          # you allowed SMS contact
            stmt = self._statement_box(low, getattr(self, "_siblings", {}).get(f.get("question") or "", ""))
            if stmt is not _UNSET:
                return stmt
            if OPTIONAL_CHECK.search(low) or AI_WORDS.search(low):
                return None          # never tick a statement about AI use on the user's behalf
            if LEGAL_RX.search(low) or QUALIFY_CERT_RX.search(low) or TERMS_WAIVER_RX.search(str(f.get("context") or "")):
                return None          # never agree to arbitration / waivers or certify qualifications for the user
            return True if CONSENT.search(low) else None
        # Workday's salary box is often a plain text input that keeps only the digits typed ('$70,000 to $80,000' becomes
        # 7000080000, 'The number entered is too large'), so on Workday it gets the plain number too.
        workday = str(f.get("key") or "").startswith("formField")
        if (kind == "number" and re.search(r"salary|compensation|pay", low)
                or kind == "text" and workday and re.search(r"\b(salary|compensation)\b|\bpay (expectation|requirement|range)|desired pay", low)
                and not re.search(r"current salary|salary history|previous|prior|last", low)) \
                and not re.search(r"per month|monthly|a month|/ ?month", low):
            return self.facts.get("salary_number") or None
        if kind == "checkbox_group" and re.search(r"language", low):
            got = [o for o in opts if re.search(r"\b(english|spanish|espa[nñ]ol)\b", o, re.I)]
            if got:
                return got
        if kind in ("select", "combobox") and opts and (not f.get("label") or f["label"].lstrip().startswith("cards[")):
            got = self._by_options(opts)
            if got:
                return got
        if kind in ("text", "textarea") and len(low) < 40 and (re.search(r"(address|street)( line)? ?2\b|\bline 2\b", low) or
                                                               re.match(r"\W*(apt\.?|apartment|suite|unit)\b(?!.*(street|address))", low)):
            return ""                                 # no second address line
        if kind == "wdprompt" and re.match(r"\W*(type to add |add (your )?)?skills?\W*$", str(f.get("label", "")).lower()):
            sk = [re.sub(r"\s*\(.*?\)", "", x).strip() for g in self.profile.get("skills") or [] for x in g["items"]]
            return [x for x in sk if x][:6] or None     # skills from your résumé, tried in turn until the site's list has one
        if kind in ("text", "tel", "combobox", "wdprompt", "select") and re.search(r"country (phone )?code|phone (country )?code|dial(l?ing)? code", low) and len(low) < 40:
            if has_opts and opts:
                got = next((o for o in opts if re.search(r"united states|\busa?\b", o, re.I) and "+1" in o), None)
                if got:
                    return got
            if kind == "wdprompt" and not f.get("selected"):
                return "United States of America (+1)"  # Workday left it empty: search for it and pick it
            return ""                                 # already set to United States (+1) by the country choice: leave it
        if kind == "combobox" and re.match(r"\W*(overall|speaking|writing|reading|listening|comprehension|verbal|written)\W*\*?\W*$", lab) \
                and not any(re.search(r"fluent|native|advanced|expert|proficient", o, re.I) for o in (opts or [])):
            return "@highest"                          # Workday language rows whose choices load when opened
        if kind == "combobox" and re.match(r"\W*language\W*\*?\W*$", lab) and len([o for o in (opts or []) if not re.match(r"select", o, re.I)]) == 0:
            return "English"
        if has_opts and opts and re.match(r"\W*(overall|speaking|writing|reading|listening|comprehension|verbal|written)\W*\*?\W*$", lab) \
                and any(re.search(r"fluent|native|advanced|expert|proficient", o, re.I) for o in opts):
            for pat in (r"native|bilingual", r"fluent", r"expert|advanced", r"proficient"):
                got = next((o for o in opts if re.search(pat, o, re.I)), None)
                if got:
                    return [got] if kind == "checkbox_group" else got     # Workday language rows: the language picked is English
        if kind in ("text", "tel", "number") and re.search(r"(phone )?extension\b|^\W*ext\.?\W*$", low):
            return ""                                 # no extension
        if has_opts and opts and not re.search(r"sponsor|visa|immigra|authori[sz]", low) and \
                sum(bool(re.search(r"sponsor", str(o), re.I)) for o in opts) >= 2:
            # 'Which option best describes your situation?' asked with only the choices naming sponsorship (Ashby: Acorns)
            want = self._fact(("requires_sponsorship_now_or_future",))
            if want is not None:
                got = self._semantic("requires_sponsorship_now_or_future", want, opts, kind, low)
                if got:
                    return got
        # 2) facts (Workable draws every free-text question as a textarea: short factual ones get the fact too)
        short_box = kind != "textarea" or (len(_benign(low).strip(" .*")) < 160 and not re.search(
            r"\b(why|describe|explain|tell us|walk us|example|share (a|an|your (experience|approach|story))|how (do|did|would|have|will) you)\b", low))
        if short_box:
            for rx, keys, mode in FIELD_RULES:
                if not rx.search(low):
                    continue
                if mode == "choice" and not has_opts:
                    if kind in ("text", "textarea") and keys[0] == "know_employee" and self._fact(keys):
                        return str(self._fact(keys))      # 'Were you referred by a current employee? If so, who?' -> No
                    continue
                if mode == "salary" and re.search(r"\bveterans?\b", low):
                    continue         # a veteran self-ID whose definitions mention 'compensation' is not a pay question
                if keys[0] in ("requires_sponsorship_now_or_future", "authorized_to_work_in_us"):
                    wk = work_auth_kind(low)
                    a_s = asked_sentence(low)
                    if wk is None and _AUTH_Q.search(a_s) and _NEED_SPONSOR.search(re.sub(r"without\W+(\w+\W+){0,4}sponsorship", " ", a_s)):
                        return None  # authorization and sponsorship asked in one Yes/No box: no single true answer
                    if wk and wk != keys[0]:
                        continue     # the question asked is the other one (see work_auth_kind)
                if keys[0] in ("background_check_consent", "drug_test_consent") and PAST_RX.search(low):
                    continue         # a question about your past ('ever failed a drug test?'), not whether you would take one
                if mode == "loc" and not self._location_ok(low):
                    return None      # relocation / in-office answers are only given for places you said yes to
                if keys[0] == "gpa" and not f.get("required"):
                    return None      # a grade average is only given when the form insists on one
                val = self._fact(keys)
                if mode == "travel" and has_opts:
                    return self._travel_option(opts, kind)
                if mode == "salary" and HOURLY_Q.search(low):
                    least = bool(re.search(r"\b(minimum|lowest|least)\b", low))
                    hr = self._hourly_target(minimum=least)
                    if hr:                    # an hourly-rate question gets an hourly answer, not your yearly range
                        if has_opts:
                            return self._salary_option(opts, kind, hourly=hr, at_least=least)
                        return f"{hr:.0f}" if kind == "number" else f"${hr:.0f}/hour"
                if mode == "salary" and has_opts:
                    return self._salary_option(opts, kind)
                if mode == "demo":
                    if has_opts:
                        return self._demo_option(keys[0], val, opts, f["kind"])
                    return DEMO_TEXT.get(_norm(val).replace(" ", "_"), str(val)) if val else None
                if val is None:
                    return None
                if has_opts and keys[0] == "state":
                    # a list of two-letter codes ('CO') or of names ('Colorado'): your state in the list's own form
                    sv = str(val).strip()
                    full = {v.lower(): k for k, v in _STATE_NAMES.items()}
                    code = sv.upper() if sv.upper() in _STATE_NAMES else full.get(sv.lower())
                    if code:
                        got = next((o for o in opts if str(o).strip().upper() == code), None) or \
                              next((o for o in opts if str(o).strip().lower() == _STATE_NAMES[code].lower()), None)
                        if got:
                            return [got] if kind == "checkbox_group" else got
                if has_opts:
                    got = self._resolve(f, str(val), opts) or self._semantic(keys[0], val, opts, f["kind"], low)
                    if got:
                        return got
                    if kind == "combobox" and mode is None and len(low) < 40 and keys[0] in ("country", "state", "city", "location", "county",
                                                                                              "how_did_you_hear"):
                        # a long list the page loads as you scroll (Workday's 250 countries): type the real value and
                        # let the list find it, never settle for whatever option happened to be loaded
                        return "United States of America" if keys[0] == "country" and re.match(r"(united states|us|usa)$", str(val), re.I) else str(val)
                    continue         # this rule can't pick an option here; let a later rule try
                return str(val)
            if has_opts and re.search(r"experience|proficien|familiar|comfortable|skilled|knowledge", low) and any(
                    re.search(r"(?<![\w+#])" + re.escape(s) + r"(?![\w+#])", low) for s in self.skills):
                got = pick_option(opts, "Yes")
                if got:
                    return got

        if kind in ("select", "combobox") and opts:
            got = self._by_options(opts)
            if got:
                return got
        if kind in ("radio", "checkbox_group") and opts and re.search(r"hear|find out|learn about|source|how did you", low):
            got = self._by_options(opts)
            if got:
                return [got] if kind == "checkbox_group" else got

        # acknowledgements / certifications that the information given is true (never legal waivers, AI or qualification claims)
        if has_opts and ACK_RX.search(low) and not (OPTIONAL_CHECK.search(low) or AI_WORDS.search(low)):
            got = next((o for o in opts if ACK_OPT_RX.search(o) and not ACK_NEG_RX.search(o)), None) or pick_option(opts, "Yes")
            if got:
                return [got] if kind == "checkbox_group" else got

        # 2b) things that simply don't apply to you -> "N/A" (short text fields only, never essays)
        if kind in ("text", "textarea") and len(low) < 160 and NA_RX.search(low) and not re.search(r"\bwhy\b|describe|explain|tell us", low):
            return "N/A"
        if has_opts and NA_RX.search(low):
            got = next((o for o in opts if re.search(r"n/?a\b|not applicable|none of the above", o, re.I)), None)
            if got:
                return [got] if kind == "checkbox_group" else got

        # 2c) last resorts so an ordinary question never ends the application
        real = [o for o in opts if not PLACEHOLDER_OPT.search(str(o))]        # (Workday lists 'Select One' among the choices)
        yn = has_opts and {_norm(o) for o in real} <= {"yes", "no", "yes i do", "no i do not"} and len(real) == 2
        if yn and not (LEGAL_RX.search(low) or AI_WORDS.search(low) or QUALIFY_CERT_RX.search(low) or HUMAN_CHECK_RX.search(low)):
            if re.search(r"(experience|proficien|familiar|knowledge|skilled|worked|used|trained|certified|certification|licen[sc]e[ds]?)\b", low) \
                    and not re.search(r"driver|drivers", low):
                if len(opts) == 2:
                    return pick_option(opts, "No")   # a tool / skill / credential that is not in the résumé: the truthful answer is No
                # (a list with more to it than Yes / No: left to the writer, which reads the question against your facts)
            elif re.search(r"\b(willing|able|comfortable|available|open|okay|ok|prepared|can you|will you)\b", low):
                return pick_option(real, "Yes")      # ordinary willingness / ability questions ('are you' alone is not one:
                                                     # 'Are you married / a government official / on an F-1 visa?' must
                                                     # get its truthful answer from your facts, never a guessed Yes)
        inf = self._infer(f, low, kind, opts, has_opts)
        if inf is not _UNSET:
            return inf                                # an everyday question you said to just answer
        if has_opts and kind in ("select", "radio", "combobox") and f.get("required"):
            got = next((o for o in opts if re.search(r"decline|prefer not|choose not|do not wish|don'?t wish|not (to )?(say|answer|disclose|specify)|n/?a\b|not applicable", o, re.I)), None)
            if got:
                return got                            # unknown but demographic-style question: the 'prefer not to say' option

        # 3) open-ended prompt -> free LLM writer (required questions only, unless answer_optional)
        return self._write(f, low, kind)

    _REF_Q = re.compile(r"\breferences?\b|years known|how long (have you known|known)|known (this person|them)", re.I)
    _SHIFT_BOX = re.compile(r"\b(1st|first|2nd|second|3rd|third|4th|fourth|day|days|night|nights|evening|evenings|swing|graveyard|overnight|"
                            r"mornings?|afternoons?)\b( shifts?)?\W*$|\bshifts?\b|standard (business |working )?hours|business hours|"
                            r"^\W*weekends?\W*$|^\W*overtime\W*$|all shifts", re.I)
    _DAY_BOX = re.compile(r"standard (business |working )?hours|business hours|\b(1st|first) shift|^\W*days?( shift)?\W*$|day shift|daytime|"
                          r"^\W*mornings?\W*$|monday ?(-|–|to|through) ?friday", re.I)
    _JOBTYPE_BOX = re.compile(r"\b(full|part)[- ]?time\b|^\W*temporary\b|temporary/seasonal|\bper diem\b|^\W*seasonal\b|^\W*contract(or)?\W*$|"
                              r"^\W*internship\W*$|^\W*prn\W*$", re.I)

    def _age(self) -> int | None:
        dob = str(self.facts.get("date_of_birth") or "").strip()
        m = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", dob)
        iso = re.fullmatch(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})", dob)
        try:
            born = date(int(m.group(3)), int(m.group(1)), int(m.group(2))) if m else \
                date(int(iso.group(1)), int(iso.group(2)), int(iso.group(3))) if iso else None
        except ValueError:
            born = None
        if not born:
            return None
        t = date.today()
        return t.year - born.year - ((t.month, t.day) < (born.month, born.day))

    def _bachelors(self) -> bool:
        edu = " ".join(str(e.get("degree", "")) for e in (self.profile.get("education") or []))
        return bool(re.search(r"\b(b\.?\s?s\.?|b\.?\s?a\.?|b\.?\s?sc\.?|bachelor)", edu, re.I))

    def _settled(self, f, low, kind, opts, has_opts):
        """Answers you settled on 2026-12-02: references are 'N/A' (and 'No' to contacting them), a regular full-time
        job, the daytime / standard-hours shift, your age from your date of birth, your bachelor's degree for 'an
        associate's / bachelor's degree or higher', no notice period, and 'N/A' for a former supervisor's title."""
        lab = re.sub(r"[*✱]|\(required\)", "", str(f.get("label") or "")).strip().lower()
        q = (str(f.get("question") or "") + " " + lab).lower()[:600]
        real = [o for o in opts if not re.match(r"\W*(select|choose|--|please select)", str(o), re.I)]

        def pick(rx, notrx=None):
            got = next((o for o in real if re.search(rx, str(o), re.I) and not (notrx and re.search(notrx, str(o), re.I))), None)
            if got is None:
                return _UNSET
            return [got] if kind == "checkbox_group" else got
        boxes = getattr(self, "_all_boxes", "")
        # --- age ('Are you at least 21 years of age?')
        m = re.search(r"\b(?:at least|over|older than|minimum age of|age of)\W+(\d{2})\b", q)
        if m and (has_opts or kind == "checkbox_single") and re.search(r"\bage\b|years? (of age|old)|\bolder\b", q):
            age = self._age()
            if age is not None:
                ok = age >= int(m.group(1))
                if kind == "checkbox_single":
                    return True if ok else ""
                got = pick(r"^\W*yes\b" if ok else r"^\W*no\b")
                if got is not _UNSET:
                    return got
        # --- references: you give none ('N/A'), and they are not to be contacted
        if self._REF_Q.search(q) and not re.search(r"\b(background|criminal|credit|drug)\b.{0,30}\bcheck|consent|authoriz|"
                                                   r"reference (number|code|id|#)|job reference|requisition|referred", q[:200]):
            if kind == "file":
                return "REFERENCES_NA" if f.get("required") else None
            if has_opts:
                if re.search(r"may we contact|can we contact|okay to contact|ok to contact|permission to contact|contact (this|your) reference", q):
                    got = pick(r"^\W*no\b")
                    if got is not _UNSET:
                        return got
                got = pick(r"^\W*(n/?a|none|not applicable)\b")
                if got is not _UNSET:
                    return got
                if re.search(r"years known|how long", q):
                    got = pick(r"^\W*(0|less than|under|< ?1)\b")
                    return got if got is not _UNSET else (pick(r".") if f.get("required") else _UNSET)
                if re.search(r"personal or (work|professional)|(work|professional) or personal|reference type|type of reference", q):
                    got = pick(r"\b(work|professional)\b")
                    if got is not _UNSET:
                        return got
                return _UNSET
            if kind == "number":
                return "0"
            if kind in ("text", "textarea") and f.get("required"):
                return "N/A"
        # --- a former supervisor's title in a work history (Paylocity): not something you give
        if kind in ("text", "textarea") and re.search(r"^\W*supervisor('s)? (position|title|job title)\W*$", lab):
            return str(self.facts.get("supervisor_title") or "") or "N/A"
        if has_opts and re.search(r"may we contact (your|this|the) (current |former |previous )?(supervisor|employer|manager)", q):
            got = pick(r"^\W*no\b")
            if got is not _UNSET:
                return got
        # --- the kind of job: a regular full-time one
        if kind == "checkbox_single" and self._JOBTYPE_BOX.search(lab) and re.search(r"\bfull[- ]?time\b", boxes):
            return True if re.search(r"\bfull[- ]?time\b", lab) and not re.search(r"\bpart[- ]?time\b|temporary|seasonal|per diem", lab) else ""
        if has_opts and re.search(r"full[- ]?time or part[- ]?time|part[- ]?time or full[- ]?time", q):
            got = pick(r"\bfull[- ]?time\b", r"\bpart[- ]?time\b|temporary|seasonal")
            if got is not _UNSET:
                return got
        if has_opts and re.search(r"(available|able|willing|looking|want|seeking) to work full[- ]?time|full[- ]?time (availability|schedule)|"
                                  r"seeking (a )?full[- ]?time|(interested in|available for) (a )?full[- ]?time", q) and not re.search(r"part[- ]?time", q):
            got = pick(r"^\W*yes\b")
            if got is not _UNSET:
                return got
        # --- shifts: the daytime / standard-hours one (tick boxes shown one by one)
        if kind == "checkbox_single" and self._SHIFT_BOX.search(lab) and any(self._DAY_BOX.search(x.strip()) for x in boxes.split(" | ")):
            return True if self._DAY_BOX.search(lab) and not re.search(r"\b(2nd|3rd|4th|night|evening|swing|graveyard|weekends?|overtime|all shifts)\b", lab) else ""
        if has_opts and re.search(r"(certain|specific|any) (hours|days|times|shifts) (that )?you (are )?(un|not )able to work|hours you (cannot|can.t) work", q):
            got = pick(r"^\W*no\b")
            if got is not _UNSET:
                return got
        # --- an associate's / bachelor's degree (or higher): yes, a B.S.
        if has_opts and self._bachelors() and re.search(r"\b(do you have|have you (completed|earned|obtained|received)|do you (possess|hold)|did you (complete|earn|graduate))\b"
                                                        r".{0,60}\b(high school|ged|associate'?s?|bachelor'?s?|undergraduate|college|university|4.year|four.year)\b", q) \
                and not re.search(r"master|graduate degree|\bmba\b|ph\.?d|doctor|currently (enrolled|pursuing)|in progress|working toward", q) \
                and (not re.search(r"degree in\b|major in\b", q) or re.search(r"engineering|related|relevant|any (field|discipline)|equivalent|business|operations", q)):
            got = pick(r"^\W*yes\b")
            if got is not _UNSET:
                return got
        # --- a notice period with a prior / current employer: none
        if has_opts and re.search(r"notice period", q) and re.search(r"(do|are) you (currently )?(have|bound|subject)|contractual|statutory", q):
            got = pick(r"^\W*no\b")
            if got is not _UNSET:
                return got
        return _UNSET

    def _infer(self, f, low, kind, opts, has_opts):
        """Everyday questions you said to just answer instead of losing the job ('just infer a lot of these answers',
        2026-11-24): the kind of job you want, shifts and hours, how you work, getting to work, background checks and
        references. Never: legal waivers, certifications, demographic questions, or claims about experience and skills
        (those keep their own rules and their truthful answers)."""
        q = low[:400]
        if LEGAL_RX.search(q) or HUMAN_CHECK_RX.search(q) or AI_WORDS.search(q) or QUALIFY_CERT_RX.search(q) or NEVER_GIVE_RX.search(q):
            return _UNSET
        real = [o for o in opts if not PLACEHOLDER_OPT.search(str(o))]
        yn = bool(has_opts and real and {_norm(o) for o in real} <= {"yes", "no"})

        def choose(*pats, avoid=None):
            for p in pats:
                got = [o for o in real if re.search(p, o, re.I) and not (avoid and re.search(avoid, o, re.I))]
                if got:
                    return got if kind == "checkbox_group" else got[0]
            return None

        def yes_no(ans):
            got = pick_option(real, ans)
            return ([got] if kind == "checkbox_group" else got) if got else _UNSET

        from . import level
        # the kind of job you want: full-time (and contract-to-hire / temp-to-hire, which you take too)
        if has_opts and real and not yn and re.search(r"(type|kind) of (employment|position|job|work|role)|employment (type|status) "
                                                      r"(desired|sought|preferred|you are seeking)|(seeking|looking for|interested in|desired?)\W+"
                                                      r"(\w+\W+){0,3}(employment|position type|job type)|full[- ]time or part[- ]time", q):
            if kind == "checkbox_group":
                got = [o for o in real if re.search(r"full[- ]?time|permanent|regular", o, re.I)
                       or (level.ALLOW_CONTRACT and re.search(r"contract[- ]to[- ](hire|perm)|temp(orary)?[- ]to[- ](hire|perm)", o, re.I))]
                if got:
                    return got
            got = choose(r"full[- ]?time", r"permanent|regular", r"contract[- ]to[- ](hire|perm)|temp(orary)?[- ]to[- ](hire|perm)",
                         avoid=r"part[- ]?time|seasonal|intern")
            if got:
                return got
        # shifts and schedule: whatever they have, else the day shift
        if has_opts and real and not yn and re.search(r"\bshifts?\b|schedule (preference|availability)|preferred (schedule|hours)|"
                                                      r"(work|working) schedule|hours (are you|can you|do you prefer)", q):
            got = choose(r"no preference|\bany\b|flexible|open to (all|any)|either|all of the above",
                         r"\bday\b|\bdays\b|daytime|\bfirst\b|\b1st\b|morning|9 ?(am)? ?(-|to) ?5|standard|business hours|"
                         r"monday ?(-|–|to|through) ?friday|weekdays?")
            if got:
                return got
        if kind in ("text", "number") and re.search(r"how many hours\W+(\w+\W+){0,4}(week|weekly)|hours\W{1,3}(per|a|each)\W+week|"
                                                    r"weekly hours|(desired|preferred|available) (work )?hours", q):
            # (2026-11-25) a regular full-time position
            return "40" if kind == "number" or re.search(r"per week|weekly|how many|number", q) else \
                str(self.facts.get("desired_hours") or "Regular full-time (40 hours per week)")
        if has_opts and real and not yn and re.search(r"(desired|preferred) (work )?hours|hours (desired|preferred|wanted)|work hours", q):
            got = choose(r"full[- ]?time|^\W*40\b|regular|35\s*-\s*40|40\s*\+", r"no preference|\bany\b|flexible")
            if got:
                return got
        # a required consent to keep your data for other openings (a 'candidate pool'): harmless, agreed to
        if has_opts and real and f.get("required") and re.search(r"candidate pool|talent (pool|community|network)|future (opportunit|roles?|"
                                                                  r"positions?|openings?)", q) and re.search(r"consent|agree|keep|retain|store", q):
            got = choose(r"^\W*(i )?(agree|consent|accept|yes)\b", avoid=r"\b(dis|not|don.t|do not)")
            if got:
                return got
        # 'what attracted you to us?': the growth the job offers
        if has_opts and real and not yn and re.search(r"attract|drew you|draws you|interest(s|ed)? you (most )?(in|about)|why (do you want|are you "
                                                      r"interested)|motivat", q):
            got = choose(r"learning|development|growth|career|advancement", r"mission|culture|values|impact", r"brand|reputation|products?",
                         avoid=r"friend|family|know someone")
            if got:
                return got
        # where you would work: no preference, else hybrid, else on-site, else remote
        if has_opts and real and not yn and re.search(r"(work|working) (arrangement|environment|model|setting|style) ?(preference|preferred|do you prefer)?|"
                                                      r"(prefer|preference)\W+(\w+\W+){0,4}(remote|hybrid|on-?site|in[- ]office)", q):
            got = choose(r"no preference|\bany\b|flexible|open to (all|any|either)|either|all of the above", r"hybrid",
                         r"on-?site|in[- ](office|person)", r"remote")
            if got:
                return got
        # getting to work, a place to work from
        if yn and re.search(r"reliable (transportation|vehicle|car|means)|(own|have) (a |an |your own )?(reliable )?(car|vehicle|"
                            r"transportation)|means of (transportation|getting)", q):
            return yes_no("Yes")
        if yn and re.search(r"internet (speed|connection|access|service)|high[- ]speed internet|\bmbps\b|home office|quiet (work ?space|"
                            r"place|area|environment)|dedicated (work ?space|office|space)|computer (and|with) (internet|webcam|camera)", q):
            return yes_no("Yes")
        # background check and drug screen: yes, you would go through them
        if yn and re.search(r"background (check|screen|investigation)|drug (test|screen)|pre-?employment (test|screen)|e-?verify", q) \
                and not PAST_RX.search(q):
            return yes_no("Yes")
        # references: yes they may be contacted; no reason you could not give them
        if yn and re.search(r"\breferences?\b", q):
            if re.search(r"(any reason|unable|not able|reason (you|why you) (would|could) not).{0,60}(provide|give|supply)", q):
                return yes_no("No")
            if re.search(r"provide|contact|may we|can we|willing|available|upon request|reach out", q):
                return yes_no("Yes")
        # no sanctions, exclusions or investigations (your background checks have always come back clean)
        if yn and re.search(r"sanction|exclu(ded|sion)|debar|suspended from|under investigation|ineligible (to|for) participat|\boig\b", q) and \
                re.search(r"\b(have you|are you|were you|has an?y?)\b", q) and not re.search(r"\b(will|would) you\b", q):
            return yes_no("No")
        # 'in the past year, were you employed in a managerial / accounting / auditing role with our auditor?': you were not
        if yn and re.search(r"(preceding|past|last|prior) (year|twelve months|12 months|two years|2 years)", q) and \
                re.search(r"managerial|accounting|auditing|financial reporting|oversight", q) and re.search(r"employ|work", q):
            return yes_no("No")
        # not a student any more (you graduated in May 2025)
        if yn and re.search(r"(currently|presently) (enrolled|a student|attending|in school)|are you (a )?(current )?student", q):
            grad = self._grad_date()          # MM/DD/YYYY of your graduation, from facts.graduation_date
            try:
                done = bool(grad) and datetime.strptime(grad, "%m/%d/%Y").date() <= date.today()
            except ValueError:
                done = False
            if done:
                return yes_no("No")
        return _UNSET

    _MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}

    # an employer's own AI screening tool (not the applicant using AI): HiredScore, automated decision-making, AI matching
    _AI_SCREEN = re.compile(r"hiredscore|automated decision|\badmt\b|automated tools?|ai[- ](powered|assisted|enabled|based|driven)|"
                            r"(may|might|will|to) (use|utili[sz]e|leverage|employ)\W+(\w+\W+){0,4}(ai|artificial intelligence|automated)|"
                            r"opt[- ]?(in|out)\W+(\w+\W+){0,6}(ai|artificial intelligence|automated)|(ai|artificial intelligence)\W+(\w+\W+){0,4}"
                            r"(screen|review|evaluat|assess|match|rediscover|talent)", re.I)
    _APPLICANT_AI = re.compile(r"(you|applicants?|candidates?)\W+(\w+\W+){0,3}(may not|must not|cannot|can.t|should not|shouldn.t|are not "
                               r"(permitted|allowed)|do not|don.t|did not|didn.t) (use|rely)|not permit the use|does not permit|"
                               r"authenticity|in your own words|(did|have) you use|use of (ai|artificial intelligence|generative) (tools )?"
                               r"(in|during|to|for) (your|the|this) (application|responses?|answers?|interview)", re.I)
    _SIGN_Q = re.compile(r"certify|under penalty of perjury|true,? (and |accurate and )?(correct|accurate|complete)|"
                         r"acknowledg|privacy (policy|notice|statement)|applicant privacy|equal opportunity employer|"
                         r"e-?signature|electronic signature|handwritten signature|by (checking|signing|typing|clicking)|"
                         r"\bi (hereby )?(verify|declare|attest|affirm)\b|we will collect|personal (data|information) (we|will|may)", re.I)
    # a lone required box that agrees to something shown with or above it: 'I have read and consent to the terms and conditions',
    # 'I certify that I have read and agree to the above statements', 'this checkbox is as legally binding as a signature'
    _CONSENT_BOX = re.compile(r"\b(agree|consent|accept|acknowledge|certify|understand|have read|confirm|attest|affirm)\w*\b[^.]{0,80}?"
                              r"\b(terms|conditions|polic(y|ies)|privacy|statements?|notice|disclosures?|agreement|above|following|preceding|"
                              r"binding|signature|electronic\w*|transaction|true|accurate|complete|truthful|application)\b|"
                              r"terms (and|&) conditions|terms of (use|service)|legally binding|transaction electronically|"
                              r"(above|following|preceding) (statements?|terms|information|notice|policy|disclosures?)", re.I)
    _NOT_CONSENT = re.compile(r"years? of (experience|work)|\blocated\b|\breside\b|authori[sz]ed to work|eligible to work|\bdegree\b|"
                              r"licen[cs]e|certified|certification|clearance|\bage\b|\b\d+\+?\s*(years|yrs)|sponsor|criminal|convicted", re.I)
    _YES_OPT = re.compile(r"^\W*(yes\b|i (hereby )?(agree|acknowledge|accept|confirm|consent|certify|understand|have read|verify|attest|affirm)|"
                          r"agree|acknowledge|accept|confirm|consent|acknowledge/confirm)", re.I)
    _NO_OPT = re.compile(r"\b(do not|don.t|not|decline|disagree|refuse|withhold)\b|opt[- ]?out|^\W*no\b", re.I)
    _RESTRICT_Q = re.compile(r"non-?compete|non-?solicit|restrict(ion|ive)\W+(\w+\W+){0,8}(agreement|covenant|activit)|"
                             r"agreements?\W+(\w+\W+){0,14}(restrict|prevent|prohibit|limit)|contractual obligations?\W+(\w+\W+){0,4}"
                             r"(prevent|restrict|limit|prohibit)|(agreement|contract)s? with (your|any) (current|former|prior|previous)", re.I)
    _OUTSIDE_BIZ_Q = re.compile(r"other business (activit|interest)|outside (business|employment|activit)|as (a )?(sole )?proprietor|"
                                r"non-employment positions?|officer of a board|board (member|seat|position)|director of (a|another) (company|corporation)", re.I)

    def _approved(self, f, low, kind, opts, has_opts):
        """Answers you settled once for every form (settings.yaml facts / consent, 2026-10-15): no restrictive agreements, no
        outside business, sign-offs that your answers are true (and e-signatures and their date), privacy / EEO notices,
        and consent to an employer's own AI screening tool. Arbitration and other waivers are never agreed to; a policy that
        applicants must not use AI is never confirmed (the writer is AI)."""
        cons = (getattr(self, "cfg", None) or {}).get("consent") or {}
        q = low[:600]
        real = [o for o in opts if not re.match(r"\W*(select|choose|--|please select)", str(o), re.I)]

        def pick(rx_yes, rx_no=None):
            got = next((o for o in real if rx_yes.search(o) and not (rx_no and rx_no.search(o))), None)
            if got is None:
                return _UNSET
            return [got] if kind == "checkbox_group" else got

        if kind == "checkbox_single" and getattr(self, "_group_n", {}).get(_group_id(f), 1) > 1:
            return _UNSET                      # one box of a group: the group is decided as a whole (_pick_in_groups)
        if kind == "checkbox_single":
            q = (str(f.get("question") or "") + " " + str(f.get("label") or "")).lower()[:600]
            terms = str(f.get("context") or "")
            waiver = bool(terms and TERMS_WAIVER_RX.search(terms))
            if waiver and not cons.get("terms_with_waivers"):
                return None                    # the terms above this box give up a right (arbitration and the like): never ticked
            if cons.get("sign_attestations") and not AI_WORDS.search(q) and (
                    str(f.get("key") or "") == "formField-acceptTermsAndAgreements" and terms
                    or self._SIGN_Q.search(q) or (terms and self._SIGN_Q.search(terms) and re.match(r"\W*(yes|i agree|i accept|agree|accept|i acknowledge)\b", str(f.get("label") or ""), re.I))
                    or (cons.get("consent_boxes") and f.get("required") and self._CONSENT_BOX.search(q)
                        and not self._NOT_CONSENT.search(str(f.get("label") or ""))
                        and not LEGAL_RX.search(str(f.get("label") or "") if cons.get("terms_with_waivers") else q)
                        and not QUALIFY_CERT_RX.search(q) and not AI_POLICY_RX.search(q)
                        and not re.search(r"\b(image|likeness|voice|photograph|recording|biometric|marketing|newsletter|promotional)\b", q))):
                if waiver:
                    self._log(f"      (ticked {str(f.get('label') or '')[:60]!r}: the terms it points to include arbitration or a waiver, "
                              f"which you allowed for consent boxes)")
                return True                    # the application's terms: privacy, truthful answers, e-signature (as you allowed)
        # did you sign a non-compete / are you bound by a restrictive agreement -> No (never 'would you be willing to sign')
        rf = str(self.facts.get("restrictive_agreements") or "").strip().lower()
        if rf.startswith("n") and self._RESTRICT_Q.search(q) and not re.search(r"(willing|agree|able) to (sign|enter|be bound)|would you (sign|be willing)|if (required|hired|offered)", q):
            if has_opts:
                got = pick(re.compile(r"^\W*no\b|n/?a\W.{0,20}no such|not applicable|i (do not|don.t) have|none", re.I))
                if got is not _UNSET:
                    return got
            elif kind in ("text", "textarea") and len(q) < 300:
                return "No"
        ob = str(self.facts.get("outside_business") or "").strip().lower()
        if ob.startswith("n") and self._OUTSIDE_BIZ_Q.search(q) and has_opts:
            got = pick(re.compile(r"^\W*no\b", re.I))
            if got is not _UNSET:
                return got
        if ob.startswith("y") and self._OUTSIDE_BIZ_Q.search(q):
            if has_opts:                       # you own Envy LLC (registered 2026-12-20): answer Yes
                got = pick(re.compile(r"^\W*yes\b", re.I))
                if got is not _UNSET:
                    return got
            elif kind in ("text", "textarea") and self.facts.get("outside_business_detail"):
                return str(self.facts["outside_business_detail"])
        yes_rx = re.compile(r"^\W*yes\b|\b(i )?(hereby )?(authorize|consent|agree|acknowledge|accept)\b", re.I)
        no_rx = re.compile(r"\b(do not|don.t|not) (authorize|consent|agree|accept)|decline|disagree|refuse|^\W*no\b", re.I)
        if has_opts and cons.get("consent_boxes") and not re.search(r"arbitrat|\bjury\b|class[- ]action", q) and \
                str(self.facts.get("background_check_consent") or "").lower().startswith("y") and \
                re.search(r"background (check|screening|investigation)|consumer report|investigative consumer|\bfcra\b|"
                          r"disclosure and (general )?authorization", q) and (not TERMS_WAIVER_RX.search(q) or cons.get("terms_with_waivers")):
            got = pick(yes_rx, no_rx)          # a background-check authorization: you consent to background checks (2026-11-25)
            if got is not _UNSET:
                return got
        if has_opts and cons.get("consent_boxes") and re.search(r"(candidate|talent) (pool|community|database|network)|"
                                                                r"future (job )?(opportunities|openings|positions|roles|vacancies)", q) \
                and re.search(r"consent|agree|keep|retain|store|process|consider", q) and not LEGAL_RX.search(q):
            got = pick(yes_rx, no_rx)          # kept on file for later openings: more chances, nothing given up
            if got is not _UNSET:
                return got
        if LEGAL_RX.search(q) or HUMAN_CHECK_RX.search(q):
            return _UNSET                      # arbitration / waivers: never agreed to here
        # an employer's AI screening tool: consent
        if cons.get("ai_screening_consent") and self._AI_SCREEN.search(q) and not self._APPLICANT_AI.search(q):
            if has_opts:
                return pick(re.compile(r"\b(i )?(consent|agree|opt[- ]?in|participate|allow|accept)\b|^\W*yes\b", re.I),
                            re.compile(r"\b(do not|don.t|not) (consent|agree|participate|allow)|opt[- ]?out|decline|disagree|refuse", re.I))
            if kind == "checkbox_single" and not re.search(r"opt[- ]?out|do not|don.t", q[:120]):
                return True
            return _UNSET
        if not cons.get("sign_attestations") or AI_WORDS.search(q) or QUALIFY_CERT_RX.search(q) or \
                re.search(r"\b(image|likeness|voice|photograph|recording|video|biometric)\b", q):
            return _UNSET
        # 'I certify my answers are true' / e-signature / privacy and EEO notices
        if self._SIGN_Q.search(q) or (has_opts and real and all(re.match(r"\W*(i )?(do not |don.t )?(agree|acknowledge|accept|confirm)", o, re.I) for o in real)):
            if kind == "wddate" or (kind in ("date", "text") and re.search(r"\bdate\b", str(f.get("label", "")).lower()[-40:])):
                return date.today().strftime("%m/%d/%Y")          # the date of the sign-off
            if has_opts:
                return pick(self._YES_OPT, self._NO_OPT)
            if kind == "checkbox_single":
                return True
            if kind in ("text", "textarea") and re.search(r"signature|sign (here|below)|type your (full )?(legal )?name|full (legal )?name", q):
                return self.facts.get("full_name") or _UNSET
            if kind in ("text",) and re.search(r"\binitials?\b", q):
                n = str(self.facts.get("full_name") or "").split()
                return "".join(x[0].upper() for x in n) or _UNSET
        return _UNSET

    def _start_date(self) -> str | None:
        """The date you could start, as MM/DD/YYYY: facts.earliest_start_date_value, else read from earliest_start_date
        ('Two weeks after an offer' -> two weeks from today; 'Immediately' -> today)."""
        v = str(self.facts.get("earliest_start_date_value") or "").strip()
        if v:
            return v
        txt = str(self.facts.get("earliest_start_date") or "")
        m = re.search(r"(\d+|one|two|three|four)\s+weeks?", txt, re.I)
        if m:
            n = {"one": 1, "two": 2, "three": 3, "four": 4}.get(m.group(1).lower(), None) or int(m.group(1))
            return (date.today() + timedelta(days=7 * n)).strftime("%m/%d/%Y")
        if re.search(r"immediate|now|asap", txt, re.I):
            return date.today().strftime("%m/%d/%Y")
        return None

    def _ok_places(self) -> list[str]:
        return [str(x).lower().strip() for x in (self.facts.get("relocation_ok_locations") or []) if str(x).strip() and str(x) != "*"]

    def _place_options(self, opts: list[str]) -> list[str]:
        """The listed places you would work in (your relocation list, matched by city name), and any remote choice."""
        ok = self._ok_places()
        city = lambda x: re.split(r",", x)[0].strip()
        got = [o for o in opts if any(re.search(r"(?<![\w-])" + re.escape(city(x)) + r"(?![\w-])", o.lower()) for x in ok if city(x))]
        return got or [o for o in opts if re.search(r"\bremote\b|virtual|work from home", o, re.I)]

    def _everyday(self, f, low, kind, opts, has_opts):
        """Ordinary questions seen on real forms (2026-10-08 to 10-15) that ended applications: how to contact you, where you
        would work, relocation, whether you can do the job, gender drawn as F / M / U, other-employer questions, a 'contact
        number' box, a required 'additional documents' upload, an optional links box."""
        q = low[:600]
        lab = str(f.get("label", "")).lower()
        real = [o for o in opts if not re.match(r"\W*(select|choose|--|please select)", str(o), re.I)]
        one = lambda o: [o] if kind == "checkbox_group" else o
        if kind == "checkbox_single" and getattr(self, "_group_n", {}).get(_group_id(f), 1) > 1:
            return _UNSET
        if has_opts and real and re.search(r"(prefer|best way|how (should|would|can|may) we|preferred).{0,40}(contact|reach)|contact (method|preference)", q):
            sms = re.match(r"y", str(self.facts.get("sms_consent", "")), re.I)
            both = next((o for o in real if re.search(r"e-?mail", o, re.I) and re.search(r"\btext|sms", o, re.I)), None)
            mail = next((o for o in real if re.search(r"e-?mail", o, re.I) and not re.search(r"\btext|sms|phone|call", o, re.I)), None)
            got = (both if sms else None) or mail or both
            if got:
                return one(got)
        if has_opts and real and re.search(r"(location|office|city|cities|site)s?\W+(\w+\W+){0,3}(preference|prefer|interested|would you (like|be willing)|"
                                            r"(are you )?(open|willing) to work)|(which|what) (location|office|cit(y|ies)|site)s?\b|top location", q):
            jl = str(getattr(getattr(self, "_job", None), "location", "") or "").lower()
            jcity = re.split(r"[,(]", jl)[0].strip()
            mine = [o for o in real if jcity and len(jcity) > 2 and jcity in o.lower()]   # the office of the job applied to
            got = mine or self._place_options(real)
            if got:
                return got if kind == "checkbox_group" else got[0]
        if has_opts and real and re.search(r"relocat", q) and any(re.search(r"\b(own|company.s|my) expense|consider relocating|not willing", o, re.I) for o in real):
            if str(self.facts.get("willing_to_relocate", "")).lower().startswith("y"):
                got = next((o for o in real if re.search(r"^\W*yes\b.{0,60}(right circumstances|own expense)", o, re.I)), None) or \
                      next((o for o in real if re.match(r"\W*yes\b", o, re.I)), None)
                if got:
                    return one(got)
        if has_opts and real and re.search(r"(able|unable) to perform|essential functions", q):
            got = next((o for o in real if re.search(r"\bi am able\b|\bam able to perform|^\W*yes\b(?!.{0,15}unable)", o, re.I)
                        and not re.search(r"unable|not able", o, re.I)), None)
            if got and (re.search(r"reason to believe you are unable|unable to perform", q) is None or re.search(r"able", got, re.I)):
                return one(got)
        if has_opts and real and re.search(r"willing to work on-?site|work (on-?site|in (the )?office)", q) and \
                any(re.match(r"\W*yes,? i am willing", o, re.I) for o in real):
            if str(self.facts.get("open_to_onsite", "yes")).lower().startswith("y") and self._location_ok():
                return one(next(o for o in real if re.match(r"\W*yes,? i am willing", o, re.I)))
        if has_opts and real and (re.search(r"\bgender\b|\bsex\b", q) or
                                  {_norm(o) for o in real} <= {"female", "male", "non binary", "nonbinary", "f", "m", "u", "x", "other"}):
            if {_norm(o) for o in real} <= {"f", "m", "u", "x"}:
                g = str(self.facts.get("gender") or "").strip().lower()[:1]
                got = next((o for o in real if _norm(o) == g), None) if g in ("m", "f") else next((o for o in real if _norm(o) == "u"), None)
                if got:
                    return one(got)
            elif not re.search(r"\bgender\b|\bsex\b", q):
                return self._demo_option("gender", self.facts.get("gender"), real, kind) or _UNSET
        if has_opts and real and re.search(r"(currently|presently|now)\W+(\w+\W+){0,2}(a |an )?(full[- ]time|part[- ]time|[\w/-]+[ /-])*employee (or [\w ]+ )?of", q) and \
                not re.search(r"\b(were|have you ever|previously|formerly)\b", q) and \
                not re.search(re.escape(str(self.facts.get("current_company") or "~none~").lower()), q):
            got = next((o for o in real if re.match(r"\W*no\b", o, re.I)), None)
            if got:
                return one(got)
        if re.search(r"phone (device |number )?type|(type|kind|make|model|brand) of (smart ?|cell ?|mobile )?(phone|device|number)|"
                     r"device type|phone (kind|category)|which (smart ?)?phone", q) and \
                not re.search(r"country|code|extension", q):
            # your phone is a mobile (an iPhone): 'Mobile' / 'Cell' / 'Personal Primary', never a work or home line
            if has_opts and real:
                got = next((o for pat in (r"mobile|cell|iphone|smart ?phone|wireless", r"personal (primary|mobile|cell)", r"^\W*personal\b")
                            for o in real if re.search(pat, o, re.I) and not re.search(r"business|work|office|fax|pager|landline", o, re.I)), None)
                if got:
                    return one(got)
                if kind in ("combobox", "select"):
                    return PHONE_ANY
            elif kind in ("text", "textarea"):
                if re.search(r"(make|model|brand|kind of (smart)?phone|iphone|android|ios)", q):
                    return str(self.facts.get("phone_device") or "iPhone")
                return str(self.facts.get("phone_type") or "Mobile")
        if kind in ("number", "tel", "text") and re.fullmatch(r"\W*(contact|phone|mobile|cell)( phone)? (number|no\.?)\W*\*?\W*", lab):
            digits = re.sub(r"\D", "", str(self.facts.get("phone") or ""))[-10:]
            if digits:
                return digits if kind == "number" else self.facts.get("phone")
        where = (str(f.get("sel") or "") + " " + str(f.get("key") or "") + " " + str(f.get("hint") or "")).lower()
        if kind in ("text", "number") and re.search(r"(min(imum)?|max(imum)?|from|to|low|high)\W*(desired)?\W*(salary|pay|compensation|wage)|"
                                                    r"(salary|pay|compensation|wage)\W*(min|max|from|to|low|high)", where):
            nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]{3,}", str(self.facts.get("salary_expectation") or ""))]
            if nums:
                hi_end = bool(re.search(r"max|to\b|high", where))
                v = nums[-1] if hi_end and len(nums) > 1 else nums[0]
                return f"{v:.0f}"         # one end of your range, as the plain number such a box takes
        if kind == "text" and re.search(r"mm.?dd.?yyyy|dd.?mm.?yyyy|yyyy.?mm.?dd", str(f.get("ph") or ""), re.I) and \
                re.search(r"start|availab|begin|able to work", lab) and not re.search(r"birth|graduat|employ|work history|job", lab):
            return self._start_date()             # a date box for 'Available to Start': a date, not 'Two weeks after an offer'
        dob = str(self.facts.get("date_of_birth") or "").strip()
        m_dob = re.fullmatch(r"(\d{1,2})[/.-](\d{1,2})[/.-](\d{4})", dob)
        if not m_dob and (iso := re.fullmatch(r"(\d{4})[/.-](\d{1,2})[/.-](\d{1,2})", dob)):    # the secret written 1995-11-18
            m_dob = re.fullmatch(r"(\d+)/(\d+)/(\d+)", f"{iso.group(2)}/{iso.group(3)}/{iso.group(1)}")
        if m_dob and re.search(r"birth|\bdob\b|when were you born", q) and not re.search(r"place of birth|country of birth|birth ?place|city of birth|state of birth", q):
            mm, dd, yy = int(m_dob.group(1)), int(m_dob.group(2)), m_dob.group(3)
            month = date(2000, mm, 1).strftime("%B")
            if has_opts and real:
                if re.search(r"month", q) and not re.search(r"\bday\b", q):
                    got = next((o for o in real if re.match(rf"\W*(0?{mm}\b|{month}|{month[:3]}\b)", o, re.I)), None)
                    return one(got) if got else _UNSET
                if re.search(r"\bday\b", q) and not re.search(r"month|year", q):
                    got = next((o for o in real if re.fullmatch(rf"\W*0?{dd}\W*", o)), None)
                    return one(got) if got else _UNSET
                if re.search(r"\byear\b", q) and not re.search(r"month|day", q):
                    got = next((o for o in real if o.strip() == yy), None)
                    return one(got) if got else _UNSET
                return _UNSET
            if re.search(r"month and (birth )?day|month/day|mm/dd(?!/)|do not (provide|include) the year|without the year", q):
                return f"{mm:02d}/{dd:02d}"
            if re.search(r"birth ?date|date of birth|\bdob\b|when were you born", q):
                return f"{mm:02d}/{dd:02d}/{yy}"
        # certifications and licenses: you hold none (a driver's license is a separate question)
        if str(self.facts.get("certifications") or "").strip().lower() in ("none", "no") and \
                re.search(r"certif|licen[cs]e|licensure|\bseries \d+|finra|\bcpa\b|\bpmp\b|six sigma|\bcfa\b|\bcapm\b", q) and \
                not re.search(r"driver|driving|willing|able to obtain|obtain|pursue|within \d|plan to|intend to|certify (that|the|this)|i certify", q):
            if has_opts and real:
                got = next((o for o in real if re.search(r"(do not|don.t) (currently )?(possess|have|hold)|^\W*none\b|not applicable|^\W*n/?a\b|^\W*no\b", o, re.I)), None)
                if got:
                    return one(got)
            elif kind in ("text", "textarea") and len(q) < 250:
                return "None"
        if kind == "wdprompt" and re.match(r"\W*(field of study|major|area of study|discipline|concentration)\W*\*?\W*$", lab) and self.facts.get("major"):
            # Workday's own list may not have your exact major: the nearest ones are tried in turn (a required Field of
            # Study left empty held 'My Experience' with 'Field of Study is required')
            major = str(self.facts["major"])
            near = [major]
            if re.search(r"industrial", major, re.I):
                near += ["Industrial Engineering", "Engineering"]          # (each miss costs Workday ~8 s: few, likely ones)
            elif re.search(r"engineer", major, re.I):
                near += ["Engineering"]
            return near + ["Other"]
        if kind == "url" and re.search(r"additional links?|other links?|links?\b", lab) and re.search(r"optional", lab):
            return self.facts.get("linkedin") or ""
        return _UNSET

    def _month_year(self, txt: str):
        m = re.search(r"([A-Za-z]{3})[a-z]*\.?\s+(\d{4})", txt or "")
        if not m or m.group(1).lower() not in self._MONTHS:
            return None
        return f"{self._MONTHS[m.group(1).lower()]:02d}/01/{m.group(2)}"

    def _experience_answers(self, fields) -> dict:
        """Work-history blocks (Workday 'Work Experience 1, 2 ...': Job Title, Company, Location, I currently work here, From,
        To, Role Description) filled from profile.yaml experience, newest first. Returns {field id: value or None}."""
        labs = [(f, _norm(re.sub(r"[*\u2731]|\(required\)", "", f.get("label", "")))) for f in fields]
        if not (any(l in ("job title", "position") for _, l in labs) and any(l in ("company", "company name", "employer") for _, l in labs)):
            return {}
        jobs = list(self.profile.get("experience") or [])
        seen: dict = {}
        out = {}
        for f, l in labs:
            if f.get("yearOnly") or re.search(r"YearAttended", str(f.get("key") or ""), re.I):
                continue                                   # a school's From / To years (see _education_years), not a job's dates
            key = {"job title": "title", "title": "title", "company": "company", "company name": "company", "employer": "company",
                   "location": "location", "from": "from", "start date": "from", "to": "to", "end date": "to",
                   "role description": "desc", "description": "desc", "i currently work here": "current",
                   "position": "title", "currently working here": "current", "responsibilities": "desc", "duties": "desc",
                   "job duties": "desc", "job responsibilities": "desc", "duties and responsibilities": "desc",
                   "description of duties": "desc", "summary of duties": "desc"}.get(l)   # Paylocity's Work History
            if not key:
                continue
            where = (str(f.get("sel") or "") + " " + str(f.get("key") or "") + " " + str(f.get("hint") or "")).lower()
            if key in ("from", "to", "location", "desc") and re.search(r"salary|pay|compens|wage|education|school|degree", where):
                continue          # a pay range's 'to' box or a school's dates, not a job's (Paylocity: '$ ... to $ ...')
            if key in ("from", "to") and f.get("kind") not in ("wddate", "date") and not re.search(r"work|employ|experience|job|history", where) \
                    and not re.search(r"mm.?(dd.?)?yy", str(f.get("ph") or ""), re.I):
                continue          # a plain 'to' box that is not a date of a job
            n = seen.get(key, 0)
            seen[key] = n + 1
            if n >= len(jobs):
                out[f["id"]] = None
                continue
            j = jobs[n]
            dates = str(j.get("dates", ""))
            parts = re.split(r"\s*[–—-]\s*", dates, maxsplit=1)
            now = bool(re.search(r"present|current|now", dates, re.I))
            if key == "title":
                out[f["id"]] = j.get("title") or None
            elif key == "company":
                out[f["id"]] = j.get("company") or None
            elif key == "location":
                out[f["id"]] = j.get("location") or None
            elif key == "from":
                out[f["id"]] = self._month_year(parts[0])
            elif key == "to":
                out[f["id"]] = None if now else self._month_year(parts[1] if len(parts) > 1 else "")
            elif key == "desc":
                out[f["id"]] = (" ".join((b.get("text", "") if isinstance(b, dict) else str(b)) for b in (j.get("bullets") or []))[:1900]) or None
            elif key == "current":
                out[f["id"]] = True if now else ""
        return out

    def _letters_for(self, f: dict) -> bool:
        """Is a cover letter written for this box? cover_letters: true = every cover-letter box, 'required' = only a box
        the form requires (an application is no longer dropped for want of one), false = never."""
        cl = self.cfg.get("cover_letters", False)
        if self.cfg.get("cover_letters_local") and self._job is not None and la_area(getattr(self._job, "location", "") or ""):
            return True              # a local Los Angeles job: a letter wherever the form has a box for one
        if isinstance(cl, str):
            return cl.strip().lower() in ("true", "yes", "all") or (cl.strip().lower() == "required" and bool(f.get("required")))
        return bool(cl)

    def _education_years(self, fields) -> dict:
        """Workday's Education block asks 'From' and 'To (Actual or Expected)' as bare years. They are the first and last
        year of your degree in profile.yaml (Education 1 = your first entry, and so on). Returns {field id: year or None};
        a year the profile does not give is left for you, never made up."""
        out: dict = {}
        seen: dict = {}
        edus = list(self.profile.get("education") or [])
        has_school = any(re.match(r"(school|degree|discipline|university|college|field of study)\b", _norm(x.get("label", ""))) for x in fields)
        for f in fields:
            key = str(f.get("key") or "")
            which = "first" if re.search(r"firstYearAttended", key, re.I) else "last" if re.search(r"lastYearAttended", key, re.I) else None
            if which is None and f.get("yearOnly") and re.search(r"education|school|degree", str(f.get("sel") or "") + " " + key, re.I):
                lab = _norm(re.sub(r"[*\u2731]", "", f.get("label", "")))
                which = "first" if lab in ("from", "start year", "first year attended") else \
                    "last" if (lab == "to" or lab.startswith("to ") or "last year" in lab or "end year" in lab) else None
            part = "year"
            if which is None:
                # other sites' Education block (Greenhouse): 'Start date month', 'Start date year', 'End date month',
                # 'End date year'. They are your degree's dates. (Read as a job's start date, 'Start date year' was
                # answered 'Two weeks after an offer', and the writer made up an end year.)
                m = re.fullmatch(r"(start|end) (date )?(month|year)", _norm(re.sub(r"[*\u2731]", "", f.get("label", ""))))
                if m and not has_school:
                    out[f["id"]] = None                    # such a box with no school next to it: not guessed (it is not 'when can you start')
                    continue
                if m:
                    which, part = ("first" if m.group(1) == "start" else "last"), m.group(3)
            if which is None:
                continue
            n = seen.get((which, part), 0)
            seen[(which, part)] = n + 1
            when = str((edus[n].get("date") or edus[n].get("dates") or "") if n < len(edus) else "")
            years = re.findall(r"(?:19|20)\d{2}", when)
            if part == "month":
                months = [x.lower()[:3] for x in re.findall(r"\b(jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*\.?\b", when, re.I)]
                mon = (months[0] if which == "first" else months[-1]) if len(months) > 1 or (months and which == "last") else None
                val = None
                if mon:
                    i_m = _MONTHS.index(mon)
                    opts = [str(o) for o in (f.get("options") or [])]
                    val = next((o for o in opts if o.strip().lower()[:3] == mon), None) or \
                        next((o for o in opts if re.fullmatch(r"0?%d" % (i_m + 1), o.strip())), None) or \
                        (None if opts else _MONTH_NAMES[i_m])
                out[f["id"]] = val
            elif which == "first":
                out[f["id"]] = years[0] if len(years) > 1 else None     # one year alone is the graduation year, not the start
            else:
                out[f["id"]] = years[-1] if years else None
        return out

    def _meets_minimums(self) -> bool:
        """True when the posting being applied to asks for no more than you have: entry/early level (at most 2 required years;
        you have 3+ years of work), a bachelor's at most, no professional license and no security clearance."""
        job = getattr(self, "_job", None)
        if job is None:
            return False
        from . import level
        from .sources import LICENSE_RX
        desc = job.description or ""
        lo, hi = level.pay_range(desc)
        lv = level.classify(job.title, desc, lo, hi)
        if not lv.eligible or lv.level > 1 or level.ADV_DEGREE_REQ.search(desc) or LICENSE_RX.search(job.title):
            return False
        if re.search(r"\b(license[d]? (required|is required)|must (be|hold)[^.]{0,30}licen[sc]e|certified (public|professional)|"
                     r"(cpa|pmp|pe|cdl|rn)\b[^.]{0,20}required|bilingual[^.]{0,30}required|fluen[ct][^.]{0,40}(required|must))", desc, re.I):
            return False
        return True

    # ------------------------------------------------------------------ special cases
    def _special(self, f, low, kind, opts, has_opts):
        """Rules that need more than a fact lookup. Returns _UNSET when none applies, None when the job must be skipped."""
        optionish = has_opts or kind == "checkbox_single"
        if has_opts and re.search(r"(ever|currently) (had|have|been).{0,40}(sanction|disciplin|excluded|debarred|suspended|revoked)|"
                                  r"licen[sc]e.{0,40}(ever been )?(suspended|revoked|restricted|surrendered)|"
                                  r"(excluded|debarred|suspended) from (any )?(federal|state|medicare|medicaid)", low):
            got = pick_option(opts, "No")
            if got:
                return got                             # you hold no professional license and have never been sanctioned
        if has_opts and re.search(r"(do|does) you (have|maintain|use) (a |an )?(personal |public |active )?linkedin|"
                                  r"linkedin (profile|account)\W*$", low) and self.facts.get("linkedin"):
            got = pick_option(opts, "Yes")
            if got:
                return got                             # you have a LinkedIn profile
        if (has_opts or kind in ("text", "textarea")) and re.search(
                r"are you (currently )?(subject to|bound by|a party to|under)\b.{0,80}(agreement|restriction|non-?compete|non-?solicit|covenant|contract)|"
                r"(do|does) (you|your).{0,30}(have|hold).{0,30}(non-?compete|non-?solicit|contractual restriction)", low):
            return pick_option(opts, "No") if has_opts else "No"      # you are not bound by a non-compete or similar agreement
        if kind == "checkbox_group" and opts and re.search(r"(office|location)s?\W.{0,40}(interest|prefer|consider|open to|willing)|which (office|location)", low):
            ok = [str(x).lower() for x in self.facts.get("relocation_ok_locations", []) or []]
            got = [o for o in opts if any(re.search(r"(?<![a-z])" + re.escape(x) + r"(?![a-z])", o.lower()) for x in ok)
                   or re.search(r"remote", o, re.I)]
            if got:
                return got                               # the offices in the places you would live
        if has_opts and opts and re.search(r"relocat", low) and any(re.search(r"willing to relocate", o, re.I) for o in opts):
            if self._location_ok(low):
                got = next((o for o in opts if re.match(r"\W*yes,? i am willing to relocate", o, re.I)), None) or \
                      next((o for o in opts if re.search(r"willing to relocate", o, re.I) and not re.match(r"\W*no\b", o, re.I)), None)
            else:
                got = next((o for o in opts if re.match(r"\W*no\b", o, re.I)), None)
            if got:
                return [got] if kind == "checkbox_group" else got
        if has_opts and opts and re.search(r"\breside|\bresidents?\b|\bresidency\b|live in (one|any) of", low) and \
                any(re.search(r"(do not|don.t|not) (currently )?reside|(currently )?reside in (one|any)|i (do not|don.t) live|i live in", o, re.I) for o in opts):
            home = str(self.facts.get("state") or "Colorado")
            states_txt = low + " " + " ".join(o.lower() for o in opts)
            listed = bool(re.search(r"(?<![a-z])" + re.escape(home.lower()) + r"(?![a-z])", states_txt)) or \
                bool(re.search(r"(?<![a-z])co(?![a-z])", f.get("label", "")))
            neg = re.compile(r"(do not|don.t|not) (currently )?(reside|live)|none of", re.I)
            if listed:
                got = next((o for o in opts if not neg.search(o) and re.search(r"reside|live", o, re.I) and
                            re.search(re.escape(home), o, re.I)), None) or \
                      next((o for o in opts if not neg.search(o) and re.search(r"reside|live", o, re.I)), None)
            else:
                got = next((o for o in opts if neg.search(o)), None)       # you live in Colorado, which is not on their list
            if got:
                return [got] if kind == "checkbox_group" else got
        qpart = low.split("?")[0] if "?" in low[:400] else low
        # the clause that asks ('This role is not eligible for sponsorship, are you eligible...?' asks 'are you eligible'): a
        # 'not' or 'cannot' in a statement before it does not make the question a negated one
        ask_c = re.split(r"[.,;:]\s+(?=(?:are|do|does|did|will|would|can|could|have|has|is|were|was)\b)", asked_sentence(low))[-1]
        if has_opts and NEG_Q_RX.search(_benign(ask_c if "?" in ask_c else qpart)) and NEG_TOPIC_RX.search(low) and \
                not re.search(r"\breferences?\b", low):
            return None                      # negated yes/no question about authorization / location: too easy to answer backwards
                                             # (references: read the right way round in _infer)
        if optionish and re.search(r"investigative consumer report|consumer report|background (check|screening|investigation)|"
                                   r"criminal (background|history) check|employment verification", low) and \
                re.search(r"understand|agree|authori[sz]e|consent|acknowledge", low) and not LEGAL_RX.search(low):
            if kind == "checkbox_single":
                return True
            got = next((o for o in opts if re.search(r"^\W*(yes|i agree|i understand|i consent|i authori|agree)", o, re.I)), None)
            if got:
                return [got] if kind == "checkbox_group" else got   # a background check you have said you are fine with
        if optionish and LEGAL_RX.search(low):
            return None                      # arbitration / waiver / non-compete: never agreed to automatically
        if optionish and AI_POLICY_RX.search(low) and not re.search(r"did you|have you|do you use|will you use", low):
            return None                      # AI-in-the-application policies: the writer is AI, so never confirm them
        if has_opts and QUALIFY_CERT_RX.search(low):
            if self._meets_minimums():
                return pick_option(opts, "Yes")  # entry-level posting, no license / graduate degree / clearance: you meet them
            return None                      # otherwise never certify qualifications for the user
        if kind in ("text", "textarea") and ACK_RX.search(low) and re.search(r"true|accurate|correct|complete|truthful", low) \
                and not (LEGAL_RX.search(low) or AI_WORDS.search(low)):
            return self.facts.get("full_name")   # 'I certify my answers are true' typed-signature box
        if kind in ("text", "textarea", "number") and re.search(r"salary|compensation|pay\b|rate|expect", low) and \
                re.search(r"per month|monthly|a month|/ ?month", low):
            nums = [float(x.replace(",", "")) for x in re.findall(r"\d[\d,]{3,}", str(self.facts.get("salary_expectation", "")))]
            if len(nums) >= 2:
                lo, hi = round(nums[0] / 12 / 100) * 100, round(nums[1] / 12 / 100) * 100
                return f"{lo:.0f}" if kind == "number" else f"${lo:,.0f} to ${hi:,.0f} per month"
        if (has_opts or kind == "text") and re.search(r"(current|existing|active)\W+(\[?[\w&.\]-]+\]?\W+)?(member(ship)?|customer|client|subscriber|"
                                                       r"student|patient)\b|are you (a|an) (member|customer|client|subscriber)", low):
            return pick_option(opts, "No") if has_opts else "No"      # not a member / customer of the employer
        if (has_opts or kind == "text") and re.search(r"(ever|previously)\W+(been\W+)?(interviewed|interview)\b|interviewed (at|with|for)\b", low):
            return pick_option(opts, "No") if has_opts else "No"
        if (has_opts or kind == "text") and re.search(r"(ever|previously)\W+applied|applied (to|for|at|with)\W.{0,60}(before|previously|in the past)", low):
            company = getattr(self._job, "company", "") if self._job else ""
            yes = company in self.applied_before
            return pick_option(opts, "Yes" if yes else "No") if has_opts else ("Yes" if yes else "No")
        if has_opts and re.search(r"camera|webcam|on video|video (interview|call)|video on", low) and re.search(r"\b(on|enabled?|able|can you|will you|confirm|comfortable)\b", low):
            return pick_option(opts, "Yes")          # ordinary interview logistics
        if has_opts and (m := re.search(r"lift\w*\W+(?:up to |at least |over |up to a? ?)?(\d+)\s*(?:lbs?|pounds)", low)):
            cap = float(self.facts.get("can_lift_lbs") or 0)
            yes = pick_option(opts, "Yes")
            return yes if (cap and float(m.group(1)) <= cap and yes) else None
        if has_opts and RESIDE_RX.search(low) and not re.search(r"relocat|willing|open to|hybrid|on-?site", low):
            return self._reside(low, opts, kind)
        if kind == "checkbox_group" and opts and re.search(r"availab|which (days|shifts)|days? (can|are|do) you|shifts? (can|are|do) you|when (can|are) you", low):
            return list(opts)                # open availability: every day / shift offered
        pay_words = re.search(r"pay rate|rate type|rate of pay|pay (type|basis|frequency)|(hourly|salary|compensation|wage)", low[:160])
        if has_opts and re.search(r"pay (rate )?type|rate type|pay basis|(salary|compensation|pay) (type|basis)", low[:120]) \
                and not re.search(r"current|previous|history", low[:120]):
            # 'Desired Pay Rate Type: Hourly / Salary': your pay expectation is a yearly salary
            got = next((o for o in opts if not PLACEHOLDER_OPT.match(o) and re.search(r"salar|annual|year", o, re.I)), None)
            if got:
                return [got] if kind == "checkbox_group" else got
        if has_opts and not pay_words and kind in ("select", "radio", "combobox") and re.search(
                r"\brate\b|rating|proficien(cy|t) (level|in|with)|(level|degree) of (proficiency|expertise|experience|knowledge|skill|familiarity)|how (proficient|skilled|experienced|comfortable|familiar)|skill level|experience level|familiarity (with|level)|self.?assess|expertise", low) \
                and not re.search(r"years?|language|spanish|english|fluen|verbal|written|speaking|reading|writing", low):
            got = self._rate(low, [o for o in opts if not PLACEHOLDER_OPT.match(o)])      # ('pay rate' is not a rating; 'Select One' is not a level)
            if got:
                return got
        if has_opts and re.search(r"age (range|group|bracket)|how old|your age\b", low):
            for o in opts:
                m = re.match(r"\D*(\d{2})\s*(?:-|to|–|and)\s*(\d{2})", o)
                if m and int(m.group(1)) <= 22 <= int(m.group(2)):
                    return o
                m = re.match(r"\D*(\d{2})\s*\+", o)
                if m and int(m.group(1)) <= 22:
                    return o
        if has_opts and re.search(r"which (office|location|city|hub|site)\b|(office|location|city) (are you|you are|you.re) (applying|interested)", low) \
                and not re.search(r"prefer|first choice|top", low):
            jl = norm_location(self._job.location if self._job else "")
            got = next((o for o in opts if len(o) > 2 and jl and (o.lower().split(",")[0].strip() in jl)), None)
            return ([got] if kind == "checkbox_group" else got) if got else None
        if has_opts and re.search(r"(top|first|preferred?|preference)\W+(\w+\W+)?(office|location|city)|which (office|location|city)\W.{0,30}(prefer|interest)", low):
            pref = ["denver", "boulder", "colorado", "los angeles", "new york", "remote"]
            for p in pref:
                got = next((o for o in opts if p in o.lower()), None)
                if got:
                    return [got] if kind == "checkbox_group" else got
            return None
        return _UNSET

    _GENERIC_DOMAIN = re.compile(
        r"operations?|project|program|management|supply|procure|logistic|propert|facilit|maintenance|data|analy|excel|sql|python|quickbooks|"
        r"customer|professional|relevant|related|work|this (field|role|position|industry)|the (field|role|industry)|similar|business|process|"
        r"administrative|office|coordinat|vendor|inventory|planning|finance|accounting|bookkeeping|hospitality|construction|real estate", re.I)

    def _names_unlisted_tool(self, text: str) -> bool:
        """True for 'years of experience with Salesforce / SAP / Tableau ...' when that named tool is not in the profile skills."""
        m = re.search(r"\b(?:with|using|in|on)\s+([A-Za-z0-9][A-Za-z0-9+#./&\- ]{1,40})", text)
        if not m:
            return False
        cand = re.split(r"[?,;:()]| and | or ", m.group(1))[0].strip()
        if not cand or self._GENERIC_DOMAIN.search(cand):
            return False
        c = cand.lower()
        if any(c in s or s in c for s in self.skills if len(s) > 2):
            return False
        return bool(re.search(r"[A-Z]", cand)) or len(cand.split()) == 1

    _COURSE_TERMS = ("supply chain", "optimization", "simulation", "probability", "statistic", "regression", "data analysis", "project management",
                     "accounting", "economics", "systems engineering", "requirements", "workflow", "process improvement", "sop", "scheduling", "budget",
                     "microsoft project", "quickbooks", "google workspace", "powerpoint", "word", "sql", "python", "excel")

    def _skill_level(self, low: str) -> int:
        """0 none, 1 beginner, 2 intermediate, 3 advanced: from the skills and coursework in the profile only."""
        best = 0
        for raw, plain in zip(self.skills_raw, self.skills):
            if len(plain) > 1 and re.search(r"(?<![\w+#])" + re.escape(plain) + r"(?![\w+#])", low):
                best = max(best, 3 if "advanced" in raw else 2)
        if best == 0 and any(t in low for t in self._COURSE_TERMS):
            best = 2
        return best

    _RANK = ((0, r"\b(none|no experience|not familiar|never|no knowledge)\b"), (1, r"\b(beginner|basic|novice|entry|limited|fundamental|elementary|some)\b"),
             (2, r"\b(intermediate|moderate|working|competent|proficient|average|good|solid)\b"), (3, r"\b(advanced|strong|high|very good|skilled)\b"),
             (4, r"\b(expert|master|exceptional|highest|guru)\b"))

    def _rate(self, low: str, opts: list[str]):
        lvl = self._skill_level(low)
        ranked = []
        for o in opts:
            r = next((k for k, rx in self._RANK if re.search(rx, o, re.I)), None)
            ranked.append(r)
        if opts and all(r is not None for r in ranked):
            want = [o for o, r in zip(opts, ranked) if r == lvl]
            if want:
                return want[0]
            below = [(r, o) for o, r in zip(opts, ranked) if r < lvl]
            return max(below)[1] if below else opts[0]
        nums = []
        for o in opts:
            m = re.match(r"\s*(\d+)", o)
            nums.append(int(m.group(1)) if m else None)
        if opts and all(n is not None for n in nums):
            order = sorted(range(len(opts)), key=lambda i: nums[i])
            pos = {0: 0.0, 1: 0.25, 2: 0.5, 3: 0.75}[lvl]
            return opts[order[round(pos * (len(opts) - 1))]]
        if len(opts) >= 3:      # unlabeled ordered scale (Entry / Mid / Senior, Somewhat / Very ...): the same position, lowest first
            return opts[round({0: 0.0, 1: 0.25, 2: 0.5, 3: 0.75}[lvl] * (len(opts) - 1))]
        return None

    def _statement_box(self, low, siblings=""):
        """A tick-box that states something about the applicant. True only when the statement is true for them.
        siblings: the labels of the other boxes of the same question, when the form lists them one by one."""
        if re.search(r"authori[sz]ed to work|eligible to work|legally (authorized|permitted|eligible)|right to work|work authori", low):
            if re.search(r"\bnot (authori|eligible|permitted)|unauthori", low):
                return None
            if re.search(r"(will|do|would)\W+(now\W+or\W+in\W+the\W+future\W+)?require\W+(\w+\W+)?sponsor|need\W+(\w+\W+)?sponsor", low) \
                    and not re.search(r"(not|n't|no|without)\W+(\w+\W+){0,3}(require|need|sponsor)", low):
                return None
            return True if re.match(r"y", str(self.facts.get("authorized_to_work_in_us", "")), re.I) else None
        if re.search(r"(do|will|does)\W+not\W+(now\W+or\W+in\W+the\W+future\W+)?require\W+(\w+\W+)?sponsor|without (visa )?sponsorship", low):
            return True if re.match(r"n", str(self.facts.get("requires_sponsorship_now_or_future", "")), re.I) else None
        if re.search(r"i am/was an? .{0,40}(appointee|senior employee|disclosure report filer|dod official|military officer|government official|"
                     r"federal employee|elected)|personally (and substantially )?(made a decision|participated|served) .{0,60}(government|contracting officer|"
                     r"source selection|program manager)|served as .{0,60}(contracting officer|source selection|program manager)", low):
            return ""                # post-government-service disclosures: you confirmed none of them is true, so the box stays unticked
        if re.match(r"\W*none of the (above|following)\b", low) and GOV_ROLE_RX.search(low + " " + siblings):
            return True              # ...so in such a group 'None of the above' is the true box, and the group needs one ticked
        if re.search(r"\b(at least|over|older than)\W+18\b|18 years", low) and re.match(r"y", str(self.facts.get("over_18", "")), re.I):
            return True
        return _UNSET

    def _years_option(self, low, opts, have: float, kind):
        """A canned 'years of X' number turned into the right choice: Yes/No for 'N+ years?' questions, a range for buckets."""
        yes, no = pick_option(opts, "Yes"), pick_option(opts, "No")
        if yes and no and len(opts) <= 3:
            m = YEARS_Q.search(low)
            if not m:
                return None
            need = float(m.group(1) or m.group(2))
            return yes if have >= need else no
        got = self._bucket(opts, have)
        if got is None:
            got = self._resolve({"kind": kind}, str(int(have) if have == int(have) else have), opts)
        return [got] if (got and kind == "checkbox_group" and not isinstance(got, list)) else got

    @staticmethod
    def _bucket(opts, have: float):
        """The option whose year range contains `have` ('1-3 years', '5+', 'less than 1'); the lower range when two touch."""
        best, best_hi = None, None
        for o in opts:
            t = o.lower().replace("–", "-").replace("—", "-")
            if (m := re.search(r"(\d+(?:\.\d+)?)\s*(?:-|to)\s*(\d+(?:\.\d+)?)", t)):
                lo, hi = float(m.group(1)), float(m.group(2))
            elif (m := re.search(r"(?:less than|under|fewer than|up to)\s*(\d+(?:\.\d+)?)", t)):
                lo, hi = 0.0, float(m.group(1)) - 0.01
            elif (m := re.search(r"(\d+(?:\.\d+)?)\s*\+|(\d+(?:\.\d+)?)\s*(?:or more|and (?:up|over|above))|(?:more than|over|at least)\s*(\d+(?:\.\d+)?)", t)):
                lo, hi = float(next(g for g in m.groups() if g)), 1e9
            elif re.search(r"\bnone\b|no experience|\b0\b", t):
                lo, hi = 0.0, 0.0
            else:
                continue
            if lo <= have <= hi and (best_hi is None or hi < best_hi):
                best, best_hi = o, hi
        return best

    def _reside(self, low, opts, kind):
        """Answers 'do you live in <place>' from where the person actually lives (New Castle, CO)."""
        yes, no = pick_option(opts, "Yes"), pick_option(opts, "No")
        city = str(self.facts.get("city", "")).lower()
        state = str(self.facts.get("state", "")).lower()
        home = [h for h in HOME_TERMS + ((city,) if city else ())]
        if yes and no:
            if any(h in low for h in home):
                return yes
            if re.search(r"united states|\bu\.?s\.?a?\b|america", low) and not OTHER_CO.search(low):
                return yes
            if state and re.search(rf"\b{re.escape(state)}\b|\bco\b", low) and not OTHER_CO.search(low):
                return yes
            return no
        for term in home + ([state] if state else []):
            got = next((o for o in opts if term in o.lower()), None)
            if got:
                return [got] if kind == "checkbox_group" else got
        got = next((o for o in opts if re.search(r"\bother\b|remote|none of|not listed|outside", o, re.I)), None)
        return ([got] if kind == "checkbox_group" else got) if got else None

    def _semantic(self, key, val, opts, kind, low):
        """Pick the option that MEANS the wanted answer when the options are sentences rather than Yes/No."""
        def out(o):
            return [o] if (o and kind == "checkbox_group") else o
        neg = re.compile(r"\b(not|no|never|cannot|can't|unable|don't|do not|won't|will not|neither|none)\b", re.I)
        want_yes = bool(re.match(r"y", str(val), re.I))
        if key == "authorized_to_work_in_us" and want_yes:
            best, bs = None, -99
            for o in opts:
                if not re.search(r"authori[sz]ed|eligible|permitted|permanent resident|citizen|green card|right to work", o, re.I):
                    continue
                sc = -2 if neg.search(o) else 2
                if re.search(r"specific employer|only for|h-?1b|visa|sponsor|temporary|limited|\bopt\b|\bcpt\b|\btn\b|e-?3", o, re.I):
                    sc -= 3
                if re.search(r"any employer|permanent|unrestricted|without (restriction|sponsorship)|green card|lawful", o, re.I):
                    sc += 2
                if sc > bs:
                    best, bs = o, sc
            return out(best) if bs > 0 else None
        if key == "requires_sponsorship_now_or_future" and not want_yes:
            best = next((o for o in opts if re.search(r"sponsor|visa|immigration", o, re.I) and neg.search(o)), None)
            return out(best)
        if key == "speaks_spanish" and want_yes and re.search(r"spanish|bilingual|language", low):
            order = [r"native", r"fully|full professional|fluent", r"advanced|professional working|proficient", r"conversational|intermediate"]
            for pat in order:
                got = next((o for o in opts if re.search(pat, o, re.I) and not re.search(r"\bnot\b|\bno\b|basic|beginner|limited|elementary", o, re.I)), None)
                if got:
                    return out(got)
            return None
        if key == "earliest_start_date":
            for pat in (r"2 weeks|two weeks|14 days|1-2 weeks|within 2|2-4", r"immediate|asap|right away|as soon|now\b|currently available",
                        r"30 days|1 month|one month|4 weeks|within (1|one|30)"):
                got = next((o for o in opts if re.search(pat, o, re.I)), None)
                if got:
                    return out(got)
            return None
        if key == "how_did_you_hear":
            for pat in (r"^linkedin", r"^indeed", r"glassdoor", r"job board|job site|job posting|jobs? website", r"company (career|web)|careers? (site|page)",
                        r"internet|online|search|website", r"social|linkedin|indeed", r"^other"):
                got = next((o for o in opts if re.search(pat, o, re.I)), None)
                if got:
                    return out(got)
            if kind == "combobox":
                return HEAR_ANY           # a list that loads as you scroll: searched for these, else any choice (you said any is fine)
            real = [o for o in opts if not PLACEHOLDER_OPT.search(str(o))]
            avoid = re.compile(r"referr|employee|recruiter|agency|staffing|career fair|job fair|event|campus|universit|military|"
                               r"veteran|diversity|association|alumni|please specify", re.I)
            got = next((o for o in real if not avoid.search(o)), real[0] if real else None)
            return out(got)
        return None

    def _by_options(self, opts):
        """Recognise a question from the shape of its options (school lists, 'how did you hear' lists)."""
        schools = sum(bool(re.search(r"universit|college|institute|school of", o, re.I)) for o in opts)
        if len(opts) >= 20 and schools >= len(opts) * 0.3 and self.facts.get("school"):
            return pick_option(opts, self.facts["school"]) or next((o for o in opts if "southern california" in o.lower()), None)
        if any(re.search(r"glassdoor|linkedin|indeed|job board|friend or family|career site|ziprecruiter|builtin", o, re.I) for o in opts) \
                and any(re.search(r"friend|referr|recruit|campus|glassdoor|linkedin|indeed|job board", o, re.I) for o in opts) and len(opts) >= 4:
            for pat in (r"^linkedin", r"^indeed", r"glassdoor", r"job board|job site", r"builtin", r"^other"):
                for o in opts:
                    if re.search(pat, o, re.I):
                        return o
        return None

    def _write(self, f, low, kind):
        lab = f.get("label", "")
        open_prompt = kind == "textarea" or (kind == "text" and (
            (len(lab) >= 25 and PROMPT_RX.search(low)) or (len(lab) >= 40 and "?" in lab and len(lab.split()) >= 7)))
        if not open_prompt or self._NEVER_GUESS.search(_benign(low)):
            return None
        if not f.get("required") and not (self.cfg.get("writer", {}) or {}).get("answer_optional", False):
            return None
        question = f.get("label", "") + ((" " + f["question"]) if f.get("question") else "")
        got = None
        if self.writer and self.writer.ready():
            try:
                got = self.writer.answer(self._job, self._company_name(self._job), question.strip(),
                                         limits_from_question(question, f.get("maxlength")), self._log)
            except WriterUnavailable as e:
                self._log(f"      writer unavailable: {str(e)[:100]}")
                self.writer_out = True
        elif self.writer and f.get("required"):
            self.writer_out = True              # an essay question and no allowance left for it today
        if not got and f.get("required"):
            got = self._fallback_text(f)
        return got

    def _fallback_text(self, f):
        """Plain background-based answer used when the writer fails, so a required essay never skips the job."""
        txt = (self.cfg.get("fallback_answer") or "").strip()
        if not txt:
            return None
        mx = f.get("maxlength")
        if mx and len(txt) > mx:
            cut = txt[:mx]
            end = max(cut.rfind(". "), cut.rfind("."))
            txt = cut[:end + 1] if end > mx * 0.4 else cut
        self._log("      (writer gave nothing: used the standard background answer)")
        return txt

    def _resolve(self, f, value, opts):
        if f["kind"] == "combobox" and not opts:
            return value
        if f["kind"] == "checkbox_group":
            got = pick_option(opts, value)
            return [got] if got else None
        return pick_option(opts, value)

    def _demo_option(self, fkey, val, opts, kind):
        """Voluntary self-identification: the user's canned value if set and matchable, else 'decline to answer'."""
        def decline():
            for o in opts:
                if DECLINE.search(o):
                    return [o] if kind == "checkbox_group" else o
            return None
        norm = _norm(val).replace(" ", "_") if val else ""
        if not norm or DECLINE.search(str(val)):
            return decline()
        if fkey == "race_ethnicity":
            got_r = race_choice(race_prefs(val), list(opts), multi=(kind == "checkbox_group"))
            if got_r:
                return got_r if kind == "checkbox_group" else got_r[0]
            return decline()
        if fkey == "hispanic_latino" and re.match(r"\W*(y|true)", str(val), re.I):
            got_h = next((o for o in opts if re.search(RACE_KEYS[0], NOT_HISPANIC.sub(" ", str(o).lower()))
                          and not re.search(r"^\W*no\b|\bnot\b|\bnon\b", str(o), re.I)), None) or pick_option(opts, "Yes")
            if got_h:
                return [got_h] if kind == "checkbox_group" else got_h
            return decline()
        got = None
        spec = DEMO_RX.get(fkey, {}).get(norm)
        if spec:
            must, notx = spec
            got = next((o for o in opts if re.search(must, o, re.I) and not re.search(notx, o, re.I)), None)
        else:
            got = pick_option(opts, val)
        if got is None:
            return decline()
        return [got] if kind == "checkbox_group" else got


class _Safe(dict):
    def __missing__(self, k):
        return "{" + k + "}"


DEFAULT_LETTER = """Dear {company} hiring team,

I'm applying for the {role} role. My background in {skills} lines up closely with what you're looking for.

A few things from my background that map to this role:
• {h1}
• {h2}

I'd welcome the chance to talk about how I can help {company}. Thank you for your time.

{name}
"""
