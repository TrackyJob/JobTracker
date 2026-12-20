import asyncio
import json
import os
import stat
import time

import pytest

from jobsearcher import review
from jobsearcher.config import load_config
from jobsearcher.db import DB

GOOD = {"verdict": "good", "fit_score": 80, "level": "mid", "main_work": "x", "fit_summary": "fits", "caveats": [],
        "hold_condition": "", "us_remote_eligible": "yes", "home_state_ok": "yes", "aws_centrality": "core", "salary": "unlisted",
        "employment_type": "full-time", "education_requirement": "none stated",
        "work_context": "product_platform", "work_context_note": "B2B SaaS platform on AWS/EKS",
        "looks_like_copy_or_agency": False, "is_job_board_listing": False}


def fake_claude(tmp_path, result: dict) -> str:
    """A stand-in `claude` that records its argv/env/stdin and prints `result` as the -p JSON."""
    script = tmp_path / "claude"
    log = tmp_path / "call.json"
    script.write_text(f"""#!/usr/bin/env python3
import json, os, stat, sys
ready = stat.S_ISREG(os.fstat(0).st_mode)
json.dump({{"argv": sys.argv[1:], "stdin_ready": ready, "stdin": sys.stdin.read(), "has_key": "ANTHROPIC_API_KEY" in os.environ,
           "cwd": os.getcwd()}}, open({str(log)!r}, "w"))
print({json.dumps(json.dumps(result))})
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


@pytest.fixture
def cfg(tmp_path, monkeypatch):
    c = load_config()
    c.data_dir = tmp_path
    c.raw.setdefault("llm", {})
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-test-should-not-leak")
    return c


@pytest.fixture
def job(tmp_path):
    db = DB(tmp_path / "t.db")
    db.x("INSERT INTO jobs(uid,source,company_name,ext_id,title,location,url,first_seen,last_seen,description,posted_at) "
         "VALUES('u1','greenhouse','Acme','1','Backend Engineer','Remote - US','https://x',?,?,'AWS Terraform role',?)",
         (time.time(), time.time(), time.time()))
    return db.one("SELECT * FROM jobs WHERE uid='u1'")


def test_call_cli_parses_structured_output_and_hides_api_key(cfg, job, tmp_path):
    cfg.llm["cli_path"] = fake_claude(tmp_path, {"type": "result", "subtype": "success", "is_error": False,
                                                  "structured_output": GOOD, "total_cost_usd": 0.02, "duration_ms": 3000,
                                                  "usage": {"input_tokens": 5, "output_tokens": 400}})
    data = asyncio.run(review.call_cli(cfg, "claude-sonnet-5-5", "medium", "profile text", job))
    assert data["verdict"] == "good" and data["_usage"]["backend"] == "cli" and data["_usage"]["out"] == 400
    call = json.loads((tmp_path / "call.json").read_text())
    assert not call["has_key"], "API key must not reach the CLI, or it bills the API"
    assert "Backend Engineer" in call["stdin"] and "AWS Terraform role" in call["stdin"]
    # a pipe the event loop hasn't written within 3s makes `claude -p` quit with "Input must be provided"
    assert call["stdin_ready"], "prompt must already be on stdin when the CLI starts (a file, not a pipe)"
    argv = call["argv"]
    assert argv[argv.index("--tools") + 1] == "" and "--no-session-persistence" in argv
    assert json.loads(argv[argv.index("--json-schema") + 1]) == review.SCHEMA
    assert "profile text" in argv[argv.index("--system-prompt") + 1]
    assert os.path.realpath(call["cwd"]) == os.path.realpath(tmp_path / "cli-review")


def test_call_cli_errors_raise_clierror(cfg, job, tmp_path):
    cfg.llm["cli_path"] = fake_claude(tmp_path, {"type": "result", "subtype": "error_during_execution", "is_error": True,
                                                  "result": "usage limit reached"})
    with pytest.raises(review.CliError, match="usage limit"):
        asyncio.run(review.call_cli(cfg, "claude-sonnet-5-5", "medium", "p", job))
    cfg.llm["cli_path"] = str(tmp_path / "does-not-exist")
    with pytest.raises(review.CliError, match="not found"):
        asyncio.run(review.call_cli(cfg, "claude-sonnet-5-5", "medium", "p", job))


def test_reviewer_falls_back_to_api_and_pauses_cli(cfg, job, tmp_path, monkeypatch):
    cfg.llm.update({"backend": "cli", "model": "claude-sonnet-5-5", "cli_path": str(tmp_path / "missing"),
                    "cli_fallback_to_api": True, "cli_pause_minutes": 15})
    cfg.env["ANTHROPIC_API_KEY"] = "sk-test"
    r = review.Reviewer(cfg, DB(tmp_path / "t.db"))
    api_calls = []

    async def fake_api(client, model, effort, profile, j):
        api_calls.append(j["id"])
        return dict(GOOD, _usage={"model": model})

    monkeypatch.setattr(review, "call_model", fake_api)
    assert asyncio.run(r.review(job))["verdict"] == "good" and api_calls == [job["id"]]
    assert r.cli_paused_until > time.time() + 800
    # while paused the CLI is not retried
    cfg.llm["cli_path"] = fake_claude(tmp_path, {"subtype": "success", "structured_output": dict(GOOD, verdict="strong")})
    assert asyncio.run(r.review(job))["verdict"] == "good" and len(api_calls) == 2
    r.cli_paused_until = 0
    assert asyncio.run(r.review(job))["verdict"] == "strong" and len(api_calls) == 2


def test_cli_backend_without_api_key_is_ready_and_has_no_fallback(cfg, job, tmp_path):
    cfg.llm.update({"backend": "cli", "cli_path": str(tmp_path / "missing")})
    cfg.env.pop("ANTHROPIC_API_KEY", None)
    assert cfg.llm_ready
    r = review.Reviewer(cfg, DB(tmp_path / "t.db"))
    with pytest.raises(review.CliError):
        asyncio.run(r.review(job))


def fake_codex(tmp_path, events: list[dict], output_obj: dict | None = None, exit_code: int = 0) -> str:
    """A stand-in `codex` that records argv/env/stdin, writes -o if given, and prints JSONL events."""
    script = tmp_path / "codex"
    log = tmp_path / "codex_call.json"
    script.write_text(f"""#!/usr/bin/env python3
import json, os, sys
argv = sys.argv[1:]
out_path = argv[argv.index("-o") + 1] if "-o" in argv else None
schema_path = argv[argv.index("--output-schema") + 1] if "--output-schema" in argv else None
json.dump({{
    "argv": argv,
    "stdin": sys.stdin.read(),
    "has_openai_key": "OPENAI_API_KEY" in os.environ or "CODEX_API_KEY" in os.environ,
    "cwd": os.getcwd(),
    "schema": json.loads(open(schema_path).read()) if schema_path else None,
}}, open({str(log)!r}, "w"))
output_obj = {json.dumps(output_obj)!r}
if out_path and output_obj != "null":
    open(out_path, "w").write(output_obj)
for ev in json.loads({json.dumps(json.dumps(events))}):
    print(json.dumps(ev))
sys.exit({exit_code})
""")
    script.chmod(script.stat().st_mode | stat.S_IEXEC)
    return str(script)


def test_call_codex_parses_output_strips_keys_and_tolerates_reconnect(cfg, job, tmp_path, monkeypatch):
    monkeypatch.setenv("OPENAI_API_KEY", "sk-openai-should-not-leak")
    monkeypatch.setenv("CODEX_API_KEY", "sk-codex-should-not-leak")
    events = [
        {"type": "thread.started", "thread_id": "t1"},
        {"type": "error", "message": "Reconnecting... 1/5 (403 Forbidden)"},
        {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(GOOD)}},
        {"type": "turn.completed", "usage": {"input_tokens": 1200, "cached_input_tokens": 400,
                                             "output_tokens": 220, "reasoning_output_tokens": 50}},
    ]
    cfg.llm["codex_path"] = fake_codex(tmp_path, events, output_obj=GOOD, exit_code=0)
    data = asyncio.run(review.call_codex(cfg, "gpt-6.2-sol", "medium", "profile text", job))
    assert data["verdict"] == "good"
    assert data["_usage"]["backend"] == "codex"
    assert data["_usage"]["model"] == "gpt-6.2-sol"
    assert data["_usage"]["in"] == 1200 and data["_usage"]["out"] == 220 and data["_usage"]["cache_read"] == 400
    call = json.loads((tmp_path / "codex_call.json").read_text())
    assert not call["has_openai_key"], "API key must not reach codex CLI, or it bills the API"
    assert "profile text" in call["stdin"] and "Backend Engineer" in call["stdin"]
    assert call["schema"] == review.SCHEMA
    argv = call["argv"]
    assert argv[:2] == ["exec", "--ephemeral"] and "--ignore-user-config" in argv and "--ignore-rules" in argv
    assert argv[argv.index("-m") + 1] == "gpt-6.2-sol"
    assert argv[argv.index("-c") + 1] == "model_reasoning_effort=medium"
    assert 'approval_policy="never"' in argv
    assert os.path.realpath(call["cwd"]) == os.path.realpath(tmp_path / "codex-review")
    assert not list((tmp_path / "codex-review").glob("out-*.json"))


def test_call_codex_errors_raise_clierror(cfg, job, tmp_path):
    cfg.llm["codex_path"] = fake_codex(tmp_path, [{"type": "turn.failed", "error": {"message": "usage limit reached"}}],
                                       output_obj=None, exit_code=1)
    with pytest.raises(review.CliError, match="usage limit"):
        asyncio.run(review.call_codex(cfg, "gpt-6.2-sol", "medium", "p", job))
    cfg.llm["codex_path"] = str(tmp_path / "does-not-exist")
    with pytest.raises(review.CliError, match="not found"):
        asyncio.run(review.call_codex(cfg, "gpt-6.2-sol", "medium", "p", job))


def test_codex_backend_no_api_fallback_never_calls_anthropic(cfg, job, tmp_path, monkeypatch):
    cfg.llm.update({"backend": "codex", "model": "gpt-6.2-sol", "codex_path": str(tmp_path / "missing"),
                    "cli_fallback_to_api": False})
    cfg.env["ANTHROPIC_API_KEY"] = "sk-test"
    r = review.Reviewer(cfg, DB(tmp_path / "t.db"))
    api_calls = []

    async def fake_api(client, model, effort, profile, j):
        api_calls.append(model)
        return dict(GOOD, _usage={"model": model})

    monkeypatch.setattr(review, "call_model", fake_api)
    with pytest.raises(review.CliError):
        asyncio.run(r.review(job))
    assert api_calls == []


def test_codex_backend_fallback_uses_api_model(cfg, job, tmp_path, monkeypatch):
    cfg.llm.update({"backend": "codex", "model": "gpt-6.2-sol", "api_model": "claude-sonnet-5-5",
                    "codex_path": str(tmp_path / "missing"), "cli_fallback_to_api": True, "cli_pause_minutes": 15})
    cfg.env["ANTHROPIC_API_KEY"] = "sk-test"
    r = review.Reviewer(cfg, DB(tmp_path / "t.db"))
    api_models = []

    async def fake_api(client, model, effort, profile, j):
        api_models.append(model)
        return dict(GOOD, _usage={"model": model})

    monkeypatch.setattr(review, "call_model", fake_api)
    assert asyncio.run(r.review(job))["verdict"] == "good"
    assert api_models == ["claude-sonnet-5-5"]


def test_codex_backend_without_api_key_is_ready(cfg, tmp_path):
    cfg.llm.update({"backend": "codex", "model": "gpt-6.2-sol"})
    cfg.env.pop("ANTHROPIC_API_KEY", None)
    assert cfg.llm_ready
