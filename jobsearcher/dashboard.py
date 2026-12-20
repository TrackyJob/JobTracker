"""Local dashboard: a tiny JSON API over the SQLite DB plus a single-page UI.
Runs in its own thread with its own DB connections (WAL allows concurrent reads)."""
from __future__ import annotations

import json
import logging
import math
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .activity import read_since
from .config import Config
from .db import connect
from .extract import find_boards, is_agency_hire, is_hourly_contract
from .tailor import bank_path

log = logging.getLogger("dashboard")
STATIC = Path(__file__).parent / "static"
STATIC_ROOT = STATIC.resolve()

STATIC_MIME = {
    ".html": "text/html; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".js": "application/javascript; charset=utf-8",
    ".svg": "image/svg+xml",
    ".json": "application/json; charset=utf-8",
    ".png": "image/png",
}

# "Effective" values = what the UI shows: the AI review's value when present, else the rule-based one.
EFF_LEVEL = (
    "(CASE json_extract(llm_json,'$.level') WHEN 'staff_plus' THEN 'staff' WHEN 'senior' THEN 'senior' "
    "WHEN 'mid' THEN 'mid' WHEN 'junior' THEN 'junior' ELSE NULLIF(level,'unspecified') END)"
)
AWS_EFF = (
    "(CASE WHEN json_extract(llm_json,'$.aws_centrality') IN ('core','present') THEN 1 "
    "WHEN json_extract(llm_json,'$.aws_centrality') IN ('absent','other_cloud_primary') THEN 0 "
    "WHEN aws=1 THEN 1 WHEN aws=0 THEN 0 END)"
)
REMOTE_EFF = "(remote=1 OR workplace='remote' OR json_extract(llm_json,'$.us_remote_eligible')='yes')"
AGENCY_EFF = "is_agency_hire(description, llm_json)"
# Annual USD salary that's plausible; non-USD and junk values (hourly mis-parses, $166M) sort after real ones.
SAL_EFF = ("(CASE WHEN COALESCE(salary_currency,'USD')='USD' AND salary_max BETWEEN 15000 AND 2000000 "
           "THEN salary_max END)")
SAL_EFF_MIN = ("(CASE WHEN COALESCE(salary_currency,'USD')='USD' AND salary_max BETWEEN 15000 AND 2000000 "
               "THEN COALESCE(salary_min, salary_max) END)")
JOB_COLS = (
    f"{EFF_LEVEL} AS eff_level, {AWS_EFF} AS aws_eff, {AGENCY_EFF} AS is_agency, "
    "id,source,company_id,company_name,title,location,remote,workplace,url,"
    "posted_at,first_seen,last_seen,closed_at,"
    "salary_min,salary_max,salary_currency,salary_text,"
    "level,aws,aws_terms,applicants,extra,"
    "match,match_reasons,score,dup_of,dup_reason,fresh,"
    "llm_state,llm_verdict,llm_score,llm_json,"
    "alert_state,alert_reason,user_status,detail_state"
)

_NUM_RE = re.compile(r"(\d[\d,]*)")


def parse_applicants(text: str | None) -> int | None:
    """Parse LinkedIn/ATS applicant strings into a comparable integer.

    Examples:
      'Be among the first 25 applicants' -> 24  (sorts < 25)
      '25 applicants'                    -> 25
      '71 applicants'                    -> 71
      'Over 200 applicants'              -> 201 (sorts > 200)
    """
    if not text:
        return None
    s = str(text).strip().lower()
    m = _NUM_RE.search(s)
    if not m:
        return None
    n = int(m.group(1).replace(",", ""))
    if "over" in s or "+" in s or "more than" in s:
        return n + 1
    if "first" in s or "under" in s or "less than" in s or "fewer than" in s or "<" in s:
        return max(0, n - 1)
    return n


NOT_HOURLY_CONTRACT = (
    "NOT ((salary_text IS NOT NULL OR salary_max IS NOT NULL OR llm_json IS NOT NULL) "
    "AND is_hourly_contract(salary_max,salary_text,llm_json,extra)=1)"
)


# Whitelisted sort definitions: key -> (canonical_key, default_dir, asc_sql, desc_sql)
_LEVEL_RANK = f"CASE {EFF_LEVEL} WHEN 'junior' THEN 1 WHEN 'mid' THEN 2 WHEN 'senior' THEN 3 WHEN 'staff' THEN 4 ELSE NULL END"
_VERDICT_RANK = (
    "CASE llm_verdict WHEN 'strong' THEN 5 WHEN 'good' THEN 4 "
    "WHEN 'conditional' THEN 3 WHEN 'stretch' THEN 2 WHEN 'reject' THEN 1 ELSE NULL END"
)

JOB_SORTS: dict[str, tuple[str, str, str, str]] = {
    "posted": (
        "posted",
        "desc",
        "posted_at IS NULL ASC, posted_at ASC, first_seen ASC, id DESC",
        "posted_at IS NULL ASC, posted_at DESC, first_seen DESC, id DESC",
    ),
    "new": (
        "posted",
        "desc",
        "posted_at IS NULL ASC, posted_at ASC, first_seen ASC, id DESC",
        "posted_at IS NULL ASC, posted_at DESC, first_seen DESC, id DESC",
    ),
    "fit": (
        "fit",
        "desc",
        "llm_score IS NULL ASC, llm_score ASC, COALESCE(score, -1) ASC, COALESCE(posted_at, first_seen) DESC",
        "llm_score IS NULL ASC, llm_score DESC, COALESCE(score, -1) DESC, COALESCE(posted_at, first_seen) DESC",
    ),
    "score": (
        "fit",
        "desc",
        "llm_score IS NULL ASC, llm_score ASC, COALESCE(score, -1) ASC, COALESCE(posted_at, first_seen) DESC",
        "llm_score IS NULL ASC, llm_score DESC, COALESCE(score, -1) DESC, COALESCE(posted_at, first_seen) DESC",
    ),
    "verdict": (
        "verdict",
        "desc",
        f"({_VERDICT_RANK}) IS NULL ASC, ({_VERDICT_RANK}) ASC, llm_score IS NULL ASC, llm_score ASC, id DESC",
        f"({_VERDICT_RANK}) IS NULL ASC, ({_VERDICT_RANK}) DESC, llm_score IS NULL ASC, llm_score DESC, id DESC",
    ),
    "salary": (
        "salary",
        "desc",
        f"{SAL_EFF} IS NULL ASC, {SAL_EFF} ASC, {SAL_EFF_MIN} ASC, salary_max IS NULL ASC, id DESC",
        f"{SAL_EFF} IS NULL ASC, {SAL_EFF} DESC, {SAL_EFF_MIN} DESC, salary_max IS NULL ASC, id DESC",
    ),
    "company": (
        "company",
        "asc",
        "COALESCE(NULLIF(company_name, ''), '') = '' ASC, LOWER(COALESCE(company_name, '')) ASC, LOWER(COALESCE(title, '')) ASC",
        "COALESCE(NULLIF(company_name, ''), '') = '' ASC, LOWER(COALESCE(company_name, '')) DESC, LOWER(COALESCE(title, '')) ASC",
    ),
    "title": (
        "title",
        "asc",
        "COALESCE(NULLIF(title, ''), '') = '' ASC, LOWER(COALESCE(title, '')) ASC, id DESC",
        "COALESCE(NULLIF(title, ''), '') = '' ASC, LOWER(COALESCE(title, '')) DESC, id DESC",
    ),
    "level": (
        "level",
        "desc",
        f"({_LEVEL_RANK}) IS NULL ASC, ({_LEVEL_RANK}) ASC, COALESCE(posted_at, first_seen) DESC",
        f"({_LEVEL_RANK}) IS NULL ASC, ({_LEVEL_RANK}) DESC, COALESCE(posted_at, first_seen) DESC",
    ),
    "applicants": (
        "applicants",
        "asc",
        "parse_applicants(applicants) IS NULL ASC, parse_applicants(applicants) ASC, COALESCE(posted_at, first_seen) DESC",
        "parse_applicants(applicants) IS NULL ASC, parse_applicants(applicants) DESC, COALESCE(posted_at, first_seen) DESC",
    ),
    "source": (
        "source",
        "asc",
        "LOWER(source) ASC, COALESCE(posted_at, first_seen) DESC",
        "LOWER(source) DESC, COALESCE(posted_at, first_seen) DESC",
    ),
    "first_seen": (
        "first_seen",
        "desc",
        "first_seen IS NULL ASC, first_seen ASC, id DESC",
        "first_seen IS NULL ASC, first_seen DESC, id DESC",
    ),
    "seen": (
        "first_seen",
        "desc",
        "first_seen IS NULL ASC, first_seen ASC, id DESC",
        "first_seen IS NULL ASC, first_seen DESC, id DESC",
    ),
}

_TIER_RANK = "CASE tier WHEN 'hot' THEN 3 WHEN 'warm' THEN 2 WHEN 'cold' THEN 1 ELSE 0 END"
_STATUS_RANK = "CASE status WHEN 'active' THEN 3 WHEN 'erroring' THEN 2 WHEN 'gone' THEN 1 ELSE 0 END"

COMPANY_SORTS: dict[str, tuple[str, str, str, str]] = {
    "name": (
        "name",
        "asc",
        "LOWER(COALESCE(NULLIF(name, ''), slug)) ASC, id ASC",
        "LOWER(COALESCE(NULLIF(name, ''), slug)) DESC, id ASC",
    ),
    "company": (
        "name",
        "asc",
        "LOWER(COALESCE(NULLIF(name, ''), slug)) ASC, id ASC",
        "LOWER(COALESCE(NULLIF(name, ''), slug)) DESC, id ASC",
    ),
    "ats": (
        "ats",
        "asc",
        "LOWER(ats) ASC, LOWER(slug) ASC",
        "LOWER(ats) DESC, LOWER(slug) ASC",
    ),
    "tier": (
        "tier",
        "desc",
        f"({_TIER_RANK}) ASC, match_count DESC, id ASC",
        f"({_TIER_RANK}) DESC, match_count DESC, id ASC",
    ),
    "status": (
        "status",
        "desc",
        f"({_STATUS_RANK}) ASC, consecutive_failures DESC, id ASC",
        f"({_STATUS_RANK}) DESC, consecutive_failures ASC, id ASC",
    ),
    "jobs": (
        "jobs",
        "desc",
        "job_count IS NULL ASC, job_count ASC, eng_count DESC",
        "job_count IS NULL ASC, job_count DESC, eng_count DESC",
    ),
    "job_count": (
        "jobs",
        "desc",
        "job_count IS NULL ASC, job_count ASC, eng_count DESC",
        "job_count IS NULL ASC, job_count DESC, eng_count DESC",
    ),
    "eng": (
        "eng",
        "desc",
        "eng_count IS NULL ASC, eng_count ASC, job_count DESC",
        "eng_count IS NULL ASC, eng_count DESC, job_count DESC",
    ),
    "eng_count": (
        "eng",
        "desc",
        "eng_count IS NULL ASC, eng_count ASC, job_count DESC",
        "eng_count IS NULL ASC, eng_count DESC, job_count DESC",
    ),
    "matches": (
        "matches",
        "desc",
        "match_count ASC, eng_count ASC",
        "match_count DESC, eng_count DESC",
    ),
    "match_count": (
        "matches",
        "desc",
        "match_count ASC, eng_count ASC",
        "match_count DESC, eng_count DESC",
    ),
    "errors": (
        "errors",
        "desc",
        "consecutive_failures ASC, last_polled_at DESC",
        "consecutive_failures DESC, last_polled_at DESC",
    ),
    "failures": (
        "errors",
        "desc",
        "consecutive_failures ASC, last_polled_at DESC",
        "consecutive_failures DESC, last_polled_at DESC",
    ),
    "last_poll": (
        "last_poll",
        "desc",
        "last_ok_at IS NULL ASC, last_ok_at ASC",
        "last_ok_at IS NULL ASC, last_ok_at DESC",
    ),
    "last_ok_at": (
        "last_poll",
        "desc",
        "last_ok_at IS NULL ASC, last_ok_at ASC",
        "last_ok_at IS NULL ASC, last_ok_at DESC",
    ),
    "next": (
        "next",
        "asc",
        "next_poll_at IS NULL ASC, next_poll_at ASC",
        "next_poll_at IS NULL ASC, next_poll_at DESC",
    ),
    "next_poll_at": (
        "next",
        "asc",
        "next_poll_at IS NULL ASC, next_poll_at ASC",
        "next_poll_at IS NULL ASC, next_poll_at DESC",
    ),
    "via": (
        "via",
        "asc",
        "discovered_via IS NULL ASC, LOWER(discovered_via) ASC, discovered_at DESC",
        "discovered_via IS NULL ASC, LOWER(discovered_via) DESC, discovered_at DESC",
    ),
    "discovered_via": (
        "via",
        "asc",
        "discovered_via IS NULL ASC, LOWER(discovered_via) ASC, discovered_at DESC",
        "discovered_via IS NULL ASC, LOWER(discovered_via) DESC, discovered_at DESC",
    ),
    "discovered": (
        "discovered",
        "desc",
        "discovered_at IS NULL ASC, discovered_at ASC",
        "discovered_at IS NULL ASC, discovered_at DESC",
    ),
    "discovered_at": (
        "discovered",
        "desc",
        "discovered_at IS NULL ASC, discovered_at ASC",
        "discovered_at IS NULL ASC, discovered_at DESC",
    ),
}

APPLICANT_BUCKETS: dict[str, str] = {
    "any_known": "applicants IS NOT NULL AND parse_applicants(applicants) IS NOT NULL",
    "lt25": "applicants IS NOT NULL AND parse_applicants(applicants) < 25",
    "under50": "applicants IS NOT NULL AND parse_applicants(applicants) < 50",
    "under100": "applicants IS NOT NULL AND parse_applicants(applicants) < 100",
    "25_99": "applicants IS NOT NULL AND parse_applicants(applicants) BETWEEN 25 AND 99",
    "100_199": "applicants IS NOT NULL AND parse_applicants(applicants) BETWEEN 100 AND 199",
    "200_plus": "applicants IS NOT NULL AND parse_applicants(applicants) >= 200",
}


def _with_tiebreak(table: dict) -> dict:
    out = {}
    for k, (canon, d, a, b) in table.items():
        if not re.search(r"\bid (ASC|DESC)\s*$", a):
            a += ", id ASC"
        if not re.search(r"\bid (ASC|DESC)\s*$", b):
            b += ", id DESC"
        out[k] = (canon, d, a, b)
    return out


JOB_SORTS = _with_tiebreak(JOB_SORTS)
COMPANY_SORTS = _with_tiebreak(COMPANY_SORTS)


def _resolve_sort(table: dict[str, tuple[str, str, str, str]], raw_sort: str | None, raw_dir: str | None, default_key: str) -> tuple[str, str, str]:
    key = (raw_sort or default_key).strip().lower()
    spec = table.get(key) or table[default_key]
    canonical, default_dir, asc_sql, desc_sql = spec
    d = (raw_dir or "").strip().lower()
    if d not in ("asc", "desc"):
        d = default_dir
    return canonical, d, asc_sql if d == "asc" else desc_sql


def _like(term: str) -> str:
    t = term.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{t}%"


def _safe_int(value: str | None, default: int, lo: int, hi: int) -> int:
    try:
        n = int(value) if value is not None else default
    except (TypeError, ValueError):
        return default
    return max(lo, min(hi, n))


def _safe_float(value: str | None) -> float | None:
    if value is None or value == "":
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _parse_json(raw: str | None):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except Exception:  # noqa: BLE001
        return None


def rows(conn, sql, params=()):
    return [dict(r) for r in conn.execute(sql, params).fetchall()]


def one(conn, sql, params=()):
    r = conn.execute(sql, params).fetchone()
    return dict(r) if r else None


def val(conn, sql, params=(), default=0):
    r = conn.execute(sql, params).fetchone()
    return r[0] if r and r[0] is not None else default


class Api:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.local = threading.local()
        self._stats_lock = threading.Lock()
        self._stats_cache: dict[int, tuple[float, dict]] = {}

    def activity(self, q: dict) -> dict:
        """Live tab: activity-stream records after the client's cursor (or the recent tail on first load)."""
        cursor = None
        if q.get("ino") and q.get("pos"):
            try:
                cursor = {"ino": int(q["ino"]), "pos": int(q["pos"])}
            except ValueError:
                raise BadRequest("bad cursor")
        try:
            limit = max(1, min(int(q.get("limit") or 800), 3000))
        except ValueError:
            raise BadRequest("bad limit")
        items, cur = read_since(self.cfg.data_dir / "activity.log", cursor, limit=limit, tail_bytes=400_000)
        return {"items": items, "cursor": cur, "reset": cursor is not None and cursor.get("ino") != cur.get("ino")}

    @property
    def conn(self):
        c = getattr(self.local, "conn", None)
        if c is None:
            c = connect(str(self.cfg.db_path))
            c.create_function("parse_applicants", 1, parse_applicants, deterministic=True)
            c.create_function("is_hourly_contract", 4, is_hourly_contract, deterministic=True)
            c.create_function("is_agency_hire", 2, is_agency_hire, deterministic=True)
            self.local.conn = c
        return c

    # ------------------------------------------------------------------ GETs
    def summary(self, q):
        c, now = self.conn, time.time()
        day = now - 86400
        # one pass over jobs and one over companies instead of ~12 separate scans (polled every 30s)
        a = one(
            c,
            "SELECT "
            f"SUM(CASE WHEN closed_at IS NULL AND alert_state IN ('sent','pending') AND user_status NOT IN ('hidden','applied') AND first_seen>=:day AND {NOT_HOURLY_CONTRACT} THEN 1 ELSE 0 END) alerts, "
            f"SUM(CASE WHEN closed_at IS NULL AND llm_verdict IN ('conditional','stretch') AND user_status NOT IN ('hidden','applied') AND {NOT_HOURLY_CONTRACT} THEN 1 ELSE 0 END) holds, "
            f"SUM(CASE WHEN closed_at IS NULL AND llm_state='done' AND user_status<>'hidden' AND {NOT_HOURLY_CONTRACT} THEN 1 ELSE 0 END) reviewed, "
            f"SUM(CASE WHEN closed_at IS NULL AND match=1 AND user_status NOT IN ('hidden','applied') AND {NOT_HOURLY_CONTRACT} THEN 1 ELSE 0 END) matches, "
            f"SUM(CASE WHEN closed_at IS NULL AND match=1 AND dup_of IS NOT NULL AND user_status<>'hidden' AND {NOT_HOURLY_CONTRACT} THEN 1 ELSE 0 END) reposts, "
            "SUM(CASE WHEN user_status IN ('saved','applied') THEN 1 ELSE 0 END) saved, "
            "SUM(CASE WHEN closed_at IS NULL AND user_status='hidden' THEN 1 ELSE 0 END) hidden, "
            f"SUM(CASE WHEN closed_at IS NULL AND role_match=1 AND user_status<>'hidden' AND {NOT_HOURLY_CONTRACT} THEN 1 ELSE 0 END) all_open, "
            "COUNT(*) total_jobs, "
            "SUM(CASE WHEN closed_at IS NULL THEN 1 ELSE 0 END) open_jobs, "
            "SUM(CASE WHEN first_seen>=:day THEN 1 ELSE 0 END) new_jobs_24h, "
            "SUM(CASE WHEN match=1 AND first_seen>=:day THEN 1 ELSE 0 END) matches_24h, "
            "SUM(CASE WHEN alert_state IN ('sent','pending') AND first_seen>=:day THEN 1 ELSE 0 END) alerts_24h, "
            "SUM(CASE WHEN llm_state='done' AND llm_at>=:day THEN 1 ELSE 0 END) reviewed_24h, "
            "SUM(CASE WHEN llm_state='pending' THEN 1 ELSE 0 END) review_queue, "
            "SUM(CASE WHEN detail_state='pending' THEN 1 ELSE 0 END) detail_queue "
            "FROM jobs",
            {"day": day},
        ) or {}
        co = one(
            c,
            "SELECT SUM(CASE WHEN status<>'gone' THEN 1 ELSE 0 END) companies, "
            "SUM(CASE WHEN discovered_at>=? THEN 1 ELSE 0 END) new_companies_24h, MAX(last_ok_at) last_poll_ok FROM companies",
            (day,),
        ) or {}
        n = lambda k, src=a: int(src.get(k) or 0)  # noqa: E731
        view_keys = ("alerts", "holds", "reviewed", "matches", "reposts", "saved", "hidden", "all_open")
        return {
            "now": now,
            "companies": n("companies", co),
            "companies_by_ats": rows(c, "SELECT ats, COUNT(*) n FROM companies WHERE status<>'gone' GROUP BY ats ORDER BY n DESC"),
            "companies_by_tier": rows(c, "SELECT tier, COUNT(*) n FROM companies WHERE status='active' GROUP BY tier"),
            "new_companies_24h": n("new_companies_24h", co),
            "open_jobs": n("open_jobs"),
            "total_jobs": n("total_jobs"),
            "new_jobs_24h": n("new_jobs_24h"),
            "matches_24h": n("matches_24h"),
            "alerts_24h": n("alerts_24h"),
            "reviewed_24h": n("reviewed_24h"),
            "review_queue": n("review_queue"),
            "detail_queue": n("detail_queue"),
            "candidates_pending": val(c, "SELECT COUNT(*) FROM candidates WHERE status='pending'"),
            "polls_last_hour": val(c, "SELECT SUM(ok+not_modified+errors) FROM poll_stats WHERE hour>=?", (int(now // 3600) - 1,)),
            "errors_last_hour": val(c, "SELECT SUM(errors) FROM poll_stats WHERE hour>=?", (int(now // 3600) - 1,)),
            "last_poll_ok": co.get("last_poll_ok"),
            "heartbeats": rows(c, "SELECT * FROM heartbeats ORDER BY name"),
            "verdicts_7d": rows(c, "SELECT llm_verdict v, COUNT(*) n FROM jobs WHERE llm_at>=? GROUP BY 1", (now - 7 * 86400,)),
            "job_sources": rows(c, "SELECT source, COUNT(*) n FROM jobs WHERE closed_at IS NULL AND role_match=1 "
                                  "AND user_status<>'hidden' GROUP BY source ORDER BY n DESC"),
            "view_counts": {k: n(k) for k in view_keys},
        }

    STATS_TTL = 300  # full-table scans (~2-3s on 1.7M jobs): recompute at most every 5 min per window

    def stats(self, q):
        """Stats page: what the crawler found and what the AI made of it, over a window of days (0 = all)."""
        days = _safe_int(q.get("days"), 30, 0, 3650)
        if days not in (0, 7, 30, 90):
            raise BadRequest("days must be 0, 7, 30 or 90")
        with self._stats_lock:  # one computation at a time; concurrent callers get the cached copy
            hit = self._stats_cache.get(days)
            if hit and time.time() - hit[0] < self.STATS_TTL and q.get("fresh") != "1":
                return hit[1]
            data = self._compute_stats(days)
            self._stats_cache[days] = (time.time(), data)
            return data

    def _compute_stats(self, days: int) -> dict:
        c, now = self.conn, time.time()
        since = now - days * 86400 if days else 0
        good = "llm_verdict IN ('strong','good')"
        # one scan: per source x local day, so the funnel, source table and daily trend share it
        grid = rows(
            c,
            # "alerted" = posted to Discord (kind 'job'); holds channel hold notices (kind 'hold') don't count
            "WITH alerted_jobs AS (SELECT job_id FROM notifications WHERE kind='job' AND status='sent') "
            "SELECT source, date(first_seen,'unixepoch','localtime') d, COUNT(*) found, "
            "SUM(role_match=1) role, SUM(match=1) matched, SUM(llm_state='done') reviewed, "
            f"SUM({good}) good, SUM(llm_verdict='strong') strong, SUM(id IN alerted_jobs) alerted, "
            "SUM(user_status='applied') applied, SUM(user_status='saved') saved, SUM(closed_at IS NULL) open "
            "FROM jobs WHERE first_seen>=? GROUP BY 1,2",
            (since,),
        )
        keys = ("found", "role", "matched", "reviewed", "good", "strong", "alerted", "applied", "saved", "open")
        tot = {k: 0 for k in keys}
        by_src: dict[str, dict] = {}
        by_day: dict[str, dict] = {}
        for r in grid:
            src = by_src.setdefault(r["source"], {"source": r["source"], **{k: 0 for k in keys}})
            day = by_day.setdefault(r["d"], {"d": r["d"], "found": 0, "matched": 0})
            for k in keys:
                v = int(r[k] or 0)
                tot[k] += v
                src[k] += v
            day["found"] += int(r["found"] or 0)
            day["matched"] += int(r["matched"] or 0)
        # reviews and alerts are dated by when they happened, not when the job was first seen
        for r in rows(c, "SELECT date(llm_at,'unixepoch','localtime') d, COUNT(*) n FROM jobs "
                         "WHERE llm_state='done' AND llm_at>=? GROUP BY 1", (since,)):
            by_day.setdefault(r["d"], {"d": r["d"], "found": 0, "matched": 0})["reviewed"] = r["n"]
        for r in rows(c, "SELECT date(sent_at,'unixepoch','localtime') d, COUNT(*) n FROM notifications "
                         "WHERE kind='job' AND status='sent' AND sent_at>=? GROUP BY 1", (since,)):
            by_day.setdefault(r["d"], {"d": r["d"], "found": 0, "matched": 0})["alerted"] = r["n"]
        daily = [{"reviewed": 0, "alerted": 0, **v} for _, v in sorted(by_day.items())]
        first_seen = val(c, "SELECT MIN(first_seen) FROM jobs", default=None)

        verdicts = rows(c, "SELECT llm_verdict v, COUNT(*) n, ROUND(AVG(llm_score),1) avg_score FROM jobs "
                           "WHERE llm_state='done' AND llm_verdict IS NOT NULL AND llm_at>=? GROUP BY 1", (since,))
        scores = rows(c, "SELECT MIN(CAST(llm_score/10 AS INT),9)*10 b, COUNT(*) n FROM jobs "
                         "WHERE llm_state='done' AND llm_score IS NOT NULL AND llm_at>=? GROUP BY 1 ORDER BY 1", (since,))
        top_cos = rows(
            c,
            f"SELECT company_name name, COUNT(*) good, SUM(llm_verdict='strong') strong, "
            f"SUM(user_status='applied') applied, MAX(llm_score) best FROM jobs "
            f"WHERE {good} AND llm_at>=? AND company_name IS NOT NULL GROUP BY lower(company_name) "
            "ORDER BY good DESC, strong DESC, best DESC LIMIT 15",
            (since,),
        )
        models = rows(
            c,
            "SELECT COALESCE(json_extract(llm_json,'$._usage.model'),'unrecorded') model, "
            "COALESCE(json_extract(llm_json,'$._usage.backend'),'api') backend, COUNT(*) n, "
            "SUM(json_extract(llm_json,'$._usage.list_cost_usd')) cost, AVG(json_extract(llm_json,'$._usage.secs')) secs, "
            f"SUM({good}) good FROM jobs WHERE llm_state='done' AND llm_at>=? GROUP BY 1,2 ORDER BY n DESC",
            (since,),
        )
        # speed: posting -> first seen -> Discord alert, for jobs we alerted on
        lat = c.execute(
            "SELECT j.posted_at, j.first_seen, n.sent_at FROM notifications n JOIN jobs j ON j.id=n.job_id "
            "WHERE n.kind='job' AND n.status='sent' AND n.sent_at>=?", (since,)).fetchall()

        def median(xs):
            xs = sorted(x for x in xs if x is not None and x >= 0)
            return xs[len(xs) // 2] if xs else None

        boards = rows(c, "SELECT ats, COUNT(*) n, SUM(status='active') active FROM companies "
                         "WHERE status<>'gone' GROUP BY ats ORDER BY n DESC")
        return {
            "days": days,
            "generated_at": now,
            "tracking_since": first_seen,
            "totals": {
                **tot,
                "all_jobs": val(c, "SELECT COUNT(*) FROM jobs"),
                "open_now": val(c, "SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL"),
                "boards": sum(b["n"] for b in boards),
                "reviews": sum(v["n"] for v in verdicts),
                "alerts_sent": sum(d["alerted"] for d in daily),
                "alerts_by_verdict": {r["v"] or "unreviewed": r["n"] for r in rows(
                    c, "SELECT j.llm_verdict v, COUNT(*) n FROM notifications n JOIN jobs j ON j.id=n.job_id "
                       "WHERE n.kind='job' AND n.status='sent' AND n.sent_at>=? GROUP BY 1", (since,))},
                "applied_all": val(c, "SELECT COUNT(*) FROM jobs WHERE user_status='applied'"),
            },
            "latency": {
                "seen_to_alert_s": median([r[2] - r[1] for r in lat if r[1]]),
                "posted_to_alert_s": median([r[2] - r[0] for r in lat if r[0]]),
                "n": len(lat),
            },
            "daily": daily,
            "sources": sorted(by_src.values(), key=lambda r: -r["found"]),
            "verdicts": verdicts,
            "scores": scores,
            "top_companies": top_cos,
            "models": models,
            "boards": boards,
        }

    def jobs(self, q):
        c = self.conn
        view = (q.get("view") or "alerts").strip().lower()
        where, params = ["1=1"], []
        if view == "alerts":
            where.append("alert_state IN ('sent','pending') AND first_seen>=?")
            params.append(time.time() - 86400)
        elif view == "holds":
            where.append("llm_verdict IN ('conditional','stretch')")
        elif view == "reviewed":
            where.append("llm_state='done'")
        elif view == "matches":
            where.append("match=1")
        elif view == "reposts":
            where.append("match=1 AND dup_of IS NOT NULL")
        elif view == "saved":
            where.append("user_status IN ('saved','applied')")
        elif view == "hidden":
            where.append("user_status='hidden'")
        elif view == "all" or view not in ("alerts", "holds", "reviewed", "matches", "reposts", "saved", "hidden"):
            # every target-role title (incl. ones that failed remote/fresh checks); the raw firehose of
            # unrelated postings is kept only for repost detection and never shown
            where.append("role_match=1")

        # Saved/Applied keep closed postings: that's exactly when you still want to see them
        if q.get("open", "1") == "1" and view != "saved":
            where.append("closed_at IS NULL")
        if q.get("hide_hidden", "1") == "1" and view not in ("saved", "hidden"):
            where.append("user_status<>'hidden'")
        # Active triage queues exclude jobs already marked applied (they live in Saved & Applied)
        if view in ("alerts", "holds", "matches") and q.get("user_status") != "applied":
            where.append("user_status<>'applied'")
        # Hide hourly-rate contract roles by default (toggleable with hide_hourly_contract=0)
        if q.get("hide_hourly_contract", "1") == "1" and view not in ("saved", "hidden"):
            where.append(NOT_HOURLY_CONTRACT)
        if q.get("user_status") in ("new", "saved", "applied", "hidden"):
            where.append("user_status=?")
            params.append(q["user_status"])
        if q.get("q"):
            term = _like(q["q"])
            where.append("(title LIKE ? ESCAPE '\\' OR company_name LIKE ? ESCAPE '\\' OR location LIKE ? ESCAPE '\\' "
                         "OR COALESCE(aws_terms,'') LIKE ? ESCAPE '\\')")
            params += [term, term, term, term]
        if q.get("level") == "unspecified":
            where.append(f"{EFF_LEVEL} IS NULL")
        elif q.get("level"):
            where.append(f"{EFF_LEVEL}=?")
            params.append(q["level"])
        if q.get("verdict"):
            if q["verdict"] == "unreviewed":
                where.append("llm_verdict IS NULL")
            else:
                where.append("llm_verdict=?")
                params.append(q["verdict"])
        if q.get("source"):
            where.append("source=?")
            params.append(q["source"])
        days = _safe_float(q.get("days"))
        if days is not None and days > 0:
            # dated postings by posting date; undated ones only if they appeared after we'd already
            # seen that board (fresh=1), i.e. genuinely new, not first-crawl backlog
            where.append("(posted_at>=? OR (posted_at IS NULL AND fresh=1 AND first_seen>=?))")
            params += [time.time() - days * 86400] * 2
        if q.get("has_salary") == "1":
            where.append("(salary_max IS NOT NULL OR (salary_text IS NOT NULL AND salary_text<>'') "
                         "OR COALESCE(json_extract(llm_json,'$.salary'),'unlisted') NOT IN ('unlisted',''))")
        min_sal = _safe_float(q.get("min_salary"))
        if min_sal is not None and min_sal > 0:
            where.append(f"{SAL_EFF}>=?")
            params.append(min_sal)
        app_bucket = (q.get("applicants") or "").strip().lower()
        if app_bucket in APPLICANT_BUCKETS:
            where.append(APPLICANT_BUCKETS[app_bucket])
        if q.get("aws") == "1":
            where.append(f"{AWS_EFF}=1")
        elif q.get("aws") == "0":
            where.append(f"COALESCE({AWS_EFF},0)=0")
        if q.get("remote") == "1":
            where.append(REMOTE_EFF)
        if q.get("direct_only") == "1":
            where.append(f"{AGENCY_EFF}=0")
        wctx = (q.get("work_context") or "").strip().lower()
        if wctx in ("product_platform", "consultancy", "customer_facing", "gov_contractor", "enterprise_it"):
            where.append("json_extract(llm_json,'$.work_context')=?")
            params.append(wctx)

        sort_key, sort_dir, order_sql = _resolve_sort(JOB_SORTS, q.get("sort"), q.get("dir"), "posted")
        limit = _safe_int(q.get("limit"), 50, 1, 500)
        offset = _safe_int(q.get("offset"), 0, 0, 10_000_000)

        w = " AND ".join(where)
        total = val(c, f"SELECT COUNT(*) FROM jobs WHERE {w}", params)
        items = rows(c, f"SELECT {JOB_COLS} FROM jobs WHERE {w} ORDER BY {order_sql} LIMIT ? OFFSET ?", params + [limit, offset])
        for it in items:
            it["llm"] = _parse_json(it.pop("llm_json", None))
            it["extra"] = _parse_json(it.get("extra"))
            it["applicants_num"] = parse_applicants(it.get("applicants"))
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "sort": sort_key,
            "dir": sort_dir,
            "items": items,
        }

    def job(self, jid):
        c = self.conn
        j = one(c, f"SELECT *, {EFF_LEVEL} AS eff_level, {AWS_EFF} AS aws_eff, {AGENCY_EFF} AS is_agency FROM jobs WHERE id=?", (jid,))
        if not j:
            return None
        j["llm"] = _parse_json(j.pop("llm_json", None))
        j["extra"] = _parse_json(j.get("extra"))
        j["applicants_num"] = parse_applicants(j.get("applicants"))
        if j.get("dup_of"):
            j["dup"] = one(c, "SELECT id,title,company_name,url,first_seen,closed_at,source FROM jobs WHERE id=?", (j["dup_of"],))
        j["company"] = (
            one(c, "SELECT id,ats,slug,name,tier,discovered_via FROM companies WHERE id=?", (j["company_id"],))
            if j.get("company_id")
            else None
        )
        res = one(c, "SELECT job_id,status,pdf_name,pages,data_json,edit_notes,edit_backend,error,attempts,created_at,updated_at FROM resumes WHERE job_id=?", (jid,))
        if res:
            res["data"] = _parse_json(res.pop("data_json", None))
        j["resume"] = res
        j["resume_settings"] = self.resume_settings()
        return j

    def resume_settings(self):
        c = self.conn
        r = self.cfg.resume
        auto_verdicts = [str(v).lower() for v in r.get("auto_verdicts", ["strong"])]
        out = {
            "enabled": bool(r.get("enabled", True)),
            "auto_enabled": bool(auto_verdicts),
            "auto_verdicts": auto_verdicts,
            "attach_to_discord": bool(r.get("attach_to_discord", True)),
            "polish_enabled": (r.get("polish_backend", "agy") or "none").lower() == "agy",
            "polish_model": r.get("polish_model", "gemini-4-neon"),
            "bank_ready": bank_path(self.cfg).exists(),
            "done_count": val(c, "SELECT COUNT(*) FROM resumes WHERE status='done'", (), 0),
            "pending_count": val(c, "SELECT COUNT(*) FROM resumes WHERE status IN ('pending','running')", (), 0),
        }
        ov = _parse_json(val(c, "SELECT value FROM cursors WHERE key='resume:settings'", (), None))
        if isinstance(ov, dict):
            for k in ("enabled", "auto_enabled", "attach_to_discord", "polish_enabled"):
                if k in ov:
                    out[k] = bool(ov[k])
        return out

    def set_resume_settings(self, body):
        c = self.conn
        cur = _parse_json(val(c, "SELECT value FROM cursors WHERE key='resume:settings'", (), None))
        merged = dict(cur) if isinstance(cur, dict) else {}
        for k in ("enabled", "auto_enabled", "attach_to_discord", "polish_enabled"):
            if k in body:
                merged[k] = bool(body[k])
        c.execute(
            "INSERT INTO cursors(key, value, updated_at) VALUES('resume:settings', ?, ?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (json.dumps(merged), time.time()),
        )
        return self.resume_settings()

    def request_resume(self, jid, body):
        s = self.resume_settings()
        if not s["enabled"]:
            raise BadRequest("Resume tailoring is turned off (enable it in System → Resume Tailoring)")
        if not s["bank_ready"]:
            raise BadRequest("resume_bank.json not found in data/")
        j = one(self.conn, "SELECT id, description FROM jobs WHERE id=?", (jid,))
        if not j:
            raise BadRequest("job not found")
        if not (j["description"] or "").strip():
            raise BadRequest("job has no description to tailor against")
        now = time.time()
        force = bool(body.get("force"))
        existing = one(self.conn, "SELECT * FROM resumes WHERE job_id=?", (jid,))
        if existing and not force and existing["status"] in ("pending", "running", "done"):
            existing["data"] = _parse_json(existing.pop("data_json", None))
            return {"ok": True, "resume": existing}
        if existing:
            self.conn.execute(
                "UPDATE resumes SET status='pending', edit_notes=NULL, edit_backend=NULL, error=NULL, updated_at=? WHERE job_id=?",
                (now, jid),
            )
        else:
            self.conn.execute(
                "INSERT INTO resumes(job_id, status, attempts, created_at, updated_at) VALUES(?, 'pending', 0, ?, ?)",
                (jid, now, now),
            )
        res = one(self.conn, "SELECT job_id,status,pdf_name,pages,data_json,edit_notes,edit_backend,error,attempts,created_at,updated_at FROM resumes WHERE job_id=?", (jid,))
        if res:
            res["data"] = _parse_json(res.pop("data_json", None))
        return {"ok": True, "resume": res}

    def edit_resume(self, jid, body):
        s = self.resume_settings()
        if not s["enabled"]:
            raise BadRequest("Resume tailoring is turned off (enable it in Health → Resume Tailoring)")
        if not s["bank_ready"]:
            raise BadRequest("resume_bank.json not found in data/")
        notes = (body.get("notes") or "").strip() if isinstance(body.get("notes"), str) else ""
        if not notes:
            raise BadRequest("Please enter edit notes")
        if len(notes) > 4000:
            raise BadRequest("Edit notes too long (max 4000 chars)")
        backend = (body.get("backend") or "agy").strip().lower()
        if backend not in ("agy", "codex"):
            raise BadRequest("backend must be 'agy' or 'codex'")
        existing = one(self.conn, "SELECT job_id, status, data_json FROM resumes WHERE job_id=?", (jid,))
        if not existing or not existing["data_json"]:
            raise BadRequest("Tailor a resume first before requesting edits")
        if existing["status"] in ("pending", "running"):
            raise BadRequest("A resume update is already in progress for this job")
        now = time.time()
        self.conn.execute(
            "UPDATE resumes SET status='pending', edit_notes=?, edit_backend=?, error=NULL, updated_at=? WHERE job_id=?",
            (notes, backend, now, jid),
        )
        res = one(self.conn, "SELECT job_id,status,pdf_name,pages,data_json,edit_notes,edit_backend,error,attempts,created_at,updated_at FROM resumes WHERE job_id=?", (jid,))
        if res:
            res["data"] = _parse_json(res.pop("data_json", None))
        return {"ok": True, "resume": res}

    def resume_pdf(self, jid):
        res = one(self.conn, "SELECT pdf_path, pdf_name, status FROM resumes WHERE job_id=?", (jid,))
        if not res or res["status"] != "done" or not res["pdf_path"]:
            return None
        root = (self.cfg.data_dir / "resumes").resolve()
        candidate = Path(res["pdf_path"]).resolve()
        if not candidate.is_relative_to(root) or not candidate.is_file():
            return None
        return candidate, (res["pdf_name"] or candidate.name)

    def companies(self, q):
        c = self.conn
        where, params = ["1=1"], []
        if q.get("ats"):
            where.append("ats=?")
            params.append(q["ats"])
        if q.get("tier"):
            where.append("tier=?")
            params.append(q["tier"])
        if q.get("status"):
            where.append("status=?")
            params.append(q["status"])
        if q.get("has_matches") == "1":
            where.append("match_count>0")
        if q.get("failing") == "1":
            where.append("consecutive_failures>0")
        if q.get("q"):
            term = _like(q["q"])
            where.append("(name LIKE ? ESCAPE '\\' OR slug LIKE ? ESCAPE '\\' OR COALESCE(discovered_via,'') LIKE ? ESCAPE '\\')")
            params += [term, term, term]

        sort_key, sort_dir, order_sql = _resolve_sort(COMPANY_SORTS, q.get("sort"), q.get("dir"), "discovered")
        limit = _safe_int(q.get("limit"), 50, 1, 500)
        offset = _safe_int(q.get("offset"), 0, 0, 10_000_000)

        w = " AND ".join(where)
        total = val(c, f"SELECT COUNT(*) FROM companies WHERE {w}", params)
        items = rows(
            c,
            f"SELECT id,ats,slug,name,status,tier,job_count,eng_count,match_count,last_polled_at,last_ok_at,"
            f"next_poll_at,consecutive_failures,last_error,discovered_via,discovered_at "
            f"FROM companies WHERE {w} ORDER BY {order_sql} LIMIT ? OFFSET ?",
            params + [limit, offset],
        )
        return {
            "total": total,
            "limit": limit,
            "offset": offset,
            "sort": sort_key,
            "dir": sort_dir,
            "items": items,
        }

    def discovery(self, q):
        c, now = self.conn, time.time()
        cc = rows(c, "SELECT key, value FROM cursors WHERE key LIKE 'cc:CC-%'")
        cc_total = len(cc)
        cc_done = sum(1 for r in cc if json.loads(r["value"] or "{}").get("done"))
        cc_found = sum(json.loads(r["value"] or "{}").get("found", 0) for r in cc)
        aggs = []
        for r in rows(c, "SELECT key, value, updated_at FROM cursors WHERE key LIKE 'agg:%'"):
            v = json.loads(r["value"] or "{}")
            aggs.append({"name": r["key"][4:], **v})
        counts = {int(r["d"]): r["n"] for r in rows(
            c, "SELECT CAST((? - discovered_at) / 86400 AS INT) d, COUNT(*) n FROM companies "
               "WHERE discovered_at>=? GROUP BY 1", (now, now - 14 * 86400))}
        days = [{"d": d, "n": counts.get(d, 0)} for d in range(13, -1, -1)]
        gh_lists = []
        for r in rows(c, "SELECT key, value FROM cursors WHERE key LIKE 'ghlist:%' AND key NOT LIKE 'ghlist:dyn:%'"):
            v = json.loads(r["value"] or "{}")
            gh_lists.append({"url": r["key"][7:], **{k: v.get(k) for k in ("repo", "kind", "boards", "added", "sites", "names", "at", "error")}})
        gh_dyn = val(c, "SELECT COUNT(*) FROM cursors WHERE key LIKE 'ghlist:dyn:%'")
        gh_search = json.loads((one(c, "SELECT value FROM cursors WHERE key='ghsearch'") or {}).get("value") or "{}")
        return {
            "github": {"lists": gh_lists, "dynamic_lists": gh_dyn, "search": gh_search},
            "candidates": rows(c, "SELECT status, COUNT(*) n FROM candidates GROUP BY status"),
            "candidates_by_source": rows(
                c,
                "SELECT CASE WHEN instr(source,':')>0 THEN substr(source,1,instr(source,':')-1) ELSE source END src, "
                "status, COUNT(*) n FROM candidates GROUP BY 1,2 ORDER BY 3 DESC",
            ),
            "names": rows(c, "SELECT status, COUNT(*) n FROM name_candidates GROUP BY status"),
            "sites": rows(c, "SELECT status, COUNT(*) n FROM sites GROUP BY status"),
            "companies_by_via": rows(
                c,
                "SELECT CASE WHEN instr(discovered_via,':')>0 THEN substr(discovered_via,1,instr(discovered_via,':')-1) "
                "ELSE discovered_via END via, COUNT(*) n FROM companies GROUP BY 1 ORDER BY 2 DESC",
            ),
            "commoncrawl": {"segments": cc_total, "done": cc_done, "boards_found": cc_found},
            "aggregators": aggs,
            "per_day": days,
            "recent": rows(
                c,
                "SELECT id,ats,slug,name,discovered_via,discovered_at,job_count,match_count,tier FROM companies "
                "ORDER BY discovered_at DESC LIMIT 60",
            ),
        }

    def sources(self) -> list[dict]:
        """Status of each job-site crawler (LinkedIn, Indeed, Dice, ... and the remote-job feeds)."""
        from .aggregators import AGG_HOST_KEY, AGGREGATORS, effective_interval
        from .boards import BOARD_SOURCES, query_plan
        from .proxy import ProxyPool
        c, now = self.conn, time.time()
        pool = ProxyPool.from_config(self.cfg)
        queries = self.cfg.discovery.get("boards", {}).get("queries", [])
        out = []
        for src in BOARD_SOURCES + AGGREGATORS:
            name = src.name
            hkey = AGG_HOST_KEY.get(name, name)     # net groups for the remote-job feeds are their hostnames
            st = _parse_json((one(c, "SELECT value FROM cursors WHERE key=?", (f"agg:{name}",)) or {}).get("value")) or {}
            hb = one(c, "SELECT status, at, detail FROM heartbeats WHERE name=?", (f"agg:{name}",)) or {}
            hs = one(c, "SELECT circuit, open_until, requests, errors, throttled, last_error FROM host_state WHERE host=?",
                     (hkey,)) or {}
            try:
                enabled = bool(src.enabled(self.cfg))
            except Exception:  # noqa: BLE001
                enabled = False
            proxied = pool.applies(name) or pool.applies(hkey)
            interval = effective_interval(self.cfg, src, proxied)
            rotating = "qi" in st or name in ("linkedin", "indeed", "glassdoor", "dice")
            always, rot_qs = query_plan(self.cfg, name)
            q_ok = st.get("q_ok") or {}
            stalest = min((q_ok.get(qq, 0) for qq in queries), default=0) if rotating and queries else None
            paused_until = hs.get("open_until") if hs.get("open_until") and hs["open_until"] > now else None
            last_ok = st.get("ok_at") or (st.get("at") if not st.get("fails") else None)
            # st["at"] is a scheduling anchor (backdated after failures so the retry comes sooner);
            # the real time of the last attempt is the newest of the attempt stamp / heartbeat / success
            last_run = max([t for t in (st.get("attempt_at"), hb.get("at"), st.get("ok_at")) if t] or [st.get("at") or 0]) or None
            if last_ok and last_run and not st.get("fails") and hb.get("status") != "error" and abs(last_run - last_ok) < 2:
                last_run = last_ok
            if not enabled:
                status = "disabled"
            elif paused_until:
                status = "paused"
            elif st.get("fails") or hb.get("status") == "error":
                status = "failing"
            elif not st.get("at"):
                status = "waiting"
            # a long run still going (LinkedIn walks several queries for ~20+ min) checks in per query
            elif last_ok and now - max(last_ok, hb.get("at") if hb.get("status") == "running" else 0) \
                    > max(3 * interval, interval + 900):
                status = "stale"
            else:
                status = "ok"
            if not enabled:
                next_run = None
            else:
                next_run = max((st["at"] + interval) if st.get("at") else now, paused_until or 0)
            failing_now = status in ("failing", "paused")
            out.append({
                "name": name, "enabled": enabled, "status": status,
                "route": "proxy" if proxied else "direct",
                "interval": interval, "last_run": last_run, "last_ok": last_ok,
                "next_run": next_run,
                "paused_until": paused_until, "fails": st.get("fails", 0),
                "pause_reason": "circuit open" if paused_until else None,
                # only show an error while the site is actually failing/paused (old errors aren't cleared everywhere)
                "last_error": (st.get("last_error") or (hb.get("detail") if hb.get("status") == "error" else None)
                               or hs.get("last_error")) if failing_now else None,
                "last_jobs": st.get("last_jobs"), "last_new": st.get("last_new"), "last_boards": st.get("last_found"),
                "query": rot_qs[(st.get("qi", 0) - 1) % len(rot_qs)] if rotating and rot_qs and st.get("qi") else None,
                "queries": len(rot_qs) if rotating else None,
                "always": always if rotating else [],
                "cycle_seconds": interval * len(rot_qs) if rotating and rot_qs else interval,
                "stalest_query_at": stalest or None,
                "requests": hs.get("requests"), "throttled": hs.get("throttled"),
            })
        return out

    def health(self, q):
        c, now = self.conn, time.time()
        h0 = int(now // 3600) - 23
        pu = json.loads((one(c, "SELECT value FROM cursors WHERE key='proxy:usage'") or {}).get("value") or "{}")
        return {
            "sources": self.sources(),
            "proxy": pu.get("status"),
            "heartbeats": rows(c, "SELECT * FROM heartbeats ORDER BY name"),
            "hosts": rows(c, "SELECT * FROM host_state WHERE host NOT LIKE 'web:%' OR circuit='open' ORDER BY circuit DESC, errors DESC LIMIT 80"),
            "poll_stats": rows(
                c,
                "SELECT ats, SUM(ok) ok, SUM(not_modified) nm, SUM(errors) errors, SUM(gone) gone, SUM(skipped) skipped, "
                "SUM(new_jobs) new_jobs FROM poll_stats WHERE hour>=? GROUP BY ats ORDER BY ats",
                (h0,),
            ),
            "hourly": rows(
                c,
                "SELECT hour, SUM(ok+not_modified) ok, SUM(errors) errors, SUM(new_jobs) new_jobs FROM poll_stats "
                "WHERE hour>=? GROUP BY hour ORDER BY hour",
                (h0,),
            ),
            "events": rows(c, "SELECT * FROM events ORDER BY id DESC LIMIT 150"),
            "notifications": rows(c, "SELECT status, kind, COUNT(*) n FROM notifications GROUP BY 1,2"),
            "failing_companies": rows(
                c,
                "SELECT id,ats,slug,name,consecutive_failures,last_error,next_poll_at FROM companies "
                "WHERE consecutive_failures>0 ORDER BY consecutive_failures DESC LIMIT 30",
            ),
            "llm": {
                "backend": self.cfg.llm.get("backend", "api"),
                "model": self.cfg.llm.get("model", ""),
                "pending": val(c, "SELECT COUNT(*) FROM jobs WHERE llm_state='pending'"),
                "retrying": val(c, "SELECT COUNT(*) FROM jobs WHERE llm_state='pending' AND llm_attempts>0"),
                "failed_24h": val(c, "SELECT COUNT(*) FROM jobs WHERE llm_state='failed' AND first_seen>=?", (now - 86400,)),
                "done_24h": val(c, "SELECT COUNT(*) FROM jobs WHERE llm_state='done' AND llm_at>=?", (now - 86400,)),
                "last_error": val(c, "SELECT llm_error FROM jobs WHERE llm_error IS NOT NULL ORDER BY id DESC LIMIT 1", (), None),
            },
            "resume": self.resume_settings(),
        }

    # ----------------------------------------------------------------- POSTs
    def set_status(self, jid, body):
        st = body.get("status")
        if st not in ("new", "saved", "applied", "hidden"):
            raise BadRequest("bad status")
        self.conn.execute("UPDATE jobs SET user_status=? WHERE id=?", (st, jid))
        return {"ok": True}

    def request_review(self, jid, body):
        # fetch the full description first if we never did (older jobs skip detail fetches)
        self.conn.execute(
            "UPDATE jobs SET detail_state='pending' WHERE id=? AND description IS NULL AND company_id IS NOT NULL "
            "AND (detail_state IS NULL OR detail_state='failed')",
            (jid,),
        )
        self.conn.execute(
            "UPDATE jobs SET llm_state='pending', llm_attempts=0, llm_next_try_at=?, llm_error=NULL "
            "WHERE id=? AND (llm_state IS NULL OR llm_state IN ('failed','skipped','done'))",
            (time.time(), jid),
        )
        return {"ok": True}

    def add_board(self, body):
        if "url" in body and body["url"] is None:
            raise BadRequest("url must be a string")
        text = body.get("url", "")
        if not isinstance(text, str):
            raise BadRequest("url must be a string")
        found = sorted(find_boards(text))
        now = time.time()
        for ats, slug in found:
            self.conn.execute(
                "INSERT OR IGNORE INTO candidates(ats,slug,source,priority,first_seen,next_try_at) VALUES(?,?,?,?,?,?)",
                (ats, slug, "manual", 100, now, now),
            )
            self.conn.execute("UPDATE candidates SET status='pending', priority=100, next_try_at=? WHERE ats=? AND slug=?", (now, ats, slug))
        return {"found": [f"{a}/{s}" for a, s in found]}


def _safe_static_file(rel_path: str) -> tuple[Path, str] | None:
    if not rel_path or ".." in rel_path or "\\" in rel_path or rel_path.startswith("/"):
        return None
    candidate = (STATIC_ROOT / rel_path).resolve()
    if not candidate.is_relative_to(STATIC_ROOT) or not candidate.is_file():
        return None
    ctype = STATIC_MIME.get(candidate.suffix.lower())
    if not ctype:
        return None
    return candidate, ctype


class BadRequest(ValueError):
    pass


def make_handler(api: Api, allowed_hosts: set[str] | None = None):
    allowed_hosts = allowed_hosts or set()

    class H(BaseHTTPRequestHandler):
        def log_message(self, fmt, *args):  # quiet
            pass

        def _host_ok(self) -> bool:
            # DNS-rebinding guard: the browser must be talking to us by our own name
            return not allowed_hosts or (self.headers.get("Host") or "").lower() in allowed_hosts

        def _post_ok(self) -> bool:
            """Cross-site request guard: other web pages can't change job status, queue paid reviews, etc."""
            origin = self.headers.get("Origin")
            if origin and urlparse(origin).netloc.lower() not in allowed_hosts:
                return False
            if (self.headers.get("Sec-Fetch-Site") or "same-origin") not in ("same-origin", "none"):
                return False
            return True

        def _send(self, code, body, ctype="application/json", extra_headers: dict | None = None):
            data = body if isinstance(body, bytes) else json.dumps(body, default=str).encode()
            try:
                self.send_response(code)
                self.send_header("Content-Type", ctype)
                self.send_header("Content-Length", str(len(data)))
                self.send_header("Cache-Control", "no-store")
                for hk, hv in (extra_headers or {}).items():
                    self.send_header(hk, hv)
                self.end_headers()
                self.wfile.write(data)
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                # the browser gave up on this request (reload, tab closed, navigated away): nothing to do
                self.close_connection = True

        def do_GET(self):
            u = urlparse(self.path)
            q = {k: v[0] for k, v in parse_qs(u.query).items()}
            if not self._host_ok():
                return self._send(403, {"error": "forbidden host"})
            try:
                if u.path in ("/", "/index.html"):
                    return self._send(200, (STATIC / "index.html").read_bytes(), "text/html; charset=utf-8")
                if u.path.startswith("/static/"):
                    found = _safe_static_file(u.path[len("/static/"):])
                    if not found:
                        return self._send(404, {"error": "not found"})
                    path, ctype = found
                    return self._send(200, path.read_bytes(), ctype)
                if u.path == "/api/summary":
                    return self._send(200, api.summary(q))
                if u.path == "/api/jobs":
                    return self._send(200, api.jobs(q))
                if u.path.startswith("/api/job/"):
                    parts = u.path.strip("/").split("/")
                    if len(parts) == 4 and parts[3] == "resume.pdf":
                        if not parts[2].isdigit():
                            return self._send(400, {"error": "invalid job id"})
                        found = api.resume_pdf(int(parts[2]))
                        if not found:
                            return self._send(404, {"error": "resume not found"})
                        path, fname = found
                        safe_fname = re.sub(r'[^A-Za-z0-9._-]+', '-', fname)
                        disp = "attachment" if q.get("download") == "1" else "inline"
                        return self._send(
                            200, path.read_bytes(), "application/pdf",
                            {"Content-Disposition": f'{disp}; filename="{safe_fname}"'},
                        )
                    raw_id = u.path.rsplit("/", 1)[1]
                    try:
                        jid = int(raw_id)
                    except ValueError:
                        return self._send(400, {"error": "invalid job id"})
                    j = api.job(jid)
                    return self._send(200 if j else 404, j or {"error": "not found"})
                if u.path == "/api/resume/settings":
                    return self._send(200, api.resume_settings())
                if u.path == "/api/companies":
                    return self._send(200, api.companies(q))
                if u.path == "/api/discovery":
                    return self._send(200, api.discovery(q))
                if u.path == "/api/stats":
                    return self._send(200, api.stats(q))
                if u.path == "/api/health":
                    return self._send(200, api.health(q))
                if u.path == "/api/activity":
                    return self._send(200, api.activity(q))
                return self._send(404, {"error": "not found"})
            except BadRequest as e:
                return self._send(400, {"error": str(e)})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except Exception as e:  # noqa: BLE001
                log.exception("GET %s", self.path)
                return self._send(500, {"error": str(e)})

        def do_POST(self):
            u = urlparse(self.path)
            if not self._host_ok() or not self._post_ok():
                return self._send(403, {"error": "cross-site request refused"})
            try:
                try:
                    n = int(self.headers.get("Content-Length") or 0)
                except ValueError:
                    return self._send(400, {"error": "bad Content-Length"})
                if n < 0:
                    return self._send(400, {"error": "bad Content-Length"})
                if n > 65536:
                    return self._send(413, {"error": "request too large"})
                try:
                    body = json.loads(self.rfile.read(n) or b"{}") if n else {}
                except ValueError:
                    return self._send(400, {"error": "malformed JSON"})
                if not isinstance(body, dict):
                    return self._send(400, {"error": "JSON object expected"})
                parts = u.path.strip("/").split("/")
                if len(parts) == 5 and parts[:2] == ["api", "job"] and parts[3] == "resume" and parts[4] == "edit":
                    if not parts[2].isdigit():
                        raise BadRequest("invalid job id")
                    return self._send(200, api.edit_resume(int(parts[2]), body))
                if len(parts) == 4 and parts[:2] == ["api", "job"] and parts[3] in ("status", "review", "resume"):
                    if not parts[2].isdigit():
                        raise BadRequest("invalid job id")
                    fn = {"status": api.set_status, "review": api.request_review, "resume": api.request_resume}[parts[3]]
                    return self._send(200, fn(int(parts[2]), body))
                if u.path == "/api/resume/settings":
                    return self._send(200, api.set_resume_settings(body))
                if u.path == "/api/boards":
                    return self._send(200, api.add_board(body))
                return self._send(404, {"error": "not found"})
            except BadRequest as e:
                return self._send(400, {"error": str(e)})
            except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
                self.close_connection = True
            except Exception as e:  # noqa: BLE001
                log.exception("POST %s", self.path)
                return self._send(500, {"error": str(e)})

    return H


def start_dashboard(cfg: Config) -> ThreadingHTTPServer:
    host = cfg.general.get("dashboard_host", "127.0.0.1")
    port = int(cfg.general.get("dashboard_port", 8787))
    allowed = {f"127.0.0.1:{port}", f"localhost:{port}", f"[::1]:{port}", f"{host}:{port}".lower()}
    srv = ThreadingHTTPServer((host, port), make_handler(Api(cfg), allowed))
    srv.daemon_threads = True
    threading.Thread(target=srv.serve_forever, name="dashboard", daemon=True).start()
    log.info("dashboard on http://%s:%s", host, port)
    return srv


# ---------------------------------------------------------------------------
# Separate-process mode. The crawlers are CPU-heavy Python in the same interpreter; with the
# dashboard as a thread there, the GIL could starve it for seconds (page "just spinning" after
# a restart while ~20k overdue polls drained). Its own process keeps the UI responsive.
def _dashboard_process_main(config_path, parent_pid: int) -> None:
    import os
    from .config import load_config
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s dashboard[%(process)d]: %(message)s")
    cfg = load_config(config_path)
    srv = start_dashboard(cfg)
    try:
        while True:
            time.sleep(2)
            if os.getppid() != parent_pid:      # main service died (even kill -9): don't keep the port
                log.info("parent service gone; dashboard exiting")
                break
    except KeyboardInterrupt:
        pass
    finally:
        srv.shutdown()
        srv.server_close()


def spawn_dashboard_process(config_path=None):
    """Start the dashboard in its own process; returns the Process (or None if it failed to start)."""
    import multiprocessing as mp
    import os
    ctx = mp.get_context("spawn")
    proc = ctx.Process(target=_dashboard_process_main, args=(str(config_path) if config_path else None, os.getpid()),
                       name="job-searcher-dashboard", daemon=True)
    proc.start()
    return proc
