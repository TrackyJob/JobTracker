"""Discord delivery from the notifications outbox, with retries/backoff,
Discord rate-limit handling, and daily digests."""
from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

from .activity import emit
from .config import Config
from .db import DB
from .extract import format_work_context, is_agency_hire, is_hourly_contract
from .net import FetchError, HostUnavailable, Net

log = logging.getLogger("notify")
TZ = ZoneInfo(os.environ.get("JOBTRACKER_TZ", "UTC"))  # timestamps in alerts and the daily digest
COLORS = {"strong": 0x2ECC71, "good": 0x3498DB, "conditional": 0xF1C40F, "stretch": 0x9B59B6, "rule": 0x95A5A6,
          "health": 0xE74C3C, "digest": 0x34495E}
EMOJI = {"strong": "🟢", "good": "🔵", "conditional": "🟡", "stretch": "🟣", "rule": "⚪"}


def age_str(ts: float | None, now: float | None = None) -> str:
    if not ts:
        return "unknown"
    d = (now or time.time()) - ts
    if d < 3600:
        return f"{max(1, int(d // 60))}m ago"
    if d < 86400:
        return f"{d / 3600:.1f}h ago"
    return f"{d / 86400:.1f}d ago"


def ct(ts: float | None) -> str:
    return datetime.fromtimestamp(ts, TZ).strftime("%b %d %I:%M %p %Z") if ts else "?"


def _clip(s: str, n: int) -> str:
    s = s or ""
    return s if len(s) <= n else s[: n - 1] + "…"


def job_embed(j, meta: dict) -> dict:
    ai = json.loads(j["llm_json"]) if j["llm_json"] else None
    verdict = j["llm_verdict"] if ai else "rule"
    salary = (ai or {}).get("salary") or j["salary_text"] or (
        f"{j['salary_currency'] or ''} {j['salary_min']:,.0f}–{j['salary_max']:,.0f}" if j["salary_max"] else "unlisted")
    posted = f"{age_str(j['posted_at'])} ({ct(j['posted_at'])})" if j["posted_at"] else f"first seen {age_str(j['first_seen'])}"
    late = j["posted_at"] and time.time() - j["posted_at"] > 48 * 3600
    fields = [
        {"name": "Posted", "value": posted + (" · late discovery" if late else ""), "inline": True},
        {"name": "Salary", "value": _clip(salary, 200), "inline": True},
        {"name": "Location", "value": _clip(f"{j['location'] or '?'} · {j['workplace'] or ('remote' if j['remote'] else '?')}", 200), "inline": True},
    ]
    if j["applicants"]:
        fields.append({"name": "Applicants", "value": _clip(j["applicants"], 100), "inline": True})
    is_agency = bool(is_agency_hire(j["description"], ai))
    if ai:
        emp = (ai.get("employment_type") or "").strip()
        lvl_aws = f"{ai.get('level', '?')} · AWS {ai.get('aws_centrality', '?')}" + (f" · {emp}" if emp and emp.lower() != "unknown" else "")
        fields.append({"name": "Level / AWS", "value": _clip(lvl_aws, 200), "inline": True})
        ctx = format_work_context(ai)
        if ctx:
            fields.append({"name": "Role / Context", "value": _clip(ctx, 250), "inline": True})
        if ai.get("remote_confidence") is not None:
            fields.append({"name": f"Remote confidence {ai['remote_confidence']}%",
                           "value": _clip(ai.get("remote_basis") or "—", 300), "inline": False})
        if ai.get("hold_condition"):
            fields.append({"name": "Hold condition", "value": _clip(ai["hold_condition"], 500), "inline": False})
        fields.append({"name": "Main work", "value": _clip(ai.get("main_work", ""), 1000) or "—", "inline": False})
        cav = ai.get("caveats") or []
        if ai.get("education_requirement") and ai["education_requirement"].lower() not in ("none stated", "none"):
            cav = cav + [f"Education: {ai['education_requirement']}"]
        if cav:
            fields.append({"name": "Caveats", "value": _clip("\n".join(f"• {c}" for c in cav[:6]), 1000), "inline": False})
        ag_pen = ai.get("agency_penalty")
        ag_tag = f" · 🏢 Agency hire (-{ag_pen})" if (is_agency and ag_pen) else (" · 🏢 Agency hire" if is_agency else "")
        desc = f"{EMOJI.get(verdict, '')} **{verdict.upper()}** · fit {ai.get('fit_score', '?')}/100{ag_tag}\n{ai.get('fit_summary', '')}"
    else:
        ag_tag = " · 🏢 Agency hire" if is_agency else ""
        desc = f"⚪ **{_clip(meta.get('why', 'rule-based match'), 200)}**{ag_tag}\nLevel: {j['level']} · AWS: {'yes' if j['aws'] else 'unknown' if j['aws'] is None else 'no'}"
    extra = json.loads(j["extra"] or "{}") if j["extra"] else {}
    direct = extra.get("direct_url")
    if direct and direct != j["url"]:
        fields.append({"name": "Apply direct", "value": _clip(direct, 900), "inline": False})
    elif j["company_id"] is None and j["source"] == "linkedin":
        how = ("Easy Apply on LinkedIn" if extra.get("apply_type") == "easy"
               else "On the company site via LinkedIn (employer's own posting not found yet)")
        fields.append({"name": "Apply", "value": how, "inline": False})
    fields.append({"name": "Source", "value": f"{j['source']} · first posting (no repost found)", "inline": False})
    return {
        "title": _clip(f"{j['title']} — {j['company_name']}", 250),
        "url": j["url"] or None,
        "description": _clip(desc, 3500),
        "color": COLORS.get(verdict, 0x95A5A6),
        "fields": fields,
        "footer": {"text": f"job-searcher · #{j['id']}"},
    }


class Notifier:
    def __init__(self, cfg: Config, db: DB, net: Net):
        self.cfg, self.db, self.net = cfg, db, net
        self.paused_until = 0.0

    @property
    def webhook(self) -> str:
        return self.cfg.discord_webhook

    def webhook_for(self, kind: str) -> str:
        if kind == "hold":
            return self.cfg.discord_holds_webhook
        return self.cfg.discord_webhook

    async def send(self, payload: dict, *, webhook: str | None = None,
                   attachment: tuple[str, bytes, str] | None = None) -> None:
        url = self.webhook if webhook is None else webhook
        if not url:
            raise FetchError("no Discord webhook configured")
        payload.setdefault("username", "job-searcher")
        payload.setdefault("allowed_mentions", {"parse": []})
        target = url + ("&" if "?" in url else "?") + "wait=true"
        if attachment is not None:
            r = await self.net.post(
                target,
                data={"payload_json": json.dumps(payload)},
                files={"files[0]": attachment},
                accept_status=(200, 204),
                retries=4,
            )
        else:
            r = await self.net.post(
                target,
                payload,
                headers={"Content-Type": "application/json"},
                accept_status=(200, 204),
                retries=4,
            )
        if r.status not in (200, 204):
            raise FetchError(f"discord HTTP {r.status}", r.status)

    def build(self, n) -> dict | None:
        meta = json.loads(n["payload"] or "{}")
        if n["kind"] in ("job", "hold"):
            from .ingest import resolve_direct
            if self.db.val("SELECT company_id IS NULL FROM jobs WHERE id=?", (n["job_id"],)):
                resolve_direct(self.db, n["job_id"])   # last chance: the employer's copy may have arrived since review
            j = self.db.one("SELECT * FROM jobs WHERE id=?", (n["job_id"],))
            if not j:
                return None
            return {"embeds": [job_embed(j, meta)]}
        if n["kind"] in ("digest", "health"):
            return meta
        return None

    async def loop_once(self) -> int:
        if time.time() < self.paused_until:
            return 0
        rows = self.db.all("SELECT * FROM notifications WHERE status='pending' AND (next_try_at IS NULL OR next_try_at<=?) "
                           "ORDER BY CASE kind WHEN 'job' THEN 0 WHEN 'hold' THEN 1 WHEN 'health' THEN 2 ELSE 3 END, created_at LIMIT 10", (time.time(),))
        sent = 0
        for n in rows:
            target = self.webhook_for(n["kind"])
            if not target:
                self.db.x("UPDATE notifications SET status='dead', last_error='webhook not configured' WHERE id=?", (n["id"],))
                continue
            attachment = None
            resume_note = None
            if n["kind"] == "job" and n["job_id"]:
                from .tailor import resume_settings
                rset = resume_settings(self.cfg, self.db)
                if rset["enabled"] and rset["attach_to_discord"]:
                    res = self.db.one("SELECT status, pdf_path, pdf_name, pages, created_at, updated_at FROM resumes WHERE job_id=?",
                                      (n["job_id"],))
                    if res:
                        age = time.time() - (res["created_at"] or res["updated_at"] or 0)
                        if res["status"] in ("pending", "running") and age < 120:
                            # Wait briefly for the tailored PDF to finish before posting the Discord alert
                            self.db.x("UPDATE notifications SET next_try_at=? WHERE id=?", (time.time() + 5, n["id"]))
                            continue
                        if res["status"] == "done" and res["pdf_path"]:
                            p = Path(res["pdf_path"])
                            if p.exists():
                                attachment = (res["pdf_name"] or p.name, p.read_bytes(), "application/pdf")
                                resume_note = f"Attached: {res['pdf_name'] or p.name} ({res['pages'] or 1}p)"
            try:
                payload = self.build(n)
                if payload is None:
                    self.db.x("UPDATE notifications SET status='dead', last_error='nothing to send' WHERE id=?", (n["id"],))
                    continue
                if resume_note and isinstance(payload, dict) and payload.get("embeds"):
                    payload["embeds"][0].setdefault("fields", []).append(
                        {"name": "📎 Tailored Resume", "value": _clip(resume_note, 250), "inline": False}
                    )
                await self.send(payload, webhook=target, attachment=attachment)
            except HostUnavailable as e:
                self.db.x("UPDATE notifications SET next_try_at=? WHERE id=?", (e.until + 5, n["id"]))
                break
            except Exception as e:  # noqa: BLE001 - outbox must never crash the loop
                attempts = n["attempts"] + 1
                status = getattr(e, "status", None)
                if status in (401, 403, 404):
                    # bad/deleted webhook: stop hammering, keep everything queued
                    self.paused_until = time.time() + 1800
                    self.db.event("error", "discord", f"Discord webhook rejected ({status}); pausing 30m. Check DISCORD_WEBHOOK_URL.")
                    self.db.heartbeat("notify", "error", f"webhook HTTP {status}")
                    self.db.x("UPDATE notifications SET attempts=?, last_error=? WHERE id=?", (attempts, str(e)[:300], n["id"]))
                    break
                dead = attempts >= 12
                emit("alert", f"Discord send failed for notification {n['id']} (attempt {attempts}): {e}"[:300],
                     "error" if dead else "warn", job=n["job_id"])
                self.db.x("UPDATE notifications SET attempts=?, last_error=?, status=?, next_try_at=? WHERE id=?",
                          (attempts, str(e)[:300], "dead" if dead else "pending",
                           time.time() + min(30 * 2 ** attempts, 3600), n["id"]))
                if dead:
                    self.db.event("error", "discord", f"Gave up on notification {n['id']} after {attempts} tries: {e}")
                continue
            self.db.x("UPDATE notifications SET status='sent', sent_at=?, attempts=attempts+1 WHERE id=?", (time.time(), n["id"]))
            if n["kind"] == "job":
                self.db.x("UPDATE jobs SET alert_state='sent' WHERE id=?", (n["job_id"],))
            title = ((payload.get("embeds") or [{}])[0].get("title") or n["kind"]) if isinstance(payload, dict) else n["kind"]
            emit("alert", f"sent to Discord ({n['kind']}): {title}"[:300], "ok", job=n["job_id"])
            sent += 1
        if sent:
            self.db.heartbeat("notify", "ok", f"sent {sent}")
        return sent


def queue_message(db: DB, kind: str, payload: dict) -> None:
    db.x("INSERT INTO notifications(kind,payload,created_at,next_try_at) VALUES(?,?,?,?)",
         (kind, json.dumps(payload), time.time(), time.time()))


def health_alert(db: DB, key: str, title: str, body: str, cooldown: float = 6 * 3600) -> bool:
    last = db.cursor_get(f"health:{key}", 0) or 0
    if time.time() - last < cooldown:
        return False
    db.cursor_set(f"health:{key}", time.time())
    db.event("warn", "health", f"{title}: {body}")
    queue_message(db, "health", {"embeds": [{"title": f"⚠️ {title}", "description": _clip(body, 3500), "color": COLORS["health"]}]})
    return True


def build_digest(db: DB, since: float) -> dict:
    now = time.time()
    sent = db.val("SELECT COUNT(*) FROM jobs WHERE alert_state='sent' AND first_seen>=?", (since,), 0)
    reviewed = db.val("SELECT COUNT(*) FROM jobs WHERE llm_state='done' AND llm_at>=?", (since,), 0)
    new_jobs = db.val("SELECT COUNT(*) FROM jobs WHERE first_seen>=?", (since,), 0)
    new_matches = db.val("SELECT COUNT(*) FROM jobs WHERE match=1 AND first_seen>=?", (since,), 0)
    reposts = db.val("SELECT COUNT(*) FROM jobs WHERE match=1 AND dup_of IS NOT NULL AND first_seen>=?", (since,), 0)
    new_cos = db.val("SELECT COUNT(*) FROM companies WHERE discovered_at>=?", (since,), 0)
    total_cos = db.val("SELECT COUNT(*) FROM companies WHERE status<>'gone'", (), 0)
    by_src = db.all("SELECT discovered_via, COUNT(*) n FROM companies WHERE discovered_at>=? GROUP BY 1 ORDER BY 2 DESC LIMIT 6", (since,))
    holds = db.all("SELECT id,title,company_name,url,llm_verdict,llm_json,posted_at,salary_max,salary_text,extra "
                   "FROM jobs WHERE llm_verdict IN ('conditional','stretch') "
                   "AND llm_at>=? ORDER BY llm_score DESC LIMIT 40", (since,))
    holds = [r for r in holds if not is_hourly_contract(r["salary_max"], r["salary_text"], r["llm_json"], r["extra"])][:12]
    top = db.all("SELECT id,title,company_name,url,llm_verdict,llm_score FROM jobs WHERE alert_state='sent' AND first_seen>=? "
                 "ORDER BY llm_score DESC LIMIT 10", (since,))
    lines = [f"**{sent}** alerts sent · **{reviewed}** AI-reviewed · **{new_matches}** prefilter matches ({reposts} reposts/copies suppressed) · {new_jobs:,} new postings seen",
             f"**{new_cos}** new companies discovered → now watching **{total_cos:,}** boards"]
    if by_src:
        lines.append("Discovery sources: " + ", ".join(f"{r['discovered_via']} {r['n']}" for r in by_src))
    embeds = [{"title": f"📋 Daily digest — {datetime.fromtimestamp(now, TZ).strftime('%a %b %d')}",
               "description": "\n".join(lines), "color": COLORS["digest"]}]
    if top:
        embeds.append({"title": "Today's alerts", "color": COLORS["good"], "description": _clip("\n".join(
            f"{EMOJI.get(r['llm_verdict'] or 'rule', '⚪')} [{_clip(r['title'], 70)} — {_clip(r['company_name'] or '', 40)}]({r['url']})"
            for r in top), 4000)})
    if holds:
        out = []
        for r in holds:
            ai = json.loads(r["llm_json"] or "{}")
            why = ai.get("hold_condition") or "; ".join((ai.get("caveats") or [])[:2])
            out.append(f"{EMOJI.get(r['llm_verdict'], '')} [{_clip(r['title'], 60)} — {_clip(r['company_name'] or '', 30)}]({r['url']}) — {_clip(why, 120)}")
        embeds.append({"title": "Conditional holds & stretches", "color": COLORS["conditional"], "description": _clip("\n".join(out), 4000)})
    return {"embeds": embeds}
