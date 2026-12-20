"""Stage 2: Sonnet reviews each fresh prefiltered job against profile.md and
returns a structured verdict. Failures are retried with backoff; if Sonnet is
unreachable for too long, jobs fall back to rule-based alerts so nothing fresh
is silently dropped."""
from __future__ import annotations

import asyncio
import json
import logging
import os
import shutil
import tempfile
import time
from pathlib import Path

import anthropic

from .activity import emit, job_label
from .config import Config
from .db import DB
from .extract import is_agency_hire, is_hourly_contract, parse_salary_text
from .ats import infer_remote
from .ingest import learn_poster, queue_alert, queue_hold, rule_alert
from .matcher import IN_PERSON, REMOTE_MENTION

log = logging.getLogger("review")

VERDICTS = ["strong", "good", "conditional", "stretch", "reject"]

SCHEMA = {
    "type": "object",
    "properties": {
        "verdict": {"type": "string", "enum": VERDICTS},
        "fit_score": {"type": "integer", "description": "0-100 overall fit for this candidate"},
        "level": {"type": "string", "enum": ["junior", "mid", "senior", "staff_plus", "unknown"]},
        "main_work": {"type": "string", "description": "One sentence: what the person in this role actually does day to day."},
        "fit_summary": {"type": "string", "description": "1-2 sentences on practical fit, written to the candidate."},
        "caveats": {"type": "array", "items": {"type": "string"}, "description": "Material caveats, each short (<15 words). Empty if none."},
        "hold_condition": {"type": "string", "description": "For 'conditional' only: the precise unresolved condition and what would resolve it. Else empty."},
        "us_remote_eligible": {"type": "string", "enum": ["yes", "no", "unclear"]},
        "remote_confidence": {"type": "integer", "description": "0-100: how likely this role is genuinely fully remote and doable from the candidate's home state, weighing the posting, the job site's tag, the location, the company's remote history shown with the job, and what you know about how this company works (remote-first vs office-centric)."},
        "remote_basis": {"type": "string", "description": "One short sentence: what the remote_confidence rests on."},
        "home_state_ok": {"type": "string", "enum": ["yes", "no", "unclear"]},
        "aws_centrality": {"type": "string", "enum": ["core", "present", "absent", "other_cloud_primary"]},
        "salary": {"type": "string", "description": "Salary exactly as stated in the posting, or 'unlisted'."},
        "employment_type": {"type": "string", "description": "e.g. full-time, contract, part-time, unknown"},
        "education_requirement": {"type": "string", "description": "Stated education requirement verbatim-ish, or 'none stated'."},
        "work_context": {
            "type": "string",
            "enum": ["product_platform", "consultancy", "customer_facing", "gov_contractor", "enterprise_it", "unknown"],
            "description": "Who/what this role supports: 'product_platform' = building/running the company's own software product, SaaS, or internal engineering platform; 'consultancy' = consulting firm, SI, or MSP delivering/managing software or cloud environments for external clients; 'customer_facing' = post-sales/solutions/forward-deployed/TAM/support engineering supporting a vendor's external customers; 'gov_contractor' = federal/state/defense contractor supporting government programs; 'enterprise_it' = non-software enterprise (healthcare, finance, retail, energy, insurance, etc.) running internal corporate systems; 'unknown' = not clear from the posting.",
        },
        "work_context_note": {
            "type": "string",
            "description": "Very short (3-8 words) concrete description of what the team/company supports (e.g. 'B2B SaaS platform on AWS/EKS', 'Client AWS migrations & managed services', 'Federal healthcare cloud modernization', 'Internal retail/logistics infrastructure'). Empty string if unclear.",
        },
        "looks_like_copy_or_agency": {"type": "boolean", "description": "True if posted by a staffing agency, recruiting firm, or third-party recruiter hiring for a client (including direct-hire/permanent placements like 'with our client' or 'confidential client', as well as contract staffing or agency copies)."},
        "is_job_board_listing": {"type": "boolean", "description": "True if the poster is a job board, aggregator or talent marketplace relisting another company's opening (e.g. Remote Hunter, Lensa, Jobgether, 'Jobs via Dice') rather than the employer itself or an agency recruiting for a named client."},
    },
    "required": ["verdict", "fit_score", "level", "main_work", "fit_summary", "caveats", "hold_condition",
                 "us_remote_eligible", "remote_confidence", "remote_basis", "home_state_ok", "aws_centrality", "salary", "employment_type",
                 "education_requirement", "work_context", "work_context_note", "looks_like_copy_or_agency", "is_job_board_listing"],
    "additionalProperties": False,
}

INSTRUCTIONS = """You review one job posting at a time for a specific job seeker and decide whether it is worth alerting them about right now. The candidate's profile is below; treat it as ground truth about the candidate and do not assume skills or credentials it doesn't state.

How to judge:
- Judge the main work of the role from the description, not the title or a perfect checklist match. Ordinary tooling or tenure gaps are caveats, not rejections.
- Level comes from the actual required experience and responsibilities. Unlevelled engineering titles are often mid-level; inflated Staff/Principal titles can have attainable requirements.
- The candidate needs fully remote work they can do from their home state in the U.S. (see the profile) Confident remote eligibility from the candidate's home state is a hard prerequisite for a good fit: a job cannot be "strong" or "good" (or score >= 70) unless you are confident (remote_confidence >= 80) it is genuinely fully remote from the candidate's home state. Remote roles restricted to other countries, or to U.S. states/regions that exclude the candidate's home state, are rejects. Hybrid/onsite are rejects. If remote eligibility is unconfirmed or ambiguous, use "conditional" and state exactly what's unresolved in hold_condition.
- A workplace line saying "remote (job site's tag)" means only the job site's filter tagged the role as remote and the posting itself never mentions remote. Do NOT reject it solely for that, and if there is concrete evidence of office work (on-site/in-person/hybrid/office-days wording, "based out of" an office, physical/hardware/lab/data-center duties, must live near/relocate/local candidates, or client-site attendance), reject clearly on-site/hybrid roles or hold genuinely mixed signals as "conditional". When there is NO conflicting office wording, distinguish two cases:
  * A **nationwide U.S. listing** (`location: United States` / `USA`, no office city or state) from a direct employer (not a staffing agency/third-party recruiter, and not an office-centric/RTO/defense/hardware/lab company or mostly-onsite company history) is a strong remote signal (remote_confidence 80-85, us_remote_eligible "yes", home_state_ok "yes") and CAN be "strong" or "good".
  * A **specific city or state other than the candidate's home state** (e.g. `Wisconsin, United States`, `New York, NY`), OR a staffing agency/recruiter listing, OR an office-centric/RTO/defense/hardware/lab company with a silent posting is unconfirmed remote (remote_confidence 40-69), so use "conditional" unless the company's own remote history or explicit wording confirms it.
- remote_confidence (0-100) estimates how likely the role really is fully remote and doable from the candidate's home state, and gates whether the role can be "strong"/"good". Weigh explicit posting language most, then the company's own remote history (shown with the job when known), then what you know of the company (remote-first high; office-centric/RTO/hardware/defense/lab/data-center lower), then the job site's tag and listing location. Scale: 90-100 the posting explicitly states fully remote in the U.S./Texas with no location restrictions; 80-89 strong concrete remote confirmation (e.g. employer's own ATS explicitly marks Remote/US Remote, strong company remote history, OR a nationwide "United States" remote-tagged listing from a direct non-RTO employer with no office signals); 40-79 plausible but unconfirmed (specific non-Texas city/state tag-only listings with silent bodies, staffing-agency tag-only listings, or mixed company history -> "conditional", not "strong"/"good"); under 40 likely hybrid/on-site.
- Apply the candidate's stated stack preferences, hard constraints, education facts and salary preference from the profile. Record the stated education requirement in education_requirement. Quote salary exactly as written.
- Clearance requirements: an active clearance the candidate lacks is a material condition (conditional at best).
- Reject gigs (recording, survey, AI-training-data/tasking platforms), people-manager roles, and non-engineering roles.
- Set is_job_board_listing when the "company" is really a job board / aggregator relaying someone else's job (e.g. Remote Hunter, Lensa, Jobgether, "Jobs via Dice"); such listings are always rejected.
- Third-party staffing agencies / recruiters hiring for a client (e.g. "with our client", "on behalf of our client", unnamed/confidential client — even for full-time permanent direct-hire roles): set looks_like_copy_or_agency=true and add a short caveat noting it is an agency listing. Score fit_score on the role itself and do not reject solely for being an agency hire; the system applies the agency fit-score adjustment automatically.
- Classify work_context (product_platform, consultancy, customer_facing, gov_contractor, enterprise_it, or unknown) and write a crisp 3-8 word work_context_note stating what the role actually supports (e.g. a software/SaaS platform, external consulting clients, vendor customers, government programs, or internal enterprise IT).

Verdicts:
- strong: clearly a good fit; alert immediately.
- good: solid fit with ordinary caveats; alert immediately.
- conditional: would be a good fit except for one precise material uncertainty (eligibility, required specialty, clearance, or whether the opening is real/unique). Fill hold_condition.
- stretch: plausible but a meaningful reach (e.g. Staff/Principal scope, specialty gap) or low pay/part-time adjacent option.
- reject: not a fit.

Keep fit_summary and caveats short and concrete; the candidate reads them on a phone notification."""


def system_blocks(profile: str) -> list[dict]:
    # Stable prefix -> cached. Never put timestamps or per-job data here.
    return [{
        "type": "text",
        "text": INSTRUCTIONS + "\n\n<candidate_profile>\n" + profile.strip() + "\n</candidate_profile>",
        "cache_control": {"type": "ephemeral", "ttl": "1h"},
    }]


REMOTE_ASSUMED_BY = {"linkedin": "LinkedIn's", "indeed": "Indeed's", "glassdoor": "Glassdoor's"}


def _extra(j) -> dict:
    try:
        return json.loads(j["extra"] or "{}")
    except (ValueError, TypeError):
        return {}


def remote_assumed(j) -> str | None:
    """The site whose remote search filter is the only reason this job is flagged remote, else None.
    LinkedIn rows stored before the parser recorded this are recognized from their title/location."""
    if j["remote"] != 1:
        return None
    src = _extra(j).get("remote_assumed")
    if not src and j["source"] == "linkedin" and infer_remote(j["title"], j["location"])[0] is None:
        src = "linkedin"
    return src


def remote_contradicted(j) -> bool:
    """Tagged remote only by a job site, and the posting itself talks about on-site / in-person /
    hybrid / office work without ever mentioning remote. (A remote tag with no such language is
    taken at its word.)"""
    if not remote_assumed(j):
        return False
    text = " ".join(x or "" for x in (j["title"], j["location"], j["description"]))
    return bool(IN_PERSON.search(text)) and not REMOTE_MENTION.search(text)


def company_remote_history(db, j) -> str | None:
    """How this company labels its other postings on its own careers site (any role, last 180 days):
    remote / hybrid / on-site, and how many just name an office location. None when too few."""
    if not j["company_key"]:
        return None
    r = db.one("SELECT COUNT(*) n, SUM(remote=1) rem, SUM(workplace='hybrid') hyb, SUM(workplace='onsite') ons "
               "FROM jobs WHERE company_key=? AND company_id IS NOT NULL AND id<>? AND first_seen>?",
               (j["company_key"], j["id"], time.time() - 180 * 86400))
    n = (r["n"] or 0) if r else 0
    if n < 3:
        return None
    rem, hyb, ons = r["rem"] or 0, r["hyb"] or 0, r["ons"] or 0
    return (f"{n:,} other postings on {j['company_name'] or 'its'} own careers site: {rem:,} say remote, {hyb:,} hybrid, "
            f"{ons:,} on-site, {n - rem - hyb - ons:,} just name an office location")


def job_message(j) -> str:
    posted = time.strftime("%Y-%m-%d %H:%M UTC", time.gmtime(j["posted_at"])) if j["posted_at"] else "unknown"
    sal = "unlisted"
    if j["salary_max"]:
        sal = f"{j['salary_currency'] or ''} {j['salary_min']:,.0f} - {j['salary_max']:,.0f} (structured field)"
    if j["salary_text"]:
        sal += f" | stated: {j['salary_text']}"
    desc = (j["description"] or "(no description available)")[:24000]
    return (
        "<job>\n"
        f"title: {j['title']}\ncompany: {j['company_name']}\nlocation: {j['location'] or 'unknown'}\n"
        + (f"workplace: remote ({REMOTE_ASSUMED_BY.get(src, src)} tag; the posting itself doesn't say either way)\n"
           if (src := remote_assumed(j)) else
           f"workplace: {j['workplace'] or 'unknown'} (remote flag: {'yes' if j['remote'] == 1 else 'no' if j['remote'] == 0 else 'unknown'})\n")
        + f"posted: {posted}\nsalary: {sal}\nsource: {j['source']}\nurl: {j['url']}\n"
        + (f"applicants: {j['applicants']}\n" if j["applicants"] else "")
        + (f"company remote history: {j['company_remote']}\n" if "company_remote" in j.keys() and j["company_remote"] else "")
        + (f"listing criteria: {json.loads(j['extra']).get('criteria')}\n" if j["extra"] and json.loads(j["extra"]).get("criteria") else "")
        + f"description:\n{desc}\n</job>"
    )


# Models with server-side refusal fallbacks ("fallbacks": "default"). Haiku has none: sending it is an error.
FALLBACK_MODELS = ("claude-sonnet-5-5", "claude-opus-5-5", "claude-opus-5", "claude-fable-5-2", "claude-fable-5-1")


async def call_model(client: anthropic.AsyncAnthropic, model: str, effort: str, profile: str, j) -> dict:
    """One structured review of job row j. Shared by the service and scripts/compare_models.py
    so a model comparison runs exactly the production prompt."""
    params = dict(
        model=model,
        max_tokens=8000,
        system=system_blocks(profile),
        output_config={"effort": effort, "format": {"type": "json_schema", "schema": SCHEMA}},
        messages=[{"role": "user", "content": job_message(j)}],
    )
    if model in FALLBACK_MODELS:
        resp = await client.beta.messages.create(betas=["server-side-fallback-2026-07-01"], fallbacks="default", **params)
    else:
        resp = await client.messages.create(**params)
    if resp.stop_reason == "refusal":
        raise RefusalError(getattr(resp.stop_details, "category", None) if resp.stop_details else None)
    if resp.stop_reason == "max_tokens":
        raise ValueError("response hit max_tokens")  # retried with backoff
    text = next((b.text for b in resp.content if b.type == "text"), None)
    if not text:
        raise ValueError("no text block in response")
    data = json.loads(text)
    u = resp.usage
    data["_usage"] = {"in": u.input_tokens, "out": u.output_tokens, "cache_read": u.cache_read_input_tokens or 0,
                      "cache_write": u.cache_creation_input_tokens or 0, "model": resp.model}
    return data


class CliError(ValueError):
    """A CLI review backend (`claude -p` or `codex exec`) failed. A ValueError, so callers retry it."""


def claude_bin(cfg: Config) -> str:
    return cfg.llm.get("cli_path") or shutil.which("claude") or str(Path.home() / ".local/bin/claude")


def codex_bin(cfg: Config) -> str:
    return cfg.llm.get("codex_path") or shutil.which("codex") or str(Path.home() / ".local/bin/codex")


async def call_codex(cfg: Config, model: str, effort: str, profile: str, j, timeout: float = 300.0) -> dict:
    """One structured review through OpenAI's Codex CLI (`codex exec`) on the logged-in ChatGPT plan.
    Same instructions, profile, job text and output schema as call_model. Read-only sandbox in an
    empty directory, no user config, no saved session: it can only answer."""
    work = cfg.data_dir / "codex-review"
    work.mkdir(parents=True, exist_ok=True)
    sf = work / "schema.json"
    schema_text = json.dumps(SCHEMA)
    if not sf.exists() or sf.read_text() != schema_text:
        tmp = work / f"schema-{os.getpid()}-{time.time_ns()}.tmp"
        tmp.write_text(schema_text)
        os.replace(tmp, sf)
    of = work / f"out-{j['id']}-{time.time_ns()}.json"
    prompt = system_blocks(profile)[0]["text"] + "\n\nReview this job. Answer only with the JSON object.\n\n" + job_message(j)
    args = [codex_bin(cfg), "exec", "--ephemeral", "--skip-git-repo-check", "--ignore-user-config", "--ignore-rules",
            "-s", "read-only", "-m", model, "-c", f"model_reasoning_effort={effort}",
            "-c", 'approval_policy="never"',
            "--output-schema", str(sf), "-o", str(of), "--json", "-"]
    # an API key in the environment could make codex bill the API instead of the ChatGPT plan
    env = {k: v for k, v in os.environ.items() if k not in ("OPENAI_API_KEY", "CODEX_API_KEY")}
    t = time.time()
    try:
        try:
            proc = await asyncio.create_subprocess_exec(*args, cwd=work, env=env, stdin=asyncio.subprocess.PIPE,
                                                        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
        except FileNotFoundError as e:
            raise CliError(f"codex CLI not found ({args[0]})") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(prompt.encode()), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise CliError(f"codex exec timed out after {int(timeout)}s")

        usage: dict = {}
        turn_failed: str | None = None
        last_error: str | None = None
        agent_text: str | None = None
        for line in out.decode(errors="replace").splitlines():
            try:
                ev = json.loads(line)
            except ValueError:
                continue
            etype = ev.get("type")
            if etype == "turn.completed":
                usage = ev.get("usage") or {}
            elif etype == "turn.failed":
                err_obj = ev.get("error")
                turn_failed = (err_obj.get("message") if isinstance(err_obj, dict) else None) or json.dumps(ev)
            elif etype == "error":
                # Transient reconnect messages ("Reconnecting... 1/5") also have type="error",
                # so record and only fail if the turn itself did not succeed.
                last_error = ev.get("message") or json.dumps(ev)
            elif etype == "item.completed":
                item = ev.get("item") or {}
                if item.get("type") == "agent_message" and isinstance(item.get("text"), str):
                    agent_text = item["text"]

        if turn_failed is not None:
            raise CliError(f"codex exec failed: {turn_failed[:300]}")

        raw: str | None = None
        if of.exists():
            raw = of.read_text()
        elif proc.returncode == 0 and agent_text:
            raw = agent_text

        data = None
        if raw:
            try:
                parsed = json.loads(raw)
                if isinstance(parsed, dict):
                    data = parsed
            except ValueError:
                data = None

        if proc.returncode != 0 or data is None:
            if last_error:
                detail = last_error
            else:
                tail = (err or out).decode(errors="replace").strip().splitlines()[-1:] or ["no output"]
                detail = tail[0]
            raise CliError(f"codex exec exit {proc.returncode}: {detail[:300]}")

        data["_usage"] = {
            "in": usage.get("input_tokens", 0),
            "out": usage.get("output_tokens", 0),
            "cache_read": usage.get("cached_input_tokens", 0),
            "reasoning": usage.get("reasoning_output_tokens", 0),
            "model": model,
            "backend": "codex",
            "secs": round(time.time() - t, 1),
        }
        return data
    finally:
        of.unlink(missing_ok=True)


async def call_cli(cfg: Config, model: str, effort: str, profile: str, j, timeout: float = 300.0) -> dict:
    """One structured review through Claude Code's headless mode (`claude -p`), billed to the
    logged-in Claude plan instead of the API key. Same prompt and schema as call_model.
    No tools, MCP servers, settings, slash commands or saved sessions: it can only answer."""
    system = system_blocks(profile)[0]["text"]
    args = [claude_bin(cfg), "-p", "--model", model, "--effort", effort, "--tools", "", "--strict-mcp-config",
            "--setting-sources", "", "--disable-slash-commands", "--no-session-persistence",
            "--output-format", "json", "--system-prompt", system, "--json-schema", json.dumps(SCHEMA)]
    # an API key in the environment would make the CLI bill the API instead of the plan
    env = {k: v for k, v in os.environ.items() if k not in ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN")}
    workdir = cfg.data_dir / "cli-review"   # empty dir: no CLAUDE.md or project files to pick up
    workdir.mkdir(parents=True, exist_ok=True)
    # The prompt goes in through a file, not a pipe: `claude -p` gives up on stdin after 3s
    # ("Input must be provided ..."), and a busy event loop can stall a pipe write that long.
    with tempfile.TemporaryFile(dir=workdir) as fin:
        fin.write(job_message(j).encode())
        fin.seek(0)
        try:
            proc = await asyncio.create_subprocess_exec(*args, stdin=fin, stdout=asyncio.subprocess.PIPE,
                                                        stderr=asyncio.subprocess.PIPE, cwd=workdir, env=env)
        except FileNotFoundError as e:
            raise CliError(f"claude CLI not found ({args[0]})") from e
        try:
            out, err = await asyncio.wait_for(proc.communicate(), timeout)
        except asyncio.TimeoutError:
            proc.kill()
            await proc.wait()
            raise CliError(f"claude -p timed out after {int(timeout)}s")
    try:
        res = json.loads(out)
    except ValueError:
        tail = (err or out).decode(errors="replace").strip().splitlines()[-1:] or ["no output"]
        raise CliError(f"claude -p exit {proc.returncode}: {tail[0][:300]}")
    if res.get("is_error") or res.get("subtype") != "success":
        raise CliError(f"claude -p {res.get('subtype')}: {str(res.get('result') or res.get('errors') or '')[:300]}")
    data = res.get("structured_output")
    if not isinstance(data, dict):
        try:
            data = json.loads(res.get("result") or "")
        except ValueError:
            raise CliError("claude -p returned no structured output")
    u = res.get("usage") or {}
    data["_usage"] = {"in": u.get("input_tokens", 0), "out": u.get("output_tokens", 0),
                      "cache_read": u.get("cache_read_input_tokens", 0), "cache_write": u.get("cache_creation_input_tokens", 0),
                      "model": model, "backend": "cli", "list_cost_usd": res.get("total_cost_usd"),
                      "secs": round((res.get("duration_ms") or 0) / 1000, 1)}
    return data


class Reviewer:
    def __init__(self, cfg: Config, db: DB):
        self.cfg = cfg
        self.db = db
        self.llm = cfg.llm
        self.backend = self.llm.get("backend", "api")
        default_model = "gpt-6.2-sol" if self.backend == "codex" else "claude-sonnet-5-5"
        self.model = self.llm.get("model", default_model)
        self.api_model = self.llm.get("api_model") or (self.model if self.model.startswith("claude-") else "claude-sonnet-5-5")
        self.client = anthropic.AsyncAnthropic(api_key=cfg.anthropic_key, max_retries=2, timeout=180.0) if cfg.anthropic_key else None
        self.cli_paused_until = 0.0
        self.sem = asyncio.Semaphore(int(self.llm.get("concurrency", 2)))
        self.paused_until = 0.0
        self.recent: list[float] = []

    @property
    def enabled(self) -> bool:
        return self.cfg.llm_ready

    def _budget_ok(self) -> bool:
        now = time.time()
        self.recent = [t for t in self.recent if now - t < 3600]
        return len(self.recent) < int(self.llm.get("max_reviews_per_hour", 150))

    async def review(self, j) -> dict:
        effort = self.llm.get("effort", "medium")
        if self.backend in ("cli", "codex"):
            fallback = self.client is not None and bool(self.llm.get("cli_fallback_to_api", True))
            if not fallback or time.time() >= self.cli_paused_until:
                fn = call_codex if self.backend == "codex" else call_cli
                label = "Codex CLI" if self.backend == "codex" else "Claude Code CLI"
                try:
                    return await fn(self.cfg, self.model, effort, self.cfg.profile_text, j,
                                    timeout=float(self.llm.get("cli_timeout", 300)))
                except CliError as e:
                    if not fallback:
                        emit("review", f"{label} review failed: {e}", "warn", job=j["id"])
                        raise
                    pause = float(self.llm.get("cli_pause_minutes", 15)) * 60
                    self.cli_paused_until = time.time() + pause
                    emit("review", f"{label} review failed: {e} - "
                                   f"using the API ({self.api_model}) for the next {int(pause / 60)} min", "warn", job=j["id"])
            return await call_model(self.client, self.api_model, effort, self.cfg.profile_text, j)
        if self.client is None:
            raise CliError("No ANTHROPIC_API_KEY configured for API backend")
        return await call_model(self.client, self.model, effort, self.cfg.profile_text, j)

    async def run_one(self, job_id: int) -> None:
        j = self.db.one("SELECT * FROM jobs WHERE id=?", (job_id,))
        if not j or j["llm_state"] != "pending":
            return
        j = dict(j)
        j["company_remote"] = company_remote_history(self.db, j)
        try:
            async with self.sem:
                self.recent.append(time.time())
                data = await self.review(j)
        except (anthropic.AuthenticationError, anthropic.PermissionDeniedError) as e:
            self.paused_until = time.time() + 1800
            self._fail(j, f"auth: {e}", retry_in=1800)
            self.db.event("error", "llm", f"Anthropic auth failed, pausing reviews 30m: {e}")
            self.db.heartbeat("llm", "error", f"auth failed: {e}")
            return
        except anthropic.BadRequestError as e:
            self._fail(j, f"400: {e}", permanent=True)
            return
        except RefusalError as e:
            self._fail(j, f"refusal ({e})", permanent=True)
            return
        except anthropic.RateLimitError as e:
            ra = 60.0
            try:
                ra = float(e.response.headers.get("retry-after", "60"))
            except Exception:
                pass
            self.paused_until = time.time() + ra
            self._fail(j, "rate limited", retry_in=ra)
            return
        except (anthropic.APIConnectionError, anthropic.APIStatusError, anthropic.APIError, ValueError, json.JSONDecodeError) as e:
            self._fail(j, f"{type(e).__name__}: {e}")
            self.db.heartbeat("llm", "error", str(e)[:200])
            return
        self._apply(j, data)
        self.db.heartbeat("llm", "ok", f"reviewed job {job_id}")

    def _fail(self, j, err: str, retry_in: float | None = None, permanent: bool = False) -> None:
        attempts = (j["llm_attempts"] or 0) + 1
        final = permanent or attempts >= 6
        emit("review", f"{job_label(j['title'], j['company_name'])}: AI review failed (attempt {attempts}): {err}"[:400]
             + (" - giving up, rule-based fallback" if final else ""), "error" if final else "warn", job=j["id"])
        if permanent or attempts >= 6:
            self.db.x("UPDATE jobs SET llm_state='failed', llm_attempts=?, llm_error=? WHERE id=?", (attempts, err[:500], j["id"]))
            rule_alert(self.db, self.cfg, j["id"], f"not AI-reviewed ({err[:80]})")
            return
        delay = retry_in or min(60 * (2 ** (attempts - 1)), 3600)
        self.db.x("UPDATE jobs SET llm_attempts=?, llm_next_try_at=?, llm_error=? WHERE id=?",
                  (attempts, time.time() + delay, err[:500], j["id"]))

    def _apply(self, j, data: dict) -> None:
        verdict = data.get("verdict", "reject")
        # hard guards on top of the model's judgment
        if data.get("us_remote_eligible") == "no" or data.get("home_state_ok") == "no":
            verdict = "reject" if verdict in ("strong", "good", "stretch") else verdict
        if verdict in ("strong", "good") and remote_contradicted(j):
            # the job site says remote, but the posting talks about office / on-site work
            verdict = "conditional"
            data["fit_score"] = min(int(data.get("fit_score") or 0), 65)
            data.setdefault("caveats", []).append("Tagged remote, but the posting mentions on-site/office work")
            if not data.get("hold_condition"):
                data["hold_condition"] = "Confirm the role is remote: the posting mentions on-site/office work"
        floor = self.llm.get("min_remote_confidence", 80)
        rc = data.get("remote_confidence")
        if verdict in ("strong", "good") and floor and isinstance(rc, (int, float)) and rc < floor:
            # not confident it's really remote: hold for the daily digest, not an instant alert
            verdict = "conditional"
            data["fit_score"] = min(int(data.get("fit_score") or 0), int(rc), 65)
            data.setdefault("caveats", []).append(f"Remote confidence only {int(rc)}%")
            if not data.get("hold_condition"):
                data["hold_condition"] = f"Confirm the role is fully remote (remote confidence {int(rc)}%: {data.get('remote_basis') or '?'})"
        if data.get("is_job_board_listing") and j["company_id"] is None:
            verdict = "reject"
            learn_poster(self.db, j["company_name"])
        if is_agency_hire(j["description"], data):
            data["looks_like_copy_or_agency"] = True
            penalty = int(self.llm.get("agency_fit_penalty", 10) or 0)
            if penalty > 0 and verdict != "reject":
                raw_score = int(data.get("fit_score") or 0)
                adj_score = max(0, raw_score - penalty)
                data["raw_fit_score"] = raw_score
                data["agency_penalty"] = penalty
                data["fit_score"] = adj_score
                if verdict == "strong" and adj_score < 85:
                    verdict = "good"
                cavs = data.setdefault("caveats", [])
                if not any(any(w in c.lower() for w in ("agency", "staffing", "recruiter", "client")) for c in cavs):
                    cavs.append("Staffing agency / third-party recruiter listing.")
        self.db.x("UPDATE jobs SET llm_state='done', llm_verdict=?, llm_score=?, llm_json=?, llm_at=?, llm_error=NULL WHERE id=?",
                  (verdict, int(data.get("fit_score") or 0), json.dumps(data), time.time(), j["id"]))
        why = data.get("fit_summary") or ""
        if verdict != data.get("verdict", "reject"):
            why = f"(model said {data.get('verdict')}, overridden by hard guard) {why}"
        emit("review", f"{job_label(j['title'], j['company_name'])}: {str(verdict).upper()} {int(data.get('fit_score') or 0)}/100"
                       f"{' - ' + why if why else ''}"[:500],
             "ok" if verdict in self.llm.get("alert_verdicts", ["strong", "good"]) else "info", job=j["id"], verdict=verdict)
        if not j["salary_max"] and data.get("salary") and data["salary"].lower() != "unlisted":
            sal = parse_salary_text(data["salary"], assume_usd=True)
            if sal:
                self.db.x("UPDATE jobs SET salary_min=?, salary_max=?, salary_currency=?, salary_text=COALESCE(salary_text, ?) "
                          "WHERE id=? AND salary_max IS NULL", (*sal, data["salary"], j["id"]))
        if verdict in self.llm.get("alert_verdicts", ["strong", "good"]):
            if data.get("looks_like_copy_or_agency") and j["dup_of"]:
                self.db.x("UPDATE jobs SET alert_state='suppressed', alert_reason='agency copy' WHERE id=?", (j["id"],))
                return
            if self.llm.get("suppress_hourly_contract_alerts", True) and is_hourly_contract(
                j["salary_max"], j["salary_text"], data, j["extra"]
            ):
                self.db.x("UPDATE jobs SET alert_state='suppressed', alert_reason='hourly contract' WHERE id=?", (j["id"],))
                return
            from .tailor import queue_resume, should_auto_tailor
            if should_auto_tailor(self.cfg, self.db, verdict):
                queue_resume(self.db, j["id"])
            queue_alert(self.db, j["id"], {"mode": "llm"},
                        window_days=float(self.cfg.match.get("repost_window_days", 120)))
        elif verdict in self.llm.get("digest_verdicts", ["conditional", "stretch"]):
            if data.get("looks_like_copy_or_agency") and j["dup_of"]:
                self.db.x("UPDATE jobs SET alert_state='suppressed', alert_reason='agency copy' WHERE id=?", (j["id"],))
                return
            if self.llm.get("suppress_hourly_contract_alerts", True) and is_hourly_contract(
                j["salary_max"], j["salary_text"], data, j["extra"]
            ):
                self.db.x("UPDATE jobs SET alert_state='suppressed', alert_reason='hourly contract' WHERE id=?", (j["id"],))
                return
            self.db.x("UPDATE jobs SET alert_state='suppressed', alert_reason=? WHERE id=? AND alert_state='none'",
                      (f"digest: {verdict}", j["id"]))
            if self.cfg.discord_holds_webhook:
                queue_hold(self.db, j["id"], {"mode": "llm"},
                           window_days=float(self.cfg.match.get("repost_window_days", 120)))
        else:
            self.db.x("UPDATE jobs SET alert_state='suppressed', alert_reason=? WHERE id=? AND alert_state='none'",
                      (f"AI: {verdict}", j["id"]))

    def fallback_stale(self) -> int:
        """If reviews have been failing for a while, alert on rule-matched jobs so freshness isn't lost."""
        mins = float(self.llm.get("fallback_after_minutes", 45))
        cutoff = time.time() - mins * 60
        rows = self.db.all("SELECT id FROM jobs WHERE llm_state='pending' AND llm_attempts>0 AND first_seen<?", (cutoff,))
        for r in rows:
            self.db.x("UPDATE jobs SET llm_state='failed', llm_error=COALESCE(llm_error,'')||' | fell back' WHERE id=?", (r["id"],))
            rule_alert(self.db, self.cfg, r["id"], "not AI-reviewed (reviewer unavailable)")
        return len(rows)

    async def loop_once(self) -> int:
        if not self.enabled or time.time() < self.paused_until:
            return 0
        n = 0
        rows = self.db.all("SELECT id FROM jobs WHERE llm_state='pending' AND (llm_next_try_at IS NULL OR llm_next_try_at<=?) "
                           "AND (detail_state IS NULL OR detail_state<>'pending') "
                           "ORDER BY COALESCE(posted_at, first_seen) DESC LIMIT 8", (time.time(),))
        tasks = []
        for r in rows:
            if not self._budget_ok():
                break
            tasks.append(asyncio.create_task(self.run_one(r["id"])))
            n += 1
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        return n

    async def close(self):
        if self.client is not None:
            await self.client.close()


class RefusalError(Exception):
    pass
