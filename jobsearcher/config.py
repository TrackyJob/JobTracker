"""Configuration: config.toml (behavior) + .env (secrets)."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def load_env(path: Path) -> dict[str, str]:
    env: dict[str, str] = {}
    if path.exists():
        for line in path.read_text().splitlines():
            line = line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            k, v = line.split("=", 1)
            env[k.strip()] = v.strip().strip('"').strip("'")
    # real environment wins
    for k in list(env):
        if os.environ.get(k):
            env[k] = os.environ[k]
    for k in ("DISCORD_WEBHOOK_URL", "DISCORD_HOLDS_WEBHOOK_URL", "ADZUNA_APP_ID", "ADZUNA_APP_KEY", "BRAVE_API_KEY", "ANTHROPIC_API_KEY",
              "GITHUB_TOKEN", "PROXY_URL"):
        if os.environ.get(k):
            env[k] = os.environ[k]
    return env


@dataclass
class HostLimit:
    concurrency: int = 2
    min_interval: float = 1.0


@dataclass
class Config:
    raw: dict
    env: dict[str, str]
    root: Path = ROOT
    data_dir: Path = field(init=False)
    title_include: list[re.Pattern] = field(init=False)
    title_exclude: list[re.Pattern] = field(init=False)

    def __post_init__(self) -> None:
        g = self.raw.get("general", {})
        dd = Path(g.get("data_dir", "data"))
        self.data_dir = dd if dd.is_absolute() else self.root / dd
        self.data_dir.mkdir(parents=True, exist_ok=True)
        m = self.match
        self.title_include = [re.compile(p, re.I) for p in m.get("title_include", [])]
        self.title_exclude = [re.compile(p, re.I) for p in m.get("title_exclude", [])]

    # --- sections -------------------------------------------------------
    @property
    def general(self) -> dict:
        return self.raw.get("general", {})

    @property
    def match(self) -> dict:
        return self.raw.get("match", {})

    @property
    def tiers(self) -> dict:
        return self.raw.get("tiers", {})

    @property
    def discovery(self) -> dict:
        return self.raw.get("discovery", {})

    @property
    def llm(self) -> dict:
        return self.raw.get("llm", {})

    @property
    def resume(self) -> dict:
        return self.raw.get("resume", {})

    @property
    def anthropic_key(self) -> str:
        return self.env.get("ANTHROPIC_API_KEY", "")

    @property
    def llm_ready(self) -> bool:
        """AI review is on and has a way to run: a logged-in CLI (codex or claude) or an API key."""
        if not self.llm.get("enabled", True):
            return False
        return self.llm.get("backend", "api") in ("cli", "codex") or bool(self.anthropic_key)

    @property
    def profile_text(self) -> str:
        p = self.root / self.llm.get("profile_file", "profile.md")
        return p.read_text() if p.exists() else ""

    @property
    def limits(self) -> dict:
        return self.raw.get("limits", {})

    @property
    def user_agent(self) -> str:
        return self.general.get("user_agent", "job-searcher/0.1")

    @property
    def db_path(self) -> Path:
        return self.data_dir / "jobs.db"

    @property
    def discord_webhook(self) -> str:
        return self.env.get("DISCORD_WEBHOOK_URL", "")

    @property
    def discord_holds_webhook(self) -> str:
        return self.env.get("DISCORD_HOLDS_WEBHOOK_URL", "")

    def host_limit(self, group: str) -> HostLimit:
        hosts = self.raw.get("hosts", {})
        d = hosts.get("default", {})
        h = hosts.get(group, {})
        return HostLimit(
            concurrency=int(h.get("concurrency", d.get("concurrency", 2))),
            min_interval=float(h.get("min_interval", d.get("min_interval", 1.0))),
        )

    def tier_interval(self, tier: str, ats: str) -> float:
        t = self.tiers
        base = float(t.get(tier, t.get("warm", 7200)))
        mult = float(t.get("multiplier", {}).get(ats, 1.0))
        return base * mult


def load_config(path: str | Path | None = None) -> Config:
    p = Path(path) if path else ROOT / "config.toml"
    raw = tomllib.loads(p.read_text()) if p.exists() else {}
    env = load_env(ROOT / ".env")
    return Config(raw=raw, env=env)
