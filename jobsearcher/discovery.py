"""Continuous company discovery. Several independent feeds produce candidate
(ats, slug) pairs, company names, and company websites; validators turn them into
polled companies. Every feed keeps a persistent cursor so it resumes after restarts.

Feeds:
  commoncrawl  - mines the Common Crawl URL index for every ATS board domain, crawl by crawl
  hn           - Hacker News comments linking to ATS boards + monthly "Who is hiring" threads
  aggregators  - remote job boards' apply links, descriptions and company names
  yc           - Y Combinator company directory (names + websites)
  search       - optional Brave Search API queries for fresh ATS postings
  dorks        - Yahoo `site:` dorks over ATS domains (Bing ignores the operator for this client)
  workable     - Workable's cross-company job search (company names, websites, boards)
  crtsh        - Certificate Transparency subdomains of multi-tenant ATS vendors (crt.sh)
  sites        - scans company websites/careers pages for embedded ATS boards
  names        - guesses ATS slugs from company names and probes them
"""
from __future__ import annotations

import html as html_mod
import json
import logging
import random
import re
import subprocess
import time
import urllib.robotparser
from collections import deque
from urllib.parse import quote, unquote, urlencode, urljoin

from .aggregators import AGG_HOST_KEY, AGGREGATORS, WHOS_HIRING_NAME, effective_interval
from .boards import BOARD_SOURCES
from .ats import ADAPTERS, SLUG_GUESS_ORDER
from .config import Config
from .db import CASE_INSENSITIVE_ATS, DB
from .extract import company_key, domain_of, find_boards, html_to_text, normalize_slug, slug_guesses
from .activity import emit
from .ingest import upsert_jobs
from .matcher import blocked_poster, title_matches
from .net import FetchError, HostUnavailable, Net

log = logging.getLogger("discovery")

CC_PATTERNS = [
    "jobs.ashbyhq.com/*", "jobs.lever.co/*", "boards.greenhouse.io/*", "job-boards.greenhouse.io/*",
    "job-boards.eu.greenhouse.io/*", "jobs.eu.lever.co/*", "apply.workable.com/*", "jobs.smartrecruiters.com/*",
    "careers.smartrecruiters.com/*", "*.recruitee.com", "*.breezy.hr", "*.jobs.personio.de", "*.jobs.personio.com",
    "ats.rippling.com/*", "*.myworkdayjobs.com", "*.bamboohr.com", "*.icims.com",
]
HN_QUERIES = ["greenhouse.io", "lever.co", "ashbyhq.com", "workable.com", "myworkdayjobs.com", "smartrecruiters.com",
              "recruitee.com", "breezy.hr", "rippling.com", "personio", "bamboohr.com", "icims.com"]
CAREER_LINK = re.compile(r'href=["\']([^"\'#]*?(?:careers?|jobs|join-us|join|work-with-us|hiring|open-positions|openings)[^"\'#]*)["\']', re.I)
URL_RE = re.compile(r"https?://[^\s\"'<>)]+", re.I)
SKIP_SITE_DOMAINS = re.compile(r"(news\.ycombinator|ycombinator\.com|github\.com|linkedin\.com|twitter\.com|x\.com|"
                               r"youtube\.com|medium\.com|google\.com|wikipedia\.org|facebook\.com|instagram\.com|"
                               r"notion\.site|docs\.google|bit\.ly|lnkd\.in|t\.co|apple\.com/app|play\.google|"
                               r"greenhouse\.io|lever\.co|ashbyhq\.com|workable\.com|myworkdayjobs|wellfound|angel\.co)", re.I)

NAME_STOPWORDS = {"update", "updated", "edit", "note", "hiring", "remote", "we", "our", "the", "hi", "hello", "company",
                  "location", "role", "roles", "position", "positions", "fulltime", "full time", "onsite", "hybrid",
                  "us", "usa", "senior", "engineer", "engineers", "software", "startup", "stealth", "stealth startup",
                  "various", "multiple", "n a", "na", "tbd", "anonymous", "confidential", "recruiter", "agency"}

SEEDS = {  # bootstrap; each is validated like any other candidate
    "greenhouse": ["gitlab", "datadog", "mongodb", "elastic", "twilio", "airbnb", "stripe", "dropbox",
                   "reddit", "discord", "figma", "databricks", "okta", "pagerduty", "grafanalabs", "fastly",
                   "digitalocean", "coinbase", "robinhood", "doordashusa", "vercel", "hashicorp", "chainguard",
                   "planetscale", "temporal", "cockroachlabs", "sentry", "honeycomb", "launchdarkly", "netlify",
                   "circleci", "harness", "zscaler", "crowdstrike", "affirm", "chime", "gusto", "lyft", "instacart"],
    "lever": ["palantir", "spotify", "plaid", "mistral", "atlassian", "kraken123", "cloudbees", "dnsimple"],
    "ashby": ["ramp", "linear", "supabase", "posthog", "notion", "openai", "replit", "deel", "zapier", "1password",
              "render", "railway", "fly.io", "tailscale", "modal", "sourcegraph", "warp", "cursor", "clickhouse"],
}


class Budget:
    """Sliding one-hour request budget (in memory; resets on restart, which is harmless)."""

    def __init__(self, per_hour: int):
        self.per_hour = per_hour
        self.events: deque[float] = deque()

    def take(self, n: int = 1) -> bool:
        now = time.time()
        while self.events and now - self.events[0] > 3600:
            self.events.popleft()
        if len(self.events) + n > self.per_hour:
            return False
        for _ in range(n):
            self.events.append(now)
        return True

    @property
    def remaining(self) -> int:
        now = time.time()
        while self.events and now - self.events[0] > 3600:
            self.events.popleft()
        return self.per_hour - len(self.events)


class Discovery:
    def __init__(self, cfg: Config, db: DB, net: Net):
        self.cfg, self.db, self.net = cfg, db, net
        self._skip_logged: dict[str, float] = {}
        d = cfg.discovery
        self.probe_budget = Budget(int(d.get("probe_budget_per_hour", 900)))
        self.guess_budget = Budget(int(d.get("slug_guess_budget_per_hour", 300)))
        self.site_budget = Budget(int(d.get("website_scan_budget_per_hour", 120)))
        self.robots: dict[str, urllib.robotparser.RobotFileParser | None] = {}

    # ------------------------------------------------------------------ sinks
    def add_candidate(self, ats: str, slug: str, source: str, detail: str = "", priority: int = 1) -> bool:
        if ats not in ADAPTERS:
            return False
        same = "lower(slug)=lower(?)" if ats in CASE_INSENSITIVE_ATS else "slug=?"
        if self.db.one(f"SELECT 1 FROM companies WHERE ats=? AND {same}", (ats, slug)):
            return False
        cur = self.db.x("INSERT OR IGNORE INTO candidates(ats,slug,source,source_detail,priority,first_seen,next_try_at) "
                        "VALUES(?,?,?,?,?,?,?)", (ats, slug, source, detail[:300], priority, time.time(), time.time()))
        if not cur.rowcount and priority > 1:
            self.db.x("UPDATE candidates SET priority=MAX(priority,?) WHERE ats=? AND slug=? AND status='pending'", (priority, ats, slug))
        return bool(cur.rowcount)

    def harvest(self, text: str, source: str, detail: str = "", priority: int = 1) -> int:
        n = 0
        for ats, slug in find_boards(text):
            n += self.add_candidate(ats, slug, source, detail, priority)
        return n

    def add_name(self, name: str | None, source: str, priority: int = 1) -> None:
        if not name:
            return
        clean = re.sub(r"[^a-z0-9 ]+", " ", name.lower()).strip()
        if clean in NAME_STOPWORDS or len(clean.split()) > 6:
            return
        if blocked_poster(self.cfg, name):
            return
        key = company_key(name)
        if len(key) < 3 or self.db.one("SELECT 1 FROM companies WHERE company_key=?", (key,)):
            return
        cur = self.db.x("INSERT OR IGNORE INTO name_candidates(name_key,name,source,priority,first_seen,next_try_at) VALUES(?,?,?,?,?,?)",
                        (key, name.strip()[:120], source, priority, time.time(), time.time()))
        if not cur.rowcount and priority > 1:
            self.db.x("UPDATE name_candidates SET priority=MAX(priority,?) WHERE name_key=? AND status='pending'", (priority, key))

    def add_site(self, url: str | None, name: str | None, source: str, priority: int = 1) -> None:
        dom = domain_of(url)
        if not dom or SKIP_SITE_DOMAINS.search(dom) or "." not in dom:
            return
        cur = self.db.x("INSERT OR IGNORE INTO sites(domain,url,company_name,source,priority,first_seen,next_try_at) VALUES(?,?,?,?,?,?,?)",
                        (dom, f"https://{dom}/", (name or "")[:120], source, priority, time.time(), time.time()))
        if not cur.rowcount and priority > 1:
            self.db.x("UPDATE sites SET priority=MAX(priority,?) WHERE domain=? AND status='pending'", (priority, dom))

    def add_company(self, ats: str, slug: str, name: str | None, via: str, first_poll_at: float | None = None) -> int | None:
        now = time.time()
        ck = company_key(name) if name else company_key(slug.split("|")[0])
        cur = self.db.x(
            "INSERT OR IGNORE INTO companies(ats,slug,name,company_key,status,tier,next_poll_at,discovered_via,discovered_at) "
            "VALUES(?,?,?,?,'active','warm',?,?,?)", (ats, slug, name, ck, first_poll_at or now, via, now))
        if cur.rowcount:
            self.db.x("UPDATE candidates SET status='valid', checked_at=? WHERE ats=? AND slug=?", (now, ats, slug))
            return cur.lastrowid
        return None

    def seed(self) -> int:
        n = 0
        for ats, slugs in SEEDS.items():
            for s in slugs:
                n += self.add_candidate(ats, s, "seed", priority=10)
        return n

    # ------------------------------------------------------------- validation
    ERROR_GIVEUP_WAIT = 7 * 86400   # a candidate that errored 4 times in a row is retried after this

    async def validate_step(self, max_n: int = 40) -> int:
        now = time.time()
        rows = self.db.all("SELECT * FROM candidates WHERE status='pending' AND next_try_at<=? ORDER BY priority DESC, first_seen LIMIT ?",
                           (now, max_n))
        done = 0
        for c in rows:
            if not self.probe_budget.take():
                break
            ad = ADAPTERS[c["ats"]]
            try:
                ok, name = await ad.probe(self.net, c["slug"])
            except HostUnavailable as e:
                self.db.x("UPDATE candidates SET next_try_at=? WHERE id=?", (e.until + 30, c["id"]))
                continue
            except (FetchError, ValueError, KeyError, TypeError) as e:
                emit("discover", f"probe {c['ats']}/{c['slug']} (via {c['source']}) error: {e}"[:300], "warn", step="validate")
                att = c["attempts"] + 1
                st = "invalid" if att >= 4 else "pending"
                # given up: leave it a week. A short wait here let the re-open sweep below reset it to
                # attempts=0 a few hours later, so dead/private boards were probed ~30 times a day forever
                wait = self.ERROR_GIVEUP_WAIT if st == "invalid" else min(600 * 2 ** att, 86400 * 7)
                self.db.x("UPDATE candidates SET attempts=?, last_error=?, status=?, next_try_at=? WHERE id=?",
                          (att, str(e)[:300], st, now + wait, c["id"]))
                continue
            if ok:
                cid = self.add_company(c["ats"], c["slug"], name, c["source"])
                self.db.x("UPDATE candidates SET status='valid', checked_at=? WHERE id=?", (now, c["id"]))
                emit("discover", f"probe {c['ats']}/{c['slug']} (via {c['source']}): VALID board {name or ''}".rstrip()
                     + ("" if cid else " (already tracked)"), "ok", step="validate")
                if cid:
                    self.db.event("info", "discovered", f"New board {c['ats']}/{c['slug']} ({name or '?'}) via {c['source']}")
            else:
                recheck = float(self.cfg.discovery.get("invalid_recheck_days", 60)) * 86400
                emit("discover", f"probe {c['ats']}/{c['slug']} (via {c['source']}): no board", step="validate")
                self.db.x("UPDATE candidates SET status='invalid', checked_at=?, next_try_at=? WHERE id=?", (now, now + recheck, c["id"]))
            done += 1
        # periodically re-open old invalid candidates (boards get created later)
        self.db.x("UPDATE candidates SET status='pending', attempts=0 WHERE status='invalid' AND next_try_at<=? AND id IN "
                  "(SELECT id FROM candidates WHERE status='invalid' AND next_try_at<=? LIMIT 50)", (now, now))
        return done

    # ------------------------------------------------------------ commoncrawl
    async def commoncrawl_step(self) -> int:
        now = time.time()
        info = self.db.cursor_get("cc:collinfo", {}) or {}
        if not info.get("crawls") or now - info.get("at", 0) > 86400:
            r = await self.net.get("https://index.commoncrawl.org/collinfo.json", timeout=60)
            crawls = [c["id"] for c in r.json()][: int(self.cfg.discovery.get("commoncrawl_crawls", 12))]
            info = {"crawls": crawls, "at": now}
            self.db.cursor_set("cc:collinfo", info)
        for crawl in info["crawls"]:
            for pat in CC_PATTERNS:
                key = f"cc:{crawl}:{pat}"
                st = self.db.cursor_get(key, {}) or {}
                if st.get("done"):
                    continue
                if st.get("skip_until", 0) > now:
                    continue
                base = f"https://index.commoncrawl.org/{crawl}-index?url={quote(pat, safe='*/.')}&output=json&fl=url"
                try:
                    if "pages" not in st:
                        r = await self.net.get(base + "&showNumPages=true", timeout=120, retries=2, accept_status=(200, 404))
                        st["pages"] = int(r.json().get("pages", 0)) if r.status == 200 else 0
                        st["page"] = 0
                        if st["pages"] == 0:
                            st["done"] = True
                        self.db.cursor_set(key, st)
                        return 1
                    page = st.get("page", 0)
                    r = await self.net.get(f"{base}&page={page}", timeout=180, retries=2, accept_status=(200, 404))
                    if r.status == 200 and '"url"' not in r.text[:5000]:
                        raise FetchError("empty/invalid index page")
                    found =self.harvest(r.text, "commoncrawl", f"{crawl} {pat} p{page}") if r.status == 200 else 0
                    st["page"] = page + 1
                    st["found"] = st.get("found", 0) + found
                    st["fails"] = 0
                    if st["page"] >= st["pages"]:
                        st["done"] = True
                    self.db.cursor_set(key, st)
                    return 1
                except HostUnavailable:
                    return 0
                except (FetchError, ValueError) as e:
                    # The CC index server is often overloaded (504s, resets surfacing as 400s).
                    # Back off this segment exponentially and move on to others; only give up
                    # on a single page after many tries spread over ~a day.
                    st["fails"] = st.get("fails", 0) + 1
                    if st["fails"] >= 10:
                        st["page"] = st.get("page", 0) + 1
                        st["fails"] = 0
                        st["skipped_pages"] = st.get("skipped_pages", 0) + 1
                        if "pages" in st and st["page"] >= st["pages"]:
                            st["done"] = True
                    st["skip_until"] = now + min(300 * 2 ** st.get("fails", 1), 6 * 3600)
                    self.db.cursor_set(key, st)
                    self.db.heartbeat("disc:commoncrawl", "error", f"{pat}: {e}")
                    return 0
        return 0

    # --------------------------------------------------------------------- hn
    async def hn_step(self) -> int:
        n = 0
        now = int(time.time())
        for q in HN_QUERIES:
            st = self.db.cursor_get(f"hn:{q}", {}) or {}
            newest = st.get("newest", now - 86400 * 30)
            url = (f"https://hn.algolia.com/api/v1/search_by_date?query={quote(q)}&tags=comment&hitsPerPage=200"
                   f"&numericFilters=created_at_i>{newest}")
            r = await self.net.get(url)
            hits = r.json().get("hits", [])
            for h in hits:
                n += self.harvest(h.get("comment_text") or "", "hn", f"comment {h.get('objectID')}", priority=4)
            if hits:
                st["newest"] = max(h.get("created_at_i", 0) for h in hits)
            # backfill older history a page at a time until 2021
            oldest = st.get("oldest", now - 86400 * 30)
            if oldest > 1609459200:
                r = await self.net.get(f"https://hn.algolia.com/api/v1/search_by_date?query={quote(q)}&tags=comment"
                                       f"&hitsPerPage=500&numericFilters=created_at_i<{oldest}")
                hb = r.json().get("hits", [])
                for h in hb:
                    n += self.harvest(h.get("comment_text") or "", "hn", f"comment {h.get('objectID')}", priority=2)
                st["oldest"] = min((h.get("created_at_i", oldest) for h in hb), default=0) if hb else 0
            self.db.cursor_set(f"hn:{q}", st)
        n += await self._whos_hiring()
        return n

    async def _whos_hiring(self) -> int:
        r = await self.net.get("https://hn.algolia.com/api/v1/search_by_date?tags=story,author_whoishiring&hitsPerPage=6")
        n = 0
        for story in r.json().get("hits", []):
            title = (story.get("title") or "").lower()
            if "who is hiring" not in title:
                continue
            sid = story["objectID"]
            st = self.db.cursor_get(f"hnwh:{sid}", {}) or {}
            age_days = (time.time() - story.get("created_at_i", 0)) / 86400
            refresh = 3600 if age_days < 10 else 86400 if age_days < 40 else None
            if st.get("at") and (refresh is None or time.time() - st["at"] < refresh):
                continue
            item = await self.net.get(f"https://hn.algolia.com/api/v1/items/{sid}", timeout=90)
            for c in item.json().get("children", []) or []:
                text = c.get("text") or ""
                if not text:
                    continue
                plain = html_to_text(text, 4000)
                relevant = bool(re.search(r"software engineer|backend|developer|\bengineer\b", plain, re.I))
                remote = bool(re.search(r"remote", plain, re.I))
                pri = 8 if (relevant and remote) else 5 if relevant else 2
                n += self.harvest(text.replace("&#x2F;", "/"), "hn-whoshiring", f"story {sid}", priority=pri)
                m = WHOS_HIRING_NAME.match(plain)
                if m:
                    self.add_name(m.group(1), "hn-whoshiring", pri)
                for u in URL_RE.findall(text.replace("&#x2F;", "/"))[:3]:
                    self.add_site(u, m.group(1) if m else None, "hn-whoshiring", pri)
            st["at"] = time.time()
            self.db.cursor_set(f"hnwh:{sid}", st)
        return n

    # ------------------------------------------------------------ aggregators
    # Job sites with a loop of their own (app.py), so they never wait behind the slower feeds.
    OWN_LOOP = ("linkedin",)

    async def aggregators_step(self) -> dict:
        out = {}
        for agg in AGGREGATORS + BOARD_SOURCES:
            if agg.name not in self.OWN_LOOP:
                r = await self.run_feed(agg)
                if r:
                    out[agg.name] = r
        return out

    async def linkedin_step(self) -> dict | None:
        """LinkedIn on its own loop: about once a minute (rotation_seconds), whatever the others are doing."""
        agg = next(a for a in BOARD_SOURCES if a.name == "linkedin")
        return await self.run_feed(agg)

    async def run_feed(self, agg) -> dict | None:
        """One run of a job site / feed if it's due. Returns counters, or None if skipped or failed."""
        if not agg.enabled(self.cfg):
            return None
        key = f"agg:{agg.name}"
        st = self.db.cursor_get(key, {}) or {}
        proxied = self.net.proxy.applies(agg.name) or self.net.proxy.applies(AGG_HOST_KEY.get(agg.name, agg.name))
        interval = effective_interval(self.cfg, agg, proxied)
        if time.time() - st.get("at", 0) < interval:
            return None
        agg.state = st   # rotating sources (LinkedIn/Indeed) keep their per-query cursor here
        tally = {"new": 0, "found": 0}

        def ingest(jobs, harvest=()):
            # jobs: group by company so dedupe/company keys work
            by_co: dict[str, list] = {}
            for j in jobs:
                by_co.setdefault(company_key(j.company_name) or "unknown", []).append(j)
            for ck, cjobs in by_co.items():
                s = upsert_jobs(self.db, self.cfg, source=agg.name, scope=ck, jobs=cjobs, company_id=None,
                                company_name=cjobs[0].company_name, ckey=ck, baseline_done=bool(st.get("at")),
                                complete=False)
                tally["new"] += s["new"]
            # discovery: ATS links in descriptions/apply URLs, plus names of companies hiring for our roles
            for blob in harvest:
                tally["found"] += self.harvest(blob, f"agg:{agg.name}", priority=6)
            for j in jobs:
                rel = title_matches(self.cfg, j.title)
                self.add_name(j.company_name, f"agg:{agg.name}", 9 if rel else 3)

        def progress(res, note: str = ""):
            """Mid-run hand-over: ingest the jobs found since the last call, and mark the run alive."""
            ingest(res.jobs[res.flushed:])
            res.flushed = len(res.jobs)
            self.db.cursor_set(key, st)      # keeps per-query progress (q_ok, sweep_at) if the run dies later
            self.db.heartbeat(f"agg:{agg.name}", "running", note[:200])

        agg.progress = progress
        try:
            res = await agg.fetch(self.net, self.cfg)
        except HostUnavailable as e:
            # once per pause, not on every 5 s check while it lasts
            if self._skip_logged.get(agg.name) != e.until:
                self._skip_logged[agg.name] = e.until
                emit("feed", f"{agg.name} skipped: {e}"[:300], "warn", feed=agg.name)
            return None
        except Exception as e:  # noqa: BLE001 - one broken feed must not stop the others
            now = time.time()
            emit("feed", f"{agg.name} failed: {type(e).__name__}: {e}"[:400], "error", feed=agg.name)
            st["fails"] = st.get("fails", 0) + 1
            st["last_error"] = str(e)[:300]
            st["attempt_at"] = now
            st["at"] = now - interval + min(600 * st["fails"], interval)
            self.db.cursor_set(key, st)
            self.db.heartbeat(f"agg:{agg.name}", "error", str(e)[:200])
            self.net.persist()
            return None
        finally:
            agg.progress = None
        ingest(res.jobs[res.flushed:], res.harvest)
        new, found = tally["new"], tally["found"]
        now = time.time()
        st.update({"at": now, "ok_at": now, "attempt_at": now, "fails": 0, "last_error": None,
                   "last_jobs": len(res.jobs), "last_new": new, "last_found": found})
        self.db.cursor_set(key, st)
        self.db.heartbeat(f"agg:{agg.name}", "ok", f"{len(res.jobs)} jobs, {new} new, {found} new boards")
        rel = sum(1 for j in res.jobs if title_matches(self.cfg, j.title))
        emit("feed", f"{agg.name}: {len(res.jobs)} jobs ({rel} target-role titles), {new} new, {found} new boards found",
             "ok" if new or found else "info", feed=agg.name, n=len(res.jobs), new=new)
        return {"jobs": len(res.jobs), "new": new, "boards": found}

    # --------------------------------------------------------------------- yc
    async def yc_step(self) -> int:
        r = await self.net.get("https://yc-oss.github.io/api/companies/all.json", timeout=120)
        n = 0
        for c in r.json():
            if (c.get("status") or "").lower() not in ("active", "public"):
                continue
            pri = 4 if c.get("isHiring") else 1
            if c.get("website"):
                self.add_site(c["website"], c.get("name"), "yc", pri)
            else:
                self.add_name(c.get("name"), "yc", pri)
            n += 1
        return n

    # ----------------------------------------------------------------- search
    async def search_step(self) -> int:
        key = self.cfg.env.get("BRAVE_API_KEY")
        if not key:
            return 0
        domains = ["jobs.ashbyhq.com", "jobs.lever.co", "job-boards.greenhouse.io", "boards.greenhouse.io",
                   "apply.workable.com", "myworkdayjobs.com", "jobs.smartrecruiters.com", "ats.rippling.com"]
        terms = ['"software engineer" remote', '"backend engineer" remote']
        n = 0
        for d in domains:
            for t in terms:
                r = await self.net.get(f"https://api.search.brave.com/res/v1/web/search?q={quote(f'site:{d} {t}')}&count=20&freshness=pw",
                                       headers={"X-Subscription-Token": key, "Accept": "application/json"})
                if r.status != 200:
                    continue
                for res in (r.json().get("web") or {}).get("results", []):
                    n += self.harvest(res.get("url") or "", "search", t, priority=7)
        return n

    async def dork_step(self) -> int:
        """One search-engine `site:` dork per run; cursor "dork:qi" rotates dorks."""
        b = self.cfg.discovery.get("dorks", {}) or {}
        dorks = [(d, t) for d in b.get("domains", []) for t in b.get("terms", [])]
        if not dorks:
            return 0
        qi = int(self.db.cursor_get("dork:qi", 0) or 0) % len(dorks)
        domain, term = dorks[qi]
        url = "https://search.yahoo.com/search?" + urlencode({"p": f"site:{domain} {term}", "n": "30"})
        try:
            text = (await self.net.get(url, group="dorks", headers=DORK_HEADERS, retries=1, accept_status=(200,))).text
            links = _dork_links(text)
        except (FetchError, HostUnavailable, ValueError) as e:
            log.info("dork %s %r: %s", domain, term, e)
            return 0
        n = sum(self.harvest(link, "dorks", f"{domain} {term}", priority=7) for link in links)
        self.db.cursor_set("dork:qi", (qi + 1) % len(dorks))
        log.info("dork %s %r: %d links, %d new candidates", domain, term, len(links), n)
        return n

    async def workable_search_step(self) -> int:
        """One page of Workable's cross-company job search; cursor "wsearch" = {qi, q, token}."""
        queries = list((self.cfg.discovery.get("boards", {}) or {}).get("queries", []))
        if not queries:
            return 0
        st = self.db.cursor_get("wsearch", {}) or {}
        qi = int(st.get("qi", 0)) % len(queries)
        token = st.get("token") if st.get("q") == queries[qi] else None
        q = queries[qi]
        url = f"https://jobs.workable.com/api/v1/jobs?query={quote(q)}&location={quote('United States')}&workplace=remote"
        if token:
            url += f"&nextPageToken={quote(token, safe='')}"
        try:
            r = await self.net.get(url, retries=1, timeout=30, accept_status=(200,))
            payload = r.json()
        except (FetchError, HostUnavailable, ValueError) as e:
            log.info("workable-search %r: %s", q, e)
            return 0
        companies = _workable_companies(payload)
        for name, website, job_url in companies:
            self.add_name(name, "workable-search", priority=6)
            self.add_site(website, name, "workable-search", priority=6)
            self.harvest(" ".join(filter(None, [job_url, website])), "workable-search", name or "", priority=6)
        nxt = payload.get("nextPageToken") if isinstance(payload, dict) else None
        if nxt:
            st = {"qi": qi, "q": q, "token": nxt}
        else:
            nqi = (qi + 1) % len(queries)
            st = {"qi": nqi, "q": queries[nqi], "token": None}
        self.db.cursor_set("wsearch", st)
        log.info("workable-search %r: %d companies, next=%s", q, len(companies), "page" if nxt else "query")
        return len(companies)

    async def crtsh_step(self) -> int:
        """Certificate Transparency subdomains of one multi-tenant ATS vendor per run (crt.sh).
        Cursors: "crtsh:vi" picks the vendor; "crtsh:<vendor>" = {i} resumes long tenant lists."""
        vendors = list((self.cfg.discovery.get("crtsh", {}) or {}).get("vendors", []))
        if not vendors:
            return 0
        vi = int(self.db.cursor_get("crtsh:vi", 0) or 0) % len(vendors)
        vendor = vendors[vi]
        try:
            r = await self.net.get(f"https://crt.sh/?q=%25.{vendor}&output=json&exclude=expired", retries=1, timeout=60)
            rows = json.loads(r.text) if r.text.strip() else []
        except (FetchError, HostUnavailable, ValueError) as e:   # JSONDecodeError is a ValueError; crt.sh often serves HTML/502
            log.info("crtsh %s: %s", vendor, e)
            return 0
        if not isinstance(rows, list):
            log.info("crtsh %s: unexpected payload %s", vendor, type(rows).__name__)
            return 0
        names = _crtsh_names(rows, vendor)
        pairs = sorted({p for p in (_crtsh_slug(vendor, nm) for nm in names) if p})
        key = f"crtsh:{vendor}"
        added = 0
        if pairs:
            i = int((self.db.cursor_get(key, {}) or {}).get("i", 0)) % len(pairs)
            for ats, slug in pairs[i:i + CRTSH_BATCH]:
                added += self.add_candidate(ats, slug, "crtsh", vendor, priority=4)
            self.db.cursor_set(key, {"i": (i + CRTSH_BATCH) % len(pairs), "pairs": len(pairs)})
        self.db.cursor_set("crtsh:vi", (vi + 1) % len(vendors))
        log.info("crtsh %s: %d names, %d boards, %d candidates added", vendor, len(names), len(pairs), added)
        return added

    # ------------------------------------------------------------------ sites
    async def _allowed(self, dom: str, url: str) -> bool:
        if dom not in self.robots:
            rp = urllib.robotparser.RobotFileParser()
            try:
                r = await self.net.get(f"https://{dom}/robots.txt", retries=0, timeout=15, accept_status=(200, 401, 403, 404, 410))
                if r.status == 200:
                    rp.parse(r.text.splitlines())
                else:
                    rp.allow_all = True
            except Exception:  # noqa: BLE001
                rp.allow_all = True
            self.robots[dom] = rp
            if len(self.robots) > 5000:
                self.robots.clear()
        rp = self.robots[dom]
        return rp.can_fetch(self.cfg.user_agent, url) if rp else True

    async def site_step(self, max_n: int = 10) -> int:
        now = time.time()
        rows = self.db.all("SELECT * FROM sites WHERE status='pending' AND next_try_at<=? ORDER BY priority DESC, first_seen LIMIT ?", (now, max_n))
        n = 0
        for s in rows:
            if not self.site_budget.take():
                break
            found: set = set()
            try:
                found = await self._scan(s["domain"], s["url"])
            except HostUnavailable as e:
                self.db.x("UPDATE sites SET next_try_at=? WHERE id=?", (e.until + 60, s["id"]))
                continue
            except Exception as e:  # noqa: BLE001
                att = s["attempts"] + 1
                self.db.x("UPDATE sites SET attempts=?, last_error=?, status=?, next_try_at=? WHERE id=?",
                          (att, str(e)[:300], "error" if att >= 3 else "pending", now + 3600 * 6 * att, s["id"]))
                if att >= 3:
                    self.add_name(s["company_name"], f"site-fail:{s['source']}", max(1, s["priority"] - 1))
                continue
            for ats, slug in found:
                self.add_candidate(ats, slug, f"site:{s['source']}", s["domain"], priority=max(5, s["priority"]))
            self.db.x("UPDATE sites SET status='done', found=?, next_try_at=? WHERE id=?",
                      (json.dumps(sorted(f"{a}/{b}" for a, b in found)), now + 90 * 86400, s["id"]))
            if not found:
                self.add_name(s["company_name"], f"site-none:{s['source']}", s["priority"])
            n += 1
        # rescan finished sites every 90 days (companies switch ATS)
        self.db.x("UPDATE sites SET status='pending' WHERE status='done' AND next_try_at<=? AND id IN "
                  "(SELECT id FROM sites WHERE status='done' AND next_try_at<=? LIMIT 20)", (now, now))
        return n

    async def _scan(self, dom: str, url: str) -> set:
        found: set = set()
        if not await self._allowed(dom, url):
            return found
        r = await self.net.get(url, retries=1, timeout=20, max_bytes=3_000_000, accept_status=(200, 404, 410, 403, 401))
        if r.status != 200:
            raise FetchError(f"homepage HTTP {r.status}", r.status)
        html = r.text
        found |= find_boards(html)
        if found:
            return found
        links = []
        for m in CAREER_LINK.finditer(html):
            href = urljoin(r.url, m.group(1))
            if domain_of(href) and (domain_of(href) == dom or domain_of(href).endswith("." + dom)) and href not in links:
                links.append(href)
        if not links:
            links = [f"https://{dom}/careers", f"https://{dom}/jobs"]
        for link in links[:2]:
            if not await self._allowed(dom, link):
                continue
            try:
                r2 = await self.net.get(link, retries=0, timeout=20, max_bytes=3_000_000, accept_status=(200, 404, 410, 403, 401))
            except FetchError:
                continue
            if r2.status == 200:
                found |= find_boards(r2.text + " " + r2.url)
                if found:
                    break
        return found

    # ----------------------------------------------------------------- github
    def _add_bulk(self, boards: set, via: str) -> int:
        """Boards from maintained lists: add straight to polling, first polls spread out so
        thousands of new boards don't hit any host at once (a 404 on first poll retires them)."""
        spread = float(self.cfg.discovery.get("github", {}).get("spread_hours", 12)) * 3600
        now = time.time()
        n = 0
        with self.db.tx():
            for ats, slug in boards:
                if ats not in ADAPTERS:
                    continue
                cur = self.db.x(
                    "INSERT OR IGNORE INTO companies(ats,slug,company_key,status,tier,next_poll_at,discovered_via,discovered_at) "
                    "VALUES(?,?,?,'active','warm',?,?,?)",
                    (ats, slug, company_key(slug.split("|")[0]), now + random.uniform(0, spread), via, now))
                if cur.rowcount:
                    n += 1
                    self.db.x("UPDATE candidates SET status='valid', checked_at=? WHERE ats=? AND slug=?", (now, ats, slug))
        return n

    async def github_lists_step(self) -> dict:
        out = {}
        lists = list(self.cfg.discovery.get("github_lists", []))
        # lists found by code search that turned out to be big board lists
        for r in self.db.all("SELECT key, value FROM cursors WHERE key LIKE 'ghlist:dyn:%'"):
            lists.append({"url": r["key"][len("ghlist:dyn:"):], "kind": "text", "dynamic": True})
        for src in lists:
            url, kind = src["url"], src.get("kind", "text")
            key = f"ghlist:{url}" if not src.get("dynamic") else f"ghlist:dyn:{url}"
            st = self.db.cursor_get(key, {}) or {}
            if src.get("dynamic") and time.time() - st.get("at", 0) < 7 * 86400:
                continue
            try:
                r = await self.net.get(url, etag=st.get("etag"), timeout=120, max_bytes=60_000_000, accept_status=(200, 304, 404))
            except HostUnavailable:
                break
            except FetchError as e:
                st.update({"error": str(e)[:200], "at": time.time()})
                self.db.cursor_set(key, st)
                continue
            repo = "/".join(url.split("/")[3:5])
            if r.status == 304:
                st["at"] = time.time()
                self.db.cursor_set(key, st)
                continue
            if r.status == 404:
                st.update({"error": "404", "at": time.time()})
                self.db.cursor_set(key, st)
                continue
            boards: set = set()
            if kind == "slugs":
                ats = src["ats"]
                try:
                    items = json.loads(r.content)
                except ValueError:
                    items = []
                for it in items if isinstance(items, list) else []:
                    if not isinstance(it, str):
                        continue
                    sl = it if ats == "workday" else normalize_slug(ats, it)
                    if sl and (ats != "workday" or (sl.count("|") == 2 and not re.fullmatch(r"wd\d+", sl.split("|")[0]))):
                        boards.add((ats, sl))
            else:
                boards = find_boards(r.text)
            added = self._add_bulk(boards, f"github:{repo}")
            # job-list JSONs that hide apply links behind shorteners still name the company
            names = 0
            if kind == "text" and url.endswith(".json"):
                for nm in set(re.findall(r'"company(?:_name)?"\s*:\s*"([^"]{2,80})"', r.text[:30_000_000])):
                    before = self.db.val("SELECT COUNT(*) FROM name_candidates", (), 0)
                    self.add_name(nm, f"github:{repo}", 2)
                    names += self.db.val("SELECT COUNT(*) FROM name_candidates", (), 0) - before
            sites = 0
            if kind == "sites":
                pri = int(src.get("priority", 3))
                for u in set(URL_RE.findall(r.text)):
                    u = u.rstrip(".,;:)]*_`'\"")
                    if "github.com" in u or "githubusercontent" in u:
                        continue
                    before = self.db.val("SELECT COUNT(*) FROM sites", (), 0)
                    self.add_site(u, None, f"github:{repo}", pri)
                    sites += self.db.val("SELECT COUNT(*) FROM sites", (), 0) - before
            st.update({"etag": r.headers.get("etag"), "at": time.time(), "boards": len(boards), "added": added,
                       "sites": sites, "names": names, "error": None, "repo": repo, "kind": kind})
            self.db.cursor_set(key, st)
            if added or sites:
                self.db.event("info", "github", f"{repo}: {added} new boards, {sites} new sites ({len(boards)} boards in list)")
            out[url.rsplit("/", 1)[-1]] = added
        return out

    def _github_token(self) -> str | None:
        tok = self.cfg.env.get("GITHUB_TOKEN")
        if tok:
            return tok
        if not hasattr(self, "_gh_tok"):
            try:
                self._gh_tok = subprocess.run(["gh", "auth", "token"], capture_output=True, text=True, timeout=10).stdout.strip() or None
            except (OSError, subprocess.SubprocessError):
                self._gh_tok = None
        return self._gh_tok

    GH_HOSTS = ['"jobs.ashbyhq.com"', '"boards.greenhouse.io"', '"job-boards.greenhouse.io"', '"jobs.lever.co"',
                '"myworkdayjobs.com"', '"apply.workable.com"', '"jobs.smartrecruiters.com"', '"ats.rippling.com"',
                '"icims.com/jobs"', '"bamboohr.com/careers"', '"recruitee.com"', '"breezy.hr"', '"jobs.personio"']
    GH_EXT = ["md", "json", "csv", "yml", "yaml", "py", "ts", "js", "txt", "html", "go", "toml", "jsonl", "tsv", "mdx", "rb"]

    async def github_search_step(self) -> int:
        """One code-search page per call. Queries are partitioned by file extension so each stays
        under GitHub's 1000-results-per-query cap; the cursor walks (query, page) and wraps daily."""
        if not self.cfg.discovery.get("github", {}).get("search_enabled", True):
            return 0
        tok = self._github_token()
        if not tok:
            return 0
        queries = [f"{h} extension:{e}" for h in self.GH_HOSTS for e in self.GH_EXT]
        st = self.db.cursor_get("ghsearch", {}) or {}
        qi, page = st.get("qi", 0), st.get("page", 1)
        if qi >= len(queries):
            if time.time() - st.get("sweep_done_at", 0) < 86400:
                return 0
            qi, page = 0, 1
        q = queries[qi]
        hdr = {"Authorization": f"Bearer {tok}", "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
        r = await self.net.get(f"https://api.github.com/search/code?q={quote(q)}&per_page=100&page={page}", headers=hdr,
                               accept_status=(200, 403, 422))
        if r.status == 403:  # secondary rate limit: back off via the host governor
            raise FetchError("github search rate-limited", 429, 120)
        items = r.json().get("items", []) if r.status == 200 else []
        found = 0
        for it in items:
            repo = (it.get("repository") or {}).get("full_name", "")
            key = f"ghf:{repo}/{it.get('path')}"
            if self.db.cursor_get(key) == it.get("sha"):
                continue
            raw = (it.get("html_url") or "").replace("https://github.com/", "https://raw.githubusercontent.com/").replace("/blob/", "/", 1)
            if not raw:
                continue
            try:
                fr = await self.net.get(raw, timeout=60, max_bytes=20_000_000, accept_status=(200, 404))
            except FetchError:
                continue
            if fr.status != 200:
                continue
            boards = find_boards(fr.text)
            n = sum(self.add_candidate(a, sl, f"github-search:{repo}", it.get("path", ""), priority=3) for a, sl in boards)
            found += n
            self.db.cursor_set(key, it.get("sha"))
            if len(boards) >= 25:
                # a real list: track the default-branch copy so updates get picked up weekly
                branch_url = "/".join(raw.split("/")[:5]) + "/HEAD/" + it.get("path", "")
                if not self.db.one("SELECT 1 FROM cursors WHERE key=?", (f"ghlist:dyn:{branch_url}",)):
                    self.db.cursor_set(f"ghlist:dyn:{branch_url}", {"at": time.time(), "boards": len(boards), "repo": repo})
        if len(items) < 100 or page >= 10:
            qi, page = qi + 1, 1
        else:
            page += 1
        st.update({"qi": qi, "page": page, "queries": len(queries), "last_q": q, "found": st.get("found", 0) + found})
        if qi >= len(queries):
            st["sweep_done_at"] = time.time()
        self.db.cursor_set("ghsearch", st)
        return found

    # ------------------------------------------------------------------ names
    async def name_step(self, max_n: int = 10) -> int:
        now = time.time()
        rows = self.db.all("SELECT * FROM name_candidates WHERE status='pending' AND next_try_at<=? ORDER BY priority DESC, first_seen LIMIT ?",
                           (now, max_n))
        n = 0
        for nc in rows:
            guesses = slug_guesses(nc["name"])
            if not guesses:
                self.db.x("UPDATE name_candidates SET status='notfound' WHERE id=?", (nc["id"],))
                continue
            hit = None
            interrupted = False
            for slug in guesses:
                for ats in SLUG_GUESS_ORDER:
                    if self.db.one("SELECT 1 FROM companies WHERE ats=? AND slug=?", (ats, slug)):
                        hit = (ats, slug)
                        break
                    if not (self.guess_budget.take() and self.probe_budget.take()):
                        interrupted = True
                        break
                    try:
                        ok, name = await ADAPTERS[ats].probe(self.net, slug)
                    except HostUnavailable:
                        interrupted = True
                        break
                    except (FetchError, ValueError, KeyError, TypeError):
                        continue
                    if ok:
                        hit = (ats, slug)
                        self.add_company(ats, slug, name or nc["name"], f"name:{nc['source']}")
                        self.db.event("info", "discovered", f"New board {ats}/{slug} ({name or nc['name']}) via name guess ({nc['source']})")
                        break
                if hit or interrupted:
                    break
            if interrupted and not hit:
                break
            self.db.x("UPDATE name_candidates SET status=?, attempts=attempts+1, found=?, next_try_at=? WHERE id=?",
                      ("found" if hit else "notfound", f"{hit[0]}/{hit[1]}" if hit else None, now + 120 * 86400, nc["id"]))
            n += 1
        return n


# ------------------------------------------------------------ feed parsers
CRTSH_BATCH = 200   # (ats, slug) pairs submitted per crt.sh run; long vendor lists resume next time
_WORKDAY_HOST = re.compile(r"^([a-z0-9-]+)\.(wd\d+)\.myworkdayjobs\.com$")


DORK_HEADERS = {"Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
                "Accept-Language": "en-US,en;q=0.9"}
_DORK_BOARD = re.compile(
    r"https?://[^\s\"'<>&]*(?:jobs\.lever\.co|greenhouse\.io|jobs\.ashbyhq\.com|myworkdayjobs\.com|"
    r"workable\.com|breezy\.hr|recruitee\.com|smartrecruiters\.com|icims\.com|bamboohr\.com|"
    r"rippling\.com|applytojob\.com|jobvite\.com)[^\s\"'<>&]*", re.I)


_DORK_HOSTS = ("lever.co", "greenhouse.io", "ashbyhq.com", "myworkdayjobs.com", "workable.com",
               "breezy.hr", "recruitee.com", "smartrecruiters.com", "icims.com", "bamboohr.com",
               "rippling.com", "applytojob.com", "jobvite.com")


def _is_board_url(url: str) -> bool:
    host = domain_of(url) or ""
    return any(host == h or host.endswith("." + h) for h in _DORK_HOSTS)


def _dork_links(html: str) -> list[str]:
    """Board URLs from a Yahoo results page. Results are r.search.yahoo.com redirects whose
    destination sits in the RU= parameter; a few appear unwrapped. Non-ATS links are dropped."""
    out: set[str] = set()
    for m in re.finditer(r'RU=([^&"\'<>/]+)', html):
        url = unquote(m.group(1))
        if _is_board_url(url):
            out.add(url)
    for url in _DORK_BOARD.findall(html):
        url = html_mod.unescape(url)
        if _is_board_url(url):
            out.add(url)
    return sorted(out)


def _workable_companies(payload) -> list[tuple[str | None, str | None, str | None]]:
    """(company name, website, job url) per distinct company on a jobs.workable.com search page."""
    out, seen = [], set()
    jobs = payload.get("jobs") if isinstance(payload, dict) else None
    for job in jobs or []:
        if not isinstance(job, dict):
            continue
        co = job.get("company") or {}
        name, website = co.get("title"), co.get("website")
        k = (name or "").strip().lower() or website or job.get("url")
        if not k or k in seen:
            continue
        seen.add(k)
        out.append((name, website, job.get("url")))
    return out


def _crtsh_names(rows: list, vendor: str) -> list[str]:
    """Distinct lowercase hostnames under `vendor` from crt.sh JSON rows (wildcards dropped)."""
    suffix = "." + vendor
    out: set[str] = set()
    for row in rows:
        if not isinstance(row, dict):
            continue
        for field in ("name_value", "common_name"):
            for nm in str(row.get(field) or "").split("\n"):
                nm = nm.strip().lower()
                if not nm or "*" in nm or "." not in nm or not nm.endswith(suffix):
                    continue
                out.add(nm)
    return sorted(out)


def _crtsh_slug(vendor: str, name: str) -> tuple[str, str] | None:
    """Map a vendor tenant hostname to an (ats, slug) candidate, or None if it isn't one."""
    name = name.strip().lower()
    if "*" in name or not name.endswith("." + vendor):
        return None
    if vendor == "myworkdayjobs.com":
        m = _WORKDAY_HOST.match(name)
        if not m or m.group(1) == "www" or re.fullmatch(r"wd\d+", m.group(1)):
            return None
        return "workday", f"{m.group(1)}|{m.group(2)}|External"
    label = name[: -len(vendor) - 1].removeprefix("www.")
    if "." in label:   # tenants are <slug>.<vendor>; deeper hosts (argocd.s.recruitee.com) are vendor infra
        return None
    if vendor == "breezy.hr":
        ats, slug = "breezy", label
    elif vendor == "recruitee.com":
        ats, slug = "recruitee", label
    elif vendor == "icims.com":
        ats, slug = "icims", label[len("careers-"):] if label.startswith("careers-") else None
    else:
        return None
    slug = normalize_slug(ats, slug) if slug else None
    return (ats, slug) if slug else None
