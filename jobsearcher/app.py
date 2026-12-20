"""The long-running service: supervised async loops for polling, detail fetches,
Sonnet reviews, notifications, discovery, health checks, digests and backups."""
from __future__ import annotations

import asyncio
import fcntl
import logging
import os
import random
import signal
import time
from datetime import datetime
from pathlib import Path

import json

from .activity import emit, job_label, next_step
from .ats import ADAPTERS
from .boards import dice_detail, linkedin_detail
from .config import Config
from .db import DB
from .discovery import Discovery
from .ingest import apply_board, evaluate, resolve_direct
from .net import HostUnavailable, Net, group_for
from .notify import TZ, Notifier, build_digest, health_alert, queue_message
from .relay import relay_detail
from .review import Reviewer
from .tailor import ResumeTailor

log = logging.getLogger("app")

ATS_URL = {
    "greenhouse": "https://boards-api.greenhouse.io/", "lever": "https://api.lever.co/", "lever_eu": "https://api.eu.lever.co/",
    "ashby": "https://api.ashbyhq.com/", "workable": "https://apply.workable.com/", "smartrecruiters": "https://api.smartrecruiters.com/",
    "rippling": "https://ats.rippling.com/",
}


def company_group(ats: str, slug: str) -> str:
    if ats == "workday":
        t, wd, _ = slug.split("|", 2)
        return f"workday:{t}.{wd}.myworkdayjobs.com"
    if ats in ("recruitee", "breezy", "personio", "bamboohr", "icims"):
        return ats
    return group_for(ATS_URL.get(ats, f"https://{ats}/"))


def _fmt_result(res) -> str:
    """One-line summary of a discovery step's return value (an int count or a dict of counts)."""
    if isinstance(res, dict):
        parts = []
        for k, v in res.items():
            parts.append(f"{k}=" + (", ".join(f"{kk} {vv}" for kk, vv in v.items()) if isinstance(v, dict) else str(v)))
        return "; ".join(parts)[:500]
    return f"{res} processed/found" if isinstance(res, int) else str(res)[:500]


def _has_finds(res) -> bool:
    if isinstance(res, dict):
        return any((v.get("new") or v.get("boards")) if isinstance(v, dict) else bool(v) for v in res.values())
    return bool(res)


class App:
    def __init__(self, cfg: Config):
        self.cfg = cfg
        self.db = DB(cfg.db_path)
        self.net = Net(cfg, self.db)
        self.reviewer = Reviewer(cfg, self.db)
        self.tailor = ResumeTailor(cfg, self.db)
        self.notifier = Notifier(cfg, self.db, self.net)
        self.disc = Discovery(cfg, self.db, self.net)
        self.inflight: set[int] = set()
        self.inflight_by_group: dict[str, int] = {}
        self.detail_fail: dict[int, int] = {}
        self.poll_sem = asyncio.Semaphore(int(cfg.limits.get("poll_total_concurrency", 24)))
        self.stopping = asyncio.Event()
        self.tasks: list[asyncio.Task] = []

    # ------------------------------------------------------------ supervision
    async def supervise(self, name: str, fn, interval: float) -> None:
        """Run fn forever. Exceptions are logged and retried with backoff; one broken
        loop never takes down the others."""
        fails = 0
        while not self.stopping.is_set():
            try:
                res = await fn()
                if name.startswith("disc:") and name not in ("disc:aggregators", "disc:linkedin") and res:
                    emit("discover", f"{name[5:]}: {_fmt_result(res)}", "ok" if _has_finds(res) else "info", step=name[5:])
                if fails:
                    self.db.event("info", "recovered", f"{name} recovered after {fails} failure(s)")
                fails = 0
                self.db.heartbeat(name, "ok")
                delay = interval
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                fails += 1
                delay = min(interval * 2 ** fails, 900)
                log.exception("%s failed (%s in a row)", name, fails)
                emit("loop", f"{name} failed ({fails} in a row), retrying in {int(delay)}s: {type(e).__name__}: {e}"[:600], "error", loop=name)
                self.db.heartbeat(name, "error", f"{type(e).__name__}: {e}")
                if fails in (1, 5, 20):
                    self.db.event("error", name, f"{type(e).__name__}: {e} (failure #{fails}, retrying in {int(delay)}s)")
            try:
                await asyncio.wait_for(self.stopping.wait(), timeout=delay)
            except asyncio.TimeoutError:
                pass

    # ---------------------------------------------------------------- polling
    def _interval(self, tier: str, ats: str) -> float:
        base = self.cfg.tier_interval(tier, ats)
        j = float(self.cfg.tiers.get("jitter", 0.15))
        return base * random.uniform(1 - j, 1 + j)

    async def poll_dispatch(self) -> None:
        now = time.time()
        cap = int(self.cfg.limits.get("poll_total_concurrency", 24)) - len(self.inflight)
        if cap <= 0:
            return
        rows = self.db.all("SELECT * FROM companies WHERE next_poll_at<=? ORDER BY next_poll_at LIMIT 400", (now,))
        started = 0
        deferred = []
        for c in rows:
            if started >= cap:
                break
            if c["id"] in self.inflight:
                continue
            g = company_group(c["ats"], c["slug"])
            until = self.net.is_open(g)
            if until:
                deferred.append((until + random.uniform(5, 120), c["id"]))
                continue
            gcap = max(2, self.net.gov(g).concurrency * 2)
            if self.inflight_by_group.get(g, 0) >= gcap:
                continue
            self.inflight.add(c["id"])
            self.inflight_by_group[g] = self.inflight_by_group.get(g, 0) + 1
            t = asyncio.create_task(self.poll_company(c, g))
            t.add_done_callback(lambda _t, cid=c["id"], grp=g: self._done(cid, grp))
            started += 1
        if deferred:
            self.db.xm("UPDATE companies SET next_poll_at=? WHERE id=?", deferred)

    def _done(self, cid: int, g: str) -> None:
        self.inflight.discard(cid)
        self.inflight_by_group[g] = max(0, self.inflight_by_group.get(g, 1) - 1)

    async def poll_company(self, c, group: str) -> None:
        ad = ADAPTERS.get(c["ats"])
        now = time.time()
        if not ad:
            self.db.x("UPDATE companies SET status='gone', next_poll_at=?, last_error='unsupported ats' WHERE id=?", (now + 86400 * 365, c["id"]))
            return
        where = f"{c['ats']}/{c['slug']}"
        slug0 = c["slug"].split("|")[0]
        named = lambda n: f"{where} ({n})" if n and n.lower().replace(" ", "") != slug0.lower().replace("-", "") else where
        t0 = time.monotonic()
        try:
            async with self.poll_sem:
                t0 = time.monotonic()
                board = await ad.fetch(self.net, c["slug"], c["etag"] if ad.supports_etag else None,
                                       c["last_modified"] if ad.supports_etag else None)
        except HostUnavailable as e:
            self.db.x("UPDATE companies SET next_poll_at=? WHERE id=?", (e.until + random.uniform(5, 120), c["id"]))
            self.db.stat(c["ats"], "skipped")
            emit("poll", f"{where} skipped: host paused ({e})"[:300], "warn", ats=c["ats"], slug=c["slug"], res="skipped")
            return
        except Exception as e:  # noqa: BLE001 - any adapter/parse failure is a per-company failure
            f = c["consecutive_failures"] + 1
            base = self.cfg.tier_interval(c["tier"], c["ats"])
            nxt = now + min(base * 2 ** (f - 1), float(self.cfg.tiers.get("max_backoff", 86400)))
            self.db.x("UPDATE companies SET consecutive_failures=?, last_error=?, last_polled_at=?, next_poll_at=?, "
                      "status=CASE WHEN ?>=8 OR (last_ok_at IS NULL AND ?>=4) THEN 'erroring' ELSE status END WHERE id=?",
                      (f, f"{type(e).__name__}: {e}"[:400], now, nxt, f, f, c["id"]))
            self.db.stat(c["ats"], "errors")
            emit("poll", f"{named(c['name'])} error #{f}: {type(e).__name__}: {e}"[:400], "error", ats=c["ats"], slug=c["slug"],
                 res="error", ms=int((time.monotonic() - t0) * 1000))
            if f in (3, 8):
                self.db.event("warn", "poll", f"{c['ats']}/{c['slug']} failing ({f}x): {type(e).__name__}: {e}")
            return

        if board.status == "private":
            # login-gated careers site: no public listing, but the company may have moved to
            # another ATS. Queue its guessed website for the scanner and stop calling it an error.
            name = board.name or c["name"]
            nxt = now + float(self.cfg.tiers.get("gone_recheck", 2592000))
            self.db.x("UPDATE companies SET last_polled_at=?, next_poll_at=?, status='gone', last_error=NULL, "
                      "first_404_at=?, consecutive_failures=0, name=COALESCE(name, ?) WHERE id=?",
                      (now, nxt, c["first_404_at"] or now, name, c["id"]))
            if c["ats"] == "bamboohr":
                self.disc.add_site(f"https://{c['slug'].split('|')[0]}.com", name, "bamboohr-private", priority=4)
            self.db.x("UPDATE jobs SET closed_at=? WHERE company_id=? AND closed_at IS NULL", (now, c["id"]))
            self.db.stat(c["ats"], "gone")
            emit("poll", f"{named(name)} careers site isn't public; retired, rechecked in 30 days"
                 + ("; website queued for a scan" if c["ats"] == "bamboohr" else ""), "warn",
                 ats=c["ats"], slug=c["slug"], res="private", ms=int((time.monotonic() - t0) * 1000))
            return

        if board.status == "gone":
            c404 = c["consecutive_404"] + 1
            first = c["first_404_at"] or now
            # never polled successfully (e.g. stale entry in a bulk list): retire immediately;
            # boards that used to work get 3 strikes over 48h before being retired
            gone = not c["baseline_done"] or (c404 >= 3 and now - first > 48 * 3600)
            nxt = now + (float(self.cfg.tiers.get("gone_recheck", 2592000)) if gone else 6 * 3600)
            self.db.x("UPDATE companies SET consecutive_404=?, first_404_at=?, last_polled_at=?, next_poll_at=?, status=?, "
                      "last_error='404 board not found' WHERE id=?", (c404, first, now, nxt, "gone" if gone else c["status"], c["id"]))
            if gone:
                self.db.x("UPDATE jobs SET closed_at=? WHERE company_id=? AND closed_at IS NULL", (now, c["id"]))
            self.db.stat(c["ats"], "gone")
            emit("poll", f"{named(c['name'])} 404 board not found" + (" - retired" if gone else f" (strike {c404})"), "warn",
                 ats=c["ats"], slug=c["slug"], res="gone", ms=int((time.monotonic() - t0) * 1000))
            return

        if board.status == "not_modified":
            self.db.x("UPDATE companies SET last_polled_at=?, last_ok_at=?, consecutive_failures=0, consecutive_404=0, first_404_at=NULL, "
                      "status='active', last_error=NULL, next_poll_at=? WHERE id=?",
                      (now, now, now + self._interval(c["tier"], c["ats"]), c["id"]))
            self.db.stat(c["ats"], "not_modified")
            emit("poll", f"{named(c['name'])} unchanged (304)", ats=c["ats"], slug=c["slug"], res="304",
                 ms=int((time.monotonic() - t0) * 1000))
            return

        ms = int((time.monotonic() - t0) * 1000)
        stats = apply_board(self.db, self.cfg, c, board, now)
        first = "" if c["baseline_done"] else " [first poll: baseline]"
        emit("poll", f"{named(board.name or c['name'])} {len(board.jobs)} jobs: {stats['new']} new, {stats['matched']} match, "
                     f"{stats['closed']} closed{first}", "ok" if stats["matched"] else "info",
             ats=c["ats"], slug=c["slug"], res="ok", ms=ms, n=len(board.jobs), new=stats["new"], matched=stats["matched"])
        tier = self.db.val("SELECT tier FROM companies WHERE id=?", (c["id"],), "warm")
        self.db.x("UPDATE companies SET etag=?, last_modified=?, last_polled_at=?, last_ok_at=?, consecutive_failures=0, "
                  "consecutive_404=0, first_404_at=NULL, status='active', last_error=NULL, next_poll_at=? WHERE id=?",
                  (board.etag, board.last_modified, now, now, now + self._interval(tier, c["ats"]), c["id"]))
        self.db.stat(c["ats"], "ok")
        if stats["new"]:
            self.db.stat(c["ats"], "new_jobs", stats["new"])

    # ----------------------------------------------------------------- detail
    async def detail_step(self) -> None:
        rows = self.db.all("SELECT j.*, c.ats AS c_ats, c.slug AS c_slug FROM jobs j LEFT JOIN companies c ON c.id=j.company_id "
                           "WHERE j.detail_state='pending' ORDER BY j.first_seen DESC LIMIT 12")
        if not rows:
            return
        await asyncio.gather(*(self._detail(r) for r in rows), return_exceptions=True)

    async def _detail(self, j) -> None:
        t0, fails0 = time.monotonic(), self.detail_fail.get(j["id"], 0)
        await self._detail_inner(j)
        try:
            self._emit_detail(j, int((time.monotonic() - t0) * 1000), fails0)
        except Exception:  # noqa: BLE001 - activity logging is best-effort
            pass

    def _emit_detail(self, j, ms: int, fails0: int) -> None:
        label = job_label(j["title"], j["company_name"])
        src = j["c_ats"] or j["source"]
        r = self.db.one("SELECT detail_state, length(description) dl, match, match_reasons, llm_state, alert_state, alert_reason, "
                        "fresh, extra, llm_error FROM jobs WHERE id=?", (j["id"],))
        if not r:
            return
        if r["detail_state"] == "pending":
            n = self.detail_fail.get(j["id"], 0)
            if n > fails0:
                emit("detail", f"{label} ({src}): description fetch failed, attempt {n}/3", "warn", job=j["id"], ms=ms)
            return
        if r["detail_state"] == "failed":
            nxt = "queued for Sonnet review anyway" if r["llm_state"] == "pending" else next_step(r)
            emit("detail", f"{label} ({src}): no description ({nxt})", "warn", job=j["id"], ms=ms)
            return
        via = json.loads(r["extra"] or "{}").get("description_via")
        emit("detail", f"{label} ({src}): description {(r['dl'] or 0) / 1000:.1f}k chars"
                       f"{' from ' + via if via else ''}, {next_step(r)}",
             "ok" if r["match"] else "info", job=j["id"], ms=ms)

    async def _detail_inner(self, j) -> None:
        if j["source"] == "linkedin":
            return await self._detail_linkedin(j)
        if j["source"] == "dice":
            return await self._detail_generic(j, dice_detail(self.net, j["url"]))
        if j["company_id"] is None:
            # aggregator listings: the employer's copy, then the employer's ATS
            return await self._detail_generic(j, relay_detail(self.db, self.net, self.cfg, j))
        ad = ADAPTERS.get(j["c_ats"] or "")
        if not ad:
            self.db.x("UPDATE jobs SET detail_state='failed' WHERE id=?", (j["id"],))
            evaluate(self.db, self.cfg, j["id"])
            return
        try:
            d = await ad.detail(self.net, j["c_slug"], {"ext_id": j["ext_id"], "url": j["url"]})
        except HostUnavailable:
            return
        except Exception as e:  # noqa: BLE001
            n = self.detail_fail.get(j["id"], 0) + 1
            self.detail_fail[j["id"]] = n
            if n < 3:
                return
            self.detail_fail.pop(j["id"], None)
            self.db.x("UPDATE jobs SET detail_state='failed', match_reasons=COALESCE(match_reasons,'')||? WHERE id=?",
                      (f"; detail failed: {e}"[:200], j["id"]))
            evaluate(self.db, self.cfg, j["id"])
            return
        sets, vals = ["detail_state=?"], ["done" if d.get("description") else "failed"]
        if d.get("description"):
            sets.append("description=?"); vals.append(d["description"][:30000])
        if d.get("salary") and not j["salary_max"]:
            lo, hi, cur = d["salary"]
            sets += ["salary_min=?", "salary_max=?", "salary_currency=?"]; vals += [lo, hi, cur]
        for k in ("salary_text", "url", "location", "requisition_id", "workplace"):
            if d.get(k):
                sets.append(f"{k}=?"); vals.append(d[k])
        if "remote" in d and d["remote"] is not None:
            sets.append("remote=?"); vals.append(int(d["remote"]))
        if d.get("posted_at"):
            fresh_h = float(self.cfg.match.get("fresh_hours", 48))
            sets += ["posted_at=?", "fresh=?"]
            vals += [d["posted_at"], int(time.time() - d["posted_at"] <= fresh_h * 3600)]
        vals.append(j["id"])
        self.db.x(f"UPDATE jobs SET {', '.join(sets)} WHERE id=?", vals)
        evaluate(self.db, self.cfg, j["id"])

    async def _detail_generic(self, j, coro) -> None:
        """Detail fetch for a relayed source with a simple (description, date, salary, remote) result."""
        try:
            d = await coro
        except HostUnavailable:
            return
        except Exception:  # noqa: BLE001
            n = self.detail_fail.get(j["id"], 0) + 1
            self.detail_fail[j["id"]] = n
            if n >= 3:
                self.db.x("UPDATE jobs SET detail_state='failed' WHERE id=?", (j["id"],))
                evaluate(self.db, self.cfg, j["id"])
            return
        now = time.time()
        sets = {"detail_state": "done" if d.get("description") else "failed"}
        if d.get("description"):
            sets["description"] = d["description"][:30000]
        if d.get("salary") and not j["salary_max"]:
            sets["salary_min"], sets["salary_max"], sets["salary_currency"] = d["salary"]
        if d.get("posted_at"):
            sets["posted_at"] = d["posted_at"]
            sets["fresh"] = int(now - d["posted_at"] <= float(self.cfg.match.get("fresh_hours", 48)) * 3600)
        if "remote" in d:
            sets["remote"], sets["workplace"] = int(d["remote"]), d.get("workplace")
        if d.get("closed"):
            sets["closed_at"] = now
        if d.get("via") or d.get("direct_url"):
            extra = json.loads(j["extra"] or "{}")
            if d.get("via"):
                extra["description_via"] = d["via"]
            if d.get("direct_url") and not extra.get("direct_url"):
                extra["direct_url"] = d["direct_url"]
            sets["extra"] = json.dumps(extra)
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.x(f"UPDATE jobs SET {cols} WHERE id=?", (*sets.values(), j["id"]))
        evaluate(self.db, self.cfg, j["id"])
        resolve_direct(self.db, j["id"])

    async def _detail_linkedin(self, j) -> None:
        try:
            d = await linkedin_detail(self.net, j["ext_id"])
        except HostUnavailable:
            return  # LinkedIn paused us; retry after the circuit closes
        except Exception as e:  # noqa: BLE001
            n = self.detail_fail.get(j["id"], 0) + 1
            self.detail_fail[j["id"]] = n
            if n >= 3:
                self.db.x("UPDATE jobs SET detail_state='failed' WHERE id=?", (j["id"],))
                evaluate(self.db, self.cfg, j["id"])
            return
        now = time.time()
        extra = json.loads(j["extra"] or "{}")
        extra.update({k: d[k] for k in ("criteria", "posted_text", "apply_url", "apply_type") if k in d})
        sets = {"detail_state": "done" if d.get("description") else "failed", "extra": json.dumps(extra)}
        if d.get("description"):
            sets["description"] = d["description"][:30000]
        if d.get("applicants"):
            sets["applicants"] = d["applicants"]
        if d.get("salary") and not j["salary_max"]:
            sets["salary_min"], sets["salary_max"], sets["salary_currency"] = d["salary"]
        if d.get("salary_text"):
            sets["salary_text"] = d["salary_text"]
        if d.get("posted_at"):
            sets["posted_at"] = d["posted_at"]
            sets["fresh"] = int(now - d["posted_at"] <= float(self.cfg.match.get("fresh_hours", 48)) * 3600)
        if d.get("reposted") and not j["dup_reason"]:
            sets["dup_reason"] = "reposted (per LinkedIn)"
        if d.get("closed"):
            sets["closed_at"] = now
        cols = ", ".join(f"{k}=?" for k in sets)
        self.db.x(f"UPDATE jobs SET {cols} WHERE id=?", (*sets.values(), j["id"]))
        if d.get("apply_url"):
            # the employer's real ATS link: discovery gold
            self.disc.harvest(d["apply_url"], "linkedin-apply", j["company_name"] or "", priority=8)
        evaluate(self.db, self.cfg, j["id"])
        if d.get("apply_type") != "easy":
            resolve_direct(self.db, j["id"])

    # ----------------------------------------------------------------- review
    async def review_step(self) -> None:
        await self.reviewer.loop_once()

    async def review_fallback(self) -> None:
        n = self.reviewer.fallback_stale()
        if n:
            self.db.event("warn", "llm", f"{n} job(s) alerted without AI review because the reviewer kept failing")

    # ----------------------------------------------------------- discovery
    async def every(self, key: str, seconds: float, fn) -> None:
        last = self.db.cursor_get(f"run:{key}", 0) or 0
        if time.time() - last < seconds:
            return
        await fn()
        self.db.cursor_set(f"run:{key}", time.time())

    def disc_interval(self, k: str, default: float) -> float:
        return float(self.cfg.discovery.get("intervals", {}).get(k, default))

    # ------------------------------------------------------------------ health
    async def health_step(self) -> None:
        now = time.time()
        hour = int(now // 3600) - 1
        for r in self.db.all("SELECT * FROM poll_stats WHERE hour=?", (hour,)):
            total = r["ok"] + r["not_modified"] + r["errors"]
            if total >= 10 and r["errors"] / total > 0.5:
                sample = self.db.val("SELECT last_error FROM companies WHERE ats=? AND last_error IS NOT NULL ORDER BY last_polled_at DESC LIMIT 1", (r["ats"],), "")
                health_alert(self.db, f"ats:{r['ats']}", f"{r['ats']} polls failing",
                             f"{r['errors']}/{total} polls failed last hour. Latest error: {sample}\nThe poller is backing off automatically.")
        # Paused hosts (circuit breakers) are routine self-protection, not something to act on: they
        # show on the dashboard's Health panel and in the Live log, never as a Discord message.
        n_co = self.db.val("SELECT COUNT(*) FROM companies WHERE status='active'", (), 0)
        last_ok = self.db.val("SELECT MAX(last_ok_at) FROM companies", (), 0)
        if n_co and last_ok and now - last_ok > 1800:
            health_alert(self.db, "stalled", "Polling stalled", f"No successful board poll for {int((now - last_ok) / 60)} minutes.")
        llm = self.db.one("SELECT * FROM heartbeats WHERE name='llm'")
        pending = self.db.val("SELECT COUNT(*) FROM jobs WHERE llm_state='pending' AND llm_attempts>0", (), 0)
        if llm and llm["status"] == "error" and pending:
            health_alert(self.db, "llm", "AI reviews failing",
                         f"{pending} job(s) waiting on retry. Last error: {llm['detail']}. Jobs fall back to rule-based alerts after "
                         f"{self.cfg.llm.get('fallback_after_minutes', 45)} min.")
        self.net.persist()

    async def digest_step(self) -> None:
        now_ct = datetime.now(TZ)
        today = now_ct.strftime("%Y-%m-%d")
        if now_ct.hour < 8 or self.db.cursor_get("digest:last") == today:
            return
        queue_message(self.db, "digest", build_digest(self.db, time.time() - 86400))
        self.db.cursor_set("digest:last", today)

    async def backup_step(self) -> None:
        d = self.cfg.data_dir / "backups"
        d.mkdir(exist_ok=True)
        dest = d / f"jobs-{datetime.now().strftime('%Y%m%d')}.db"
        if dest.exists():
            return
        await asyncio.to_thread(self.db.backup, dest)
        for old in sorted(d.glob("jobs-*.db"))[:-7]:
            old.unlink()
        self.db.x("DELETE FROM events WHERE at<?", (time.time() - 30 * 86400,))
        # retention: closed postings that never matched our roles are only useful for repost detection,
        # which looks back repost_window_days; past that they're dead weight
        window = float(self.cfg.match.get("repost_window_days", 120)) * 86400
        cur = self.db.x("DELETE FROM jobs WHERE role_match=0 AND closed_at IS NOT NULL AND closed_at<? "
                        "AND alert_state='none' AND user_status='new'", (time.time() - window,))
        if cur.rowcount:
            self.db.event("info", "retention", f"pruned {cur.rowcount} closed non-matching postings older than the repost window")
        self.db.x("DELETE FROM poll_stats WHERE hour<?", (int(time.time() // 3600) - 24 * 14,))
        self.db.x("DELETE FROM notifications WHERE status='sent' AND sent_at<?", (time.time() - 30 * 86400,))

    # -------------------------------------------------------------------- run
    def startup_recovery(self) -> None:
        now = time.time()
        # boards never scheduled: spread their first poll over 10 minutes
        self.db.x("UPDATE companies SET next_poll_at=?+(abs(random())%600) WHERE next_poll_at IS NULL", (now,))
        # long downtime: spread very overdue boards over 30 minutes instead of a thundering herd
        self.db.x("UPDATE companies SET next_poll_at=?+(abs(random())%1800) WHERE next_poll_at<?", (now, now - 3600))
        # half-done pipeline work resumes by itself (detail_state/llm_state/notifications are durable)
        stuck = self.db.val("SELECT COUNT(*) FROM notifications WHERE status='pending'", (), 0)
        if stuck:
            log.info("resuming %s pending notifications", stuck)
        if not self.db.val("SELECT COUNT(*) FROM companies", (), 0) and not self.db.val("SELECT COUNT(*) FROM candidates", (), 0):
            n = self.disc.seed()
            self.db.event("info", "seed", f"Seeded {n} starter candidates")

    async def run(self) -> None:
        self.startup_recovery()
        self.db.event("info", "start", f"job-searcher started (pid {os.getpid()})")
        loop = asyncio.get_running_loop()
        for sig in (signal.SIGINT, signal.SIGTERM):
            try:
                loop.add_signal_handler(sig, self.stopping.set)
            except NotImplementedError:
                pass
        di = self.disc_interval
        specs = [
            ("poller", self.poll_dispatch, 2),
            ("detail", self.detail_step, 4),
            ("review", self.review_step, 4),
            ("review-fallback", self.review_fallback, 300),
            ("tailor", self.tailor.loop_once, 4),
            ("notify", self.notifier.loop_once, 3),
            ("disc:validate", self.disc.validate_step, 8),
            ("disc:commoncrawl", lambda: self.every("cc", di("commoncrawl", 60), self.disc.commoncrawl_step), 20),
            ("disc:hn", lambda: self.every("hn", di("hn", 3600), self.disc.hn_step), 60),
            ("disc:aggregators", self.disc.aggregators_step, 60),  # each feed honors its own interval
            ("disc:linkedin", self.disc.linkedin_step, 5),         # LinkedIn's own loop; runs when rotation_seconds is up
            ("disc:yc", lambda: self.every("yc", di("yc", 604800), self.disc.yc_step), 600),
            ("disc:search", lambda: self.every("search", di("search", 21600), self.disc.search_step), 600),
            ("disc:dorks", lambda: self.every("dorks", di("dorks", 600), self.disc.dork_step), 30),
            ("disc:workable-search", lambda: self.every("workable", di("workable", 300), self.disc.workable_search_step), 30),
            ("disc:crtsh", lambda: self.every("crtsh", di("crtsh", 3600), self.disc.crtsh_step), 120),
            ("disc:github-lists", lambda: self.every("ghlists", di("github_lists", 86400), self.disc.github_lists_step), 300),
            ("disc:github-search", self.disc.github_search_step, di("github_search", 120)),
            ("disc:sites", self.disc.site_step, 20),
            ("disc:names", self.disc.name_step, 20),
            ("health", self.health_step, 300),
            ("digest", self.digest_step, 300),
            ("backup", self.backup_step, 3600),
        ]
        self.tasks = [asyncio.create_task(self.supervise(n, f, i), name=n) for n, f, i in specs]
        await self.stopping.wait()
        log.info("shutting down")
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)
        await self.net.close()
        await self.reviewer.close()
        self.db.event("info", "stop", "job-searcher stopped cleanly")


def acquire_lock(cfg: Config):
    path = Path(cfg.data_dir) / "job-searcher.lock"
    fh = open(path, "w")
    try:
        fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        raise SystemExit("another job-searcher instance is already running (data/job-searcher.lock)")
    fh.write(str(os.getpid()))
    fh.flush()
    return fh
