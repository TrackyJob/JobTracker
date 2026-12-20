"""Optional outbound proxy.

One proxy URL (PROXY_URL in .env), used only for the host groups listed in [proxy].groups.
Requests carrying secrets (Anthropic, Discord, GitHub) never go through it. There is no
rotation, session handling or provider-specific logic here: bring your own and wire it up."""
from __future__ import annotations

from dataclasses import dataclass, field


@dataclass
class Exit:
    url: str
    key: str = "proxy"
    ok: int = 0
    errors: int = 0


@dataclass
class ProxyPool:
    mode: str                       # off | on
    groups: set[str]
    url: str = ""
    exits: list[Exit] = field(default_factory=list)

    @classmethod
    def from_config(cls, cfg) -> "ProxyPool":
        p = cfg.raw.get("proxy", {})
        url = cfg.env.get("PROXY_URL", "")
        mode = "on" if url and p.get("enabled", True) else "off"
        pool = cls(mode=mode, groups=set(p.get("groups", [])), url=url)
        if mode == "on":
            pool.exits = [Exit(url)]
        return pool

    @property
    def active(self) -> bool:
        return self.mode != "off"

    def applies(self, group: str) -> bool:
        return self.active and group.split(":", 1)[0] in self.groups

    def pick(self) -> Exit | None:
        return self.exits[0] if self.exits else None

    def all_urls(self) -> list[str]:
        return [e.url for e in self.exits]

    def report(self, e: Exit, outcome: str) -> None:
        if outcome == "ok":
            e.ok += 1
        else:
            e.errors += 1

    def status(self) -> dict:
        return {
            "mode": self.mode, "groups": sorted(self.groups), "exits": len(self.exits),
            "ok": sum(e.ok for e in self.exits), "errors": sum(e.errors for e in self.exits),
        }
