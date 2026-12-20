import asyncio
import http.client
import json
import logging
import threading
import time
from http.server import ThreadingHTTPServer

import pandas as pd
import pytest

from jobsearcher.aggregators import AGG_HOST_KEY, AGGREGATORS, AggResult, Aggregator, effective_interval
from jobsearcher.boards import BOARD_SOURCES, JobSpySource
from jobsearcher.config import load_config
from jobsearcher.dashboard import Api, make_handler
from jobsearcher.db import DB
from jobsearcher.discovery import Discovery
from jobsearcher.net import FetchError, Net
from jobsearcher.proxy import ProxyPool


@pytest.fixture
def env(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    cfg.env.pop("PROXY_URL", None)
    cfg.discovery.setdefault("boards", {})["enabled"] = ["linkedin", "indeed", "glassdoor", "dice"]
    db = DB(tmp_path / "jobs.db")
    net = Net(cfg, db)
    return cfg, db, net


def _by_name(sources: list[dict]) -> dict[str, dict]:
    return {r["name"]: r for r in sources}


# ---------------------------------------------------------------------------
# Finding 1: effective_interval agreement & proxy budget sanity
# ---------------------------------------------------------------------------
def test_effective_interval_helper_and_dashboard_scheduler_agreement(env):
    cfg, db, net = env
    cfg.env["PROXY_URL"] = "http://user:pass@gw.example:7000"
    cfg.raw["proxy"]["groups"] = ["linkedin", "indeed", "glassdoor", "dice", "himalayas.app"]
    cfg.raw["proxy"]["rotation_seconds"] = {"linkedin": 60, "indeed": 300, "glassdoor": 240, "dice": 360, "himalayas": 900}

    pool = ProxyPool.from_config(cfg)
    api = Api(cfg)
    rows = _by_name(api.sources())

    for src in BOARD_SOURCES + AGGREGATORS:
        hkey = AGG_HOST_KEY.get(src.name, src.name)
        sched_proxied = pool.applies(src.name) or pool.applies(hkey)
        sched_interval = effective_interval(cfg, src, sched_proxied)
        assert rows[src.name]["interval"] == sched_interval

    # Unproxied falls back to agg.interval; scalar rotation_seconds applies when proxied
    dice = next(s for s in BOARD_SOURCES if s.name == "dice")
    assert effective_interval(cfg, dice, False) == float(dice.interval)
    assert effective_interval(cfg, dice, True) == 360.0
    cfg.raw["proxy"]["rotation_seconds"] = 45
    assert effective_interval(cfg, dice, True) == 45.0
    assert effective_interval(cfg, dice, False) == float(dice.interval)


# ---------------------------------------------------------------------------
# Finding 2: last_error suppressed on ok rows & cleared on aggregator success
# ---------------------------------------------------------------------------
def test_ok_source_hides_stale_errors_and_success_clears_last_error(env, monkeypatch):
    cfg, db, net = env
    now = time.time()

    # Stale error in host_state + old cursor error should NOT surface when status == "ok"
    db.x(
        "INSERT INTO host_state(host,circuit,open_until,requests,errors,throttled,last_error,updated_at) "
        "VALUES('himalayas.app','closed',NULL,5,1,0,'old HTTP 500',?)",
        (now,),
    )
    db.cursor_set("agg:himalayas", {"at": now - 10, "ok_at": now - 10, "fails": 0, "last_error": "stale err"})
    db.heartbeat("agg:himalayas", "ok", "10 jobs")
    row = _by_name(Api(cfg).sources())["himalayas"]
    assert row["status"] == "ok"
    assert row["last_error"] is None

    # Failing source DOES surface last_error, then succeeding clears it in the cursor
    class FlakyAgg(Aggregator):
        name = "himalayas"
        interval = 3600
        should_fail = True

        async def fetch(self, net, cfg):
            if self.should_fail:
                raise FetchError("boom 503", 503)
            return AggResult()

    agg = FlakyAgg()
    monkeypatch.setattr("jobsearcher.discovery.AGGREGATORS", [agg])
    monkeypatch.setattr("jobsearcher.discovery.BOARD_SOURCES", [])
    db.x("DELETE FROM cursors WHERE key='agg:himalayas'")

    disc = Discovery(cfg, db, net)
    asyncio.run(disc.aggregators_step())
    st_fail = db.cursor_get("agg:himalayas")
    assert st_fail["fails"] == 1 and "boom 503" in st_fail["last_error"]
    row_fail = _by_name(Api(cfg).sources())["himalayas"]
    assert row_fail["status"] == "failing" and "boom 503" in (row_fail["last_error"] or "")

    # Force due again and succeed
    st_fail["at"] = 0
    db.cursor_set("agg:himalayas", st_fail)
    agg.should_fail = False
    asyncio.run(disc.aggregators_step())
    st_ok = db.cursor_get("agg:himalayas")
    assert st_ok["fails"] == 0 and st_ok["last_error"] is None
    row_ok = _by_name(Api(cfg).sources())["himalayas"]
    assert row_ok["status"] == "ok" and row_ok["last_error"] is None


# ---------------------------------------------------------------------------
# Finding 3: JobSpy error capture turns silent 0-row errors into FetchError
# ---------------------------------------------------------------------------
def test_jobspy_logged_error_with_zero_rows_raises_and_records_failure(env, monkeypatch):
    cfg, db, net = env
    import jobspy

    def fake_scrape_error(**kwargs):
        logging.getLogger("jobspy.indeed").error("response status code 403 (blocked: use a proxy)")
        return pd.DataFrame()

    monkeypatch.setattr(jobspy, "scrape_jobs", fake_scrape_error)
    src = JobSpySource("indeed", "indeed", 240, 5.0)
    src.state = {}
    with pytest.raises(FetchError, match="403"):
        asyncio.run(src.fetch(net, cfg))

    # End-to-end via aggregators_step: recorded as failing, NOT ok
    monkeypatch.setattr("jobsearcher.discovery.AGGREGATORS", [])
    monkeypatch.setattr("jobsearcher.discovery.BOARD_SOURCES", [src])
    disc = Discovery(cfg, db, net)
    asyncio.run(disc.aggregators_step())
    st = db.cursor_get("agg:indeed")
    hb = db.one("SELECT status, detail FROM heartbeats WHERE name='agg:indeed'")
    assert st["fails"] == 1 and "403" in st["last_error"]
    assert hb["status"] == "error"


def test_jobspy_zero_rows_without_error_succeeds_and_partial_rows_kept(env, monkeypatch):
    cfg, db, net = env
    import jobspy

    # Legitimate 0 rows, no error logged -> no exception
    monkeypatch.setattr(jobspy, "scrape_jobs", lambda **kwargs: pd.DataFrame())
    src = JobSpySource("indeed", "indeed", 240, 5.0)
    src.state = {}
    res = asyncio.run(src.fetch(net, cfg))
    assert res.jobs == []

    # Error logged on later page, but rows > 0 -> keep rows, do not raise
    def fake_partial(**kwargs):
        logging.getLogger("jobspy.indeed").error("page 2 failed")
        return pd.DataFrame([{
            "id": "j1", "title": "Backend Engineer", "job_url": "https://indeed.com/view/1",
            "location": "Remote", "is_remote": True, "company": "Acme",
        }])

    monkeypatch.setattr(jobspy, "scrape_jobs", fake_partial)
    src.state = {}
    res2 = asyncio.run(src.fetch(net, cfg))
    assert len(res2.jobs) == 1 and res2.jobs[0].ext_id == "j1"

    # Exception raised directly by scrape_jobs -> raises FetchError (not swallowed)
    def fake_boom(**kwargs):
        raise RuntimeError("tls reset")

    monkeypatch.setattr(jobspy, "scrape_jobs", fake_boom)
    src.state = {}
    with pytest.raises(FetchError, match="tls reset"):
        asyncio.run(src.fetch(net, cfg))


# ---------------------------------------------------------------------------
# Finding 4: Governor.open_circuit marks state dirty and persists to host_state
# ---------------------------------------------------------------------------
def test_open_circuit_marks_dirty_persists_and_shows_paused(env):
    cfg, db, net = env
    g = net.gov("dice")
    g.dirty = False
    g.open_circuit(1800, "HTTP 403")
    assert g.dirty is True

    net.persist()
    hs = db.one("SELECT circuit, open_until, last_error FROM host_state WHERE host='dice'")
    assert hs is not None and hs["circuit"] == "open" and hs["open_until"] > time.time()
    assert "HTTP 403" in hs["last_error"]

    row = _by_name(Api(cfg).sources())["dice"]
    assert row["status"] == "paused"
    assert row["paused_until"] == hs["open_until"]
    assert "HTTP 403" in (row["last_error"] or "")


# ---------------------------------------------------------------------------
# Finding 6: last_run / next_run across failure, paused, waiting, and ok
# ---------------------------------------------------------------------------
def test_last_run_and_next_run_across_states(env, monkeypatch):
    cfg, db, net = env
    now = time.time()

    # 1. Waiting (never run, enabled) -> last_run None, next_run ~now
    rows = _by_name(Api(cfg).sources())
    assert rows["remotive"]["status"] == "waiting"
    assert rows["remotive"]["last_run"] is None
    assert abs(rows["remotive"]["next_run"] - now) < 5

    # 2. Failure with backdated st["at"]: last_run uses real attempt_at, next_run uses st["at"] + interval
    db.cursor_set("agg:himalayas", {
        "at": now - 3000,         # backdated anchor so retry is in 600s
        "ok_at": now - 7200,
        "attempt_at": now - 5,
        "fails": 1,
        "last_error": "HTTP 502",
    })
    db.heartbeat("agg:himalayas", "error", "HTTP 502")
    him = _by_name(Api(cfg).sources())["himalayas"]
    assert him["status"] == "failing"
    assert abs(him["last_run"] - now) < 10             # NOT now - 3000
    assert abs(him["next_run"] - (now + 600)) < 10

    # 3. Paused (even when never run before!) -> next_run respects paused_until
    pause_to = now + 2400
    db.x(
        "INSERT INTO host_state(host,circuit,open_until,last_error,updated_at) "
        "VALUES('jobicy.com','open',?,'circuit open',?)",
        (pause_to, now),
    )
    jobicy = _by_name(Api(cfg).sources())["jobicy"]
    assert jobicy["status"] == "paused"
    assert jobicy["next_run"] == pytest.approx(pause_to, abs=1)

    # 4. Healthy ok row with heartbeat a few ms after ok_at -> last_run snaps to last_ok
    ok_ts = now - 30
    db.cursor_set("agg:remoteok", {"at": ok_ts, "ok_at": ok_ts, "fails": 0, "last_error": None})
    db.x("INSERT OR REPLACE INTO heartbeats(name,at,status,detail) VALUES('agg:remoteok',?,'ok','ok')", (ok_ts + 0.005,))
    rok = _by_name(Api(cfg).sources())["remoteok"]
    assert rok["status"] == "ok"
    assert rok["last_run"] == rok["last_ok"]

    # 5. Proxied source failure backdates against effective_interval (not agg.interval)
    cfg.env["PROXY_URL"] = "http://user:pass@gw.example:7000"
    cfg.raw["proxy"]["groups"] = ["dice"]
    cfg.raw["proxy"]["rotation_seconds"] = {"dice": 360}
    net_p = Net(cfg, db)

    class FailDice(Aggregator):
        name = "dice"
        interval = 900

        async def fetch(self, net, cfg):
            raise FetchError("HTTP 500", 500)

    monkeypatch.setattr("jobsearcher.discovery.AGGREGATORS", [])
    monkeypatch.setattr("jobsearcher.discovery.BOARD_SOURCES", [FailDice()])
    asyncio.run(Discovery(cfg, db, net_p).aggregators_step())
    st_dice = db.cursor_get("agg:dice")
    # next retry must be ~now + 360, never <= now
    assert st_dice["at"] + 360 >= time.time() + 350


# ---------------------------------------------------------------------------
# Finding 8: POST /api/boards rejects falsy non-string url with 400
# ---------------------------------------------------------------------------
@pytest.mark.parametrize("bad_url", [[], {}, 0, False, 42])
def test_post_boards_rejects_non_string_url(env, bad_url):
    cfg, db, _ = env
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(cfg)))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        payload = json.dumps({"url": bad_url}).encode()
        conn.request("POST", "/api/boards", body=payload, headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        body = json.loads(resp.read())
        assert resp.status == 400
        assert "string" in body.get("error", "").lower()
    finally:
        srv.shutdown()
        srv.server_close()


def test_post_boards_accepts_omitted_and_valid_string(env):
    cfg, db, _ = env
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(cfg)))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
        for body_obj, expect in [
            ({}, []),                                                    # omitted url = nothing to add
            ({"url": "https://boards.greenhouse.io/acme"}, ["greenhouse/acme"]),
        ]:
            conn.request("POST", "/api/boards", body=json.dumps(body_obj).encode(), headers={"Content-Type": "application/json"})
            resp = conn.getresponse()
            data = json.loads(resp.read())
            assert resp.status == 200
            assert data["found"] == expect
        # an explicit null is invalid input (council R5), unlike an omitted field
        conn.request("POST", "/api/boards", body=json.dumps({"url": None}).encode(), headers={"Content-Type": "application/json"})
        resp = conn.getresponse()
        resp.read()
        assert resp.status == 400
    finally:
        srv.shutdown()
        srv.server_close()


def test_linkedin_first_page_failure_is_not_a_silent_ok():
    """Council R5: a LinkedIn failure before any results must raise (recorded as a failure), not return empty."""
    import asyncio
    from jobsearcher.boards import LinkedIn
    from jobsearcher.config import load_config
    from jobsearcher.net import FetchError

    class FailingNet:
        async def get(self, *a, **k):
            raise FetchError("HTTP 500", 500)

    cfg = load_config()
    li = LinkedIn()
    li.state = {"qi": 0}
    try:
        asyncio.run(li.fetch(FailingNet(), cfg))
    except FetchError:
        return
    raise AssertionError("LinkedIn.fetch swallowed a first-page failure")


def test_client_hangup_is_silent(env, caplog):
    """A browser that disconnects mid-response must not produce a traceback (was: BrokenPipeError spam)."""
    import socket
    cfg, db, _ = env
    srv = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(Api(cfg)))
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        with caplog.at_level("ERROR", logger="dashboard"):
            for _ in range(5):
                s = socket.create_connection(("127.0.0.1", port))
                s.sendall(b"GET /api/summary HTTP/1.1\r\nHost: 127.0.0.1\r\n\r\n")
                s.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, b"\x01\x00\x00\x00\x00\x00\x00\x00")
                s.close()   # hang up with RST before the response is read
            time.sleep(1.0)
        assert not [r for r in caplog.records if "Broken pipe" in str(r.exc_info) or "BrokenPipe" in r.getMessage()]
    finally:
        srv.shutdown()
        srv.server_close()


def test_dashboard_applied_leaves_queue_and_alerts_expire_after_24h(env):
    cfg, db, _ = env
    now = time.time()
    rows = [
        ("fresh_new", "good", "sent", "new", now - 3600),
        ("fresh_applied", "good", "sent", "applied", now - 3600),
        ("stale_alert", "strong", "sent", "new", now - 90000),
        ("hold_new", "conditional", "suppressed", "new", now - 3600),
        ("hold_applied", "conditional", "suppressed", "applied", now - 3600),
    ]
    for uid, verdict, alert_st, user_st, seen in rows:
        db.x(
            "INSERT INTO jobs(uid,source,company_name,ext_id,title,url,first_seen,last_seen,match,role_match,"
            "llm_state,llm_verdict,alert_state,user_status) VALUES(?,?,?,?,?,?,?,?,1,1,'done',?,?,?)",
            (uid, "greenhouse", "Acme", uid, f"Role {uid}", "https://x", seen, seen, verdict, alert_st, user_st),
        )
    api = Api(cfg)
    s = api.summary({})
    assert s["view_counts"]["alerts"] == 1
    assert s["view_counts"]["holds"] == 1
    assert s["view_counts"]["saved"] == 2

    alerts = api.jobs({"view": "alerts"})
    assert [x["title"] for x in alerts["items"]] == ["Role fresh_new"]
    holds = api.jobs({"view": "holds"})
    assert [x["title"] for x in holds["items"]] == ["Role hold_new"]
    saved = api.jobs({"view": "saved"})
    assert {x["title"] for x in saved["items"]} == {"Role fresh_applied", "Role hold_applied"}


def test_dashboard_filters_hourly_contracts_by_default_and_toggles(env):
    from jobsearcher.dashboard import is_hourly_contract
    cfg, db, _ = env
    now = time.time()

    # unit checks on the classifier
    assert is_hourly_contract(158080, "$76/hr on W2", json.dumps({"employment_type": "contract", "salary": "$76/hr on W2"}), "{}") == 1
    assert is_hourly_contract(None, "80 - 85", json.dumps({"employment_type": "12-month W2 contract", "salary": "80 - 85"}), json.dumps({"employment_type": "Contract"})) == 1
    assert is_hourly_contract(160000, "$120,000 - $160,000", json.dumps({"employment_type": "contract", "salary": "$120,000 - $160,000"}), "{}") == 0
    assert is_hourly_contract(None, None, json.dumps({"employment_type": "contract", "salary": "unlisted"}), "{}") == 0
    assert is_hourly_contract(150000, "$140,000 - $150,000", json.dumps({"employment_type": "full-time", "salary": "$140,000 - $150,000"}), "{}") == 0

    rows = [
        ("fte", 150000, "$140,000 - $150,000", {"employment_type": "full-time", "salary": "$140,000 - $150,000"}, {}),
        ("hourly_w2", 158080, "$76/hr on W2", {"employment_type": "contract", "salary": "$76/hr on W2"}, {"criteria": {"Employment type": "Contract"}}),
        ("dice_bare", None, "80 - 85", {"employment_type": "12-month W2 contract", "salary": "80 - 85"}, {"employment_type": "Contract"}),
        ("salaried_contract", 160000, "$120,000 - $160,000", {"employment_type": "contract", "salary": "$120,000 - $160,000"}, {}),
    ]
    for uid, smax, stxt, lj, ex in rows:
        db.x(
            "INSERT INTO jobs(uid,source,company_name,ext_id,title,url,first_seen,last_seen,salary_max,salary_text,"
            "extra,match,role_match,llm_state,llm_verdict,llm_json,alert_state,user_status) "
            "VALUES(?,?,?,?,?,?,?,?,?,?,?,1,1,'done','good',?,'sent','new')",
            (uid, "linkedin", "Acme", uid, f"Role {uid}", "https://x", now - 600, now - 600, smax, stxt,
             json.dumps(ex), json.dumps(lj)),
        )
    api = Api(cfg)
    assert api.summary({})["view_counts"]["alerts"] == 2
    default_titles = {x["title"] for x in api.jobs({"view": "alerts"})["items"]}
    assert default_titles == {"Role fte", "Role salaried_contract"}
    with_hourly_titles = {x["title"] for x in api.jobs({"view": "alerts", "hide_hourly_contract": "0"})["items"]}
    assert with_hourly_titles == {"Role fte", "Role salaried_contract", "Role hourly_w2", "Role dice_bare"}


def test_dashboard_flags_agency_roles_and_optional_direct_only_filter(env):
    cfg, db, _ = env
    now = time.time()
    db.x(
        "INSERT INTO jobs(uid,source,company_name,ext_id,title,url,description,first_seen,last_seen,"
        "match,role_match,llm_state,llm_verdict,llm_score,llm_json,alert_state,user_status) "
        "VALUES('dir','greenhouse','DirectCo','d1','Sr Backend','https://x','Direct company role',?,?,1,1,'done','strong',92,?,'sent','new')",
        (now - 600, now - 600, json.dumps({"looks_like_copy_or_agency": False, "fit_score": 92})),
    )
    db.x(
        "INSERT INTO jobs(uid,source,company_name,ext_id,title,url,description,first_seen,last_seen,"
        "match,role_match,llm_state,llm_verdict,llm_score,llm_json,alert_state,user_status) "
        "VALUES('ag1','dice','Tekniforce','a1','Sr Backend Agency','https://x','Full-time permanent hire position with our client in Raleigh North Carolina.',?,?,1,1,'done','good',74,?,'sent','new')",
        (now - 500, now - 500, json.dumps({"looks_like_copy_or_agency": True, "fit_score": 74, "agency_penalty": 10})),
    )
    api = Api(cfg)
    # Agency roles are still included by default, just flagged via is_agency=1
    all_alerts = api.jobs({"view": "alerts"})["items"]
    by_title = {x["title"]: x for x in all_alerts}
    assert set(by_title) == {"Sr Backend", "Sr Backend Agency"}
    assert by_title["Sr Backend"]["is_agency"] == 0
    assert by_title["Sr Backend Agency"]["is_agency"] == 1
    # Optional direct_only=1 hides agency roles
    direct = api.jobs({"view": "alerts", "direct_only": "1"})["items"]
    assert [x["title"] for x in direct] == ["Sr Backend"]
    # Optional work_context filter narrows by role/org model
    db.x("UPDATE jobs SET llm_json=? WHERE uid='dir'",
         (json.dumps({"looks_like_copy_or_agency": False, "fit_score": 92, "work_context": "product_platform",
                      "work_context_note": "B2B SaaS platform"}),))
    db.x("UPDATE jobs SET llm_json=? WHERE uid='ag1'",
         (json.dumps({"looks_like_copy_or_agency": True, "fit_score": 74, "agency_penalty": 10,
                      "work_context": "consultancy", "work_context_note": "Client cloud delivery"}),))
    assert [x["title"] for x in api.jobs({"view": "alerts", "work_context": "product_platform"})["items"]] == ["Sr Backend"]
    assert [x["title"] for x in api.jobs({"view": "alerts", "work_context": "consultancy"})["items"]] == ["Sr Backend Agency"]
