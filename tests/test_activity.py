import json
import logging
import time

import pytest

from jobsearcher import activity
from jobsearcher.ats import RawJob
from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.ingest import queue_alert, upsert_jobs


@pytest.fixture
def stream(tmp_path, monkeypatch):
    """A fresh activity stream in tmp_path (the module keeps global state, so reset it around each test)."""
    log = logging.getLogger("activity")
    old = list(log.handlers)
    root_old = list(logging.getLogger().handlers)
    monkeypatch.setattr(activity, "_path", None)
    path = tmp_path / "activity.log"
    activity.setup(path, max_bytes=4000, backups=2)
    yield path
    for h in log.handlers:
        if h not in old:
            h.close()
    log.handlers[:] = old
    logging.getLogger().handlers[:] = root_old
    activity._path = None


def _recs(path):
    return [json.loads(x) for x in path.read_text().splitlines()]


def test_emit_and_read_since_incremental(stream):
    activity.emit("poll", "greenhouse/acme 3 jobs", res="ok", n=3, skipme=None)
    recs, cur = activity.read_since(stream, None)
    assert [r["m"] for r in recs] == ["greenhouse/acme 3 jobs"]
    assert recs[0]["k"] == "poll" and recs[0]["n"] == 3 and "skipme" not in recs[0]
    assert activity.read_since(stream, cur)[0] == []
    activity.emit("review", "x: STRONG 90/100", "ok")
    recs, cur2 = activity.read_since(stream, cur)
    assert [r["k"] for r in recs] == ["review"] and cur2["pos"] > cur["pos"]


def test_read_since_survives_rotation(stream):
    activity.emit("poll", "first")
    _, cur = activity.read_since(stream, None)
    for i in range(80):  # well past max_bytes=4000: rotates
        activity.emit("poll", f"line {i:03d} " + "x" * 40)
    recs, cur2 = activity.read_since(stream, cur)
    assert recs, "reader must pick up the new file after rotation"
    assert recs[-1]["m"].startswith("line 079")


def test_read_since_ignores_half_written_line(stream):
    activity.emit("poll", "complete")
    with open(stream, "a") as f:
        f.write('{"t": 1, "k": "poll", "m": "half')
    recs, cur = activity.read_since(stream, None)
    assert [r["m"] for r in recs] == ["complete"]
    with open(stream, "a") as f:
        f.write(' done"}\n')
    recs, _ = activity.read_since(stream, cur)
    assert [r["m"] for r in recs] == ["half done"]


def test_warnings_from_other_loggers_are_mirrored(stream):
    logging.getLogger("net").warning("circuit open for %s", "web:example.com")
    logging.getLogger("net").info("not mirrored")
    recs = _recs(stream)
    assert len(recs) == 1 and recs[0]["k"] == "log" and recs[0]["lv"] == "warn"
    assert "circuit open for web:example.com" in recs[0]["m"]


def test_new_jobs_and_alerts_are_logged(stream, tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    cfg.env["ANTHROPIC_API_KEY"] = "test"
    db = DB(tmp_path / "t.db")
    now = time.time()
    jobs = [
        RawJob(ext_id="1", url="https://x/1", title="Senior Backend Engineer", location="Remote - US", remote=True, posted_at=now - 3600,
               description="AWS, Terraform, Kubernetes. " * 40),
        RawJob(ext_id="2", url="https://x/2", title="Backend Developer", location="London, UK", remote=False, posted_at=now - 3600),
        RawJob(ext_id="3", url="https://x/3", title="Account Executive", location="Remote - US", remote=True, posted_at=now - 3600),
    ]
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=jobs, company_id=None, company_name="Acme",
                ckey="acme", baseline_done=True, complete=False, now=now)
    recs = [r for r in _recs(stream) if r["k"] == "job"]
    msgs = " | ".join(r["m"] for r in recs)
    assert len(recs) == 2, msgs  # the non-Backend title is not logged line-by-line
    match = next(r for r in recs if "Senior Backend" in r["m"])
    assert match["lv"] == "ok" and match["m"].startswith("NEW MATCH") and "Sonnet" in match["m"]
    other = next(r for r in recs if "Backend Developer" in r["m"])
    assert "filtered out" in other["m"]

    jid = db.val("SELECT id FROM jobs WHERE ext_id='1'")
    queue_alert(db, jid, {"mode": "llm"})
    alerts = [r for r in _recs(stream) if r["k"] == "alert"]
    assert len(alerts) == 1 and "Senior Backend Engineer @ Acme" in alerts[0]["m"]
    queue_alert(db, jid, {"mode": "llm"})  # already pending: no second line
    assert len([r for r in _recs(stream) if r["k"] == "alert"]) == 1


def test_emit_is_noop_without_setup(tmp_path, monkeypatch):
    monkeypatch.setattr(activity, "_path", None)
    activity.emit("poll", "nothing")  # must not raise or write anywhere
    assert not activity.enabled()
