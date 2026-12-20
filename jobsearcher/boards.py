"""LinkedIn and Indeed as logged-out job sources. No account, cookies or login are ever
used. LinkedIn goes through the public guest job-search endpoints via our rate-limited
Net client (slow pacing, circuit breaker on 429/999). Indeed goes through the JobSpy
library (MIT), run sequentially with pauses.

Both sites' terms prohibit automated access, so the realistic risk is your IP being
rate-limited, not your account. Volumes are kept low to match."""
from __future__ import annotations

import asyncio
import html
import json
import logging
import math
import re
import time
from urllib.parse import quote, unquote

from .activity import emit
from .matcher import title_matches
from .aggregators import AggResult, Aggregator
from .ats import RawJob, infer_remote
from .config import Config
from .extract import find_boards, html_to_text, parse_date, parse_salary_text
from .net import FetchError, HostUnavailable, Net

log = logging.getLogger("boards")

LI_SEARCH = "https://www.linkedin.com/jobs-guest/jobs/api/seeMoreJobPostings/search"
LI_DETAIL = "https://www.linkedin.com/jobs-guest/jobs/api/jobPosting/"
US_GEO = "103644278"
# LinkedIn refuses non-browser user agents on its public guest pages (same approach as JobSpy).
# Only these public, logged-out endpoints get this header; no cookies are ever sent.
LI_HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
}

CARD = re.compile(r'data-entity-urn="urn:li:jobPosting:(\d+)"(.*?)(?=data-entity-urn="urn:li:jobPosting:|\Z)', re.S)
TITLE = re.compile(r'base-search-card__title[^>]*>\s*(.*?)\s*</h3>', re.S)
COMPANY = re.compile(r'base-search-card__subtitle[^>]*>.*?(?:<a[^>]*>)?\s*([^<]+?)\s*(?:</a>|</h4>)', re.S)
LOCATION = re.compile(r'job-search-card__location[^>]*>\s*([^<]+?)\s*<', re.S)
TIME = re.compile(r'<time[^>]*datetime="([^"]+)"[^>]*>\s*([^<]*?)\s*</time>', re.S)
SALARY = re.compile(r'job-search-card__salary-info[^>]*>\s*([^<]+?)\s*<', re.S)


def relative_age(text: str, now: float) -> float | None:
    m = re.search(r"(\d+)\s*(minute|hour|day|week|month)", text or "", re.I)
    if not m:
        return None
    n, unit = int(m.group(1)), m.group(2).lower()
    secs = {"minute": 60, "hour": 3600, "day": 86400, "week": 7 * 86400, "month": 30 * 86400}[unit]
    return now - n * secs


def parse_li_cards(text: str, now: float) -> list[RawJob]:
    jobs = []
    for m in CARD.finditer(text):
        jid, body = m.group(1), m.group(2)
        t = TITLE.search(body)
        if not t:
            continue
        title = html.unescape(re.sub(r"\s+", " ", t.group(1))).strip()
        co = COMPANY.search(body)
        loc = LOCATION.search(body)
        tm = TIME.search(body)
        posted = None
        reposted = False
        if tm:
            posted = relative_age(tm.group(2), now) or parse_date(tm.group(1))
            reposted = "repost" in tm.group(2).lower()
        sal = SALARY.search(body)
        stext = html.unescape(re.sub(r"\s+", " ", sal.group(1))).strip() if sal else None
        location = html.unescape(loc.group(1)).strip() if loc else ""
        # LinkedIn's remote filter still lets "(Hybrid)"/"(Onsite)" postings through
        rem, wp = infer_remote(title, location)
        extra = {"reposted": reposted}
        if rem is None:
            # Only the search's remote filter says so, and it also returns hybrid/onsite postings;
            # the logged-out pages never show the workplace type. The review treats this as unconfirmed.
            rem, wp = True, "remote"
            extra["remote_assumed"] = "linkedin"
        jobs.append(RawJob(
            ext_id=jid, title=title, url=f"https://www.linkedin.com/jobs/view/{jid}/",
            location=location, remote=rem, workplace=wp,
            posted_at=posted, company_name=html.unescape(co.group(1)).strip() if co else None,
            salary=parse_salary_text(stext, assume_usd=True) if stext else None, salary_text=stext,
            extra=extra,
        ))
    return jobs


def query_plan(cfg: Config, name: str) -> tuple[list[str], list[str]]:
    """(searched on every run, rotated one per run) for a job site. `<name>_always` in
    [discovery.boards] pins queries to every run; the rest of `queries` rotate beside them."""
    b = cfg.discovery.get("boards", {})
    qs = [q for q in b.get("queries", []) if q]
    always = [q for q in b.get(f"{name}_always", []) if q]
    return always, [q for q in qs if q not in always]


def lookback(agg, q: str) -> float:
    """Seconds of postings to ask for: since this query last succeeded plus an hour, 3h-24h."""
    last = (agg.state.get("q_ok") or {}).get(q)
    return min(max(3 * 3600, time.time() - last + 3600), 24 * 3600) if last else 24 * 3600


def next_query(agg, cfg: Config, qs: list[str] | None = None) -> tuple[str | None, float]:
    """Round-robin one query per run so requests are spread evenly over the hour instead of
    bursting. Returns (query, lookback seconds for that query)."""
    qs = cfg.discovery.get("boards", {}).get("queries", []) if qs is None else qs
    if not qs:
        return None, 0
    st = agg.state
    qi = st.get("qi", 0) % len(qs)
    st["qi"] = qi + 1
    q = qs[qi]
    return q, lookback(agg, q)


def mark_ok(agg, q: str) -> None:
    agg.state.setdefault("q_ok", {})[q] = time.time()


class LinkedIn(Aggregator):
    name = "linkedin"
    interval = 240            # one query per run; every query comes round about hourly

    def enabled(self, cfg: Config) -> bool:
        return "linkedin" in cfg.discovery.get("boards", {}).get("enabled", [])

    # LinkedIn's logged-out search ignores sortBy=DD: each page is a shuffled slice of the time
    # window, so "stop at the first job we already have" only ever read page 1. Every search walks
    # ALL pages of its window instead (pages are ~3 KB). Two kinds of pass per query:
    #   fast:  the last hour, every run: new postings, normally one page;
    #   sweep: everything since the previous sweep plus 3h, every `linkedin_sweep_minutes`: catches
    #          postings that show up in search later than their posted time, and the shuffle.
    #   deep:  the full 24h, each pinned query every `linkedin_deep_hours`, staggered (at most one per
    #          run): a posting whose listed time is already older than 3h when it first appears in
    #          search is outside every sweep window, and only this pass can find it.
    SWEEP_MARGIN = 3 * 3600
    FAST_WINDOW = 3600
    DEEP_WINDOW = 24 * 3600
    MAX_PAGES = 60            # 600 results per fast pass / sweep
    DEEP_MAX_PAGES = 100      # the guest API stops at start=1000

    def window(self, cfg: Config, q: str, now: float, always: bool, deep_ok: bool = False) -> tuple[int, str]:
        """(seconds of postings to ask for, "fast" | "sweep" | "deep") for query q on this run."""
        b = cfg.discovery.get("boards", {})
        sweep_at = (self.state.get("sweep_at") or {}).get(q)
        if always and deep_ok:
            deep_every = float(b.get("linkedin_deep_hours", 6)) * 3600
            if deep_every > 0 and now - (self.state.get("deep_at") or {}).get(q, 0) >= deep_every:
                return self.DEEP_WINDOW, "deep"
        every = float(b.get("linkedin_sweep_minutes", 10)) * 60
        if always and sweep_at and now - sweep_at < every:
            return self.FAST_WINDOW, "fast"
        if not sweep_at:
            return 24 * 3600, "sweep"
        return int(min(max(now - sweep_at + self.SWEEP_MARGIN, self.SWEEP_MARGIN), 24 * 3600)), "sweep"

    def _stagger_deep(self, cfg: Config, always: list[str], now: float) -> None:
        """Pinned queries new to the deep pass get due times spread over the interval, so their
        3-minute deep sweeps don't all land on consecutive runs."""
        deep = self.state.setdefault("deep_at", {})
        every = float(cfg.discovery.get("boards", {}).get("linkedin_deep_hours", 6)) * 3600
        missing = [q for q in always if q not in deep]
        for i, q in enumerate(missing):
            deep[q] = now - every + i * every / max(len(always), 1)

    async def fetch(self, net: Net, cfg: Config) -> AggResult:
        res = AggResult()
        now = time.time()
        seen = set()
        always, rotating = query_plan(cfg, self.name)
        q_rot, _ = next_query(self, cfg, rotating)
        plan = [(q, True) for q in always] + ([(q_rot, False)] if q_rot and q_rot not in always else [])
        log.info("linkedin run: %s", [q for q, _ in plan])
        self.state.pop("seen", None)  # old stop-at-known state
        sweeps = self.state.setdefault("sweep_at", {})
        deeps = self.state.setdefault("deep_at", {})
        stats = self.state.setdefault("last_walk", {})
        self._stagger_deep(cfg, always, now)
        deep_done = False
        for q, pinned in plan:
            secs, kind = self.window(cfg, q, now, pinned, deep_ok=not deep_done)
            sweep = kind != "fast"
            deep_done = deep_done or kind == "deep"
            cap = (self.DEEP_MAX_PAGES if kind == "deep" else self.MAX_PAGES) * 10
            start = n = rel = 0
            complete = False
            t0 = time.monotonic()
            while start < cap:
                url = (f"{LI_SEARCH}?keywords={quote(q)}&location=United%20States&geoId={US_GEO}"
                       f"&f_WT=2&f_TPR=r{secs}&sortBy=DD&start={start}")
                try:
                    r = await net.get(url, headers=LI_HEADERS, retries=1, accept_status=(200, 400, 404))
                except (HostUnavailable, FetchError) as e:
                    if not res.jobs:
                        raise   # nothing collected: let the scheduler record a failure / skip a paused host
                    # partial run: keep what we already have; the circuit breaker handles the pause
                    log.warning("linkedin stopped early (%s); keeping %d jobs", e, len(res.jobs))
                    emit("feed", f"linkedin walk '{q}': stopped at page {start // 10 + 1} ({e}); keeping {len(res.jobs)} jobs"[:300],
                         "warn", feed="linkedin", query=q)
                    return res
                if r.status != 200:
                    complete = True   # 400 past the last result
                    break
                cards = parse_li_cards(r.text, now)
                n += len(cards)
                rel += sum(1 for j in cards if title_matches(cfg, j.title))
                for j in cards:
                    if j.ext_id not in seen:
                        seen.add(j.ext_id)
                        # which pass found it first: for measuring how late postings show up in search
                        j.extra["li_found"] = {"query": q, "pass": kind, "window_h": round(secs / 3600, 2)}
                        res.jobs.append(j)
                if len(cards) < 10:
                    complete = True
                    break
                start += len(cards)
            stats[q] = {"at": now, "window_h": round(secs / 3600, 2), "sweep": sweep, "results": n,
                        "pages": start // 10 + 1, "complete": complete}
            win = f"last {secs // 3600}h" if secs % 3600 == 0 else f"last {secs / 3600:.1f}h"
            how = ("all pages read" if complete else f"stopped at the {cap}-result limit")
            label = {"fast": "fast pass", "sweep": "sweep", "deep": "deep 24h sweep"}[kind]
            emit("feed", f"linkedin walk '{q}' · {label}, {win}: {start // 10 + 1} page"
                         f"{'s' if start >= 10 else ''}, {n} results ({rel} target-role), {how}, "
                         f"{time.monotonic() - t0:.0f}s", feed="linkedin", query=q, n=n, pages=start // 10 + 1,
                 window_h=round(secs / 3600, 2), sweep=sweep, walk=kind)
            stats[q]["pass"] = kind
            if kind == "deep" and (complete or start >= cap):
                deeps[q] = now
            if sweep and (complete or start >= cap):
                # hitting the page cap still counts: re-walking the same 600 results next run would
                # just keep a broad query stuck on 24h sweeps
                sweeps[q] = now
            mark_ok(self, q)
            if self.progress:   # hand this walk's jobs over now rather than after the whole run
                self.progress(res, f"walked '{q}' ({kind}), {len(res.jobs)} jobs so far")
        return res


async def linkedin_detail(net: Net, job_id: str) -> dict:
    r = await net.get(f"{LI_DETAIL}{job_id}", headers=LI_HEADERS, retries=1, accept_status=(200, 404, 410))
    if r.status != 200:
        return {"closed": True} if r.status in (404, 410) else {}
    h = r.text
    out: dict = {}
    m = re.search(r'show-more-less-html__markup[^>]*>(.*?)</div>', h, re.S)
    if m:
        out["description"] = html_to_text(m.group(1))
    m = re.search(r'num-applicants__caption[^>]*>\s*([^<]+?)\s*<', h, re.S)
    if m:
        out["applicants"] = html.unescape(m.group(1)).strip()
    m = re.search(r'posted-time-ago__text[^>]*>\s*([^<]+?)\s*<', h, re.S)
    if m:
        txt = m.group(1).strip()
        out["posted_text"] = txt
        out["reposted"] = "repost" in txt.lower()
        p = relative_age(txt, time.time())
        if p:
            out["posted_at"] = p
    crit = dict((html.unescape(a).strip(), html.unescape(b).strip()) for a, b in re.findall(
        r'description__job-criteria-subheader[^>]*>\s*([^<]+?)\s*</h3>\s*<span[^>]*>\s*([^<]+?)\s*</span>', h, re.S))
    if crit:
        out["criteria"] = crit
    m = re.search(r'compensation__salary[^>]*>\s*([^<]+?)\s*<', h, re.S)
    if m:
        out["salary_text"] = html.unescape(m.group(1)).strip()
        sal = parse_salary_text(out["salary_text"], assume_usd=True)
        if sal:
            out["salary"] = sal
    m = re.search(r'id="applyUrl"[^>]*>\s*<!--\s*"?([^"<>]+)', h)
    if m:
        u = html.unescape(m.group(1))
        inner = re.search(r"[?&]url=([^&]+)", u)
        out["apply_url"] = unquote(inner.group(1)) if inner else u
    if "apply-link-offsite" in h:
        out["apply_type"] = "offsite"        # "Apply on company website"
    elif "apply-link-onsite" in h or re.search(r"easy[-_ ]apply", h, re.I):
        out["apply_type"] = "easy"           # LinkedIn Easy Apply: there is no employer link
    if "closed-job" in h or "No longer accepting applications" in h:
        out["closed"] = True
    return out


class _ErrorCapture(logging.Handler):
    """Collects ERROR records JobSpy logs while it swallows the exception and returns no rows."""

    def __init__(self):
        super().__init__(level=logging.ERROR)
        self.messages: list[str] = []

    def emit(self, record):
        self.messages.append(record.getMessage())


_CONNECT_TROUBLE = re.compile(
    r"timed out|curl: \((?:5|7|28|35|52|55|56)\)|Connection (?:reset|refused|aborted)|SSL|EOF|ProxyError|"
    r"response status code (?:502|503|504)",
    re.I,
)


class JobSpySource(Aggregator):
    """A JobSpy-backed site (Indeed, Glassdoor). One query per run, round-robin."""
    site = "indeed"
    interval = 240

    def __init__(self, name: str, site: str, interval: float, kb_per_result: float):
        self.name, self.site, self.interval = name, site, interval
        self.kb_per_result = kb_per_result   # measured wire size; JobSpy doesn't expose byte counts

    def enabled(self, cfg: Config) -> bool:
        if self.name not in cfg.discovery.get("boards", {}).get("enabled", []):
            return False
        try:
            import jobspy  # noqa: F401
        except ImportError:
            return False
        return True

    async def fetch(self, net: Net, cfg: Config) -> AggResult:
        q0, window = next_query(self, cfg)
        if not q0:
            return AggResult()
        return await self._fetch_query(net, cfg, q0, window)

    async def _fetch_query(self, net: Net, cfg: Config, q0: str, window: float) -> AggResult:
        from jobspy import scrape_jobs
        b = cfg.discovery.get("boards", {})
        res = AggResult()
        # Indeed's time filter is the date a job was FIRST published, and many postings reach its
        # search index well after that date: a window of "since last run" misses about half of them.
        # Each search looks back jobspy_window_hours instead; known jobs just update in place.
        window_h = max(3, math.ceil(window / 3600), int(b.get("jobspy_window_hours", 72)))
        n = int(b.get("indeed_results_per_query", 100))
        proxies = None
        if net.proxy.applies(self.name):
            proxies = net.proxy.all_urls() or None
        for attempt in (1, 2):
            cap = _ErrorCapture()
            jlog = logging.getLogger("jobspy")
            jlog.addHandler(cap)
            err_msg = None
            try:
                df = await asyncio.to_thread(scrape_jobs, site_name=[self.site], search_term=q0, location="United States",
                                             is_remote=True, hours_old=window_h, results_wanted=n, country_indeed="USA",
                                             description_format="markdown", verbose=0, proxies=proxies)
            except Exception as e:  # noqa: BLE001 - JobSpy raises assorted errors when Indeed/Glassdoor pushes back
                df, err_msg = None, str(e)
            finally:
                jlog.removeHandler(cap)
            if not err_msg:
                err_msg = cap.messages[-1] if cap.messages else None
            if not err_msg and isinstance(getattr(df, "attrs", None), dict):
                errs = df.attrs.get("errors") or {}
                if errs:
                    err_msg = str(next(iter(errs.values())))
            if not err_msg or (df is not None and len(df) > 0):
                break
            if attempt == 1 and _CONNECT_TROUBLE.search(err_msg):
                log.info("%s query %r: connection trouble (%s); retrying once", self.name, q0, err_msg[:80])
                continue
            log.warning("%s query %r failed: %s", self.name, q0, err_msg)
            raise FetchError(f"{self.name}: {err_msg[:200]}")
        now = time.time()
        for _, r in df.iterrows():
            g = lambda k: (None if (v := r.get(k)) is None or (isinstance(v, float) and math.isnan(v)) else v)
            posted = parse_date(str(g("date_posted"))) if g("date_posted") else None
            if posted:  # date-only: clamp into the search window we asked for
                posted = max(posted, now - window_h * 3600)
            sal = None
            if g("min_amount") or g("max_amount"):
                per = (g("interval") or "yearly").lower()
                mult = 2080 if per == "hourly" else 12 if per == "monthly" else 52 if per == "weekly" else 1
                lo, hi = g("min_amount") or g("max_amount"), g("max_amount") or g("min_amount")
                sal = (float(lo) * mult, float(hi) * mult, (g("currency") or "USD").upper())
            direct = g("job_url_direct")
            rem, wp = infer_remote(g("title"), g("location"), g("work_from_home_type"))
            assumed = False
            if rem is None:
                assumed = g("is_remote") is None  # the listing has no remote field: only the remote search says so
                rem = bool(g("is_remote")) if not assumed else True
                wp = "remote" if rem else None
            res.jobs.append(RawJob(
                ext_id=str(g("id") or g("job_url")), title=g("title") or "", url=g("job_url") or "",
                location=g("location") or "", remote=rem, workplace=wp, posted_at=posted,
                description=(g("description") or "")[:30000] or None, salary=sal, company_name=g("company"),
                extra={"direct": direct, **({"remote_assumed": self.site} if assumed else {})},
            ))
            if direct:
                res.harvest.append(direct)
        mark_ok(self, q0)
        return res


# ---------------------------------------------------------------------------
DICE_SEARCH = "https://www.dice.com/jobs"


def parse_dice_search(html_text: str) -> list[dict]:
    """Dice renders search results server-side; the job objects sit in the Next.js RSC payload."""
    chunks = re.findall(r'self\.__next_f\.push\(\[1,"((?:[^"\\]|\\.)*)"\]\)', html_text)
    text = "".join(json.loads('"' + c + '"') for c in chunks)
    dec = json.JSONDecoder()
    out: dict[str, dict] = {}
    for m in re.finditer(r'\{"id":"[0-9a-f]{32}","guid":"', text):
        try:
            obj, _ = dec.raw_decode(text, m.start())
        except ValueError:
            continue
        if obj.get("guid") and obj.get("title"):
            out[obj["guid"]] = obj
    return list(out.values())


class Dice(Aggregator):
    name = "dice"
    interval = 900            # direct pacing; proxied pacing comes from [proxy].rotation_seconds

    def enabled(self, cfg: Config) -> bool:
        return "dice" in cfg.discovery.get("boards", {}).get("enabled", [])

    async def fetch(self, net: Net, cfg: Config) -> AggResult:
        res = AggResult()
        q, window = next_query(self, cfg)
        if not q:
            return res
        posted = "ONE" if window <= 26 * 3600 else "THREE" if window <= 74 * 3600 else "SEVEN"
        url = (f"{DICE_SEARCH}?q={quote(q)}&countryCode=US&filters.workplaceTypes=Remote"
               f"&filters.postedDate={posted}&pageSize=20")
        r = await net.get(url, headers=LI_HEADERS, retries=1, accept_status=(200, 404))
        if r.status != 200:
            return res
        for o in parse_dice_search(r.text):
            loc = (o.get("jobLocation") or {}).get("displayName") or "Remote"
            wts = [w.lower() for w in o.get("workplaceTypes") or []]
            if "remote" in wts or o.get("isRemote"):
                rem, wp = True, "remote"
            elif "hybrid" in wts:
                rem, wp = False, "hybrid"
            else:
                rem, wp = infer_remote(loc, o.get("title"))
            stext = o.get("salary") or None
            res.jobs.append(RawJob(
                ext_id=o["guid"], title=html.unescape(o["title"]), url=o.get("detailsPageUrl") or f"https://www.dice.com/job-detail/{o['guid']}",
                location=loc, remote=rem, workplace=wp, posted_at=parse_date(o.get("postedDate")),
                company_name=o.get("companyName"), salary=parse_salary_text(stext, assume_usd=True) if stext else None,
                salary_text=stext if stext and stext.lower() != "depends on experience" else None,
                extra={"employer_type": o.get("employerType"), "employment_type": o.get("employmentType"),
                       "apply_type": "easy" if o.get("easyApply") else None, "summary": (o.get("summary") or "")[:600]},
            ))
        mark_ok(self, q)
        return res


async def dice_detail(net: Net, url: str) -> dict:
    """Full description + exact date/salary from the job page's JSON-LD."""
    r = await net.get(url, headers=LI_HEADERS, retries=1, accept_status=(200, 404, 410), max_bytes=4_000_000)
    if r.status != 200:
        return {"closed": True} if r.status in (404, 410) else {}
    for blob in re.findall(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', r.text, re.S | re.I):
        try:
            d = json.loads(blob.strip())
        except ValueError:
            continue
        for item in d if isinstance(d, list) else [d]:
            if not isinstance(item, dict) or item.get("@type") != "JobPosting":
                continue
            out = {"description": html_to_text(item.get("description"))}
            if item.get("datePosted"):
                out["posted_at"] = parse_date(item["datePosted"])
            bs = item.get("baseSalary") or {}
            v = bs.get("value") if isinstance(bs, dict) else None
            if isinstance(v, dict) and (v.get("minValue") or v.get("maxValue")):
                unit = (v.get("unitText") or "YEAR").upper()
                mult = 2080 if unit == "HOUR" else 12 if unit == "MONTH" else 1
                try:
                    lo, hi = float(v.get("minValue") or v.get("maxValue")), float(v.get("maxValue") or v.get("minValue"))
                    out["salary"] = (lo * mult, hi * mult, (bs.get("currency") or "USD").upper())
                except (TypeError, ValueError):
                    pass
            if "TELECOMMUTE" in json.dumps(item.get("jobLocationType") or ""):
                out["remote"], out["workplace"] = True, "remote"
            return out
    return {}


BOARD_SOURCES = [LinkedIn(), JobSpySource("indeed", "indeed", 240, 5.0), JobSpySource("glassdoor", "glassdoor", 600, 1.0), Dice()]
