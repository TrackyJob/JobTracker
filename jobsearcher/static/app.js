(() => {
  const $ = (s, root = document) => root.querySelector(s);
  const $$ = (s, root = document) => [...root.querySelectorAll(s)];
  const esc = (s) =>
    String(s ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
  const safeUrl = (u) => (/^https?:\/\//i.test(String(u ?? "").trim()) ? esc(String(u).trim()) : "");

  async function api(path, opts) {
    let res;
    try {
      res = await fetch(path, opts);
    } catch (e) {
      const err = new Error("dashboard unreachable");
      err.status = 0;
      throw err;
    }
    if (!res.ok) {
      let msg = `HTTP ${res.status}`;
      try {
        const body = await res.json();
        if (body && body.error) msg += ` · ${body.error}`;
      } catch (e) {
        /* non-JSON error body */
      }
      const err = new Error(msg);
      err.status = res.status;
      throw err;
    }
    return res.json();
  }
  const errMsg = (e) => (e && e.message) || String(e || "unknown error");

  const fmtN = (n) => (n == null ? "—" : Number(n).toLocaleString());
  const fmtCompact = (n) => {
    if (n == null) return "";
    if (n >= 1e6) return `${(n / 1e6).toFixed(2).replace(/\.?0+$/, "")}M`;
    if (n >= 10000) return `${(n / 1000).toFixed(1).replace(/\.0$/, "")}K`;
    return Number(n).toLocaleString();
  };

  function ago(ts) {
    if (!ts) return "—";
    const d = Date.now() / 1000 - ts;
    const f = Math.abs(d);
    const s =
      f < 60
        ? `${Math.round(f)}s`
        : f < 3600
        ? `${Math.round(f / 60)}m`
        : f < 86400
        ? `${(f / 3600).toFixed(1).replace(/\.0$/, "")}h`
        : `${(f / 86400).toFixed(1).replace(/\.0$/, "")}d`;
    return d >= 0 ? `${s} ago` : `in ${s}`;
  }

  function when(ts) {
    if (!ts) return "—";
    return new Date(ts * 1000).toLocaleString([], { month: "short", day: "numeric", hour: "numeric", minute: "2-digit" });
  }

  function formatK(v, currency = "USD") {
    if (v == null || Number.isNaN(Number(v))) return "";
    const n = Number(v);
    const sym = currency === "USD" ? "$" : currency === "EUR" ? "€" : currency === "GBP" ? "£" : `${currency} `;
    if (n >= 1_000_000) return `${sym}${(n / 1_000_000).toFixed(2).replace(/\.?0+$/, "")}M`;
    if (n >= 1000) return `${sym}${Math.round(n / 1000)}K`;
    return `${sym}${Math.round(n)}`;
  }

  function formatSalary(j) {
    const c = j.salary_currency || "USD";
    if (j.salary_max != null && j.salary_max > 0) {
      const min = j.salary_min && j.salary_min > 0 ? j.salary_min : null;
      const max = j.salary_max;
      const minS = min ? formatK(min, c) : "";
      const maxS = formatK(max, c);
      if (minS && minS !== maxS) {
        return { main: `${minS}–${maxS}`, raw: j.salary_text || (j.llm && j.llm.salary) || "" };
      }
      return { main: formatK(max, c), raw: j.salary_text || (j.llm && j.llm.salary) || "" };
    }
    const llmSal =
      j.llm && j.llm.salary && !/^(unlisted|none|not\s+(listed|stated)|n\/a)$/i.test(String(j.llm.salary).trim())
        ? String(j.llm.salary).trim()
        : "";
    if (llmSal) {
      const nums = [...llmSal.matchAll(/\$?\s*(\d{2,3})(?:,(\d{3})|k)/gi)].map((m) =>
        m[2] ? Number(m[1] + m[2]) : Number(m[1]) * 1000
      );
      if (nums.length >= 2) {
        const a = formatK(nums[0], "USD");
        const b = formatK(nums[1], "USD");
        return { main: a === b ? a : `${a}–${b}`, raw: llmSal };
      }
      if (nums.length === 1 && nums[0] >= 30000) {
        return { main: formatK(nums[0], "USD"), raw: llmSal };
      }
      return { main: llmSal.length > 20 ? `${llmSal.slice(0, 19)}…` : llmSal, raw: llmSal };
    }
    if (j.salary_text) {
      const t = String(j.salary_text).trim();
      return { main: t.length > 20 ? `${t.slice(0, 19)}…` : t, raw: t };
    }
    return { main: "", raw: "" };
  }

  function formatApplicants(j) {
    if (!j.applicants && j.applicants_num == null) return "";
    const n = j.applicants_num;
    const raw = j.applicants || "";
    const low = raw.toLowerCase();
    let label = n != null ? String(n) : raw;
    let cls = "app-mid";
    if (n != null) {
      if (low.includes("first 25")) {
        label = "<25 apps";
        cls = "app-low";
      } else {
        const shownN = (raw.match(/\d[\d,]*/) || [String(n)])[0];
        label = (/\bover\b|\+|more than/.test(low) ? `${shownN}+` : shownN) + " apps";
        cls = n < 25 ? "app-low" : n >= 200 ? "app-very-high" : n >= 100 ? "app-high" : "app-mid";
      }
    }
    return `<span class="app-badge ${cls}" title="${esc(raw)}">${esc(label)}</span>`;
  }

  function formatVerdict(j) {
    if (j.llm_verdict) {
      const score = j.llm_score != null ? ` ${esc(j.llm_score)}` : "";
      return `<span class="pill v-${esc(j.llm_verdict)}">${esc(j.llm_verdict)}${score}</span>`;
    }
    if (j.llm_state === "pending") return `<span class="pill v-neutral">reviewing…</span>`;
    if (j.alert_state === "sent" || j.alert_state === "pending") return `<span class="pill v-neutral">rule match</span>`;
    if (j.dup_of) return `<span class="tag tag-dup">${esc(j.dup_reason || "repost")}</span>`;
    if (j.match) return `<span class="tag">${j.fresh ? "match" : "older"}</span>`;
    return "";
  }

  function levelLabel(lvl) {
    if (!lvl || lvl === "unspecified") return "";
    return ({ junior: "Junior", mid: "Mid", senior: "Senior", staff: "Staff+", staff_plus: "Staff+" })[lvl] || lvl;
  }

  function effLevel(j) {
    if (j.eff_level !== undefined) return j.eff_level;
    return (j.llm && j.llm.level) || j.level;
  }

  function awsTagHtml(j) {
    const central = j.llm && j.llm.aws_centrality;
    const isAws = j.aws_eff !== undefined ? j.aws_eff === 1 : j.aws === 1 || central === "present" || central === "core";
    if (!isAws) return "";
    if (central === "core") return `<span class="tag tag-aws" title="AWS core">AWS core</span>`;
    return `<span class="tag tag-aws" title="${esc(j.aws_terms || "AWS mentioned")}">AWS</span>`;
  }

  function isFresh(ts) {
    return ts && Date.now() / 1000 - ts < 86400;
  }

  const isWideSplit = () => window.matchMedia("(min-width: 1041px)").matches;

  // ---------------- Theme toggle ----------------
  const THEME_ORDER = ["auto", "dark", "light"];
  function applyTheme(t) {
    if (t === "auto") {
      document.documentElement.removeAttribute("data-theme");
      $("#theme-btn").textContent = "◐";
      $("#theme-btn").title = "Theme: System (click to switch)";
    } else if (t === "light") {
      document.documentElement.setAttribute("data-theme", "light");
      $("#theme-btn").textContent = "☀";
      $("#theme-btn").title = "Theme: Light (click to switch)";
    } else {
      document.documentElement.setAttribute("data-theme", "dark");
      $("#theme-btn").textContent = "☾";
      $("#theme-btn").title = "Theme: Dark (click to switch)";
    }
    localStorage.setItem("js_theme", t);
  }
  applyTheme(localStorage.getItem("js_theme") || "auto");
  $("#theme-btn").onclick = () => {
    const cur = localStorage.getItem("js_theme") || "auto";
    applyTheme(THEME_ORDER[(THEME_ORDER.indexOf(cur) + 1) % THEME_ORDER.length]);
  };

  // ---------------- Mobile Sidebar ----------------
  function toggleSidebar(open) {
    const sb = $("#sidebar");
    const bd = $("#sidebar-backdrop");
    const next = open == null ? !sb.classList.contains("open") : open;
    sb.classList.toggle("open", next);
    bd.hidden = !next;
  }
  $("#menu-btn").onclick = () => toggleSidebar(true);
  $("#sidebar-close").onclick = () => toggleSidebar(false);
  $("#sidebar-backdrop").onclick = () => toggleSidebar(false);

  // ---------------- Toast & Error Banners ----------------
  function toast(msg, actionLabel, onAction, kind) {
    const el = document.createElement("div");
    el.className = kind === "error" ? "toast toast-error" : "toast";
    if (kind === "error") el.setAttribute("role", "alert");
    el.innerHTML = `<span>${esc(msg)}</span>`;
    if (actionLabel && onAction) {
      const btn = document.createElement("button");
      btn.type = "button";
      btn.textContent = actionLabel;
      btn.onclick = () => {
        onAction();
        el.remove();
      };
      el.appendChild(btn);
    }
    $("#toasts").appendChild(el);
    setTimeout(() => el.remove(), kind === "error" ? 8000 : 4500);
  }
  const errorToast = (msg, retry) => toast(msg, retry ? "Retry" : null, retry, "error");

  function setLoadError(key, err, retry) {
    const el = document.getElementById(`err-${key}`);
    if (!el) return;
    if (!err) {
      el.hidden = true;
      el.innerHTML = "";
      return;
    }
    const what = { jobs: "jobs", cos: "boards", discovery: "discovery data", health: "health data", stats: "stats", live: "live activity" }[key] || key;
    el.innerHTML = `<span><strong>Couldn't load ${esc(what)}</strong> · ${esc(errMsg(err))}</span><button type="button" class="btn btn-sm">Retry</button>`;
    el.hidden = false;
    $("button", el).onclick = () => retry();
  }

  // ---------------- State & URL Persistence ----------------
  const VIEW_LABELS = {
    alerts: "Alerted (24h)",
    holds: "Holds & Stretches",
    saved: "Saved & Applied",
    reviewed: "AI Reviewed",
    matches: "Prefilter Matches",
    all: "All Target Roles",
    reposts: "Reposts",
    hidden: "Hidden",
  };
  const TAB_LABELS = {
    jobs: "Jobs",
    companies: "Watched Boards",
    discovery: "Discovery",
    stats: "Stats",
    health: "System Health",
    live: "Live Stream",
  };

  const DEFAULTS = {
    tab: "jobs",
    view: "alerts",
    sort: "posted",
    dir: "desc",
    q: "",
    verdict: "",
    level: "",
    source: "",
    days: "",
    min_salary: "",
    applicants: "",
    work_context: "",
    has_salary: false,
    aws: false,
    remote: false,
    direct_only: false,
    include_hourly_contract: false,
    include_closed: false,
    limit: 50,
    offset: 0,
    cq: "",
    cats: "",
    ctier: "",
    cstatus: "",
    cmatches: false,
    cfailing: false,
    csort: "discovered",
    cdir: "desc",
    climit: 50,
    coffset: 0,
    job: null,
  };

  const JOB_DEFAULT_DIRS = {
    posted: "desc",
    fit: "desc",
    verdict: "desc",
    salary: "desc",
    company: "asc",
    title: "asc",
    level: "desc",
    applicants: "asc",
    source: "asc",
    first_seen: "desc",
  };
  const CO_DEFAULT_DIRS = {
    name: "asc",
    ats: "asc",
    tier: "desc",
    status: "desc",
    jobs: "desc",
    eng: "desc",
    matches: "desc",
    errors: "desc",
    last_poll: "desc",
    next: "asc",
    via: "asc",
    discovered: "desc",
  };

  let state = { ...DEFAULTS };
  let currentJobs = [];
  let focusedIndex = -1;
  let focusedJobId = null;
  let openJobId = null;
  let openJobData = null;

  function setFocus(idx) {
    focusedIndex = idx;
    focusedJobId = idx >= 0 && currentJobs[idx] ? currentJobs[idx].id : null;
  }
  function resetJobFocus() {
    focusedIndex = -1;
    focusedJobId = null;
  }

  function readStateFromURL() {
    const p = new URLSearchParams(window.location.search);
    const s = { ...DEFAULTS };
    if (["jobs", "companies", "discovery", "stats", "health", "live"].includes(p.get("tab"))) s.tab = p.get("tab");
    if (["alerts", "holds", "reviewed", "matches", "reposts", "saved", "hidden", "all"].includes(p.get("view"))) {
      s.view = p.get("view");
    }
    if (p.get("sort") && JOB_DEFAULT_DIRS[p.get("sort")]) s.sort = p.get("sort");
    s.dir = ["asc", "desc"].includes(p.get("dir")) ? p.get("dir") : JOB_DEFAULT_DIRS[s.sort] || DEFAULTS.dir;
    s.q = p.get("q") || "";
    s.verdict = p.get("verdict") || "";
    s.level = p.get("level") || "";
    s.source = p.get("source") || "";
    s.days = p.get("days") || "";
    s.min_salary = p.get("min_salary") || "";
    s.applicants = p.get("applicants") || "";
    s.work_context = p.get("work_context") || "";
    s.has_salary = p.get("has_salary") === "1";
    s.aws = p.get("aws") === "1";
    s.remote = p.get("remote") === "1";
    s.direct_only = p.get("direct_only") === "1";
    s.include_hourly_contract = p.get("hourly_contract") === "1";
    s.include_closed = p.get("open") === "0";
    if (p.get("limit")) s.limit = Math.max(10, Math.min(500, parseInt(p.get("limit"), 10) || 50));
    if (p.get("offset")) s.offset = Math.max(0, parseInt(p.get("offset"), 10) || 0);

    s.cq = p.get("cq") || "";
    s.cats = p.get("cats") || "";
    s.ctier = p.get("ctier") || "";
    s.cstatus = p.get("cstatus") || "";
    s.cmatches = p.get("cmatches") === "1";
    s.cfailing = p.get("cfailing") === "1";
    if (p.get("csort") && CO_DEFAULT_DIRS[p.get("csort")]) s.csort = p.get("csort");
    s.cdir = ["asc", "desc"].includes(p.get("cdir")) ? p.get("cdir") : CO_DEFAULT_DIRS[s.csort] || DEFAULTS.cdir;
    if (p.get("climit")) s.climit = Math.max(10, Math.min(500, parseInt(p.get("climit"), 10) || 50));
    if (p.get("coffset")) s.coffset = Math.max(0, parseInt(p.get("coffset"), 10) || 0);
    s.job = p.get("job") ? parseInt(p.get("job"), 10) || null : null;
    state = s;
  }

  function writeStateToURL(push = false) {
    const p = new URLSearchParams();
    const setIf = (k, val, def) => {
      if (val !== def && val !== "" && val !== false && val != null) p.set(k, String(val));
    };
    setIf("tab", state.tab, DEFAULTS.tab);
    setIf("view", state.view, DEFAULTS.view);
    setIf("sort", state.sort, DEFAULTS.sort);
    if (state.dir !== (JOB_DEFAULT_DIRS[state.sort] || DEFAULTS.dir)) p.set("dir", state.dir);
    setIf("q", state.q, "");
    setIf("verdict", state.verdict, "");
    setIf("level", state.level, "");
    setIf("source", state.source, "");
    setIf("days", state.days, "");
    setIf("min_salary", state.min_salary, "");
    setIf("applicants", state.applicants, "");
    setIf("work_context", state.work_context, "");
    if (state.has_salary) p.set("has_salary", "1");
    if (state.aws) p.set("aws", "1");
    if (state.remote) p.set("remote", "1");
    if (state.direct_only) p.set("direct_only", "1");
    if (state.include_hourly_contract) p.set("hourly_contract", "1");
    if (state.include_closed) p.set("open", "0");
    setIf("limit", state.limit, DEFAULTS.limit);
    setIf("offset", state.offset, 0);

    setIf("cq", state.cq, "");
    setIf("cats", state.cats, "");
    setIf("ctier", state.ctier, "");
    setIf("cstatus", state.cstatus, "");
    if (state.cmatches) p.set("cmatches", "1");
    if (state.cfailing) p.set("cfailing", "1");
    setIf("csort", state.csort, DEFAULTS.csort);
    if (state.cdir !== (CO_DEFAULT_DIRS[state.csort] || DEFAULTS.cdir)) p.set("cdir", state.cdir);
    setIf("climit", state.climit, DEFAULTS.climit);
    setIf("coffset", state.coffset, 0);

    if (openJobId) p.set("job", String(openJobId));

    const qs = p.toString();
    const nextUrl = qs ? `${window.location.pathname}?${qs}` : window.location.pathname;
    if (nextUrl !== window.location.pathname + window.location.search) {
      if (push) history.pushState(null, "", nextUrl);
      else history.replaceState(null, "", nextUrl);
    }
  }

  function activeJobFilterItems() {
    const out = [];
    if (state.verdict) out.push({ k: "verdict", lbl: `Verdict: ${state.verdict}`, clear: () => (state.verdict = "") });
    if (state.level) out.push({ k: "level", lbl: `Level: ${state.level}`, clear: () => (state.level = "") });
    if (state.source) out.push({ k: "source", lbl: `Source: ${state.source}`, clear: () => (state.source = "") });
    if (state.days) out.push({ k: "days", lbl: state.days === "1" ? "Last 24h" : `Last ${state.days}d`, clear: () => (state.days = "") });
    if (state.min_salary) out.push({ k: "min_salary", lbl: `$${Math.round(Number(state.min_salary) / 1000)}K+`, clear: () => (state.min_salary = "") });
    if (state.applicants) out.push({ k: "applicants", lbl: `Apps: ${state.applicants}`, clear: () => (state.applicants = "") });
    if (state.work_context) {
      const m = WORK_CONTEXT_META[state.work_context];
      out.push({ k: "work_context", lbl: m ? m.label : state.work_context, clear: () => (state.work_context = "") });
    }
    if (state.has_salary) out.push({ k: "has_salary", lbl: "Has salary", clear: () => (state.has_salary = false) });
    if (state.aws) out.push({ k: "aws", lbl: "AWS only", clear: () => (state.aws = false) });
    if (state.remote) out.push({ k: "remote", lbl: "Remote only", clear: () => (state.remote = false) });
    if (state.direct_only) out.push({ k: "direct_only", lbl: "Direct hire only", clear: () => (state.direct_only = false) });
    if (state.include_hourly_contract) {
      out.push({ k: "include_hourly_contract", lbl: "Incl. hourly contracts", clear: () => (state.include_hourly_contract = false) });
    }
    if (state.include_closed) out.push({ k: "include_closed", lbl: "Incl. closed", clear: () => (state.include_closed = false) });
    return out;
  }

  function hasActiveJobFilters() {
    return Boolean(state.q) || activeJobFilterItems().length > 0;
  }

  function hasActiveCompanyFilters() {
    return Boolean(state.cq || state.cats || state.ctier || state.cstatus || state.cmatches || state.cfailing);
  }

  function renderFilterIndicators() {
    const items = activeJobFilterItems();
    const badge = $("#jfilters-badge");
    badge.hidden = items.length === 0;
    badge.textContent = String(items.length);
    $("#jfilters-btn").classList.toggle("on", items.length > 0 || !$("#jfilters-panel").hidden);
    $("#jreset").hidden = !hasActiveJobFilters();
    $("#creset").hidden = !hasActiveCompanyFilters();

    // Quick pills state
    const qmap = {
      days1: state.days === "1",
      sal125: state.min_salary === "125000",
      aws: state.aws,
      lt25: state.applicants === "lt25",
      hassal: state.has_salary,
    };
    $$("#quick-pills .qpill").forEach((b) => b.classList.toggle("on", Boolean(qmap[b.dataset.quick])));

    // Active filter chips bar
    const af = $("#active-filters");
    const allChips = state.q ? [{ k: "q", lbl: `"${state.q}"`, clear: () => (state.q = "") }, ...items] : items;
    if (!allChips.length) {
      af.hidden = true;
      af.innerHTML = "";
    } else {
      af.hidden = false;
      af.innerHTML =
        allChips.map((it, i) => `<button type="button" class="af-chip" data-af="${i}">${esc(it.lbl)} <span aria-hidden="true">×</span></button>`).join("") +
        `<button type="button" class="btn btn-ghost btn-sm" id="af-clear">Clear</button>`;
      $$("[data-af]", af).forEach((btn) => {
        btn.onclick = () => {
          allChips[Number(btn.dataset.af)].clear();
          state.offset = 0;
          syncControlsFromState();
          writeStateToURL(true);
          loadJobs({ resetFocus: true });
        };
      });
      $("#af-clear", af).onclick = resetJobFilters;
    }
  }

  function syncControlsFromState() {
    $$("#nav button").forEach((b) => b.classList.toggle("on", b.dataset.tab === state.tab));
    $$("#views button").forEach((b) => b.classList.toggle("on", state.tab === "jobs" && b.dataset.v === state.view));
    $$(".workspace > section[id^='tab-']").forEach((sec) => {
      if (sec.id === "tab-jobs") {
        sec.hidden = false;
        sec.classList.toggle("is-inactive", state.tab !== "jobs");
      } else {
        sec.hidden = sec.id !== `tab-${state.tab}`;
      }
    });

    const viewLabel = VIEW_LABELS[state.view] || state.view;
    $("#jobs-view-title").textContent = viewLabel;
    $("#mobile-title").textContent = state.tab === "jobs" ? viewLabel : TAB_LABELS[state.tab] || state.tab;

    $("#jq").value = state.q;
    $("#jsort").value = state.sort;
    $("#jsort-dir").textContent = state.dir === "asc" ? "↑" : "↓";
    $("#jverdict").value = state.verdict;
    $("#jlevel").value = state.level;
    $("#jsource").value = state.source;
    $("#jdays").value = state.days;
    $("#jminsal").value = state.min_salary;
    $("#japps").value = state.applicants;
    $("#jworkctx").value = state.work_context;
    $("#jhassal").checked = state.has_salary;
    $("#jaws").checked = state.aws;
    $("#jremote").checked = state.remote;
    $("#jdirect").checked = state.direct_only;
    const alwaysHourly = state.view === "saved" || state.view === "hidden";
    $("#jhourly").checked = state.include_hourly_contract || alwaysHourly;
    $("#jhourly").disabled = alwaysHourly;
    if ($("#jhourly").closest("label")) {
      $("#jhourly").closest("label").title = alwaysHourly ? "Always included in Saved & Applied / Hidden" : "";
    }
    $("#jclosed").checked = state.include_closed || state.view === "saved";
    $("#jclosed").disabled = state.view === "saved";
    if ($("#jclosed").closest("label")) {
      $("#jclosed").closest("label").title = state.view === "saved" ? "Saved & Applied always includes closed postings" : "";
    }

    $("#cq").value = state.cq;
    $("#cats").value = state.cats;
    $("#ctier").value = state.ctier;
    $("#cstatus").value = state.cstatus;
    $("#cmatches").checked = state.cmatches;
    $("#cfailing").checked = state.cfailing;

    updateSortHeaders("#cos-table", "csort", state.csort, state.cdir);
    renderFilterIndicators();
  }

  function updateSortHeaders(tableSel, attr, activeKey, dir) {
    $$(`${tableSel} th.sortable`).forEach((th) => {
      const k = th.dataset[attr];
      th.classList.toggle("sort-asc", k === activeKey && dir === "asc");
      th.classList.toggle("sort-desc", k === activeKey && dir === "desc");
      th.setAttribute("aria-sort", k === activeKey ? (dir === "asc" ? "ascending" : "descending") : "none");
    });
  }

  // ---------------- Summary & Sidebar Pulse ----------------
  let summaryReqSeq = 0;
  async function loadSummary() {
    const seq = ++summaryReqSeq;
    let s;
    try {
      s = await api("/api/summary");
    } catch (e) {
      if (seq !== summaryReqSeq) return;
      $("#sdot").className = "dot bad";
      $("#stext").textContent = e.status === 0 ? "unreachable" : "summary error";
      $("#health-pill").title = `Couldn't load summary: ${errMsg(e)}`;
      return;
    }
    if (seq !== summaryReqSeq) return;
    $("#health-pill").title = "Open System Health";

    const pulse = [
      { lbl: "Alerts 24h", val: fmtCompact(s.alerts_24h), click: () => switchToJobView("alerts") },
      { lbl: "Reviews 24h", val: fmtCompact(s.reviewed_24h), click: () => switchToJobView("reviewed") },
      { lbl: "Queue", val: fmtCompact(s.review_queue), click: () => switchTab("health") },
      { lbl: "Polls / hr", val: fmtCompact(s.polls_last_hour), click: () => switchTab("health") },
    ];
    const pEl = $("#sidebar-pulse");
    pEl.innerHTML = pulse
      .map((p, i) => `<div class="pulse-tile" data-pt="${i}"><span class="pulse-val">${esc(p.val || "0")}</span><span class="pulse-lbl">${esc(p.lbl)}</span></div>`)
      .join("");
    $$("[data-pt]", pEl).forEach((el) => {
      el.onclick = pulse[Number(el.dataset.pt)].click;
    });

    $("#nav-cos-cnt").textContent = s.companies != null ? fmtCompact(s.companies) : "";
    if (s.total_jobs != null) {
      $("#tracking-total").textContent = fmtN(s.total_jobs);
      $("#tracking-strip").title = `${fmtN(s.total_jobs)} job postings recorded · ${fmtN(s.open_jobs)} still open · +${fmtN(s.new_jobs_24h)} new in the last 24h · open Stats`;
      $("#tracking-open").textContent = s.new_jobs_24h != null ? `+${fmtCompact(s.new_jobs_24h)}` : "";
    }

    const bad = (s.heartbeats || []).filter((h) => h.status === "error");
    const stale = s.last_poll_ok && Date.now() / 1000 - s.last_poll_ok > 1800;
    $("#sdot").className = "dot" + (stale ? " bad" : bad.length ? " warn" : "");
    $("#stext").textContent = stale
      ? "polling stalled"
      : bad.length
      ? `${bad.length} loop err`
      : `healthy · ${ago(s.last_poll_ok)}`;
    $("#nav-health-dot").hidden = !(stale || bad.length);

    if (s.view_counts) {
      $$("#views .nav-cnt").forEach((el) => {
        const v = s.view_counts[el.dataset.cnt];
        el.textContent = v != null ? fmtCompact(v) : "";
      });
    }

    const catsSel = $("#cats");
    if (catsSel.options.length < 2 && s.companies_by_ats) {
      s.companies_by_ats.forEach((r) => catsSel.add(new Option(`${r.ats} (${fmtN(r.n)})`, r.ats)));
      catsSel.value = state.cats;
    }

    const srcSel = $("#jsource");
    if (srcSel.options.length < 2 && s.job_sources) {
      s.job_sources.forEach((r) => srcSel.add(new Option(`${r.source} (${fmtN(r.n)})`, r.source)));
      srcSel.value = state.source;
    }
  }

  // ---------------- Jobs List (Split-Pane Cards) ----------------
  let jobsReqSeq = 0;
  let lastJobsSig = "";

  async function loadJobs(opts = {}) {
    const seq = ++jobsReqSeq;
    if (opts.resetFocus) resetJobFocus();
    const p = new URLSearchParams({
      view: state.view,
      sort: state.sort,
      dir: state.dir,
      limit: String(state.limit),
      offset: String(state.offset),
    });
    if (state.include_closed) p.set("open", "0");
    else if (state.view !== "saved") p.set("open", "1");
    if (state.q) p.set("q", state.q);
    if (state.verdict) p.set("verdict", state.verdict);
    if (state.level) p.set("level", state.level);
    if (state.source) p.set("source", state.source);
    if (state.days) p.set("days", state.days);
    if (state.min_salary) p.set("min_salary", state.min_salary);
    if (state.applicants) p.set("applicants", state.applicants);
    if (state.work_context) p.set("work_context", state.work_context);
    if (state.has_salary) p.set("has_salary", "1");
    if (state.aws) p.set("aws", "1");
    if (state.remote) p.set("remote", "1");
    if (state.direct_only) p.set("direct_only", "1");
    if (state.include_hourly_contract) p.set("hide_hourly_contract", "0");

    let r;
    try {
      r = await api(`/api/jobs?${p}`);
    } catch (e) {
      if (seq !== jobsReqSeq) return;
      setLoadError("jobs", e, () => loadJobs());
      if (!currentJobs.length) $("#jobs").innerHTML = "";
      return;
    }
    if (seq !== jobsReqSeq) return;
    setLoadError("jobs", null);

    const total = Number(r.total) || 0;
    if (total > 0 && state.offset >= total) {
      state.offset = Math.max(0, Math.floor((total - 1) / state.limit) * state.limit);
      writeStateToURL(false);
      return loadJobs(opts);
    }

    const sig = `${p}|${JSON.stringify(r, (k, v) => (k === "last_seen" ? undefined : v))}`;
    if (opts.quiet && sig === lastJobsSig) {
      refreshAges();
      return;
    }
    lastJobsSig = sig;

    const prevIndex = focusedIndex;
    currentJobs = r.items || [];
    let idx = focusedJobId != null ? currentJobs.findIndex((x) => x.id === focusedJobId) : -1;
    if (idx < 0 && focusedJobId != null && prevIndex >= 0 && currentJobs.length) {
      idx = Math.min(prevIndex, currentJobs.length - 1);
    }
    if (idx < 0 && openJobId) idx = currentJobs.findIndex((x) => x.id === openJobId);
    if (idx < 0 && currentJobs.length && isWideSplit()) idx = 0;
    setFocus(idx);

    $("#jcount").textContent = fmtN(r.total);
    const listEl = $("#jobs");
    if (!currentJobs.length) {
      listEl.innerHTML = `<div class="empty-state">
        <b>No jobs match these filters</b>
        <div>${hasActiveJobFilters() ? "Try loosening your search, salary, age, or verdict filters." : "Nothing in this view yet. Try Holds & Stretches or All Target Roles."}</div>
        ${hasActiveJobFilters() ? `<button type="button" class="btn btn-sm" id="empty-reset">Reset filters</button>` : ""}
      </div>`;
      $("#empty-reset")?.addEventListener("click", resetJobFilters);
      if (state.tab === "jobs" && !state.job) clearDetailPane();
    } else {
      listEl.innerHTML = currentJobs.map((j, i) => renderJobCard(j, i)).join("");
      bindJobCardEvents();
      // On desktop split-pane, auto-preview the focused/first job if nothing is open yet
      if (state.tab === "jobs" && isWideSplit() && !openJobId && idx >= 0) {
        openJob(currentJobs[idx].id, false);
      } else {
        updateDetailPosition();
      }
    }

    renderPager($("#jpager"), r.total, state.limit, state.offset, (nextOff, nextLim) => {
      state.offset = nextOff;
      state.limit = nextLim;
      writeStateToURL(true);
      loadJobs({ resetFocus: true });
      $("#job-list-scroll").scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  function refreshAges() {
    $$("#jobs [data-ago]").forEach((el) => {
      el.textContent = ago(Number(el.dataset.ago));
    });
  }

  const WORK_CONTEXT_META = {
    product_platform: { label: "Software Platform", cls: "tag-ctx-product" },
    consultancy: { label: "Consultancy", cls: "tag-ctx-consult" },
    customer_facing: { label: "Customer-Facing", cls: "tag-ctx-customer" },
    gov_contractor: { label: "Gov Contractor", cls: "tag-ctx-gov" },
    enterprise_it: { label: "Enterprise IT", cls: "tag-ctx-ent" },
  };

  function workContextBadgeHtml(j) {
    const a = j.llm;
    if (!a) return "";
    const meta = WORK_CONTEXT_META[a.work_context];
    const note = (a.work_context_note || "").trim();
    if (!meta && !note) return "";
    const label = meta ? meta.label : note;
    const tip = meta && note ? `${meta.label} — ${note}` : label;
    const cls = meta ? meta.cls : "";
    return `<span class="tag ${cls}" title="${esc(tip)}">${esc(label)}</span>`;
  }

  function remoteBadgeHtml(j, isRemote) {
    const rc = j.llm && j.llm.remote_confidence != null ? Number(j.llm.remote_confidence) : null;
    if (rc != null) {
      const cls = rc >= 80 ? "tag-remote" : rc >= 50 ? "tag-remote-warn" : "tag-remote-low";
      return `<span class="tag ${cls}" title="${esc(j.llm.remote_basis || `Remote confidence ${rc}%`)}">Remote ${rc}%</span>`;
    }
    if (isRemote) return `<span class="tag tag-remote">Remote</span>`;
    if (j.workplace) return `<span class="tag">${esc(j.workplace)}</span>`;
    return "";
  }

  function renderJobCard(j, idx) {
    const sal = formatSalary(j);
    const isRemote = j.remote === 1 || j.workplace === "remote" || (j.llm && j.llm.us_remote_eligible === "yes");
    const txNo = j.llm && j.llm.home_state_ok === "no";
    const lvl = levelLabel(effLevel(j));
    const awsTag = awsTagHtml(j);
    const apps = formatApplicants(j);
    const postUrl = safeUrl(j.url);

    const statusTag =
      j.user_status === "saved"
        ? `<span class="tag tag-saved">★ Saved</span>`
        : j.user_status === "applied"
        ? `<span class="tag tag-applied">✓ Applied</span>`
        : j.user_status === "hidden"
        ? `<span class="tag tag-hidden">Hidden</span>`
        : "";
    const closedTag = j.closed_at ? `<span class="tag tag-closed">Closed</span>` : "";
    const dupTag = j.dup_of ? `<span class="tag tag-dup" title="${esc(j.dup_reason || "Duplicate")}">Repost</span>` : "";
    const isAgency = Boolean(j.is_agency || (j.llm && j.llm.looks_like_copy_or_agency));
    const agencyPen = j.llm && j.llm.agency_penalty ? ` (-${j.llm.agency_penalty} fit)` : "";
    const agencyTag = isAgency
      ? `<span class="tag tag-agency" title="Staffing agency / third-party recruiter listing${esc(agencyPen)}">Agency</span>`
      : "";
    const ctxTag = workContextBadgeHtml(j);

    const vBar = j.llm_verdict ? `v-bar-${esc(j.llm_verdict)}` : "";
    const cls = [
      "job-card",
      vBar,
      idx === focusedIndex ? "focused" : "",
      j.id === openJobId ? "selected" : "",
      j.closed_at ? "is-closed" : "",
      j.user_status === "hidden" ? "is-hidden" : "",
    ]
      .filter(Boolean)
      .join(" ");

    const locText = j.location || (isRemote ? "Remote" : "");
    const ageTs = j.posted_at || j.first_seen;
    const ageHtml = j.posted_at
      ? `<span class="jc-age ${isFresh(j.posted_at) ? "fresh" : ""}" data-ago="${esc(j.posted_at)}" title="Posted ${when(j.posted_at)} · Seen ${ago(j.first_seen)}">${ago(j.posted_at)}</span>`
      : `<span class="jc-age" data-ago="${esc(j.first_seen || "")}" title="Undated · first seen ${when(j.first_seen)}">seen ${ago(j.first_seen)}</span>`;

    const blurb =
      j.llm && j.llm.fit_summary
        ? `<div class="jc-blurb">${esc(j.llm.fit_summary)}</div>`
        : "";

    return `<article class="${cls}" role="option" aria-selected="${j.id === openJobId}" data-id="${esc(j.id)}" data-idx="${idx}">
      <div class="jc-top">
        <div class="jc-title">${esc(j.title)}</div>
        ${formatVerdict(j)}
      </div>
      <div class="jc-meta">
        <span class="jc-company">${esc(j.company_name || "Unknown")}</span>
        ${locText ? `<span class="jc-sep">·</span><span>${txNo ? `<span class="bad">State excl</span> · ` : ""}${esc(locText)}</span>` : ""}
        <span class="jc-sep">·</span>
        ${ageHtml}
      </div>
      <div class="jc-chips">
        ${sal.main ? `<span class="tag tag-sal" title="${esc(sal.raw || sal.main)}">${esc(sal.main)}</span>` : ""}
        ${remoteBadgeHtml(j, isRemote)}
        ${awsTag}
        ${lvl ? `<span class="tag">${esc(lvl)}</span>` : ""}
        ${apps}
        <span class="tag">${esc(j.source)}</span>
        ${ctxTag}${agencyTag}${statusTag}${closedTag}${dupTag}
      </div>
      ${blurb}
      <div class="jc-actions">
        ${postUrl ? `<a class="act-btn" href="${postUrl}" target="_blank" rel="noopener" title="Open posting ↗" aria-label="Open posting" data-stop="1">↗</a>` : ""}
        <button type="button" class="act-btn ${j.user_status === "saved" ? "on-saved" : ""}" data-act="saved" data-id="${esc(j.id)}" title="${j.user_status === "saved" ? "Unsave (s)" : "Save (s)"}">★</button>
        <button type="button" class="act-btn ${j.user_status === "applied" ? "on-applied" : ""}" data-act="applied" data-id="${esc(j.id)}" title="${j.user_status === "applied" ? "Unmark applied (a)" : "Mark applied (a)"}">✓</button>
        <button type="button" class="act-btn act-hide" data-act="hidden" data-id="${esc(j.id)}" title="${j.user_status === "hidden" ? "Unhide" : "Hide (x)"}">✕</button>
      </div>
    </article>`;
  }

  function bindJobCardEvents() {
    $$("#jobs .job-card").forEach((card) => {
      card.onclick = (e) => {
        if (e.target.closest("[data-stop]") || e.target.closest("[data-act]")) return;
        setFocus(Number(card.dataset.idx));
        highlightFocusedRow();
        openJob(Number(card.dataset.id));
      };
    });
    $$("#jobs [data-act]").forEach((btn) => {
      btn.onclick = (e) => {
        e.stopPropagation();
        const id = Number(btn.dataset.id);
        const targetStatus = btn.dataset.act;
        const job = currentJobs.find((x) => x.id === id);
        if (!job) return;
        const next = job.user_status === targetStatus ? "new" : targetStatus;
        setJobStatus(id, next, job.user_status);
      };
    });
  }

  const statusPending = new Set();
  async function setJobStatus(id, nextStatus, prevStatus) {
    if (statusPending.has(id)) return false;
    statusPending.add(id);
    try {
      await api(`/api/job/${id}/status`, {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ status: nextStatus }),
      });
    } catch (e) {
      errorToast(`Couldn't update job status: ${errMsg(e)}`, () => setJobStatus(id, nextStatus, prevStatus));
      return false;
    } finally {
      statusPending.delete(id);
    }
    const labels = { saved: "Saved job", applied: "Applied · moved to Saved & Applied", hidden: "Hidden job", new: "Reset status" };
    toast(
      labels[nextStatus] || "Updated",
      prevStatus && prevStatus !== nextStatus ? "Undo" : null,
      () => setJobStatus(id, prevStatus, nextStatus)
    );
    loadSummary();
    const wasListed = currentJobs.some((x) => x.id === id);
    await loadJobs();
    if (openJobId === id) {
      const stillListed = currentJobs.some((x) => x.id === id);
      const next = wasListed && !stillListed && focusedIndex >= 0 ? currentJobs[focusedIndex] : null;
      if (next) openJob(next.id, true);
      else if (stillListed || !wasListed) openJob(id, false);
      else clearDetailPane();
    }
    return true;
  }

  // ---------------- Job Detail Pane ----------------
  let jobReqSeq = 0;
  let resumePollTimer = null;
  function stopResumePoll() {
    if (resumePollTimer) {
      clearTimeout(resumePollTimer);
      resumePollTimer = null;
    }
  }

  function updateDetailPosition() {
    const idx = openJobId ? currentJobs.findIndex((x) => x.id === openJobId) : -1;
    $("#dpos").textContent = idx >= 0 ? `${idx + 1} / ${currentJobs.length}` : "";
    $("#dprev").disabled = idx <= 0;
    $("#dnext").disabled = idx < 0 || idx >= currentJobs.length - 1;
    $$("#jobs .job-card").forEach((c) => {
      const sel = Number(c.dataset.id) === openJobId;
      c.classList.toggle("selected", sel);
      c.setAttribute("aria-selected", String(sel));
    });
  }

  function clearDetailPane() {
    stopResumePoll();
    jobReqSeq++;
    openJobId = null;
    openJobData = null;
    $("#detail-shell").hidden = true;
    $("#detail-empty").hidden = false;
    $("#drawer").classList.remove("open", "overlay-open");
    $("#backdrop").hidden = true;
    updateDetailPosition();
    writeStateToURL(false);
  }

  async function openJob(id, updateUrl = true) {
    stopResumePoll();
    const seq = ++jobReqSeq;
    openJobId = id;
    updateDetailPosition();
    if (updateUrl) writeStateToURL(false);

    let j;
    try {
      j = await api(`/api/job/${id}`);
    } catch (e) {
      if (seq !== jobReqSeq) return;
      if (e.status === 404) {
        errorToast(`Job #${id} no longer exists`);
        clearDetailPane();
      } else {
        errorToast(`Couldn't load job #${id}: ${errMsg(e)}`, () => openJob(id));
      }
      return;
    }
    if (seq !== jobReqSeq || openJobId !== id) return;
    openJobData = j;
    const a = j.llm;
    const sal = formatSalary(j);
    const ex = j.extra || {};
    const directCand = ex.direct_url || (ex.direct && !String(ex.direct).includes("indeed.com") ? ex.direct : null);
    const directUrl = directCand && directCand !== j.url ? directCand : null;
    const easyApply = !directUrl && j.source === "linkedin" && ex.apply_type === "easy";
    const postUrl = safeUrl(j.url);
    const directHref = safeUrl(directUrl);

    $("#did").textContent = `#${j.id}`;

    const primaryApply = directHref
      ? `<a class="btn btn-primary" href="${directHref}" target="_blank" rel="noopener">Apply on company site ↗</a>`
      : postUrl
      ? `<a class="btn btn-primary" href="${postUrl}" target="_blank" rel="noopener">Open posting ↗</a>`
      : "";
    const secondaryLink =
      directHref && postUrl
        ? `<a class="btn" href="${postUrl}" target="_blank" rel="noopener">${esc(j.source)} listing ↗</a>`
        : "";

    $("#dh").innerHTML = `
      <h2 class="detail-title">${esc(j.title)}</h2>
      <div class="detail-sub">
        <button type="button" class="company-link" id="filter-co" title="Filter all jobs from ${esc(j.company_name || "")}">${esc(j.company_name || "Unknown company")}</button>
        <span>·</span>
        <span class="tag">${esc(j.source)}</span>
        ${j.company ? `<code>${esc(j.company.ats)}/${esc(j.company.slug)}</code>` : ""}
        ${j.closed_at ? `<span class="tag tag-closed">Closed ${ago(j.closed_at)}</span>` : ""}
        ${j.user_status !== "new" ? `<span class="tag tag-${esc(j.user_status)}">${esc(j.user_status)}</span>` : ""}
        ${workContextBadgeHtml(j)}
        ${j.is_agency || (a && a.looks_like_copy_or_agency) ? `<span class="tag tag-agency" title="Staffing agency / third-party recruiter listing">Agency hire</span>` : ""}
        ${easyApply ? `<span class="tag">Easy Apply</span>` : ""}
      </div>
      <div class="detail-actions">
        ${primaryApply}
        ${secondaryLink}
        <button type="button" class="btn ${j.user_status === "saved" ? "active-saved" : ""}" data-dst="saved">★ ${j.user_status === "saved" ? "Saved" : "Save"}</button>
        <button type="button" class="btn ${j.user_status === "applied" ? "active-applied" : ""}" data-dst="applied">✓ ${j.user_status === "applied" ? "Applied" : "Mark applied"}</button>
        <button type="button" class="btn ${j.user_status === "hidden" ? "active-hidden" : ""}" data-dst="hidden">✕ ${j.user_status === "hidden" ? "Hidden" : "Hide"}</button>
        ${j.user_status !== "new" ? `<button type="button" class="btn btn-ghost btn-sm" data-dst="new">Reset</button>` : ""}
        <span class="detail-actions-sep"></span>
        ${(() => {
          const r = j.resume;
          const rs = j.resume_settings || {};
          if (r && r.status === "done") {
            return `<button type="button" class="btn btn-sm" id="preview-resume-btn">👁 Preview &amp; Edit PDF</button>`;
          }
          if (r && (r.status === "pending" || r.status === "running")) {
            return `<button type="button" class="btn btn-sm" id="tailor-btn" disabled>⏳ ${r.edit_notes ? "Applying edits…" : "Tailoring…"}</button>`;
          }
          if (rs.enabled && rs.bank_ready) {
            return `<button type="button" class="btn btn-sm" id="tailor-btn">📄 Tailor resume</button>`;
          }
          return "";
        })()}
        <button type="button" class="btn btn-sm" id="rerev">${a ? "↻ Re-review" : "✦ AI review"}</button>
      </div>
    `;

    const rc = a && a.remote_confidence != null ? Math.max(0, Math.min(100, Number(a.remote_confidence))) : null;
    const rcCls = rc == null ? "fill-good" : rc >= 80 ? "fill-strong" : rc >= 50 ? "fill-conditional" : "fill-bad";
    const fitScore = a && a.fit_score != null ? Math.max(0, Math.min(100, Number(a.fit_score))) : null;
    const vCls = j.llm_verdict || "neutral";

    const aiSection = a
      ? `<div class="ai-hero verdict-${esc(vCls)}">
          <div class="ai-meters">
            <div class="meter-box">
              <div class="meter-head">
                <span class="meter-label">AI Fit Verdict</span>
                <span class="pill v-${esc(vCls)}">${esc(j.llm_verdict || "reviewed")}${fitScore != null ? ` · ${fitScore}` : ""}</span>
              </div>
              <div class="meter-track"><div class="meter-fill fill-${esc(vCls)}" style="width:${fitScore ?? 0}%"></div></div>
              <div class="meter-sub">${a._usage && a._usage.model ? `Reviewed by ${esc(a._usage.model)}` : "AI assessment"}${a.looks_like_copy_or_agency || j.is_agency ? (a.agency_penalty ? ` · Agency hire (-${esc(a.agency_penalty)} fit)` : " · Agency hire") : ""}</div>
            </div>
            <div class="meter-box">
              <div class="meter-head">
                <span class="meter-label">Remote Confidence</span>
                <span class="meter-val">${rc != null ? `${rc}%` : "—"}</span>
              </div>
              <div class="meter-track"><div class="meter-fill ${rcCls}" style="width:${rc ?? 0}%"></div></div>
              <div class="meter-sub">${esc(a.remote_basis || (a.us_remote_eligible ? `US remote: ${a.us_remote_eligible} · Home state: ${a.home_state_ok || "?"}` : "Not scored"))}</div>
            </div>
          </div>
          ${a.fit_summary ? `<p class="ai-summary">${esc(a.fit_summary)}</p>` : ""}
          ${a.main_work ? `<p class="ai-work"><strong>Day-to-day:</strong> ${esc(a.main_work)}</p>` : ""}
          ${a.hold_condition ? `<div class="hold-banner"><strong>Hold condition:</strong> ${esc(a.hold_condition)}</div>` : ""}
          ${a.caveats && a.caveats.length ? `<ul class="caveats">${a.caveats.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}
        </div>`
      : `<div class="ai-hero">
          <div class="sub">${
            j.llm_state === "pending"
              ? "Waiting in AI review queue…"
              : j.llm_error
              ? `AI review failed: ${esc(j.llm_error)}`
              : "Not AI-reviewed yet (only fresh prefilter matches are reviewed automatically). Click AI review above to queue it."
          }</div>
        </div>`;

    const dupSection = j.dup
      ? `<div class="dup-callout">
          <div><strong>Repost / Duplicate:</strong> ${esc(j.dup_reason || "matched earlier listing")} — ${esc(j.dup.title)} (${esc(j.dup.source)}, seen ${ago(j.dup.first_seen)})</div>
          <button type="button" class="btn btn-sm" data-dup="${esc(j.dup.id)}">Inspect original →</button>
        </div>`
      : "";

    const resumeSection = (() => {
      const r = j.resume;
      if (!r) return "";
      if (r.status === "pending" || r.status === "running") {
        const busyTitle = r.edit_notes ? `⏳ Applying edits (${r.edit_backend || "agy"})…` : "⏳ Tailoring resume…";
        return `<div class="resume-card">
          <div class="resume-card-hd">
            <div class="resume-card-title"><span>${esc(busyTitle)}</span><span class="sub">Usually ~20–40s</span></div>
            <button type="button" class="btn btn-ghost btn-sm" id="resume-settings-link">Settings</button>
          </div>
          ${r.edit_notes ? `<div class="sub">Notes: ${esc(r.edit_notes)}</div>` : ""}
        </div>`;
      }
      if (r.status === "failed") {
        return `<div class="resume-card">
          <div class="resume-card-hd">
            <div class="resume-card-title"><span class="bad">Resume tailoring failed</span></div>
            <div class="resume-card-actions">
              <button type="button" class="btn btn-sm" id="retailor-btn">↻ Retry</button>
              <button type="button" class="btn btn-ghost btn-sm" id="resume-settings-link">Settings</button>
            </div>
          </div>
          <div class="sub">${esc(r.error || "Unknown error")}</div>
        </div>`;
      }
      if (r.status === "done") {
        const d = r.data || {};
        const meta = d._meta || {};
        const audit = d._audit || {};
        const warns = [
          ...(audit.leaks || []).map((x) => `Forbidden term: ${x}`),
          ...(audit.fake_metrics || []).map((x) => `Metric check: ${x}`),
          ...(audit.repeated || []).map((x) => `Repeated keyword (${x})`),
        ];
        const polishBadge = meta.polish_model
          ? `<span class="tag tag-ctx-product" title="English polished via agy (${esc(meta.polish_model)})">Polished · ${esc(meta.polish_model)}</span>`
          : meta.polish_error
          ? `<span class="tag tag-agency" title="${esc(meta.polish_error)}">Polish skipped</span>`
          : "";
        const changes = d.changes_summary || [];
        const gaps = d.gaps_not_claimed || [];
        return `<div class="resume-card">
          <div class="resume-card-hd">
            <div class="resume-card-title">
              <span>📄 Tailored Resume</span>
              <span class="tag">${esc(r.pages || 1)}p PDF</span>
              ${polishBadge}
              <span class="sub">${ago(r.updated_at)}</span>
            </div>
            <div class="resume-card-actions">
              <button type="button" class="btn btn-sm btn-primary" id="preview-resume-card-btn">👁 Preview &amp; Edit</button>
              <a class="btn btn-sm" href="/api/job/${esc(j.id)}/resume.pdf?download=1">↓ Download</a>
              <button type="button" class="btn btn-ghost btn-sm" id="retailor-btn">↻ Re-tailor</button>
              <button type="button" class="btn btn-ghost btn-sm" id="resume-settings-link">Settings</button>
            </div>
          </div>
          ${r.error ? `<div class="resume-audit-warn">${esc(r.error)}</div>` : ""}
          ${warns.length ? `<div class="resume-audit-warn"><strong>Review before sending:</strong> ${esc(warns.join(" · "))}</div>` : ""}
          ${changes.length ? `<ul class="resume-list">${changes.map((c) => `<li>${esc(c)}</li>`).join("")}</ul>` : ""}
          ${gaps.length ? `<details class="resume-gaps"><summary>Gaps intentionally NOT claimed (${gaps.length})</summary><div style="margin-top:4px">${esc(gaps.join(" · "))}</div></details>` : ""}
        </div>`;
      }
      return "";
    })();

    const awsLabel = (() => {
      const central = a && a.aws_centrality;
      if (j.aws_eff === undefined) return central || (j.aws === 1 ? "present" : "—");
      if (j.aws_eff === 1) return central === "core" || central === "present" ? central : "mentioned";
      return central || "—";
    })();

    const facts = [
      {
        lbl: "Compensation",
        val: sal.main || "Unlisted",
        cls: sal.main ? "is-sal" : "",
        sub: sal.raw && sal.raw !== sal.main ? sal.raw : j.salary_currency && j.salary_max ? j.salary_currency : "Not listed in posting",
      },
      {
        lbl: "Location & Remote",
        val: j.location || (j.remote ? "Remote" : "—"),
        sub: a
          ? `US remote: ${a.us_remote_eligible || "?"} · Home state: ${a.home_state_ok || "?"}`
          : j.workplace || (j.remote ? "remote" : "unspecified"),
      },
      {
        lbl: "Timing & Competition",
        val: j.posted_at ? `Posted ${ago(j.posted_at)}` : `Seen ${ago(j.first_seen)}`,
        sub: [j.posted_at ? when(j.posted_at) : "Undated", j.applicants || null].filter(Boolean).join(" · "),
      },
      {
        lbl: "Level & Stack",
        val: `${levelLabel(effLevel(j)) || "Unspecified"} · AWS ${awsLabel}`,
        sub: [j.aws_terms ? j.aws_terms : null, a && a.employment_type ? a.employment_type : null, a && a.education_requirement && a.education_requirement !== "none stated" ? `Edu: ${a.education_requirement}` : null]
          .filter(Boolean)
          .join(" · "),
      },
      ...(a && (WORK_CONTEXT_META[a.work_context] || (a.work_context_note || "").trim())
        ? [
            {
              lbl: "Role & Org Context",
              val: (WORK_CONTEXT_META[a.work_context] && WORK_CONTEXT_META[a.work_context].label) || "Role Context",
              sub: (a.work_context_note || "").trim() || (a.looks_like_copy_or_agency || j.is_agency ? "Third-party agency placement" : "Direct company hire"),
            },
          ]
        : []),
    ];

    $("#db").innerHTML = `
      ${aiSection}
      ${resumeSection}
      ${dupSection}
      <div class="facts-grid">
        ${facts
          .map(
            (f) => `<div class="fact-box">
              <div class="fact-lbl">${esc(f.lbl)}</div>
              <div class="fact-val ${f.cls || ""}">${esc(f.val)}</div>
              ${f.sub ? `<div class="fact-sub">${esc(f.sub)}</div>` : ""}
            </div>`
          )
          .join("")}
      </div>
      <div class="desc-card">
        <div class="desc-section-hd">
          <h3>Job Description</h3>
          ${j.description ? `<span class="sub mono">${fmtN(j.description.length)} chars</span>` : ""}
        </div>
        <div class="desc-body">${esc(j.description || "(Description not fetched yet)")}</div>
      </div>
      <details class="meta-details">
        <summary>Pipeline &amp; Prefilter Metadata</summary>
        <dl class="kv">
          <dt>Prefilter</dt><dd>${j.match ? "Pass" : "Fail"}${j.match_reasons ? ` · ${esc(j.match_reasons)}` : ""}${j.score != null ? ` (rule score ${esc(j.score)})` : ""}</dd>
          <dt>Alert state</dt><dd>${esc(j.alert_state || "none")}${j.alert_reason ? ` · ${esc(j.alert_reason)}` : ""}</dd>
          <dt>First seen</dt><dd>${when(j.first_seen)} (${ago(j.first_seen)})</dd>
          ${j.company ? `<dt>Board</dt><dd>${esc(j.company.ats)}/${esc(j.company.slug)} · tier ${esc(j.company.tier)} · via ${esc(j.company.discovered_via || "?")}</dd>` : ""}
        </dl>
      </details>
    `;

    $("#detail-empty").hidden = true;
    $("#detail-shell").hidden = false;

    const overlayMode = state.tab !== "jobs" || !isWideSplit();
    $("#drawer").classList.toggle("overlay-open", state.tab !== "jobs");
    $("#drawer").classList.toggle("open", overlayMode);
    $("#backdrop").hidden = !overlayMode;

    // Bind detail header events
    $("#filter-co")?.addEventListener("click", () => {
      if (!j.company_name) return;
      clearJobFilterState();
      state.tab = "jobs";
      state.view = "all";
      state.q = j.company_name;
      resetJobFocus();
      syncControlsFromState();
      writeStateToURL(true);
      load();
    });
    $$("#dh [data-dst]").forEach((btn) => {
      btn.onclick = () => {
        const st = btn.dataset.dst;
        const next = st !== "new" && j.user_status === st ? "new" : st;
        setJobStatus(id, next, j.user_status);
      };
    });
    $("#rerev").onclick = async () => {
      const btn = $("#rerev");
      const label = btn.textContent;
      btn.disabled = true;
      btn.textContent = "Queuing…";
      try {
        await api(`/api/job/${id}/review`, { method: "POST", body: "{}" });
      } catch (e) {
        btn.disabled = false;
        btn.textContent = label;
        errorToast(`Couldn't queue AI review: ${errMsg(e)}`);
        return;
      }
      btn.textContent = "Queued…";
      toast("Queued for AI review");
      loadSummary();
    };
    const triggerTailor = async (force) => {
      try {
        await api(`/api/job/${id}/resume`, { method: "POST", body: JSON.stringify({ force: Boolean(force) }) });
      } catch (e) {
        errorToast(`Couldn't tailor resume: ${errMsg(e)}`);
        return;
      }
      toast("Tailoring resume (~40s)…");
      openJob(id, false);
    };
    $("#tailor-btn")?.addEventListener("click", () => triggerTailor(false));
    $("#retailor-btn")?.addEventListener("click", () => triggerTailor(true));
    $("#preview-resume-btn")?.addEventListener("click", () => openResumeModal(j));
    $("#preview-resume-card-btn")?.addEventListener("click", () => openResumeModal(j));
    $("#resume-settings-link")?.addEventListener("click", () => {
      closeDrawerOverlay();
      switchTab("health");
    });
    if (resumeModalJobId === id && !$("#resume-modal").hidden) {
      renderResumeModal(j);
    }
    if (j.resume && (j.resume.status === "pending" || j.resume.status === "running")) {
      resumePollTimer = setTimeout(() => {
        if (openJobId === id) openJob(id, false);
      }, 3500);
    }
    $$("#db [data-dup]").forEach((btn) => {
      btn.onclick = () => openJob(Number(btn.dataset.dup));
    });
    $("#db").scrollTop = 0;
  }

  let resumeModalJobId = null;
  let resumeModalLastStamp = null;

  function renderResumeModal(j) {
    const r = j.resume || {};
    const d = r.data || {};
    const meta = d._meta || {};
    const audit = d._audit || {};
    const busy = r.status === "pending" || r.status === "running";

    $("#rm-title").textContent = `${j.title} — ${j.company_name || "Unknown"}`;
    $("#rm-sub").textContent = r.pdf_name ? `${r.pdf_name} · ${r.pages || 1}p` : "";
    const rev = meta.revision ? `Rev ${meta.revision}` : "Rev 1";
    const modelTag = meta.last_edit_model || meta.polish_model || meta.model || "";
    $("#rm-rev").textContent = [rev, modelTag].filter(Boolean).join(" · ");

    const stamp = `${j.id}-${r.updated_at || 0}`;
    const pdfBase = `/api/job/${encodeURIComponent(j.id)}/resume.pdf`;
    $("#rm-open").href = `${pdfBase}?v=${encodeURIComponent(r.updated_at || Date.now())}`;
    $("#rm-download").href = `${pdfBase}?download=1&v=${encodeURIComponent(r.updated_at || Date.now())}`;
    if (r.status === "done" && stamp !== resumeModalLastStamp) {
      resumeModalLastStamp = stamp;
      $("#rm-iframe").src = `${pdfBase}?v=${encodeURIComponent(r.updated_at || Date.now())}#view=FitH`;
    }

    $("#rm-apply").disabled = busy;
    $("#rm-retailor").disabled = busy;
    $("#rm-notes").disabled = busy;
    $("#rm-backend").disabled = busy;

    const stEl = $("#rm-status");
    if (busy) {
      stEl.hidden = false;
      stEl.className = "rm-status";
      stEl.textContent = r.edit_notes
        ? `⏳ Applying your edits via ${r.edit_backend === "codex" ? "Codex" : "Gemini 4 Neon (agy)"}… PDF will refresh automatically.`
        : "⏳ Re-tailoring resume… PDF will refresh automatically.";
    } else if (r.error) {
      stEl.hidden = false;
      stEl.className = "rm-status is-err";
      stEl.textContent = r.error;
    } else {
      stEl.hidden = true;
    }

    const warns = [
      ...(audit.leaks || []).map((x) => `Forbidden term: ${x}`),
      ...(audit.fake_metrics || []).map((x) => `Metric check: ${x}`),
      ...(audit.repeated || []).map((x) => `Repeated keyword (${x})`),
    ];
    const changes = d.changes_summary || [];
    const gaps = d.gaps_not_claimed || [];
    $("#rm-details").innerHTML = `
      ${meta.last_edit_notes ? `<div class="rm-last-note"><strong>Last edit note:</strong> ${esc(meta.last_edit_notes)}</div>` : ""}
      ${warns.length ? `<div class="resume-audit-warn"><strong>Audit check:</strong> ${esc(warns.join(" · "))}</div>` : ""}
      ${changes.length ? `<div><h4>What changed</h4><ul class="resume-list">${changes.map((c) => `<li>${esc(c)}</li>`).join("")}</ul></div>` : ""}
      ${gaps.length ? `<details class="resume-gaps"><summary>Gaps NOT claimed (${gaps.length})</summary><div style="margin-top:4px">${esc(gaps.join(" · "))}</div></details>` : ""}
    `;
  }

  function openResumeModal(j) {
    resumeModalJobId = j.id;
    resumeModalLastStamp = null;
    const rs = j.resume_settings || {};
    $("#rm-backend").value = rs.polish_enabled ? "agy" : "codex";
    $("#rm-notes").value = "";
    renderResumeModal(j);
    $("#resume-modal").hidden = false;
  }

  function closeResumeModal() {
    $("#resume-modal").hidden = true;
    resumeModalJobId = null;
  }

  $("#rm-close").onclick = closeResumeModal;
  $("#resume-modal").onclick = (e) => {
    if (e.target === $("#resume-modal")) closeResumeModal();
  };
  $("#rm-apply").onclick = async () => {
    if (!resumeModalJobId) return;
    const notes = $("#rm-notes").value.trim();
    const backend = $("#rm-backend").value;
    if (!notes) {
      errorToast("Write some edit notes first");
      $("#rm-notes").focus();
      return;
    }
    $("#rm-apply").disabled = true;
    try {
      await api(`/api/job/${resumeModalJobId}/resume/edit`, {
        method: "POST",
        body: JSON.stringify({ notes, backend }),
      });
    } catch (e) {
      $("#rm-apply").disabled = false;
      errorToast(`Couldn't apply edits: ${errMsg(e)}`);
      return;
    }
    $("#rm-notes").value = "";
    toast(`Queued edits via ${backend === "codex" ? "Codex" : "Gemini 4 Neon (agy)"}…`);
    openJob(resumeModalJobId, false);
  };
  $("#rm-retailor").onclick = async () => {
    if (!resumeModalJobId) return;
    $("#rm-retailor").disabled = true;
    try {
      await api(`/api/job/${resumeModalJobId}/resume`, { method: "POST", body: JSON.stringify({ force: true }) });
    } catch (e) {
      $("#rm-retailor").disabled = false;
      errorToast(`Couldn't re-tailor: ${errMsg(e)}`);
      return;
    }
    toast("Re-tailoring from scratch…");
    openJob(resumeModalJobId, false);
  };

  function closeDrawerOverlay() {
    if (state.tab !== "jobs" || !isWideSplit()) {
      clearDetailPane();
    }
  }
  $("#dclose").onclick = closeDrawerOverlay;
  $("#backdrop").onclick = closeDrawerOverlay;

  $("#dprev").onclick = () => stepJob(-1);
  $("#dnext").onclick = () => stepJob(1);

  function stepJob(delta) {
    if (!currentJobs.length) return;
    const base = focusedIndex >= 0 ? focusedIndex : openJobId ? currentJobs.findIndex((x) => x.id === openJobId) : -1;
    const next = Math.max(0, Math.min(currentJobs.length - 1, base + delta));
    setFocus(next);
    highlightFocusedRow();
    openJob(currentJobs[next].id);
  }

  // ---------------- Companies Table ----------------
  let cosReqSeq = 0;
  async function loadCos() {
    const seq = ++cosReqSeq;
    const p = new URLSearchParams({
      sort: state.csort,
      dir: state.cdir,
      limit: String(state.climit),
      offset: String(state.coffset),
    });
    if (state.cq) p.set("q", state.cq);
    if (state.cats) p.set("ats", state.cats);
    if (state.ctier) p.set("tier", state.ctier);
    if (state.cstatus) p.set("status", state.cstatus);
    if (state.cmatches) p.set("has_matches", "1");
    if (state.cfailing) p.set("failing", "1");

    let r;
    try {
      r = await api(`/api/companies?${p}`);
    } catch (e) {
      if (seq !== cosReqSeq) return;
      setLoadError("cos", e, () => loadCos());
      return;
    }
    if (seq !== cosReqSeq) return;
    setLoadError("cos", null);
    const total = Number(r.total) || 0;
    if (total > 0 && state.coffset >= total) {
      state.coffset = Math.max(0, Math.floor((total - 1) / state.climit) * state.climit);
      writeStateToURL(false);
      return loadCos();
    }
    $("#ccount").textContent = `${fmtN(r.total)} boards`;
    const items = r.items || [];
    const tbody = $("#cos");
    if (!items.length) {
      tbody.innerHTML = `<tr><td colspan="12"><div class="empty-state"><b>No boards match these filters</b></div></td></tr>`;
    } else {
      tbody.innerHTML = items
        .map((c) => {
          const tierCls = c.tier === "hot" ? "tag-hot" : c.tier === "warm" ? "tag-warm" : "tag-cold";
          const stCls = c.status === "active" ? "ok" : c.status === "gone" ? "muted" : "bad";
          return `<tr class="co-row" data-name="${esc(c.name || c.slug)}" style="cursor:pointer" title="View jobs from ${esc(c.name || c.slug)}">
            <td>
              <div style="font-weight:600">${esc(c.name || c.slug)}</div>
              <div class="sub"><code>${esc(c.slug)}</code>${c.last_error ? ` · <span class="bad" title="${esc(c.last_error)}">error</span>` : ""}</div>
            </td>
            <td><span class="tag">${esc(c.ats)}</span></td>
            <td><span class="tag ${tierCls}">${esc(c.tier)}</span></td>
            <td><span class="${stCls}">${esc(c.status)}</span></td>
            <td class="num">${c.job_count != null ? fmtN(c.job_count) : "—"}</td>
            <td class="num">${c.eng_count != null ? fmtN(c.eng_count) : "—"}</td>
            <td class="num">${c.match_count ? `<strong>${fmtN(c.match_count)}</strong>` : `<span class="muted">0</span>`}</td>
            <td class="num ${c.consecutive_failures ? "bad" : "muted"}">${esc(c.consecutive_failures || 0)}</td>
            <td class="num" title="${when(c.last_ok_at)}">${ago(c.last_ok_at)}</td>
            <td class="num" title="${when(c.next_poll_at)}">${ago(c.next_poll_at)}</td>
            <td class="sub co-via" title="${esc(c.discovered_via || "")}">${esc(c.discovered_via || "—")}</td>
            <td class="num sub" title="${when(c.discovered_at)}">${ago(c.discovered_at)}</td>
          </tr>`;
        })
        .join("");
      $$("#cos tr.co-row").forEach((tr) => {
        tr.onclick = () => {
          clearJobFilterState();
          state.tab = "jobs";
          state.view = "all";
          state.q = tr.dataset.name;
          resetJobFocus();
          syncControlsFromState();
          writeStateToURL(true);
          load();
        };
      });
    }
    renderPager($("#cpager"), r.total, state.climit, state.coffset, (nextOff, nextLim) => {
      state.coffset = nextOff;
      state.climit = nextLim;
      writeStateToURL(true);
      loadCos();
      $("#tab-companies").scrollTo({ top: 0, behavior: "smooth" });
    });
  }

  // ---------------- Reusable Pagination ----------------
  function renderPager(el, total, limit, offset, onChange) {
    const start = total ? offset + 1 : 0;
    const end = Math.min(offset + limit, total);
    const page = Math.floor(offset / limit) + 1;
    const pages = Math.max(1, Math.ceil(total / limit));
    const sizes = [...new Set([25, 50, 100, 250, limit])].sort((a, b) => a - b);
    el.innerHTML = `
      <div class="pager-left">
        <span><strong>${fmtN(start)}–${fmtN(end)}</strong> of <strong>${fmtN(total)}</strong></span>
        <select class="pager-size" aria-label="Rows per page">
          ${sizes.map((n) => `<option value="${n}" ${n === limit ? "selected" : ""}>${n}/pg</option>`).join("")}
        </select>
      </div>
      <div class="pager-right">
        <button type="button" class="btn btn-sm" data-pg="prev" ${offset <= 0 ? "disabled" : ""}>‹ Prev</button>
        <span class="pager-page">${fmtN(page)}/${fmtN(pages)}</span>
        <button type="button" class="btn btn-sm" data-pg="next" ${offset + limit >= total ? "disabled" : ""}>Next ›</button>
      </div>
    `;
    $(".pager-size", el).onchange = (e) => onChange(0, Number(e.target.value));
    $('[data-pg="prev"]', el).onclick = () => onChange(Math.max(0, offset - limit), limit);
    $('[data-pg="next"]', el).onclick = () => onChange(offset + limit, limit);
  }

  // ---------------- Client-Side Sortable Tables ----------------
  function makeLocalTable(tableId, tbodyId, defaultKey, defaultDir, renderRow, filterFn) {
    const st = { key: defaultKey, dir: defaultDir, rows: [] };
    const table = $(tableId);

    function render() {
      let data = filterFn ? st.rows.filter(filterFn) : [...st.rows];
      data.sort((a, b) => {
        const av = a[st.key];
        const bv = b[st.key];
        if (av == null && bv == null) return 0;
        if (av == null) return 1;
        if (bv == null) return -1;
        let cmp = 0;
        if (typeof av === "number" && typeof bv === "number") cmp = av - bv;
        else cmp = String(av).toLowerCase().localeCompare(String(bv).toLowerCase());
        return st.dir === "asc" ? cmp : -cmp;
      });
      updateSortHeaders(tableId, "lsort", st.key, st.dir);
      const colSpan = $$("thead th", table).length || 4;
      $(tbodyId).innerHTML = data.length
        ? data.map(renderRow).join("")
        : `<tr><td colspan="${colSpan}" class="empty-state">No entries</td></tr>`;
      return data.length;
    }

    $$("th.sortable", table).forEach((th) => {
      th.onclick = () => {
        const k = th.dataset.lsort;
        if (st.key === k) st.dir = st.dir === "asc" ? "desc" : "asc";
        else {
          st.key = k;
          st.dir = th.classList.contains("num") ? "desc" : "asc";
        }
        render();
      };
    });

    return {
      setData(rows) {
        st.rows = rows || [];
        return render();
      },
      render,
    };
  }

  // ---------------- Discovery Tab ----------------
  const aggsTbl = makeLocalTable(
    "#aggs-table",
    "#aggs",
    "last_jobs",
    "desc",
    (r) => `<tr>
      <td><strong>${esc(r.name)}</strong>${r.last_error && r.fails ? ` <span class="tag tag-closed" title="${esc(r.last_error)}">failing</span>` : ""}</td>
      <td class="num">${fmtN(r.last_jobs || 0)}</td>
      <td class="num">${fmtN(r.last_new || 0)}</td>
      <td class="num">${fmtN(r.last_found || 0)}</td>
      <td class="num sub" title="${when(r.at)}">${ago(r.at)}</td>
    </tr>`
  );

  const ghTbl = makeLocalTable(
    "#ghlists-table",
    "#ghlists",
    "added",
    "desc",
    (l) => `<tr>
      <td>${
        safeUrl(l.url)
          ? `<a href="${safeUrl(l.url)}" target="_blank" rel="noopener"><strong>${esc(l.repo || l.url)}</strong></a>`
          : `<strong>${esc(l.repo || l.url)}</strong>`
      }<div class="sub">${esc((l.url || "").split("/").slice(-1)[0])}</div></td>
      <td><span class="tag">${esc(l.kind || "—")}</span></td>
      <td class="num">${fmtN(l.boards || 0)}</td>
      <td class="num"><strong>${fmtN(l.added || 0)}</strong></td>
      <td class="num">${fmtN(l.sites || 0)}</td>
      <td class="num">${fmtN(l.names || 0)}</td>
      <td class="num ${l.error ? "bad" : "sub"}" title="${esc(l.error || when(l.at))}">${l.error ? esc(l.error.slice(0, 36)) : ago(l.at)}</td>
    </tr>`,
    (l) => {
      const q = ($("#ghq").value || "").trim().toLowerCase();
      return !q || `${l.repo || ""} ${l.url || ""} ${l.kind || ""}`.toLowerCase().includes(q);
    }
  );
  $("#ghq").addEventListener("input", () => ghTbl.render());

  const recentTbl = makeLocalTable(
    "#recent-table",
    "#recent",
    "discovered_at",
    "desc",
    (c) => `<tr>
      <td><strong>${esc(c.name || c.slug)}</strong> <span class="sub"><code>${esc(c.slug)}</code></span></td>
      <td><span class="tag">${esc(c.ats)}</span></td>
      <td><span class="tag">${esc(c.tier || "")}</span></td>
      <td class="sub">${esc(c.discovered_via || "—")}</td>
      <td class="num sub" title="${when(c.discovered_at)}">${ago(c.discovered_at)}</td>
      <td class="num">${c.job_count != null ? fmtN(c.job_count) : "…"}</td>
      <td class="num">${c.match_count ? `<strong>${fmtN(c.match_count)}</strong>` : `<span class="muted">0</span>`}</td>
    </tr>`
  );

  let discReqSeq = 0;
  async function loadDisc() {
    const seq = ++discReqSeq;
    let d;
    try {
      d = await api("/api/discovery");
    } catch (e) {
      if (seq === discReqSeq) setLoadError("discovery", e, () => loadDisc());
      return;
    }
    if (seq !== discReqSeq) return;
    setLoadError("discovery", null);
    const total14 = (d.per_day || []).reduce((a, x) => a + (x.n || 0), 0);
    $("#perday-sum").textContent = `${fmtN(total14)} boards in last 14 days`;
    const maxDay = Math.max(1, ...(d.per_day || []).map((x) => x.n));
    $("#perday").innerHTML = (d.per_day || [])
      .map((x) => {
        const pct = Math.max(2, (x.n / maxDay) * 100);
        const lbl = x.d === 0 ? "today" : x.d % 3 === 0 ? `-${esc(x.d)}d` : "";
        return `<div class="bar-col" title="${x.d === 0 ? "Today" : `${esc(x.d)}d ago`}: ${fmtN(x.n)} boards">
          <div class="bar-stack" style="height:${pct}%"><div class="bar-ok" style="height:100%"></div></div>
          <span class="bar-lbl">${lbl}</span>
        </div>`;
      })
      .join("");

    const mapSt = (arr) => Object.fromEntries((arr || []).map((r) => [r.status, r.n]));
    const c = mapSt(d.candidates);
    const n = mapSt(d.names);
    const s = mapSt(d.sites);
    const cc = d.commoncrawl || { done: 0, segments: 0, boards_found: 0 };
    $("#pipe").innerHTML = `<dl class="kv">
      <dt>Board candidates</dt><dd>${fmtN(c.pending || 0)} pending · <span class="ok">${fmtN(c.valid || 0)} valid</span> · ${fmtN(c.invalid || 0)} invalid</dd>
      <dt>Company names</dt><dd>${fmtN(n.pending || 0)} to probe · <span class="ok">${fmtN(n.found || 0)} found</span> · ${fmtN(n.notfound || 0)} none</dd>
      <dt>Websites</dt><dd>${fmtN(s.pending || 0)} to scan · <span class="ok">${fmtN(s.done || 0)} scanned</span> · ${fmtN(s.error || 0)} err</dd>
      <dt>Common Crawl</dt><dd>${esc(cc.done)}/${esc(cc.segments)} segments · <strong>${fmtN(cc.boards_found)}</strong> boards</dd>
    </dl>`;

    const vias = d.companies_by_via || [];
    const maxVia = Math.max(1, ...vias.map((r) => r.n));
    const totalVia = vias.reduce((a, r) => a + r.n, 0);
    $("#byvia-sum").textContent = `${fmtN(totalVia)} total`;
    $("#byvia").innerHTML = vias.length
      ? `<div class="dist-list">${vias
          .map(
            (r) => `<div class="dist-row">
              <span title="${esc(r.via || "unknown")}" style="overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(r.via || "unknown")}</span>
              <div class="dist-track"><div class="dist-fill" style="width:${(r.n / maxVia) * 100}%"></div></div>
              <span class="dist-num">${fmtN(r.n)}</span>
            </div>`
          )
          .join("")}</div>`
      : `<span class="muted">Nothing yet</span>`;

    aggsTbl.setData(d.aggregators || []);
    const g = d.github || { lists: [], search: {}, dynamic_lists: 0 };
    const gs = g.search || {};
    $("#ghsum").textContent = `code search ${Math.min((gs.qi || 0) + 1, gs.queries || 0)}/${gs.queries || "?"} · ${fmtN(gs.found || 0)} candidates · ${fmtN(g.dynamic_lists || 0)} auto-tracked`;
    ghTbl.setData(g.lists || []);
    recentTbl.setData((d.recent || []).map((r) => ({ ...r, name: r.name || r.slug })));
  }

  $("#addform").onsubmit = async (e) => {
    e.preventDefault();
    const url = $("#addurl").value.trim();
    if (!url) return;
    $("#addbtn").disabled = true;
    try {
      const r = await api("/api/boards", {
        method: "POST",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ url }),
      });
      $("#addres").classList.remove("bad");
      $("#addres").textContent = r.found && r.found.length ? `Queued: ${r.found.join(", ")}` : "No supported job board found in that URL";
      if (r.found && r.found.length) {
        $("#addurl").value = "";
        toast(`Queued ${r.found.length} board(s)`);
        loadDisc();
      }
    } catch (err) {
      $("#addres").classList.add("bad");
      $("#addres").textContent = `Couldn't add board: ${errMsg(err)}`;
      errorToast(`Couldn't add board: ${errMsg(err)}`);
    } finally {
      $("#addbtn").disabled = false;
    }
  };

  // ---------------- Health Tab ----------------
  const pstatsTbl = makeLocalTable(
    "#pstats-table",
    "#pstats",
    "new_jobs",
    "desc",
    (r) => `<tr>
      <td><span class="tag">${esc(r.ats)}</span></td>
      <td class="num">${fmtN(r.ok)}</td>
      <td class="num sub">${fmtN(r.nm)}</td>
      <td class="num ${r.errors ? "bad" : "muted"}">${fmtN(r.errors)}</td>
      <td class="num ${r.err_rate >= 25 ? "bad" : r.err_rate >= 10 ? "warnc" : "sub"}">${r.err_rate.toFixed(1)}%</td>
      <td class="num sub">${fmtN(r.gone)}</td>
      <td class="num"><strong>${fmtN(r.new_jobs)}</strong></td>
    </tr>`
  );

  const STATUS_RANK = { failing: 0, paused: 1, stale: 2, waiting: 3, ok: 4, disabled: 5 };
  const STATUS_CLS = { ok: "ok", failing: "bad", paused: "warnc", stale: "warnc", waiting: "muted", disabled: "muted" };
  const sourcesTbl = makeLocalTable(
    "#sources-table",
    "#sources",
    "status_rank",
    "asc",
    (r) => {
      const route =
        r.route === "proxy"
          ? `<span class="tag">proxy</span>`
          : `<span class="sub">direct</span>`;
      const status =
        r.status === "paused"
          ? `<span class="warnc">paused</span><div class="sub">${r.paused_until ? `until ${esc(when(r.paused_until))}` : esc(r.pause_reason || "")}</div>`
          : `<span class="${STATUS_CLS[r.status] || ""}">${esc(r.status)}</span>${r.fails ? `<div class="sub">${esc(r.fails)} fail(s)</div>` : ""}`;
      const nowSec = Date.now() / 1000;
      const fmtSpan = (secs) =>
        secs >= 3570 ? (secs / 3600).toFixed(1).replace(/\.0$/, "") + "h" : secs < 60 ? Math.round(secs) + "s" : Math.round(secs / 60) + " min";
      const cyc = r.cycle_seconds || 0;
      const cycSpan = cyc >= 5400 ? (cyc / 3600).toFixed(1).replace(/\.0$/, "") + "h" : fmtSpan(cyc);
      const always = r.always || [];
      const cycle = !r.queries
        ? ""
        : always.length
        ? `<div class="sub">${esc(always.join(" + "))} every run · ${esc(r.queries)} others (~${esc(cycSpan)})</div>`
        : `<div class="sub">${esc(r.queries)} terms, 1/run (~${esc(cycSpan)})</div>`;
      const nextCell =
        !r.enabled || !r.next_run
          ? "—"
          : r.status === "paused"
          ? `<span class="warnc">${r.next_run > nowSec ? esc(ago(r.next_run)) : "paused"}</span>`
          : r.next_run <= nowSec
          ? `<span class="sub">due</span>`
          : `<span title="${esc(when(r.next_run))}">${esc(ago(r.next_run))}</span>`;
      return `<tr>
        <td><strong>${esc(r.name)}</strong><div class="sub">every ${esc(fmtSpan(r.interval))}</div></td>
        <td>${status}</td>
        <td>${route}</td>
        <td class="num">${r.last_run ? esc(ago(r.last_run)) : `<span class="muted">never</span>`}<div class="sub">${r.last_ok && Math.abs((r.last_run || 0) - r.last_ok) > 2 ? `ok ${esc(ago(r.last_ok))}` : ""}</div></td>
        <td class="num">${nextCell}</td>
        <td>${r.query ? esc(r.query) : `<span class="muted">—</span>`}${cycle}</td>
        <td class="num">${r.last_jobs == null ? "—" : `${fmtN(r.last_jobs)} / ${fmtN(r.last_new)} / ${fmtN(r.last_boards)}`}</td>
        <td class="num ${r.throttled ? "warnc" : "muted"}">${r.throttled == null ? "—" : fmtN(r.throttled)}</td>
        <td class="sub ${r.last_error ? "bad" : "muted"}" title="${esc(r.last_error || "")}">${r.last_error ? esc(String(r.last_error).slice(0, 80)) : "—"}</td>
      </tr>`;
    }
  );

  const hostsTbl = makeLocalTable(
    "#hosts-table",
    "#hosts",
    "errors",
    "desc",
    (r) => `<tr>
      <td><code>${esc(r.host)}</code></td>
      <td class="num">${Number(r.interval || 0).toFixed(2)}s</td>
      <td class="${r.circuit === "open" ? "bad" : "ok"}">${esc(r.circuit)}${r.circuit === "open" ? ` (${when(r.open_until)})` : ""}</td>
      <td class="num">${fmtN(r.requests)}</td>
      <td class="num ${r.errors ? "bad" : "muted"}">${fmtN(r.errors)}</td>
      <td class="num ${r.throttled ? "warnc" : "muted"}">${fmtN(r.throttled)}</td>
    </tr>`,
    (r) => {
      const q = ($("#hostq").value || "").trim().toLowerCase();
      if ($("#hostopen").checked && r.circuit !== "open") return false;
      return !q || String(r.host || "").toLowerCase().includes(q);
    }
  );
  $("#hostq").addEventListener("input", () => hostsTbl.render());
  $("#hostopen").addEventListener("change", () => hostsTbl.render());

  const failingTbl = makeLocalTable(
    "#failing-table",
    "#failing",
    "consecutive_failures",
    "desc",
    (c) => `<tr>
      <td><span class="tag">${esc(c.ats)}</span> <code>${esc(c.slug)}</code></td>
      <td class="num bad"><strong>${esc(c.consecutive_failures)}×</strong></td>
      <td class="sub">${esc(c.last_error || "—")}</td>
      <td class="num sub" title="${when(c.next_poll_at)}">${ago(c.next_poll_at)}</td>
    </tr>`
  );

  const eventsTbl = makeLocalTable(
    "#events-table",
    "#events",
    "at",
    "desc",
    (e) => `<tr>
      <td class="num sub" style="white-space:nowrap">${when(e.at)}</td>
      <td><span class="${e.level === "error" ? "bad" : e.level === "warn" ? "warnc" : "muted"}">${esc(e.level)}</span></td>
      <td><span class="tag">${esc(e.kind)}</span></td>
      <td class="mono">${esc(e.message)}</td>
    </tr>`,
    (e) => {
      const lv = $("#evlevel").value;
      const q = ($("#evq").value || "").trim().toLowerCase();
      if (lv && e.level !== lv) return false;
      return !q || `${e.kind || ""} ${e.message || ""}`.toLowerCase().includes(q);
    }
  );
  let eventsTotal = 0;
  function updateEventsSum(shown) {
    $("#events-sum").textContent =
      shown === eventsTotal ? `${fmtN(shown)} shown` : `${fmtN(shown)} of ${fmtN(eventsTotal)} shown`;
  }
  $("#evq").addEventListener("input", () => updateEventsSum(eventsTbl.render()));
  $("#evlevel").addEventListener("change", () => updateEventsSum(eventsTbl.render()));

  let healthReqSeq = 0;
  async function loadHealth() {
    const seq = ++healthReqSeq;
    let h;
    try {
      h = await api("/api/health");
    } catch (e) {
      if (seq === healthReqSeq) setLoadError("health", e, () => loadHealth());
      return;
    }
    if (seq !== healthReqSeq) return;
    setLoadError("health", null);
    const srcs = (h.sources || []).map((r) => ({ ...r, status_rank: STATUS_RANK[r.status] ?? 9 }));
    sourcesTbl.setData(srcs);
    const bad = srcs.filter((r) => ["failing", "paused", "stale"].includes(r.status)).length;
    const on = srcs.filter((r) => r.enabled).length;
    $("#sources-sum").textContent = `${on} active · ${bad ? `${bad} need attention` : "all healthy"} · proxy for ${srcs.filter((r) => r.route === "proxy").map((r) => r.name).join(", ") || "none"}`;

    $("#hb").innerHTML = (h.heartbeats || [])
      .map(
        (b) => `<tr>
          <td><strong>${esc(b.name)}</strong></td>
          <td class="hb-status"><span class="dot ${b.status === "ok" || b.status === "running" ? "" : "bad"}" style="display:inline-block;margin-right:6px"></span><span class="${b.status === "ok" || b.status === "running" ? "ok" : "bad"}">${esc(b.status)}</span></td>
          <td class="num sub">${ago(b.at)}</td>
          <td class="sub">${esc(b.detail || "")}</td>
        </tr>`
      )
      .join("");

    const rs = h.resume || {};
    $("#resume-status-sub").textContent = rs.bank_ready
      ? `${fmtN(rs.done_count || 0)} generated · ${fmtN(rs.pending_count || 0)} queued`
      : "resume_bank.json not found in data/";
    $("#resume-settings").innerHTML = `
      <label class="chip-toggle"><input type="checkbox" id="rs-enabled" ${rs.enabled ? "checked" : ""}><span>Enable resume tailoring</span></label>
      <label class="chip-toggle"><input type="checkbox" id="rs-auto" ${rs.auto_enabled ? "checked" : ""} ${!rs.enabled ? "disabled" : ""}><span>Auto-tailor on Strong alerts</span></label>
      <label class="chip-toggle"><input type="checkbox" id="rs-discord" ${rs.attach_to_discord ? "checked" : ""} ${!rs.enabled ? "disabled" : ""}><span>Attach PDF on Discord Discord</span></label>
      <label class="chip-toggle"><input type="checkbox" id="rs-polish" ${rs.polish_enabled ? "checked" : ""} ${!rs.enabled ? "disabled" : ""}><span>Polish English via agy (${esc(rs.polish_model || "gemini-4-neon")})</span></label>
    `;
    [
      ["#rs-enabled", "enabled"],
      ["#rs-auto", "auto_enabled"],
      ["#rs-discord", "attach_to_discord"],
      ["#rs-polish", "polish_enabled"],
    ].forEach(([sel, key]) => {
      $(sel)?.addEventListener("change", async () => {
        try {
          await api("/api/resume/settings", { method: "POST", body: JSON.stringify({ [key]: $(sel).checked }) });
          toast("Resume tailoring settings saved");
          loadHealth();
        } catch (e) {
          errorToast(`Couldn't save setting: ${errMsg(e)}`);
        }
      });
    });

    const l = h.llm || {};
    $("#llm").innerHTML = `<dl class="kv">
      <dt>Backend</dt><dd><code>${esc([l.backend, l.model].filter(Boolean).join(" · ") || "—")}</code></dd>
      <dt>Reviewed 24h</dt><dd><strong>${fmtN(l.done_24h)}</strong></dd>
      <dt>Queue</dt><dd>${fmtN(l.pending)} (${fmtN(l.retrying)} retrying)</dd>
      <dt>Failed 24h</dt><dd class="${l.failed_24h ? "bad" : ""}">${fmtN(l.failed_24h)}</dd>
      <dt>Last error</dt><dd class="sub">${esc(l.last_error || "—")}</dd>
    </dl>`;

    const notifs = h.notifications || [];
    $("#notif").innerHTML = notifs.length
      ? `<dl class="kv">${notifs.map((r) => `<dt>${esc(r.kind)} · ${esc(r.status)}</dt><dd><strong>${fmtN(r.n)}</strong></dd>`).join("")}</dl>`
      : `<span class="muted">No notifications recorded</span>`;

    const px = h.proxy;
    if (!px || px.mode === "off") {
      $("#proxy").innerHTML = `<span class="muted">Off — direct connections (set PROXY_URL in .env)</span>`;
    } else {
      $("#proxy").innerHTML = `<dl class="kv">
          <dt>Mode</dt><dd>${esc(px.mode)}</dd>
          <dt>Requests</dt><dd><span class="ok">${fmtN(px.ok)} ok</span> · <span class="${px.errors ? "bad" : ""}">${fmtN(px.errors)} err</span></dd>
        </dl>`;
    }

    const hourly = h.hourly || [];
    const totalOk = hourly.reduce((a, x) => a + (x.ok || 0), 0);
    const totalErr = hourly.reduce((a, x) => a + (x.errors || 0), 0);
    $("#hourly-sum").textContent = `${fmtN(totalOk)} ok · ${fmtN(totalErr)} errors (24h)`;
    const maxH = Math.max(1, ...hourly.map((x) => (x.ok || 0) + (x.errors || 0)));
    $("#hourly").innerHTML = hourly
      .map((x, i) => {
        const tot = (x.ok || 0) + (x.errors || 0);
        const pct = Math.max(2, (tot / maxH) * 100);
        const errPct = tot ? ((x.errors || 0) / tot) * 100 : 0;
        const hrLabel = new Date(x.hour * 3600000).toLocaleTimeString([], { hour: "numeric" });
        return `<div class="bar-col" title="${hrLabel}: ${fmtN(x.ok)} ok, ${fmtN(x.errors)} errors, ${fmtN(x.new_jobs)} new jobs">
          <div class="bar-stack" style="height:${pct}%">
            ${errPct ? `<div class="bar-err" style="height:${errPct}%"></div>` : ""}
            <div class="bar-ok" style="height:${100 - errPct}%"></div>
          </div>
          <span class="bar-lbl">${i % 4 === 0 ? hrLabel : ""}</span>
        </div>`;
      })
      .join("");

    pstatsTbl.setData(
      (h.poll_stats || []).map((r) => {
        const tot = (r.ok || 0) + (r.nm || 0) + (r.errors || 0);
        return { ...r, err_rate: tot ? ((r.errors || 0) / tot) * 100 : 0 };
      })
    );
    hostsTbl.setData(h.hosts || []);
    const failCount = failingTbl.setData(h.failing_companies || []);
    $("#failing-sum").textContent = `${fmtN(failCount)} failing`;
    eventsTotal = (h.events || []).length;
    updateEventsSum(eventsTbl.setData(h.events || []));
  }

  // ---------------- Live Stream Tab ----------------
  const LIVE_KINDS = [
    ["poll", "Polls"], ["feed", "Feeds"], ["job", "Jobs"], ["detail", "Details"],
    ["review", "Reviews"], ["alert", "Alerts"], ["discover", "Discovery"], ["loop", "Loops"], ["log", "Warnings"],
  ];
  const LIVE_MAX = 3000;
  const live = {
    cursor: null, items: [], paused: false, timer: null, busy: false, lastOk: 0,
    kinds: new Set(LIVE_KINDS.map((k) => k[0])),
  };
  try {
    const saved = JSON.parse(localStorage.getItem("js_live_kinds") || "null");
    if (Array.isArray(saved) && saved.length) live.kinds = new Set(saved);
  } catch (e) {
    /* storage unavailable */
  }

  $("#live-kinds").innerHTML = LIVE_KINDS.map(
    ([k, label]) => `<label class="chip-toggle"><input type="checkbox" data-kind="${k}" ${live.kinds.has(k) ? "checked" : ""}><span>${esc(label)}</span></label>`
  ).join("");

  const hhmmss = (t) => new Date(t * 1000).toLocaleTimeString([], { hour12: false });

  function liveVisible(r) {
    if (!live.kinds.has(r.k)) return false;
    if ($("#lquiet").checked && r.res === "304") return false;
    if ($("#lproblems").checked && r.lv !== "warn" && r.lv !== "error") return false;
    const q = ($("#lq").value || "").trim().toLowerCase();
    if (q && !String(r.m || "").toLowerCase().includes(q)) return false;
    return true;
  }

  function liveRow(r) {
    const ms = r.ms != null ? `<span class="live-ms">${esc(r.ms)}ms</span>` : "";
    const job = r.job ? ` data-job="${esc(r.job)}"` : "";
    return `<div class="live-row lv-${esc(r.lv || "info")}${r.job ? " has-job" : ""}"${job}><span class="live-t">${esc(hhmmss(r.t))}</span><span class="live-k k-${esc(r.k)}">${esc(r.k)}</span><span class="live-m">${esc(r.m)}</span>${ms}</div>`;
  }

  function liveRenderAll() {
    const rows = live.items.filter(liveVisible);
    $("#live-log").innerHTML = rows.slice(-1500).map(liveRow).join("") || `<div class="live-empty">Nothing yet. Activity appears here as the crawler works.</div>`;
    liveScroll();
  }

  function liveScroll() {
    if ($("#lfollow").checked) {
      const el = $("#live-log");
      el.scrollTop = el.scrollHeight;
    }
  }

  function liveStats() {
    const now = Date.now() / 1000;
    const win = live.items.filter((r) => now - r.t <= 300);
    const c = (f) => win.filter(f).length;
    const stats = [
      ["Polls / 5m", c((r) => r.k === "poll")],
      ["Changed", c((r) => r.k === "poll" && r.res === "ok")],
      ["New jobs", win.filter((r) => r.k === "poll" || r.k === "feed").reduce((a, r) => a + (r.new || 0), 0)],
      ["Matches", c((r) => r.k === "job" && r.lv === "ok")],
      ["Reviews", c((r) => r.k === "review" && r.lv !== "warn" && r.lv !== "error")],
      ["Alerts", c((r) => r.k === "alert" && String(r.m).startsWith("sent"))],
      ["Errors", c((r) => r.lv === "error")],
    ];
    $("#live-stats").innerHTML = stats
      .map(([l, v]) => `<div class="live-stat-card"><span class="live-stat-lbl">${esc(l)}</span><span class="live-stat-val">${fmtN(v)}</span></div>`)
      .join("");
  }

  async function livePoll() {
    if (live.busy) return;
    live.busy = true;
    try {
      const qs = live.cursor ? `?ino=${live.cursor.ino}&pos=${live.cursor.pos}` : "";
      const res = await api(`/api/activity${qs}`);
      setLoadError("live", null);
      live.cursor = res.cursor;
      live.lastOk = Date.now();
      const fresh = res.items || [];
      if (fresh.length) {
        live.items.push(...fresh);
        let rerender = false;
        if (live.items.length > LIVE_MAX) {
          live.items = live.items.slice(-LIVE_MAX);
          rerender = true;
        }
        const log = $("#live-log");
        if (rerender || !log.querySelector(".live-row")) {
          liveRenderAll();
        } else {
          log.insertAdjacentHTML("beforeend", fresh.filter(liveVisible).map(liveRow).join(""));
          while (log.childElementCount > 1500) log.firstElementChild.remove();
          liveScroll();
        }
      } else if (!live.items.length) {
        liveRenderAll();
      }
      const last = live.items.length ? live.items[live.items.length - 1].t : 0;
      $("#live-sum").textContent = last
        ? `${fmtN(live.items.length)} buffered · last ${ago(last)}`
        : "no activity yet";
      $("#live-dot").classList.toggle("stale", !last || Date.now() / 1000 - last > 60);
      liveStats();
    } catch (e) {
      setLoadError("live", e, () => livePoll());
      $("#live-dot").classList.add("stale");
    } finally {
      live.busy = false;
    }
  }

  function liveSchedule() {
    clearTimeout(live.timer);
    if (state.tab !== "live" || live.paused) return;
    live.timer = setTimeout(async () => {
      if (!document.hidden) await livePoll();
      liveSchedule();
    }, 1500);
  }

  function loadLive() {
    livePoll().then(liveSchedule);
  }

  $("#live-kinds").addEventListener("change", (e) => {
    const k = e.target.dataset.kind;
    if (!k) return;
    if (e.target.checked) live.kinds.add(k);
    else live.kinds.delete(k);
    try {
      localStorage.setItem("js_live_kinds", JSON.stringify([...live.kinds]));
    } catch (err) {
      /* storage unavailable */
    }
    liveRenderAll();
  });
  ["#lquiet", "#lproblems"].forEach((s) => $(s).addEventListener("change", liveRenderAll));
  $("#lq").addEventListener("input", liveRenderAll);
  $("#lfollow").addEventListener("change", liveScroll);
  $("#lpause").onclick = () => {
    live.paused = !live.paused;
    $("#lpause").textContent = live.paused ? "Resume" : "Pause";
    $("#lpause").classList.toggle("btn-primary", live.paused);
    $("#live-dot").classList.toggle("paused", live.paused);
    if (!live.paused) loadLive();
    else clearTimeout(live.timer);
  };
  $("#lclear").onclick = () => {
    live.items = [];
    liveRenderAll();
    liveStats();
  };
  $("#live-log").addEventListener("click", (e) => {
    const row = e.target.closest(".live-row.has-job");
    if (row && !window.getSelection().toString()) openJob(Number(row.dataset.job), true);
  });
  $("#live-log").addEventListener("scroll", () => {
    const el = $("#live-log");
    const atBottom = el.scrollHeight - el.scrollTop - el.clientHeight < 40;
    if ($("#lfollow").checked !== atBottom) $("#lfollow").checked = atBottom;
  });

  // ---------------- Stats ----------------
  let statsDays = 30;
  let statsData = null;
  let statsReqSeq = 0;
  const VERDICT_ORDER = [
    ["strong", "Strong", "var(--strong)"],
    ["good", "Good", "var(--good)"],
    ["conditional", "Conditional", "var(--cond)"],
    ["stretch", "Stretch", "var(--stretch)"],
    ["reject", "Reject", "var(--reject)"],
  ];
  const SOURCE_NAMES = {
    linkedin: "LinkedIn", indeed: "Indeed", glassdoor: "Glassdoor", ziprecruiter: "ZipRecruiter", dice: "Dice",
    hiring_cafe: "Hiring Cafe", greenhouse: "Greenhouse", lever: "Lever", lever_eu: "Lever EU", ashby: "Ashby",
    workday: "Workday", smartrecruiters: "SmartRecruiters", smartrecruiters_search: "SmartRecruiters search",
    workable: "Workable", icims: "iCIMS", bamboohr: "BambooHR", recruitee: "Recruitee", breezy: "Breezy",
    personio: "Personio", rippling: "Rippling", himalayas: "Himalayas", jobicy: "Jobicy",
    weworkremotely: "We Work Remotely", remoteok: "RemoteOK", remotive: "Remotive",
  };
  const srcName = (s) => SOURCE_NAMES[s] || String(s || "—").replace(/_/g, " ");
  const pct = (a, b) => (b ? `${((100 * a) / b).toFixed(a / b < 0.1 ? 1 : 0)}%` : "—");
  const fmtDur = (s) => {
    if (s == null) return "—";
    if (s < 90) return `${Math.round(s)}s`;
    if (s < 5400) return `${Math.round(s / 60)}m`;
    if (s < 172800) return `${(s / 3600).toFixed(1).replace(/\.0$/, "")}h`;
    return `${(s / 86400).toFixed(1).replace(/\.0$/, "")}d`;
  };
  const dayLabel = (d) => new Date(`${d}T12:00:00`).toLocaleDateString([], { month: "short", day: "numeric" });
  const niceStep = (max, ticks = 4) => {
    const raw = Math.max(max, 1) / ticks;
    const mag = 10 ** Math.floor(Math.log10(raw));
    return [1, 2, 2.5, 5, 10].map((m) => m * mag).find((s) => s >= raw);
  };

  const tip = () => $("#stats-tip");
  function showTip(html, ev) {
    const t = tip();
    t.innerHTML = html;
    t.hidden = false;
    const pad = 14;
    const w = t.offsetWidth;
    const h = t.offsetHeight;
    let x = ev.clientX + pad;
    let y = ev.clientY + pad;
    if (x + w > window.innerWidth - 8) x = ev.clientX - w - pad;
    if (y + h > window.innerHeight - 8) y = ev.clientY - h - pad;
    t.style.left = `${x}px`;
    t.style.top = `${y}px`;
  }
  const hideTip = () => {
    if (tip()) tip().hidden = true;
  };
  const tipRow = (label, value, color) =>
    `<div class="row"><span>${color ? `<i class="swatch" style="background:${color}"></i>` : ""}${esc(label)}</span><span>${esc(value)}</span></div>`;

  // rounded data-end, square at the baseline
  function barPath(x, y, w, h, r = 4) {
    r = Math.min(r, h, w / 2);
    const b = y + h;
    return `M${x},${b}V${y + r}Q${x},${y} ${x + r},${y}H${x + w - r}Q${x + w},${y} ${x + w},${y + r}V${b}Z`;
  }

  function yAxis(max, ticks, m, W, H) {
    const step = niceStep(max, ticks);
    const top = Math.ceil(max / step) * step || step;
    const y = (v) => m.t + (H - m.t - m.b) * (1 - v / top);
    let g = `<g class="grid">`;
    for (let v = step; v <= top + 1e-9; v += step) g += `<line x1="${m.l}" x2="${W - m.r}" y1="${y(v)}" y2="${y(v)}"/>`;
    g += `</g><g class="axis">`;
    for (let v = 0; v <= top + 1e-9; v += step) g += `<text x="${m.l - 8}" y="${y(v) + 4}" text-anchor="end">${fmtCompact(v)}</text>`;
    g += `</g><line class="baseline" x1="${m.l}" x2="${W - m.r}" y1="${y(0)}" y2="${y(0)}"/>`;
    return { y, top, svg: g };
  }

  function xLabels(days, xAt, H, m, maxLabels) {
    const every = Math.max(1, Math.ceil(days.length / maxLabels));
    return `<g class="axis">${days
      .map((d, i) => (i % every === 0 || i === days.length - 1 ? `<text x="${xAt(i)}" y="${H - m.b + 16}" text-anchor="middle">${esc(dayLabel(d))}</text>` : ""))
      .join("")}</g>`;
  }

  function renderFoundChart(el, daily, since) {
    const W = Math.max(el.clientWidth, 280);
    const H = 230;
    const m = { t: 30, r: 8, b: 26, l: 48 };
    if (!daily.length) return (el.innerHTML = `<p class="sub">No data in this range.</p>`);
    // the first two days of tracking are the initial backfill of every board: clip them so the rest stay readable
    const backfillEnd = since ? new Date((since + 2 * 86400) * 1000).toLocaleDateString("en-CA") : "";
    const isBackfill = (d) => d.d < backfillEnd;
    const normal = daily.filter((d) => !isBackfill(d)).map((d) => d.found);
    const normMax = Math.max(1, ...(normal.length ? normal : daily.map((d) => d.found)));
    const cap = normMax * 1.25;
    const clipped = daily.some((d) => d.found > cap);
    const ax = yAxis(clipped ? cap : normMax, 4, m, W, H);
    const plotW = W - m.l - m.r;
    const slot = plotW / daily.length;
    const bw = Math.max(2, slot - 2);
    const xAt = (i) => m.l + slot * i + slot / 2;
    let bars = "";
    let lastClipped = -2;
    let stagger = 0;
    daily.forEach((d, i) => {
      const v = Math.min(d.found, ax.top);
      const y = ax.y(v);
      const x = m.l + slot * i + (slot - bw) / 2;
      const h = ax.y(0) - y;
      if (h > 0) bars += `<path d="${barPath(x, y, bw, h)}" style="fill:var(--s1)"/>`;
      if (d.found > ax.top) {
        bars += `<path d="M${x - 1},${y + 9}l${bw + 2},-5v4l${-bw - 2},5z" style="fill:var(--surface)"/>`;
        stagger = lastClipped === i - 1 ? (stagger + 1) % 2 : 0; // neighbouring cut bars: alternate label rows
        lastClipped = i;
        const short = d.found >= 1e6 ? fmtCompact(d.found) : `${Math.round(d.found / 1000)}K`;
        bars += `<text class="lbl" x="${x + bw / 2}" y="${y - 5 - stagger * 13}" text-anchor="middle">${short}</text>`;
      }
      bars += `<rect class="hit" data-i="${i}" x="${m.l + slot * i}" y="${m.t}" width="${slot}" height="${H - m.t - m.b}"/>`;
    });
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Jobs found per day">${ax.svg}${bars}${xLabels(
      daily.map((d) => d.d), xAt, H, m, Math.floor(plotW / 64))}</svg>${
      clipped ? `<div class="viz-note">Bars cut with a slash are the initial crawl of every board; their totals are printed above them.</div>` : ""}`;
    $$(".hit", el).forEach((r) => {
      const d = daily[Number(r.dataset.i)];
      r.addEventListener("mousemove", (ev) =>
        showTip(`<b>${esc(dayLabel(d.d))}${isBackfill(d) ? " · initial crawl" : ""}</b>${tipRow("Jobs found", fmtN(d.found), "var(--s1)")}${tipRow("Prefilter matches", fmtN(d.matched))}`, ev));
      r.addEventListener("mouseleave", hideTip);
    });
  }

  function renderFlowChart(el, daily) {
    const series = [
      { k: "matched", label: "Prefilter matches", color: "var(--s1)" },
      { k: "reviewed", label: "AI reviews", color: "var(--s2)" },
      { k: "alerted", label: "Discord alerts", color: "var(--s3)" },
    ];
    const W = Math.max(el.clientWidth, 280);
    const H = 230;
    const m = { t: 12, r: 96, b: 26, l: 48 };
    if (!daily.length) return (el.innerHTML = `<p class="sub">No data in this range.</p>`);
    const max = Math.max(1, ...daily.flatMap((d) => series.map((s) => d[s.k] || 0)));
    const ax = yAxis(max, 4, m, W, H);
    const plotW = W - m.l - m.r;
    const n = daily.length;
    const xAt = (i) => (n === 1 ? m.l + plotW / 2 : m.l + (plotW * i) / (n - 1));
    let lines = "";
    const ends = [];
    series.forEach((s) => {
      const pts = daily.map((d, i) => `${xAt(i).toFixed(1)},${ax.y(d[s.k] || 0).toFixed(1)}`);
      lines += `<polyline points="${pts.join(" ")}" fill="none" style="stroke:${s.color}" stroke-width="2" stroke-linejoin="round" stroke-linecap="round"/>`;
      ends.push({ s, y: ax.y(daily[n - 1][s.k] || 0) });
    });
    // direct end labels, nudged apart so they never overlap
    // bottom-up so a pile-up near zero climbs into the plot instead of over the x-axis labels
    ends.sort((a, b) => b.y - a.y);
    for (let i = 1; i < ends.length; i++) if (ends[i - 1].y - ends[i].y < 14) ends[i].y = ends[i - 1].y - 14;
    const endLbls = ends.map((e) => `<text class="endlbl" x="${xAt(n - 1) + 8}" y="${e.y + 4}">${esc(e.s.label.replace("Prefilter ", "").replace("Discord ", ""))}</text>`).join("");
    el.innerHTML = `<div class="legend">${series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.label)}</span>`).join("")}</div>
      <svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Matches, AI reviews and alerts per day">${ax.svg}${lines}${endLbls}
      ${xLabels(daily.map((d) => d.d), xAt, H, m, Math.floor(plotW / 64))}
      <line class="xhair" y1="${m.t}" y2="${H - m.b}" visibility="hidden"/>
      <g class="dots"></g>
      <rect class="hit" x="${m.l - 6}" y="${m.t}" width="${plotW + 12}" height="${H - m.t - m.b}"/></svg>`;
    const svg = $("svg", el);
    const xh = $(".xhair", svg);
    const dots = $(".dots", svg);
    const hit = $(".hit", svg);
    hit.addEventListener("mousemove", (ev) => {
      const box = svg.getBoundingClientRect();
      const px = ((ev.clientX - box.left) / box.width) * W;
      const i = n === 1 ? 0 : Math.max(0, Math.min(n - 1, Math.round(((px - m.l) / plotW) * (n - 1))));
      const d = daily[i];
      xh.setAttribute("x1", xAt(i));
      xh.setAttribute("x2", xAt(i));
      xh.setAttribute("visibility", "visible");
      dots.innerHTML = series
        .map((s) => `<circle cx="${xAt(i)}" cy="${ax.y(d[s.k] || 0)}" r="4.5" style="fill:${s.color};stroke:var(--surface)" stroke-width="2"/>`)
        .join("");
      showTip(`<b>${esc(dayLabel(d.d))}</b>${series.map((s) => tipRow(s.label, fmtN(d[s.k] || 0), s.color)).join("")}`, ev);
    });
    hit.addEventListener("mouseleave", () => {
      xh.setAttribute("visibility", "hidden");
      dots.innerHTML = "";
      hideTip();
    });
  }

  function renderScoreChart(el, scores) {
    const W = Math.max(el.clientWidth, 280);
    const H = 200;
    const m = { t: 12, r: 8, b: 26, l: 48 };
    const bins = Array.from({ length: 10 }, (_, i) => ({ b: i * 10, n: (scores.find((s) => s.b === i * 10) || {}).n || 0 }));
    const total = bins.reduce((a, b) => a + b.n, 0);
    if (!total) return (el.innerHTML = `<p class="sub">No reviews in this range.</p>`);
    const ax = yAxis(Math.max(...bins.map((b) => b.n)), 4, m, W, H);
    const plotW = W - m.l - m.r;
    const slot = plotW / 10;
    const bw = slot - 2;
    let svg = "";
    bins.forEach((b, i) => {
      const y = ax.y(b.n);
      const h = ax.y(0) - y;
      const x = m.l + slot * i + 1;
      if (h > 0) svg += `<path d="${barPath(x, y, bw, h)}" style="fill:var(--accent)"/>`;
      svg += `<text class="lbl" x="${x + bw / 2}" y="${H - m.b + 16}" text-anchor="middle">${b.b}</text>`;
      svg += `<rect class="hit" data-i="${i}" x="${m.l + slot * i}" y="${m.t}" width="${slot}" height="${H - m.t - m.b}"/>`;
    });
    el.innerHTML = `<svg viewBox="0 0 ${W} ${H}" height="${H}" role="img" aria-label="Fit score distribution">${ax.svg}${svg}</svg>`;
    $$(".hit", el).forEach((r) => {
      const b = bins[Number(r.dataset.i)];
      r.addEventListener("mousemove", (ev) =>
        showTip(`<b>Score ${b.b}–${b.b === 90 ? 100 : b.b + 9}</b>${tipRow("Reviews", fmtN(b.n))}${tipRow("Share", pct(b.n, total))}`, ev));
      r.addEventListener("mouseleave", hideTip);
    });
  }

  function hbars(items, max) {
    return `<div class="hbars">${items
      .map(
        (it) => `<span class="hb-lbl">${it.color ? `<i class="swatch" style="background:${it.color}"></i>` : ""}${esc(it.label)}</span>
        <div class="bar-track"><div class="bar-fill" style="width:${max ? Math.max(0.4, (100 * it.n) / max) : 0}%;background:${it.color || "var(--accent)"}"></div></div>
        <span class="hb-val">${fmtN(it.n)}${it.note ? `<small>${esc(it.note)}</small>` : ""}</span>`
      )
      .join("")}</div>`;
  }

  function renderStats(s) {
    const t = s.totals || {};
    const rangeTxt = s.days ? `last ${s.days} days` : "all time";
    $$("#stats-range button").forEach((b) => {
      const on = Number(b.dataset.days) === s.days;
      b.classList.toggle("on", on);
      b.setAttribute("aria-checked", on ? "true" : "false");
    });
    $("#stats-sub").textContent = `Tracking since ${s.tracking_since ? when(s.tracking_since) : "—"} · showing ${rangeTxt} · updated ${ago(s.generated_at)}`;

    const tiles = [
      ["Jobs tracked", fmtN(t.all_jobs), `${fmtN(t.open_now)} still open · all time`],
      ["Boards watched", fmtN(t.boards), `across ${fmtN((s.boards || []).length)} ATS platforms`],
      ["Target-role titles", fmtN(t.role), `${fmtN(t.matched)} passed prefilter · ${rangeTxt}`],
      ["AI reviews", fmtN(t.reviews), `${fmtN(t.good)} good or strong · ${rangeTxt}`],
      ["Discord alerts", fmtN(t.alerts_sent), `${fmtN((t.alerts_by_verdict || {}).strong)} strong · ${fmtN((t.alerts_by_verdict || {}).good)} good · ${rangeTxt}`],
      ["Applied", fmtN(t.applied), `${fmtN(t.applied_all)} all time`],
      ["First seen → alert", fmtDur(s.latency?.seen_to_alert_s), `median over ${fmtN(s.latency?.n)} Discord alerts`],
      ["Posted → alert", fmtDur(s.latency?.posted_to_alert_s), "median, from the posting's own timestamp"],
    ];
    $("#stats-tiles").innerHTML = tiles
      .map(([l, v, sub]) => `<div class="stat-tile"><span class="stat-lbl">${esc(l)}</span><span class="stat-val">${esc(v)}</span><span class="stat-sub" title="${esc(sub)}">${esc(sub)}</span></div>`)
      .join("");

    const stages = [
      ["Jobs found", "every posting first seen", t.found],
      ["Target-role title", "Matches [match].title_include", t.role],
      ["Passed prefilter", "remote, fresh, not a repost", t.matched],
      ["AI reviewed", "scored against your profile", t.reviewed],
      ["Good or strong", "worth applying", t.good],
      ["Alerted on Discord", "hold notices not counted", t.alerted],
      ["Applied", "", t.applied],
    ];
    $("#stats-funnel").innerHTML = `<div class="funnel">${stages
      .map(([l, sub, n], i) => {
        const prev = i ? stages[i - 1][2] : n;
        const share = prev ? (100 * n) / prev : 0;
        return `<span class="funnel-lbl">${esc(l)}${sub ? `<small>${esc(sub)}</small>` : ""}</span>
          <span class="funnel-n">${fmtN(n)}</span>
          <div class="bar-track" title="${esc(pct(n, prev))} of the stage above"><div class="bar-fill" style="width:${i ? Math.max(0.5, share) : 100}%"></div></div>
          <span class="funnel-pct">${i ? esc(pct(n, prev)) : ""}</span>`;
      })
      .join("")}</div>`;

    renderFoundChart($("#stats-found"), s.daily || [], s.tracking_since);
    renderFlowChart($("#stats-flow"), s.daily || []);

    const vmap = Object.fromEntries((s.verdicts || []).map((v) => [v.v, v]));
    const vtotal = (s.verdicts || []).reduce((a, v) => a + v.n, 0);
    $("#stats-verdict-sub").textContent = `${fmtN(vtotal)} reviews · ${rangeTxt}`;
    const vitems = VERDICT_ORDER.map(([k, label, color]) => {
      const v = vmap[k] || { n: 0 };
      return { label, color, n: v.n, note: `${pct(v.n, vtotal)}${v.avg_score != null ? ` · avg ${Math.round(v.avg_score)}` : ""}` };
    });
    $("#stats-verdicts").innerHTML = vtotal ? hbars(vitems, Math.max(...vitems.map((v) => v.n))) : `<p class="sub">No reviews in this range.</p>`;
    renderScoreChart($("#stats-scores"), s.scores || []);

    $("#stats-sources tbody").innerHTML = (s.sources || [])
      .map(
        (r) => `<tr><td><strong>${esc(srcName(r.source))}</strong></td><td class="num">${fmtN(r.found)}</td><td class="num">${fmtN(r.role)}</td>
          <td class="num">${fmtN(r.matched)}</td><td class="num">${fmtN(r.reviewed)}</td><td class="num">${fmtN(r.good)}</td>
          <td class="num">${r.reviewed >= 10 ? pct(r.good, r.reviewed) : "—"}</td><td class="num">${fmtN(r.alerted)}</td><td class="num">${fmtN(r.applied)}</td></tr>`
      )
      .join("") || `<tr><td colspan="9" class="sub">No jobs in this range.</td></tr>`;

    $("#stats-companies tbody").innerHTML = (s.top_companies || [])
      .map((r) => `<tr><td>${esc(r.name)}</td><td class="num">${fmtN(r.good)}</td><td class="num">${fmtN(r.strong)}</td><td class="num">${fmtN(r.best)}</td><td class="num">${fmtN(r.applied)}</td></tr>`)
      .join("") || `<tr><td colspan="5" class="sub">No good or strong verdicts in this range.</td></tr>`;

    $("#stats-models tbody").innerHTML = (s.models || [])
      .map(
        (r) => `<tr><td><code>${esc(r.model)}</code></td><td>${esc(r.backend)}</td><td class="num">${fmtN(r.n)}</td><td class="num">${fmtN(r.good)}</td>
          <td class="num">${r.secs != null ? `${r.secs.toFixed(1)}s` : "—"}</td><td class="num">${r.cost != null ? `$${r.cost.toFixed(2)}` : "—"}</td></tr>`
      )
      .join("") || `<tr><td colspan="6" class="sub">No reviews in this range.</td></tr>`;

    const boards = s.boards || [];
    const topB = boards.slice(0, 10).map((b) => ({ label: srcName(b.ats), n: b.n }));
    const rest = boards.slice(10).reduce((a, b) => a + b.n, 0);
    if (rest) topB.push({ label: `Other (${boards.length - 10})`, n: rest });
    $("#stats-boards-sub").textContent = `${fmtN(t.boards)} boards`;
    $("#stats-boards").innerHTML = hbars(topB, Math.max(1, ...topB.map((b) => b.n)));
  }

  async function loadStats(opts = {}) {
    const seq = ++statsReqSeq;
    if (!statsData && !opts.quiet) $("#stats-sub").textContent = "Crunching numbers… (first load scans every job, a few seconds)";
    let s;
    try {
      s = await api(`/api/stats?days=${statsDays}`);
    } catch (e) {
      if (seq === statsReqSeq) setLoadError("stats", e, () => loadStats());
      return;
    }
    if (seq !== statsReqSeq) return;
    setLoadError("stats", null);
    // the 30s poll gets the server's cached copy: skip re-rendering (and dropping a hover) when nothing changed
    if (opts.quiet && statsData && statsData.generated_at === s.generated_at && statsData.days === s.days) return;
    statsData = s;
    renderStats(s);
  }

  $$("#stats-range button").forEach((b) =>
    b.addEventListener("click", () => {
      statsDays = Number(b.dataset.days);
      loadStats();
    })
  );
  let statsResizeT = null;
  window.addEventListener("resize", () => {
    clearTimeout(statsResizeT);
    statsResizeT = setTimeout(() => {
      if (state.tab === "stats" && statsData) renderStats(statsData);
    }, 150);
  });
  $("#tracking-strip").addEventListener("click", () => switchTab("stats"));

  // ---------------- Event Wiring ----------------
  function switchTab(nextTab) {
    state.tab = nextTab;
    toggleSidebar(false);
    if (nextTab !== "jobs") {
      $("#drawer").classList.remove("open", "overlay-open");
      $("#backdrop").hidden = true;
    }
    syncControlsFromState();
    writeStateToURL(true);
    load();
  }

  function switchToJobView(v) {
    state.tab = "jobs";
    state.view = v;
    state.offset = 0;
    openJobId = null;
    resetJobFocus();
    $("#drawer").classList.remove("open", "overlay-open");
    $("#backdrop").hidden = true;
    toggleSidebar(false);
    syncControlsFromState();
    writeStateToURL(true);
    load();
  }

  function clearJobFilterState() {
    state.q = "";
    state.verdict = "";
    state.level = "";
    state.source = "";
    state.days = "";
    state.min_salary = "";
    state.applicants = "";
    state.work_context = "";
    state.has_salary = false;
    state.aws = false;
    state.remote = false;
    state.direct_only = false;
    state.include_hourly_contract = false;
    state.include_closed = false;
    state.offset = 0;
  }

  function resetJobFilters() {
    clearJobFilterState();
    syncControlsFromState();
    writeStateToURL(true);
    loadJobs({ resetFocus: true });
  }

  $$("#nav button").forEach((b) => {
    b.onclick = () => switchTab(b.dataset.tab);
  });
  $$("#views button").forEach((b) => {
    b.onclick = () => switchToJobView(b.dataset.v);
  });
  $("#health-pill").onclick = () => switchTab("health");
  const doRefresh = () => {
    load();
    toast("Refreshed");
  };
  $("#refresh-btn").onclick = doRefresh;
  $("#mobile-refresh").onclick = doRefresh;

  // Sort select & direction toggle
  $("#jsort").addEventListener("change", () => {
    state.sort = $("#jsort").value;
    state.dir = JOB_DEFAULT_DIRS[state.sort] || "desc";
    state.offset = 0;
    syncControlsFromState();
    writeStateToURL(true);
    loadJobs({ resetFocus: true });
  });
  $("#jsort-dir").onclick = () => {
    state.dir = state.dir === "asc" ? "desc" : "asc";
    state.offset = 0;
    syncControlsFromState();
    writeStateToURL(true);
    loadJobs({ resetFocus: true });
  };

  // Advanced filters panel toggle
  function toggleFiltersPanel(show) {
    const panel = $("#jfilters-panel");
    const next = show == null ? panel.hidden : show;
    panel.hidden = !next;
    $("#jfilters-btn").setAttribute("aria-expanded", String(next));
    renderFilterIndicators();
  }
  $("#jfilters-btn").onclick = () => toggleFiltersPanel();

  // Quick pills
  $$("#quick-pills .qpill").forEach((b) => {
    b.onclick = () => {
      const k = b.dataset.quick;
      if (k === "days1") state.days = state.days === "1" ? "" : "1";
      else if (k === "sal125") state.min_salary = state.min_salary === "125000" ? "" : "125000";
      else if (k === "aws") state.aws = !state.aws;
      else if (k === "lt25") state.applicants = state.applicants === "lt25" ? "" : "lt25";
      else if (k === "hassal") state.has_salary = !state.has_salary;
      state.offset = 0;
      syncControlsFromState();
      writeStateToURL(true);
      loadJobs({ resetFocus: true });
    };
  });

  // Sortable headers: Companies
  $$("#cos-table th.sortable").forEach((th) => {
    th.onclick = () => {
      const k = th.dataset.csort;
      if (state.csort === k) state.cdir = state.cdir === "asc" ? "desc" : "asc";
      else {
        state.csort = k;
        state.cdir = CO_DEFAULT_DIRS[k] || "desc";
      }
      state.coffset = 0;
      updateSortHeaders("#cos-table", "csort", state.csort, state.cdir);
      writeStateToURL(true);
      loadCos();
    };
  });

  // Debounced search inputs
  let jqTimer = null;
  $("#jq").addEventListener("input", () => {
    clearTimeout(jqTimer);
    jqTimer = setTimeout(() => {
      state.q = $("#jq").value.trim();
      state.offset = 0;
      renderFilterIndicators();
      writeStateToURL(false);
      loadJobs({ resetFocus: true });
    }, 180);
  });

  [
    ["#jverdict", "verdict"],
    ["#jlevel", "level"],
    ["#jsource", "source"],
    ["#jdays", "days"],
    ["#jminsal", "min_salary"],
    ["#japps", "applicants"],
    ["#jworkctx", "work_context"],
  ].forEach(([sel, key]) => {
    $(sel).addEventListener("change", () => {
      state[key] = $(sel).value;
      state.offset = 0;
      renderFilterIndicators();
      writeStateToURL(true);
      loadJobs({ resetFocus: true });
    });
  });

  [
    ["#jhassal", "has_salary"],
    ["#jaws", "aws"],
    ["#jremote", "remote"],
    ["#jdirect", "direct_only"],
    ["#jhourly", "include_hourly_contract"],
    ["#jclosed", "include_closed"],
  ].forEach(([sel, key]) => {
    $(sel).addEventListener("change", () => {
      state[key] = $(sel).checked;
      state.offset = 0;
      renderFilterIndicators();
      writeStateToURL(true);
      loadJobs({ resetFocus: true });
    });
  });

  $("#jsummaries").addEventListener("change", () => {
    $("#jobs").classList.toggle("hide-blurbs", !$("#jsummaries").checked);
    localStorage.setItem("js_blurbs", $("#jsummaries").checked ? "1" : "0");
  });
  if (localStorage.getItem("js_blurbs") === "0") {
    $("#jsummaries").checked = false;
    $("#jobs").classList.add("hide-blurbs");
  }

  $("#jreset").onclick = resetJobFilters;

  // Company filters
  let cqTimer = null;
  $("#cq").addEventListener("input", () => {
    clearTimeout(cqTimer);
    cqTimer = setTimeout(() => {
      state.cq = $("#cq").value.trim();
      state.coffset = 0;
      renderFilterIndicators();
      writeStateToURL(false);
      loadCos();
    }, 180);
  });
  [
    ["#cats", "cats"],
    ["#ctier", "ctier"],
    ["#cstatus", "cstatus"],
  ].forEach(([sel, key]) => {
    $(sel).addEventListener("change", () => {
      state[key] = $(sel).value;
      state.coffset = 0;
      renderFilterIndicators();
      writeStateToURL(true);
      loadCos();
    });
  });
  [
    ["#cmatches", "cmatches"],
    ["#cfailing", "cfailing"],
  ].forEach(([sel, key]) => {
    $(sel).addEventListener("change", () => {
      state[key] = $(sel).checked;
      state.coffset = 0;
      renderFilterIndicators();
      writeStateToURL(true);
      loadCos();
    });
  });
  $("#creset").onclick = () => {
    state.cq = "";
    state.cats = "";
    state.ctier = "";
    state.cstatus = "";
    state.cmatches = false;
    state.cfailing = false;
    state.coffset = 0;
    syncControlsFromState();
    writeStateToURL(true);
    loadCos();
  };

  // ---------------- Keyboard Navigation ----------------
  function highlightFocusedRow() {
    $$("#jobs .job-card").forEach((card, i) => {
      const on = i === focusedIndex;
      card.classList.toggle("focused", on);
      if (on) card.scrollIntoView({ block: "nearest" });
    });
  }

  let helpReturnFocus = null;
  function toggleHelp(show) {
    const willShow = show == null ? $("#help-modal").hidden : show;
    if (willShow && $("#help-modal").hidden) {
      helpReturnFocus = document.activeElement;
      $("#help-modal").hidden = false;
      const box = $("#help-modal").querySelector("[role=dialog]") || $("#help-modal");
      if (!box.hasAttribute("tabindex")) box.setAttribute("tabindex", "-1");
      box.focus({ preventScroll: true });
    } else if (!willShow && !$("#help-modal").hidden) {
      $("#help-modal").hidden = true;
      if (helpReturnFocus && document.contains(helpReturnFocus)) helpReturnFocus.focus({ preventScroll: true });
      helpReturnFocus = null;
    }
  }
  $("#help-btn").onclick = () => toggleHelp(true);
  $("#help-close").onclick = () => toggleHelp(false);
  $("#help-modal").onclick = (e) => {
    if (e.target === $("#help-modal")) toggleHelp(false);
  };

  function shortcutTarget() {
    if (openJobId && openJobData && openJobData.id === openJobId) return openJobData;
    return focusedIndex >= 0 ? currentJobs[focusedIndex] || null : null;
  }

  document.addEventListener("keydown", (e) => {
    const active = document.activeElement;
    const tag = (active && active.tagName) || "";
    const textInput = tag === "INPUT" && !["checkbox", "radio", "button", "submit", "reset"].includes((active.type || "").toLowerCase());
    const typing = textInput || ["TEXTAREA", "SELECT"].includes(tag) || (active && active.isContentEditable);

    if (e.key === "Escape") {
      if (!$("#resume-modal").hidden) return closeResumeModal();
      if (!$("#help-modal").hidden) return toggleHelp(false);
      if ($("#sidebar").classList.contains("open")) return toggleSidebar(false);
      if (typing) {
        active.blur();
        return;
      }
      closeDrawerOverlay();
      return;
    }
    if (typing || e.metaKey || e.ctrlKey || e.altKey || !$("#resume-modal").hidden) return;
    if (!$("#help-modal").hidden) {
      if (e.key === "?") {
        e.preventDefault();
        toggleHelp(false);
      }
      return;
    }
    if (e.key === "Enter" && active && active.closest && active.closest("button, a[href], summary")) return;

    if (e.key === "?") {
      e.preventDefault();
      toggleHelp();
      return;
    }
    if (e.key === "/") {
      e.preventDefault();
      const input = { jobs: "#jq", companies: "#cq", discovery: "#ghq", health: "#evq", live: "#lq" }[state.tab];
      const el = input && $(input);
      el?.focus();
      el?.select();
      return;
    }
    if (e.key === "f" && state.tab === "jobs") {
      e.preventDefault();
      toggleFiltersPanel();
      return;
    }
    if (e.key === "r") {
      e.preventDefault();
      doRefresh();
      return;
    }

    if (e.key === "O" || ["s", "a", "x"].includes(e.key)) {
      if (state.tab !== "jobs" && !openJobId) return;
      const target = shortcutTarget();
      if (!target) return;
      e.preventDefault();
      if (e.key === "O") {
        const href = safeUrl(target.url);
        if (href) window.open(String(target.url).trim(), "_blank", "noopener");
        return;
      }
      const map = { s: "saved", a: "applied", x: "hidden" };
      const st = map[e.key];
      const next = target.user_status === st ? "new" : st;
      setJobStatus(target.id, next, target.user_status);
      return;
    }

    if (state.tab !== "jobs" || !currentJobs.length) return;

    if (e.key === "j" || e.key === "ArrowDown") {
      e.preventDefault();
      stepJob(1);
    } else if (e.key === "k" || e.key === "ArrowUp") {
      e.preventDefault();
      stepJob(-1);
    } else if (e.key === "Enter" || e.key === "o") {
      if (focusedIndex >= 0 && currentJobs[focusedIndex]) {
        e.preventDefault();
        openJob(currentJobs[focusedIndex].id);
      }
    }
  });

  // ---------------- Init & Polling ----------------
  function load(opts = {}) {
    loadSummary();
    if (state.tab === "jobs") loadJobs(opts);
    else if (state.tab === "live") loadLive();
    else if (state.tab === "stats") loadStats(opts);
    else ({ companies: loadCos, discovery: loadDisc, health: loadHealth })[state.tab]();
  }

  window.addEventListener("popstate", () => {
    readStateFromURL();
    syncControlsFromState();
    load();
    if (state.job) openJob(state.job, false);
    else if (!isWideSplit()) clearDetailPane();
  });

  readStateFromURL();
  syncControlsFromState();
  load();
  if (state.job) openJob(state.job, false);

  setInterval(() => {
    if (document.hidden) return;
    const ae = document.activeElement;
    const editing = ae && (ae.tagName === "TEXTAREA" || (ae.tagName === "INPUT" && !["checkbox", "radio"].includes((ae.type || "").toLowerCase())));
    if (editing) {
      loadSummary();
    } else {
      load({ quiet: true });
    }
  }, 30000);
})();
