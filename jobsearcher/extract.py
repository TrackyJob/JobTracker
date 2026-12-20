"""Pure helpers: find ATS boards in URLs/text, normalize names and titles,
parse salaries and dates, strip HTML. No I/O here (easy to unit test)."""
from __future__ import annotations

import hashlib
import html
import json
import re
import time
from datetime import datetime, timezone
from urllib.parse import parse_qsl, unquote, urlencode, urlparse

# ---------------------------------------------------------------------------
# ATS board detection
# ---------------------------------------------------------------------------
_SLUG = r"[A-Za-z0-9][A-Za-z0-9_.%\-]*"

# words that appear in these URL positions but are never a company slug
_BAD_SLUGS = {
    "embed", "api", "v0", "v1", "v2", "jobs", "job", "j", "www", "app", "apps", "help", "support",
    "blog", "static", "assets", "cdn", "careers-page", "login", "signin", "signup", "privacy",
    "terms", "resources", "pricing", "about", "features", "integrations", "demo", "status",
    "docs", "developers", "partners", "customers", "media", "press", "search", "en", "de", "fr",
    "nl", "es", "it", "pt", "oneclick-ui", "sr-jobs", "job_board", "job_app", "candidates",
    "wday", "recruiting", "share", "boards", "favicon.ico", "robots.txt", "sitemap.xml",
    "undefined", "null", "dashboard", "apply", "careers", "account", "accounts",
}

_PATTERNS: list[tuple[str, re.Pattern]] = [
    # Greenhouse (classic, new job-boards domain, EU, embeds, API)
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(?:embed/job_board(?:/js)?\?for=|embed/job_app\?for=)(" + _SLUG + ")", re.I)),
    ("greenhouse", re.compile(r"(?:boards|job-boards)(?:\.eu)?\.greenhouse\.io/(" + _SLUG + ")", re.I)),
    ("greenhouse", re.compile(r"boards-api\.greenhouse\.io/v1/boards/(" + _SLUG + ")", re.I)),
    ("greenhouse", re.compile(r"greenhouse\.io/embed/job_board(?:/js)?\?for=(" + _SLUG + ")", re.I)),
    # Lever
    ("lever_eu", re.compile(r"jobs\.eu\.lever\.co/(" + _SLUG + ")", re.I)),
    ("lever", re.compile(r"jobs\.lever\.co/(" + _SLUG + ")", re.I)),
    ("lever", re.compile(r"api\.lever\.co/v0/postings/(" + _SLUG + ")", re.I)),
    # Ashby (slugs can contain spaces -> %20, dots)
    ("ashby", re.compile(r"jobs\.ashbyhq\.com/(" + _SLUG + ")", re.I)),
    ("ashby", re.compile(r"api\.ashbyhq\.com/posting-api/job-board/(" + _SLUG + ")", re.I)),
    # Workable
    ("workable", re.compile(r"apply\.workable\.com/(?:api/v\d/(?:widget/)?accounts/)?(" + _SLUG + ")", re.I)),
    ("workable", re.compile(r"(?<![A-Za-z0-9.-])([a-z0-9][a-z0-9-]*)\.workable\.com", re.I)),
    # SmartRecruiters
    ("smartrecruiters", re.compile(r"(?:jobs|careers)\.smartrecruiters\.com/(" + _SLUG + ")", re.I)),
    ("smartrecruiters", re.compile(r"api\.smartrecruiters\.com/v1/companies/(" + _SLUG + ")", re.I)),
    # Recruitee / Breezy / Personio (subdomain boards)
    ("recruitee", re.compile(r"(?<![A-Za-z0-9.-])([a-z0-9][a-z0-9-]*)\.recruitee\.com", re.I)),
    ("bamboohr", re.compile(r"(?<![A-Za-z0-9.-])([a-z0-9][a-z0-9-]*)\.bamboohr\.com", re.I)),
    ("icims", re.compile(r"(?<![A-Za-z0-9.-])([a-z0-9][a-z0-9-]*)\.icims\.com", re.I)),
    ("breezy", re.compile(r"(?<![A-Za-z0-9.-])([a-z0-9][a-z0-9-]*)\.breezy\.hr", re.I)),
    # Rippling
    ("rippling", re.compile(r"ats\.rippling\.com/(?:[a-z]{2}-[A-Z]{2}/)?(" + _SLUG + ")", re.I)),
    ("rippling", re.compile(r"ats\.rippling\.com/api/v\d/board/(" + _SLUG + ")", re.I)),
]

_PERSONIO = re.compile(r"(?<![A-Za-z0-9.-])([a-z0-9][a-z0-9-]*)\.jobs\.personio\.(de|com)", re.I)
_WORKDAY = re.compile(
    r"([a-z0-9][a-z0-9-]*)\.(wd\d{1,3})\.myworkdayjobs\.com/(?:wday/cxs/[a-z0-9-]+/)?(?:[a-z]{2}-[A-Z]{2}/)?([A-Za-z0-9_\-]+)",
    re.I,
)
# alternate Workday host: wd5.myworkdaysite.com/recruiting/{tenant}/{site}
_WORKDAY_SITE = re.compile(r"(wd\d{1,3})\.myworkdaysite\.com/(?:[a-z]{2}-[A-Z]{2}/)?recruiting/([a-z0-9][a-z0-9_-]*)/([A-Za-z0-9_\-]+)", re.I)
_WORKDAY_BAD_SITES = {"wday", "job", "jobs", "en-us", "login", "apply"}

_SUBDOMAIN_ATS = {"workable", "recruitee", "breezy", "personio", "bamboohr", "icims"}
_SUBDOMAIN_BAD = {"www", "apply", "app", "api", "help", "support", "blog", "careers", "jobs",
                  "resources", "status", "developers", "docs", "engineering", "go", "info",
                  "marketing", "partners", "community", "academy", "static", "cdn", "email",
                  "mail", "landing", "get", "try", "learn", "news", "en", "de", "marketplace", "partner",
                  "assets", "cdn1", "cdn2", "images", "login", "auth", "sso", "my", "careers-icims", "icims"}


def normalize_slug(ats: str, slug: str) -> str | None:
    s = unquote(slug).strip().strip("/").rstrip(".")
    if not s:
        return None
    low = s.lower()
    if low in _BAD_SLUGS:
        return None
    if ats in _SUBDOMAIN_ATS and low in _SUBDOMAIN_BAD:
        return None
    if len(s) > 80 or len(s) < 2:
        return None
    if ats in ("greenhouse", "lever", "lever_eu", "recruitee", "breezy", "personio", "workable", "rippling", "bamboohr", "icims"):
        s = low
    if not re.match(r"^[A-Za-z0-9][A-Za-z0-9_. \-&']*$", s):
        return None
    return s


def find_boards(text: str) -> set[tuple[str, str]]:
    """Return every (ats, slug) referenced anywhere in `text` (URLs, HTML, JSON)."""
    if not text:
        return set()
    text = text.replace("\\/", "/")
    found: set[tuple[str, str]] = set()
    for ats, pat in _PATTERNS:
        for m in pat.finditer(text):
            slug = normalize_slug(ats, m.group(1))
            if slug:
                found.add((ats, slug))
    for m in _WORKDAY_SITE.finditer(text):
        wd, tenant, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
        if site.lower() not in _WORKDAY_BAD_SITES:
            found.add(("workday", f"{tenant}|{wd}|{site}"))
    for m in _PERSONIO.finditer(text):
        slug = normalize_slug("personio", m.group(1))
        if slug:
            found.add(("personio", slug if m.group(2).lower() == "de" else f"{slug}|com"))
    for m in _WORKDAY.finditer(text):
        tenant, wd, site = m.group(1).lower(), m.group(2).lower(), m.group(3)
        if site.lower() in _WORKDAY_BAD_SITES or tenant in ("www",) or re.fullmatch(r"wd\d+", tenant):
            continue
        found.add(("workday", f"{tenant}|{wd}|{site}"))
    return found


# ---------------------------------------------------------------------------
# Names / titles
# ---------------------------------------------------------------------------
_LEGAL = re.compile(
    r"\b(inc|incorporated|llc|l\.l\.c|ltd|limited|corp|corporation|co|company|gmbh|ag|sa|sas|bv|b\.v|plc|pty|oy|ab|as|srl|kk|pte)\b\.?",
    re.I,
)


def company_key(name: str | None) -> str:
    if not name:
        return ""
    n = html.unescape(name).lower()
    n = n.replace("&", " and ")
    n = _LEGAL.sub(" ", n)
    n = re.sub(r"\(.*?\)", " ", n)
    return re.sub(r"[^a-z0-9]+", "", n)


def slug_guesses(name: str) -> list[str]:
    n = html.unescape(name).strip()
    n = _LEGAL.sub(" ", n)
    n = re.sub(r"\(.*?\)", " ", n).strip()
    base = re.sub(r"[^A-Za-z0-9 ]+", "", n).strip().lower()
    out = []
    for cand in (base.replace(" ", ""), base.replace(" ", "-"), base.split(" ")[0] if " " in base else ""):
        if cand and len(cand) >= 3 and cand not in out:
            out.append(cand)
    return out[:3]


_TITLE_NOISE = re.compile(
    r"\b(remote|hybrid|onsite|on-site|us|usa|united states|uk|emea|apac|latam|americas|europe|canada|"
    r"anywhere|worldwide|global|full[- ]time|part[- ]time|contract|m/w/d|m/f/d|w/m/d|f/m/d|h/f)\b",
    re.I,
)


def norm_title(title: str) -> str:
    t = html.unescape(title or "").lower()
    t = re.sub(r"\[[^\]]*\]", " ", t)          # [612] req numbers
    t = re.sub(r"\((?:[^)]*)\)", " ", t)       # (Remote), (m/w/d)
    t = t.replace("sr.", "senior ").replace("sr ", "senior ")
    t = re.sub(r"\bsre\b", "site reliability engineer", t)
    t = _TITLE_NOISE.sub(" ", t)
    t = re.sub(r"[^a-z0-9]+", " ", t)
    return " ".join(t.split())


def norm_location(location: str | None, remote: bool | None) -> str:
    if remote:
        return "remote"
    loc = (location or "").lower()
    loc = re.sub(r"[^a-z0-9]+", " ", loc)
    return " ".join(loc.split())[:60]


def fingerprint(ckey: str, title: str, location: str | None, remote: bool | None) -> str:
    raw = f"{ckey}|{norm_title(title)}|{norm_location(location, remote)}"
    return hashlib.sha1(raw.encode()).hexdigest()[:20]


# ---------------------------------------------------------------------------
# HTML -> text
# ---------------------------------------------------------------------------
_TAG = re.compile(r"<[^>]+>")
_BLOCK = re.compile(r"</?(p|div|br|li|ul|ol|h[1-6]|tr|section)[^>]*>", re.I)
_SCRIPT = re.compile(r"<(script|style)[^>]*>.*?</\1>", re.I | re.S)


def html_to_text(s: str | None, limit: int = 30000) -> str:
    if not s:
        return ""
    t = html.unescape(s)
    if "&lt;" in t or "&gt;" in t:  # Greenhouse double-escapes
        t = html.unescape(t)
    t = _SCRIPT.sub(" ", t)
    t = _BLOCK.sub("\n", t)
    t = _TAG.sub(" ", t)
    t = re.sub(r"[ \t\r\f\v]+", " ", t)
    t = re.sub(r"\n\s*\n+", "\n", t)
    return t.strip()[:limit]


# ---------------------------------------------------------------------------
# Dates
# ---------------------------------------------------------------------------
def parse_date(v) -> float | None:
    """ISO strings, 'YYYY-MM-DD', epoch seconds or ms -> epoch seconds."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        x = float(v)
        if x > 1e12:
            x /= 1000.0
        return x if x > 0 else None
    s = str(v).strip()
    if re.fullmatch(r"\d{10,13}", s):
        return parse_date(int(s))
    s = s.replace(" UTC", "+00:00").replace("Z", "+00:00")
    for fmt in (None, "%Y-%m-%d %H:%M:%S%z", "%Y-%m-%d", "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S %Z"):
        try:
            if fmt is None:
                dt = datetime.fromisoformat(s)
            else:
                dt = datetime.strptime(s, fmt)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            continue
    return None


def parse_workday_posted(s: str | None, now: float | None = None) -> float | None:
    if not s:
        return None
    now = now or time.time()
    low = s.lower()
    if "today" in low:
        return now
    if "yesterday" in low:
        return now - 86400
    m = re.search(r"(\d+)\+?\s*day", low)
    if m:
        return now - int(m.group(1)) * 86400
    return None


# ---------------------------------------------------------------------------
# Salary
# ---------------------------------------------------------------------------
FX_TO_USD = {
    "USD": 1.0, "CAD": 0.72, "EUR": 1.08, "GBP": 1.27, "AUD": 0.65, "NZD": 0.60, "CHF": 1.12,
    "SEK": 0.095, "NOK": 0.093, "DKK": 0.145, "PLN": 0.25, "INR": 0.012, "SGD": 0.74,
    "JPY": 0.0066, "BRL": 0.18, "MXN": 0.055, "ILS": 0.27, "ZAR": 0.055, "HKD": 0.128,
}
_SYM = {"$": "USD", "US$": "USD", "C$": "CAD", "CA$": "CAD", "A$": "AUD", "AU$": "AUD", "NZ$": "NZD", "MX$": "MXN",
        "R$": "BRL", "S$": "SGD", "HK$": "HKD", "€": "EUR", "£": "GBP", "₹": "INR"}

# A number may not start inside another number (stops "149,800.00" backtracking to "800.00").
# Grouped forms carry optional cents: 149,800.00 / 70.000,00 / 120 000.
_NUM = (r"(?<![\d.,])(\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?|\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?|\d{1,3}(?:[  ]\d{3})+"
        r"|\d+(?:\.\d+)?)(?![\d])\s*([kKmM](?![a-zA-Z]))?")
# Currency: longer symbols first; a bare "$" must not be the tail of another currency (NZ$, R$...).
_CUR = (r"(?:USD\s*(?=\$))?(US\$|CA\$|AU\$|NZ\$|MX\$|HK\$|C\$|A\$|R\$|S\$|(?<![A-Za-z])\$|€|£|₹|USD|CAD|EUR|GBP|AUD|CHF|SGD|INR)")
_PER = r"(?:/|per|an|a)?\s*(?:hourly|hour|hr|yearly|year|yr|annum|annually|monthly|month|mo)\b"
_PERIOD = r"(\s*" + _PER + r")?"
_RANGE = re.compile(
    _CUR + r"?\s*" + _NUM + r"\s*" + _CUR + r"?(?:\s*" + _PER + r")?"
    + r"(?:\s*(?:-|–|—|to|and)\s*|\s+(?=(?:USD\s*)?\$))"   # dash/"to", or just whitespace before a second $ amount
    + _CUR + r"?\s*" + _NUM + r"\s*" + _CUR + r"?" + _PERIOD,
    re.I,
)
_SINGLE = re.compile(_CUR + r"\s*" + _NUM + _PERIOD, re.I)


def _num(n: str, k: str | None) -> float:
    s = n.replace(" ", " ").strip()
    if re.fullmatch(r"\d{1,3}(?:,\d{3})+(?:\.\d{1,2})?", s):
        v = float(s.replace(",", ""))
    elif re.fullmatch(r"\d{1,3}(?:\.\d{3})+(?:,\d{1,2})?", s):
        v = float(s.replace(".", "").replace(",", "."))
    elif re.fullmatch(r"\d{1,3}(?: \d{3})+", s):
        v = float(s.replace(" ", ""))
    else:
        v = float(s)
    if k and k.lower() == "m":
        return v * 1_000_000
    return v * 1000 if k else v


def _cur(*cs) -> str | None:
    for c in cs:
        if c:
            c2 = c.upper()
            return _SYM.get(c, _SYM.get(c2, c2 if c2 in FX_TO_USD else None))
    return None


def _annualize(v: float, period: str | None) -> float:
    p = (period or "").lower()
    if "hour" in p or re.search(r"\bhr\b", p):
        return v * 2080
    if "month" in p or re.search(r"\bmo\b", p):
        return v * 12
    return v


def parse_salary_text(text: str | None, assume_usd: bool = False) -> tuple[float, float, str] | None:
    """Find the first plausible annual salary range in text.
    assume_usd: the text is known to be a salary field (e.g. "155k-185k"), so a missing currency means USD.
    Never set it for free-form descriptions ("2,000-5,000 employees")."""
    if not text:
        return None
    for m in _RANGE.finditer(text):
        c1, n1, k1, c1b, c2, n2, k2, c3, period = m.groups()
        cur = _cur(c1, c1b, c2, c3) or (
            "USD" if assume_usd and (k1 or k2 or "," in n1 + n2 or len(n1.split(".")[0]) >= 5) else None)
        if not cur:
            continue
        try:
            v1_raw, v2_raw = _num(n1, None), _num(n2, None)
            k1_eff = k1 or (k2 if k2 and v1_raw < (10 if k2.lower() == "m" else 1000) else None)
            k2_eff = k2 or (k1 if k1 and v2_raw < (10 if k1.lower() == "m" else 1000) else None)
            lo, hi = _num(n1, k1_eff), _num(n2, k2_eff)
        except ValueError:
            continue
        if not period and re.search(_PER, m.group(0), re.I):
            period = re.search(_PER, m.group(0), re.I).group(0)       # "$65/hr - $85/hr"
        lo, hi = _annualize(lo, period), _annualize(hi, period)
        if hi < lo:
            lo, hi = hi, lo
        usd_hi = hi * FX_TO_USD.get(cur, 1.0)
        if not (15000 <= usd_hi <= 2_000_000) or lo <= 0:
            continue
        if lo * FX_TO_USD.get(cur, 1.0) < 1000:
            # "$200 - $250,000" means $200K; anything else that small is a mis-parse
            lo = lo * 1000 if lo * 1000 <= hi else hi
        return lo, hi, cur
    for m in _SINGLE.finditer(text):
        c, n, k, period = m.groups()
        cur = _cur(c)
        try:
            v = _annualize(_num(n, k), period)
        except ValueError:
            continue
        if cur and 15000 <= v * FX_TO_USD.get(cur, 1.0) <= 2_000_000:
            return v, v, cur
    return None


def to_usd(v: float | None, cur: str | None) -> float | None:
    if v is None:
        return None
    return v * FX_TO_USD.get((cur or "USD").upper(), 1.0)


_CONTRACT_RE = re.compile(r"\b(contract(?:or)?|c2c|1099|corp[- ]to[- ]corp)\b", re.I)
_HOURLY_TEXT_RE = re.compile(r"\bhourly\b|(?:/\s*|\bper\s+)h(?:ou)?rs?\b|\d+(?:\.\d+)?\s*h(?:ou)?rs?\b", re.I)
_ANNUAL_HINT_RE = re.compile(r"\b(year|yr|annual|annum|month|mo|week|wk)\b|\d+\s*k\b|,\d{3}", re.I)
_FLOAT_RE = re.compile(r"(?<!\d)(\d+(?:\.\d+)?)(?!\d)")


def is_hourly_contract(salary_max, salary_text: str | None, llm_json, extra) -> int:
    """Return 1 when a job is a contract role AND lists an hourly pay rate."""
    if not llm_json and not extra:
        return 0
    if isinstance(llm_json, dict):
        llm = llm_json
    else:
        low_llm = (llm_json or "").lower()
        low_ex = (extra if isinstance(extra, str) else "").lower()
        if isinstance(extra, str) and (
            "contract" not in low_llm
            and "contract" not in low_ex
            and "1099" not in low_llm
            and "c2c" not in low_llm
            and "corp-to-corp" not in low_llm
            and "corp to corp" not in low_llm
        ):
            return 0
        try:
            llm = json.loads(llm_json) if llm_json else {}
        except (ValueError, TypeError):
            llm = {}
    if isinstance(extra, dict):
        ex = extra
    else:
        try:
            ex = json.loads(extra) if extra else {}
        except (ValueError, TypeError):
            ex = {}
    emp_parts = [
        str(llm.get("employment_type") or ""),
        str(ex.get("employment_type") or ""),
        str((ex.get("criteria") or {}).get("Employment type") or ""),
    ]
    if not _CONTRACT_RE.search(" ".join(emp_parts)):
        return 0
    if salary_max is not None:
        try:
            if 0 < float(salary_max) < 1000:
                return 1
        except (TypeError, ValueError):
            pass
    for raw in (salary_text or "", str(llm.get("salary") or "")):
        s = raw.strip()
        if not s or s.lower() in ("unlisted", "none", "n/a", "doe"):
            continue
        if _HOURLY_TEXT_RE.search(s):
            return 1
        if not _ANNUAL_HINT_RE.search(s):
            nums = [float(x) for x in _FLOAT_RE.findall(s)]
            if nums and all(15 <= n <= 500 for n in nums):
                return 1
    return 0


_AGENCY_TEXT_RE = re.compile(
    r"\b(?:"
    r"(?:position|role|opportunity|opening|job|hire)\s+(?:is\s+)?(?:with|for)\s+(?:our|a)\s+(?:direct\s+|end\s+|confidential\s+|leading\s+|growing\s+|fortune\s+\d+\s+)?client"
    r"|on\s+behalf\s+of\s+(?:our|a)\s+(?:confidential\s+)?client"
    r"|recruiting\s+(?:for|on\s+behalf\s+of)\s+(?:our|a)\s+client"
    r"|hiring\s+(?:for|on\s+behalf\s+of)\s+(?:our|a)\s+client"
    r"|our\s+(?:direct\s+|end\s+)?client\s+(?:is\s+(?:looking|seeking|hiring|searching)|in\s+[A-Z])"
    r"|confidential\s+client"
    r")\b",
    re.I,
)


WORK_CONTEXT_LABELS = {
    "product_platform": "Software Platform",
    "consultancy": "Consultancy",
    "customer_facing": "Customer-Facing",
    "gov_contractor": "Gov Contractor",
    "enterprise_it": "Enterprise IT",
}


def format_work_context(ai: dict | None) -> str | None:
    """Short human-readable summary of what the role/org supports, e.g. 'Consultancy — Client AWS migrations'."""
    if not ai:
        return None
    label = WORK_CONTEXT_LABELS.get(ai.get("work_context") or "")
    note = (ai.get("work_context_note") or "").strip()
    if label and note:
        return f"{label} — {note}"
    return label or note or None


def is_agency_hire(description: str | None, llm_json=None) -> int:
    """Return 1 when a job is posted by a staffing agency / third-party recruiter hiring for a client."""
    if llm_json:
        if isinstance(llm_json, dict):
            if llm_json.get("looks_like_copy_or_agency"):
                return 1
        elif isinstance(llm_json, str) and '"looks_like_copy_or_agency"' in llm_json:
            try:
                if json.loads(llm_json).get("looks_like_copy_or_agency"):
                    return 1
            except (ValueError, TypeError):
                pass
    if description and "client" in description.lower():
        if _AGENCY_TEXT_RE.search(description):
            return 1
    return 0


_TRACKING_QUERY_PARAMS = {
    "utm_source", "utm_medium", "utm_campaign", "utm_term", "utm_content", "utm_id",
    "gh_src", "lever-source", "lever-origin", "ref", "referrer", "fbclid", "gclid", "src",
}
_WORD_RE = re.compile(r"[a-z0-9]+")


def norm_job_url(url: str | None) -> str | None:
    """Canonicalize a job posting URL for duplicate detection, stripping only tracking params."""
    if not url:
        return None
    u = url.strip()
    if not u.startswith(("http://", "https://")):
        return None
    try:
        p = urlparse(u)
    except ValueError:
        return None
    host = (p.hostname or "").lower()
    if host.startswith("www."):
        host = host[4:]
    path = p.path.rstrip("/")
    if not host or (len(path) < 4 and not p.query):
        return None
    q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=False) if k.lower() not in _TRACKING_QUERY_PARAMS]
    q.sort()
    qs = urlencode(q)
    if not qs and len(path) < 8:
        return None
    return f"{host}{path}" + (f"?{qs}" if qs else "")


def desc_shingles(text: str | None, k: int = 5) -> set[str]:
    """5-word alphanumeric shingles for near-duplicate job description matching.
    Returns empty set for short snippets (<60 words) to avoid false matches."""
    if not text:
        return set()
    words = _WORD_RE.findall(text.lower())
    if len(words) < 60:
        return set()
    return {" ".join(words[i:i + k]) for i in range(len(words) - k + 1)}


def desc_anchors(text: str | None, n: int = 6) -> list[str]:
    """Sample n 3-word phrases across the body for fast substring pre-filtering."""
    if not text:
        return []
    words = _WORD_RE.findall(text.lower())
    if len(words) < 60:
        return []
    out: list[str] = []
    for k in range(n):
        idx = int(len(words) * (0.15 + 0.70 * k / max(1, n - 1)))
        idx = min(idx, len(words) - 3)
        out.append(f"{words[idx]} {words[idx + 1]} {words[idx + 2]}")
    return out


def desc_similarity(a: str | None, b: str | None, *, a_shingles: set[str] | None = None,
                    a_anchors: list[str] | None = None) -> tuple[float, float]:
    """Return (jaccard, overlap_containment) over 5-word shingles of two descriptions."""
    if not a or not b:
        return 0.0, 0.0
    la, lb = len(a), len(b)
    if la < 300 or lb < 300:
        return 0.0, 0.0
    ratio = lb / la
    if ratio < 0.50 or ratio > 2.0:
        return 0.0, 0.0
    if a_anchors:
        blow = b.lower()
        if not any(anc in blow for anc in a_anchors):
            return 0.0, 0.0
    sa = a_shingles if a_shingles is not None else desc_shingles(a)
    if not sa:
        return 0.0, 0.0
    sb = desc_shingles(b)
    if not sb:
        return 0.0, 0.0
    inter = len(sa & sb)
    if not inter:
        return 0.0, 0.0
    return inter / len(sa | sb), inter / min(len(sa), len(sb))


def domain_of(url: str | None) -> str | None:
    if not url:
        return None
    if "://" not in url:
        url = "https://" + url
    try:
        host = (urlparse(url).hostname or "").lower()
    except ValueError:
        return None
    if host.startswith("www."):
        host = host[4:]
    return host or None
