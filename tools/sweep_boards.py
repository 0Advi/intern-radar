#!/usr/bin/env python3
"""Sweep public job sources for Bengaluru tech internships.

Sources (all public, unauthenticated, read-only):
  greenhouse / lever / ashby / smartrecruiters / workday  — company boards listed in tools/boards.json
  feed    — github.com/Sarthzk/internship-tracker data/listings.json (big companies on their own portals)
  unstop  — Unstop's public internship search (only source with structured stipend and deadline)

  python3 tools/sweep_boards.py              # sweep, update data/postings.json, print new postings
  python3 tools/sweep_boards.py --all        # also print every current match
  python3 tools/sweep_boards.py --probe a b  # which ATS hosts a board for these company names
  python3 tools/sweep_boards.py --selftest   # run the title / location / eligibility filter checks

State (written atomically, under data/.state.lock):
  data/postings.json   url -> posting, with first_seen / last_seen / misses / gone / auto  (+ .bak copy)
  data/sweep_log.json  recent sweeps: time, counts, failures

A source only adds "misses" (and so can close postings) when it was read completely: a source that
errored, was cut short (page cap) or suddenly returned nothing while postings from it are live counts
as unreadable. If fewer than half the sources could be read, no posting gets a miss at all.
"""
import datetime as dt
import html
import http.client
import json
import re
import sys
import urllib.error
import urllib.parse
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import candidate  # noqa: E402  (facts and targets come from the git-ignored profile.md)
from common import (DATA, ROOT, canon_url, file_lock, http_get, one_line, read_json,  # noqa: E402,F401
                    safe_url, write_json)

POSTINGS = DATA / "postings.json"
LOG = DATA / "sweep_log.json"
LOCK = DATA / ".state.lock"
BOARDS = ROOT / "tools" / "boards.json"
GONE_AFTER = 3            # consecutive complete reads without the posting before it counts as closed
KNOWN_DAYS = 30           # a closed posting last seen longer ago than this no longer hides a "new" role
ZERO_GUARD = 5            # a source that returns nothing while more live postings than this are stored failed
MIN_READ_SHARE = 0.5      # below this share of sources read, the sweep adds no misses anywhere
WORKDAY_PAGE, WORKDAY_MAX_PAGES = 20, 50
SR_PAGE, SR_MAX_PAGES = 100, 10
UNSTOP_MAX_PAGES = 4
TEXT_LIMIT = 300          # one-line fields (title, company, location)


class _Truncated:
    """Yielded last by a fetcher whose listing was cut short (page cap reached before the end)."""
    def __repr__(self):
        return "TRUNCATED"


TRUNCATED = _Truncated()

# ---------------------------------------------------------------- filters

INTERN = re.compile(r"\bintern(ship)?s?\b|\btrainee\b|\bapprentice|\bco-?op\b", re.I)
PLACE = re.compile(r"beng[a]?l[uo]+r[uo]?|bang[a]?lore|banglore|\bblr\b", re.I)
# India-wide or unspecified: only when the location names no other city ("Gurgaon, Haryana, India" is a no).
MAYBE_PLACE = re.compile(r"^\W*((remote|hybrid|anywhere|pan)\W*(in\W*)?)?india(\W*(remote|hybrid))?\W*$|"
                         r"^\W*karnataka(\W*india)?\W*$|^\W*multiple locations\W*$|^\W*\d+\s+locations\W*$", re.I)
# Never a software role, whatever else the title says.
HARD_NO = re.compile(r"\bph\.?\s?d\b|doctoral|hardware|analog|silicon|mechanical|\bcivil\b|vlsi|\brf\b|physical design|"
                     r"electrical|structures|verification|supply chain|accounting|data entry|data annotation|\bmba\b|"
                     r"technical writ|technical support|market research|aerospace|avionics|manufactur|chemical|"
                     r"\bftm\b|biomedical|pharma|clinical", re.I)
# Clearly a software / data / ML role.
STRONG = re.compile(r"software|\bsde\b|\bswe\b|developer|back-?end|front-?end|full.?stack|machine learning|deep learning|"
                    r"\bml\b|\bai\b|\bgen-?ai\b|\bnlp\b|\bllm|computer vision|data (engineer|scien)|applied scien|"
                    r"site reliability|\bsre\b|devops|platform engineer|security engineer|research engineer|python|"
                    r"\bcloud\b|business intelligence", re.I)
# Only counts when nothing in SOFT_NO is present.
WEAK = re.compile(r"engineer|\bdata\b|research|technical|technology|\btech\b|scientist|infra|platform|security", re.I)
SOFT_NO = re.compile(r"marketing|\bsales\b|design|\bhr\b|recruit|finance|legal|content|business|\bgtm\b|"
                     r"product manag|program manag|project manag|operations|customer|talent|people|brand|social media", re.I)
GENERIC = re.compile(r"^\W*(college|university|student|graduate|external|summer|winter|technical|engineering)?\W*"
                     r"intern(ship)?\W*(20\d\d)?\W*$", re.I)


def title_bucket(title):
    """'match' for software/data/ML intern titles, 'check' for bare titles like 'College Intern', else None."""
    if not INTERN.search(title) or HARD_NO.search(title):
        return None
    if STRONG.search(title):
        return "match"
    if GENERIC.match(title):
        return "check"
    return "match" if WEAK.search(title) and not SOFT_NO.search(title) else None


def place_bucket(locations, *other):
    """'blr' if a location (or the title / URL) names Bengaluru; 'maybe' if a location is India-wide or
    hidden behind "N Locations"; else None."""
    if PLACE.search(" | ".join(t for t in list(locations) + list(other) if t)):
        return "blr"
    return "maybe" if any(MAYBE_PLACE.match(l) for l in locations if l) else None


def plain(text):
    text = html.unescape(html.unescape(text or ""))
    text = re.sub(r"(?i)<\s*(br|/p|/li|/h\d|/div|/ul)\s*/?>", "\n", text)
    text = re.sub(r"(?i)<\s*li[^>]*>", "• ", text)
    text = re.sub(r"<[^>]+>", " ", text)
    text = re.sub(r"[ \t\xa0]+", " ", text)
    return re.sub(r"\n\s*\n+", "\n", text).strip()


YEAR = r"20[2-3]\d"
# Words that tie a year to graduation. A year counts when it is in the same clause, just before or after.
GRAD_WORD = re.compile(r"graduat\w*|\bbatch(?:es)?\b|pass[\s-]?outs?|passing\s+out|\bpassing\b|\bclass\s+of\b", re.I)
# "between 2025 and 2027", "2025-2027", "2025 to 2027": every year in between is allowed.
YEAR_RANGE = re.compile(rf"between\s+({YEAR})\s+and\s+({YEAR})|({YEAR})\s*(?:-|–|—|to|through|till|until)\s*({YEAR})", re.I)
# "2026-27", "2026–27", "2026/27": the second year written with two digits.
SHORT_RANGE = re.compile(rf"(?<!\d)({YEAR})\s*[-–—/]\s*(\d\d)(?!\d)")


def grad_years(low):
    """Graduation years a posting allows, from every clause that ties years to graduating."""
    years = set()
    for m in GRAD_WORD.finditer(low):
        start = max(0, m.start() - 30)
        end = min(len(low), m.end() + 70)
        before, after = low[start:m.start()], low[m.end():end]
        before = re.split(r"[.;\n]", before)[-1]          # stay inside the same clause
        after = re.split(r"[.;\n]", after)[0]
        window = f"{before} {after}"
        for r in YEAR_RANGE.finditer(window):
            a, b = sorted(int(y) for y in r.groups() if y)
            if b - a <= 6:
                years.update(range(a, b + 1))
        for r in SHORT_RANGE.finditer(window):
            a = int(r.group(1))
            b = a // 100 * 100 + int(r.group(2))
            if 0 < b - a <= 6:
                years.update(range(a, b + 1))
        years.update(int(y) for y in re.findall(YEAR, window))
    return years


# ---------------------------------------------------------------- stipend

STIPEND_SNIPPET = re.compile(r"[^.\n]{0,60}(?:₹|\binr\b|\brs\.?\s?\d|\bstipend)[^.\n]{0,90}", re.I)
_NUM = r"\d{1,3}(?:,\d{2,3})+(?:\.\d+)?|\d+(?:\.\d+)?"
_UNIT = r"k\b|lpa\b|lakhs?\b|lacs?\b|l\b"
_AMOUNT = rf"({_NUM})\s*({_UNIT})?"
MONEY = re.compile(
    rf"(?:₹|\brs\.?|\binr\b|\bstipend\b[^\d₹]{{0,20}}(?:₹|\brs\.?|\binr\b)?)\s*{_AMOUNT}"   # marker first
    rf"|(?<![\w.,])({_NUM})\s*(lpa\b|lakhs?\b|lacs?\b)"                                    # 6 lakh, 12 LPA
    rf"|(?<![\w.,])({_NUM})\s*(k\b)?\s*(?:inr\b|rupees\b|/-)", re.I)                     # 45,000 INR, 45000/-
RANGE_TAIL = re.compile(rf"\s*(?:-|–|—|to)\s*(?:₹|rs\.?|inr)?\s*{_AMOUNT}", re.I)
MONTHLY = re.compile(r"month|\bmo\b|\bpm\b|p\.\s?m\.|/\s?m\b|/\s?mo", re.I)
ANNUAL = re.compile(r"annum|\byear|\byr\b|p\.\s?a\.|\bpa\b|annual|\bctc\b", re.I)
WEEKLY = re.compile(r"\bweek|/\s?wk\b", re.I)


def parse_inr_monthly(text):
    """Rupees a month from a stipend phrase, or None. Understands ₹ / Rs / INR, Indian and western commas,
    k, lakh, LPA (divided by 12), per month / annum / week, and ranges (the low end counts).
    An amount with no period is monthly, unless it is in lakh or 2,00,000 or more (then yearly)."""
    if not text:
        return None
    m = MONEY.search(str(text))
    if not m:
        return None
    if m.group(1):
        num, unit = m.group(1), m.group(2)
    elif m.group(3):
        num, unit = m.group(3), m.group(4)
    else:
        num, unit = m.group(5), m.group(6)
    tail = str(text)[m.end():]
    rng = RANGE_TAIL.match(tail)
    if rng:
        if not unit and rng.group(2):
            unit = rng.group(2)          # "₹40-50k" -> the unit on the high end applies to both
        tail = tail[rng.end():]
    try:
        value = float(num.replace(",", ""))
    except ValueError:
        return None
    unit = (unit or "").lower()
    lakh = unit in ("lpa", "l") or unit.startswith(("lakh", "lac"))
    if unit == "k":
        value *= 1000
    elif lakh:
        value *= 100000
    window = tail[:30]
    found = [(m.start(), name) for name, rx in (("year", ANNUAL), ("month", MONTHLY), ("week", WEEKLY))
             for m in [rx.search(window)] if m]
    period = min(found)[1] if found else ""          # the nearest period word wins ("a month for 3rd year")
    if unit == "lpa" or period == "year":
        value /= 12
    elif period == "week":
        value = value * 52 / 12
    elif not period and (lakh or value >= 200000):
        value /= 12
    value = int(round(value))
    return value if 1000 <= value <= 10_000_000 else None


def set_stipend(auto, text, inr=None):
    """Record a stipend phrase and its monthly rupee figure in a posting's `auto` block."""
    auto["stipend"] = text or ""
    auto["stipend_inr"] = inr if inr is not None else parse_inr_monthly(text)
    return auto


# ---------------------------------------------------------------- screen

def screen(title, text, cgpa=None, grad_year=None):
    """Cheap eligibility pre-screen of a posting's own words.
    Returns {'verdict', 'reasons', 'stipend', 'stipend_inr'}.

    verdict: 'no' (states a rule the candidate fails), 'check' (something to confirm), 'ok' (nothing found).
    cgpa / grad_year default to candidate.facts() (profile.md); unknown facts never reject.
    """
    if cgpa is None or grad_year is None:
        facts = candidate.facts()
        cgpa = facts.get("cgpa") if cgpa is None else cgpa
        grad_year = facts.get("grad_year") if grad_year is None else grad_year
    blob = f"{title}\n{text or ''}"
    low = blob.lower()
    reasons, verdict = [], "ok"

    years = grad_years(low)
    if years and grad_year and grad_year not in years:
        verdict = "no"
        reasons.append("asks for " + "/".join(str(y) for y in sorted(years)) + f" graduates (you are {grad_year})")
    elif years and grad_year in years:
        reasons.append(f"open to {grad_year} graduates")
    elif years:
        reasons.append("asks for " + "/".join(str(y) for y in sorted(years)) +
                       " graduates (add your graduation year to profile.md)")

    wants_pg = re.search(r"\bph\.?\s?d\b|doctoral|\bm\.?\s?tech\b|\bm\.\s?s\.?(?=\W)|master'?s", low)
    wants_ug = re.search(r"bachelor|\bb\.?\s?tech\b|\bb\.e\b|undergrad", low)   # not a bare "be"
    if wants_pg and not wants_ug:
        verdict = "no"
        reasons.append("asks for Master's / PhD students")

    for m in re.finditer(r"cgpa\s*(?:of|:|-|>=|≥|above|minimum)?\s*(\d(?:\.\d+)?)|(\d(?:\.\d+)?)\s*(?:\+|and above|or above)?\s*cgpa", low):
        cut = float(m.group(1) or m.group(2))
        if 5 <= cut <= 10:
            if cgpa is None:
                if verdict == "ok":
                    verdict = "check"
                reasons.append(f"CGPA cut-off {cut} (add your CGPA to profile.md)")
            elif cut > cgpa:
                verdict = "no"
                reasons.append(f"CGPA cut-off {cut} is above yours ({cgpa})")
            else:
                reasons.append(f"CGPA cut-off {cut} (you have {cgpa})")
            break

    if verdict != "no":
        if re.search(r"pre-?final|penultimate|third[- ]year|3rd[- ]year", low):
            verdict = "check"
            reasons.append("mentions pre-final-year students")
        if re.search(r"tier[\s-]?(1|i|one)\b", low):
            verdict = "check"
            reasons.append("asks for a Tier 1 college")
        if re.search(r"summer\s+20\d\d", low) and not re.search(r"jan|winter|6[\s-]month|six[\s-]month", low):
            verdict = "check"
            reasons.append("looks like a summer internship; confirm dates")

    stipend = ""
    m = STIPEND_SNIPPET.search(blob)
    if m and re.search(r"\d", m.group(0)):
        stipend = re.sub(r"\s+", " ", m.group(0)).strip()
    return set_stipend({"verdict": verdict, "reasons": reasons}, stipend)


# ---------------------------------------------------------------- dates

REL_DATE = re.compile(r"posted\s+(today|yesterday|(\d+)\s+days?\s+ago)", re.I)
ISO_DATE = re.compile(r"^\s*(\d{4}-\d\d-\d\d)")


def rel_date(s, today=None):
    """An ISO date from a posted-date string: ISO stays ISO, Workday's "Posted Today" / "Posted Yesterday" /
    "Posted 3 Days Ago" become a date, "Posted 30+ Days Ago" and anything else become ""."""
    s = str(s or "")
    iso = ISO_DATE.match(s)
    if iso:
        try:
            return dt.date.fromisoformat(iso.group(1)).isoformat()
        except ValueError:
            return ""
    m = REL_DATE.search(s)
    if not m or re.search(r"\d\s*\+", s):
        return ""
    today = today or dt.date.today()
    word = m.group(1).lower()
    days = 0 if word == "today" else 1 if word == "yesterday" else int(m.group(2))
    return (today - dt.timedelta(days=days)).isoformat()


# ---------------------------------------------------------------- fetching

NET_ERRORS = (urllib.error.URLError, http.client.HTTPException, OSError, ValueError, KeyError)


def clean_url(u):
    """An http(s) URL with no raw whitespace inside, or "" (javascript:, data:, relative, ...)."""
    if not isinstance(u, str):
        return ""
    return safe_url(re.sub(r"[\t\r\n]", "", u).strip().replace(" ", "%20"))


def row(title, locations, url, posted="", description="", deadline="", company=None, stipend="", today=None):
    posted_iso = rel_date(posted, today)
    r = {"title": one_line(title, TEXT_LIMIT),
         "locations": [one_line(l, TEXT_LIMIT) for l in locations if l and one_line(l, TEXT_LIMIT)],
         "url": clean_url(url), "posted": posted_iso, "description": description or "",
         "deadline": rel_date(deadline), "company": one_line(company, TEXT_LIMIT) or None,
         "stipend": one_line(stipend, TEXT_LIMIT)}
    if posted_iso and not ISO_DATE.match(str(posted or "")):
        r["posted_guess"] = True          # worked out from "Posted 3 Days Ago"; a stored ISO date wins
    return r


def greenhouse(tok):
    for j in http_get(f"https://boards-api.greenhouse.io/v1/boards/{tok}/jobs?content=true")["jobs"]:
        locs = [(j.get("location") or {}).get("name", "")]
        locs += [o.get("name", "") or "" for o in j.get("offices") or []]
        locs += [o.get("location") or "" for o in j.get("offices") or []]
        yield row(j.get("title"), locs, j.get("absolute_url"), j.get("first_published") or j.get("updated_at"),
                  plain(j.get("content")), j.get("application_deadline"))


def lever(tok):
    d = http_get(f"https://api.lever.co/v0/postings/{tok}?mode=json")
    if not isinstance(d, list):
        raise ValueError(f"expected a list of postings, got {type(d).__name__}")
    for j in d:
        c = j.get("categories") or {}
        locs = [c.get("location", "")] + list(c.get("allLocations") or [])
        posted = ""
        if j.get("createdAt"):
            posted = dt.datetime.fromtimestamp(j["createdAt"] / 1000).date().isoformat()
        parts = [j.get("descriptionPlain", "")]
        parts += [f'{l.get("text", "")}\n{plain(l.get("content", ""))}' for l in j.get("lists") or []]
        parts.append(j.get("additionalPlain", ""))
        r = row(j.get("text"), locs, j.get("hostedUrl"), posted, "\n".join(p for p in parts if p))
        r["extra"] = " / ".join(filter(None, [c.get("commitment"), j.get("workplaceType")]))
        yield r


def ashby(tok):
    for j in http_get(f"https://api.ashbyhq.com/posting-api/job-board/{tok}?includeCompensation=true")["jobs"]:
        locs = [j.get("location", "")] + [s.get("location", "") for s in j.get("secondaryLocations") or []]
        comp = (j.get("compensation") or {}).get("compensationTierSummary") or ""
        r = row(j.get("title"), locs, j.get("jobUrl"), j.get("publishedAt"),
                j.get("descriptionPlain") or plain(j.get("descriptionHtml")), stipend=comp)
        r["extra"] = " / ".join(filter(None, [j.get("employmentType"), "Remote" if j.get("isRemote") else ""]))
        yield r


def smartrecruiters(tok):
    offset = 0
    for _ in range(SR_MAX_PAGES):
        d = http_get(f"https://api.smartrecruiters.com/v1/companies/{tok}/postings"
                     f"?q=intern&country=in&limit={SR_PAGE}&offset={offset}")
        content, total = d["content"], int(d["totalFound"])
        for j in content:
            loc = ", ".join(filter(None, [(j.get("location") or {}).get("city"), "India"]))
            yield row(j.get("name"), [loc], f"https://jobs.smartrecruiters.com/{tok}/{j['id']}", j.get("releasedDate"))
        offset += SR_PAGE
        if offset >= total or len(content) < SR_PAGE:
            break
    else:
        yield TRUNCATED


def workday(spec, today=None):
    """spec = 'tenant|wdN|site'. Searches 'intern', pages to the reported total, and opens multi-location rows."""
    tenant, wd, site = spec.split("|")
    base = f"https://{tenant}.{wd}.myworkdayjobs.com"
    api = f"{base}/wday/cxs/{tenant}/{site}"
    seen, truncated = set(), False
    for term in ("intern India", "intern"):
        total, offset = None, 0
        for _ in range(WORKDAY_MAX_PAGES):
            d = http_get(f"{api}/jobs", {"appliedFacets": {}, "limit": WORKDAY_PAGE, "offset": offset, "searchText": term})
            rows = d["jobPostings"]
            if total is None:
                total = int(d["total"])     # Workday only reports the real total on the first page
            for j in rows:
                path = j.get("externalPath", "")
                if not path or path in seen:
                    continue
                seen.add(path)
                title, loc = j.get("title", ""), j.get("locationsText", "")
                locs = [loc, path.split("/")[2] if path.count("/") >= 3 else ""]
                # "2 Locations": the list view hides them, so open the posting when the title qualifies.
                if re.search(r"\d+\s+locations", loc, re.I) and not PLACE.search(path) and title_bucket(title):
                    try:
                        info = http_get(f"{api}{path}").get("jobPostingInfo", {})
                        # Real locations known now, so drop the "N Locations" placeholder.
                        locs = [info.get("location", "")] + list(info.get("additionalLocations") or [])
                    except NET_ERRORS:
                        pass
                yield row(title, locs, f"{base}/{site}{path}", j.get("postedOn"), today=today)
            offset += WORKDAY_PAGE
            if offset >= total or len(rows) < WORKDAY_PAGE:
                break
        else:
            truncated = True
    if truncated:
        yield TRUNCATED


def feed(_):
    """Sarthzk/internship-tracker: India tech internships from company career portals, refreshed daily."""
    rows = http_get("https://raw.githubusercontent.com/Sarthzk/internship-tracker/main/data/listings.json")
    for j in rows if isinstance(rows, list) else rows["listings"]:
        if j.get("status") != "open":
            continue
        yield row(j.get("title"), j.get("locations") or [], j.get("url"), j.get("date_posted") or j.get("first_seen"),
                  company=j.get("company"))


def unstop_monthly(jd):
    """Lowest monthly pay of an Unstop listing in rupees, or None when it is not stated monthly."""
    low = jd.get("min_salary") or 0
    if not isinstance(low, (int, float)) or low <= 0 or jd.get("pay_in") not in (None, "monthly"):
        return None
    return int(low)


def unstop(term):
    """Unstop internships; with a stipend floor in profile.md, only those paying at least that a month."""
    floor = candidate.targets().get("stipend_floor")
    url = ("https://unstop.com/api/public/opportunity/search-result?opportunity=internships&oppstatus=open"
           f"&per_page=50&searchTerm={urllib.parse.quote(term)}")
    for page in range(1, UNSTOP_MAX_PAGES + 1):
        block = http_get(f"{url}&page={page}")["data"]
        items = block["data"]
        for j in items:
            jd = j.get("jobDetail") or {}
            monthly = unstop_monthly(jd)
            if floor and (monthly is None or monthly < floor):
                continue
            locs = list(jd.get("locations") or []) + [l.get("city", "") if isinstance(l, dict) else str(l)
                                                        for l in j.get("locations") or []]
            pay = ""
            if monthly:
                high = jd.get("max_salary") or monthly
                pay = f"₹{monthly:,}" + (f"–₹{high:,}" if high != monthly else "") + " a month (Unstop listing)"
            r = row(j.get("title"), locs, j.get("seo_url"), j.get("updated_at"),
                    deadline=(j.get("regnRequirements") or {}).get("end_regn_dt") or j.get("end_date"),
                    company=(j.get("organisation") or {}).get("name"), stipend=pay)
            r["stipend_inr"] = monthly
            yield r
        last = block.get("last_page") or page
        if not items or page >= int(last):
            break
    else:
        yield TRUNCATED


FETCH = {"greenhouse": greenhouse, "lever": lever, "ashby": ashby, "smartrecruiters": smartrecruiters,
         "workday": workday, "feed": feed, "unstop": unstop}
BUILT_IN = {"feed": ["sarthzk"], "unstop": ["software engineer", "backend developer", "machine learning", "data engineer"]}


def company_name(kind, tok):
    return tok.split("|")[0] if kind == "workday" else tok


def board_key(kind, tok):
    return f"{kind}:{tok}"


def sweep(kind, tok):
    """Returns (hits, error). Never raises: one odd row or board must not stop the sweep.

    A truncated listing returns its hits AND an error, so what was seen is kept but nothing is missed."""
    truncated = False
    try:
        rows = []
        for r in FETCH[kind](tok):
            if r is TRUNCATED:
                truncated = True
            else:
                rows.append(r)
    except Exception as e:  # noqa: BLE001 - any failure here is "this source was unreadable"
        return None, f"{kind}:{tok} -> {type(e).__name__}: {one_line(e, 300)}"
    hits = {}
    for r in rows:
        try:
            title = one_line(r["title"], TEXT_LIMIT)
            url = clean_url(r["url"])
            tb = title_bucket(title)
            pb = place_bucket(r["locations"], title, url) if tb else None
            if not tb or not pb or not url:
                continue
            location = " · ".join(dict.fromkeys(l.strip() for l in r["locations"] if l and l.strip()))
            if r.get("extra"):
                location = f'{location} / {r["extra"]}'
            description = r.get("description") or ""
            h = {
                "company": one_line(r.get("company") or company_name(kind, tok), TEXT_LIMIT), "title": title,
                "location": one_line(location, TEXT_LIMIT), "url": url, "posted": r.get("posted", ""),
                "deadline": r.get("deadline", ""), "source": kind, "board": board_key(kind, tok),
                "bucket": "match" if (tb == "match" and pb == "blr") else "check",
                "why_check": "" if (tb == "match" and pb == "blr") else
                             ("location not confirmed as Bengaluru" if pb != "blr" else "generic title; role unclear"),
                "description": description[:9000],
                "auto": screen(title, description),
            }
            if r.get("stipend"):
                set_stipend(h["auto"], r["stipend"], r.get("stipend_inr"))
            if r.get("posted_guess"):
                h["_posted_guess"] = True
            hits.setdefault(canon_url(url), h)
        except Exception as e:  # noqa: BLE001
            print(f"  skipped a row from {kind}:{tok}: {type(e).__name__}: {one_line(e, 200)}")
    error = f"{kind}:{tok} -> truncated: listing cut short at the page cap" if truncated else None
    return list(hits.values()), error


# ---------------------------------------------------------------- state

def norm(s):
    return re.sub(r"[^a-z0-9]", "", (s or "").lower())


def _days_since(stamp, now):
    try:
        return (now - dt.datetime.fromisoformat(str(stamp))).total_seconds() / 86400
    except (TypeError, ValueError):
        return None


def _recent(p, now, days=KNOWN_DAYS):
    if not p.get("gone"):
        return True
    age = _days_since(p.get("last_seen"), now)
    return age is not None and age <= days


def _sources_of(p, jobs_by_kind, by_company):
    """Board keys a stored posting belongs to (older postings carry no "board" field)."""
    if p.get("board"):
        return [p["board"]]
    kind = p.get("source")
    if kind in BUILT_IN:
        return jobs_by_kind.get(kind, [])
    key = by_company.get((kind, norm(p.get("company"))))
    return [key] if key else []


def update_store(store, jobs, results, now):
    """Merge one sweep into `store` (changed in place). Returns (current, new, failed, breaker).

    failed: board key -> reason for every source that may not add misses. breaker: True when too few
    sources were read to trust any absence."""
    now_dt = dt.datetime.fromisoformat(now)
    jobs_by_kind, by_company = {}, {}
    for kind, tok in jobs:
        jobs_by_kind.setdefault(kind, []).append(board_key(kind, tok))
        by_company.setdefault((kind, norm(company_name(kind, tok))), board_key(kind, tok))
    live = {}
    for p in store.values():
        if not p.get("gone"):
            for key in _sources_of(p, jobs_by_kind, by_company):
                live[key] = live.get(key, 0) + 1

    failed = {}
    for (kind, tok), (hits, err) in zip(jobs, results):
        key = board_key(kind, tok)
        if err:
            failed[key] = err
        elif not hits and live.get(key, 0) > ZERO_GUARD:
            failed[key] = (f"{key} -> returned no matching postings while {live[key]} from it are live "
                           f"(format change?)")
    read = len(jobs) - len(failed)
    breaker = bool(jobs) and read < len(jobs) * MIN_READ_SHARE

    # Company boards first, so a role also listed by the feed / Unstop keeps the official URL.
    current, taken, canon = {}, set(), set()
    for (kind, _), (hits, _) in sorted(zip(jobs, results), key=lambda x: x[0][0] in BUILT_IN):
        for h in hits or []:
            sig, ck = (norm(h["company"]), norm(h["title"])), canon_url(h["url"])
            if ck in canon or (kind in BUILT_IN and sig in taken):
                continue
            current[h["url"]] = h
            canon.add(ck)
            taken.add(sig)

    by_canon = {canon_url(u): u for u in store}
    known = {(norm(p.get("company")), norm(p.get("title"))) for p in store.values() if _recent(p, now_dt)}
    new, seen = [], set()
    for h in current.values():
        guess = h.pop("_posted_guess", False)
        key = h["url"] if h["url"] in store else by_canon.get(canon_url(h["url"]), h["url"])
        h["url"] = key
        old = store.get(key)
        if old is None or not _recent(old, now_dt):
            h["first_seen"] = now
            if (norm(h["company"]), norm(h["title"])) not in known:   # same role under a new URL is not "new"
                new.append(h)
        else:
            h["first_seen"] = old.get("first_seen", now)
            if old.get("posted") and (not h["posted"] or guess):
                h["posted"] = old["posted"]
            old_auto = old.get("auto") or {}
            if not h["description"] and old.get("description"):
                # fetch_details filled this text in earlier: score it again, or a "no" would reset to "ok".
                h["description"] = old["description"]
                listing = h["auto"]
                h["auto"] = screen(h["title"], h["description"])
                if listing.get("stipend"):
                    set_stipend(h["auto"], listing["stipend"], listing.get("stipend_inr"))
            if not h["auto"].get("stipend") and old_auto.get("stipend"):
                set_stipend(h["auto"], old_auto["stipend"], old_auto.get("stipend_inr"))
        h["last_seen"], h["gone"], h["misses"] = now, False, 0
        store[key] = h
        seen.add(key)

    if not breaker:
        for key, p in store.items():
            if key in seen:
                continue
            if any(s in failed for s in _sources_of(p, jobs_by_kind, by_company)):
                continue
            p["misses"] = p.get("misses", 0) + 1
            if p["misses"] >= GONE_AFTER and not p.get("gone"):
                p["gone"], p["gone_on"] = True, now
    return list(current.values()), new, failed, breaker


def load_boards():
    """tools/boards.json, read strictly: a broken file stops the sweep instead of silently turning sources off."""
    boards = read_json(BOARDS, {}, strict=True)
    if not isinstance(boards, dict) or not all(isinstance(v, list) for v in boards.values()):
        raise ValueError("expected an object of lists, e.g. {\"greenhouse\": [\"token\"]}")
    return boards


def probe(names):
    def one(args):
        kind, name = args
        try:
            return kind, name, sum(1 for r in FETCH[kind](name) if r is not TRUNCATED)
        except Exception:  # noqa: BLE001
            return kind, name, None
    todo = [(k, n) for n in dict.fromkeys(names) for k in ("greenhouse", "lever", "ashby", "smartrecruiters")]
    found = {}
    with ThreadPoolExecutor(12) as ex:
        for kind, name, n in ex.map(one, todo):
            if n:
                found.setdefault(kind, []).append(name)
    print(json.dumps(found))


# Filter checks shared by --selftest and tests/test_sweep.py. Eligibility cases use a neutral candidate.
SELFTEST_CGPA, SELFTEST_GRAD_YEAR = 8.0, 2027
KEEP_TITLES = ["Software Engineer Intern - Salesforce Platform", "Software Engineering Intern, Design Systems",
               "Software Engineer Intern (Finance Engineering)", "Business Intelligence Engineer Intern",
               "SDE Intern - Content Platform", "Software Engineer Intern (University Recruiting)",
               "Applied Scientist Intern", "GenAI Intern", "Deep Learning Intern", "Computer Vision Intern",
               "NLP Intern", "Frontend Intern", "Site Reliability Intern", "Machine Learning Intern",
               "Associate Software Development Engineer (SDE) Intern", "Data Engineer Intern"]
DROP_TITLES = ["Ph.D. Research Intern", "PhD Intern, Machine Learning", "Market Research Intern",
               "Civil Engineer Intern", "Technical Writer Intern", "Technical Support Intern", "Data Annotation Intern",
               "Marketing Intern", "Sales Intern", "Product Design Intern", "Analog Design Intern",
               "Senior Software Engineer", "HR Intern", "Legal Intern", "Internship - Structures"]
CHECK_TITLES = ["College Intern", "Intern 2027", "Technical Internship 2027"]
PLACES = {"Bangalore": "blr", "Bengaluru, Karnataka": "blr", "Banglore": "blr", "Bengalore": "blr",
          "Karnataka, India": "maybe", "Remote - India": "maybe", "2 Locations": "maybe", "San Jose": None,
          "Gurgaon, Haryana, India": None, "India": "maybe", "Hybrid - India": "maybe"}
SCREEN_CASES = [("You must be graduating in 2028 with a Bachelor's degree", "no"),
                ("2027 graduates of circuital branches only. CGPA 8 and above", "ok"),
                ("research-oriented M.S./Ph.D. scholars", "no"),
                ("Bachelor's or Master's degree in computer science", "ok"),
                ("minimum CGPA of 9.0 required", "no"),
                ("degree from a Tier 1 college", "check"),
                ("Candidate graduated or graduating in 2025", "no"),
                ("Currently pursuing a PhD in Computer Science; you will be part of the team", "no"),
                ("Open to students graduating between 2025 and 2027", "ok"),
                ("Eligibility: graduating in 2026 or 2027", "ok"),
                ("Batch: 2026/2027", "ok"),
                ("2025-2027 batch students can apply", "ok"),
                ("Final year students (2027 batch)", "ok"),
                ("Open to 2025 and 2026 batches only", "no"),
                ("Graduating between 2028 and 2029", "no"),
                ("Founded in 2019. We hire 2027 graduates for our January 2027 cohort.", "ok"),
                ("CGPA 7.5 and above", "ok"),
                ("CGPA 8.8 and above", "no"),
                ("Open to the 2026-27 batch", "ok"),
                ("Students graduating 2026–27 may apply", "ok"),
                ("2026/27 pass-outs", "ok"),
                ("2024-25 batch only", "no")]


def selftest():
    bad = [t for t in KEEP_TITLES if title_bucket(t) != "match"] + [t for t in DROP_TITLES if title_bucket(t)] + \
          [t for t in CHECK_TITLES if title_bucket(t) != "check"]
    bad += [f"place {p}" for p, want in PLACES.items() if place_bucket([p]) != want]
    for text, want in SCREEN_CASES:
        got = screen("x", text, cgpa=SELFTEST_CGPA, grad_year=SELFTEST_GRAD_YEAR)["verdict"]
        if got != want:
            bad.append(f"screen {text!r} -> {got}")
    print("selftest:", "all filters behave" if not bad else f"{len(bad)} FAILED: {bad}")
    return 1 if bad else 0


def main(argv=None):
    argv = sys.argv[1:] if argv is None else list(argv)
    unknown = [a for a in argv if a.startswith("-") and a not in ("--all", "--probe", "--selftest")]
    if unknown or "--help" in argv or "-h" in argv:
        print(__doc__)
        if unknown and not {"--help", "-h"} & set(unknown):
            print("unknown option: " + " ".join(unknown))
            return 2
        return 0
    if "--probe" in argv:
        return probe(argv[argv.index("--probe") + 1:])
    if "--selftest" in argv:
        return selftest()
    try:
        boards = load_boards()
    except ValueError as e:
        print(f"error: {BOARDS} is not valid ({one_line(e, 200)}). Fix it; nothing was swept.", file=sys.stderr)
        return 2
    if candidate.targets().get("stipend_floor") is None:
        print('  note: profile.md has no "**Stipend floor:**" line, so Unstop listings are kept at any pay')
    jobs = [(k, t) for k in FETCH for t in list(boards.get(k, [])) + BUILT_IN.get(k, [])]
    with ThreadPoolExecutor(6) as ex:
        results = list(ex.map(lambda a: sweep(*a), jobs))
    now = dt.datetime.now().isoformat(timespec="minutes")

    with file_lock(LOCK):
        store = read_json(POSTINGS, {}, quarantine=True)
        current, new, failed, breaker = update_store(store, jobs, results, now)
        write_json(POSTINGS, store, backup=True)
        log = read_json(LOG, [], quarantine=True)
        log.append({"time": now, "boards": len(jobs), "read": len(jobs) - len(failed),
                    "matches": sum(1 for h in current if h["bucket"] == "match"),
                    "check": sum(1 for h in current if h["bucket"] == "check"),
                    "new": [h["url"] for h in new], "breaker": breaker,
                    "failed": [e.split(" -> ")[0] for e in failed.values()][:40]})
        write_json(LOG, log[-60:])

    show = current if "--all" in argv else new
    for h in sorted(show, key=lambda h: (h["bucket"], h["company"].lower())):
        print(f'[{h["bucket"]}/{h["auto"]["verdict"]}] {h["company"]} | {h["title"]} | {h["location"][:60]} | '
              f'{h["posted"]} | {h["url"]}')
    print(f"\n{len(new)} new, {len(current)} current ({log[-1]['matches']} match, {log[-1]['check']} to check), "
          f"{len(jobs) - len(failed)}/{len(jobs)} sources read")
    if breaker:
        print(f"  fewer than {MIN_READ_SHARE:.0%} of sources were read: no posting was marked as missing this time")
    for e in failed.values():
        print("  unreadable:", e[:200])
    return 0


if __name__ == "__main__":
    sys.exit(main() or 0)
