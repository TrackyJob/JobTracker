import asyncio
from urllib.parse import parse_qs, urlparse

import pytest

from jobsearcher.boards import LinkedIn, query_plan
from jobsearcher.config import load_config


def card(jid: int, title: str = "Backend Engineer") -> str:
    return (f'<li><div data-entity-urn="urn:li:jobPosting:{jid}"><h3 class="base-search-card__title">{title}</h3>'
            f'<h4 class="base-search-card__subtitle"><a>Acme {jid}</a></h4>'
            f'<span class="job-search-card__location">United States</span>'
            f'<time datetime="2026-11-26">1 hour ago</time></div></li>')


class FakeNet:
    """Serves LinkedIn result pages of 10 from `results[query]` (a list of job ids, in any order)."""

    def __init__(self, results: dict[str, list[int]]):
        self.results, self.calls = results, []

    async def get(self, url, **kw):
        qs = parse_qs(urlparse(url).query)
        q, start = qs["keywords"][0], int(qs["start"][0])
        self.calls.append((q, start, qs["f_TPR"][0]))
        ids = self.results.get(q, [])[start:start + 10]   # guest pages are 10 cards

        class R:
            status = 200
            text = "".join(card(i) for i in ids)
        return R()


@pytest.fixture
def cfg():
    c = load_config()
    b = c.raw.setdefault("discovery", {}).setdefault("boards", {})
    b.update(queries=["Backend Engineer", "Platform Engineer", "SRE", "Cloud Engineer", "Kubernetes Engineer"],
             linkedin_always=["Backend Engineer", "Platform Engineer"], linkedin_sweep_minutes=10)
    return c


def test_query_plan_splits_pinned_from_rotating(cfg):
    assert query_plan(cfg, "linkedin") == (["Backend Engineer", "Platform Engineer"], ["SRE", "Cloud Engineer", "Kubernetes Engineer"])
    assert query_plan(cfg, "indeed")[0] == []


def test_every_run_has_pinned_queries_plus_one_rotating(cfg):
    li, net = LinkedIn(), FakeNet({})
    li.state = {}
    rotated = []
    for _ in range(4):
        asyncio.run(li.fetch(net, cfg))
        run = [c[0] for c in net.calls]
        net.calls.clear()
        assert run[:2] == ["Backend Engineer", "Platform Engineer"] and len(run) == 3
        rotated.append(run[2])
    assert rotated == ["SRE", "Cloud Engineer", "Kubernetes Engineer", "SRE"]


def test_walks_every_page_of_a_shuffled_window(cfg, monkeypatch):
    li = LinkedIn()
    li.state = {}
    backend = list(range(1000, 1035))            # 35 results: 4 pages, in no particular order
    net = FakeNet({"Backend Engineer": backend})
    res = asyncio.run(li.fetch(net, cfg))
    dev = [c for c in net.calls if c[0] == "Backend Engineer"]
    assert [c[1] for c in dev] == [0, 10, 20, 30] and {c[2] for c in dev} == {"r86400"}   # first run: 24h sweep
    assert len([j for j in res.jobs if int(j.ext_id) >= 1000]) == 35
    assert li.state["last_walk"]["Backend Engineer"]["complete"]

    # next minute: known jobs on page 1 no longer stop the walk; pinned queries do a 1h fast pass
    net.results["Backend Engineer"] = backend[:5] + [2001] + backend[5:]
    net.calls.clear()
    res = asyncio.run(li.fetch(net, cfg))
    dev = [c for c in net.calls if c[0] == "Backend Engineer"]
    assert [c[1] for c in dev] == [0, 10, 20, 30] and {c[2] for c in dev} == {"r3600"}
    assert "2001" in {j.ext_id for j in res.jobs}

    # sweep_minutes later: a sweep of everything since the last sweep plus the 3h margin
    t0 = li.state["sweep_at"]["Backend Engineer"]
    monkeypatch.setattr("jobsearcher.boards.time.time", lambda: t0 + 11 * 60)
    net.calls.clear()
    asyncio.run(li.fetch(net, cfg))
    tpr = {c[2] for c in net.calls if c[0] == "Backend Engineer"}
    assert tpr == {f"r{3 * 3600 + 11 * 60}"}


def test_sweep_that_hits_the_page_cap_still_counts(cfg, monkeypatch):
    li = LinkedIn()
    li.state = {}
    monkeypatch.setattr(LinkedIn, "MAX_PAGES", 2)
    net = FakeNet({"Backend Engineer": list(range(1000, 1050))})   # more than 2 pages
    asyncio.run(li.fetch(net, cfg))
    assert "Backend Engineer" in li.state["sweep_at"]
    net.calls.clear()
    asyncio.run(li.fetch(net, cfg))
    assert {c[2] for c in net.calls if c[0] == "Backend Engineer"} == {"r3600"}   # fast pass, not another 24h sweep


def test_each_query_walk_goes_to_the_live_log(cfg, monkeypatch):
    lines = []
    monkeypatch.setattr("jobsearcher.boards.emit", lambda kind, msg, *a, **kw: lines.append((kind, msg, kw)))
    li = LinkedIn()
    li.state = {}
    asyncio.run(li.fetch(FakeNet({"Backend Engineer": list(range(1000, 1023))}), cfg))
    dev = [m for k, m, kw in lines if kw.get("query") == "Backend Engineer"]
    assert len(dev) == 1 and dev[0].startswith("linkedin walk 'Backend Engineer' · deep 24h sweep, last 24h: 3 pages, 23 results")
    assert "all pages read" in dev[0] and all(k == "feed" for k, _, _ in lines)


def test_linkedin_has_its_own_loop(tmp_path, monkeypatch):
    """The shared feed loop skips LinkedIn; linkedin_step runs only LinkedIn."""
    from jobsearcher import boards, discovery
    from jobsearcher.aggregators import AggResult
    from jobsearcher.db import DB
    from jobsearcher.net import Net
    c = load_config()
    c.data_dir = tmp_path
    db = DB(tmp_path / "t.db")
    d = discovery.Discovery(c, db, Net(c, db))
    ran = []
    for agg in discovery.AGGREGATORS + discovery.BOARD_SOURCES:
        monkeypatch.setattr(agg, "enabled", lambda cfg: True)

        async def fake(net, cfg, name=agg.name):
            ran.append(name)
            return AggResult()
        monkeypatch.setattr(agg, "fetch", fake)
    asyncio.run(d.aggregators_step())
    assert "linkedin" not in ran and "dice" in ran
    ran.clear()
    asyncio.run(d.linkedin_step())
    assert ran == ["linkedin"]


def test_deep_24h_sweeps_are_staggered_one_per_run(cfg, monkeypatch):
    cfg.raw["discovery"]["boards"]["linkedin_deep_hours"] = 6
    li = LinkedIn()
    li.state = {}
    net = FakeNet({})
    clock = [1_800_000_000.0]
    monkeypatch.setattr("jobsearcher.boards.time.time", lambda: clock[0])

    def run():
        net.calls.clear()
        asyncio.run(li.fetch(net, cfg))
        return {q: li.state["last_walk"][q]["pass"] for q in ("Backend Engineer", "Platform Engineer")}

    assert run() == {"Backend Engineer": "deep", "Platform Engineer": "sweep"}   # first pinned query due now
    clock[0] += 60
    assert run() == {"Backend Engineer": "fast", "Platform Engineer": "fast"}
    clock[0] += 3 * 3600          # 2 pinned queries -> due times 3h apart
    assert run()["Platform Engineer"] == "deep"
    clock[0] += 3 * 3600
    assert run()["Backend Engineer"] == "deep"


def test_deep_sweep_reads_up_to_1000_results(cfg, monkeypatch):
    li = LinkedIn()
    li.state = {}
    net = FakeNet({"Backend Engineer": list(range(10_000, 11_200))})
    res = asyncio.run(li.fetch(net, cfg))
    assert max(c[1] for c in net.calls if c[0] == "Backend Engineer") == 990
    assert li.state["deep_at"]["Backend Engineer"]
    job = next(j for j in res.jobs if j.ext_id == "10000")
    assert job.extra["li_found"] == {"query": "Backend Engineer", "pass": "deep", "window_h": 24.0}


def test_each_walk_hands_its_jobs_over_before_the_next_query(cfg):
    li = LinkedIn()
    li.state = {}
    seen = []
    li.progress = lambda res, note: (seen.append((len(res.jobs), res.flushed, note)), setattr(res, "flushed", len(res.jobs)))
    net = FakeNet({"Backend Engineer": list(range(1000, 1012)), "Platform Engineer": list(range(2000, 2005))})
    res = asyncio.run(li.fetch(net, cfg))
    assert [s[:2] for s in seen] == [(12, 0), (17, 12), (17, 17)]   # after each of the 3 walks
    assert "walked 'Backend Engineer'" in seen[0][2] and res.flushed == 17


def test_run_feed_ingests_mid_run_and_marks_itself_alive(tmp_path, monkeypatch):
    """Jobs handed over mid-run land in the DB at once (not after the whole run), the heartbeat
    says 'running', and the end of the run doesn't ingest them a second time."""
    from jobsearcher import discovery
    from jobsearcher.aggregators import AggResult
    from jobsearcher.db import DB
    from jobsearcher.ats import RawJob
    from jobsearcher.net import Net
    c = load_config()
    c.data_dir = tmp_path
    db = DB(tmp_path / "t.db")
    d = discovery.Discovery(c, db, Net(c, db))
    li = next(a for a in discovery.BOARD_SOURCES if a.name == "linkedin")
    monkeypatch.setattr(li, "enabled", lambda cfg: True)
    mid = {}

    async def fake(net, cfg):
        res = AggResult()
        res.jobs.append(RawJob(ext_id="1", title="Backend Engineer", url="https://x/1", company_name="Acme"))
        li.progress(res, "walked 'Backend Engineer'")
        mid["jobs"] = db.one("SELECT COUNT(*) n FROM jobs")["n"]
        mid["hb"] = db.one("SELECT status FROM heartbeats WHERE name='agg:linkedin'")["status"]
        res.jobs.append(RawJob(ext_id="2", title="Platform Engineer", url="https://x/2", company_name="Beta"))
        return res
    monkeypatch.setattr(li, "fetch", fake)
    out = asyncio.run(d.linkedin_step())
    assert mid == {"jobs": 1, "hb": "running"}
    assert db.one("SELECT COUNT(*) n FROM jobs")["n"] == 2 and out["jobs"] == 2 and out["new"] == 2
    assert db.one("SELECT status FROM heartbeats WHERE name='agg:linkedin'")["status"] == "ok"
    assert li.progress is None
