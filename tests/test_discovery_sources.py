import asyncio
import json
from types import SimpleNamespace

import pytest

from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.discovery import Discovery, _crtsh_names, _crtsh_slug, _dork_links, _workable_companies
from jobsearcher.net import FetchError, Net

YAHOO_HTML = """<html><body>
<a href="https://r.search.yahoo.com/_ylt=x/RU=https%3a%2f%2fjobs.lever.co%2facme%2f1234-abcd/RK=2">one</a>
<a href="https://r.search.yahoo.com/_ylt=y/RU=https%3a%2f%2fjob-boards%2egreenhouse%2eio%2ffoocorp%2fjobs%2f42/RK=2">two</a>
<a href="https://r.search.yahoo.com/_ylt=z/RU=https%3a%2f%2fwww.coursera.org%2farticles%2fbackend-engineer/RK=2">three</a>
<a href="https://jobs.ashbyhq.com/acme/abc-123">four</a>
</body></html>"""

WORKABLE_PAGE = {
    "totalSize": 3, "nextPageToken": "tok/en+1==",
    "jobs": [
        {"title": "Backend Engineer", "url": "https://apply.workable.com/widgetco/j/ABC123/", "workplace": "remote",
         "company": {"title": "WidgetCo", "website": "https://widgetco.example"}},
        {"title": "SRE", "url": "https://jobs.workable.com/view/xyz", "workplace": "remote",
         "company": {"title": "WidgetCo", "website": "https://widgetco.example"}},
        {"title": "Platform Engineer", "url": "https://jobs.workable.com/view/qqq", "workplace": "remote",
         "company": {"title": "Gizmo Labs", "website": None}},
    ],
}

CRT_ROWS = [
    {"common_name": "acme.breezy.hr", "name_value": "acme.breezy.hr\nwww.acme.breezy.hr"},
    {"common_name": "*.breezy.hr", "name_value": "*.breezy.hr\nbreezy.hr"},
    {"common_name": "Globex.Breezy.HR ", "name_value": "globex.breezy.hr"},
    {"common_name": "api.breezy.hr", "name_value": "api.breezy.hr\nevilbreezy.hr"},
]


@pytest.fixture
def disc(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    db = DB(tmp_path / "t.db")
    return Discovery(cfg, db, Net(cfg, db))


def fake_get(disc, body, calls=None, status=200):
    """Replace net.get with an async stub returning `body` (str, dict/list -> JSON, or an exception)."""
    async def get(url, **kw):
        if calls is not None:
            calls.append(url)
        if isinstance(body, Exception):
            raise body
        text = body if isinstance(body, str) else json.dumps(body)
        return SimpleNamespace(status=status, text=text, url=url, json=lambda: json.loads(text))
    disc.net.get = get


def candidates(disc):
    return {(r["ats"], r["slug"]) for r in disc.db.all("SELECT ats, slug FROM candidates")}


# ------------------------------------------------------------------ parsers
def test_dork_links():
    links = _dork_links(YAHOO_HTML)
    assert links == ["https://job-boards.greenhouse.io/foocorp/jobs/42",
                     "https://jobs.ashbyhq.com/acme/abc-123",
                     "https://jobs.lever.co/acme/1234-abcd"]
    assert _dork_links("<html>no results</html>") == []


def test_workable_companies_dedupes():
    cos = _workable_companies(WORKABLE_PAGE)
    assert cos == [("WidgetCo", "https://widgetco.example", "https://apply.workable.com/widgetco/j/ABC123/"),
                   ("Gizmo Labs", None, "https://jobs.workable.com/view/qqq")]
    assert _workable_companies({}) == [] and _workable_companies(None) == []


def test_crtsh_names():
    names = _crtsh_names(CRT_ROWS, "breezy.hr")
    assert names == ["acme.breezy.hr", "api.breezy.hr", "globex.breezy.hr", "www.acme.breezy.hr"]


def test_crtsh_slug():
    assert _crtsh_slug("breezy.hr", "acme.breezy.hr") == ("breezy", "acme")
    assert _crtsh_slug("breezy.hr", "api.breezy.hr") is None          # infrastructure host, not a tenant
    assert _crtsh_slug("breezy.hr", "*.breezy.hr") is None
    assert _crtsh_slug("recruitee.com", "globex.recruitee.com") == ("recruitee", "globex")
    assert _crtsh_slug("icims.com", "careers-initech.icims.com") == ("icims", "initech")
    assert _crtsh_slug("icims.com", "login.icims.com") is None
    assert _crtsh_slug("myworkdayjobs.com", "acme.wd5.myworkdayjobs.com") == ("workday", "acme|wd5|External")
    assert _crtsh_slug("myworkdayjobs.com", "wd5.myworkdayjobs.com") is None
    assert _crtsh_slug("myworkdayjobs.com", "*.wd5.myworkdayjobs.com") is None
    assert _crtsh_slug("myworkdayjobs.com", "acme.myworkdayjobs.com") is None
    assert _crtsh_slug("example.com", "acme.example.com") is None


def test_crtsh_slug_single_label_only():
    assert _crtsh_slug("breezy.hr", "www.acme.breezy.hr") == ("breezy", "acme")
    assert _crtsh_slug("icims.com", "www.careers-blarney.icims.com") == ("icims", "blarney")
    assert _crtsh_slug("recruitee.com", "argocd.s.recruitee.com") is None   # vendor infrastructure
    assert _crtsh_slug("breezy.hr", "www.breezy.hr") is None


# -------------------------------------------------------------------- steps
def test_dork_step(disc, monkeypatch):
    import jobsearcher.discovery as dmod
    disc.cfg.discovery["dorks"] = {"domains": ["jobs.lever.co", "job-boards.greenhouse.io"],
                                    "terms": ["backend", "sre"]}
    calls = []

    async def fake(url, group=None, headers=None, **kw):
        calls.append((group, url))
        if len(calls) == 3:
            raise FetchError("HTTP 429", 429)
        return SimpleNamespace(text=YAHOO_HTML)

    monkeypatch.setattr(disc.net, "get", fake)
    n = asyncio.run(disc.dork_step())
    assert n == 3 and candidates(disc) == {("lever", "acme"), ("greenhouse", "foocorp"), ("ashby", "acme")}
    group, url = calls[0]
    assert group == "dorks" and "search.yahoo.com/search?p=site%3Ajobs.lever.co+backend" in url
    assert disc.db.cursor_get("dork:qi") == 1
    asyncio.run(disc.dork_step())
    assert "sre" in calls[1][1] and disc.db.cursor_get("dork:qi") == 2
    # failures retry the same dork
    assert asyncio.run(disc.dork_step()) == 0 and disc.db.cursor_get("dork:qi") == 2
    # wraps
    disc.db.cursor_set("dork:qi", 3)
    asyncio.run(disc.dork_step())
    assert disc.db.cursor_get("dork:qi") == 0


def test_workable_search_step(disc):
    disc.cfg.discovery.setdefault("boards", {})["queries"] = ["Backend Engineer", "SRE"]
    calls = []
    fake_get(disc, WORKABLE_PAGE, calls)
    n = asyncio.run(disc.workable_search_step())
    assert n == 2
    assert ("workable", "widgetco") in candidates(disc)
    assert disc.db.val("SELECT COUNT(*) FROM name_candidates", (), 0) == 2
    assert disc.db.one("SELECT 1 FROM sites WHERE domain='widgetco.example'")
    assert "query=Backend%20Engineer" in calls[0] and "workplace=remote" in calls[0] and "nextPageToken" not in calls[0]
    assert disc.db.cursor_get("wsearch") == {"qi": 0, "q": "Backend Engineer", "token": "tok/en+1=="}
    # next page carries the encoded token; a last page advances to the next query
    last = dict(WORKABLE_PAGE, nextPageToken=None)
    fake_get(disc, last, calls)
    asyncio.run(disc.workable_search_step())
    assert "nextPageToken=tok%2Fen%2B1%3D%3D" in calls[1]
    assert disc.db.cursor_get("wsearch") == {"qi": 1, "q": "SRE", "token": None}
    fake_get(disc, FetchError("boom"))
    assert asyncio.run(disc.workable_search_step()) == 0
    assert disc.db.cursor_get("wsearch")["qi"] == 1
    fake_get(disc, last)
    asyncio.run(disc.workable_search_step())
    assert disc.db.cursor_get("wsearch")["qi"] == 0     # wraps


def test_crtsh_step(disc, monkeypatch):
    import jobsearcher.discovery as dmod
    disc.cfg.discovery["crtsh"] = {"vendors": ["breezy.hr", "myworkdayjobs.com"]}
    calls = []
    fake_get(disc, CRT_ROWS, calls)
    n = asyncio.run(disc.crtsh_step())
    assert n == 2 and candidates(disc) == {("breezy", "acme"), ("breezy", "globex")}
    assert calls[0] == "https://crt.sh/?q=%25.breezy.hr&output=json&exclude=expired"
    assert disc.db.cursor_get("crtsh:vi") == 1
    # flaky responses: HTML / 502 do not advance
    fake_get(disc, "<html>502 Bad Gateway</html>")
    assert asyncio.run(disc.crtsh_step()) == 0 and disc.db.cursor_get("crtsh:vi") == 1
    fake_get(disc, FetchError("HTTP 502", 502))
    assert asyncio.run(disc.crtsh_step()) == 0 and disc.db.cursor_get("crtsh:vi") == 1
    # empty list is a success
    fake_get(disc, [])
    assert asyncio.run(disc.crtsh_step()) == 0 and disc.db.cursor_get("crtsh:vi") == 0
    # large vendor lists resume across runs
    monkeypatch.setattr(dmod, "CRTSH_BATCH", 2)
    disc.db.cursor_set("crtsh:vi", 1)
    rows = [{"common_name": f"t{i}.wd{i % 2 + 1}.myworkdayjobs.com", "name_value": ""} for i in range(5)]
    rows.append({"common_name": "*.wd5.myworkdayjobs.com", "name_value": "wd5.myworkdayjobs.com"})
    fake_get(disc, rows)
    assert asyncio.run(disc.crtsh_step()) == 2
    assert disc.db.cursor_get("crtsh:myworkdayjobs.com")["i"] == 2
    disc.db.cursor_set("crtsh:vi", 1)
    assert asyncio.run(disc.crtsh_step()) == 2
    disc.db.cursor_set("crtsh:vi", 1)
    assert asyncio.run(disc.crtsh_step()) == 1
    assert disc.db.cursor_get("crtsh:myworkdayjobs.com")["i"] == 1     # (4 + 2) % 5
    wd = {s for a, s in candidates(disc) if a == "workday"}
    assert wd == {f"t{i}|wd{i % 2 + 1}|External" for i in range(5)}
