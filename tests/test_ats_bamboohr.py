import asyncio
from types import SimpleNamespace

from jobsearcher.ats import BambooHR


class FakeNet:
    def __init__(self, resp):
        self.resp = resp

    async def get(self, url, **kw):
        return self.resp


def test_bamboohr_login_gate_is_private_not_an_error():
    resp = SimpleNamespace(status=401, url="https://acme.bamboohr.com/login.php",
                           text="<html><title>Login &ndash; Acme Widgets</title></html>")
    board = asyncio.run(BambooHR().fetch(FakeNet(resp), "acme"))
    assert board.status == "private" and board.name == "Acme Widgets"


def test_bamboohr_marketing_redirect_is_gone():
    resp = SimpleNamespace(status=200, url="https://www.bamboohr.com/", text="")
    assert asyncio.run(BambooHR().fetch(FakeNet(resp), "nosuchboard")).status == "gone"


def test_bamboohr_public_board_parses():
    payload = ('{"result":[{"id":"41","jobOpeningName":"Senior Backend Engineer",'
               '"atsLocation":{"city":"Austin","state":"TX","country":"US"},"locationType":"1",'
               '"employmentStatusLabel":"Full Time"}]}')
    resp = SimpleNamespace(status=200, url="https://acme.bamboohr.com/careers/list", text=payload,
                           json=lambda: __import__("json").loads(payload))
    board = asyncio.run(BambooHR().fetch(FakeNet(resp), "acme"))
    assert board.status == "ok"
    job = board.jobs[0]
    assert job.title == "Senior Backend Engineer" and job.remote is True and job.workplace == "remote"
    assert job.location == "Austin, TX, US" and job.url.endswith("/careers/41")


def test_bamboohr_401_survives_net_status_check(tmp_path):
    """net.get raises on unaccepted statuses; the adapter must accept 401 and classify it."""
    import httpx

    from jobsearcher.config import load_config
    from jobsearcher.db import DB
    from jobsearcher.net import Net

    cfg = load_config()
    cfg.data_dir = tmp_path
    net = Net(cfg, DB(tmp_path / "t.db"))
    net.client = httpx.AsyncClient(transport=httpx.MockTransport(
        lambda req: httpx.Response(401, text="<title>Login &ndash; Acme</title>")))
    board = asyncio.run(BambooHR().fetch(net, "acme"))
    assert board.status == "private" and board.name == "Acme"
