import asyncio
import time

from jobsearcher import discovery
from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.net import FetchError, Net


def test_errored_candidate_rests_a_week_instead_of_looping(tmp_path, monkeypatch):
    """4 errors in a row (e.g. a private Workday site, HTTP 401) gives up for a week. It used to get
    a ~3h wait, after which the re-open sweep reset it to attempts=0: an endless probe loop."""
    c = load_config()
    c.data_dir = tmp_path
    db = DB(tmp_path / "t.db")
    d = discovery.Discovery(c, db, Net(c, db))
    d.add_candidate("greenhouse", "deadco", "test")
    probes = []

    async def probe(net, slug):
        probes.append(slug)
        raise FetchError("HTTP 401", 401)
    monkeypatch.setattr(discovery.ADAPTERS["greenhouse"], "probe", probe)

    for _ in range(4):
        db.x("UPDATE candidates SET next_try_at=0 WHERE slug='deadco'")
        asyncio.run(d.validate_step())
    row = db.one("SELECT status, attempts, next_try_at FROM candidates WHERE slug='deadco'")
    assert len(probes) == 4 and row["status"] == "invalid" and row["attempts"] == 4
    assert row["next_try_at"] > time.time() + 6 * 86400

    # later steps (the re-open sweep runs on every one) leave it alone
    monkeypatch.setattr(discovery.time, "time", lambda: row["next_try_at"] - 86400)
    asyncio.run(d.validate_step())
    assert len(probes) == 4
    assert db.one("SELECT status FROM candidates WHERE slug='deadco'")["status"] == "invalid"
