import asyncio
from types import SimpleNamespace

import httpx
import pytest

from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.net import Net
from jobsearcher.proxy import ProxyPool


def _cfg(env=None, proxy=None):
    return SimpleNamespace(env=env or {}, raw={"proxy": proxy or {}})


def test_off_without_url():
    p = ProxyPool.from_config(_cfg(proxy={"groups": ["linkedin"]}))
    assert not p.active and not p.applies("linkedin") and p.pick() is None


def test_applies_only_to_listed_groups():
    p = ProxyPool.from_config(_cfg({"PROXY_URL": "http://u:p@proxy.example:8080"}, {"groups": ["linkedin"]}))
    assert p.active and p.applies("linkedin") and not p.applies("greenhouse")
    assert p.all_urls() == ["http://u:p@proxy.example:8080"]


def test_disabled_in_config():
    p = ProxyPool.from_config(_cfg({"PROXY_URL": "http://proxy.example:8080"}, {"enabled": False, "groups": ["x"]}))
    assert not p.active


@pytest.fixture
def net(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    return Net(cfg, DB(tmp_path / "t.db"))


def test_unproxied_groups_go_direct(net):
    called = {}

    def handler(req):
        called["host"] = req.url.host
        return httpx.Response(200, text="direct")
    net.client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    r = asyncio.run(net.get("https://boards-api.greenhouse.io/v1/boards/x/jobs"))
    assert r.text == "direct" and called["host"] == "boards-api.greenhouse.io"


def test_proxied_group_uses_the_proxy_client(net):
    net.proxy = ProxyPool(mode="on", groups={"linkedin"}, url="http://proxy.example:1")
    net.proxy.exits = [__import__("jobsearcher.proxy", fromlist=["Exit"]).Exit("http://proxy.example:1")]
    net.gov("linkedin").interval = net.gov("linkedin").base_interval = 0
    net._pclient = httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(200, text="via proxy")))
    r = asyncio.run(net.get("https://www.linkedin.com/jobs-guest/x"))
    assert r.text == "via proxy" and net.proxy.status()["ok"] == 1
