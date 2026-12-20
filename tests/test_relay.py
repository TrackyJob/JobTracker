import asyncio
import json
import time

import pytest

from jobsearcher import relay
from jobsearcher.ats import Board, RawJob
from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.ingest import HELD, evaluate, upsert_jobs
from jobsearcher.net import FetchError

FULL = "We run AWS with Terraform and Kubernetes. This role is fully remote in the United States. " * 12
SNIPPET = "About the Role: Acme is hiring a Backend Engineer to own our cloud. You will"


@pytest.fixture
def cfg(tmp_path):
    c = load_config()
    c.data_dir = tmp_path
    c.raw["llm"] = dict(c.raw.get("llm", {}), backend="api")
    c.env["ANTHROPIC_API_KEY"] = "test"
    return c


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def relayed(db, cfg, desc=SNIPPET, source="dice", extra=None, title="Backend Engineer"):
    now = time.time()
    upsert_jobs(db, cfg, source=source, scope="acme", company_id=None, company_name="Acme", ckey="acme",
                baseline_done=True, complete=False, now=now,
                jobs=[RawJob(ext_id="z1", title=title, url="https://www.ziprecruiter.com/c/Acme/Job/x?jid=1",
                             location="Remote (USA)", remote=True, workplace="remote", posted_at=now - 3600,
                             description=desc, extra=extra or {})])
    return db.one("SELECT * FROM jobs WHERE ext_id='z1'")


def test_snippet_is_fetched_not_reviewed(db, cfg):
    j = relayed(db, cfg)
    assert j["detail_state"] == "pending" and j["llm_state"] is None


def test_full_relayed_description_goes_straight_to_review(db, cfg):
    j = relayed(db, cfg, desc=FULL)
    assert j["detail_state"] == "done" and j["llm_state"] == "pending"


def test_no_full_description_found_is_held(db, cfg):
    j = relayed(db, cfg)
    db.x("UPDATE jobs SET detail_state='failed' WHERE id=?", (j["id"],))
    evaluate(db, cfg, j["id"])
    j = db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
    assert j["llm_state"] is None and j["llm_error"] == HELD and j["match"] == 1


def test_short_employer_posting_is_still_reviewed(db, cfg):
    now = time.time()
    db.x("INSERT INTO companies(ats,slug,name,company_key,status,tier) VALUES('greenhouse','acme','Acme','acme','active','hot')")
    cid = db.val("SELECT id FROM companies")
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", company_id=cid, company_name="Acme", ckey="acme",
                baseline_done=True, complete=False, now=now,
                jobs=[RawJob(ext_id="g1", title="Backend Engineer", url="https://x/1", location="Remote - US", remote=True,
                             workplace="remote", posted_at=now - 3600, description="Short but real: AWS, Terraform. Remote.")])
    j = db.one("SELECT * FROM jobs WHERE ext_id='g1'")
    assert j["detail_state"] == "done" and j["llm_state"] == "pending"


def test_own_copy_from_polled_employer_board(db, cfg):
    j = relayed(db, cfg)
    db.x("INSERT INTO companies(ats,slug,name,company_key,status,tier) VALUES('greenhouse','acme','Acme','acme','active','hot')")
    cid = db.val("SELECT id FROM companies")
    db.x("INSERT INTO jobs(uid,source,company_id,company_name,company_key,ext_id,title,location,url,first_seen,last_seen,description,remote) "
         "VALUES('gh:acme:9','greenhouse',?,'Acme','acme','9','Backend Engineer (Remote)','Remote','https://boards.greenhouse.io/acme/jobs/9',?,?,?,1)",
         (cid, time.time(), time.time(), FULL))
    d = asyncio.run(relay.relay_detail(db, None, cfg, j))
    assert d["description"] == FULL and d["direct_url"].endswith("/jobs/9") and "employer" in d["via"]


class FakeAdapter:
    def __init__(self, jobs=(), detail=None):
        self.jobs, self._detail, self.detail_calls, self.fetches = list(jobs), detail or {}, [], 0

    async def fetch(self, net, slug, etag=None, last_modified=None):
        self.fetches += 1
        return Board("ok", self.jobs)

    async def detail(self, net, slug, job):
        self.detail_calls.append((slug, job["ext_id"]))
        return self._detail


def test_ats_link_greenhouse_reads_job_id_from_url(db, cfg, monkeypatch):
    gh = FakeAdapter(detail={"description": FULL})
    monkeypatch.setitem(relay.ADAPTERS, "greenhouse", gh)
    j = relayed(db, cfg, extra={"direct": "https://job-boards.greenhouse.io/acme/jobs/4012345"})
    d = asyncio.run(relay.relay_detail(db, None, cfg, j))
    assert d["description"] == FULL and gh.detail_calls == [("acme", "4012345")] and gh.fetches == 0


def test_ats_link_workday_reads_path_from_url(db, cfg, monkeypatch):
    wd = FakeAdapter(detail={"description": FULL})
    monkeypatch.setitem(relay.ADAPTERS, "workday", wd)
    url = "https://contoso.wd5.myworkdayjobs.com/en-US/contosocareers/job/USA---Remote/Sr-Backend-Engineer_R10001"
    j = relayed(db, cfg, source="dice", extra={"direct": url})
    d = asyncio.run(relay.relay_detail(db, None, cfg, j))
    assert d["description"] == FULL
    assert wd.detail_calls == [("contoso|wd5|contosocareers", "/job/USA---Remote/Sr-Backend-Engineer_R10001")]


def test_ats_link_board_match_by_title_then_detail(db, cfg, monkeypatch):
    lv = FakeAdapter(jobs=[RawJob(ext_id="aaaa-1111", title="Senior Data Analyst", url="https://jobs.lever.co/acme/aaaa-1111"),
                           RawJob(ext_id="bbbb-2222", title="Backend Engineer - Remote", url="https://jobs.lever.co/acme/bbbb-2222",
                                  description="short")],
                     detail={"description": FULL})
    monkeypatch.setitem(relay.ADAPTERS, "lever", lv)
    j = relayed(db, cfg, extra={"redirect": "https://jobs.lever.co/acme"})
    d = asyncio.run(relay.relay_detail(db, None, cfg, j))
    assert d["description"] == FULL and lv.detail_calls == [("acme", "bbbb-2222")]
    assert d["direct_url"] == "https://jobs.lever.co/acme/bbbb-2222"

