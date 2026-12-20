"""Adapters for public ATS job-board endpoints. Each adapter:
  fetch(net, company)        -> Board (full or keyword-filtered listing)
  detail(net, company, job)  -> extra fields (description, salary) for matched jobs
  probe(net, slug)           -> (exists, display_name) for discovery validation
All endpoints were verified live; see README for the list."""
from __future__ import annotations

import html as html_mod
import json
import re
import time
import xml.etree.ElementTree as ET
from dataclasses import dataclass, field
from urllib.parse import quote, unquote_plus

from .extract import html_to_text, parse_date, parse_salary_text, parse_workday_posted
from .net import FetchError, HostUnavailable, Net, Resp

REMOTE_RE = re.compile(r"\b(remote|anywhere|work from home|wfh|distributed|telecommute|virtual)\b", re.I)
HYBRID_RE = re.compile(r"\bhybrid\b", re.I)
ONSITE_RE = re.compile(r"\b(on-?site|in[- ]office)\b", re.I)


@dataclass
class RawJob:
    ext_id: str
    title: str
    url: str
    location: str = ""
    remote: bool | None = None
    workplace: str | None = None          # remote | hybrid | onsite | None
    posted_at: float | None = None
    requisition_id: str | None = None
    description: str | None = None        # plain text
    salary: tuple[float, float, str] | None = None
    salary_text: str | None = None
    company_name: str | None = None
    extra: dict = field(default_factory=dict)


@dataclass
class Board:
    status: str                            # ok | not_modified | gone | private
    jobs: list[RawJob] = field(default_factory=list)
    etag: str | None = None
    last_modified: str | None = None
    name: str | None = None
    complete: bool = True                  # False = keyword search, absence != closed


def infer_remote(*texts: str | None) -> tuple[bool | None, str | None]:
    blob = " ".join(t for t in texts if t)
    if not blob:
        return None, None
    if HYBRID_RE.search(blob):
        return False, "hybrid"
    if REMOTE_RE.search(blob):
        return True, "remote"
    if ONSITE_RE.search(blob):
        return False, "onsite"
    return None, None


def _etag(r: Resp) -> tuple[str | None, str | None]:
    return r.headers.get("etag"), r.headers.get("last-modified")


def _check(r: Resp) -> str | None:
    if r.status == 304:
        return "not_modified"
    if r.status in (404, 410):
        return "gone"
    return None


class Adapter:
    name = "base"
    supports_etag = True

    async def fetch(self, net: Net, slug: str, etag=None, last_modified=None) -> Board:
        raise NotImplementedError

    async def detail(self, net: Net, slug: str, job: dict) -> dict:
        return {}

    async def probe(self, net: Net, slug: str) -> tuple[bool, str | None]:
        b = await self.fetch(net, slug)
        return b.status == "ok", b.name


# ---------------------------------------------------------------------------
class Greenhouse(Adapter):
    name = "greenhouse"
    base = "https://boards-api.greenhouse.io/v1/boards/"

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"{self.base}{quote(slug)}/jobs", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        data = r.json()
        jobs = []
        name = None
        for j in data.get("jobs", []):
            loc = (j.get("location") or {}).get("name") or ""
            meta = " ".join(str(m.get("value") or "") for m in (j.get("metadata") or []) if isinstance(m, dict))
            remote, wp = infer_remote(loc, meta)
            name = name or j.get("company_name")
            jobs.append(RawJob(
                ext_id=str(j["id"]), title=j.get("title") or "", url=j.get("absolute_url") or "",
                location=loc, remote=remote, workplace=wp,
                posted_at=parse_date(j.get("first_published")) or parse_date(j.get("updated_at")),
                requisition_id=(j.get("requisition_id") or None), company_name=j.get("company_name"),
            ))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm, name)

    async def detail(self, net, slug, job):
        r = await net.get(f"{self.base}{quote(slug)}/jobs/{job['ext_id']}?pay_transparency=true")
        if r.status != 200:
            return {}
        d = r.json()
        out = {"description": html_to_text(d.get("content"))}
        for pr in d.get("pay_input_ranges") or []:
            lo, hi = pr.get("min_cents"), pr.get("max_cents")
            if lo or hi:
                out["salary"] = ((lo or hi) / 100, (hi or lo) / 100, (pr.get("currency_type") or "USD").upper())
                out["salary_text"] = pr.get("title")
                break
        remote, wp = infer_remote((d.get("location") or {}).get("name"), " ".join(o.get("name", "") for o in d.get("offices") or []))
        if remote is not None:
            out["remote"], out["workplace"] = remote, wp
        return out

    async def probe(self, net, slug):
        r = await net.get(f"{self.base}{quote(slug)}")
        if r.status != 200:
            return False, None
        return True, r.json().get("name")


# ---------------------------------------------------------------------------
class Lever(Adapter):
    name = "lever"
    base = "https://api.lever.co/v0/postings/"

    def _job(self, j) -> RawJob:
        cats = j.get("categories") or {}
        loc = cats.get("location") or ", ".join(cats.get("allLocations") or [])
        wt = (j.get("workplaceType") or "").lower()
        if wt == "remote":
            remote, wp = True, "remote"
        elif wt == "hybrid":
            remote, wp = False, "hybrid"
        elif wt in ("on-site", "onsite"):
            remote, wp = False, "onsite"
        else:
            remote, wp = infer_remote(loc, cats.get("commitment"))
        desc_parts = [j.get("descriptionPlain") or ""]
        for lst in j.get("lists") or []:
            desc_parts.append(lst.get("text", ""))
            desc_parts.append(html_to_text(lst.get("content")))
        desc_parts.append(j.get("additionalPlain") or "")
        sal = None
        sr = j.get("salaryRange") or None
        if sr and (sr.get("min") or sr.get("max")):
            mult = {"per-hour-wage": 2080, "per-month-salary": 12}.get(sr.get("interval"), 1)
            sal = ((sr.get("min") or sr.get("max")) * mult, (sr.get("max") or sr.get("min")) * mult, (sr.get("currency") or "USD").upper())
        return RawJob(
            ext_id=j["id"], title=j.get("text") or "", url=j.get("hostedUrl") or "", location=loc,
            remote=remote, workplace=wp, posted_at=parse_date(j.get("createdAt")),
            description="\n".join(p for p in desc_parts if p)[:30000], salary=sal,
            salary_text=j.get("salaryDescriptionPlain"),
        )

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"{self.base}{quote(slug)}?mode=json", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        data = r.json()
        if not isinstance(data, list):
            raise FetchError("lever: unexpected payload")
        e, lm = _etag(r)
        return Board("ok", [self._job(j) for j in data], e, lm)

    async def probe(self, net, slug):
        r = await net.get(f"{self.base}{quote(slug)}?mode=json&limit=1")
        return r.status == 200 and isinstance(r.json(), list), None


class LeverEU(Lever):
    name = "lever_eu"
    base = "https://api.eu.lever.co/v0/postings/"


# ---------------------------------------------------------------------------
class Ashby(Adapter):
    name = "ashby"
    base = "https://api.ashbyhq.com/posting-api/job-board/"

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"{self.base}{quote(slug)}?includeCompensation=true", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        data = r.json()
        jobs = []
        for j in data.get("jobs", []):
            if j.get("isListed") is False:
                continue
            wt = (j.get("workplaceType") or "").lower()
            loc = j.get("location") or ""
            sec = ", ".join((x.get("location") or "") for x in j.get("secondaryLocations") or [] if isinstance(x, dict))
            if j.get("isRemote") or wt == "remote":
                remote, wp = True, "remote"
            elif wt == "hybrid":
                remote, wp = False, "hybrid"
            elif wt == "onsite":
                remote, wp = False, "onsite"
            else:
                remote, wp = infer_remote(loc)
            sal, stext = None, None
            comp = j.get("compensation") or {}
            stext = comp.get("scrapeableCompensationSalarySummary") or comp.get("compensationTierSummary")
            for tier in comp.get("compensationTiers") or []:
                for c in tier.get("components") or []:
                    if c.get("compensationType") == "Salary" and (c.get("minValue") or c.get("maxValue")):
                        mult = 2080 if "HOUR" in (c.get("interval") or "") else 12 if "MONTH" in (c.get("interval") or "") else 1
                        sal = ((c.get("minValue") or c.get("maxValue")) * mult, (c.get("maxValue") or c.get("minValue")) * mult, (c.get("currencyCode") or "USD").upper())
                        break
                if sal:
                    break
            jobs.append(RawJob(
                ext_id=j["id"], title=j.get("title") or "", url=j.get("jobUrl") or "",
                location=", ".join(x for x in (loc, sec) if x), remote=remote, workplace=wp,
                posted_at=parse_date(j.get("publishedAt")), description=(j.get("descriptionPlain") or "")[:30000],
                salary=sal, salary_text=stext,
            ))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm)


# ---------------------------------------------------------------------------
class Workable(Adapter):
    name = "workable"

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"https://apply.workable.com/api/v1/widget/accounts/{quote(slug)}", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        data = r.json()
        jobs = []
        for j in data.get("jobs", []):
            locs = j.get("locations") or []
            loc = ", ".join(filter(None, [j.get("city"), j.get("state"), j.get("country")])) or \
                "; ".join(", ".join(filter(None, [l.get("city"), l.get("region"), l.get("country")])) for l in locs)
            remote = bool(j.get("telecommuting")) or None
            wp = "remote" if remote else None
            if remote is None:
                remote, wp = infer_remote(loc, j.get("title"))
            jobs.append(RawJob(
                ext_id=j.get("shortcode") or j.get("code") or j.get("url"), title=j.get("title") or "",
                url=j.get("url") or j.get("shortlink") or "", location=loc, remote=remote, workplace=wp,
                posted_at=parse_date(j.get("published_on")) or parse_date(j.get("created_at")),
                company_name=data.get("name"),
            ))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm, data.get("name"))

    async def detail(self, net, slug, job):
        r = await net.get(f"https://apply.workable.com/api/v2/accounts/{quote(slug)}/jobs/{job['ext_id']}")
        if r.status != 200:
            return {}
        d = r.json()
        text = "\n".join(html_to_text(d.get(k)) for k in ("description", "requirements", "benefits") if d.get(k))
        out = {"description": text}
        wp = (d.get("workplace") or "").lower()
        if wp in ("remote", "hybrid", "on_site", "onsite"):
            out["remote"] = wp == "remote"
            out["workplace"] = "onsite" if wp.startswith("on") else wp
        return out


# ---------------------------------------------------------------------------
class SmartRecruiters(Adapter):
    name = "smartrecruiters"
    supports_etag = False
    QUERIES = ["software engineer", "backend engineer", "developer"]

    def _job(self, slug, j) -> RawJob:
        loc = j.get("location") or {}
        if loc.get("remote"):
            remote, wp = True, "remote"
        elif loc.get("hybrid"):
            remote, wp = False, "hybrid"
        else:
            remote, wp = (False, "onsite") if loc.get("city") else (None, None)
        return RawJob(
            ext_id=str(j["id"]), title=j.get("name") or "",
            url=f"https://jobs.smartrecruiters.com/{slug}/{j['id']}", location=loc.get("fullLocation") or "",
            remote=remote, workplace=wp, posted_at=parse_date(j.get("releasedDate")),
            requisition_id=j.get("refNumber"), company_name=(j.get("company") or {}).get("name"),
            extra={"ref": j.get("ref")},
        )

    async def fetch(self, net, slug, etag=None, last_modified=None):
        base = f"https://api.smartrecruiters.com/v1/companies/{quote(slug)}/postings"
        r = await net.get(f"{base}?limit=100")
        if r.status in (404, 410):
            return Board("gone")
        data = r.json()
        total = data.get("totalFound", 0)
        content = list(data.get("content", []))
        name = (content[0].get("company") or {}).get("name") if content else None
        complete = True
        if total > 100:
            # big employer: keyword searches instead of paging thousands of postings
            complete = False
            seen = {c["id"] for c in content}
            for q in self.QUERIES:
                rq = await net.get(f"{base}?limit=100&q={quote(q)}")
                for c in rq.json().get("content", []):
                    if c["id"] not in seen:
                        seen.add(c["id"])
                        content.append(c)
        return Board("ok", [self._job(slug, j) for j in content], name=name, complete=complete)

    async def detail(self, net, slug, job):
        r = await net.get(f"https://api.smartrecruiters.com/v1/companies/{quote(slug)}/postings/{job['ext_id']}")
        if r.status != 200:
            return {}
        d = r.json()
        secs = ((d.get("jobAd") or {}).get("sections") or {})
        text = "\n".join(html_to_text((secs.get(k) or {}).get("text")) for k in ("companyDescription", "jobDescription", "qualifications", "additionalInformation"))
        out = {"description": text}
        if d.get("postingUrl"):
            out["url"] = d["postingUrl"]
        return out

    async def probe(self, net, slug):
        r = await net.get(f"https://api.smartrecruiters.com/v1/companies/{quote(slug)}/postings?limit=1")
        if r.status != 200:
            return False, None
        d = r.json()
        c = d.get("content") or []
        return d.get("totalFound", 0) > 0, ((c[0].get("company") or {}).get("name") if c else None)


# ---------------------------------------------------------------------------
class Recruitee(Adapter):
    name = "recruitee"

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"https://{slug}.recruitee.com/api/offers/", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        jobs = []
        name = None
        for j in r.json().get("offers", []):
            loc = j.get("location") or ", ".join(filter(None, [j.get("city"), j.get("country")]))
            remote = j.get("remote")
            wp = "remote" if remote else ("hybrid" if j.get("hybrid") else ("onsite" if j.get("on_site") else None))
            if remote is None:
                remote, wp = infer_remote(loc)
            name = name or j.get("company_name")
            sal = None
            s_ = j.get("salary") or {}
            if isinstance(s_, dict) and (s_.get("min") or s_.get("max")):
                try:
                    lo, hi = float(s_.get("min") or s_.get("max")), float(s_.get("max") or s_.get("min"))
                    per = (s_.get("period") or "").lower()
                    mult = 2080 if "hour" in per else 12 if "month" in per else 1
                    sal = (lo * mult, hi * mult, (s_.get("currency") or "EUR").upper())
                except (TypeError, ValueError):
                    pass
            jobs.append(RawJob(
                ext_id=str(j.get("id")), title=j.get("title") or "", url=j.get("careers_url") or "",
                location=loc, remote=bool(remote) if remote is not None else None, workplace=wp,
                posted_at=parse_date(j.get("published_at")) or parse_date(j.get("created_at")),
                description=html_to_text((j.get("description") or "") + "\n" + (j.get("requirements") or "")),
                salary=sal, company_name=j.get("company_name"),
            ))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm, name)


# ---------------------------------------------------------------------------
class Breezy(Adapter):
    name = "breezy"

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"https://{slug}.breezy.hr/json", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        data = r.json()
        if not isinstance(data, list):
            raise FetchError("breezy: unexpected payload")
        jobs = []
        name = None
        for j in data:
            loc = j.get("location") or {}
            locname = loc.get("name") or ""
            if loc.get("is_remote"):
                remote, wp = True, "remote"
            else:
                remote, wp = infer_remote(locname)
            name = name or (j.get("company") or {}).get("name")
            sal = parse_salary_text(j.get("salary"), assume_usd=True) if j.get("salary") else None
            jobs.append(RawJob(
                ext_id=j.get("id") or j.get("friendly_id"), title=j.get("name") or "", url=j.get("url") or "",
                location=locname + (f" ({(loc.get('remote_details') or {}).get('label')})" if loc.get("remote_details") else ""),
                remote=remote, workplace=wp, posted_at=parse_date(j.get("published_date")),
                salary=sal, salary_text=j.get("salary") or None, company_name=name,
            ))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm, name)

    async def detail(self, net, slug, job):
        if not job.get("url"):
            return {}
        r = await net.get(job["url"])
        if r.status != 200:
            return {}
        m = re.search(r'<div class="description"[^>]*>(.*?)</div>\s*</div>', r.text, re.S)
        return {"description": html_to_text(m.group(1) if m else r.text)}


# ---------------------------------------------------------------------------
class Personio(Adapter):
    name = "personio"

    def _url(self, slug):
        host, _, tld = slug.partition("|")
        return f"https://{host}.jobs.personio.{tld or 'de'}"

    async def fetch(self, net, slug, etag=None, last_modified=None):
        base = self._url(slug)
        r = await net.get(f"{base}/xml", etag=etag, last_modified=last_modified)
        s = _check(r)
        if s:
            return Board(s)
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError as e:
            raise FetchError(f"personio xml: {e}")
        jobs = []
        name = None
        for p in root.findall("position"):
            g = lambda k: (p.findtext(k) or "").strip()
            offices = [g("office")] + [o.text or "" for o in p.findall("additionalOffices/office")]
            loc = ", ".join(o for o in offices if o)
            remote, wp = infer_remote(loc, g("name"))
            desc = "\n".join(html_to_text(d.findtext("value")) for d in p.findall("jobDescriptions/jobDescription"))
            name = name or g("subcompany")
            jobs.append(RawJob(
                ext_id=g("id"), title=g("name"), url=f"{base}/job/{g('id')}", location=loc, remote=remote,
                workplace=wp, posted_at=parse_date(g("createdAt")), description=desc, company_name=g("subcompany") or None,
                extra={"seniority": g("seniority"), "schedule": g("schedule")},
            ))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm, name)


# ---------------------------------------------------------------------------
class Rippling(Adapter):
    name = "rippling"
    supports_etag = False

    async def fetch(self, net, slug, etag=None, last_modified=None):
        base = f"https://ats.rippling.com/api/v2/board/{quote(slug)}/jobs"
        jobs: list[RawJob] = []
        page, pages = 0, 1
        while page < pages and page < 15:
            r = await net.get(f"{base}?page={page}")
            if r.status in (404, 410):
                return Board("gone")
            d = r.json()
            pages = int(d.get("totalPages") or 1)
            for j in d.get("items", []):
                locs = j.get("locations") or []
                loc = "; ".join(l.get("name") or "" for l in locs)
                wts = {(l.get("workplaceType") or "").upper() for l in locs}
                if "REMOTE" in wts:
                    remote, wp = True, "remote"
                elif "HYBRID" in wts:
                    remote, wp = False, "hybrid"
                elif wts & {"ON_SITE", "ONSITE", "IN_OFFICE"}:
                    remote, wp = False, "onsite"
                else:
                    remote, wp = infer_remote(loc)
                title = j.get("name") or ""
                req = re.search(r"\[(\d+)\]\s*$", title)
                jobs.append(RawJob(
                    ext_id=j["id"], title=title, url=j.get("url") or "", location=loc, remote=remote, workplace=wp,
                    requisition_id=req.group(1) if req else None,
                ))
            page += 1
        return Board("ok", jobs, complete=page >= pages)

    async def detail(self, net, slug, job):
        r = await net.get(f"https://ats.rippling.com/api/v2/board/{quote(slug)}/jobs/{job['ext_id']}")
        if r.status != 200:
            return {}
        d = r.json()
        desc = d.get("description") or {}
        text = html_to_text(" ".join(v for v in desc.values() if isinstance(v, str))) if isinstance(desc, dict) else html_to_text(str(desc))
        out = {"description": text}
        if d.get("createdOn"):
            out["posted_at"] = parse_date(d.get("createdOn"))
        pr = d.get("payRangeDetails") or []
        if isinstance(pr, list) and pr:
            p0 = pr[0]
            lo, hi = p0.get("rangeStart"), p0.get("rangeEnd")
            if lo or hi:
                per = (p0.get("frequency") or "").lower()
                mult = 2080 if "hour" in per else 1
                out["salary"] = ((lo or hi) * mult, (hi or lo) * mult, (p0.get("currency") or "USD").upper())
        return out

    async def probe(self, net, slug):
        r = await net.get(f"https://ats.rippling.com/api/v2/board/{quote(slug)}/jobs?page=0")
        return r.status == 200 and "items" in r.json(), None


# ---------------------------------------------------------------------------
class Workday(Adapter):
    """slug = 'tenant|wdN|site'. Uses the careers site's own JSON search endpoint."""
    name = "workday"
    supports_etag = False
    MAINTENANCE_PAUSE = 900.0
    # Workday search supports OR; two broad queries instead of many narrow ones.
    QUERIES = ['"software engineer" OR "software developer" OR backend',
               'python OR golang OR java OR "api engineer"']

    def __init__(self):
        self._maintenance_until: dict[str, float] = {}

    @staticmethod
    def parts(slug):
        tenant, wd, site = slug.split("|", 2)
        # Workday's certificate is *.wdN.myworkdayjobs.com and TLS won't match a wildcard against a
        # label with "_" in it; the same tenant answers on the hyphenated host name.
        host = f"https://{tenant.replace('_', '-')}.{wd}.myworkdayjobs.com"
        return host, f"{host}/wday/cxs/{tenant}/{site}", site

    def _check_maintenance(self, wd: str) -> None:
        until = self._maintenance_until.get(wd, 0.0)
        if until > time.time():
            raise HostUnavailable(f"workday:{wd} (maintenance)", until)

    def _note_maintenance(self, wd: str, r: Resp) -> None:
        url = (r.url or "").lower()
        ctype = (r.headers.get("content-type") or "").lower()
        if "maintenance-page" in url or ("html" in ctype and "maintenance" in r.text[:4000].lower()):
            until = time.time() + self.MAINTENANCE_PAUSE
            self._maintenance_until[wd] = until
            raise HostUnavailable(f"workday:{wd} (maintenance)", until)

    async def fetch(self, net, slug, etag=None, last_modified=None):
        wd = slug.split("|", 2)[1]
        self._check_maintenance(wd)
        host, api, site = self.parts(slug)
        jobs: dict[str, RawJob] = {}
        now = time.time()
        for q in self.QUERIES:
            try:
                r = await net.post(f"{api}/jobs", {"appliedFacets": {}, "limit": 20, "offset": 0, "searchText": q},
                                   headers={"Content-Type": "application/json", "Accept": "application/json"},
                                   accept_status=(200, 401, 403, 404, 410, 422))
            except FetchError as e:
                if "Name or service not known" in str(e) or "nodename nor servname" in str(e):
                    return Board("gone")  # no such tenant: the host name doesn't exist
                raise
            self._note_maintenance(wd, r)
            if r.status in (404, 410):
                return Board("gone")
            if r.status == 422:
                return Board("gone")  # Workday answers 422 for a site name that doesn't exist on this tenant
            if r.status in (401, 403):
                if (r.headers.get("content-type") or "").startswith("application/json"):
                    # Workday's own answer for a careers site that isn't public: 401 "Unable to verify
                    # credentials for system account" or 403 S22 "permission denied". Not a throttle.
                    return Board("private")
                # an HTML 403 is the tenant's firewall ("Your request has been blocked"): count it as
                # this board's failure; don't spend proxy IPs or pause anything else over it
                raise FetchError(f"HTTP {r.status} blocked by this tenant's firewall", r.status)
            for p in r.json().get("jobPostings", []) or []:
                path = p.get("externalPath")
                if not path or path in jobs:
                    continue
                bullets = p.get("bulletFields") or []
                loc = p.get("locationsText") or ""
                remote, wp = infer_remote(loc, p.get("remoteType"))
                jobs[path] = RawJob(
                    ext_id=path, title=p.get("title") or "", url=f"{host}/{site}{path}", location=loc,
                    remote=remote, workplace=wp, posted_at=parse_workday_posted(p.get("postedOn"), now),
                    requisition_id=bullets[0] if bullets else None, extra={"postedOn": p.get("postedOn")},
                )
        return Board("ok", list(jobs.values()), complete=False)

    async def detail(self, net, slug, job):
        wd = slug.split("|", 2)[1]
        self._check_maintenance(wd)
        host, api, site = self.parts(slug)
        r = await net.get(f"{api}{job['ext_id']}", headers={"Accept": "application/json"})
        self._note_maintenance(wd, r)
        if r.status != 200:
            return {}
        info = r.json().get("jobPostingInfo") or {}
        out = {"description": html_to_text(info.get("jobDescription"))}
        if info.get("startDate"):
            out["posted_at"] = parse_date(info["startDate"])
        rt = (info.get("remoteType") or "").lower()
        locs = " ".join([info.get("location") or ""] + list(info.get("additionalLocations") or []))
        if "remote" in rt:
            out["remote"], out["workplace"] = True, "remote"
        elif "hybrid" in rt:
            out["remote"], out["workplace"] = False, "hybrid"
        else:
            rem, wp = infer_remote(locs)
            if rem is not None:
                out["remote"], out["workplace"] = rem, wp
        out["location"] = locs.strip() or None
        if info.get("jobReqId"):
            out["requisition_id"] = info["jobReqId"]
        if info.get("externalUrl"):
            out["url"] = info["externalUrl"]
        return out

    async def probe(self, net, slug):
        wd = slug.split("|", 2)[1]
        self._check_maintenance(wd)
        host, api, site = self.parts(slug)
        r = await net.post(f"{api}/jobs", {"appliedFacets": {}, "limit": 1, "offset": 0, "searchText": ""},
                           headers={"Content-Type": "application/json", "Accept": "application/json"},
                           accept_status=(200, 400, 404, 410, 422))
        self._note_maintenance(wd, r)
        if r.status != 200:
            return False, None
        try:
            return "jobPostings" in r.json(), None
        except json.JSONDecodeError:
            return False, None


# ---------------------------------------------------------------------------
BAMBOO_LOGIN_NAME = re.compile(r"<title>\s*Login\s*(?:&ndash;|&mdash;|—|–|-)\s*([^<]{2,80})", re.I)
BAMBOO_ALT_NAME = re.compile(r'alt="([^"]{2,80})"', re.I)


def _bamboo_login_name(text: str) -> str | None:
    """Company name from a BambooHR login page (`Login – Acme`), used to queue a website scan."""
    for pat in (BAMBOO_LOGIN_NAME, BAMBOO_ALT_NAME):
        m = pat.search(text or "")
        if m:
            return html_mod.unescape(m.group(1)).strip() or None
    return None


class BambooHR(Adapter):
    name = "bamboohr"
    supports_etag = False

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"https://{slug}.bamboohr.com/careers/list", headers={"Accept": "application/json"},
                          accept_status=(200, 401))   # 401 = login-gated, handled below
        # A login-gated subdomain (private careers site, or a closed account) answers 401 and
        # redirects every careers path to /login.php. There is no public listing behind it.
        if r.status == 401 or "/login.php" in r.url:
            return Board("private", name=_bamboo_login_name(r.text))
        # unknown subdomains redirect to the bamboohr.com marketing site
        if r.status in (404, 410) or f"{slug}.bamboohr.com" not in r.url:
            return Board("gone")
        try:
            data = r.json()
        except ValueError:
            return Board("gone")
        jobs = []
        for j in data.get("result", []) or []:
            al = j.get("atsLocation") or {}
            loc = ", ".join(x for x in (al.get("city"), al.get("state") or al.get("province"), al.get("country")) if x)
            lt = str(j.get("locationType") or "")
            if j.get("isRemote") or lt == "1":
                remote, wp = True, "remote"
            elif lt == "2":
                remote, wp = False, "hybrid"
            elif lt == "0":
                remote, wp = False, "onsite"
            else:
                remote, wp = infer_remote(loc)
            jobs.append(RawJob(
                ext_id=str(j.get("id")), title=j.get("jobOpeningName") or "", url=f"https://{slug}.bamboohr.com/careers/{j.get('id')}",
                location=loc, remote=remote, workplace=wp, extra={"type": j.get("employmentStatusLabel")},
            ))
        return Board("ok", jobs)

    async def detail(self, net, slug, job):
        r = await net.get(f"https://{slug}.bamboohr.com/careers/{job['ext_id']}/detail", headers={"Accept": "application/json"},
                          accept_status=(200, 401, 404, 410))
        if r.status != 200:
            return {}
        try:
            d = r.json()
        except ValueError:
            return {}
        jo = (d.get("result") or {}).get("jobOpening") or {}
        out = {"description": html_to_text(jo.get("description"))}
        if jo.get("datePosted"):
            out["posted_at"] = parse_date(jo["datePosted"])
        comp = jo.get("compensation")
        if comp:
            out["salary_text"] = comp
            sal = parse_salary_text(comp, assume_usd=True)
            if sal:
                out["salary"] = sal
        if jo.get("jobOpeningShareUrl"):
            out["url"] = jo["jobOpeningShareUrl"]
        return out

    async def probe(self, net, slug):
        b = await self.fetch(net, slug)
        return b.status == "ok", None


# ---------------------------------------------------------------------------
class ICIMS(Adapter):
    """slug = careers subdomain, e.g. 'careers-acme'. Listing comes from the public job sitemap
    (title from URL); the job page's JSON-LD gives date, location type, salary and description."""
    name = "icims"
    JOB_URL = re.compile(r"/jobs/(\d+)/([^/<]+)/job")
    LDJSON = re.compile(r'<script[^>]+application/ld\+json[^>]*>(.*?)</script>', re.S | re.I)

    async def fetch(self, net, slug, etag=None, last_modified=None):
        r = await net.get(f"https://{slug}.icims.com/sitemap.xml", etag=etag, last_modified=last_modified,
                          headers={"Accept": "application/xml"}, accept_status=(200, 301, 302, 304, 403, 404, 410))
        if r.status == 403:
            # IP-restricted internal portal ("not on a trusted network") - not a public board
            return Board("gone")
        s = _check(r)
        if s:
            return Board(s)
        if r.status in (301, 302) or f"{slug}.icims.com" not in r.url:
            return Board("gone")
        try:
            root = ET.fromstring(r.content)
        except ET.ParseError:
            return Board("gone")
        ns = "{http://www.sitemaps.org/schemas/sitemap/0.9}"
        jobs = []
        for u in root.iter(f"{ns}url"):
            loc = (u.findtext(f"{ns}loc") or "").strip()
            m = self.JOB_URL.search(loc)
            if not m:
                continue
            title = re.sub(r"\s+", " ", unquote_plus(m.group(2)).replace("-", " ")).strip().title()
            jobs.append(RawJob(ext_id=m.group(1), title=title, url=loc))
        e, lm = _etag(r)
        return Board("ok", jobs, e, lm)

    async def detail(self, net, slug, job):
        r = await net.get(job["url"] + ("&" if "?" in job["url"] else "?") + "in_iframe=1", max_bytes=3_000_000)
        if r.status != 200:
            return {}
        out: dict = {}
        for blob in self.LDJSON.findall(r.text):
            try:
                d = json.loads(blob.strip())
            except ValueError:
                continue
            for item in d if isinstance(d, list) else [d]:
                if not isinstance(item, dict) or item.get("@type") != "JobPosting":
                    continue
                if item.get("title"):
                    out["title"] = html_to_text(item["title"])
                out["description"] = html_to_text(item.get("description"))
                if item.get("datePosted"):
                    out["posted_at"] = parse_date(item["datePosted"])
                locs = item.get("jobLocation") or []
                locs = locs if isinstance(locs, list) else [locs]
                parts = []
                for l in locs:
                    a = (l or {}).get("address") or {}
                    parts.append(", ".join(x for x in (a.get("addressLocality"), a.get("addressRegion"), a.get("addressCountry")) if isinstance(x, str) and x))
                if parts:
                    out["location"] = "; ".join(p for p in parts if p)
                if "TELECOMMUTE" in json.dumps(item.get("jobLocationType") or ""):
                    out["remote"], out["workplace"] = True, "remote"
                else:
                    rem, wp = infer_remote(out.get("location"), out.get("title"))
                    if rem is not None:
                        out["remote"], out["workplace"] = rem, wp
                bs = item.get("baseSalary") or {}
                v = bs.get("value") if isinstance(bs, dict) else None
                if isinstance(v, dict) and (v.get("minValue") or v.get("maxValue")):
                    unit = (v.get("unitText") or "YEAR").upper()
                    mult = 2080 if unit == "HOUR" else 12 if unit == "MONTH" else 1
                    lo, hi = v.get("minValue") or v.get("maxValue"), v.get("maxValue") or v.get("minValue")
                    try:
                        out["salary"] = (float(lo) * mult, float(hi) * mult, (bs.get("currency") or "USD").upper())
                    except (TypeError, ValueError):
                        pass
                return out
        out["description"] = html_to_text(r.text)[:20000]
        return out

    async def probe(self, net, slug):
        b = await self.fetch(net, slug)
        return b.status == "ok", None


ADAPTERS: dict[str, Adapter] = {a.name: a for a in (
    Greenhouse(), Lever(), LeverEU(), Ashby(), Workable(), SmartRecruiters(), Recruitee(), Breezy(),
    Personio(), Rippling(), Workday(), BambooHR(), ICIMS(),
)}

# Cheap-to-probe ATSes for company-name slug guessing, in order of popularity with tech startups.
SLUG_GUESS_ORDER = ["greenhouse", "ashby", "lever", "workable"]
