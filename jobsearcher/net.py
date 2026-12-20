"""Polite HTTP: per-host-group rate limiting, concurrency caps, retries with
backoff, Retry-After handling, AIMD slow-down on 429s, and persistent circuit
breakers so a struggling host is left alone instead of hammered."""
from __future__ import annotations

import asyncio
import email.utils
import logging
import random
import time
from dataclasses import dataclass, field
from urllib.parse import urlparse

import httpx

from .config import Config
from .db import DB
from .proxy import ProxyPool

log = logging.getLogger("net")


class HostUnavailable(Exception):
    """Circuit is open for this host group; caller should reschedule, not count a failure."""

    def __init__(self, group: str, until: float):
        super().__init__(f"{group} paused until {time.strftime('%H:%M:%S', time.localtime(until))}")
        self.group = group
        self.until = until


class FetchError(Exception):
    def __init__(self, msg: str, status: int | None = None, retry_after: float | None = None):
        super().__init__(msg)
        self.status = status
        self.retry_after = retry_after


@dataclass
class Resp:
    status: int
    headers: httpx.Headers
    content: bytes
    url: str

    @property
    def text(self) -> str:
        return self.content.decode("utf-8", errors="replace")

    def json(self):
        import json
        return json.loads(self.content)


def group_for(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    if host.endswith("greenhouse.io"):
        return "greenhouse"
    if host.endswith("lever.co"):
        return "lever"
    if host.endswith("ashbyhq.com"):
        return "ashby"
    if host.endswith("workable.com"):
        return "workable"
    if host.endswith("smartrecruiters.com"):
        return "smartrecruiters"
    if host.endswith("recruitee.com"):
        return "recruitee"
    if host.endswith("breezy.hr"):
        return "breezy"
    if host.endswith("personio.de") or host.endswith("personio.com"):
        return "personio"
    if host.endswith("rippling.com"):
        return "rippling"
    if host.endswith("bamboohr.com"):
        return "bamboohr"
    if host.endswith("icims.com"):
        return "icims"
    if host == "api.github.com":
        return "github"
    if host.endswith("githubusercontent.com"):
        return "githubraw"
    if host.endswith("myworkdayjobs.com"):
        return "workday:" + host
    if host.endswith("commoncrawl.org"):
        return "commoncrawl"
    if host.endswith("algolia.com"):
        return "hn"
    if host.endswith("linkedin.com"):
        return "linkedin"
    if host.endswith("dice.com"):
        return "dice"
    if host.endswith("discord.com"):
        return "discord"
    for agg in ("himalayas.app", "jobicy.com", "remotive.com", "remoteok.com", "weworkremotely.com",
                "adzuna.com", "search.brave.com", "yc-oss.github.io", "arbeitnow.com"):
        if host.endswith(agg):
            return agg
    return "web:" + host


@dataclass
class Governor:
    group: str
    concurrency: int
    base_interval: float
    interval: float
    sem: asyncio.Semaphore = field(init=False)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    next_at: float = 0.0
    circuit_open_until: float = 0.0
    opens: int = 0
    consecutive_failures: int = 0
    successes_since_adjust: int = 0
    consecutive_throttles: int = 0
    requests: int = 0
    errors: int = 0
    throttled: int = 0
    last_error: str = ""
    last_ok_at: float = 0.0
    dirty: bool = False

    def __post_init__(self):
        self.sem = asyncio.Semaphore(self.concurrency)

    async def wait_turn(self) -> None:
        async with self.lock:
            now = time.monotonic()
            delay = self.next_at - now
            self.next_at = max(now, self.next_at) + self.interval * random.uniform(0.85, 1.15)
        if delay > 0:
            await asyncio.sleep(delay)

    def on_success(self) -> None:
        self.requests += 1
        self.consecutive_failures = 0
        self.consecutive_throttles = 0
        self.last_ok_at = time.time()
        if self.opens and time.time() > self.circuit_open_until + 3600:
            self.opens = 0
        self.successes_since_adjust += 1
        if self.interval > self.base_interval and self.successes_since_adjust >= 25:
            # additive recovery toward the configured pace
            self.interval = max(self.base_interval, self.interval * 0.85)
            self.successes_since_adjust = 0
        self.dirty = True

    def on_throttle(self, retry_after: float | None) -> None:
        self.requests += 1
        self.throttled += 1
        self.interval = min(max(self.interval * 2, self.base_interval * 2), 60.0)  # multiplicative slow-down
        self.successes_since_adjust = 0
        self.consecutive_throttles += 1
        if retry_after and retry_after > 30:
            self.open_circuit(retry_after, "429 Retry-After")
        elif self.consecutive_throttles >= 2:
            # throttled twice in a row with no Retry-After: leave the host alone for a while
            self.open_circuit(min(1800 * 2 ** self.opens, 6 * 3600), "repeated throttling")
        self.dirty = True

    def on_failure(self, err: str) -> None:
        self.requests += 1
        self.errors += 1
        self.consecutive_failures += 1
        self.last_error = err[:300]
        if self.consecutive_failures >= 6:
            cooldown = min(60 * (2 ** self.opens), 3600)
            self.open_circuit(cooldown, err)
        self.dirty = True

    def open_circuit(self, seconds: float, why: str) -> None:
        self.circuit_open_until = time.time() + seconds
        self.opens += 1
        self.consecutive_failures = 0
        self.last_error = f"circuit open {int(seconds)}s: {why}"[:300]
        self.dirty = True
        log.warning("circuit open for %s (%ss): %s", self.group, int(seconds), why)


class Net:
    def __init__(self, cfg: Config, db: DB):
        self.cfg = cfg
        self.db = db
        self.client = httpx.AsyncClient(
            headers={"User-Agent": cfg.user_agent, "Accept": "application/json, text/html;q=0.9, */*;q=0.8",
                     "Accept-Language": "en-US,en;q=0.9"},
            timeout=httpx.Timeout(30.0, connect=10.0),
            follow_redirects=True,
            limits=httpx.Limits(max_connections=64, max_keepalive_connections=32),
        )
        self.govs: dict[str, Governor] = {}
        self.workday_sem = asyncio.Semaphore(int(cfg.limits.get("workday_total_concurrency", 4)))
        self.web_sem = asyncio.Semaphore(int(cfg.limits.get("web_total_concurrency", 4)))
        self.proxy = ProxyPool.from_config(cfg)
        self._pclient: httpx.AsyncClient | None = None
        self._load_state()

    def _load_state(self) -> None:
        for r in self.db.all("SELECT * FROM host_state"):
            g = self.gov(r["host"])
            if r["interval"]:
                g.interval = max(g.base_interval, float(r["interval"]))
            if r["open_until"] and r["open_until"] > time.time():
                g.circuit_open_until = r["open_until"]
            g.opens = r["opens"] or 0
            g.requests, g.errors, g.throttled = r["requests"] or 0, r["errors"] or 0, r["throttled"] or 0
            g.last_error, g.last_ok_at = r["last_error"] or "", r["last_ok_at"] or 0.0

    def gov(self, group: str) -> Governor:
        g = self.govs.get(group)
        if g is None:
            key = group.split(":", 1)[0]
            lim = self.cfg.host_limit(key)
            interval = lim.min_interval
            g = Governor(group, lim.concurrency, interval, interval)
            self.govs[group] = g
        return g

    # ---------------------------------------------------------------- proxy
    def _client_for(self, proxy_url: str) -> httpx.AsyncClient:
        if self._pclient is None:
            self._pclient = httpx.AsyncClient(
                proxy=proxy_url, headers=dict(self.client.headers), timeout=httpx.Timeout(40.0, connect=15.0),
                follow_redirects=True)
        return self._pclient

    def is_open(self, group: str) -> float:
        g = self.govs.get(group)
        if g and g.circuit_open_until > time.time():
            return g.circuit_open_until
        return 0.0

    def persist(self) -> None:
        rows = []
        for g in self.govs.values():
            if not g.dirty:
                continue
            g.dirty = False
            # don't persist one-off website hosts unless they're in trouble
            if g.group.startswith("web:") and not g.circuit_open_until:
                continue
            rows.append((g.group, g.interval, "open" if g.circuit_open_until > time.time() else "closed",
                         g.circuit_open_until or None, g.opens, g.consecutive_failures, g.requests, g.errors,
                         g.throttled, g.last_error, g.last_ok_at or None, time.time()))
        if self.proxy.active:
            self.db.cursor_set("proxy:usage", {"status": self.proxy.status()})
        if rows:
            self.db.xm(
                "INSERT INTO host_state(host,interval,circuit,open_until,opens,consecutive_failures,requests,errors,throttled,last_error,last_ok_at,updated_at) "
                "VALUES(?,?,?,?,?,?,?,?,?,?,?,?) ON CONFLICT(host) DO UPDATE SET interval=excluded.interval,circuit=excluded.circuit,"
                "open_until=excluded.open_until,opens=excluded.opens,consecutive_failures=excluded.consecutive_failures,"
                "requests=excluded.requests,errors=excluded.errors,throttled=excluded.throttled,last_error=excluded.last_error,"
                "last_ok_at=excluded.last_ok_at,updated_at=excluded.updated_at",
                rows,
            )

    async def close(self) -> None:
        self.persist()
        await self.client.aclose()
        if self._pclient is not None:
            await self._pclient.aclose()

    async def request(
        self,
        method: str,
        url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        json_body=None,
        data=None,
        files=None,
        headers: dict | None = None,
        retries: int = 3,
        group: str | None = None,
        accept_status: tuple[int, ...] = (200, 304, 404, 410),
        max_bytes: int = 40_000_000,
        timeout: float | None = None,
    ) -> Resp:
        group = group or group_for(url)
        g = self.gov(group)
        until = self.is_open(group)
        if until:
            raise HostUnavailable(group, until)

        hdrs = dict(headers or {})
        if etag:
            hdrs["If-None-Match"] = etag
        if last_modified:
            hdrs["If-Modified-Since"] = last_modified
        outer = self.workday_sem if group.startswith("workday:") else self.web_sem if group.startswith("web:") else None
        proxied = self.proxy.applies(group)

        attempt = 0
        exit_ = None
        while True:
            attempt += 1
            if self.is_open(group):
                if g.dirty:
                    self.persist()   # just opened: make the pause visible on the Health panel now
                raise HostUnavailable(group, g.circuit_open_until)
            exit_ = self.proxy.pick() if proxied else None
            if outer:
                await outer.acquire()
            try:
                if group.startswith("workday:"):
                    await self.gov("workday_global").wait_turn()  # all tenants share Workday's infrastructure
                async with g.sem:
                    await g.wait_turn()
                    client = self._client_for(exit_.url) if exit_ else self.client
                    try:
                        r = await client.request(method, url, headers=hdrs, json=json_body, data=data, files=files,
                                                 timeout=timeout if timeout else httpx.USE_CLIENT_DEFAULT)
                        content = r.content
                        if len(content) > max_bytes:
                            content = content[:max_bytes]
                    except (httpx.TimeoutException, httpx.NetworkError, httpx.RemoteProtocolError, httpx.ProxyError) as e:
                        err = FetchError(f"{type(e).__name__}: {e}")
                        r = None
                        if exit_:
                            self.proxy.report(exit_, "error")
                        g.on_failure(f"{type(e).__name__}: {e}")
            finally:
                if outer:
                    outer.release()

            if r is not None and exit_ and r.status_code == 407:
                self.db.event("error", "proxy", "proxy rejected our credentials (HTTP 407): check PROXY_URL")
                self.proxy.report(exit_, "error")
                raise FetchError("proxy auth failed (407)", 407)
            if r is not None:
                if r.status_code in accept_status:
                    g.on_success()
                    if exit_:
                        self.proxy.report(exit_, "ok")
                    return Resp(r.status_code, r.headers, content, str(r.url))
                if r.status_code in (429, 999) or r.status_code == 503 and "retry-after" in r.headers:
                    ra = parse_retry_after(r.headers.get("retry-after"))
                    g.on_throttle(ra)
                    err = FetchError(f"HTTP {r.status_code} throttled", r.status_code, ra)
                    if ra and ra > 60:
                        raise err
                elif r.status_code >= 500 or r.status_code in (408, 425):
                    g.on_failure(f"HTTP {r.status_code}")
                    err = FetchError(f"HTTP {r.status_code}", r.status_code)
                else:
                    # 4xx other than 404/410/429: not retryable (e.g. 401/403 = we're not welcome)
                    g.on_success() if r.status_code in (400, 422) else g.on_failure(f"HTTP {r.status_code}")
                    raise FetchError(f"HTTP {r.status_code}", r.status_code)

            if attempt > retries:
                raise err
            ra = getattr(err, "retry_after", None)
            backoff = ra if ra else min(2 ** attempt + random.uniform(0, 1.5), 45)
            await asyncio.sleep(backoff)

    async def get(self, url: str, **kw) -> Resp:
        return await self.request("GET", url, **kw)

    async def post(self, url: str, json_body=None, **kw) -> Resp:
        return await self.request("POST", url, json_body=json_body, **kw)


def parse_retry_after(v: str | None) -> float | None:
    if not v:
        return None
    try:
        return max(0.0, float(v))
    except ValueError:
        pass
    try:
        dt = email.utils.parsedate_to_datetime(v)
        return max(0.0, dt.timestamp() - time.time())
    except Exception:
        return None
