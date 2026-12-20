import json
import time

import pytest

from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.extract import desc_similarity, norm_job_url
from jobsearcher.ingest import evaluate, queue_alert, recheck_dup


BASE_DESC = (
    "We are building and operating a modern cloud native AWS platform supporting high throughput "
    "production workloads across multiple regions. In this role you will design, automate, and scale "
    "EKS clusters using Terraform, Helm, GitHub Actions, and observability stacks including Prometheus, "
    "Grafana, and OpenTelemetry. You will partner closely with application engineering teams to improve "
    "deployment velocity, reliability, incident response, and security posture across dev, staging, and "
    "production accounts. Candidates should bring strong experience with Linux, Python or Go scripting, "
    "IAM least privilege, VPC networking, and infrastructure as code. This position is 100% remote "
    "anywhere in the United States with competitive salary and full benefits."
)

DISTINCT_DESC = (
    "Join our dedicated fleet health and telemetry engineering group focused on bare metal GPU clusters "
    "and custom kernel diagnostics for training infrastructure. You will build automated hardware triage "
    "pipelines, IPMI and BMC remediation workflows, InfiniBand fabric monitoring, and Slurm scheduling "
    "policies across thousands of physical nodes. Ideal applicants have deep experience debugging PCIe "
    "errors, NVLink health checks, Linux kernel tuning, C++ or Rust systems tooling, and high-density "
    "colocation datacenter operations. Remote friendly within the United States with periodic hardware "
    "planning summits and generous equity compensation."
)


@pytest.fixture
def env(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    db = DB(tmp_path / "t.db")
    return cfg, db


def insert_job(db, *, uid, source, company_name, company_key, title, url, location="United States",
               remote=1, workplace="remote", description=BASE_DESC, extra=None, first_seen=None,
               company_id=None, alert_state="none", user_status="new", detail_state="done"):
    now = first_seen or time.time()
    db.x(
        "INSERT INTO jobs(uid,source,company_id,company_name,company_key,ext_id,title,location,remote,"
        "workplace,url,posted_at,first_seen,last_seen,description,extra,detail_state,fresh,match,role_match,"
        "alert_state,user_status) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,1,1,1,?,?)",
        (uid, source, company_id, company_name, company_key, uid, title, location, remote, workplace,
         url, now, now, now, description, json.dumps(extra or {}), detail_state, alert_state, user_status),
    )
    return db.one("SELECT * FROM jobs WHERE uid=?", (uid,))["id"]


def test_norm_job_url_preserves_query_ids_and_strips_tracking():
    # Indeed uses ?jk= to identify distinct jobs; must NOT collapse!
    assert norm_job_url("https://www.indeed.com/viewjob?jk=aaa111") != norm_job_url("https://www.indeed.com/viewjob?jk=bbb222")
    # Tracking params stripped -> identical canonical URL
    assert (
        norm_job_url("https://jobs.ashbyhq.com/initech/00000000-0001?utm_source=linkedin&gh_src=abc")
        == norm_job_url("https://jobs.ashbyhq.com/initech/00000000-0001/")
    )


def test_fabrikam_ziprecruiter_copy_with_city_location_deduped_against_linkedin(env):
    cfg, db = env
    t0 = time.time() - 600
    li_id = insert_job(
        db, uid="li:1", source="linkedin", company_name="Fabrikam", company_key="fabrikam",
        title="Senior Platform Engineer", url="https://www.linkedin.com/jobs/view/1/",
        location="United States", remote=1, description=BASE_DESC, first_seen=t0, alert_state="sent",
    )
    zr_id = insert_job(
        db, uid="dc:1", source="dice", company_name="Fabrikam", company_key="fabrikam",
        title="Senior Platform Engineer", url="https://www.ziprecruiter.com/c/Fabrikam/Job/12345",
        location="Fairfax, VA US 22033", remote=None, workplace=None,
        description=BASE_DESC + " Apply today!", first_seen=t0 + 120,
    )
    dup, why = recheck_dup(db, zr_id)
    assert dup == li_id
    assert "linkedin" in why
    zr = db.one("SELECT dup_of, alert_state FROM jobs WHERE id=?", (zr_id,))
    assert zr["dup_of"] == li_id
    assert zr["alert_state"] == "suppressed"


def test_hiring_cafe_shortened_title_deduped_by_url_and_description(env):
    cfg, db = env
    t0 = time.time() - 600
    ashby_url = "https://jobs.ashbyhq.com/initech/00000000-0000-4000-8000-000000000001"
    a_id = insert_job(
        db, uid="ashby:1", source="ashby", company_name="initech", company_key="initech",
        title="Senior Platform Engineer", url=ashby_url, first_seen=t0, company_id=1, alert_state="sent",
    )
    hc_id = insert_job(
        db, uid="hc:1", source="dice", company_name="Initech", company_key="initech",
        title="Platform Engineer", url=ashby_url + "?utm_source=hiringcafe", first_seen=t0 + 60,
    )
    dup, why = recheck_dup(db, hc_id)
    assert dup == a_id and "same URL" in why


def test_cross_company_alias_deduped_and_direct_url_inherited(env):
    cfg, db = env
    t0 = time.time() - 600
    li_id = insert_job(
        db, uid="li:glbx", source="linkedin", company_name="Globex International",
        company_key="globexinternational", title="Security Infrastructure Engineer",
        url="https://www.linkedin.com/jobs/view/999/", first_seen=t0, alert_state="sent",
    )
    wd_url = "https://glbx.wd3.myworkdayjobs.com/External/job/USA-Remote/Security-Infrastructure-Engineer_R-1"
    wd_id = insert_job(
        db, uid="wd:glbx", source="workday", company_name="glbx", company_key="glbx",
        title="Security Infrastructure Engineer", url=wd_url, company_id=42,
        description=BASE_DESC, first_seen=t0 + 300,
    )
    dup, why = recheck_dup(db, wd_id)
    assert dup == li_id
    # Direct ATS URL copied onto the LinkedIn original
    li_extra = json.loads(db.val("SELECT extra FROM jobs WHERE id=?", (li_id,)))
    assert li_extra["direct_url"] == wd_url


def test_distinct_roles_at_same_company_never_collapsed(env):
    cfg, db = env
    t0 = time.time() - 600
    j1 = insert_job(
        db, uid="li:m1", source="linkedin", company_name="Mistral", company_key="mistral",
        title="Site Reliability Engineer, Mistral Cloud", url="https://www.linkedin.com/jobs/view/10/",
        description=BASE_DESC, first_seen=t0, alert_state="sent",
    )
    j2 = insert_job(
        db, uid="li:m2", source="linkedin", company_name="Mistral", company_key="mistral",
        title="Site Reliability Engineer, Fleet Health & Delivery", url="https://www.linkedin.com/jobs/view/11/",
        description=DISTINCT_DESC, first_seen=t0 + 10,
    )
    jac, ov = desc_similarity(BASE_DESC, DISTINCT_DESC)
    assert jac < 0.2
    dup, _ = recheck_dup(db, j2)
    assert dup is None


def test_queue_alert_blocks_duplicate_even_if_later_board_alerted_first(env):
    cfg, db = env
    t0 = time.time() - 600
    # LinkedIn discovered first (waiting for detail fetch), Greenhouse discovered 2m later and alerted first
    li_id = insert_job(
        db, uid="li:race", source="linkedin", company_name="Umbrella", company_key="umbrella",
        title="Senior Site Reliability Engineer", url="https://www.linkedin.com/jobs/view/20/",
        description=BASE_DESC, first_seen=t0, alert_state="none",
    )
    gh_id = insert_job(
        db, uid="gh:race", source="greenhouse", company_name="Umbrella", company_key="umbrella",
        title="Senior Site Reliability Engineer", url="https://boards.greenhouse.io/umbrella/jobs/123",
        description=BASE_DESC, first_seen=t0 + 120, company_id=7, alert_state="sent",
    )
    # Now LinkedIn tries to queue an alert -> suppressed against the already-sent Greenhouse copy
    queue_alert(db, li_id, {"mode": "llm"})
    li = db.one("SELECT dup_of, alert_state FROM jobs WHERE id=?", (li_id,))
    assert li["dup_of"] == gh_id
    assert li["alert_state"] == "suppressed"
    assert db.val("SELECT COUNT(*) FROM notifications WHERE job_id=?", (li_id,)) == 0
