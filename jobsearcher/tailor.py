"""Stage 3 (optional): Tailor a 1-page resume PDF for a job using the verified experience bank
(data/resume_bank.json), Codex CLI structured output, and headless Chrome PDF rendering."""
from __future__ import annotations

import asyncio
import html as H
import json
import logging
import os
import re
import shutil
import time
from pathlib import Path

from .activity import emit, job_label
from .config import Config
from .db import DB
from .review import CliError, codex_bin

log = logging.getLogger("tailor")

TAILOR_SCHEMA = {
    "type": "object",
    "properties": {
        "recent_bullets": {"type": "array", "items": {"type": "string"}, "minItems": 6, "maxItems": 6},
        "previous_bullets": {"type": "array", "items": {"type": "string"}, "minItems": 6, "maxItems": 6},
        "changes_summary": {
            "type": "array",
            "items": {"type": "string"},
            "description": "4-5 concise bullets explaining what was emphasized or reframed for this role.",
        },
        "gaps_not_claimed": {
            "type": "array",
            "items": {"type": "string"},
            "description": "Key JD requirements intentionally NOT claimed (max 8 items).",
        },
    },
    "required": ["recent_bullets", "previous_bullets", "changes_summary", "gaps_not_claimed"],
    "additionalProperties": False,
}

_CHROME_NAMES = (
    "google-chrome", "google-chrome-stable", "chromium", "chromium-browser", "chrome",
    "/usr/bin/google-chrome", "/usr/bin/chromium",
)
_FAKE_METRIC_RE = re.compile(r"\b\d+(?:\.\d+)?%|\$\d+")


def agy_bin(cfg: Config) -> str:
    return cfg.resume.get("agy_path") or shutil.which("agy") or str(Path.home() / ".local/bin/agy")


def chrome_bin() -> str | None:
    for name in _CHROME_NAMES:
        found = shutil.which(name) if "/" not in name else (name if os.path.exists(name) else None)
        if found:
            return found
    return None


def bank_path(cfg: Config) -> Path:
    raw = (cfg.resume.get("bank_file") or "resume_bank.json").strip()
    p = Path(raw)
    return p if p.is_absolute() else cfg.data_dir / p


def load_bank(cfg: Config) -> dict | None:
    p = bank_path(cfg)
    if not p.exists():
        return None
    try:
        return json.loads(p.read_text())
    except (OSError, ValueError) as e:
        log.warning("could not read resume bank %s: %s", p, e)
        return None


def resume_settings(cfg: Config, db: DB | None = None) -> dict:
    """Effective resume-tailoring settings: config.toml [resume] overlaid with live dashboard overrides."""
    r = cfg.resume
    auto_verdicts = [str(v).lower() for v in r.get("auto_verdicts", ["strong"])]
    out = {
        "enabled": bool(r.get("enabled", True)),
        "auto_enabled": bool(auto_verdicts),
        "auto_verdicts": auto_verdicts,
        "attach_to_discord": bool(r.get("attach_to_discord", True)),
        "polish_enabled": (r.get("polish_backend", "agy") or "none").lower() == "agy",
        "polish_model": r.get("polish_model", "gemini-4-neon"),
        "bank_ready": bank_path(cfg).exists(),
    }
    if db is not None:
        ov = db.cursor_get("resume:settings")
        if isinstance(ov, dict):
            for k in ("enabled", "auto_enabled", "attach_to_discord", "polish_enabled"):
                if k in ov:
                    out[k] = bool(ov[k])
    return out


def save_resume_settings(db: DB, cfg: Config, patch: dict) -> dict:
    cur = db.cursor_get("resume:settings")
    merged = dict(cur) if isinstance(cur, dict) else {}
    for k in ("enabled", "auto_enabled", "attach_to_discord", "polish_enabled"):
        if k in patch:
            merged[k] = bool(patch[k])
    db.cursor_set("resume:settings", merged)
    return resume_settings(cfg, db)


def should_auto_tailor(cfg: Config, db: DB, verdict: str) -> bool:
    s = resume_settings(cfg, db)
    if not (s["enabled"] and s["auto_enabled"] and s["bank_ready"]):
        return False
    allowed = s["auto_verdicts"] or ["strong"]
    return verdict.lower() in allowed


def build_tailor_prompt(bank: dict, j) -> str:
    return (
        "You are tailoring the candidate's resume for a specific job posting using their verified experience bank.\n\n"
        "STRICT RULES:\n"
        "1. BULLET STRUCTURE (exact required format):\n"
        "   - Bullet 1 of EACH role MUST be a plain-English summary of duties that an 8-year-old could understand "
        "and includes 1 to 2 top keywords for this job.\n"
        "   - Bullets 2 through 6 of EACH role MUST follow: Keyword + HOW it was used + the Result of using it "
        "and/or the Reason it was used, packing in 3 to 6 relevant verified keywords per bullet (minimum 3; "
        "may stretch to 7-8 when natural for the context).\n"
        "   - NO REPEATING KEYWORDS WITHIN THE SAME ROLE: once you use a specific tech keyword in a bullet of a role, "
        "do NOT repeat that exact keyword in any other bullet of the same role. You MAY use related/companion terms "
        "across separate bullets to broaden coverage naturally (e.g., a platform name on one bullet and a specific "
        "product from that platform on another; a general practice on one and a concrete tool for it on another).\n"
        "2. NO NUMBERS / METRICS: Never invent percentages, dollar amounts, SLA numbers, or team/server counts "
        "(nonumbers style). Keep the candidate's natural, plain-English, outcome-driven voice.\n"
        "3. ZERO INVENTED TECH: Only mention tools, services, and practices explicitly listed under THAT "
        "employer's verified_experience or base_bullets in <resume_bank>. NEVER claim anything in do_not_claim "
        "or outside the bank, and NEVER put an employer-specific tool under the wrong employer.\n"
        "4. STANDARD-PRACTICE FRAMING: When weaving in a verified tool/service from that employer's bank whose "
        "exact scenario isn't written in base_bullets, write a realistic, standard-practice plain-English HOW + "
        "Result/Reason explaining why engineering teams use it in production.\n"
        "5. Keep exactly 6 bullets for the most recent role (roles[0]) and 6 for the previous role (roles[1]) (~18-30 words per bullet).\n"
        "6. Keep changes_summary to 4-5 short bullets and gaps_not_claimed to key JD requirements intentionally "
        "not claimed (max 8 items).\n\n"
        f"<resume_bank>\n{json.dumps(bank, indent=2)}\n</resume_bank>\n\n"
        "<target_job>\n"
        f"Company: {j['company_name'] or 'Unknown'}\n"
        f"Title: {j['title'] or ''}\n"
        f"Location: {j['location'] or ''}\n"
        f"Description:\n{(j['description'] or '')[:18000]}\n"
        "</target_job>\n\n"
        "Return only the JSON object."
    )


def build_polish_prompt(bank: dict, j, draft: dict, audit: dict) -> str:
    issues = []
    if audit.get("leaks"):
        issues.append(f"REMOVE forbidden terms: {', '.join(audit['leaks'])}")
    if audit.get("fake_metrics"):
        issues.append(f"REMOVE numbers/metrics: {', '.join(audit['fake_metrics'])}")
    if audit.get("repeated"):
        issues.append(f"FIX repeated keywords within the same role: {', '.join(audit['repeated'])}")
    issue_block = ("\nMANDATORY FIXES FROM AUDIT:\n- " + "\n- ".join(issues) + "\n") if issues else ""
    draft_clean = {k: draft.get(k) for k in ("recent_bullets", "previous_bullets", "changes_summary", "gaps_not_claimed")}
    return (
        "You are an expert human editor polishing an engineer's tailored resume draft so every bullet reads "
        "like crisp, natural, idiomatic English written by a sharp senior engineer — NOT stiff or robotic AI prose.\n\n"
        "WHAT TO FIX:\n"
        "- Smooth awkward, wordy, or clunky phrasing into clean, direct, confident plain English matching the candidate's "
        "original voice (see base_bullets in <resume_bank>).\n"
        "- Preserve Bullet 1 of each role as an ultra-clear plain-English summary an 8-year-old could understand "
        "(1-2 top keywords).\n"
        "- Preserve Bullets 2-6 as: Keyword + HOW it was used + Result/Reason, with 3-6 verified keywords per bullet "
        "(3 minimum, up to 7-8 if natural).\n"
        "- STRICT NO-REPEAT RULE: never repeat the exact same tech keyword in two different bullets of the same role "
        "(companion terms, e.g. a platform and a specific product from it, are great).\n"
        "- ZERO INVENTED TECH & ZERO FAKE METRICS: only keep tools/services explicitly in that employer's bank, "
        "never add anything in do_not_claim, never add percentages/dollar/SLA numbers.\n"
        "- Keep 6 bullets for the most recent role and 6 for the previous role (~18-30 words each so it stays 1 page).\n"
        f"{issue_block}\n"
        f"<resume_bank>\n{json.dumps(bank, indent=2)}\n</resume_bank>\n\n"
        f"<target_job>\nCompany: {j['company_name'] or 'Unknown'}\nTitle: {j['title'] or ''}\n</target_job>\n\n"
        f"<draft_to_polish>\n{json.dumps(draft_clean, indent=2)}\n</draft_to_polish>\n\n"
        "Return only the polished JSON object matching the schema."
    )


def build_edit_prompt(bank: dict, j, current_draft: dict, notes: str, audit: dict) -> str:
    draft_clean = {k: current_draft.get(k) for k in ("recent_bullets", "previous_bullets", "changes_summary", "gaps_not_claimed")}
    return (
        "You are editing the candidate's tailored resume according to their specific revision notes.\n\n"
        f"<user_edit_notes>\n{notes.strip()}\n</user_edit_notes>\n\n"
        "RULES:\n"
        "1. Follow <user_edit_notes> carefully while keeping untouched bullets intact unless adjusting them is needed "
        "to maintain flow or avoid repeating a keyword.\n"
        "2. Bullet 1 of each role stays a plain-English summary an 8-year-old could understand (1-2 keywords).\n"
        "3. Bullets 2-6 stay Keyword + HOW it was used + Result/Reason, with 3-6 verified keywords per bullet "
        "(3 min, up to 7-8 if natural) and NO repeated exact tech keywords within the same role.\n"
        "4. ZERO INVENTED TECH & ZERO FAKE METRICS: only use tools/services from that employer's bank unless "
        "explicitly requested in <user_edit_notes>; never add fake percentages or dollar amounts.\n"
        "5. Keep 6 bullets for the most recent role and 6 for the previous role.\n"
        "6. Update changes_summary to briefly describe the edits you applied.\n\n"
        f"<resume_bank>\n{json.dumps(bank, indent=2)}\n</resume_bank>\n\n"
        f"<target_job>\nCompany: {j['company_name'] or 'Unknown'}\nTitle: {j['title'] or ''}\n</target_job>\n\n"
        f"<current_resume>\n{json.dumps(draft_clean, indent=2)}\n</current_resume>\n\n"
        "Return only the revised JSON object matching the schema."
    )


def _extract_forbidden_tokens(bank: dict) -> list[str]:
    out: list[str] = []
    for item in bank.get("do_not_claim") or []:
        # Split slash-separated tool bundles like "ArgoCD" or "Trivy / Snyk / SonarQube"
        if "(" in item:
            item = re.sub(r"\([^)]*\)", "", item)
        for part in re.split(r"\s*/\s*", item):
            tok = part.strip()
            # Only enforce concrete tool/service names (skip long prose sentences)
            if tok and 2 <= len(tok) <= 28 and len(tok.split()) <= 3:
                if tok.lower() not in ("go", "sql", "java", "ruby", "node", "nginx web server"):
                    out.append(tok)
    return out


_TRACKED_TECH_KEYWORDS = [
    "AWS", "Azure", "Google Cloud", "GCP", "Kubernetes", "Docker", "Terraform", "Ansible",
    "GitHub Actions", "Jenkins", "CI/CD", "Linux", "Python", "Go", "Java", "TypeScript", "JavaScript",
    "Node.js", "React", "Rust", "Ruby", "SQL", "PostgreSQL", "MySQL", "Redis", "Kafka", "GraphQL",
    "gRPC", "REST", "Prometheus", "Grafana", "Elasticsearch", "Jira", "Confluence",
]


def _repeated_role_keywords(bullets: list[str]) -> list[str]:
    counts: dict[str, int] = {}
    for b in bullets:
        low = b.lower()
        for kw in _TRACKED_TECH_KEYWORDS:
            if re.search(r"(?<![a-z0-9])" + re.escape(kw.lower()) + r"(?![a-z0-9])", low):
                counts[kw] = counts.get(kw, 0) + 1
    return sorted(k for k, n in counts.items() if n > 1)


def audit_tailored(bank: dict, data: dict) -> dict:
    """Automated safety check for do_not_claim leaks, fabricated %/$ metrics, and repeated role keywords."""
    recent = list(data.get("recent_bullets") or [])
    previous = list(data.get("previous_bullets") or [])
    text = " ".join(recent + previous)
    low = text.lower()
    leaks = []
    for tok in _extract_forbidden_tokens(bank):
        if re.search(r"(?<![a-z0-9])" + re.escape(tok.lower()) + r"(?![a-z0-9])", low):
            leaks.append(tok)
    fake_metrics = _FAKE_METRIC_RE.findall(text)
    repeated = {
        "recent": _repeated_role_keywords(recent),
        "previous": _repeated_role_keywords(previous),
    }
    repeated_flat = [f"Recent: {k}" for k in repeated["recent"]] + [f"Previous: {k}" for k in repeated["previous"]]
    return {"leaks": sorted(set(leaks)), "fake_metrics": sorted(set(fake_metrics)), "repeated": repeated_flat}


def render_resume_html(bank: dict, data: dict) -> str:
    hdr = bank["header"]
    lay = bank.get("layout") or {}
    font = lay.get("font") or 'Arial, "Liberation Sans", sans-serif'
    margin = lay.get("margin") or "1.0in 0.75in 0.85in 1.0in"
    h_name = lay.get("header_name_pt", 14)
    h_sub = lay.get("header_sub_pt", 12)
    h_lh = lay.get("header_line_height", 1.32)
    b_pt = lay.get("body_pt", 10.5)
    b_lh = lay.get("body_line_height", 1.73)

    phone_digits = re.sub(r"[^0-9+]", "", hdr.get("phone", ""))
    linkedin_href = hdr.get("linkedin", "")
    if linkedin_href and not linkedin_href.startswith(("http://", "https://")):
        linkedin_href = "https://" + linkedin_href

    def rb(bs: list[str]) -> str:
        return "\n".join(f"<li>{H.escape(b)}</li>" for b in bs)

    roles = bank["roles"]
    recent_bullets = data.get("recent_bullets") or roles[0]["base_bullets"]
    previous_bullets = data.get("previous_bullets") or roles[1]["base_bullets"]

    return f"""<!doctype html>
<html><head><meta charset="utf-8"><style>
@page {{ size: letter; margin: {margin}; }}
body {{
  font-family: {font};
  font-size: {b_pt}pt;
  line-height: {b_lh};
  color: #000;
  margin: 0;
}}
header {{
  text-align: center;
  line-height: {h_lh};
  margin: 0 0 18pt;
}}
h1 {{
  font-size: {h_name}pt;
  font-weight: 700;
  margin: 0;
}}
.contact, .loc {{
  font-size: {h_sub}pt;
  font-weight: 400;
  margin: 0;
}}
.contact a {{
  color: #1155cc;
  text-decoration: underline;
}}
h2 {{
  font-size: {b_pt}pt;
  font-weight: 700;
  margin: 0 0 3pt;
}}
.role-hd {{
  display: flex;
  justify-content: space-between;
  align-items: baseline;
  font-size: {b_pt}pt;
  font-style: italic;
  font-weight: 400;
  margin: 0;
}}
.role-block + .role-block {{
  margin-top: 18pt;
}}
ul {{
  margin: 0;
  padding-left: 23pt;
}}
li {{
  margin: 0;
}}
</style></head><body>
<header>
  <h1>{H.escape(hdr["name"])}</h1>
  <p class="contact">
    <a href="tel:{H.escape(phone_digits)}">{H.escape(hdr["phone"])}</a> |
    <a href="mailto:{H.escape(hdr["email"])}">{H.escape(hdr["email"])}</a> |
    <a href="{H.escape(linkedin_href)}">{H.escape(hdr["linkedin"])}</a>
  </p>
  <p class="loc">{H.escape(hdr["location_line"])}</p>
</header>
<h2>Work History</h2>
<div class="role-block">
  <div class="role-hd"><span>{H.escape(roles[0]["title"])}</span><span>{H.escape(roles[0]["dates"])}</span></div>
  <ul>{rb(recent_bullets)}</ul>
</div>
<div class="role-block">
  <div class="role-hd"><span>{H.escape(roles[1]["title"])}</span><span>{H.escape(roles[1]["dates"])}</span></div>
  <ul>{rb(previous_bullets)}</ul>
</div>
</body></html>"""


async def render_resume_pdf(html_doc: str, pdf_path: Path) -> int:
    """Render HTML to PDF via headless Chrome and return the page count."""
    chrome = chrome_bin()
    if not chrome:
        raise RuntimeError("No Chrome/Chromium binary found for PDF rendering")
    pdf_path.parent.mkdir(parents=True, exist_ok=True)
    html_path = pdf_path.with_suffix(".html")
    tmp_pdf = pdf_path.with_suffix(".tmp.pdf")
    html_path.write_text(html_doc)
    try:
        proc = await asyncio.create_subprocess_exec(
            chrome, "--headless=new", "--disable-gpu", "--no-pdf-header-footer",
            f"--print-to-pdf={tmp_pdf}", html_path.as_uri(),
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        _, err = await asyncio.wait_for(proc.communicate(), timeout=30.0)
        if proc.returncode != 0 or not tmp_pdf.exists():
            raise RuntimeError(f"Chrome PDF render failed: {err.decode(errors='replace')[:300]}")
        os.replace(tmp_pdf, pdf_path)
    finally:
        for p in (html_path, tmp_pdf):
            try:
                p.unlink(missing_ok=True)
            except OSError:
                pass

    pages = 1
    if shutil.which("pdfinfo"):
        try:
            p2 = await asyncio.create_subprocess_exec(
                "pdfinfo", str(pdf_path), stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE
            )
            out, _ = await asyncio.wait_for(p2.communicate(), timeout=10.0)
            for line in out.decode(errors="replace").splitlines():
                if line.startswith("Pages:"):
                    pages = int(line.split(":", 1)[1].strip())
                    break
        except Exception:
            pass
    return pages


def _clean_agy_env() -> dict[str, str]:
    """Strip nested T3/ACP harness env vars so standalone `agy` uses the user's ~/.gemini/antigravity-cli login."""
    return {
        k: v for k, v in os.environ.items()
        if k != "GEMINI_HOME" and not k.startswith(("ANTIGRAVITY_", "AGY_ACP_"))
    }


async def _run_codex_prompt(cfg: Config, job_id: int, prompt: str, timeout: float = 90.0) -> dict:
    work = cfg.data_dir / "codex-tailor"
    work.mkdir(parents=True, exist_ok=True)
    sf = work / "schema.json"
    schema_text = json.dumps(TAILOR_SCHEMA)
    if not sf.exists() or sf.read_text() != schema_text:
        tmp = work / f"schema-{os.getpid()}-{time.time_ns()}.tmp"
        tmp.write_text(schema_text)
        os.replace(tmp, sf)
    of = work / f"out-{job_id}-{time.time_ns()}.json"
    model = cfg.llm.get("model", "gpt-6.2-sol")
    effort = cfg.llm.get("effort", "medium")
    args = [
        codex_bin(cfg), "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
        "-s", "read-only", "-m", model, "-c", f"model_reasoning_effort={effort}",
        "-c", 'approval_policy="never"', "--output-schema", str(sf), "-o", str(of), "--json", "-",
    ]
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
    t0 = time.time()
    try:
        try:
            proc = await asyncio.create_subprocess_exec(
                *args, cwd=work, env=env,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
            )
        except FileNotFoundError as e:
            raise CliError(f"codex CLI not found ({args[0]})") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise CliError(f"codex timed out after {int(timeout)}s")

        turn_failed: str | None = None
        last_error: str | None = None
        agent_text: str | None = None
        for line in out.decode(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            etype = ev.get("type")
            if etype == "turn.failed":
                err_obj = ev.get("error")
                turn_failed = (err_obj.get("message") if isinstance(err_obj, dict) else None) or json.dumps(ev)
            elif etype == "error":
                last_error = ev.get("message") or json.dumps(ev)
            elif etype == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    agent_text = item["text"]

        if turn_failed:
            raise CliError(turn_failed[:300])
        raw_out = of.read_text().strip() if of.exists() else (agent_text or "").strip()
        if proc.returncode != 0 or not raw_out:
            detail = last_error or err.decode(errors="replace").strip() or out.decode(errors="replace").strip()
            raise CliError((detail or f"codex exited {proc.returncode}")[:300])
        data = json.loads(raw_out)
        data["_meta"] = {"model": model, "secs": round(time.time() - t0, 1)}
        return data
    finally:
        try:
            of.unlink(missing_ok=True)
        except OSError:
            pass


async def _run_agy_prompt(cfg: Config, prompt: str, timeout: float = 90.0) -> tuple[dict, str, float]:
    work = cfg.data_dir / "agy-polish"
    work.mkdir(parents=True, exist_ok=True)
    sf = work / "schema.json"
    schema_text = json.dumps(TAILOR_SCHEMA)
    if not sf.exists() or sf.read_text() != schema_text:
        tmp = work / f"schema-{os.getpid()}-{time.time_ns()}.tmp"
        tmp.write_text(schema_text)
        os.replace(tmp, sf)
    model = cfg.resume.get("polish_model", "gemini-4-neon")
    effort = cfg.resume.get("polish_effort", "medium")
    args = [
        agy_bin(cfg), "-p", prompt,
        "--model", model,
        "--effort", effort,
        "--disable-slash-commands",
        "--output-format", "json",
        "--json-schema", str(sf),
        "--print-timeout", f"{int(timeout)}s",
    ]
    t0 = time.time()
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, cwd=work, env=_clean_agy_env(),
            stdin=asyncio.subprocess.DEVNULL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
    except FileNotFoundError as e:
        raise CliError(f"agy CLI not found ({args[0]})") from e
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout + 10.0)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise CliError(f"agy timed out after {int(timeout)}s")

    raw_out = out.decode(errors="replace").strip()
    raw_err = err.decode(errors="replace").strip()
    if proc.returncode != 0 or not raw_out:
        detail = raw_err or raw_out or f"agy exited {proc.returncode}"
        raise CliError(detail[:300])
    try:
        env_obj = json.loads(raw_out)
    except ValueError as e:
        raise CliError(f"agy returned non-JSON: {(raw_err or raw_out)[:200]}") from e
    if env_obj.get("status") not in (None, "SUCCESS") or env_obj.get("error"):
        raise CliError(str(env_obj.get("error") or env_obj.get("status"))[:300])
    parsed = env_obj.get("structured_output")
    if not isinstance(parsed, dict):
        resp_text = (env_obj.get("response") or "").strip()
        parsed = json.loads(resp_text)
    if not isinstance(parsed, dict) or not parsed.get("recent_bullets") or not parsed.get("previous_bullets"):
        raise CliError("agy output missing required bullet arrays")
    return parsed, model, round(time.time() - t0, 1)


async def call_codex_tailor(cfg: Config, bank: dict, j, timeout: float = 90.0) -> dict:
    return await _run_codex_prompt(cfg, j["id"], build_tailor_prompt(bank, j), timeout=timeout)


async def call_agy_polish(cfg: Config, bank: dict, j, draft: dict, audit: dict, timeout: float = 90.0) -> dict:
    """Second-pass English/phrasing polish through Google Antigravity CLI (`agy -p`)."""
    parsed, model, secs = await _run_agy_prompt(cfg, build_polish_prompt(bank, j, draft, audit), timeout=timeout)
    parsed["_meta"] = {
        **(draft.get("_meta") or {}),
        "polish_backend": "agy",
        "polish_model": model,
        "polish_secs": secs,
    }
    return parsed


async def call_resume_edit(cfg: Config, bank: dict, j, current_draft: dict, notes: str,
                           backend: str = "agy", timeout: float = 90.0) -> dict:
    """Apply user revision notes to an existing tailored resume using agy or codex."""
    audit = audit_tailored(bank, current_draft)
    prompt = build_edit_prompt(bank, j, current_draft, notes, audit)
    prev_meta = dict(current_draft.get("_meta") or {})
    rev = int(prev_meta.get("revision") or 1) + 1
    if backend == "agy":
        parsed, model, secs = await _run_agy_prompt(cfg, prompt, timeout=timeout)
        parsed["_meta"] = {
            **prev_meta,
            "revision": rev,
            "last_edit_backend": "agy",
            "last_edit_model": model,
            "last_edit_secs": secs,
            "last_edit_notes": notes.strip()[:400],
            "polish_model": model,
        }
        parsed["_meta"].pop("polish_error", None)
        return parsed
    parsed = await _run_codex_prompt(cfg, j["id"], prompt, timeout=timeout)
    cmeta = parsed.get("_meta") or {}
    parsed["_meta"] = {
        **prev_meta,
        "revision": rev,
        "last_edit_backend": "codex",
        "last_edit_model": cmeta.get("model"),
        "last_edit_secs": cmeta.get("secs"),
        "last_edit_notes": notes.strip()[:400],
    }
    return parsed


def pdf_filename(bank: dict, j) -> str:
    name_slug = re.sub(r"[^A-Za-z0-9]+", "-", (bank["header"].get("name") or "Resume").strip()).strip("-")
    co_slug = re.sub(r"[^A-Za-z0-9]+", "-", (j["company_name"] or f"job-{j['id']}").strip()).strip("-")[:32]
    return f"{name_slug}-{co_slug}-{j['id']}.pdf"


def queue_resume(db: DB, job_id: int, *, force: bool = False) -> dict:
    now = time.time()
    existing = db.one("SELECT * FROM resumes WHERE job_id=?", (job_id,))
    if existing and not force and existing["status"] in ("pending", "running", "done"):
        return dict(existing)
    if existing:
        db.x("UPDATE resumes SET status='pending', edit_notes=NULL, edit_backend=NULL, error=NULL, updated_at=? WHERE job_id=?",
             (now, job_id))
    else:
        db.x(
            "INSERT INTO resumes(job_id, status, attempts, created_at, updated_at) VALUES(?, 'pending', 0, ?, ?)",
            (job_id, now, now),
        )
    return dict(db.one("SELECT * FROM resumes WHERE job_id=?", (job_id,)))


class ResumeTailor:
    def __init__(self, cfg: Config, db: DB):
        self.cfg, self.db = cfg, db
        self.sem = asyncio.Semaphore(1)

    async def run_one(self, job_id: int) -> bool:
        if not resume_settings(self.cfg, self.db)["enabled"]:
            return False
        bank = load_bank(self.cfg)
        if not bank:
            self.db.x("UPDATE resumes SET status='failed', error=?, updated_at=? WHERE job_id=?",
                      ("resume_bank.json not found", time.time(), job_id))
            return False
        j = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not j:
            self.db.x("UPDATE resumes SET status='failed', error='job not found', updated_at=? WHERE job_id=?",
                      (time.time(), job_id))
            return False
        if not (j["description"] or "").strip():
            self.db.x("UPDATE resumes SET status='failed', error='job has no description yet', updated_at=? WHERE job_id=?",
                      (time.time(), job_id))
            return False
        existing_res = self.db.one("SELECT * FROM resumes WHERE job_id=?", (job_id,))
        edit_notes = (existing_res["edit_notes"] or "").strip() if existing_res else ""
        edit_backend = (existing_res["edit_backend"] or "agy").strip().lower() if existing_res else "agy"
        prev_data = None
        if existing_res and existing_res["data_json"]:
            try:
                prev_data = json.loads(existing_res["data_json"])
            except ValueError:
                prev_data = None
        self.db.x("UPDATE resumes SET status='running', attempts=attempts+1, updated_at=? WHERE job_id=?",
                  (time.time(), job_id))
        try:
            async with self.sem:
                rset = resume_settings(self.cfg, self.db)
                timeout = float(self.cfg.resume.get("timeout", 90))
                if edit_notes and isinstance(prev_data, dict):
                    pt = float(self.cfg.resume.get("polish_timeout", timeout))
                    data = await call_resume_edit(self.cfg, bank, j, prev_data, edit_notes,
                                                  backend=edit_backend, timeout=pt)
                    audit = audit_tailored(bank, data)
                else:
                    data = await call_codex_tailor(self.cfg, bank, j, timeout=timeout)
                    audit = audit_tailored(bank, data)
                    if rset.get("polish_enabled"):
                        try:
                            pt = float(self.cfg.resume.get("polish_timeout", 90))
                            polished = await call_agy_polish(self.cfg, bank, j, data, audit, timeout=pt)
                            p_audit = audit_tailored(bank, polished)
                            # Only accept polish if it doesn't introduce new forbidden leaks/metrics
                            if len(p_audit["leaks"]) <= len(audit["leaks"]) and len(p_audit["fake_metrics"]) <= len(audit["fake_metrics"]):
                                data, audit = polished, p_audit
                            else:
                                data.setdefault("_meta", {})["polish_error"] = f"rejected polish due to audit: {p_audit}"
                        except Exception as pe:  # noqa: BLE001
                            log.warning("agy polish skipped for job %s: %s", job_id, pe)
                            data.setdefault("_meta", {})["polish_error"] = str(pe)[:200]
                data["_audit"] = audit
                html_doc = render_resume_html(bank, data)
                fname = pdf_filename(bank, j)
                out_dir = self.cfg.data_dir / "resumes"
                out_path = out_dir / fname
                pages = await render_resume_pdf(html_doc, out_path)
        except Exception as e:  # noqa: BLE001
            err = f"{type(e).__name__}: {e}"[:400]
            # If a targeted edit failed, preserve the previous working PDF ('done' status with error note)
            if edit_notes and existing_res and existing_res["pdf_path"] and Path(existing_res["pdf_path"]).exists():
                self.db.x(
                    "UPDATE resumes SET status='done', edit_notes=NULL, edit_backend=NULL, error=?, updated_at=? WHERE job_id=?",
                    (f"Edit failed ({edit_backend}): {err}", time.time(), job_id),
                )
            else:
                self.db.x("UPDATE resumes SET status='failed', edit_notes=NULL, error=?, updated_at=? WHERE job_id=?",
                          (err, time.time(), job_id))
            emit("review", f"Resume tailoring failed for {job_label(j['title'], j['company_name'])}: {err}",
                 "warn", job=job_id)
            return False

        self.db.x(
            "UPDATE resumes SET status='done', pdf_path=?, pdf_name=?, pages=?, data_json=?, "
            "edit_notes=NULL, edit_backend=NULL, error=NULL, updated_at=? WHERE job_id=?",
            (str(out_path), fname, pages, json.dumps(data), time.time(), job_id),
        )
        action = f"Edited resume ({edit_backend})" if edit_notes else "Tailored resume ready"
        warn = f" (audit warnings: {audit})" if (audit["leaks"] or audit["fake_metrics"]) else ""
        emit("review", f"{action} for {job_label(j['title'], j['company_name'])} ({pages}p){warn}",
             "ok", job=job_id)
        return True

    async def loop_once(self) -> int:
        if not resume_settings(self.cfg, self.db)["enabled"]:
            return 0
        # Recover any interrupted 'running' job after restart (>3 min stale)
        self.db.x("UPDATE resumes SET status='pending' WHERE status='running' AND updated_at<?", (time.time() - 180,))
        r = self.db.one("SELECT job_id FROM resumes WHERE status='pending' ORDER BY updated_at ASC LIMIT 1")
        if not r:
            return 0
        await self.run_one(r["job_id"])
        return 1
