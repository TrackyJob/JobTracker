import time

import pytest

from jobsearcher.config import load_config
from jobsearcher.dashboard import Api, BadRequest
from jobsearcher.db import DB


@pytest.fixture
def api(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    db = DB(cfg.db_path)
    now = time.time()
    rows = [  # uid, source, role_match, match, llm_state, verdict, score, alert_state, user_status, first_seen
        ("a", "linkedin", 1, 1, "done", "strong", 92, "sent", "applied", now - 3600),
        ("b", "linkedin", 1, 1, "done", "reject", 10, "none", "new", now - 3600),
        ("c", "greenhouse", 1, 0, None, None, None, "none", "new", now - 86400 * 2),
        ("d", "greenhouse", 0, 0, None, None, None, "none", "new", now - 86400 * 60),
    ]
    for uid, src, role, m, st, v, sc, al, us, fs in rows:
        db.x("INSERT INTO jobs(uid,source,company_name,ext_id,title,url,first_seen,last_seen,role_match,match,"
             "llm_state,llm_verdict,llm_score,llm_at,alert_state,user_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
             (uid, src, "Acme", uid, "Backend", "https://x", fs, fs, role, m, st, v, sc, fs if st else None, al, us))
    db.x("INSERT INTO notifications(kind,job_id,payload,created_at,status,sent_at) "
         "SELECT 'job', id, '{}', first_seen, 'sent', first_seen+30 FROM jobs WHERE uid='a'")
    db.x("INSERT INTO notifications(kind,job_id,payload,created_at,status,sent_at) "
         "SELECT 'hold', id, '{}', first_seen, 'sent', first_seen+30 FROM jobs WHERE uid='b'")
    return Api(cfg)


def test_stats_window_funnel_and_sources(api):
    s = api.stats({"days": "30"})
    t = s["totals"]
    assert (t["found"], t["role"], t["matched"], t["reviewed"], t["good"], t["alerted"], t["applied"]) == (3, 3, 2, 2, 1, 1, 1)
    assert t["all_jobs"] == 4  # all-time count ignores the window
    assert {r["source"]: r["found"] for r in s["sources"]} == {"linkedin": 2, "greenhouse": 1}
    assert {v["v"]: v["n"] for v in s["verdicts"]} == {"strong": 1, "reject": 1}
    assert t["alerts_by_verdict"] == {"strong": 1}
    assert s["latency"]["seen_to_alert_s"] == pytest.approx(30, abs=1)
    assert sum(d["found"] for d in s["daily"]) == 3 and sum(d["alerted"] for d in s["daily"]) == 1
    assert api.stats({"days": "0"})["totals"]["found"] == 4


def test_stats_rejects_odd_windows_and_summary_counts_all_jobs(api):
    with pytest.raises(BadRequest):
        api.stats({"days": "13"})
    assert api.summary({})["total_jobs"] == 4
