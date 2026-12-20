"""Turning fetched postings into rows: upsert, close, dedupe/repost detection,
and deciding what happens next (detail fetch -> Sonnet review -> alert)."""
from __future__ import annotations

import json
import re
import time

from .activity import emit, enabled as activity_enabled, job_label, next_step
from .ats import Board, RawJob
from .config import Config
from .db import DB
from .extract import company_key, desc_anchors, desc_shingles, desc_similarity, domain_of, fingerprint, norm_job_url, norm_title
from .matcher import prefilter, rule_score, title_matches

ENG_RE = re.compile(r"engineer|developer|\bsre\b|platform|infrastructure|architect", re.I)


def fresh_candidate(posted_at: float | None, baseline_done: bool, now: float, fresh_hours: float) -> bool:
    if posted_at:
        return now - posted_at <= fresh_hours * 3600
    # No source date: only trust "newly appeared" once we've already seen this board's baseline.
    return baseline_done


def find_dup(db: DB, job_id: int, ckey: str, fp: str, req: str | None, now: float, window_days: float):
    if req and ckey:
        r = db.one("SELECT id, closed_at FROM jobs WHERE company_key=? AND requisition_id=? AND id<>? ORDER BY first_seen LIMIT 1",
                   (ckey, req, job_id))
        if r:
            return r["id"], "repost (same requisition id)" if r["closed_at"] else "duplicate listing (same requisition id)"
    r = db.one(
        "SELECT id, closed_at, source FROM jobs WHERE fingerprint=? AND id<>? AND first_seen>=? ORDER BY first_seen LIMIT 1",
        (fp, job_id, now - window_days * 86400),
    )
    if r:
        src = db.val("SELECT source FROM jobs WHERE id=?", (job_id,))
        if r["closed_at"]:
            return r["id"], "repost (same title closed and reopened)"
        if r["source"] != src:
            return r["id"], f"copy of {r['source']} listing"
        return r["id"], "duplicate listing"
    return None, None


def _job_norm_urls(j) -> set[str]:
    out: set[str] = set()
    try:
        ex = json.loads(j["extra"] or "{}") if j["extra"] else {}
    except (ValueError, TypeError):
        ex = {}
    for u in (j["url"], ex.get("direct_url"), ex.get("direct"), ex.get("apply_url")):
        nu = norm_job_url(u)
        if nu:
            out.add(nu)
    return out


def _can_be_original(cand, j) -> bool:
    """Strict precedence so two copies never mutually suppress each other:
    an already-alerted or applied job always wins; otherwise the earlier first_seen (then lower id) wins."""
    if cand["id"] == j["id"] or cand["dup_of"] is not None:
        return False
    if cand["alert_state"] in ("sent", "pending") or cand["user_status"] == "applied":
        return True
    c_fs, j_fs = (cand["first_seen"] or 0.0), (j["first_seen"] or 0.0)
    return c_fs < j_fs or (c_fs == j_fs and cand["id"] < j["id"])


def _dup_label(cand, j, kind: str) -> str:
    if cand["closed_at"]:
        return f"repost ({kind} closed and reopened)"
    if cand["source"] != j["source"]:
        return f"copy of {cand['source']} listing ({kind})"
    return f"duplicate listing ({kind})"


def find_content_dup(db: DB, j, now: float, window_days: float) -> tuple[int | None, str | None]:
    """Cross-board duplicate check using canonical URLs and 5-word description similarity.
    Conservative thresholds avoid collapsing distinct openings at the same company."""
    my_urls = _job_norm_urls(j)
    my_desc = j["description"] or ""
    my_sh = desc_shingles(my_desc)
    my_anc = desc_anchors(my_desc) if my_sh else []
    my_nt = norm_title(j["title"] or "")
    ckey = j["company_key"] or ""

    # 1) Same company_key (fast indexed lookup via ix_jobs_req)
    if ckey:
        same_co = db.all(
            "SELECT id, source, company_key, title, url, extra, description, first_seen, closed_at, "
            "alert_state, user_status, dup_of FROM jobs "
            "WHERE company_key=? AND id<>? AND dup_of IS NULL AND first_seen>=? "
            "ORDER BY CASE WHEN alert_state IN ('sent','pending') OR user_status='applied' THEN 0 ELSE 1 END, "
            "first_seen, id",
            (ckey, j["id"], now - window_days * 86400),
        )
        for c in same_co:
            if not _can_be_original(c, j):
                continue
            if my_urls and (my_urls & _job_norm_urls(c)):
                return c["id"], _dup_label(c, j, "same URL")
            if my_sh and c["description"]:
                jac, ov = desc_similarity(my_desc, c["description"], a_shingles=my_sh, a_anchors=my_anc)
                if jac >= 0.85:
                    return c["id"], _dup_label(c, j, "same posting")
                if my_nt and my_nt == norm_title(c["title"] or "") and jac >= 0.70 and ov >= 0.90:
                    return c["id"], _dup_label(c, j, "same posting")

    # 2) Cross-company-key (handles Workday slugs / short tenant names vs full company names)
    # Only scans indexed alerted/applied/pending-review jobs in the last <=30 days.
    if not my_urls and not my_sh:
        return None, None
    cross_cutoff = now - min(window_days, 30.0) * 86400
    seen_ids: set[int] = set()
    cross_cands = []
    for sql in (
        "SELECT id, source, company_key, title, url, extra, description, first_seen, closed_at, "
        "alert_state, user_status, dup_of FROM jobs "
        "WHERE alert_state IN ('sent','pending') AND dup_of IS NULL AND first_seen>=?",
        "SELECT id, source, company_key, title, url, extra, description, first_seen, closed_at, "
        "alert_state, user_status, dup_of FROM jobs "
        "WHERE user_status='applied' AND dup_of IS NULL AND first_seen>=?",
        "SELECT id, source, company_key, title, url, extra, description, first_seen, closed_at, "
        "alert_state, user_status, dup_of FROM jobs "
        "WHERE llm_state='pending' AND dup_of IS NULL AND first_seen>=?",
    ):
        for c in db.all(sql, (cross_cutoff,)):
            if c["id"] not in seen_ids:
                seen_ids.add(c["id"])
                cross_cands.append(c)
    cross_cands.sort(key=lambda c: (0 if (c["alert_state"] in ("sent", "pending") or c["user_status"] == "applied") else 1,
                                    c["first_seen"] or 0.0, c["id"]))
    for c in cross_cands:
        if ckey and c["company_key"] == ckey:
            continue  # already checked above
        if not _can_be_original(c, j):
            continue
        if my_urls and (my_urls & _job_norm_urls(c)):
            return c["id"], _dup_label(c, j, "same URL")
        if my_sh and c["description"]:
            jac, ov = desc_similarity(my_desc, c["description"], a_shingles=my_sh, a_anchors=my_anc)
            if jac >= 0.92 and ov >= 0.96:
                return c["id"], _dup_label(c, j, "same posting")
            if my_nt and my_nt == norm_title(c["title"] or "") and jac >= 0.90 and ov >= 0.95:
                return c["id"], _dup_label(c, j, "same posting")
    return None, None


def recheck_dup(db: DB, job_id: int, window_days: float = 120.0, now: float | None = None) -> tuple[int | None, str | None]:
    """Recompute fingerprint after detail-fetch and run cross-board URL/content dedup.
    If a duplicate is found, marks dup_of/dup_reason, suppresses alerting, and inherits direct ATS links."""
    now = now or time.time()
    j = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not j:
        return None, None
    if j["dup_of"]:
        return j["dup_of"], j["dup_reason"]
    ck = j["company_key"] or company_key(j["company_name"])
    fp = fingerprint(ck, j["title"], j["location"], None if j["remote"] is None else bool(j["remote"]))
    if fp != j["fingerprint"]:
        db.x("UPDATE jobs SET fingerprint=? WHERE id=?", (fp, job_id))
    dup, why = find_dup(db, job_id, ck, fp, j["requisition_id"], now, window_days)
    if dup:
        # Ensure we don't point to a row that was itself discovered later without alerting
        orig = db.one("SELECT id, dup_of, alert_state, user_status, first_seen FROM jobs WHERE id=?", (dup,))
        if not orig or not _can_be_original(orig, j):
            dup, why = None, None
    if not dup:
        dup, why = find_content_dup(db, j, now, window_days)
    if not dup:
        return None, None
    db.x(
        "UPDATE jobs SET dup_of=?, dup_reason=?, "
        "llm_state=CASE WHEN llm_state='pending' THEN 'skipped' ELSE llm_state END, "
        "alert_state=CASE WHEN alert_state IN ('none','pending') THEN 'suppressed' ELSE alert_state END, "
        "alert_reason=COALESCE(NULLIF(alert_reason,''), ?) WHERE id=?",
        (dup, why, why, job_id),
    )
    if j["company_id"] is not None and j["url"]:
        db.x(
            "UPDATE jobs SET extra=json_set(COALESCE(extra,'{}'),'$.direct_url',?) "
            "WHERE id=? AND company_id IS NULL AND json_extract(COALESCE(extra,'{}'),'$.direct_url') IS NULL",
            (j["url"], dup),
        )
    emit("job", f"DUPLICATE suppressed: {job_label(j['title'], j['company_name'])} ({j['source']}) -> #{dup} ({why})",
         job=job_id, src=j["source"])
    return dup, why


_learned: dict = {"at": 0.0, "keys": frozenset()}


def learned_posters(db: DB) -> frozenset:
    if time.time() - _learned["at"] > 60:
        _learned["keys"] = frozenset((db.cursor_get("filter:learned_posters", {}) or {}).keys())
        _learned["at"] = time.time()
    return _learned["keys"]


def learn_poster(db: DB, company: str | None) -> None:
    ck = company_key(company)
    if not ck:
        return
    d = db.cursor_get("filter:learned_posters", {}) or {}
    if ck not in d:
        d[ck] = company
        db.cursor_set("filter:learned_posters", d)
        _learned["at"] = 0.0
        db.event("info", "filter", f"Learned job-board poster '{company}' (flagged by AI review); its future posts are dropped")


def job_links(j) -> list[str]:
    links = [j["url"]]
    try:
        extra = json.loads(j["extra"] or "{}")
    except (ValueError, TypeError):
        extra = {}
    links += [extra.get("direct"), extra.get("apply_url"), extra.get("redirect")]
    return [x for x in links if x]


def relay_links(j) -> list[str]:
    """Links that may prove a listing is a relay: everything except the listing's own page.

    A ZipRecruiter/Dice/Glassdoor posting always lives on that board's domain, and all three are
    in [filter].block_domains (to catch *other* boards relaying their links). Keeping the job's
    own URL in the check therefore flagged every posting from those sources as a relay."""
    own = domain_of(j["url"])
    return [link for link in job_links(j) if domain_of(link) != own]



_TITLE_NOISE = {"remote", "hybrid", "onsite", "us", "usa", "united", "states", "full", "time", "contract", "the",
                "and", "of", "for", "in", "at", "to", "a", "an", "m", "f", "w", "d", "x"}


def _title_tokens(t: str) -> set:
    # keep words inside parentheses: "(Senior)" vs "(Associate)" are different openings
    t = (t or "").lower().replace("sr.", "senior ").replace("jr.", "junior ")
    t = re.sub(r"\bsr\b", "senior", re.sub(r"\bsre\b", "site reliability engineer", t))
    return {w for w in re.findall(r"[a-z0-9]+", t) if w not in _TITLE_NOISE and not w.isdigit()}


def find_direct(db: DB, ckey: str, title: str) -> str | None:
    """The same opening on the employer's own ATS board, if we're polling it."""
    if not ckey:
        return None
    want = _title_tokens(title)
    if not want:
        return None
    best, best_sim = None, 0.0
    for r in db.all("SELECT url, title FROM jobs WHERE company_key=? AND company_id IS NOT NULL AND closed_at IS NULL "
                    "ORDER BY first_seen DESC LIMIT 400", (ckey,)):
        have = _title_tokens(r["title"])
        if not have:
            continue
        sim = len(want & have) / len(want | have)
        if want <= have or have <= want:
            sim = max(sim, 0.85)
        if sim > best_sim:
            best, best_sim = r["url"], sim
    return best if best_sim >= 0.75 else None


def resolve_direct(db: DB, job_id: int) -> str | None:
    """Fill extra.direct_url for a relayed (LinkedIn/Indeed/aggregator) job. If the employer's board isn't
    known yet, push discovery/polling so the employer's copy (and its link) shows up quickly."""
    j = db.one("SELECT id, company_key, company_name, title, extra FROM jobs WHERE id=?", (job_id,))
    if not j:
        return None
    extra = json.loads(j["extra"] or "{}")
    if extra.get("direct_url"):
        return extra["direct_url"]
    direct = None
    d = extra.get("direct")          # Indeed gives the employer's URL directly
    if d and "indeed.com" not in d:
        direct = d
    if not direct:
        direct = find_direct(db, j["company_key"], j["title"])
    if direct:
        extra["direct_url"] = direct
        db.x("UPDATE jobs SET extra=? WHERE id=?", (json.dumps(extra), job_id))
        return direct
    now = time.time()
    if j["company_key"] and db.one("SELECT 1 FROM companies WHERE company_key=?", (j["company_key"],)):
        # we poll this employer: poll it now so the copy (with the direct link) arrives before the alert
        db.x("UPDATE companies SET next_poll_at=? WHERE company_key=? AND next_poll_at>?", (now, j["company_key"], now + 60))
    elif j["company_key"] and len(j["company_key"]) >= 3:
        db.x("INSERT OR IGNORE INTO name_candidates(name_key,name,source,priority,first_seen,next_try_at) VALUES(?,?,?,?,?,?)",
             (j["company_key"], j["company_name"], "direct-link", 10, now, now))
        db.x("UPDATE name_candidates SET priority=MAX(priority,10), next_try_at=MIN(next_try_at,?) WHERE name_key=? AND status='pending'",
             (now, j["company_key"]))
    return None


def evaluate(db: DB, cfg: Config, job_id: int, now: float | None = None) -> None:
    """(Re)run stage-1 matching for a job and advance its pipeline state."""
    now = now or time.time()
    j = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not j:
        return
    # employers' own ATS boards are never "job-board posters"; only relayed listings are checked
    relay = j["company_id"] is None
    pf = prefilter(cfg, j["title"], j["location"], None if j["remote"] is None else bool(j["remote"]), j["workplace"],
                   j["description"], j["salary_max"], j["salary_currency"],
                   company=j["company_name"] if relay else None, links=relay_links(j) if relay else (),
                   learned=learned_posters(db) if relay else frozenset())
    sal_usd = None
    if j["salary_max"]:
        from .extract import to_usd
        sal_usd = to_usd(j["salary_max"], j["salary_currency"])
    db.x("UPDATE jobs SET role_match=?, level=?, aws=?, aws_terms=?, match=?, match_reasons=?, score=? WHERE id=?",
         (int(pf.role_match), pf.level, pf.aws, ",".join(pf.aws_terms), int(pf.passes), "; ".join(pf.reasons),
          rule_score(pf.level, pf.aws, sal_usd), job_id))
    if pf.passes and j["user_status"] == "hidden" and any(
            r.startswith(("job-board poster", "links to another job board"))
            for r in (j["match_reasons"] or "").split("; ")):
        # the relay flag has been corrected (e.g. the listing's own board domain is no longer
        # evidence): bring back what it wrongly hid
        db.x("UPDATE jobs SET user_status='new' WHERE id=? AND user_status='hidden'", (job_id,))
    if relay and not pf.passes and any(r.startswith(("job-board poster", "links to another job board")) for r in pf.reasons):
        # job-board relays never belong in any list, even ones alerted before the filter knew them
        db.x("UPDATE jobs SET user_status='hidden' WHERE id=? AND user_status='new'", (job_id,))
    if not pf.passes and (j["llm_state"] == "pending" or j["alert_state"] == "pending"):
        # became ineligible after queueing (e.g. detail fetch revealed a job-board apply link)
        db.x("UPDATE jobs SET llm_state=CASE WHEN llm_state='pending' THEN 'skipped' ELSE llm_state END, "
             "alert_state=CASE WHEN alert_state='pending' THEN 'suppressed' ELSE alert_state END, alert_reason=? WHERE id=?",
             ("; ".join(pf.reasons), job_id))
        db.x("UPDATE notifications SET status='dead', last_error='filtered' WHERE job_id=? AND status='pending'", (job_id,))
        return
    if not pf.passes or j["closed_at"] or j["alert_state"] != "none":
        return
    if not j["fresh"]:
        return  # older posting: kept for the dashboard, not reviewed/alerted (dashboard can request a review)
    if j["dup_of"] or j["dup_reason"]:
        db.x("UPDATE jobs SET alert_state='suppressed', alert_reason=? WHERE id=?", (j["dup_reason"], job_id))
        return
    # relayed listings (no employer board) often carry only a snippet; an employer's own posting is the real thing
    min_desc = int(cfg.match.get("min_description_chars", 800)) if relay else 1
    if j["detail_state"] is None and len(j["description"] or "") < min_desc:
        db.x("UPDATE jobs SET detail_state='pending' WHERE id=?", (job_id,))
        return
    if j["detail_state"] == "pending":
        return
    if relay and cfg.llm_ready and len(j["description"] or "") < min_desc and j["llm_state"] is None:
        # no full posting found anywhere: a review of a snippet is a guess, so keep it for the
        # dashboard (where a review can still be requested by hand) instead of spending one
        if j["llm_error"] != HELD:
            db.x("UPDATE jobs SET llm_error=? WHERE id=?", (HELD, job_id))
        return
    # Re-check cross-board duplicates once description / remote / direct_url are populated
    window = float(cfg.match.get("repost_window_days", 120))
    if recheck_dup(db, job_id, window_days=window, now=now)[0]:
        return
    if cfg.llm_ready:
        if j["llm_state"] is None:
            db.x("UPDATE jobs SET llm_state='pending', llm_next_try_at=? WHERE id=?", (now, job_id))
        return
    # Sonnet disabled: rule-based alert
    rule_alert(db, cfg, job_id, "rule-based (AI review disabled)")


HELD = "not reviewed: no full description found"


def rule_alert(db: DB, cfg: Config, job_id: int, why: str) -> None:
    j = db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
    if not j or j["alert_state"] != "none":
        return
    if cfg.match.get("fallback_require_aws", True) and j["aws"] == 0:
        db.x("UPDATE jobs SET alert_state='suppressed', alert_reason='no AWS mention' WHERE id=?", (job_id,))
        return
    queue_alert(db, job_id, {"mode": "rule", "why": why},
                window_days=float(cfg.match.get("repost_window_days", 120)))


def queue_alert(db: DB, job_id: int, meta: dict, window_days: float = 120.0) -> None:
    if recheck_dup(db, job_id, window_days=window_days)[0]:
        return
    with db.tx():
        cur = db.x("UPDATE jobs SET alert_state='pending' WHERE id=? AND alert_state='none'", (job_id,))
        if cur.rowcount:
            db.x("INSERT INTO notifications(kind,job_id,payload,created_at,next_try_at) VALUES('job',?,?,?,?)",
                 (job_id, json.dumps(meta), time.time(), time.time()))
    if cur.rowcount:
        r = db.one("SELECT title, company_name FROM jobs WHERE id=?", (job_id,))
        emit("alert", f"alert queued for Discord: {job_label(r['title'], r['company_name']) if r else job_id} "
                      f"({meta.get('mode', '?')}{': ' + meta['why'] if meta.get('why') else ''})", "ok", job=job_id)


def queue_hold(db: DB, job_id: int, meta: dict, window_days: float = 120.0) -> bool:
    """Queue a conditional/stretch job for the secondary Discord holds webhook without changing
    alert_state to pending/sent (so it stays in Holds, not Alerted 24h)."""
    if recheck_dup(db, job_id, window_days=window_days)[0]:
        return False
    queued = False
    with db.tx():
        if not db.one("SELECT 1 FROM notifications WHERE kind='hold' AND job_id=?", (job_id,)):
            db.x("INSERT INTO notifications(kind,job_id,payload,created_at,next_try_at) VALUES('hold',?,?,?,?)",
                 (job_id, json.dumps(meta), time.time(), time.time()))
            queued = True
    if queued:
        r = db.one("SELECT title, company_name, llm_verdict FROM jobs WHERE id=?", (job_id,))
        emit("alert", f"hold queued for Discord: {job_label(r['title'], r['company_name']) if r else job_id} "
                      f"({r['llm_verdict'] if r else '?'})", "info", job=job_id)
    return queued


def _salary_cols(rj: RawJob):
    if rj.salary:
        lo, hi, cur = rj.salary
        return lo, hi, cur
    return None, None, None


def upsert_jobs(db: DB, cfg: Config, *, source: str, scope: str, jobs: list[RawJob], company_id: int | None,
                company_name: str | None, ckey: str, baseline_done: bool, complete: bool, now: float | None = None) -> dict:
    """Insert/update jobs for one board (or one aggregator batch). Returns counters."""
    now = now or time.time()
    m = cfg.match
    fresh_h = float(m.get("fresh_hours", 48))
    window = float(m.get("repost_window_days", 120))
    # a snippet (an aggregator card or summary) is not the posting: fetch the full one
    min_desc = int(m.get("min_description_chars", 800))
    stats = {"new": 0, "seen": 0, "closed": 0, "matched": 0}
    new_ids: list[int] = []
    seen_uids = set()
    with db.tx():
        for rj in jobs:
            if not rj.ext_id or not rj.title:
                continue
            uid = f"{source}:{scope}:{rj.ext_id}"
            if uid in seen_uids:
                continue
            seen_uids.add(uid)
            row = db.one("SELECT id, closed_at, title FROM jobs WHERE uid=?", (uid,))
            cname = rj.company_name or company_name
            ck = ckey or company_key(cname)
            lo, hi, cur = _salary_cols(rj)
            if row:
                stats["seen"] += 1
                db.x("UPDATE jobs SET last_seen=?, closed_at=NULL, title=?, location=COALESCE(NULLIF(?,''),location), "
                     "remote=COALESCE(?,remote), workplace=COALESCE(?,workplace), url=COALESCE(NULLIF(?,''),url), "
                     "salary_min=COALESCE(?,salary_min), salary_max=COALESCE(?,salary_max), "
                     "salary_currency=COALESCE(?,salary_currency), salary_text=COALESCE(?,salary_text), "
                     "description=COALESCE(description, ?) WHERE id=?",
                     (now, rj.title, rj.location, None if rj.remote is None else int(rj.remote), rj.workplace, rj.url,
                      lo, hi, cur, rj.salary_text, (rj.description or None) if title_matches(cfg, rj.title) else None, row["id"]))
                continue
            fp = fingerprint(ck, rj.title, rj.location, rj.remote)
            fresh = fresh_candidate(rj.posted_at, baseline_done, now, fresh_h)
            # Descriptions are only ever used for target-role titles (review, AWS signal, dashboard).
            # Unrelated postings keep just what repost detection needs, which keeps the DB small.
            role = title_matches(cfg, rj.title)
            desc = rj.description if role else None
            cur_ = db.x(
                "INSERT INTO jobs(uid,source,company_id,company_name,company_key,ext_id,title,location,remote,workplace,url,"
                "posted_at,first_seen,last_seen,requisition_id,fingerprint,salary_min,salary_max,salary_currency,salary_text,"
                "description,detail_state,fresh) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (uid, source, company_id, cname, ck, rj.ext_id, rj.title, rj.location, None if rj.remote is None else int(rj.remote),
                 rj.workplace, rj.url, rj.posted_at, now, now, rj.requisition_id, fp, lo, hi, cur, rj.salary_text,
                 desc or None, ("done" if desc and (company_id is not None or len(desc) >= min_desc) else None) if role else "n/a", int(fresh)),
            )
            jid = cur_.lastrowid
            if rj.extra:
                db.x("UPDATE jobs SET extra=? WHERE id=?", (json.dumps(rj.extra, default=str), jid))
            dup, why = find_dup(db, jid, ck, fp, rj.requisition_id, now, window)
            if dup:
                db.x("UPDATE jobs SET dup_of=?, dup_reason=? WHERE id=?", (dup, why, jid))
                if company_id is not None and rj.url:
                    # the employer's own copy of a job we first saw on LinkedIn/Indeed: give that job the direct link
                    db.x("UPDATE jobs SET extra=json_set(COALESCE(extra,'{}'),'$.direct_url',?) "
                         "WHERE id=? AND company_id IS NULL AND json_extract(COALESCE(extra,'{}'),'$.direct_url') IS NULL",
                         (rj.url, dup))
            elif rj.extra.get("reposted"):
                db.x("UPDATE jobs SET dup_reason='reposted (per LinkedIn)' WHERE id=?", (jid,))
            new_ids.append(jid)
            stats["new"] += 1
        if complete and company_id is not None:
            cur_ = db.x("UPDATE jobs SET closed_at=? WHERE company_id=? AND source=? AND closed_at IS NULL AND last_seen<?",
                        (now, company_id, source, now))  # everything seen this poll has last_seen == now
            stats["closed"] = cur_.rowcount
        elif company_id is not None:
            cur_ = db.x("UPDATE jobs SET closed_at=? WHERE company_id=? AND closed_at IS NULL AND last_seen<?",
                        (now, company_id, now - 7 * 86400))
            stats["closed"] = cur_.rowcount
    for jid in new_ids:
        evaluate(db, cfg, jid, now)
        if company_id is None and db.val("SELECT match FROM jobs WHERE id=?", (jid,)):
            resolve_direct(db, jid)
    stats["matched"] = sum(1 for jid in new_ids if db.val("SELECT match FROM jobs WHERE id=?", (jid,)))
    if new_ids and activity_enabled():
        _emit_new_jobs(db, source, new_ids, now)
    return stats


def _emit_new_jobs(db: DB, source: str, ids: list[int], now: float) -> None:
    """Activity stream: one line per new target-role posting and what the prefilter decided."""
    for i in range(0, len(ids), 500):
        chunk = ids[i:i + 500]
        rows = db.all(f"SELECT id, title, company_name, location, posted_at, match, match_reasons, fresh, dup_reason, "
                      f"llm_state, alert_state, alert_reason, detail_state, llm_error FROM jobs WHERE role_match=1 AND id IN "
                      f"({','.join('?' * len(chunk))})", chunk)
        for r in rows:
            hrs = (now - r["posted_at"]) / 3600 if r["posted_at"] else None
            age = "post date unknown" if hrs is None else f"posted {hrs:.0f}h ago" if hrs < 48 else f"posted {hrs / 24:.0f}d ago"
            if r["match"] and r["fresh"] and not r["dup_reason"]:
                nxt = "fetching description" if r["detail_state"] == "pending" else next_step(r)
                emit("job", f"NEW MATCH {job_label(r['title'], r['company_name'])} | {r['location'] or '?'} | {age} -> {nxt}",
                     "ok", job=r["id"], src=source)
            else:
                emit("job", f"{job_label(r['title'], r['company_name'])} | {r['location'] or '?'} | {age} -> {next_step(r)}",
                     job=r["id"], src=source)


def apply_board(db: DB, cfg: Config, company, board: Board, now: float | None = None) -> dict:
    now = now or time.time()
    name = board.name or company["name"]
    ckey = company["company_key"] or company_key(name or company["slug"].split("|")[0])
    if name and not company["name"]:
        ckey = company_key(name)
    stats = upsert_jobs(db, cfg, source=company["ats"], scope=company["slug"], jobs=board.jobs, company_id=company["id"],
                        company_name=name or company["slug"].split("|")[0], ckey=ckey,
                        baseline_done=bool(company["baseline_done"]), complete=board.complete, now=now)
    if stats["new"] and ckey:
        # relayed copies (LinkedIn/Indeed/...) of this employer's jobs that still lack a direct link
        for r in db.all("SELECT id FROM jobs WHERE company_key=? AND company_id IS NULL AND match=1 AND closed_at IS NULL "
                        "AND json_extract(COALESCE(extra,'{}'),'$.direct_url') IS NULL LIMIT 50", (ckey,)):
            resolve_direct(db, r["id"])
    open_jobs = db.all("SELECT title, match FROM jobs WHERE company_id=? AND closed_at IS NULL", (company["id"],))
    eng = sum(1 for r in open_jobs if ENG_RE.search(r["title"] or ""))
    matches = sum(1 for r in open_jobs if r["match"])
    last_match = now if matches else company["last_match_at"]
    if last_match and now - last_match < 120 * 86400 or eng >= 5:
        tier = "hot"
    elif open_jobs:
        tier = "warm"
    else:
        tier = "cold"
    db.x("UPDATE companies SET name=COALESCE(name,?), company_key=?, baseline_done=1, job_count=?, eng_count=?, "
         "match_count=?, last_match_at=?, tier=?, last_change_at=CASE WHEN ?>0 OR ?>0 THEN ? ELSE last_change_at END WHERE id=?",
         (name, ckey, len(open_jobs), eng, matches, last_match, tier, stats["new"], stats["closed"], now, company["id"]))
    return stats
