"""SQLite storage. All scheduler/discovery state lives here so a crash or restart
resumes exactly where it left off (nothing is held only in memory)."""
from __future__ import annotations

import json
import logging
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path

SCHEMA = """
PRAGMA journal_mode=WAL;
PRAGMA synchronous=NORMAL;

CREATE TABLE IF NOT EXISTS companies (
  id INTEGER PRIMARY KEY,
  ats TEXT NOT NULL,
  slug TEXT NOT NULL,
  name TEXT,
  company_key TEXT,
  status TEXT NOT NULL DEFAULT 'active',      -- active | erroring | gone
  tier TEXT NOT NULL DEFAULT 'warm',          -- hot | warm | cold
  etag TEXT,
  last_modified TEXT,
  baseline_done INTEGER NOT NULL DEFAULT 0,
  next_poll_at REAL,
  last_polled_at REAL,
  last_ok_at REAL,
  last_change_at REAL,
  last_match_at REAL,
  first_404_at REAL,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  consecutive_404 INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  job_count INTEGER,
  eng_count INTEGER,
  match_count INTEGER NOT NULL DEFAULT 0,
  discovered_via TEXT,
  discovered_at REAL,
  website TEXT,
  UNIQUE(ats, slug)
);
CREATE INDEX IF NOT EXISTS ix_companies_due ON companies(next_poll_at);
CREATE INDEX IF NOT EXISTS ix_companies_key ON companies(company_key);
CREATE INDEX IF NOT EXISTS ix_companies_disc ON companies(discovered_at);

-- (ats, slug) pairs found by discovery, waiting to be validated with a probe.
CREATE TABLE IF NOT EXISTS candidates (
  id INTEGER PRIMARY KEY,
  ats TEXT NOT NULL,
  slug TEXT NOT NULL,
  source TEXT,
  source_detail TEXT,
  priority INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'pending',     -- pending | valid | invalid
  attempts INTEGER NOT NULL DEFAULT 0,
  first_seen REAL,
  next_try_at REAL,
  checked_at REAL,
  last_error TEXT,
  UNIQUE(ats, slug)
);
CREATE INDEX IF NOT EXISTS ix_candidates_due ON candidates(status, priority DESC, next_try_at);

-- Company names with no known ATS yet: we guess slugs and probe.
CREATE TABLE IF NOT EXISTS name_candidates (
  id INTEGER PRIMARY KEY,
  name_key TEXT NOT NULL UNIQUE,
  name TEXT,
  source TEXT,
  priority INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'pending',     -- pending | found | notfound
  attempts INTEGER NOT NULL DEFAULT 0,
  first_seen REAL,
  next_try_at REAL,
  found TEXT
);
CREATE INDEX IF NOT EXISTS ix_names_due ON name_candidates(status, priority DESC, next_try_at);

-- Company websites to scan once for embedded ATS links.
CREATE TABLE IF NOT EXISTS sites (
  id INTEGER PRIMARY KEY,
  domain TEXT NOT NULL UNIQUE,
  url TEXT,
  company_name TEXT,
  source TEXT,
  priority INTEGER NOT NULL DEFAULT 1,
  status TEXT NOT NULL DEFAULT 'pending',     -- pending | done | error
  attempts INTEGER NOT NULL DEFAULT 0,
  first_seen REAL,
  next_try_at REAL,
  found TEXT,
  last_error TEXT
);
CREATE INDEX IF NOT EXISTS ix_sites_due ON sites(status, priority DESC, next_try_at);

CREATE TABLE IF NOT EXISTS jobs (
  id INTEGER PRIMARY KEY,
  uid TEXT NOT NULL UNIQUE,
  source TEXT NOT NULL,
  company_id INTEGER,
  company_name TEXT,
  company_key TEXT,
  ext_id TEXT,
  title TEXT,
  location TEXT,
  remote INTEGER,
  workplace TEXT,
  url TEXT,
  posted_at REAL,
  first_seen REAL,
  last_seen REAL,
  closed_at REAL,
  requisition_id TEXT,
  fingerprint TEXT,
  salary_min REAL,
  salary_max REAL,
  salary_currency TEXT,
  salary_text TEXT,
  level TEXT,
  role_match INTEGER NOT NULL DEFAULT 0,
  aws INTEGER,                                  -- 1 yes / 0 no / NULL unknown
  aws_terms TEXT,
  match INTEGER NOT NULL DEFAULT 0,
  match_reasons TEXT,
  score REAL,
  description TEXT,
  detail_state TEXT,                            -- NULL | done | failed | n/a
  dup_of INTEGER,
  dup_reason TEXT,
  fresh INTEGER NOT NULL DEFAULT 0,             -- was a fresh candidate when first seen
  llm_state TEXT,                               -- NULL | pending | done | failed | skipped
  llm_attempts INTEGER NOT NULL DEFAULT 0,
  llm_next_try_at REAL,
  llm_verdict TEXT,
  llm_score INTEGER,
  llm_json TEXT,
  llm_at REAL,
  llm_error TEXT,
  alert_state TEXT NOT NULL DEFAULT 'none',     -- none | pending | sent | suppressed
  alert_reason TEXT,
  user_status TEXT NOT NULL DEFAULT 'new'       -- new | saved | applied | hidden
);
CREATE INDEX IF NOT EXISTS ix_jobs_fp ON jobs(fingerprint);
CREATE INDEX IF NOT EXISTS ix_jobs_company ON jobs(company_id, closed_at);
CREATE INDEX IF NOT EXISTS ix_jobs_match ON jobs(match, first_seen);
CREATE INDEX IF NOT EXISTS ix_jobs_req ON jobs(company_key, requisition_id);
CREATE INDEX IF NOT EXISTS ix_jobs_detail ON jobs(detail_state);
CREATE INDEX IF NOT EXISTS ix_jobs_llm ON jobs(llm_state, llm_next_try_at);
CREATE INDEX IF NOT EXISTS ix_jobs_alert ON jobs(alert_state);
CREATE INDEX IF NOT EXISTS ix_jobs_posted ON jobs(posted_at);
CREATE INDEX IF NOT EXISTS ix_jobs_user ON jobs(user_status);

-- Outbox: alerts are written here first and delivered with retries, so a
-- Discord outage or crash never loses or skips an alert.
CREATE TABLE IF NOT EXISTS notifications (
  id INTEGER PRIMARY KEY,
  kind TEXT NOT NULL,                          -- job | digest | health
  job_id INTEGER,
  payload TEXT NOT NULL,
  created_at REAL,
  status TEXT NOT NULL DEFAULT 'pending',      -- pending | sent | dead
  attempts INTEGER NOT NULL DEFAULT 0,
  next_try_at REAL,
  sent_at REAL,
  last_error TEXT
);
CREATE INDEX IF NOT EXISTS ix_notif_due ON notifications(status, next_try_at);

CREATE TABLE IF NOT EXISTS resumes (
  job_id INTEGER PRIMARY KEY REFERENCES jobs(id),
  status TEXT NOT NULL DEFAULT 'pending',      -- pending | running | done | failed
  pdf_path TEXT,
  pdf_name TEXT,
  pages INTEGER,
  data_json TEXT,
  edit_notes TEXT,
  edit_backend TEXT,
  error TEXT,
  attempts INTEGER NOT NULL DEFAULT 0,
  created_at REAL,
  updated_at REAL
);
CREATE INDEX IF NOT EXISTS ix_resumes_status ON resumes(status, updated_at);

CREATE TABLE IF NOT EXISTS host_state (
  host TEXT PRIMARY KEY,
  interval REAL,
  circuit TEXT NOT NULL DEFAULT 'closed',      -- closed | open
  open_until REAL,
  opens INTEGER NOT NULL DEFAULT 0,
  consecutive_failures INTEGER NOT NULL DEFAULT 0,
  requests INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  throttled INTEGER NOT NULL DEFAULT 0,
  last_error TEXT,
  last_ok_at REAL,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS cursors (
  key TEXT PRIMARY KEY,
  value TEXT,
  updated_at REAL
);

CREATE TABLE IF NOT EXISTS heartbeats (
  name TEXT PRIMARY KEY,
  at REAL,
  status TEXT,
  detail TEXT
);

-- Hourly per-ATS poll outcome counters, used for health checks + dashboard.
CREATE TABLE IF NOT EXISTS poll_stats (
  hour INTEGER NOT NULL,
  ats TEXT NOT NULL,
  ok INTEGER NOT NULL DEFAULT 0,
  not_modified INTEGER NOT NULL DEFAULT 0,
  errors INTEGER NOT NULL DEFAULT 0,
  gone INTEGER NOT NULL DEFAULT 0,
  skipped INTEGER NOT NULL DEFAULT 0,
  new_jobs INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY(hour, ats)
);

CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY,
  at REAL,
  level TEXT,
  kind TEXT,
  message TEXT
);
CREATE INDEX IF NOT EXISTS ix_events_at ON events(at);
"""


class DB:
    """Thin wrapper around a single sqlite3 connection.

    The async app runs on one event-loop thread, so one connection is used for
    all writes there. The dashboard thread opens its own connection.
    """

    def __init__(self, path: Path | str):
        self.path = str(path)
        self.conn = connect(self.path)
        self.lock = threading.RLock()
        with self.lock:
            self.conn.executescript(SCHEMA)
            self._migrate()

    def _migrate(self) -> None:
        cols = {r[1] for r in self.conn.execute("PRAGMA table_info(jobs)").fetchall()}
        for col, typ in (("applicants", "TEXT"), ("extra", "TEXT")):
            if col not in cols:
                self.conn.execute(f"ALTER TABLE jobs ADD COLUMN {col} {typ}")
        rcols = {r[1] for r in self.conn.execute("PRAGMA table_info(resumes)").fetchall()}
        for col, typ in (("edit_notes", "TEXT"), ("edit_backend", "TEXT")):
            if col not in rcols:
                self.conn.execute(f"ALTER TABLE resumes ADD COLUMN {col} {typ}")
        if not self.conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='ux_companies_ci'").fetchone():
            merge_case_duplicates(self.conn)
            # the same board can't come back under a different capitalization (every INSERT OR IGNORE
            # into companies/candidates now skips it), wherever the link was found
            self.conn.execute(f"CREATE UNIQUE INDEX ux_companies_ci ON companies(ats, lower(slug)) "
                              f"WHERE ats IN {CASE_INSENSITIVE_ATS!r}")
            self.conn.execute("CREATE INDEX IF NOT EXISTS ix_companies_lslug ON companies(ats, lower(slug))")
            self.conn.execute(f"CREATE UNIQUE INDEX IF NOT EXISTS ux_candidates_ci ON candidates(ats, lower(slug)) "
                              f"WHERE ats IN {CASE_INSENSITIVE_ATS!r}")

    # --- helpers ---------------------------------------------------------
    def x(self, sql: str, params=()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def xm(self, sql: str, seq) -> None:
        with self.lock:
            self.conn.executemany(sql, seq)

    def one(self, sql: str, params=()) -> sqlite3.Row | None:
        with self.lock:
            return self.conn.execute(sql, params).fetchone()

    def all(self, sql: str, params=()) -> list[sqlite3.Row]:
        with self.lock:
            return self.conn.execute(sql, params).fetchall()

    def val(self, sql: str, params=(), default=None):
        r = self.one(sql, params)
        return r[0] if r and r[0] is not None else default

    def commit(self) -> None:
        # Connection is in autocommit mode; statements outside tx() are durable
        # immediately. Kept for call-site clarity.
        pass

    @contextmanager
    def tx(self):
        """Atomic batch. Never await inside this block."""
        with self.lock:
            self.conn.execute("BEGIN IMMEDIATE")
            try:
                yield
            except BaseException:
                self.conn.execute("ROLLBACK")
                raise
            else:
                self.conn.execute("COMMIT")

    # --- small shared state ------------------------------------------------
    def cursor_get(self, key: str, default=None):
        r = self.one("SELECT value FROM cursors WHERE key=?", (key,))
        if not r:
            return default
        try:
            return json.loads(r[0])
        except Exception:
            return default

    def cursor_set(self, key: str, value) -> None:
        self.x(
            "INSERT INTO cursors(key,value,updated_at) VALUES(?,?,?) "
            "ON CONFLICT(key) DO UPDATE SET value=excluded.value, updated_at=excluded.updated_at",
            (key, json.dumps(value), time.time()),
        )
        self.commit()

    def heartbeat(self, name: str, status: str = "ok", detail: str = "") -> None:
        self.x(
            "INSERT INTO heartbeats(name,at,status,detail) VALUES(?,?,?,?) "
            "ON CONFLICT(name) DO UPDATE SET at=excluded.at,status=excluded.status,detail=excluded.detail",
            (name, time.time(), status, detail[:500]),
        )
        self.commit()

    def event(self, level: str, kind: str, message: str) -> None:
        self.x("INSERT INTO events(at,level,kind,message) VALUES(?,?,?,?)",
               (time.time(), level, kind, message[:2000]))
        self.commit()

    def stat(self, ats: str, field: str, n: int = 1) -> None:
        hour = int(time.time() // 3600)
        self.x(
            f"INSERT INTO poll_stats(hour,ats,{field}) VALUES(?,?,?) "
            f"ON CONFLICT(hour,ats) DO UPDATE SET {field}={field}+excluded.{field}",
            (hour, ats, n),
        )

    def backup(self, dest: Path) -> None:
        with self.lock:
            if dest.exists():
                dest.unlink()
            self.conn.execute("VACUUM INTO ?", (str(dest),))


# ATSes whose board names ignore capitalization (checked against each API: Workday's site name,
# Ashby's job board name and SmartRecruiters' company id all answer the same in any case). Links
# found in the wild use both, which used to track one board twice.
CASE_INSENSITIVE_ATS = ("workday", "ashby", "smartrecruiters")

# job state worth keeping when two copies of the same posting become one
_JOB_STATE = ("llm_state", "llm_attempts", "llm_next_try_at", "llm_verdict", "llm_score", "llm_json", "llm_at",
              "llm_error", "alert_state", "alert_reason", "description", "detail_state")


def merge_case_duplicates(conn: sqlite3.Connection) -> dict:
    """Merge boards tracked twice under different capitalizations into one (the active, oldest row).
    Jobs only the duplicate had move over (uid rewritten to the kept slug); jobs both had become one,
    keeping whichever copy carried the review/alert history; dup_of and notification links follow."""
    ats_in = f"ats IN {CASE_INSENSITIVE_ATS!r}"
    groups = conn.execute(
        f"SELECT ats, lower(slug) ls FROM companies WHERE {ats_in} GROUP BY ats, lower(slug) HAVING COUNT(*) > 1").fetchall()
    out = {"groups": len(groups), "boards_removed": 0, "jobs_moved": 0, "jobs_merged": 0, "candidates_removed": 0}
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute("CREATE TEMP TABLE IF NOT EXISTS _remap(old INTEGER PRIMARY KEY, new INTEGER)")
        conn.execute("DELETE FROM _remap")
        cols = ", ".join(_JOB_STATE)
        for ats, ls in groups:
            rows = conn.execute(
                "SELECT id, slug, name, website FROM companies WHERE ats=? AND lower(slug)=? "
                "ORDER BY status='active' DESC, id", (ats, ls)).fetchall()
            keep, kslug = rows[0][0], rows[0][1]
            kpre = f"{ats}:{kslug}:"
            kjobs = {uid[len(kpre):].lower(): jid for jid, uid in conn.execute(
                "SELECT id, uid FROM jobs WHERE company_id=?", (keep,))}
            for lid, lslug, lname, lsite in rows[1:]:
                lpre = f"{ats}:{lslug}:"
                for jid, uid, dup_of in conn.execute(
                        "SELECT id, uid, dup_of FROM jobs WHERE company_id=?", (lid,)).fetchall():
                    if not uid.startswith(lpre):
                        conn.execute("UPDATE jobs SET company_id=? WHERE id=?", (keep, jid))
                        continue
                    key = uid[len(lpre):]
                    twin = kjobs.get(key.lower())
                    if twin is None:
                        conn.execute("UPDATE jobs SET company_id=?, uid=? WHERE id=?", (keep, kpre + key, jid))
                        kjobs[key.lower()] = jid
                        out["jobs_moved"] += 1
                        continue
                    k = conn.execute("SELECT dup_of, llm_verdict, user_status FROM jobs WHERE id=?", (twin,)).fetchone()
                    l_ = conn.execute("SELECT llm_verdict, user_status FROM jobs WHERE id=?", (jid,)).fetchone()
                    if k[0] == jid or (k[1] is None and l_[0] is not None):
                        # the copy being dropped was the one reviewed/alerted: carry its history over
                        conn.execute(f"UPDATE jobs SET ({cols}) = (SELECT {cols} FROM jobs WHERE id=?) WHERE id=?",
                                     (jid, twin))
                    if k[0] == jid:
                        conn.execute("UPDATE jobs SET dup_of=?, dup_reason=(SELECT dup_reason FROM jobs WHERE id=?) "
                                     "WHERE id=?", (dup_of, jid, twin))
                    if l_[1] != "new" and k[2] == "new":
                        conn.execute("UPDATE jobs SET user_status=? WHERE id=?", (l_[1], twin))
                    conn.execute("UPDATE jobs SET first_seen=MIN(first_seen, (SELECT first_seen FROM jobs WHERE id=?)) "
                                 "WHERE id=?", (jid, twin))
                    conn.execute("INSERT INTO _remap(old, new) VALUES(?,?)", (jid, twin))
                    out["jobs_merged"] += 1
                conn.execute("UPDATE companies SET name=COALESCE(name, ?), website=COALESCE(website, ?) WHERE id=?",
                             (lname, lsite, keep))
                conn.execute("DELETE FROM companies WHERE id=?", (lid,))
                out["boards_removed"] += 1
        # links to the dropped copies now point at the kept ones
        conn.execute("UPDATE jobs SET dup_of=(SELECT new FROM _remap WHERE old=jobs.dup_of) "
                     "WHERE dup_of IN (SELECT old FROM _remap)")
        conn.execute("UPDATE notifications SET job_id=(SELECT new FROM _remap WHERE old=notifications.job_id) "
                     "WHERE job_id IN (SELECT old FROM _remap)")
        conn.execute("DELETE FROM jobs WHERE id IN (SELECT old FROM _remap)")
        conn.execute("UPDATE jobs SET dup_of=NULL, dup_reason=NULL WHERE dup_of=id")
        # queued candidates: keep one per board (one already found valid, else the oldest)
        cur = conn.execute(
            f"DELETE FROM candidates WHERE id IN (SELECT id FROM (SELECT id, ROW_NUMBER() OVER ("
            f"PARTITION BY ats, lower(slug) ORDER BY status='valid' DESC, id) rn FROM candidates WHERE {ats_in}) WHERE rn > 1)")
        out["candidates_removed"] = cur.rowcount
        conn.execute("DROP TABLE _remap")
        conn.execute("COMMIT")
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    if out["groups"]:
        logging.getLogger(__name__).warning("merged boards tracked twice under different capitalization: %s", out)
    return out


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=30000")
    conn.execute("PRAGMA foreign_keys=OFF")
    # autocommit mode (isolation_level=None); use explicit BEGIN for batches
    return conn
