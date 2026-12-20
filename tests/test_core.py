import time

import pytest

from jobsearcher.ats import RawJob
from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.extract import company_key, find_boards, fingerprint, parse_salary_text, parse_workday_posted
from jobsearcher.ingest import upsert_jobs
from jobsearcher.matcher import classify_level, prefilter, title_matches, us_eligible_location


@pytest.fixture
def cfg(tmp_path):
    c = load_config()
    c.data_dir = tmp_path
    c.env["ANTHROPIC_API_KEY"] = "test"  # so jobs route to llm_state=pending
    return c


@pytest.fixture
def db(tmp_path):
    return DB(tmp_path / "t.db")


def test_find_boards():
    t = ("https://boards.greenhouse.io/embed/job_board?for=acme https://job-boards.greenhouse.io/gitlab/jobs/1 "
         "jobs.lever.co/hooli/x https://jobs.ashbyhq.com/pied%20piper https://vandelay.wd5.myworkdayjobs.com/en-US/Ext/job/1 "
         "https://foo.jobs.personio.com/job/1 https://www.recruitee.com/pricing https://apply.workable.com/j/ABC")
    got = find_boards(t)
    assert ("greenhouse", "acme") in got and ("greenhouse", "gitlab") in got
    assert ("lever", "hooli") in got and ("ashby", "pied piper") in got
    assert ("workday", "vandelay|wd5|Ext") in got and ("personio", "foo|com") in got
    assert not any(a == "recruitee" for a, _ in got)
    assert not any(a == "workable" for a, _ in got)


@pytest.mark.parametrize("text,expect", [
    ("$150,000 - $190,000 per year", (150000, 190000, "USD")),
    ("USD 110,000 – 145,000", (110000, 145000, "USD")),
    ("$140K-$225K + equity", (140000, 225000, "USD")),
    ("€70.000 - €90.000", (70000, 90000, "EUR")),
    ("$60 - $75 per hour", (60 * 2080, 75 * 2080, "USD")),
    ("United States: $149,800.00 to $241,500.00 (Annual)", (149800, 241500, "USD")),   # cents (council R2)
    ("$120,000.00 - $150,000.00", (120000, 150000, "USD")),
    ("232,500 USD – 455,000 USD", (232500, 455000, "USD")),
    ("$200 - $250,000", (200000, 250000, "USD")),
    ("USD $120,700.00 - USD $188,725.00 /Yr.", (120700, 188725, "USD")),          # council R3
    ("$103,300.00 $223,700.00", (103300, 223700, "USD")),
    ("$65/hr - $85/hr", (65 * 2080, 85 * 2080, "USD")),
    ("NZ$90,000 - NZ$120,000", (90000, 120000, "NZD")),
    ("$100k - $150,000", (100000, 150000, "USD")),
    ("$100k - $150000", (100000, 150000, "USD")),
    ("$100,000 - $150k", (100000, 150000, "USD")),
    ("€100k - €150.000", (100000, 150000, "EUR")),
    ("€100.000 - €150k", (100000, 150000, "EUR")),
    ("$100k-$1.2M", (100000, 1200000, "USD")),
    ("$140-$225K", (140000, 225000, "USD")),
    ("$100k - $150", (100000, 150000, "USD")),
    ("no salary here", None),
])
def test_salary(text, expect):
    assert parse_salary_text(text) == expect


def test_workday_posted():
    now = 1_000_000.0
    assert parse_workday_posted("Posted Today", now) == now
    assert parse_workday_posted("Posted 3 Days Ago", now) == now - 3 * 86400
    assert parse_workday_posted("Posted 30+ Days Ago", now) == now - 30 * 86400


def test_levels():
    assert classify_level("Senior Backend Engineer") == "senior"
    assert classify_level("Staff Platform Engineer") == "staff"
    assert classify_level("Backend Engineer II") == "mid"
    assert classify_level("Junior Cloud Engineer") == "junior"
    assert classify_level("Site Reliability Engineer") == "unspecified"


def test_titles(cfg):
    assert title_matches(cfg, "Senior Backend Engineer")
    assert title_matches(cfg, "Junior Backend Engineer")
    assert not title_matches(cfg, "Senior Design Systems Engineer")
    assert not title_matches(cfg, "Engineering Manager, Platform")


def test_locations():
    assert us_eligible_location("Remote")
    assert us_eligible_location("Remote, Canada; Remote, United States")
    assert not us_eligible_location("Berlin, DE")
    assert not us_eligible_location("Remote - EMEA")


@pytest.mark.parametrize("loc,ok", [
    # countries/cities the old list missed
    ("Ecuador", False), ("Czechia", False), ("Calgary Office", False), ("MYS - Kuala Lumpur", False), ("Montevideo", False),
    # "America" is only U.S.-ish when it isn't Latin/South/Central America
    ("Latin America", False), ("Remote - South America", False), ("Remote - Americas", True), ("North America", True),
    # U.S. towns named after foreign cities
    ("Dublin, OH", True), ("Paris, TX", True), ("London, KY", True), ("Ontario, CA", True), ("Lima, OH", True),
    # ...but a state-looking code is not enough when the place is clearly foreign
    ("Madrid, MD, Spain", False), ("Bengaluru, IN", False), ("Hyderabad - TS - IN", False), ("Berlin, DE", False),
    ("Perth, WA", False), ("Toronto, ON, CA", False), ("Lima, Peru", False),
    ("Indianapolis, IN", True), ("Remote - CA", True), ("Sterling, VA, US", True), ("Austin, TX", True),
])
def test_location_edge_cases(loc, ok):
    assert us_eligible_location(loc) is ok


def test_title_excludes_domain_after_comma(cfg):
    assert not title_matches(cfg, "Senior Staff Systems Engineer, Embedded Safety")
    assert not title_matches(cfg, "Radar Systems Engineer - Signal Processing")
    assert not title_matches(cfg, "Software Systems Engineer, Safety Critical Embedded Systems")
    assert title_matches(cfg, "Senior Software Engineer, Payments")
    assert title_matches(cfg, "Python Developer (Remote)")


def test_prefilter_rejects_posting_that_never_mentions_remote(cfg):
    office = "We build cloud infrastructure on AWS with Terraform and Kubernetes. " * 10
    pf = prefilter(cfg, "Senior Software Engineer", "Sterling, VA", None, None, office, None, None)
    assert not pf.passes and "no remote mention in posting" in pf.reasons
    remote = office + "This role is fully remote within the United States."
    assert prefilter(cfg, "Senior Software Engineer", "Sterling, VA", None, None, remote, None, None).passes
    # no description yet (detail fetch pending): keep it, the full posting decides
    assert prefilter(cfg, "Senior Software Engineer", "Sterling, VA", None, None, None, None, None).passes
    # "Remote" in the location alone is enough
    assert prefilter(cfg, "Senior Software Engineer", "Remote - US", None, None, office, None, None).passes


def test_prefilter_hybrid_and_salary(cfg):
    assert not prefilter(cfg, "Backend Engineer", "Austin, TX", False, "hybrid", None, None, None).passes
    assert not prefilter(cfg, "Backend Engineer", "Remote", True, "remote", None, 60000, "USD").passes
    assert prefilter(cfg, "Backend Engineer", "Remote", True, "remote", "AWS EKS", 150000, "USD").passes


def test_company_key_and_fingerprint():
    assert company_key("Acme, Inc.") == company_key("acme") == "acme"
    assert fingerprint("acme", "Sr. Backend Engineer (Remote)", "Remote", True) == fingerprint("acme", "Senior Backend Engineer", "", True)


def _job(ext, title="Senior Backend Engineer", posted=None, req=None):
    return RawJob(ext_id=ext, title=title, url=f"https://x/{ext}", location="Remote", remote=True, workplace="remote",
                  posted_at=posted or time.time() - 3600, description="AWS EKS Terraform", requisition_id=req)


def test_fresh_job_goes_to_review(cfg, db):
    db.x("INSERT INTO companies(id,ats,slug,name,company_key,baseline_done) VALUES(1,'greenhouse','acme','Acme','acme',1)")
    s = upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[_job("1")], company_id=1, company_name="Acme",
                    ckey="acme", baseline_done=True, complete=True)
    assert s["new"] == 1
    j = db.one("SELECT * FROM jobs")
    assert j["match"] == 1 and j["fresh"] == 1 and j["llm_state"] == "pending"


def test_old_job_not_reviewed(cfg, db):
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[_job("1", posted=time.time() - 10 * 86400)], company_id=1,
                company_name="Acme", ckey="acme", baseline_done=False, complete=True)
    j = db.one("SELECT * FROM jobs")
    assert j["match"] == 1 and j["fresh"] == 0 and j["llm_state"] is None


def test_repost_detected(cfg, db):
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[_job("1")], company_id=1, company_name="Acme",
                ckey="acme", baseline_done=True, complete=True)
    # job 1 disappears (closed), then reappears under a new id
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[], company_id=1, company_name="Acme",
                ckey="acme", baseline_done=True, complete=True)
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[_job("2", title="Sr. Backend Engineer (Remote)")], company_id=1,
                company_name="Acme", ckey="acme", baseline_done=True, complete=True)
    j2 = db.one("SELECT * FROM jobs WHERE ext_id='2'")
    assert j2["dup_of"] is not None and "repost" in j2["dup_reason"]
    assert j2["alert_state"] == "suppressed" and j2["llm_state"] is None


def test_cross_source_copy(cfg, db):
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[_job("1")], company_id=1, company_name="Acme",
                ckey="acme", baseline_done=True, complete=True)
    upsert_jobs(db, cfg, source="remoteok", scope="acme", jobs=[_job("r9")], company_id=None, company_name="Acme Inc",
                ckey="acme", baseline_done=True, complete=False)
    j = db.one("SELECT * FROM jobs WHERE source='remoteok'")
    assert j["dup_of"] and "copy" in j["dup_reason"]


def test_same_requisition_is_repost(cfg, db):
    upsert_jobs(db, cfg, source="workday", scope="t", jobs=[_job("a", req="R123")], company_id=1, company_name="Acme",
                ckey="acme", baseline_done=True, complete=False)
    upsert_jobs(db, cfg, source="workday", scope="t", jobs=[_job("b", title="Platform Engineer", req="R123")], company_id=1,
                company_name="Acme", ckey="acme", baseline_done=True, complete=False)
    j = db.one("SELECT * FROM jobs WHERE ext_id='b'")
    assert j["dup_of"] and "requisition" in j["dup_reason"]


def test_find_boards_bamboo_icims():
    got = find_boards("https://acme.bamboohr.com/careers/12 https://www.bamboohr.com/pricing "
                      "https://careers-widgets.icims.com/jobs/123/backend-engineer/job https://www.icims.com/")
    assert ("bamboohr", "acme") in got and ("icims", "careers-widgets") in got
    assert ("bamboohr", "www") not in got and ("icims", "www") not in got


def test_linkedin_cards():
    from jobsearcher.boards import parse_li_cards, relative_age
    html = ('<li><div class="base-card" data-entity-urn="urn:li:jobPosting:111"><h3 class="base-search-card__title"> Senior Backend Engineer </h3>'
            '<h4 class="base-search-card__subtitle"><a href="x"> Acme </a></h4><span class="job-search-card__location"> Austin, TX </span>'
            '<time class="job-search-card__listdate--new" datetime="2026-11-25"> 2 hours ago </time></div></li>'
            '<li><div class="base-card" data-entity-urn="urn:li:jobPosting:222"><h3 class="base-search-card__title"> Backend Engineer (Hybrid) </h3>'
            '<h4 class="base-search-card__subtitle"><a href="x"> Beta </a></h4><span class="job-search-card__location"> Remote </span>'
            '<time datetime="2026-11-20"> Reposted 1 day ago </time></div></li>')
    now = 1_800_000_000.0
    a, b = parse_li_cards(html, now)
    assert a.ext_id == "111" and a.company_name == "Acme" and a.remote and a.posted_at == now - 7200
    assert b.workplace == "hybrid" and b.extra["reposted"]
    assert relative_age("Reposted 3 weeks ago", now) == now - 21 * 86400


def test_relay_check_ignores_the_listings_own_page(cfg):
    """ZipRecruiter/Dice/Glassdoor job pages are on domains in [filter].block_domains, but a job is
    only a relay if something *other than its own page* points at another board."""
    import json

    from jobsearcher.ingest import relay_links
    from jobsearcher.matcher import blocked_poster

    zr = {"url": "https://www.ziprecruiter.com/c/Acme/Job/Backend/-in-Remote?jid=1",
          "extra": json.dumps({"redirect": "https://jobs.lever.co/acme/1"})}
    assert relay_links(zr) == ["https://jobs.lever.co/acme/1"]
    assert blocked_poster(cfg, "Acme", relay_links(zr)) is None
    assert blocked_poster(cfg, "Acme", relay_links({"url": "https://www.dice.com/job-detail/1", "extra": ""})) is None
    # a relayed listing still gets caught when the apply link leaves for another board
    relay = {"url": "https://www.linkedin.com/jobs/view/1",
             "extra": json.dumps({"redirect": "https://www.ziprecruiter.com/job-redirect?match_token=x"})}
    assert "ziprecruiter.com" in blocked_poster(cfg, "Acme", relay_links(relay))


def test_wrongly_hidden_relay_comes_back(cfg, db):
    from jobsearcher.ingest import evaluate
    j = RawJob(ext_id="z1", title="Senior Backend Engineer", url="https://www.ziprecruiter.com/c/Acme/Job/x?jid=1",
               location="Remote (USA)", remote=True, workplace="remote", posted_at=time.time() - 3600,
               description="AWS EKS Terraform", company_name="Acme")
    upsert_jobs(db, cfg, source="dice", scope="acme", jobs=[j], company_id=None, company_name="Acme",
                ckey="acme", baseline_done=True, complete=True)
    row = db.one("SELECT * FROM jobs")
    assert row["match"] == 1 and row["user_status"] == "new"
    # simulate a job hidden by the old self-referential relay rule, then re-evaluate
    db.x("UPDATE jobs SET user_status='hidden', match=0, "
         "match_reasons='links to another job board: ziprecruiter.com' WHERE id=?", (row["id"],))
    evaluate(db, cfg, row["id"])
    row = db.one("SELECT * FROM jobs")
    assert row["match"] == 1 and row["user_status"] == "new"


def test_job_board_posters(cfg):
    from jobsearcher.matcher import blocked_poster
    assert blocked_poster(cfg, "Remote Hunter")
    assert blocked_poster(cfg, "Torrentify") and blocked_poster(cfg, "Torentify")
    assert blocked_poster(cfg, "Jobs via Dice")
    assert blocked_poster(cfg, "Lensa, Inc.")
    assert blocked_poster(cfg, "Acme", links=["https://www.lensa.com/job/123"])
    assert not blocked_poster(cfg, "Tenstorrent")
    assert not blocked_poster(cfg, "GitLab", links=["https://job-boards.greenhouse.io/gitlab/jobs/1"])
    assert blocked_poster(cfg, "Some Poster", learned=frozenset({"someposter"}))


def test_relay_from_job_board_is_dropped(cfg, db):
    j = _job("x1")
    j.company_name = "Remote Hunter"
    upsert_jobs(db, cfg, source="linkedin", scope="remotehunter", jobs=[j], company_id=None, company_name="Remote Hunter",
                ckey="remotehunter", baseline_done=True, complete=False)
    row = db.one("SELECT * FROM jobs")
    assert row["role_match"] == 1 and row["match"] == 0 and "job-board" in row["match_reasons"] and row["llm_state"] is None


def test_employer_ats_never_treated_as_relay(cfg, db):
    upsert_jobs(db, cfg, source="ashby", scope="dice", jobs=[_job("1")], company_id=7, company_name="Dice",
                ckey="dice", baseline_done=True, complete=True)
    assert db.one("SELECT match FROM jobs")["match"] == 1   # Dice's own careers board is a real employer


def test_direct_link_from_employer_board(cfg, db):
    from jobsearcher.ingest import resolve_direct
    li = _job("li1", title="Backend Engineer (Remote) - 31008")
    li.url = "https://www.linkedin.com/jobs/view/li1/"
    upsert_jobs(db, cfg, source="linkedin", scope="acme", jobs=[li], company_id=None, company_name="Acme",
                ckey="acme", baseline_done=True, complete=False)
    rid = db.val("SELECT id FROM jobs WHERE source='linkedin'")
    assert resolve_direct(db, rid) is None            # employer board not seen yet
    gh = _job("g1", title="Backend Engineer")
    gh.url = "https://job-boards.greenhouse.io/acme/jobs/g1"
    upsert_jobs(db, cfg, source="greenhouse", scope="acme", jobs=[gh], company_id=1, company_name="Acme",
                ckey="acme", baseline_done=True, complete=True)
    assert resolve_direct(db, rid) == "https://job-boards.greenhouse.io/acme/jobs/g1"


def test_indeed_direct_used(cfg, db):
    from jobsearcher.ingest import resolve_direct
    j = _job("in1")
    j.extra = {"direct": "https://jobs.ashbyhq.com/acme/123"}
    upsert_jobs(db, cfg, source="indeed", scope="acme", jobs=[j], company_id=None, company_name="Acme",
                ckey="acme", baseline_done=True, complete=False)
    assert resolve_direct(db, db.val("SELECT id FROM jobs")) == "https://jobs.ashbyhq.com/acme/123"


def test_direct_link_keeps_level_apart(cfg, db):
    from jobsearcher.ingest import find_direct
    upsert_jobs(db, cfg, source="lever", scope="m", jobs=[_job("a", title="AWS Data Engineer (Senior)")], company_id=1,
                company_name="M", ckey="m", baseline_done=True, complete=False)
    assert find_direct(db, "m", "AWS Data Engineer (Associate)") is None
    assert find_direct(db, "m", "Sr. AWS Data Engineer") is not None


def test_salary_assume_usd_only_for_salary_fields():
    assert parse_salary_text("155k-185k", assume_usd=True) == (155000, 185000, "USD")
    assert parse_salary_text("155k-185k") is None
    assert parse_salary_text("2,000-5,000 employees") is None
    assert parse_salary_text("$49.24 - $77.53 hourly", assume_usd=True) == (49.24 * 2080, 77.53 * 2080, "USD")
    assert parse_salary_text("100000 to 118650", assume_usd=True) == (100000, 118650, "USD")
