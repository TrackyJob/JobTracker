import asyncio
import json
import time
from types import SimpleNamespace

import pytest

import jobsearcher.aggregators as aggmod
from jobsearcher.aggregators import AGG_HOST_KEY, AGGREGATORS, SmartRecruitersSearch
from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.net import FetchError, Net
from jobsearcher.proxy import ProxyPool

PAYLOAD = {
    "totalFound": 120,
    "content": [
        {"id": "7440001", "name": "Senior Backend Engineer", "releasedDate": "2026-11-25T17:26:00.931Z",
         "company": {"identifier": "Acme", "name": "Acme"}, "applyUrl": "https://jobs.smartrecruiters.com/Acme/7440001",
         "location": {"city": "Austin", "region": "TX", "country": "us", "remote": True, "hybrid": False},
         "shortLocation": "Austin, TX", "typeOfEmployment": "full-time"},
        {"id": "7440002", "name": "Platform Engineer", "releasedDate": "2026-11-24T09:00:00Z",
         "company": {"identifier": "Beta", "name": "Beta"}, "applyUrl": None,
         "location": {"city": "Denver", "region": "CO", "country": "us", "remote": False, "hybrid": True},
         "shortLocation": "Denver, CO"},
    ],
}


@pytest.fixture
def net(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    cfg.discovery["boards"]["queries"] = ["Backend Engineer", "Site Reliability Engineer"]
    return Net(cfg, DB(tmp_path / "t.db"))


def fake_get(net, payload=PAYLOAD, status=200):
    calls = []

    async def get(url, **kw):
        calls.append(url)
        return SimpleNamespace(status=status, json=lambda: payload)
    net.get = get
    return calls


def test_smartrecruiters_search_is_registered():
    assert "smartrecruiters_search" in {a.name for a in AGGREGATORS}
    assert AGG_HOST_KEY["smartrecruiters_search"] == "jobs.smartrecruiters.com"


def test_smartrecruiters_search_maps_jobs_and_rotates_queries(net):
    calls = fake_get(net)
    src = SmartRecruitersSearch()
    src.state = {}
    res = asyncio.run(src.fetch(net, net.cfg))

    assert "keyword=Backend+Engineer" in calls[0] and "location=United+States" in calls[0]
    a, b = res.jobs
    assert a.title == "Senior Backend Engineer" and a.company_name == "Acme"
    assert a.remote is True and a.workplace == "remote" and a.location == "Austin, TX"
    assert a.url == "https://jobs.smartrecruiters.com/Acme/7440001"
    assert a.posted_at and abs(a.posted_at - 1795627560) < 60        # 2026-11-25T17:26Z
    assert b.remote is False and b.workplace == "hybrid"
    assert any("jobs.smartrecruiters.com/Acme" in h for h in res.harvest)
    assert src.state["qi"] == 1                                     # one query per run, round-robin


def test_smartrecruiters_search_keeps_cursor_on_failure(net):
    fake_get(net, status=503)
    src = SmartRecruitersSearch()
    src.state = {}
    with pytest.raises(FetchError):
        asyncio.run(src.fetch(net, net.cfg))
    assert src.state == {}                                          # same query retried next run
