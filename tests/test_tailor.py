import asyncio
import json
import time
from pathlib import Path

import pytest

from jobsearcher.config import load_config
from jobsearcher.dashboard import Api, BadRequest
from jobsearcher.db import DB
from jobsearcher.notify import Notifier
from jobsearcher.review import Reviewer
from jobsearcher.tailor import (
    ResumeTailor,
    audit_tailored,
    build_tailor_prompt,
    queue_resume,
    render_resume_html,
    resume_settings,
    save_resume_settings,
)

SAMPLE_BANK = {
    "header": {
        "name": "Jane Doe",
        "phone": "555.010.0199",
        "email": "jane.doe@example.com",
        "linkedin": "linkedin.com/in/example",
        "location_line": "Remote, USA",
    },
    "layout": {
        "font": 'Arial, "Liberation Sans", sans-serif',
        "margin": "1.0in 0.75in 0.85in 1.0in",
        "header_name_pt": 14,
        "header_sub_pt": 12,
        "header_line_height": 1.32,
        "body_pt": 10.5,
        "body_line_height": 1.73,
    },
    "roles": [
        {
            "id": "acme",
            "title": "Backend Engineer at Acme Corp (Remote)",
            "dates": "March 2020 to August 2026",
            "base_bullets": ["b1", "b2", "b3", "b4", "b5", "b6"],
            "verified_experience": {"aws": ["Amazon EKS", "Terraform", "Atlantis"]},
        },
        {
            "id": "globex",
            "title": "Software Engineer at Globex (Remote)",
            "dates": "February 2015 to March 2020",
            "base_bullets": ["r1", "r2", "r3", "r4", "r5", "r6"],
            "verified_experience": {"clouds": ["AWS", "Jenkins", "Ansible"]},
        },
    ],
    "do_not_claim": ["ArgoCD", "Datadog", "HIPAA"],
}

SAMPLE_OUT = {
    "recent_bullets": [f"Acme bullet {i} with AWS, Terraform, and EKS." for i in range(1, 7)],
    "previous_bullets": [f"Globex bullet {i} with AWS, Jenkins, and Ansible." for i in range(1, 7)],
    "changes_summary": ["Highlighted Terraform and EKS."],
    "gaps_not_claimed": ["Datadog"],
}


@pytest.fixture
def env(tmp_path):
    cfg = load_config()
    cfg.data_dir = tmp_path
    (tmp_path / "resume_bank.json").write_text(json.dumps(SAMPLE_BANK))
    db = DB(cfg.db_path)
    return cfg, db


def insert_job(db, uid="u1", company="Acme", title="Senior Backend Engineer"):
    now = time.time()
    db.x(
        "INSERT INTO jobs(uid,source,company_name,company_key,ext_id,title,location,remote,workplace,url,"
        "first_seen,last_seen,description,match,role_match,fresh,llm_state) "
        "VALUES(?,?,?,?,?,?,'United States',1,'remote','https://x',?,?,?,1,1,1,'pending')",
        (uid, "greenhouse", company, company.lower(), uid, title, now, now,
         "AWS EKS Terraform GitHub Actions role. " * 20),
    )
    return db.one("SELECT * FROM jobs WHERE uid=?", (uid,))


def test_audit_catches_leaks_and_fake_metrics():
    clean = audit_tailored(SAMPLE_BANK, {
        "recent_bullets": [
            "Built our cloud platform with Kubernetes so gyms stayed online.",
            "Automated Amazon EKS upgrades with Lambda checks and Cluster Autoscaler.",
            "Standardized Infrastructure as Code with Terraform, Helm, and Atlantis.",
            "Built GitHub Actions CI/CD pipelines tracked in Jira.",
            "Handled production on-call with CloudWatch, Prometheus, and Grafana.",
            "Supported PCI and SOC 2 compliance with Wiz, IAM, and KMS.",
        ],
        "previous_bullets": [
            "Built Linux servers on AWS for customer workloads.",
            "Consulted across Azure and Google Cloud with Docker, Chef, and Ansible.",
            "Configured VPC networking, Route 53, and WAF.",
            "Automated builds with Python, Bash, and Jenkins.",
            "Managed Aurora MySQL backups and disaster recovery.",
            "Investigated outages with New Relic and Opsgenie.",
        ],
    })
    assert clean == {"leaks": [], "fake_metrics": [], "repeated": []}
    dirty = audit_tailored(SAMPLE_BANK, {
        "recent_bullets": [
            "Used ArgoCD and Datadog and Terraform to cut downtime by 45% and save $50,000.",
            "Also used Terraform again in another bullet.",
        ],
        "previous_bullets": ["Supported HIPAA workloads."],
    })
    assert set(dirty["leaks"]) == {"ArgoCD", "Datadog", "HIPAA"}
    assert "45%" in dirty["fake_metrics"] and "$50" in dirty["fake_metrics"]
    assert "Recent: Terraform" in dirty["repeated"]


def test_prompt_and_html_include_keyword_rule_and_exact_layout(env):
    cfg, db = env
    j = insert_job(db)
    p = build_tailor_prompt(SAMPLE_BANK, j)
    assert "3 to 6 relevant verified keywords" in p
    assert "stretch to 7-8" in p
    assert "NO REPEATING KEYWORDS WITHIN THE SAME ROLE" in p
    html_doc = render_resume_html(SAMPLE_BANK, SAMPLE_OUT)
    assert "line-height: 1.73" in html_doc
    assert "font-size: 14pt" in html_doc
    assert "font-size: 12pt" in html_doc
    assert "Jane Doe" in html_doc


def test_hybrid_auto_tailor_on_strong_and_live_toggle_off(env):
    cfg, db = env
    rv = Reviewer.__new__(Reviewer)
    rv.db, rv.cfg, rv.llm = db, cfg, cfg.llm

    # 1) Strong verdict queues resume automatically
    j1 = insert_job(db, "s1", "StrongCo", "Senior Platform Engineer")
    rv._apply(j1, {"verdict": "strong", "fit_score": 94, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 96, "caveats": []})
    assert db.one("SELECT status FROM resumes WHERE job_id=?", (j1["id"],))["status"] == "pending"

    # 2) Good verdict does NOT auto-tailor under default auto_verdicts=["strong"]
    j2 = insert_job(db, "g1", "GoodCo", "Backend Engineer")
    rv._apply(j2, {"verdict": "good", "fit_score": 82, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 95, "caveats": []})
    assert db.one("SELECT status FROM resumes WHERE job_id=?", (j2["id"],)) is None

    # 3) Flipping live toggle auto_enabled=False stops auto-tailoring even for strong
    save_resume_settings(db, cfg, {"auto_enabled": False})
    j3 = insert_job(db, "s2", "StrongCo2", "Staff SRE")
    rv._apply(j3, {"verdict": "strong", "fit_score": 95, "us_remote_eligible": "yes", "home_state_ok": "yes",
                   "remote_confidence": 97, "caveats": []})
    assert db.one("SELECT status FROM resumes WHERE job_id=?", (j3["id"],)) is None

    # 4) Flipping master enabled=False blocks dashboard on-demand button too
    save_resume_settings(db, cfg, {"enabled": False})
    api = Api(cfg)
    with pytest.raises(BadRequest, match="turned off"):
        api.request_resume(j2["id"], {})
    # Re-enabling lets dashboard button queue on-demand
    api.set_resume_settings({"enabled": True})
    res = api.request_resume(j2["id"], {})
    assert res["ok"] and res["resume"]["status"] == "pending"


def test_notifier_waits_for_pending_resume_then_attaches_pdf(env, monkeypatch):
    cfg, db = env
    cfg.raw.setdefault("resume", {})["polish_backend"] = "none"
    cfg.env["DISCORD_WEBHOOK_URL"] = "https://discord.example/alerts"
    j = insert_job(db, "att1", "AttachCo", "Senior AWS Backend Engineer")
    db.x("UPDATE jobs SET llm_state='done', llm_verdict='strong', llm_score=94, llm_json=? WHERE id=?",
         (json.dumps({"verdict": "strong", "fit_score": 94, "remote_confidence": 95}), j["id"]))
    queue_resume(db, j["id"])
    db.x("INSERT INTO notifications(kind,job_id,payload,created_at,next_try_at) VALUES('job',?,?,?,?)",
         (j["id"], json.dumps({"mode": "llm"}), time.time(), time.time()))

    calls = []

    class FakeResp:
        status = 200

    class FakeNet:
        async def post(self, url, json_body=None, **kw):
            calls.append((url, json_body, kw))
            return FakeResp()

    n = Notifier(cfg, db, FakeNet())
    # While resume is pending and fresh (<120s), Notifier defers instead of sending without PDF
    assert asyncio.run(n.loop_once()) == 0
    assert calls == []

    # Now finish tailoring via ResumeTailor (mocking Codex & Chrome PDF write)
    async def fake_codex(c, b, row, timeout=90.0):
        return dict(SAMPLE_OUT)

    async def fake_pdf(html_doc, pdf_path: Path):
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\n%fake\n")
        return 1

    monkeypatch.setattr("jobsearcher.tailor.call_codex_tailor", fake_codex)
    monkeypatch.setattr("jobsearcher.tailor.render_resume_pdf", fake_pdf)
    tailor = ResumeTailor(cfg, db)
    assert asyncio.run(tailor.loop_once()) == 1

    # Make notification immediately due and run Notifier -> sends multipart with PDF attached!
    db.x("UPDATE notifications SET next_try_at=0 WHERE job_id=?", (j["id"],))
    assert asyncio.run(n.loop_once()) == 1
    assert len(calls) == 1
    url, json_body, kw = calls[0]
    assert url.startswith("https://discord.example/alerts")
    assert json_body is None
    assert "files[0]" in kw["files"]
    fname, fbytes, mime = kw["files"]["files[0]"]
    assert fname.endswith(".pdf") and fbytes.startswith(b"%PDF") and mime == "application/pdf"
    payload = json.loads(kw["data"]["payload_json"])
    assert any("Tailored Resume" in f["name"] for f in payload["embeds"][0]["fields"])

    # Dashboard API serves the generated PDF
    api = Api(cfg)
    pdf_info = api.resume_pdf(j["id"])
    assert pdf_info is not None and pdf_info[0].read_bytes().startswith(b"%PDF")


def test_agy_polish_pass_and_graceful_fallback(env, tmp_path, monkeypatch):
    import stat
    from jobsearcher.tailor import TAILOR_SCHEMA, call_agy_polish

    cfg, db = env
    j = insert_job(db, "pol1", "PolishCo", "Senior Backend Engineer")

    polished_out = {
        "recent_bullets": [
            "Built our cloud platform with Kubernetes so gyms stayed online.",
            "Automated Amazon EKS upgrades with Lambda checks and Cluster Autoscaler.",
            "Standardized Infrastructure as Code with Terraform, Helm, and Atlantis.",
            "Built GitHub Actions CI/CD pipelines tracked in Jira.",
            "Handled production on-call with CloudWatch, Prometheus, and Grafana.",
            "Supported PCI and SOC 2 compliance with Wiz, IAM, and KMS.",
        ],
        "previous_bullets": [
            "Built Linux servers on AWS for customer workloads.",
            "Consulted across Azure and Google Cloud with Docker, Chef, and Ansible.",
            "Configured VPC networking, Route 53, and WAF.",
            "Automated builds with Python, Bash, and Jenkins.",
            "Managed Aurora MySQL backups and disaster recovery.",
            "Investigated outages with New Relic and Opsgenie.",
        ],
        "changes_summary": ["Polished phrasing for natural plain-English flow."],
        "gaps_not_claimed": ["Datadog"],
    }

    # Fake agy CLI script recording argv + schema and returning structured_output envelope
    log_file = tmp_path / "agy_call.json"
    fake_agy = tmp_path / "agy"
    fake_agy.write_text(f"""#!/usr/bin/env python3
import json, sys
argv = sys.argv[1:]
sp = argv[argv.index("--json-schema") + 1] if "--json-schema" in argv else None
json.dump({{"argv": argv, "schema": json.loads(open(sp).read()) if sp else None}}, open({str(log_file)!r}, "w"))
print(json.dumps({{"status": "SUCCESS", "structured_output": {json.dumps(polished_out)}, "response": ""}}))
""")
    fake_agy.chmod(fake_agy.stat().st_mode | stat.S_IEXEC)
    cfg.raw.setdefault("resume", {})["agy_path"] = str(fake_agy)

    res = asyncio.run(call_agy_polish(cfg, SAMPLE_BANK, j, SAMPLE_OUT, {"leaks": [], "fake_metrics": [], "repeated": []}))
    assert res["recent_bullets"][0].startswith("Built our cloud platform")
    assert res["_meta"]["polish_backend"] == "agy"
    assert res["_meta"]["polish_model"] == "gemini-4-neon"
    call = json.loads(log_file.read_text())
    assert call["schema"] == TAILOR_SCHEMA
    assert "-p" in call["argv"] and "--disable-slash-commands" in call["argv"]
    assert call["argv"][call["argv"].index("--model") + 1] == "gemini-4-neon"
    assert call["argv"][call["argv"].index("--output-format") + 1] == "json"

    # Graceful fallback: if agy fails (e.g. not signed in), ResumeTailor still completes with Codex draft
    bad_agy = tmp_path / "agy_unauth"
    bad_agy.write_text("#!/usr/bin/env python3\nimport sys; print('authentication required', file=sys.stderr); sys.exit(1)\n")
    bad_agy.chmod(bad_agy.stat().st_mode | stat.S_IEXEC)
    cfg.raw["resume"]["agy_path"] = str(bad_agy)

    async def fake_codex(c, b, row, timeout=90.0):
        return dict(SAMPLE_OUT)

    async def fake_pdf(html_doc, pdf_path: Path):
        pdf_path.parent.mkdir(parents=True, exist_ok=True)
        pdf_path.write_bytes(b"%PDF-1.4\n%ok\n")
        return 1

    monkeypatch.setattr("jobsearcher.tailor.call_codex_tailor", fake_codex)
    monkeypatch.setattr("jobsearcher.tailor.render_resume_pdf", fake_pdf)
    queue_resume(db, j["id"])
    assert asyncio.run(ResumeTailor(cfg, db).loop_once()) == 1
    row = db.one("SELECT status, data_json FROM resumes WHERE job_id=?", (j["id"],))
    assert row["status"] == "done"
    d = json.loads(row["data_json"])
    assert "authentication required" in d["_meta"]["polish_error"]


def test_dashboard_resume_edit_notes_revises_pdf_and_bumps_revision(env, monkeypatch):
    cfg, db = env
    j = insert_job(db, "ed1", "EditCo", "Senior Platform Engineer")
    api = Api(cfg)

    # Cannot edit before initial resume exists
    with pytest.raises(BadRequest, match="Tailor a resume first"):
        api.edit_resume(j["id"], {"notes": "Make bullet 2 shorter", "backend": "codex"})

    # Seed an existing done resume
    pdf_path = cfg.data_dir / "resumes" / "Jane-Doe-EditCo-1.pdf"
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    pdf_path.write_bytes(b"%PDF-1.4\n%v1\n")
    db.x(
        "INSERT INTO resumes(job_id,status,pdf_path,pdf_name,pages,data_json,created_at,updated_at) "
        "VALUES(?, 'done', ?, ?, 1, ?, ?, ?)",
        (j["id"], str(pdf_path), pdf_path.name, json.dumps({**SAMPLE_OUT, "_meta": {"model": "gpt-6.2-sol", "revision": 1}}),
         time.time(), time.time()),
    )

    # Queue targeted edit via dashboard API
    resp = api.edit_resume(j["id"], {"notes": "Make bullet 1 punchier and mention Atlantis", "backend": "codex"})
    assert resp["ok"] and resp["resume"]["status"] == "pending"
    assert resp["resume"]["edit_notes"] == "Make bullet 1 punchier and mention Atlantis"
    assert resp["resume"]["edit_backend"] == "codex"

    # Run ResumeTailor -> calls call_resume_edit, renders v2 PDF, bumps revision to 2, clears edit_notes
    seen_notes = []

    async def fake_edit(c, b, row, prev, notes, backend="agy", timeout=90.0):
        seen_notes.append((notes, backend))
        return {
            **SAMPLE_OUT,
            "changes_summary": ["Made bullet 1 punchier and added Atlantis."],
            "_meta": {"revision": 2, "last_edit_backend": backend, "last_edit_model": "gpt-6.2-sol", "last_edit_notes": notes},
        }

    async def fake_pdf(html_doc, out_p: Path):
        out_p.parent.mkdir(parents=True, exist_ok=True)
        out_p.write_bytes(b"%PDF-1.4\n%v2\n")
        return 1

    monkeypatch.setattr("jobsearcher.tailor.call_resume_edit", fake_edit)
    monkeypatch.setattr("jobsearcher.tailor.render_resume_pdf", fake_pdf)
    assert asyncio.run(ResumeTailor(cfg, db).loop_once()) == 1
    assert seen_notes == [("Make bullet 1 punchier and mention Atlantis", "codex")]

    updated = api.job(j["id"])["resume"]
    assert updated["status"] == "done"
    assert updated["edit_notes"] is None
    assert updated["data"]["_meta"]["revision"] == 2
    assert updated["data"]["_meta"]["last_edit_notes"] == "Make bullet 1 punchier and mention Atlantis"
    assert api.resume_pdf(j["id"])[0].read_bytes() == b"%PDF-1.4\n%v2\n"
