# JobTracker

A self-hosted watcher for freshly posted remote jobs. It polls companies' public ATS job boards
(Greenhouse, Lever, Ashby, Workday and a pile of others), keeps discovering new companies to
watch, filters what it finds with rules from `config.toml`, has an LLM score each survivor
against your `profile.md`, and pings you on Discord when something is worth applying to.

> [!CAUTION]
> # 🚫 THIS PROJECT IS UNSUPPORTED 🚫
> ### It's a personal tool, published as-is so nobody can say it was gatekept.
> ## **NO ISSUES. NO PRs. NO HELP.**
> ### If it breaks, you get to keep both pieces.

![Alerted jobs](docs/screenshots/alerts.png)

<details>
<summary>More screenshots (sample data, all companies fictional)</summary>

**Holds & stretches.** Jobs that would fit except for one open question.

![Holds](docs/screenshots/holds.png)

**Watched boards.** Every company board being polled.

![Boards](docs/screenshots/boards.png)

**Stats.** The funnel from "job found" to "alert sent".

![Stats](docs/screenshots/stats.png)

</details>

## How to run it

Tell your agents to cook, and good luck.

(It's a Python package. There's a `pyproject.toml`, a `config.toml`, a `.env.example` and a
`profile.md` template. `python -m jobsearcher --help` exists. That's the documentation.)

## Things you will probably run into

These are hints, not fixes.

- **It's tuned for one person's search.** The defaults in `config.toml` (title regexes, queries,
  salary floors, remote/U.S. rules) and the review rubric in `jobsearcher/review.py` are
  examples. Rewrite them, and rewrite `profile.md`, or the AI reviewer will judge jobs against
  a placeholder.
- **The third-party job sites are off by default** (`[discovery.boards].enabled`). LinkedIn,
  Indeed, Glassdoor and Dice all throttle and block automated traffic, and their terms of
  service forbid it. If you turn them on, expect 429s, 403s and "are you a robot" pages. The
  [JobSpy](https://github.com/speedyapply/JobSpy) project and its issue tracker are where people
  talk about this. Read the sites' terms before you decide anything.
- **Some aggregators sit behind bot protection** and will answer with challenge pages instead
  of JSON. That's on purpose on their side. Drop those sources; don't fight them.
- **The proxy support is bare.** You get one `PROXY_URL`, applied to the host groups you list in
  `[proxy].groups`. Nothing rotates and nothing retries on a new IP. Your provider's docs are
  the place to look.
- **Search-engine "dorks" get rate-limited fast.** If discovery through search stalls, use the
  Brave Search API (`BRAVE_API_KEY`) or turn it off.
- **LLM reviews need a backend.** `[llm].backend` is `cli` (the Claude Code CLI on your own
  plan) or `api` (`ANTHROPIC_API_KEY`). Neither is free. See Anthropic's docs.
- **Resume tailoring expects a resume bank** (`data/resume_bank.json`) shaped the way
  `jobsearcher/tailor.py` and `tests/test_tailor.py` expect, plus Chrome/Chromium for PDFs. Turn
  `[resume]` off if you don't want it.
- **The GitHub code-search discovery** wants a `GITHUB_TOKEN` and will eat its rate limit.
- **Nothing ships with data.** The first run starts from an empty SQLite database in `data/` and
  takes a while to discover boards. That's normal.

## Layout

```
jobsearcher/        the app (CLI, poller, discovery, matcher, reviewer, dashboard)
jobsearcher/static/ dashboard UI
tests/              pytest suite (`pytest -q`)
config.toml         every knob
profile.md          who you are, for the AI reviewer
.env.example        secrets go in .env (gitignored)
```

## License

[WTFPL](LICENSE). Do what you want with it. Provided as is, with no warranty of any kind and no support.
