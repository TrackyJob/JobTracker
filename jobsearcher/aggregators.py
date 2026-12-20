"""Remote-job aggregators. They're both a job source (for companies on ATSes we
don't support) and a discovery feed (their apply links and company names lead us
to new ATS boards)."""
from __future__ import annotations

import asyncio
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import quote, urlencode

from .ats import RawJob, infer_remote
from .config import Config
from .extract import find_boards, html_to_text, parse_date, parse_salary_text
from .net import FetchError, HostUnavailable, Net


@dataclass
class AggResult:
    jobs: list[RawJob] = field(default_factory=list)
    harvest: list[str] = field(default_factory=list)      # text blobs to scan for ATS links
    flushed: int = 0     # jobs[:flushed] were already handed over mid-run (see Aggregator.progress)


class Aggregator:
    name = "agg"
    interval = 3600           # seconds between runs (respect each site's guidance)
    # set by the scheduler for the length of a run: a long multi-query run (LinkedIn) calls it with
    # its result so far to hand new jobs over now instead of at the end, and to mark itself alive
    progress = None

    def enabled(self, cfg: Config) -> bool:
        return True

    async def fetch(self, net: Net, cfg: Config) -> AggResult:
        raise NotImplementedError


class Himalayas(Aggregator):
    name = "himalayas"

    async def fetch(self, net, cfg):
        res = AggResult()
        for offset in (0, 100, 200):
            r = await net.get(f"https://himalayas.app/jobs/api?limit=100&offset={offset}")
            if r.status != 200:
                break
            for j in r.json().get("jobs", []):
                restr = j.get("locationRestrictions") or []
                loc = ", ".join(restr) if restr else "Remote (anywhere)"
                sal = None
                if j.get("maxSalary") or j.get("minSalary"):
                    per = (j.get("salaryPeriod") or "year").lower()
                    mult = 2080 if "hour" in per else 12 if "month" in per else 1
                    sal = ((j.get("minSalary") or j.get("maxSalary")) * mult, (j.get("maxSalary") or j.get("minSalary")) * mult,
                           (j.get("currency") or "USD").upper())
                res.jobs.append(RawJob(
                    ext_id=j.get("guid") or j.get("applicationLink"), title=j.get("title") or "",
                    url=j.get("applicationLink") or "", location=loc, remote=True, workplace="remote",
                    posted_at=parse_date(j.get("pubDate")), description=html_to_text(j.get("description")),
                    salary=sal, company_name=j.get("companyName"),
                ))
                res.harvest.append((j.get("applicationLink") or "") + " " + (j.get("description") or ""))
        return res


class Jobicy(Aggregator):
    name = "jobicy"
    TAGS = ["software", "backend", "python", "golang"]

    async def fetch(self, net, cfg):
        res = AggResult()
        for tag in self.TAGS:
            r = await net.get(f"https://jobicy.com/api/v2/remote-jobs?count=50&geo=usa&tag={quote(tag)}")
            if r.status != 200:
                continue
            for j in r.json().get("jobs", []) or []:
                sal = None
                if j.get("salaryMax") or j.get("salaryMin"):
                    per = (j.get("salaryPeriod") or "year").lower()
                    mult = 2080 if "hour" in per else 12 if "month" in per else 1
                    try:
                        sal = (float(j.get("salaryMin") or j.get("salaryMax")) * mult, float(j.get("salaryMax") or j.get("salaryMin")) * mult,
                               (j.get("salaryCurrency") or "USD").upper())
                    except (TypeError, ValueError):
                        sal = None
                res.jobs.append(RawJob(
                    ext_id=str(j.get("id")), title=html_to_text(j.get("jobTitle")), url=j.get("url") or "",
                    location=j.get("jobGeo") or "Remote", remote=True, workplace="remote",
                    posted_at=parse_date(j.get("pubDate")), description=html_to_text(j.get("jobDescription")),
                    salary=sal, company_name=j.get("companyName"),
                ))
                res.harvest.append(j.get("jobDescription") or "")
        return res


class Remotive(Aggregator):
    name = "remotive"
    interval = 6 * 3600       # Remotive asks API users to fetch at most a few times per day

    async def fetch(self, net, cfg):
        res = AggResult()
        r = await net.get("https://remotive.com/api/remote-jobs?category=software-dev")
        if r.status != 200:
            return res
        for j in r.json().get("jobs", []):
            res.jobs.append(RawJob(
                ext_id=str(j.get("id")), title=j.get("title") or "", url=j.get("url") or "",
                location=j.get("candidate_required_location") or "Remote", remote=True, workplace="remote",
                posted_at=parse_date(j.get("publication_date")), description=html_to_text(j.get("description")),
                salary=parse_salary_text(j.get("salary"), assume_usd=True), salary_text=j.get("salary") or None,
                company_name=j.get("company_name"),
            ))
            res.harvest.append(j.get("description") or "")
        return res


class RemoteOK(Aggregator):
    name = "remoteok"
    TAGS = ["dev", "backend", "engineer"]

    async def fetch(self, net, cfg):
        res = AggResult()
        for tag in self.TAGS:
            r = await net.get(f"https://remoteok.com/api?tag={tag}")
            if r.status != 200:
                continue
            for j in r.json():
                if not isinstance(j, dict) or "position" not in j:
                    continue  # first element is the legal notice
                sal = None
                if j.get("salary_max"):
                    sal = (float(j.get("salary_min") or j["salary_max"]), float(j["salary_max"]), "USD")
                res.jobs.append(RawJob(
                    ext_id=str(j.get("id")), title=j.get("position") or "", url=j.get("url") or "",
                    location=j.get("location") or "Remote", remote=True, workplace="remote",
                    posted_at=parse_date(j.get("epoch")) or parse_date(j.get("date")),
                    description=html_to_text(j.get("description")), salary=sal, company_name=j.get("company"),
                ))
                res.harvest.append((j.get("apply_url") or "") + " " + (j.get("description") or ""))
        return res


class WeWorkRemotely(Aggregator):
    name = "weworkremotely"
    FEEDS = ["https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss",
             "https://weworkremotely.com/categories/remote-back-end-programming-jobs.rss"]

    async def fetch(self, net, cfg):
        res = AggResult()
        for feed in self.FEEDS:
            r = await net.get(feed)
            if r.status != 200:
                continue
            try:
                root = ET.fromstring(r.content)
            except ET.ParseError:
                continue
            for it in root.iter("item"):
                raw_title = it.findtext("title") or ""
                company, _, title = raw_title.partition(":")
                if not title:
                    company, title = "", raw_title
                region = it.findtext("region") or ""
                desc = it.findtext("description") or ""
                res.jobs.append(RawJob(
                    ext_id=it.findtext("guid") or it.findtext("link") or raw_title, title=title.strip(),
                    url=it.findtext("link") or "", location=region or "Remote", remote=True, workplace="remote",
                    posted_at=parse_date(it.findtext("pubDate")), description=html_to_text(desc),
                    company_name=company.strip() or None,
                ))
                res.harvest.append(desc)
        return res


class Adzuna(Aggregator):
    name = "adzuna"
    QUERIES = ["software engineer", "backend engineer", "python developer"]

    def enabled(self, cfg):
        return bool(cfg.env.get("ADZUNA_APP_ID") and cfg.env.get("ADZUNA_APP_KEY"))

    async def fetch(self, net, cfg):
        res = AggResult()
        aid, akey = cfg.env["ADZUNA_APP_ID"], cfg.env["ADZUNA_APP_KEY"]
        for q in self.QUERIES:
            url = (f"https://api.adzuna.com/v1/api/jobs/us/search/1?app_id={aid}&app_key={akey}&results_per_page=50"
                   f"&what={quote(q)}&where=remote&max_days_old=2&sort_by=date&content-type=application/json")
            r = await net.get(url)
            if r.status != 200:
                continue
            for j in r.json().get("results", []):
                loc = (j.get("location") or {}).get("display_name") or ""
                remote, wp = infer_remote(j.get("title"), j.get("description"), loc)
                sal = (float(j["salary_min"]), float(j.get("salary_max") or j["salary_min"]), "USD") if j.get("salary_min") and not j.get("salary_is_predicted") == "1" else None
                res.jobs.append(RawJob(
                    ext_id=str(j.get("id")), title=j.get("title") or "", url=j.get("redirect_url") or "", location=loc,
                    remote=remote, workplace=wp, posted_at=parse_date(j.get("created")), description=j.get("description"),
                    salary=sal, company_name=(j.get("company") or {}).get("display_name"),
                ))
        return res


class SmartRecruitersSearch(Aggregator):
    """SmartRecruiters' cross-company search: every customer's careers site in one JSON feed.

    The public search endpoint honours only `keyword` (location/offset/limit are ignored and it
    serves the top ~60-100 results for a keyword, globally ranked), so this rotates the configured
    queries one per run and takes what comes. Useful for the company identifiers it exposes, which
    point at SmartRecruiters boards the discovery feeds may not have seen yet."""
    name = "smartrecruiters_search"
    interval = 1800

    def enabled(self, cfg: Config) -> bool:
        return bool(cfg.discovery.get("boards", {}).get("queries"))

    async def fetch(self, net: Net, cfg: Config) -> AggResult:
        qs = [q for q in cfg.discovery.get("boards", {}).get("queries", []) if q]
        if not qs:
            return AggResult()
        st = self.state
        qi = int(st.get("qi", 0)) % len(qs)
        q = qs[qi]
        url = ("https://jobs.smartrecruiters.com/sr-jobs/search?"
               + urlencode({"keyword": q, "location": "United States"}))
        r = await net.get(url, retries=1, timeout=40)
        if r.status != 200:
            raise FetchError(f"smartrecruiters search HTTP {r.status}", r.status)
        items = r.json().get("content") or []
        st["qi"] = (qi + 1) % len(qs)

        res = AggResult()
        for j in items:
            co = j.get("company") or {}
            loc = j.get("location") or {}
            place = j.get("shortLocation") or ", ".join(x for x in (loc.get("city"), loc.get("region")) if x)
            rem, wp = infer_remote(j.get("name"), place)
            if loc.get("remote"):
                rem, wp = True, "remote"
            elif loc.get("hybrid"):
                rem, wp = False, "hybrid"
            elif loc.get("remote") is False:
                rem = False
            slug = co.get("identifier") or ""
            page = f"https://jobs.smartrecruiters.com/{slug}" if slug else ""
            res.jobs.append(RawJob(
                ext_id=str(j.get("id") or ""), title=j.get("name") or "",
                url=j.get("applyUrl") or (f"{page}/{j.get('id')}" if page else ""),
                location=place, remote=rem, workplace=wp,
                posted_at=parse_date(j.get("releasedDate")), company_name=co.get("name"),
                extra={"employment_type": j.get("typeOfEmployment"), "industry": j.get("industry")},
            ))
            if page:
                res.harvest.append(f"{page} {j.get('applyUrl') or ''}")
        return res


AGG_HOST_KEY: dict[str, str] = {
    "himalayas": "himalayas.app",
    "jobicy": "jobicy.com",
    "remotive": "remotive.com",
    "remoteok": "remoteok.com",
    "weworkremotely": "weworkremotely.com",
    "adzuna": "adzuna.com",
    "smartrecruiters_search": "jobs.smartrecruiters.com",
}


def effective_interval(cfg: Config, agg: "Aggregator", proxied: bool) -> float:
    """Seconds between runs of a feed. Proxied sources use [proxy].rotation_seconds (by name) when set.
    Single source of truth for the scheduler (discovery.aggregators_step) and the dashboard."""
    if proxied:
        rot = cfg.raw.get("proxy", {}).get("rotation_seconds")
        if isinstance(rot, dict) and agg.name in rot:
            return float(rot[agg.name])
        if isinstance(rot, (int, float)):
            return float(rot)
    return float(agg.interval)


AGGREGATORS: list[Aggregator] = [Himalayas(), Jobicy(), Remotive(), RemoteOK(), WeWorkRemotely(), Adzuna(),
                                  SmartRecruitersSearch()]

WHOS_HIRING_NAME = re.compile(r"^\s*([^|<\n]{2,60}?)\s*(?:\(|\||–|—| - )")
