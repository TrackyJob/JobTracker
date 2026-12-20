import json
import time

import pytest

from jobsearcher.boards import parse_li_cards
from jobsearcher.config import load_config
from jobsearcher.db import DB
from jobsearcher.matcher import IN_PERSON
from jobsearcher.review import Reviewer, job_message, remote_contradicted

OFFICE_DESC = "We build identity security on AWS with Terraform, EKS and Prometheus. " * 10
REMOTE_DESC = OFFICE_DESC + "This position is fully remote within the United States."
SILENT_DESC = OFFICE_DESC   # says nothing about where the work happens
ONSITE_DESC = OFFICE_DESC + "This role is on-site at our Austin office five days a week."


def li_card(title, location):
    return (f'<li><div data-entity-urn="urn:li:jobPosting:1"><h3 class="base-search-card__title">{title}</h3>'
            f'<h4 class="base-search-card__subtitle"><a>Acme</a></h4><span class="job-search-card__location">{location}</span>'
            f'<time datetime="2026-11-26">1 hour ago</time></div></li>')


def test_linkedin_card_records_filter_guess():
    j = parse_li_cards(li_card("Senior Backend Engineer", "Austin, TX"), time.time())[0]
    assert j.remote is True and j.extra["remote_assumed"] == "linkedin"
    j = parse_li_cards(li_card("Senior Backend Engineer (Remote)", "Austin, TX"), time.time())[0]
    assert j.remote is True and "remote_assumed" not in j.extra
    j = parse_li_cards(li_card("Senior Backend Engineer (Hybrid)", "Austin, TX"), time.time())[0]
    assert j.remote is False


@pytest.fixture
def env(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    db = DB(tmp_path / "t.db")
    return cfg, db


def row(db, desc, location="Austin, TX", extra=None, source="linkedin", title="Senior Backend Engineer", company="Acme"):
    ckey = company.lower().replace(" ", "")
    db.x("INSERT INTO jobs(uid,source,company_name,company_key,ext_id,title,location,remote,workplace,url,first_seen,last_seen,"
         "description,extra,match,fresh,llm_state) VALUES(?,?,?,?,?,?,?,1,'remote','https://x',?,?,?,?,1,1,'pending')",
         (f"u{time.time_ns()}", source, company, ckey, str(time.time_ns()), title, location, time.time(), time.time(), desc,
          json.dumps(extra or {})))
    return db.one("SELECT * FROM jobs ORDER BY id DESC LIMIT 1")


def apply(cfg, db, j, verdict="good"):
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm
    rv._apply(j, {"verdict": verdict, "fit_score": 82, "us_remote_eligible": "yes", "home_state_ok": "yes", "caveats": []})
    return db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))


def test_remote_tag_with_silent_posting_counts_as_remote(env):
    """Regression case: LinkedIn says remote, location 'Florida, United States', the description never
    mentions where the work happens. That's a remote job: it alerts."""
    cfg, db = env
    j = row(db, SILENT_DESC, location="Florida, United States")
    assert "remote (LinkedIn's tag" in job_message(j) and not remote_contradicted(j)
    j = apply(cfg, db, j)
    assert j["llm_verdict"] == "good" and j["alert_state"] == "pending"


def test_remote_tag_contradicted_by_onsite_posting_is_held(env):
    cfg, db = env
    j = row(db, ONSITE_DESC)
    assert remote_contradicted(j)
    j = apply(cfg, db, j)
    assert j["llm_verdict"] == "conditional" and j["alert_state"] != "pending"
    assert "on-site" in json.loads(j["llm_json"])["hold_condition"]


def test_posting_that_says_remote_is_never_held(env):
    cfg, db = env
    for j in (row(db, REMOTE_DESC), row(db, REMOTE_DESC + " Occasional on-site visits."), row(db, ONSITE_DESC, source="greenhouse")):
        assert not remote_contradicted(j)
    j = row(db, ONSITE_DESC, source="indeed", extra={"remote_assumed": "indeed"})
    assert remote_contradicted(j) and "Indeed's tag" in job_message(j)


@pytest.mark.parametrize("text,hit", [
    ("This is an on-site role in Reston, VA.", True),
    ("Hybrid: 3 days a week in the office.", True),
    ("Work in person at our Denver HQ.", True),
    ("You will report to our downtown office daily.", True),
    ("Candidates must live within commuting distance of Boston.", True),
    ("Must reside in the Dallas-Fort Worth area.", True),
    ("Local candidates only.", True),
    ("Relocation required to Seattle.", True),
    ("We are a travel and hospitality marketplace with an international team.", False),
    ("Our office culture values ownership.", False),
    ("Monitor on-call rotations and incident response.", False),
])
def test_in_person_language(text, hit):
    assert bool(IN_PERSON.search(text)) is hit


def test_company_remote_history_from_its_own_board(env):
    from jobsearcher.review import company_remote_history
    cfg, db = env
    db.x("INSERT INTO companies(ats,slug,name,company_key,status,tier) VALUES('greenhouse','acme','Acme','acme','active','hot')")
    cid = db.val("SELECT id FROM companies")
    for i, (rem, wp) in enumerate([(1, "remote")] * 3 + [(0, "hybrid"), (0, "onsite")]):
        db.x("INSERT INTO jobs(uid,source,company_id,company_name,company_key,ext_id,title,remote,workplace,url,first_seen,last_seen) "
             "VALUES(?,?,?,?,?,?,?,?,?,?,?,?)", (f"gh{i}", "greenhouse", cid, "Acme", "acme", str(i), "Engineer", rem, wp, "u",
                                                  time.time(), time.time()))
    j = dict(row(db, SILENT_DESC))
    hist = company_remote_history(db, j)
    assert hist == "5 other postings on Acme own careers site: 3 say remote, 1 hybrid, 1 on-site, 0 just name an office location"
    j["company_remote"] = hist
    assert "company remote history: 5 other postings" in job_message(j)
    assert company_remote_history(db, dict(row(db, SILENT_DESC), company_key="nobody")) is None


def test_alert_shows_remote_confidence(env):
    from jobsearcher.notify import job_embed
    cfg, db = env
    j = row(db, SILENT_DESC)
    db.x("UPDATE jobs SET llm_json=?, llm_verdict='good' WHERE id=?",
         (json.dumps({"verdict": "good", "fit_score": 80, "remote_confidence": 85, "remote_basis": "Remote-first company."}), j["id"]))
    e = job_embed(db.one("SELECT * FROM jobs WHERE id=?", (j["id"],)), {"mode": "llm"})
    f = next(x for x in e["fields"] if x["name"].startswith("Remote confidence"))
    assert f["name"] == "Remote confidence 85%" and f["value"] == "Remote-first company."


@pytest.mark.parametrize("rc,verdict,alerted", [(85, "good", True), (40, "good", True), (39, "conditional", False), (None, "good", True)])
def test_low_remote_confidence_goes_to_digest(env, rc, verdict, alerted):
    cfg, db = env
    cfg.raw["llm"]["min_remote_confidence"] = 40
    j = row(db, REMOTE_DESC)
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm
    data = {"verdict": "good", "fit_score": 82, "us_remote_eligible": "yes", "home_state_ok": "yes", "caveats": [],
            "remote_basis": "Company is mostly on-site."}
    if rc is not None:
        data["remote_confidence"] = rc
    rv._apply(j, data)
    j = db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
    assert j["llm_verdict"] == verdict and (j["alert_state"] == "pending") is alerted
    if not alerted:
        assert "39%" in json.loads(j["llm_json"])["hold_condition"]
        assert j["llm_score"] <= 39


def test_unconfident_remote_cannot_be_good_fit_under_default_floor(env):
    cfg, db = env
    assert cfg.llm["min_remote_confidence"] == 80
    j = row(db, SILENT_DESC, location="Wisconsin, United States", extra={"remote_assumed": "linkedin"})
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm
    rv._apply(j, {"verdict": "strong", "fit_score": 92, "us_remote_eligible": "yes", "home_state_ok": "yes",
                  "remote_confidence": 75, "remote_basis": "LinkedIn tag only.", "caveats": []})
    j = db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
    assert j["llm_verdict"] == "conditional"
    assert j["llm_score"] <= 65
    assert j["alert_state"] != "pending"
    assert "75%" in json.loads(j["llm_json"])["hold_condition"]


def test_hourly_contract_suppresses_discord_alert_by_default(env):
    cfg, db = env
    assert cfg.llm["suppress_hourly_contract_alerts"] is True
    j = row(db, REMOTE_DESC, extra={"employment_type": "Contract"})
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm
    rv._apply(j, {"verdict": "good", "fit_score": 84, "us_remote_eligible": "yes", "home_state_ok": "yes",
                  "remote_confidence": 92, "employment_type": "12-month W2 contract", "salary": "$75/hr on W2",
                  "caveats": []})
    j = db.one("SELECT * FROM jobs WHERE id=?", (j["id"],))
    assert j["llm_verdict"] == "good"
    assert j["alert_state"] == "suppressed"
    assert j["alert_reason"] == "hourly contract"

    # Salaried contract still alerts
    j2 = row(db, REMOTE_DESC, extra={"employment_type": "Contract"}, company="BetaCo", title="Cloud Platform Engineer")
    rv._apply(j2, {"verdict": "good", "fit_score": 84, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 92, "employment_type": "contract", "salary": "$140,000 - $160,000",
                   "caveats": []})
    j2 = db.one("SELECT * FROM jobs WHERE id=?", (j2["id"],))
    assert j2["alert_state"] == "pending"

    # Disabling the flag lets hourly contracts alert again
    cfg.raw["llm"]["suppress_hourly_contract_alerts"] = False
    j3 = row(db, REMOTE_DESC + " Unique AWS platform scope.", extra={"employment_type": "Contract"}, company="GammaCo", title="Principal SRE")
    rv._apply(j3, {"verdict": "good", "fit_score": 84, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 92, "employment_type": "contract", "salary": "$75/hr on W2",
                   "caveats": []})
    j3 = db.one("SELECT * FROM jobs WHERE id=?", (j3["id"],))
    assert j3["alert_state"] == "pending"


def test_agency_hire_penalized_and_flagged_but_still_alerted(env):
    from jobsearcher.extract import is_agency_hire
    from jobsearcher.notify import job_embed

    raleigh_desc = (
        "We are searching for a Sr. Backend Engineer. This is a full-time permanent hire "
        "position with our client in Raleigh North Carolina. You can work 100% remote (anywhere in USA)."
    )
    assert is_agency_hire(raleigh_desc, None) == 1
    assert is_agency_hire("Hiring on behalf of our confidential client for an AWS SRE.", None) == 1
    assert is_agency_hire("You will collaborate with our clients to design AWS cloud platforms.", None) == 0
    assert is_agency_hire("Direct company role.", {"looks_like_copy_or_agency": True}) == 1

    cfg, db = env
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm

    # 1) Model missed looks_like_copy_or_agency, text heuristic catches it -> -10 fit, stays good & alerts
    j1 = row(db, raleigh_desc)
    rv._apply(j1, {"verdict": "good", "fit_score": 84, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 99, "looks_like_copy_or_agency": False, "caveats": []})
    j1 = db.one("SELECT * FROM jobs WHERE id=?", (j1["id"],))
    lj1 = json.loads(j1["llm_json"])
    assert j1["llm_verdict"] == "good"
    assert j1["llm_score"] == 74
    assert j1["alert_state"] == "pending"
    assert lj1["looks_like_copy_or_agency"] is True
    assert lj1["agency_penalty"] == 10
    assert lj1["raw_fit_score"] == 84
    assert any("agency" in c.lower() for c in lj1["caveats"])

    # Discord embed flags agency + work context + employment type cleanly
    emb = job_embed(j1, {"mode": "llm"})
    assert "Agency hire (-10)" in emb["description"]

    j_ctx = row(db, REMOTE_DESC + " Customer cloud advisory delivery.", company="ConsultCo", title="AWS Cloud Consultant")
    rv._apply(j_ctx, {"verdict": "strong", "fit_score": 90, "us_remote_eligible": "yes", "home_state_ok": "yes",
                      "remote_confidence": 95, "employment_type": "full-time", "level": "senior",
                      "aws_centrality": "core", "work_context": "consultancy",
                      "work_context_note": "Client AWS migrations & managed services",
                      "looks_like_copy_or_agency": False, "caveats": []})
    j_ctx = db.one("SELECT * FROM jobs WHERE id=?", (j_ctx["id"],))
    emb_ctx = job_embed(j_ctx, {"mode": "llm"})
    fields = {f["name"]: f["value"] for f in emb_ctx["fields"]}
    assert fields["Role / Context"] == "Consultancy — Client AWS migrations & managed services"
    assert "full-time" in fields["Level / AWS"]

    # 2) Strong agency role (91) penalized by 10 -> 81, demoted strong -> good, still alerts
    j2 = row(db, "Our staffing agency is recruiting for a Kubernetes SRE supporting multi-region EKS clusters " * 8 + "Fully remote US.", company="StaffingCo", title="Site Reliability Engineer")
    rv._apply(j2, {"verdict": "strong", "fit_score": 91, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 95, "looks_like_copy_or_agency": True,
                   "caveats": ["Staffing agency listing for an unnamed client."]})
    j2 = db.one("SELECT * FROM jobs WHERE id=?", (j2["id"],))
    assert j2["llm_verdict"] == "good"
    assert j2["llm_score"] == 81
    assert j2["alert_state"] == "pending"

    # 3) Direct company role is untouched
    j3 = row(db, "Direct SaaS company hiring a Principal Platform Engineer to own Terraform and observability " * 8 + "Fully remote US.", company="DirectSaaS", title="Principal Platform Engineer")
    rv._apply(j3, {"verdict": "strong", "fit_score": 91, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 95, "looks_like_copy_or_agency": False, "caveats": []})
    j3 = db.one("SELECT * FROM jobs WHERE id=?", (j3["id"],))
    assert j3["llm_verdict"] == "strong"
    assert j3["llm_score"] == 91
    assert j3["alert_state"] == "pending"


def test_matches_and_holds_route_to_separate_discord_webhooks(env):
    import asyncio
    from jobsearcher.notify import Notifier, job_embed

    cfg, db = env
    cfg.env["DISCORD_WEBHOOK_URL"] = "https://discord.example/alerts"
    cfg.env["DISCORD_HOLDS_WEBHOOK_URL"] = "https://discord.example/holds"
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm

    j_match = row(db, "Direct SaaS company building AWS EKS platform with Terraform and GitHub Actions " * 8 + "Fully remote US.",
                  company="AlertCo", title="Senior Platform Engineer")
    rv._apply(j_match, {"verdict": "strong", "fit_score": 93, "us_remote_eligible": "yes", "home_state_ok": "yes",
                        "remote_confidence": 96, "remote_basis": "Explicitly remote US.", "work_context": "product_platform",
                        "work_context_note": "B2B SaaS platform on AWS", "employment_type": "full-time", "caveats": []})

    j_hold = row(db, "Enterprise healthcare group modernizing Kubernetes clusters across cloud regions " * 8 + "Remote possible.",
                 company="HoldCo", title="Site Reliability Engineer")
    rv._apply(j_hold, {"verdict": "conditional", "fit_score": 68, "us_remote_eligible": "unclear", "home_state_ok": "unclear",
                       "remote_confidence": 65, "remote_basis": "City listed, silent body.",
                       "hold_condition": "Confirm fully remote from home state.",
                       "work_context": "enterprise_it", "work_context_note": "Internal healthcare cloud infra",
                       "employment_type": "full-time", "caveats": ["Remote not explicit."]})

    j_stretch = row(db, "Staff infrastructure engineering role owning multi-cloud service mesh architecture " * 8 + "Fully remote US.",
                    company="StretchCo", title="Staff Infrastructure Engineer")
    rv._apply(j_stretch, {"verdict": "stretch", "fit_score": 62, "us_remote_eligible": "yes", "home_state_ok": "yes",
                          "remote_confidence": 92, "remote_basis": "Explicitly remote.",
                          "work_context": "product_platform", "work_context_note": "Developer tooling platform",
                          "employment_type": "full-time", "caveats": ["Staff scope reach."]})

    # Hourly contract hold is still suppressed from the holds channel
    j_hourly_hold = row(db, "Short contract AWS migration assignment for external enterprise client " * 8 + "Remote US.",
                        company="HourlyHoldCo", title="AWS Backend Consultant", extra={"employment_type": "Contract"})
    rv._apply(j_hourly_hold, {"verdict": "stretch", "fit_score": 60, "us_remote_eligible": "yes", "home_state_ok": "yes",
                              "remote_confidence": 90, "employment_type": "contract", "salary": "$75/hr", "caveats": []})

    # Verify DB notification kinds & alert_state separation
    notifs = {r["job_id"]: r["kind"] for r in db.all("SELECT job_id, kind FROM notifications")}
    assert notifs == {j_match["id"]: "job", j_hold["id"]: "hold", j_stretch["id"]: "hold"}
    assert db.val("SELECT alert_state FROM jobs WHERE id=?", (j_match["id"],)) == "pending"
    assert db.val("SELECT alert_state FROM jobs WHERE id=?", (j_hold["id"],)) == "suppressed"
    assert db.val("SELECT alert_state FROM jobs WHERE id=?", (j_stretch["id"],)) == "suppressed"

    # Verify Notifier routes each kind to the right webhook and renders Hold condition
    sent_calls = []

    class FakeResp:
        status = 204

    class FakeNet:
        async def post(self, url, payload, **kw):
            sent_calls.append((url, payload))
            return FakeResp()

    n = Notifier(cfg, db, FakeNet())
    assert asyncio.run(n.loop_once()) == 3
    by_title = {p["embeds"][0]["title"]: (u, p["embeds"][0]) for u, p in sent_calls}
    assert by_title["Senior Platform Engineer — AlertCo"][0].startswith("https://discord.example/alerts")
    assert by_title["Site Reliability Engineer — HoldCo"][0].startswith("https://discord.example/holds")
    assert by_title["Staff Infrastructure Engineer — StretchCo"][0].startswith("https://discord.example/holds")
    hold_fields = {f["name"]: f["value"] for f in by_title["Site Reliability Engineer — HoldCo"][1]["fields"]}
    assert hold_fields["Hold condition"] == "Confirm fully remote from home state."
    # Only the job match becomes alert_state='sent'; holds stay suppressed in Holds view
    assert db.val("SELECT alert_state FROM jobs WHERE id=?", (j_match["id"],)) == "sent"
    assert db.val("SELECT alert_state FROM jobs WHERE id=?", (j_hold["id"],)) == "suppressed"
    assert db.val("SELECT alert_state FROM jobs WHERE id=?", (j_stretch["id"],)) == "suppressed"
