import asyncio

import pytest

from jobsearcher.ats import Workday
from jobsearcher.net import FetchError, HostUnavailable, Resp


class FakeNet:
    def __init__(self, status=200, ctype="application/json", body=b'{"total":0,"jobPostings":[]}', exc=None, final_url=None):
        self.status, self.ctype, self.body, self.exc, self.final_url, self.urls = status, ctype, body, exc, final_url, []

    async def post(self, url, body, **kw):
        self.urls.append(url)
        if self.exc:
            raise self.exc
        assert self.status in kw["accept_status"] or self.status == 200
        return Resp(self.status, {"content-type": self.ctype}, self.body, self.final_url or url)

    async def get(self, url, **kw):
        self.urls.append(url)
        if self.exc:
            raise self.exc
        return Resp(self.status, {"content-type": self.ctype}, self.body, self.final_url or url)


def fetch(net, slug="acme|wd1|External"):
    return asyncio.run(Workday().fetch(net, slug))


@pytest.mark.parametrize("status,body", [
    (401, b'{"errorCode":"HTTP_401","httpStatus":401,"message":"Unable to verify credentials for system account "}'),
    (403, b'{"errorCode":"S22","httpStatus":403,"message":"permission denied"}'),
])
def test_workday_non_public_site_is_private_not_an_error(status, body):
    assert fetch(FakeNet(status, "application/json;charset=ISO-8859-1", body)).status == "private"


def test_workday_firewall_block_is_this_boards_failure():
    with pytest.raises(FetchError, match="firewall"):
        fetch(FakeNet(403, "text/html; charset=UTF-8", b"<html>Your request has been blocked.</html>"))


def test_workday_unknown_tenant_host_is_gone():
    e = FetchError("ConnectError: [Errno -2] Name or service not known")
    assert fetch(FakeNet(exc=e), "tenant|wd2|careers").status == "gone"
    with pytest.raises(FetchError):  # a local DNS hiccup is not proof the tenant is gone
        fetch(FakeNet(exc=FetchError("ConnectError: [Errno -3] Temporary failure in name resolution")))


def test_workday_underscore_tenant_uses_hyphen_host():
    net = FakeNet()
    fetch(net, "vhr_exbank|wd5|careers")
    assert net.urls[0] == "https://vhr-exbank.wd5.myworkdayjobs.com/wday/cxs/vhr_exbank/careers/jobs"


def test_workday_maintenance_redirect_pauses_cluster_only():
    wd = Workday()
    maint = FakeNet(200, "text/html; charset=utf-8", b"<html>Workday Maintenance</html>",
                    final_url="https://community.workday.com/maintenance-page")
    with pytest.raises(HostUnavailable, match=r"workday:wd1 \(maintenance\)"):
        asyncio.run(wd.fetch(maint, "joinroot|wd1|joinroot"))
    assert len(maint.urls) == 1

    # another tenant on the same paused cluster skips without even hitting the network
    second = FakeNet()
    with pytest.raises(HostUnavailable, match=r"workday:wd1 \(maintenance\)"):
        asyncio.run(wd.fetch(second, "other|wd1|careers"))
    assert second.urls == []

    # detail() and probe() on the same cluster also pause cleanly
    with pytest.raises(HostUnavailable):
        asyncio.run(wd.detail(second, "other|wd1|careers", {"ext_id": "/job/1"}))
    with pytest.raises(HostUnavailable):
        asyncio.run(wd.probe(second, "other|wd1|careers"))
    assert second.urls == []

    # an unaffected cluster (wd501) still polls normally
    ok_net = FakeNet()
    assert asyncio.run(wd.fetch(ok_net, "cornerstone|wd501|careers")).status == "ok"
    assert len(ok_net.urls) == len(wd.QUERIES)
