from jobsearcher.db import DB, merge_case_duplicates


def job(db, cid, uid, **kw):
    cols = {"uid": uid, "source": uid.split(":")[0], "company_id": cid, "title": "Backend Engineer", "first_seen": 100, **kw}
    cur = db.x(f"INSERT INTO jobs({','.join(cols)}) VALUES({','.join('?' * len(cols))})", tuple(cols.values()))
    return cur.lastrowid


def test_boards_tracked_twice_by_capitalization_are_merged(tmp_path):
    db = DB(tmp_path / "t.db")
    db.x("DROP INDEX ux_companies_ci")       # as before the fix: both spellings tracked
    db.x("DROP INDEX ux_candidates_ci")
    keep = db.x("INSERT INTO companies(ats, slug) VALUES('ashby', 'Foo')").lastrowid
    dup = db.x("INSERT INTO companies(ats, slug, name) VALUES('ashby', 'foo', 'Foo Inc')").lastrowid
    db.x("INSERT INTO companies(ats, slug) VALUES('lever', 'Bar')")
    db.x("INSERT INTO companies(ats, slug) VALUES('lever', 'bar')")       # lever isn't merged
    # the duplicate board's copy of posting A was reviewed and alerted; the kept copy was marked a dup of it
    a2 = job(db, dup, "ashby:foo:a", llm_verdict="strong", llm_state="done", alert_state="sent", first_seen=50)
    a = job(db, keep, "ashby:Foo:a", dup_of=a2, dup_reason="duplicate listing")
    b = job(db, keep, "ashby:Foo:b")
    b2 = job(db, dup, "ashby:foo:b", dup_of=b)
    c = job(db, dup, "ashby:foo:c")                                     # only the duplicate had it
    other = job(db, None, "linkedin:x:1", dup_of=a2)
    db.x("INSERT INTO notifications(kind, job_id, payload) VALUES('job', ?, '{}')", (a2,))
    db.x("INSERT INTO candidates(ats, slug, status) VALUES('ashby', 'FOO', 'pending')")
    db.x("INSERT INTO candidates(ats, slug, status) VALUES('ashby', 'foo', 'valid')")

    out = merge_case_duplicates(db.conn)
    assert out["groups"] == 1 and out["boards_removed"] == 1 and out["jobs_merged"] == 2 and out["jobs_moved"] == 1
    assert [r["slug"] for r in db.all("SELECT slug FROM companies WHERE ats='ashby'")] == ["Foo"]
    assert db.val("SELECT name FROM companies WHERE id=?", (keep,)) == "Foo Inc"
    assert db.val("SELECT COUNT(*) FROM companies WHERE ats='lever'") == 2
    ra = db.one("SELECT * FROM jobs WHERE id=?", (a,))
    assert (ra["llm_verdict"], ra["alert_state"], ra["dup_of"], ra["first_seen"]) == ("strong", "sent", None, 50)
    assert db.one("SELECT dup_of FROM jobs WHERE id=?", (b,))["dup_of"] is None
    assert db.one("SELECT company_id, uid FROM jobs WHERE id=?", (c,))[:] == (keep, "ashby:Foo:c")
    assert db.val("SELECT dup_of FROM jobs WHERE id=?", (other,)) == a
    assert db.val("SELECT job_id FROM notifications") == a
    assert not db.one("SELECT 1 FROM jobs WHERE id IN (?, ?)", (a2, b2))
    assert [r["slug"] for r in db.all("SELECT slug FROM candidates")] == ["foo"]   # the valid one stays


def test_a_board_cannot_come_back_in_another_case(tmp_path):
    from jobsearcher import discovery
    from jobsearcher.config import load_config
    from jobsearcher.net import Net
    db = DB(tmp_path / "t.db")
    db.x("INSERT INTO companies(ats, slug) VALUES('workday', 'acme|wd5|Careers')")
    assert db.x("INSERT OR IGNORE INTO companies(ats, slug) VALUES('workday', 'acme|wd5|careers')").rowcount == 0
    assert db.x("INSERT OR IGNORE INTO companies(ats, slug) VALUES('lever', 'Acme')").rowcount == 1
    assert db.x("INSERT OR IGNORE INTO companies(ats, slug) VALUES('lever', 'acme')").rowcount == 1   # lever is case-sensitive
    c = load_config()
    c.data_dir = tmp_path
    d = discovery.Discovery(c, db, Net(c, db))
    assert d.add_candidate("workday", "acme|wd5|CAREERS", "test") is False     # already tracked
    assert d.add_candidate("smartrecruiters", "Zeta", "test") is True
    assert d.add_candidate("smartrecruiters", "zeta", "test") is False         # already queued
