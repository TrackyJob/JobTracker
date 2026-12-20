"""Live activity stream: one JSON line per thing the service does (board polls, feed fetches,
prefilter decisions, detail fetches, Sonnet reviews, alerts, discovery), in data/activity.log.

The dashboard's Live tab and `python -m jobsearcher tail` read this file. Only the `run`
service writes it (it holds the instance lock), so rotation never races another writer.

Record fields: t (unix time), k (kind), lv (info/ok/warn/error), m (one-line message),
plus optional structured fields (ats, slug, job, ms, ...)."""
from __future__ import annotations

import json
import logging
import logging.handlers
import time
from pathlib import Path

KINDS = ("poll", "feed", "job", "detail", "review", "alert", "discover", "loop", "log")

_log = logging.getLogger("activity")
_log.propagate = False
_path: Path | None = None


class _Mirror(logging.Handler):
    """Copies warnings/errors from the regular loggers into the stream, so the live view
    shows everything that goes wrong without a second window on job-searcher.log."""

    def emit(self, record: logging.LogRecord) -> None:
        if record.name == "activity":
            return
        try:
            msg = record.getMessage()
        except Exception:  # noqa: BLE001 - a bad log call must not break logging
            msg = str(record.msg)
        if record.exc_info and record.exc_info[1] is not None:
            e = record.exc_info[1]
            msg = f"{msg} [{type(e).__name__}: {e}]"
        emit("log", f"{record.name}: {msg.splitlines()[0] if msg else ''}"[:600],
             "error" if record.levelno >= logging.ERROR else "warn")


def setup(path: Path, max_bytes: int = 20_000_000, backups: int = 3) -> None:
    global _path
    if _path is not None:
        return
    _path = Path(path)
    h = logging.handlers.RotatingFileHandler(_path, maxBytes=max_bytes, backupCount=backups, encoding="utf-8")
    h.setFormatter(logging.Formatter("%(message)s"))
    _log.addHandler(h)
    _log.setLevel(logging.INFO)
    logging.getLogger().addHandler(_Mirror(level=logging.WARNING))


def enabled() -> bool:
    return _path is not None


def emit(kind: str, msg: str, level: str = "info", **fields) -> None:
    if _path is None:
        return
    rec = {"t": round(time.time(), 3), "k": kind, "lv": level, "m": msg}
    for k, v in fields.items():
        if v is not None:
            rec[k] = v
    try:
        _log.info(json.dumps(rec, default=str, ensure_ascii=False))
    except Exception:  # noqa: BLE001 - activity logging is best-effort, never fatal
        pass


def job_label(title: str | None, company: str | None) -> str:
    t = (title or "?").strip()
    return f"{t[:90]} @ {company.strip()[:60]}" if company else t[:90]


def next_step(r) -> str:
    """Where a job went after evaluate(): for the activity stream."""
    keys = r.keys()
    if not r["match"]:
        return f"filtered out: {r['match_reasons'] or 'prefilter'}"[:200]
    if "dup_reason" in keys and r["dup_reason"]:
        return f"duplicate: {r['dup_reason']}"[:200]
    if r["llm_state"] == "pending":
        return "queued for Sonnet review"
    if "llm_error" in keys and (r["llm_error"] or "").startswith("not reviewed: no full description"):
        return "held: no full description found (not reviewed)"
    if r["alert_state"] == "pending":
        return "alert queued"
    if r["alert_state"] == "suppressed":
        return f"no alert: {r['alert_reason'] or 'suppressed'}"[:200]
    if "fresh" in keys and not r["fresh"]:
        return "passes, but older than fresh_hours: dashboard only"
    return "passes prefilter"


# --------------------------------------------------------------------------- reading
def read_since(path: Path, cursor: dict | None, limit: int = 500, tail_bytes: int = 200_000) -> tuple[list[dict], dict]:
    """Return (records, new_cursor). cursor = {"ino": inode, "pos": byte offset} from the last call;
    None means "start near the end". Survives rotation: a new inode or a shrunken file restarts at 0."""
    path = Path(path)
    try:
        st = path.stat()
    except FileNotFoundError:
        return [], {"ino": 0, "pos": 0}
    ino, size = st.st_ino, st.st_size
    if not cursor or cursor.get("ino") != ino or int(cursor.get("pos", 0)) > size:
        pos = max(0, size - tail_bytes) if not cursor else 0
        skip_partial = pos > 0
    else:
        pos, skip_partial = int(cursor["pos"]), False
    out: list[dict] = []
    with open(path, "rb") as f:
        f.seek(pos)
        if skip_partial:
            f.readline()
            pos = f.tell()
        while True:
            line = f.readline()
            if not line:
                break
            if not line.endswith(b"\n"):
                break  # half-written line: pick it up next time
            pos = f.tell()
            try:
                out.append(json.loads(line))
            except ValueError:
                continue
    if len(out) > limit:
        out = out[-limit:]
    return out, {"ino": ino, "pos": pos}
