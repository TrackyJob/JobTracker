"""CLI: python -m jobsearcher <command>"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import logging.handlers
import sys
import time

from .config import load_config


def setup_logging(cfg, verbose: bool) -> None:
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s")
    fh = logging.handlers.RotatingFileHandler(cfg.data_dir / "job-searcher.log", maxBytes=10_000_000, backupCount=5)
    fh.setFormatter(fmt)
    root.addHandler(fh)
    sh = logging.StreamHandler(sys.stderr)
    sh.setFormatter(fmt)
    root.addHandler(sh)
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("anthropic").setLevel(logging.WARNING)
    logging.getLogger("httpx2").setLevel(logging.WARNING)


def cmd_run(cfg, args):
    from . import activity
    from .app import App, acquire_lock
    from .dashboard import spawn_dashboard_process
    lock = acquire_lock(cfg)  # noqa: F841 - held for process lifetime
    activity.setup(cfg.data_dir / "activity.log")  # live stream for the dashboard's Live tab / `tail`
    if not args.no_dashboard:
        # own process: busy crawlers can't starve the web UI (see dashboard.spawn_dashboard_process)
        proc = spawn_dashboard_process(args.config)
        time.sleep(1.5)
        if not proc.is_alive():
            logging.getLogger("app").error("dashboard process exited at startup (port in use?) - "
                                           "the service keeps running; check data/job-searcher.log")

    async def main():
        app = App(cfg)
        await app.run()
    asyncio.run(main())


def cmd_dashboard(cfg, args):
    from .dashboard import start_dashboard
    start_dashboard(cfg)
    print(f"dashboard on http://{cfg.general.get('dashboard_host', '127.0.0.1')}:{cfg.general.get('dashboard_port', 8787)} (Ctrl-C to stop)")
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass


def cmd_status(cfg, args):
    from .db import DB
    db = DB(cfg.db_path)
    q = lambda s, p=(): db.val(s, p, 0)
    now = time.time()
    print(f"boards: {q('SELECT COUNT(*) FROM companies WHERE status<>\"gone\"')} active "
          f"({q('SELECT COUNT(*) FROM companies WHERE discovered_at>=?', (now - 86400,))} new in 24h)")
    for r in db.all("SELECT ats, COUNT(*) n FROM companies GROUP BY ats ORDER BY n DESC"):
        print(f"  {r['ats']:<16}{r['n']}")
    print(f"candidates pending: {q('SELECT COUNT(*) FROM candidates WHERE status=\"pending\"')}  "
          f"names pending: {q('SELECT COUNT(*) FROM name_candidates WHERE status=\"pending\"')}  "
          f"sites pending: {q('SELECT COUNT(*) FROM sites WHERE status=\"pending\"')}")
    print(f"jobs: {q('SELECT COUNT(*) FROM jobs WHERE closed_at IS NULL')} open, "
          f"{q('SELECT COUNT(*) FROM jobs WHERE match=1 AND closed_at IS NULL')} prefilter matches, "
          f"{q('SELECT COUNT(*) FROM jobs WHERE alert_state=\"sent\"')} alerts sent")
    print("heartbeats:")
    for h in db.all("SELECT * FROM heartbeats ORDER BY name"):
        print(f"  {h['name']:<20}{h['status']:<7}{int(now - h['at'])}s ago  {h['detail'] or ''}")


TAIL_COLORS = {"ok": "\033[32m", "warn": "\033[33m", "error": "\033[31m", "info": ""}


def cmd_tail(cfg, args):
    """Print the live activity stream (what the service is doing right now)."""
    from datetime import datetime
    from .activity import read_since
    path = cfg.data_dir / "activity.log"
    kinds = set(args.kind.split(",")) if args.kind else None
    color = sys.stdout.isatty() and not args.no_color
    cursor = None
    first = True
    try:
        while True:
            recs, cursor = read_since(path, cursor, limit=args.lines if first else 5000,
                                      tail_bytes=max(200_000, args.lines * 400) if first else 200_000)
            first = False
            for r in recs:
                if kinds and r.get("k") not in kinds:
                    continue
                if args.quiet and r.get("res") == "304":
                    continue
                if args.grep and args.grep.lower() not in (r.get("m") or "").lower():
                    continue
                ts = datetime.fromtimestamp(r.get("t", 0)).strftime("%H:%M:%S")
                ms = f" {r['ms']}ms" if "ms" in r else ""
                line = f"{ts} {r.get('k', '?'):<8} {r.get('m', '')}{ms}"
                c = TAIL_COLORS.get(r.get("lv"), "") if color else ""
                print(f"{c}{line}\033[0m" if c else line, flush=True)
            if not args.follow:
                break
            time.sleep(0.5)
    except (KeyboardInterrupt, BrokenPipeError):
        pass


def cmd_test_notify(cfg, args):
    from .db import DB
    from .net import Net
    from .notify import Notifier

    async def main():
        db = DB(cfg.db_path)
        net = Net(cfg, db)
        n = Notifier(cfg, db, net)
        await n.send({"embeds": [{"title": "✅ job-searcher is connected",
                                  "description": "Alerts for fresh remote roles will appear here.",
                                  "color": 0x2ECC71}]})
        await net.close()
        print("sent")
    asyncio.run(main())


def cmd_poll(cfg, args):
    """Poll one board now and print what was found (debugging)."""
    from .ats import ADAPTERS
    from .db import DB
    from .net import Net

    async def main():
        db = DB(cfg.db_path)
        net = Net(cfg, db)
        b = await ADAPTERS[args.ats].fetch(net, args.slug)
        print(f"status={b.status} jobs={len(b.jobs)} name={b.name} complete={b.complete} etag={b.etag}")
        from .matcher import prefilter
        for j in b.jobs:
            pf = prefilter(cfg, j.title, j.location, j.remote, j.workplace, j.description, j.salary[1] if j.salary else None,
                           j.salary[2] if j.salary else None)
            if pf.role_match or args.all:
                age = f"{(time.time() - j.posted_at) / 3600:.0f}h" if j.posted_at else "?"
                print(f"  {'PASS' if pf.passes else 'fail'} {pf.level:<11} {age:>6}  {j.title[:70]:<70} | {j.location[:40]} | {'; '.join(pf.reasons)}")
        await net.close()
    asyncio.run(main())


def cmd_discover(cfg, args):
    """Run one discovery step (debugging)."""
    from .db import DB
    from .discovery import Discovery
    from .net import Net

    async def main():
        db = DB(cfg.db_path)
        net = Net(cfg, db)
        d = Discovery(cfg, db, net)
        fn = {"commoncrawl": d.commoncrawl_step, "hn": d.hn_step, "aggregators": d.aggregators_step, "linkedin": d.linkedin_step, "yc": d.yc_step,
              "search": d.search_step, "sites": d.site_step, "github-lists": d.github_lists_step, "github-search": d.github_search_step, "names": d.name_step, "validate": d.validate_step,
              "seed": lambda: asyncio.sleep(0, d.seed())}[args.source]
        for _ in range(args.times):
            r = await fn()
            print(args.source, "->", r)
        net.persist()
        await net.close()
    asyncio.run(main())


def cmd_proxy_test(cfg, args):
    """Check the proxy: show exit IPs, then one LinkedIn guest search through it."""
    from .boards import LI_HEADERS, LI_SEARCH, US_GEO, parse_li_cards
    from .db import DB
    from .net import Net

    async def main():
        db = DB(cfg.db_path)
        net = Net(cfg, db)
        p = net.proxy
        print(f"mode={p.mode} groups={sorted(p.groups)}")
        if not p.active:
            print("proxy is off: set PROXY_URL in .env")
            return
        try:
            r = await net._client_for(p.url).get("https://api.ipify.org?format=json", timeout=20)
            print(f"  exit -> {r.json().get('ip')}")
        except Exception as ex:  # noqa: BLE001
            print(f"  exit -> FAILED {type(ex).__name__}: {ex}")
        url = f"{LI_SEARCH}?keywords=software%20engineer&location=United%20States&geoId={US_GEO}&f_WT=2&f_TPR=r86400&sortBy=DD&start=0"
        try:
            r = await net.get(url, headers=LI_HEADERS, retries=1, accept_status=(200, 400, 404))
            print(f"linkedin via proxy: HTTP {r.status}, {len(parse_li_cards(r.text, time.time()))} job cards")
        except Exception as ex:  # noqa: BLE001
            print(f"linkedin via proxy failed: {ex}")
        print("pool:", p.status())
        net.persist()
        await net.close()
    asyncio.run(main())


def cmd_review(cfg, args):
    """Review one job (by id) with Sonnet and print the verdict."""
    from .db import DB
    from .review import Reviewer

    async def main():
        db = DB(cfg.db_path)
        r = Reviewer(cfg, db)
        j = db.one("SELECT * FROM jobs WHERE id=?", (args.job_id,))
        data = await r.review(j)
        print(json.dumps(data, indent=2))
        await r.close()
    asyncio.run(main())


def main():
    p = argparse.ArgumentParser(prog="jobsearcher")
    p.add_argument("--config", default=None)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="run the service (poller + discovery + alerts + dashboard)")
    r.add_argument("--no-dashboard", action="store_true")
    sub.add_parser("dashboard", help="serve only the dashboard")
    sub.add_parser("status", help="print a status summary")
    sub.add_parser("test-notify", help="send a test Discord message")
    pp = sub.add_parser("poll", help="poll one board and print matches")
    pp.add_argument("ats")
    pp.add_argument("slug")
    pp.add_argument("--all", action="store_true")
    dd = sub.add_parser("discover", help="run one discovery step")
    dd.add_argument("source", choices=["commoncrawl", "hn", "aggregators", "linkedin", "yc", "search", "sites", "names", "validate", "seed", "github-lists", "github-search"])
    dd.add_argument("--times", type=int, default=1)
    sub.add_parser("proxy-test", help="check the LinkedIn/Indeed proxy setup")
    tl = sub.add_parser("tail", help="show the live activity stream (polls, feeds, matches, reviews, alerts)")
    tl.add_argument("-f", "--follow", action="store_true", help="keep printing new activity")
    tl.add_argument("-n", "--lines", type=int, default=60)
    tl.add_argument("-k", "--kind", help="comma list: " + ",".join(("poll", "feed", "job", "detail", "review", "alert", "discover", "loop", "log")))
    tl.add_argument("-q", "--quiet", action="store_true", help="hide unchanged (304) board polls")
    tl.add_argument("-g", "--grep", help="only lines containing this text")
    tl.add_argument("--no-color", action="store_true")
    rv = sub.add_parser("review", help="Sonnet-review one job id")
    rv.add_argument("job_id", type=int)
    args = p.parse_args()
    cfg = load_config(args.config)
    setup_logging(cfg, args.verbose)
    {"run": cmd_run, "dashboard": cmd_dashboard, "status": cmd_status, "test-notify": cmd_test_notify, "poll": cmd_poll,
     "discover": cmd_discover, "review": cmd_review, "tail": cmd_tail, "proxy-test": cmd_proxy_test}[args.cmd](cfg, args)


if __name__ == "__main__":
    main()
