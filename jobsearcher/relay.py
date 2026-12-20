"""Full descriptions for relayed listings (aggregators), whose search results carry only a
snippet or a summary. Tried in order, cheapest first:

  1. the employer's own copy, already in the DB because we poll their board;
  2. the employer's ATS board, reached through the listing's apply link (Greenhouse, Workday, ...).

Returns the same dict shape the ATS adapters' detail() returns (description, salary, remote...)."""
from __future__ import annotations

import json
import logging
import re

from .ats import ADAPTERS
from .extract import find_boards, html_to_text
from .ingest import _title_tokens
from .net import FetchError, HostUnavailable, Net

log = logging.getLogger("relay")


def min_desc(cfg) -> int:
    return int(cfg.match.get("min_description_chars", 800))


def _sim(a: str, b: str) -> float:
    want, have = _title_tokens(a), _title_tokens(b)
    if not want or not have:
        return 0.0
    if want <= have or have <= want:
        return 0.85
    return len(want & have) / len(want | have)


def own_copy(db, j, need: int) -> dict | None:
    """1. The same opening from the employer's board we already poll."""
    if not j["company_key"]:
        return None
    best, best_sim = None, 0.0
    for r in db.all("SELECT title, url, description, salary_min, salary_max, salary_currency, remote, workplace, posted_at "
                    "FROM jobs WHERE company_key=? AND company_id IS NOT NULL AND closed_at IS NULL "
                    "AND length(description)>=? ORDER BY first_seen DESC LIMIT 400", (j["company_key"], need)):
        s = _sim(j["title"], r["title"])
        if s > best_sim:
            best, best_sim = r, s
    if best is None or best_sim < 0.75:
        return None
    out = {"description": best["description"], "via": f"employer's own listing ({best['url']})", "direct_url": best["url"]}
    if best["salary_max"]:
        out["salary"] = (best["salary_min"] or best["salary_max"], best["salary_max"], best["salary_currency"] or "USD")
    if best["remote"] is not None:
        out["remote"], out["workplace"] = bool(best["remote"]), best["workplace"]
    if best["posted_at"]:
        out["posted_at"] = best["posted_at"]
    return out


def apply_links(j) -> list[str]:
    extra = json.loads(j["extra"] or "{}")
    links = [extra.get("direct_url"), extra.get("direct"), extra.get("redirect"), extra.get("apply_url"), j["url"]]
    seen, out = set(), []
    for u in links:
        if u and u not in seen:
            seen.add(u)
            out.append(u)
    return out


_GH_ID = re.compile(r"(?:/jobs/|[?&]gh_jid=)(\d{5,})")
_WD_PATH = re.compile(r"myworkdayjobs\.com/(?:[a-z]{2}-[A-Z]{2}/)?[^/?#]+(/job/[^?#]+)")


async def ats_posting(net: Net, url: str, title: str) -> dict | None:
    """2. Fetch the posting from the employer's ATS that `url` points at."""
    for ats, slug in sorted(find_boards(url)):
        ad = ADAPTERS.get(ats)
        if not ad:
            continue
        # IDs readable straight from the URL: one request, no board listing
        if ats == "greenhouse" and (m := _GH_ID.search(url)):
            d = await ad.detail(net, slug, {"ext_id": m.group(1), "url": url})
            if d.get("description"):
                return {**d, "via": f"{ats}/{slug}", "direct_url": url}
        if ats == "workday":
            m = _WD_PATH.search(url)
            if m:
                d = await ad.detail(net, slug, {"ext_id": m.group(1), "url": url})
                if d.get("description"):
                    return {**d, "via": f"{ats}/{slug}", "direct_url": d.get("url") or url}
            continue  # Workday's listing is a filtered top-20: matching by title there is unreliable
        board = await ad.fetch(net, slug)
        if board.status != "ok" or not board.jobs:
            continue
        match = next((rj for rj in board.jobs if rj.ext_id and len(str(rj.ext_id)) >= 4 and str(rj.ext_id) in url), None)
        if match is None:
            scored = sorted(((_sim(title, rj.title), rj) for rj in board.jobs), key=lambda x: -x[0])
            if scored and scored[0][0] >= 0.75:
                match = scored[0][1]
        if match is None:
            continue
        d = {"description": match.description, "url": match.url}
        if match.salary:
            d["salary"] = match.salary
        if match.remote is not None:
            d["remote"], d["workplace"] = match.remote, match.workplace
        if match.posted_at:
            d["posted_at"] = match.posted_at
        if not d["description"] or len(d["description"]) < 800:
            more = await ad.detail(net, slug, {"ext_id": match.ext_id, "url": match.url})
            d.update({k: v for k, v in more.items() if v})
        if d.get("description"):
            return {**d, "via": f"{ats}/{slug}", "direct_url": match.url or url}
    return None


# ------------------------------------------------------------------ entry point
async def relay_detail(db, net: Net, cfg, j) -> dict:
    """Best full posting for relayed job row j, or {} if neither route has one."""
    need = min_desc(cfg)
    found = own_copy(db, j, need)
    if found:
        return found
    for url in apply_links(j):
        if not find_boards(url):
            continue
        try:
            found = await ats_posting(net, url, j["title"])
        except HostUnavailable:
            raise
        except (FetchError, ValueError, KeyError, TypeError) as e:
            log.info("relay detail %s via %s failed: %s", j["id"], url, e)
            continue
        if found and len(found.get("description") or "") >= need:
            return found
    return {}
