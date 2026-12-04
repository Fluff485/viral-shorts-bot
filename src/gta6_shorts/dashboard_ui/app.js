/* Viral Shorts Bot — Command Center UI (Hybrid PC LAN + 24/7 GitHub Cloud Mode) */
(() => {
  const LS_URL = "vsb_server_url";
  const LS_PIN = "vsb_server_pin";
  const LS_MODE = "vsb_conn_mode";
  const LS_GH_REPO = "vsb_gh_repo";
  const LS_GH_TOKEN = "vsb_gh_token";
  const DEFAULT_GH_REPO = "Fluff485/viral-shorts-bot";
  const CLOUD_BRANCH = "cloud-state";

  const state = {
    connMode: "auto",      // "auto" | "cloud" | "lan"
    activeBackend: "lan",  // "lan" | "cloud"
    serverUrl: "",
    pin: "",
    ghRepo: DEFAULT_GH_REPO,
    ghToken: "",
    tab: "overview",
    uploadFilter: "all",
    overview: null,
    tiktokLive: null,
    doctorReport: null,
    studioCandidate: null,
    studioPreviewMode: "short",
    studioRenderUrls: { short: null, grid: null },
    connected: false,
    tickCounter: 0,
  };

  function isBundledApp() {
    return (
      window.location.protocol === "file:" ||
      window.location.hostname === "appassets.androidplatform.net" ||
      typeof window.AndroidBridge !== "undefined"
    );
  }

  function initConnectionConfig() {
    let savedUrl = localStorage.getItem(LS_URL) || "";
    let savedPin = localStorage.getItem(LS_PIN) || "";
    let savedMode = localStorage.getItem(LS_MODE) || "auto";
    let savedRepo = localStorage.getItem(LS_GH_REPO) || DEFAULT_GH_REPO;
    let savedToken = localStorage.getItem(LS_GH_TOKEN) || "";

    if (typeof window.AndroidBridge !== "undefined") {
      try {
        const nu = window.AndroidBridge.getServerUrl();
        const np = window.AndroidBridge.getServerPin();
        const nm = window.AndroidBridge.getConnMode ? window.AndroidBridge.getConnMode() : "";
        const nr = window.AndroidBridge.getGithubRepo ? window.AndroidBridge.getGithubRepo() : "";
        const nt = window.AndroidBridge.getGithubToken ? window.AndroidBridge.getGithubToken() : "";
        if (nu) savedUrl = nu;
        if (np) savedPin = np;
        if (nm) savedMode = nm;
        if (nr) savedRepo = nr;
        if (nt) savedToken = nt;
      } catch (_) {}
    }

    if (savedUrl.includes(":8765")) {
      savedUrl = savedUrl.replace(":8765", ":8787");
      localStorage.setItem(LS_URL, savedUrl);
      if (typeof window.AndroidBridge !== "undefined") {
        try { window.AndroidBridge.saveServerConfig(savedUrl, savedPin); } catch (_) {}
      }
    }

    if (!savedUrl && !isBundledApp()) {
      savedUrl = window.location.origin;
    }

    state.connMode = ["auto", "cloud", "lan"].includes(savedMode) ? savedMode : "auto";
    state.serverUrl = savedUrl.replace(/\/+$/, "");
    state.pin = savedPin;
    state.ghRepo = (savedRepo || DEFAULT_GH_REPO).trim();
    state.ghToken = (savedToken || "").trim();
  }

  function apiBase() {
    if (state.serverUrl) return state.serverUrl;
    if (!isBundledApp()) return window.location.origin;
    return "";
  }

  function mediaUrl(relPath) {
    if (!relPath) return "";
    if (/^https?:\/\//i.test(relPath)) return relPath;
    const base = apiBase();
    const sep = relPath.includes("?") ? "&" : "?";
    const tok = state.pin ? `${sep}token=${encodeURIComponent(state.pin)}` : "";
    return `${base}${relPath}${tok}`;
  }

  async function fetchWithTimeout(url, opts = {}, timeoutMs = 8000) {
    const ctl = new AbortController();
    const timer = setTimeout(() => ctl.abort(), timeoutMs);
    try {
      return await fetch(url, Object.assign({}, opts, { signal: ctl.signal }));
    } finally {
      clearTimeout(timer);
    }
  }

  async function apiFetch(path, opts = {}, timeoutMs = 10000) {
    const base = apiBase();
    if (!base) {
      throw new Error("No local PC URL configured.");
    }
    const headers = Object.assign({ "Content-Type": "application/json" }, opts.headers || {});
    if (state.pin) headers["X-Dashboard-Token"] = state.pin;
    const resp = await fetchWithTimeout(`${base}${path}`, Object.assign({}, opts, { headers }), timeoutMs);
    const text = await resp.text();
    let data = {};
    try { data = text ? JSON.parse(text) : {}; } catch (_) { data = { raw: text }; }
    if (!resp.ok) {
      throw new Error(data.error || `HTTP ${resp.status}`);
    }
    return data;
  }

  // --- GitHub 24/7 Cloud Helpers (works when Desktop PC is completely OFF!) ---
  function ghHeaders(acceptRaw = false) {
    const h = {
      Accept: acceptRaw ? "application/vnd.github.raw+json" : "application/vnd.github+json",
    };
    if (state.ghToken) {
      h.Authorization = `Bearer ${state.ghToken}`;
    }
    return h;
  }

  function b64EncodeUtf8(str) {
    return btoa(unescape(encodeURIComponent(str)));
  }

  function b64DecodeUtf8(b64) {
    return decodeURIComponent(escape(atob(b64.replace(/\s+/g, ""))));
  }

  async function fetchCloudOverview() {
    const repo = state.ghRepo || DEFAULT_GH_REPO;
    let snap = null;

    // 1. Fetch dashboard_snapshot.json (API raw if token present for 0-second cache, else raw.githubusercontent.com)
    if (state.ghToken) {
      const apiUrl = `https://api.github.com/repos/${repo}/contents/dashboard_snapshot.json?ref=${CLOUD_BRANCH}&t=${Date.now()}`;
      const r = await fetchWithTimeout(apiUrl, { headers: ghHeaders(true), cache: "no-store" }, 8000);
      if (r.ok) snap = await r.json();
    }
    if (!snap) {
      const rawUrl = `https://raw.githubusercontent.com/${repo}/${CLOUD_BRANCH}/dashboard_snapshot.json?t=${Date.now()}`;
      const r = await fetchWithTimeout(rawUrl, { cache: "no-store" }, 8000);
      if (!r.ok) {
        throw new Error(`Cloud snapshot not found on ${repo}@${CLOUD_BRANCH} (HTTP ${r.status}).`);
      }
      snap = await r.json();
    }

    // 2. Overlay latest mobile-saved cloud_config.json overrides if present
    try {
      const cfgUrl = state.ghToken
        ? `https://api.github.com/repos/${repo}/contents/cloud_config.json?ref=${CLOUD_BRANCH}&t=${Date.now()}`
        : `https://raw.githubusercontent.com/${repo}/${CLOUD_BRANCH}/cloud_config.json?t=${Date.now()}`;
      const cr = await fetchWithTimeout(cfgUrl, { headers: state.ghToken ? ghHeaders(true) : {}, cache: "no-store" }, 5000);
      if (cr.ok) {
        const cfg = await cr.json();
        if (cfg && typeof cfg === "object") {
          if (cfg.settings && typeof cfg.settings === "object") {
            snap.settings = Object.assign({}, snap.settings || {}, cfg.settings);
            if (snap.status && cfg.settings.GAME_NAME) snap.status.game_name = cfg.settings.GAME_NAME;
          }
          if (Array.isArray(cfg.events) && cfg.events.length) {
            snap.events = cfg.events;
          }
        }
      }
    } catch (_) {}

    // 3. Fetch live GitHub Actions workflow runs so mobile sees live running/completed cloud jobs!
    try {
      const runsUrl = `https://api.github.com/repos/${repo}/actions/runs?per_page=12&t=${Date.now()}`;
      const rr = await fetchWithTimeout(runsUrl, { headers: ghHeaders(false), cache: "no-store" }, 6000);
      if (rr.ok) {
        const rdata = await rr.json();
        const runs = rdata.workflow_runs || [];
        snap.jobs = runs.map((run) => {
          const isRunning = run.status === "in_progress" || run.status === "queued" || run.status === "waiting";
          const st = isRunning ? "running" : run.conclusion === "success" ? "succeeded" : "failed";
          return {
            job_id: String(run.id),
            kind: "cloud_action",
            title: `☁ ${run.display_title || run.name || "Cloud Curator"} (#${run.run_number})`,
            status: st,
            created_at: run.created_at,
            finished_at: run.updated_at,
            html_url: run.html_url,
            logs: [
              `GitHub Actions Run #${run.run_number} (${run.event})`,
              `Status: ${run.status}${run.conclusion ? " · " + run.conclusion : ""}`,
              `Started: ${run.created_at}`,
            ],
            error: !isRunning && run.conclusion && run.conclusion !== "success" ? `Cloud run ended with: ${run.conclusion}` : null,
          };
        });
      }
    } catch (_) {}

    snap.cloud_mode = true;
    return snap;
  }

  function requireGithubToken() {
    if (state.ghToken) return true;
    openModal("modal-connect");
    setTimeout(() => document.getElementById("connect-gh-token")?.focus(), 100);
    toast("Paste a GitHub Token once to trigger Cloud actions while PC is off", "err");
    return false;
  }

  async function cloudDispatch(action, opts = {}) {
    if (!requireGithubToken()) return null;
    const repo = state.ghRepo || DEFAULT_GH_REPO;
    const url = `https://api.github.com/repos/${repo}/actions/workflows/viral-curator.yml/dispatches`;
    const extra = Object.assign({}, opts.extra || {});
    const body = {
      ref: "main",
      inputs: {
        action: String(action),
        selector: String(opts.selector || ""),
        hook: String(opts.hook || "").slice(0, 120),
        dry_run: opts.dry_run ? "true" : "false",
        scope: String(opts.scope || state.overview?.settings?.GAME_NAME || "trending"),
        payload_json: JSON.stringify(extra),
      },
    };
    const resp = await fetchWithTimeout(
      url,
      {
        method: "POST",
        headers: Object.assign({ "Content-Type": "application/json" }, ghHeaders(false)),
        body: JSON.stringify(body),
      },
      12000
    );
    if (!resp.ok) {
      const errTxt = await resp.text();
      throw new Error(`GitHub Actions dispatch failed (${resp.status}): ${errTxt.slice(0, 180)}`);
    }
    watchCloudRun();
    return true;
  }

  async function updateCloudConfigFile(mutator) {
    if (!requireGithubToken()) return false;
    const repo = state.ghRepo || DEFAULT_GH_REPO;
    const apiUrl = `https://api.github.com/repos/${repo}/contents/cloud_config.json`;
    let current = { settings: {}, quarantine_add: [], quarantine_remove: [], events: state.overview?.events || [] };
    let sha = undefined;

    const getResp = await fetchWithTimeout(`${apiUrl}?ref=${CLOUD_BRANCH}&t=${Date.now()}`, { headers: ghHeaders(false) }, 10000);
    if (getResp.ok) {
      const meta = await getResp.json();
      sha = meta.sha;
      try {
        current = Object.assign(current, JSON.parse(b64DecodeUtf8(meta.content || "")));
      } catch (_) {}
    }

    mutator(current);
    current.updated_at = new Date().toISOString();

    const putBody = {
      message: "Update bot cloud config from Mobile Command Center",
      content: b64EncodeUtf8(JSON.stringify(current, null, 2) + "\n"),
      branch: CLOUD_BRANCH,
    };
    if (sha) putBody.sha = sha;

    const putResp = await fetchWithTimeout(
      apiUrl,
      {
        method: "PUT",
        headers: Object.assign({ "Content-Type": "application/json" }, ghHeaders(false)),
        body: JSON.stringify(putBody),
      },
      12000
    );
    if (!putResp.ok) {
      const t = await putResp.text();
      throw new Error(`Failed saving cloud config (${putResp.status}): ${t.slice(0, 160)}`);
    }
    return true;
  }

  function watchCloudRun() {
    let polls = 0;
    const timer = setInterval(async () => {
      polls += 1;
      await refreshAll(false);
      const running = (state.overview?.jobs || []).some((j) => j.status === "running");
      if ((!running && polls >= 3) || polls >= 40) {
        clearInterval(timer);
      }
    }, 5000);
  }

  function esc(str) {
    return String(str ?? "")
      .replace(/&/g, "&amp;")
      .replace(/</g, "&lt;")
      .replace(/>/g, "&gt;")
      .replace(/"/g, "&quot;");
  }

  function relTime(iso) {
    if (!iso) return "";
    const diff = (Date.now() - new Date(iso).getTime()) / 1000;
    if (!Number.isFinite(diff)) return iso;
    if (diff < 60) return `${Math.max(1, Math.floor(diff))}s ago`;
    if (diff < 3600) return `${Math.floor(diff / 60)}m ago`;
    if (diff < 86400) return `${Math.floor(diff / 3600)}h ago`;
    return `${Math.floor(diff / 86400)}d ago`;
  }

  function toast(msg, type = "ok") {
    const root = document.getElementById("toast-root");
    const el = document.createElement("div");
    el.className = `toast ${type === "err" ? "toast-err" : "toast-ok"}`;
    el.textContent = msg;
    root.appendChild(el);
    setTimeout(() => el.remove(), 4400);
  }

  async function copyText(text, label = "Copied") {
    try {
      await navigator.clipboard.writeText(text);
      toast(`${label} copied to clipboard`);
    } catch (_) {
      const ta = document.createElement("textarea");
      ta.value = text;
      document.body.appendChild(ta);
      ta.select();
      document.execCommand("copy");
      ta.remove();
      toast(`${label} copied`);
    }
  }

  function setConnUI(ok, mode = "lan", errMsg = "") {
    state.connected = ok;
    state.activeBackend = mode;
    const dot = document.getElementById("conn-dot");
    const lbl = document.getElementById("conn-label");
    const urlLbl = document.getElementById("conn-url-label");
    const banner = document.getElementById("offline-banner");
    const reason = document.getElementById("offline-reason");

    if (ok && mode === "cloud") {
      dot.className = "dot dot-cloud";
      lbl.textContent = "☁️ 24/7 Cloud Mode";
      urlLbl.textContent = `${state.ghRepo} (PC not required)`;
      banner.classList.add("hidden");
    } else if (ok) {
      dot.className = "dot dot-ok";
      lbl.textContent = "⚡ PC Live Server";
      urlLbl.textContent = apiBase();
      banner.classList.add("hidden");
    } else {
      dot.className = "dot dot-err";
      lbl.textContent = "Disconnected";
      urlLbl.textContent = state.connMode === "cloud" ? state.ghRepo : (apiBase() || "Not configured");
      banner.classList.remove("hidden");
      if (errMsg) reason.textContent = errMsg;
    }
  }

  // Navigation
  const TAB_TITLES = {
    overview: "Overview",
    uploads: "Uploads & Platform Status",
    curate: "Discover & Curate",
    events: "Trends & Event Watchlist",
    health: "Health, Incidents & Logs",
    settings: "Bot Settings",
  };

  window.switchTab = function (tab) {
    state.tab = tab;
    document.getElementById("page-title").textContent = TAB_TITLES[tab] || tab;
    document.querySelectorAll(".tab-panel").forEach((el) => el.classList.toggle("active", el.id === `tab-${tab}`));
    document.querySelectorAll("[data-tab]").forEach((btn) => btn.classList.toggle("active", btn.dataset.tab === tab));
    if (tab === "health") refreshLogs();
  };

  window.openModal = function (id) {
    document.getElementById(id)?.classList.remove("hidden");
    if (id === "modal-connect") populateConnectModal();
    if (id === "modal-jobs") renderJobsModal();
  };
  window.closeModal = function (id) {
    document.getElementById(id)?.classList.add("hidden");
  };
  window.closeMediaModal = function () {
    const vid = document.getElementById("media-player");
    vid.pause();
    vid.removeAttribute("src");
    closeModal("modal-media");
  };

  // Unified Refresh (Seamless PC LAN -> 24/7 GitHub Cloud Fallback!)
  window.refreshAll = async function (showToast = false) {
    const wantMode = state.connMode;

    // 1. Pure Cloud Mode
    if (wantMode === "cloud") {
      try {
        const ov = await fetchCloudOverview();
        state.overview = ov;
        if (ov.tiktok_live) state.tiktokLive = ov.tiktok_live;
        setConnUI(true, "cloud");
        renderAll();
        if (showToast) toast("Synced with 24/7 GitHub Cloud");
        return;
      } catch (err) {
        setConnUI(false, "cloud", err.message);
        if (showToast) toast(`Cloud sync failed: ${err.message}`, "err");
        return;
      }
    }

    // 2. Auto Mode or LAN Mode: try PC server first (fast 1.2s timeout when in Auto on mobile so fallback is instant!)
    const lanTimeout = wantMode === "auto" && isBundledApp() ? 1200 : 6000;
    if (apiBase()) {
      try {
        const ov = await apiFetch("/api/overview", {}, lanTimeout);
        state.overview = ov;
        if (ov.tiktok_live) state.tiktokLive = ov.tiktok_live;
        setConnUI(true, "lan");
        renderAll();
        if (!state.tiktokLive && ov.status?.tiktok_enabled) {
          refreshTikTokLive(false);
        }
        if (showToast) toast("Synced with PC Live Server");
        return;
      } catch (lanErr) {
        if (wantMode === "lan") {
          setConnUI(false, "lan", lanErr.message);
          if (showToast) toast(`PC unreachable: ${lanErr.message}`, "err");
          return;
        }
      }
    }

    // 3. Auto Fallback -> 24/7 Cloud Mode (works when Desktop PC is OFF!)
    try {
      const ov = await fetchCloudOverview();
      state.overview = ov;
      if (ov.tiktok_live) state.tiktokLive = ov.tiktok_live;
      setConnUI(true, "cloud");
      renderAll();
      if (showToast) toast("PC is off — synced via 24/7 Cloud Mode");
    } catch (cloudErr) {
      setConnUI(false, "cloud", cloudErr.message);
      if (showToast) toast(`Sync failed: ${cloudErr.message}`, "err");
    }
  };

  window.refreshTikTokLive = async function (force = true) {
    if (state.activeBackend === "cloud") {
      if (!force) return;
      try {
        const ok = await cloudDispatch("sync_status");
        if (ok) toast("Triggered Cloud TikTok live status refresh (~30s)");
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }
    try {
      const live = await apiFetch(`/api/tiktok/statuses?force=${force ? 1 : 0}`);
      state.tiktokLive = live;
      renderOverview();
      renderUploads();
      if (force) toast("Live TikTok statuses updated");
    } catch (err) {
      if (force) toast(`TikTok status error: ${err.message}`, "err");
    }
  };

  window.refreshLogs = async function () {
    const box = document.getElementById("bot-log-box");
    if (state.activeBackend === "cloud") {
      const jobs = state.overview?.jobs || [];
      box.textContent = jobs.length
        ? "Running in 24/7 GitHub Cloud Mode (Desktop PC is off).\nRecent GitHub Actions Cloud Runs:\n\n" +
          jobs.map((j) => `• ${j.title} — ${j.status} (${relTime(j.created_at)})\n  ${j.html_url || ""}`).join("\n\n")
        : "Running in 24/7 Cloud Mode. Trigger any action above to launch a cloud runner.";
      return;
    }
    try {
      const data = await apiFetch("/api/logs?lines=180");
      box.textContent = (data.lines || []).join("\n") || "(No log entries yet)";
      box.scrollTop = box.scrollHeight;
    } catch (err) {
      box.textContent = `Unable to load logs: ${err.message}`;
    }
  };

  window.triggerCloudSync = async function () {
    if (state.activeBackend === "cloud") {
      await refreshAll(true);
      return;
    }
    try {
      const job = await apiFetch("/api/actions/sync-cloud", { method: "POST", body: JSON.stringify({}) });
      toast("Pushing snapshot & previews to 24/7 Cloud…");
      watchJob(job.job_id);
    } catch (err) {
      toast(`Cloud sync error: ${err.message}`, "err");
    }
  };

  function renderAll() {
    renderOverview();
    renderUploads();
    renderCandidates();
    renderThemesAndEvents();
    renderHealth();
    renderSettingsForm();
    renderJobsPill();
    renderJobsModal();
  }

  function renderOverview() {
    const ov = state.overview;
    if (!ov) return;
    const st = ov.status || {};
    const uploads = st.recent_uploads || [];
    const tt = state.tiktokLive;
    const isCloud = state.activeBackend === "cloud";

    document.getElementById("badge-uploads").textContent = String(uploads.length);
    const incCount = (ov.incidents || []).length;
    const incBadge = document.getElementById("badge-incidents");
    incBadge.textContent = String(incCount);
    incBadge.classList.toggle("hidden", incCount === 0);

    // YouTube KPI
    const ytUsed = Number(st.youtube_uploads_today_pt || 0);
    const ytRem = Number(st.youtube_quota_remaining ?? Math.max(0, 6 - ytUsed));
    const ytPill = document.getElementById("kpi-yt-auth");
    ytPill.textContent = st.youtube_authenticated ? (st.youtube_privacy || "Auth OK") : "Cloud Ready";
    ytPill.className = `status-pill ${st.youtube_authenticated || isCloud ? "pill-ok" : "pill-err"}`;
    document.getElementById("kpi-yt-quota").textContent = `${ytRem} / 6 left`;
    document.getElementById("kpi-yt-sub").textContent = `${ytUsed} uploaded today (PT quota)`;
    document.getElementById("kpi-yt-bar").style.width = `${Math.min(100, (ytUsed / 6) * 100)}%`;

    // TikTok KPI
    const ttPill = document.getElementById("kpi-tt-mode");
    const isSandbox = st.tiktok_is_sandbox || tt?.is_sandbox;
    ttPill.textContent = !st.tiktok_enabled ? "Disabled" : isSandbox ? "Sandbox Inbox" : (st.tiktok_mode || "Direct");
    ttPill.className = `status-pill ${!st.tiktok_enabled ? "" : isSandbox ? "pill-warn" : "pill-ok"}`;
    const handle = tt?.creator?.creator_username ? `@${tt.creator.creator_username}` : (st.tiktok_authenticated ? "Linked" : "Cloud Secret");
    document.getElementById("kpi-tt-handle").textContent = handle;
    if (tt) {
      const pend = Number(tt.pending_inbox_count || 0);
      document.getElementById("kpi-tt-sub").textContent = isSandbox
        ? `${pend} / 5 tracked pending Inbox shares · ${relTime(tt.checked_at)}`
        : `Live API synced · ${relTime(tt.checked_at)}`;
    } else {
      document.getElementById("kpi-tt-sub").textContent = st.tiktok_enabled ? "Synced via 24/7 Cloud" : "Enable in Settings";
    }

    // Instagram KPI
    const igPill = document.getElementById("kpi-ig-auth");
    igPill.textContent = st.instagram_enabled ? "Active" : "Disabled";
    igPill.className = `status-pill ${st.instagram_enabled ? "pill-ok" : ""}`;
    document.getElementById("kpi-ig-state").textContent = st.instagram_enabled ? "Ready" : "Off";
    document.getElementById("kpi-ig-sub").textContent = "Meta Resumable Reels API";

    // Engine KPI
    const sysPill = document.getElementById("kpi-sys-state");
    sysPill.textContent = isCloud ? "☁️ Cloud 24/7" : "⚡ Local + Cloud";
    document.getElementById("kpi-sys-uploads").textContent = String(uploads.length);
    document.getElementById("kpi-sys-sub").textContent = `Layout: ${st.shorts_layout || "split"} · ${st.clip_duration_sec || 20}s · Snapshot ${relTime(ov.server_time_utc)}`;
    document.getElementById("overview-scope-label").textContent = `Scope: ${st.game_name || "trending"} · ${isCloud ? "24/7 Cloud Runner" : "Local PC + Cloud"}`;

    // LAN / Cloud Info Box & Firewall Banner
    const lanUrls = ov.network?.urls || [];
    const lanCode = document.getElementById("overview-lan-url");
    if (isCloud) {
      lanCode.textContent = `☁️ Active: github.com/${state.ghRepo} (Works with PC Off!)`;
    } else {
      lanCode.textContent = lanUrls[0] || apiBase();
    }
    const fwBanner = document.getElementById("firewall-banner");
    if (fwBanner) {
      const showFw = !isBundledApp() && !isCloud && ov.network && ov.network.firewall_allowed === false;
      fwBanner.classList.toggle("hidden", !showFw);
    }

    // Recent uploads snippet
    const recEl = document.getElementById("overview-recent-uploads");
    if (!uploads.length) {
      recEl.innerHTML = `<div class="muted-sm">No uploads recorded yet.</div>`;
    } else {
      recEl.innerHTML = uploads.slice(0, 4).map((u) => {
        const ttInfo = u.tiktok_publish_id && tt?.statuses?.[u.tiktok_publish_id];
        const ttBadge = !u.tiktok_publish_id
          ? `<span class="pill">TT: —</span>`
          : ttInfo?.status === "PUBLISH_COMPLETE"
            ? `<span class="pill pill-ok">TT: Live</span>`
            : ttInfo?.status === "SEND_TO_USER_INBOX"
              ? `<span class="pill pill-warn">TT: Inbox</span>`
              : `<span class="pill pill-info">TT: Sent</span>`;
        const ytBadge = u.youtube_video_id
          ? `<span class="pill pill-ok">YT: Live</span>`
          : `<span class="pill pill-warn">YT: Missing</span>`;
        return `
          <div class="list-item">
            <div class="list-item-row">
              <strong>${esc(u.broadcaster)}</strong>
              <span class="muted-sm">${relTime(u.created_at)}</span>
            </div>
            <div class="muted-sm">${esc(u.title)}</div>
            <div class="row-gap">${ytBadge}${ttBadge}</div>
          </div>`;
      }).join("");
    }

    // Recent jobs / Cloud runs snippet
    const jobsEl = document.getElementById("overview-jobs-list");
    const jobs = ov.jobs || [];
    if (!jobs.length) {
      jobsEl.innerHTML = `<div class="muted-sm">No recent jobs yet.</div>`;
    } else {
      jobsEl.innerHTML = jobs.slice(0, 4).map((j) => `
        <div class="list-item" style="cursor:pointer" onclick="openModal('modal-jobs')">
          <div class="list-item-row">
            <strong>${esc(j.title)}</strong>
            <span class="pill ${j.status === "succeeded" ? "pill-ok" : j.status === "failed" ? "pill-err" : "pill-running"}">${esc(j.status)}</span>
          </div>
          <div class="muted-sm">${esc((j.logs || []).slice(-1)[0] || "")}</div>
        </div>
      `).join("");
    }
  }

  window.renderUploads = function () {
    const ov = state.overview;
    const grid = document.getElementById("uploads-grid");
    if (!ov) { grid.innerHTML = ""; return; }
    const ttStatuses = state.tiktokLive?.statuses || {};
    const q = (document.getElementById("uploads-search")?.value || "").trim().toLowerCase();
    let list = (ov.status?.recent_uploads || []).slice();

    if (q) {
      list = list.filter((u) =>
        `${u.title} ${u.broadcaster} ${u.source_key} ${u.youtube_video_id || ""} ${u.tiktok_publish_id || ""}`.toLowerCase().includes(q)
      );
    }
    if (state.uploadFilter === "missing-yt") {
      list = list.filter((u) => !u.youtube_video_id);
    } else if (state.uploadFilter === "tt-inbox") {
      list = list.filter((u) => {
        const s = u.tiktok_publish_id && ttStatuses[u.tiktok_publish_id]?.status;
        return s === "SEND_TO_USER_INBOX" || !u.tiktok_publish_id;
      });
    } else if (state.uploadFilter === "complete") {
      list = list.filter((u) => u.youtube_video_id || (u.tiktok_publish_id && ttStatuses[u.tiktok_publish_id]?.status === "PUBLISH_COMPLETE"));
    }

    if (!list.length) {
      grid.innerHTML = `<div class="panel muted-sm">No uploads match this filter.</div>`;
      return;
    }

    grid.innerHTML = list.map((u, idx) => {
      const ttInfo = u.tiktok_publish_id ? ttStatuses[u.tiktok_publish_id] : null;
      const ttStatus = ttInfo?.status || (u.tiktok_publish_id ? "SENT" : "NONE");
      const ytHtml = u.youtube_url
        ? `<a class="pill pill-ok" href="${esc(u.youtube_url)}" target="_blank" rel="noopener">YouTube ↗</a>`
        : `<span class="pill pill-warn">YouTube: Not Posted</span>`;

      let ttHtml = `<span class="pill">TikTok: None</span>`;
      if (ttStatus === "PUBLISH_COMPLETE") {
        ttHtml = ttInfo?.post_url
          ? `<a class="pill pill-ok" href="${esc(ttInfo.post_url)}" target="_blank" rel="noopener">TikTok Live ↗</a>`
          : `<span class="pill pill-ok">TikTok Published</span>`;
      } else if (ttStatus === "SEND_TO_USER_INBOX") {
        ttHtml = `<span class="pill pill-warn">TikTok: Pending Inbox</span>`;
      } else if (ttStatus === "FAILED") {
        ttHtml = `<span class="pill pill-err">TikTok Failed</span>`;
      } else if (u.tiktok_publish_id) {
        ttHtml = `<span class="pill pill-info">TikTok Uploaded</span>`;
      }

      const igHtml = u.instagram_media_id ? `<span class="pill pill-ok">IG Reels</span>` : "";
      const thumbImg = u.preview_url
        ? `<img src="${esc(mediaUrl(u.preview_url))}" loading="lazy" alt="preview" />`
        : `<span class="muted-sm">9:16</span>`;

      const vidLink = u.social_video_url || u.video_url || "";
      const encKey = encodeURIComponent(u.source_key);
      return `
        <div class="upload-card">
          <div class="thumb-wrap" onclick="openUploadMedia(${idx}, '${encKey}')">
            ${thumbImg}
            ${vidLink ? `<div class="thumb-play">▶</div>` : ""}
          </div>
          <div class="upload-body">
            <div class="upload-title">${esc(u.title)}</div>
            <div class="upload-meta">
              <span>@${esc(u.broadcaster)}</span>
              <span>🔥 ${Number(u.peak_mps || 0).toFixed(1)} msg/s</span>
              <span>${relTime(u.created_at)}</span>
            </div>
            <div class="upload-badges">${ytHtml}${ttHtml}${igHtml}</div>
            <div class="upload-actions">
              ${!u.youtube_video_id ? `<button class="btn btn-secondary btn-xs" onclick="retryUpload('${encKey}', 'youtube')">↻ Retry YT</button>` : ""}
              ${ttStatus !== "PUBLISH_COMPLETE" ? `<button class="btn btn-secondary btn-xs" onclick="retryUpload('${encKey}', 'tiktok')">↻ Retry TT</button>` : ""}
              ${u.caption_text ? `<button class="btn btn-ghost btn-xs" onclick="copyUploadCaption('${encKey}')">📋 Caption</button>` : ""}
              ${vidLink ? `<a class="btn btn-ghost btn-xs" href="${esc(mediaUrl(vidLink))}" download="${esc(u.social_filename || 'short.mp4')}">⬇ MP4</a>` : ""}
              ${u.source_url ? `<a class="btn btn-ghost btn-xs" href="${esc(u.source_url)}" target="_blank" rel="noopener">Clip ↗</a>` : ""}
            </div>
          </div>
        </div>
      `;
    }).join("");
  };

  function findUploadByEncodedKey(encKey) {
    const key = decodeURIComponent(encKey);
    return (state.overview?.status?.recent_uploads || []).find((u) => u.source_key === key);
  }

  window.openUploadMedia = function (_idx, encKey) {
    const u = findUploadByEncodedKey(encKey);
    if (!u) return;
    const vidUrl = u.social_video_url || u.video_url;
    document.getElementById("media-modal-title").textContent = `@${u.broadcaster} — ${u.title}`;
    const player = document.getElementById("media-player");
    if (vidUrl) {
      player.classList.remove("hidden");
      player.src = mediaUrl(vidUrl);
    } else if (u.youtube_url) {
      window.open(u.youtube_url, "_blank");
      return;
    } else if (u.caption_text) {
      player.classList.add("hidden");
    } else if (u.source_url) {
      window.open(u.source_url, "_blank");
      return;
    }
    const capWrap = document.getElementById("media-caption-wrap");
    if (u.caption_text) {
      document.getElementById("media-caption-text").textContent = u.caption_text;
      capWrap.classList.remove("hidden");
    } else {
      capWrap.classList.add("hidden");
    }
    openModal("modal-media");
  };

  window.copyMediaCaption = function () {
    copyText(document.getElementById("media-caption-text").textContent || "", "Caption");
  };

  window.copyUploadCaption = function (encKey) {
    const u = findUploadByEncodedKey(encKey);
    if (u?.caption_text) copyText(u.caption_text, "TikTok caption");
  };

  window.retryUpload = async function (encKey, platform) {
    const u = findUploadByEncodedKey(encKey);
    if (!u) return;
    if (state.activeBackend === "cloud") {
      try {
        const ok = await cloudDispatch("retry_publish", {
          selector: u.source_key,
          hook: u.title,
          extra: {
            skip_youtube: platform !== "youtube",
            skip_tiktok: platform !== "tiktok",
            skip_instagram: platform !== "instagram",
          },
        });
        if (ok) toast(`Dispatched ${platform.toUpperCase()} retry to 24/7 Cloud Runner!`);
      } catch (err) {
        toast(`Cloud retry failed: ${err.message}`, "err");
      }
      return;
    }
    try {
      const job = await apiFetch("/api/uploads/retry", {
        method: "POST",
        body: JSON.stringify({
          source_key: u.source_key,
          hook: u.title,
          skip_youtube: platform !== "youtube",
          skip_tiktok: platform !== "tiktok",
          skip_instagram: platform !== "instagram",
        }),
      });
      toast(`Started ${platform.toUpperCase()} upload retry`);
      watchJob(job.job_id);
    } catch (err) {
      toast(`Retry failed: ${err.message}`, "err");
    }
  };

  function renderCandidates() {
    const cache = state.overview?.candidates_cache || {};
    const surgesEl = document.getElementById("curate-surges");
    const events = cache.active_events || [];
    surgesEl.innerHTML = events.length
      ? events.map((e) => `<span class="chip chip-surge">🔥 ${esc(e.name)} (${e.boost_multiplier}x)</span>`).join("")
      : `<span class="muted-sm">No cached surges yet — click Scan Live Candidates.</span>`;

    const listEl = document.getElementById("candidates-list");
    const cands = cache.candidates || [];
    if (!cands.length) {
      listEl.innerHTML = `<div class="panel muted-sm">No cached candidates found. Click <strong>Scan Live Candidates</strong> above.</div>`;
      return;
    }

    listEl.innerHTML = cands.map((c) => {
      const samples = (c.sample_messages || []).slice(0, 4).map((m) => `<span class="chat-chip">${esc(m)}</span>`).join("");
      const encKey = encodeURIComponent(c.source_key);
      return `
        <div class="cand-card ${c.is_breaking_event ? "breaking" : ""}">
          <div class="cand-top">
            <div class="row-gap">
              <span class="pill ${c.is_breaking_event ? "pill-err" : "pill-info"}">#${c.index || "?"} ${esc(c.niche || "clip")}</span>
              <strong>@${esc(c.broadcaster)}</strong>
            </div>
            <span class="muted-sm">${esc(c.category_name || "")}</span>
          </div>
          <div class="cand-title">${esc(c.title)}</div>
          <div class="upload-meta">
            <span>👀 ${Number(c.view_count || 0).toLocaleString()} (${Math.round(c.views_per_hour || 0)}/hr)</span>
            <span>⚡ ${Number(c.peak_mps || 0).toFixed(1)} msg/s</span>
            <span>🎭 ${esc(c.recommended_meme_sfx || "none")}</span>
          </div>
          ${samples ? `<div class="chat-samples">${samples}</div>` : ""}
          <div class="row-gap" style="margin-top:auto; padding-top:4px;">
            <button class="btn btn-primary btn-sm" onclick="openStudio('${encKey}')">🎬 Curate & Render</button>
            <a class="btn btn-ghost btn-sm" href="${esc(c.source_url)}" target="_blank" rel="noopener">Source ↗</a>
            <button class="btn btn-danger btn-xs" style="margin-left:auto" onclick="quarantineKey('${encKey}')">Skip/Ban</button>
          </div>
        </div>
      `;
    }).join("");
  }

  window.openStudio = function (encKey) {
    const key = decodeURIComponent(encKey);
    const c = (state.overview?.candidates_cache?.candidates || []).find((x) => x.source_key === key);
    if (!c) return;
    state.studioCandidate = c;
    document.getElementById("studio-selector").value = c.source_key;
    document.getElementById("studio-title").textContent = `Studio — @${c.broadcaster}`;
    document.getElementById("studio-meta").textContent = `${c.title} · ${c.category_name} · Mood: ${c.mood} (SFX: ${c.recommended_meme_sfx})`;
    document.getElementById("studio-hook").value = c.title.toUpperCase().slice(0, 48);
    document.getElementById("studio-layout").value = state.overview?.settings?.SHORTS_LAYOUT || "split";
    document.getElementById("studio-sfx").value = c.recommended_meme_sfx || "auto";
    document.getElementById("studio-crop").value = "";
    document.getElementById("studio-privacy").value = state.overview?.settings?.YOUTUBE_PRIVACY || "public";
    document.getElementById("studio-pub-yt").checked = true;
    document.getElementById("studio-pub-tt").checked = Boolean(state.overview?.settings?.TIKTOK_ENABLED);
    document.getElementById("studio-pub-ig").checked = Boolean(state.overview?.settings?.INSTAGRAM_ENABLED);
    state.studioRenderUrls = {
      short: c.preview_url || null,
      grid: c.raw_grid_url || null,
    };
    updateHookWordCount();
    toggleStudioPreview("short");
    openModal("modal-studio");
  };

  window.updateHookWordCount = function () {
    const words = (document.getElementById("studio-hook").value || "").trim().split(/\s+/).filter(Boolean).length;
    const el = document.getElementById("studio-word-count");
    el.textContent = `(${words} word${words === 1 ? "" : "s"})`;
    el.style.color = words >= 3 && words <= 6 ? "#6ee7b7" : "#fcd34d";
  };

  window.toggleStudioPreview = function (mode) {
    state.studioPreviewMode = mode;
    document.getElementById("ptab-short").classList.toggle("active", mode === "short");
    document.getElementById("ptab-grid").classList.toggle("active", mode === "grid");
    const stage = document.getElementById("studio-preview-stage");
    const url = state.studioRenderUrls[mode];
    if (url) {
      const full = mediaUrl(url);
      stage.innerHTML = `<img src="${esc(full)}${full.includes("?") ? "&" : "?"}t=${Date.now()}" alt="preview" />`;
    } else {
      stage.innerHTML = `<div class="muted-sm">${
        state.activeBackend === "cloud"
          ? "In 24/7 Cloud Mode, click <strong>Render Preview</strong> (renders in GitHub Cloud & syncs thumbnail) or <strong>Publish Verified Short</strong> to render + upload directly."
          : `Click <strong>Render Preview</strong> to generate the ${mode === "short" ? "9:16 Short preview" : "200px raw webcam grid"}.`
      }</div>`;
    }
  };

  window.submitStudioRender = async function () {
    if (state.activeBackend === "cloud") {
      try {
        const ok = await cloudDispatch("render_only", {
          selector: document.getElementById("studio-selector").value,
          hook: document.getElementById("studio-hook").value,
          dry_run: true,
          extra: {
            layout: document.getElementById("studio-layout").value,
            meme_sfx: document.getElementById("studio-sfx").value,
            cam_crop: document.getElementById("studio-crop").value || null,
          },
        });
        if (ok) {
          closeModal("modal-studio");
          openModal("modal-jobs");
          toast("Dispatched Cloud Render — preview thumbnail will sync when complete!");
        }
      } catch (err) {
        toast(`Cloud render error: ${err.message}`, "err");
      }
      return;
    }

    const btn = document.getElementById("btn-studio-render");
    btn.disabled = true;
    btn.textContent = "⏳ Rendering…";
    try {
      const job = await apiFetch("/api/actions/render", {
        method: "POST",
        body: JSON.stringify({
          selector: document.getElementById("studio-selector").value,
          hook: document.getElementById("studio-hook").value,
          layout: document.getElementById("studio-layout").value,
          meme_sfx: document.getElementById("studio-sfx").value,
          cam_crop: document.getElementById("studio-crop").value || null,
        }),
      });
      toast("Rendering Short…");
      watchJob(job.job_id, (doneJob) => {
        btn.disabled = false;
        btn.textContent = "🎬 Render Preview";
        if (doneJob.status === "succeeded" && doneJob.result) {
          state.studioRenderUrls.short = doneJob.result.preview_short_url || null;
          state.studioRenderUrls.grid = doneJob.result.preview_raw_url || null;
          toggleStudioPreview("short");
          toast("Render complete — verify framing!");
        }
      });
    } catch (err) {
      btn.disabled = false;
      btn.textContent = "🎬 Render Preview";
      toast(`Render error: ${err.message}`, "err");
    }
  };

  window.submitStudioPublish = async function () {
    if (state.activeBackend === "cloud") {
      try {
        const ok = await cloudDispatch("render_and_publish", {
          selector: document.getElementById("studio-selector").value,
          hook: document.getElementById("studio-hook").value,
          dry_run: false,
          extra: {
            layout: document.getElementById("studio-layout").value,
            meme_sfx: document.getElementById("studio-sfx").value,
            cam_crop: document.getElementById("studio-crop").value || null,
            privacy: document.getElementById("studio-privacy").value,
            skip_youtube: !document.getElementById("studio-pub-yt").checked,
            skip_tiktok: !document.getElementById("studio-pub-tt").checked,
            skip_instagram: !document.getElementById("studio-pub-ig").checked,
          },
        });
        if (ok) {
          closeModal("modal-studio");
          openModal("modal-jobs");
          toast("Dispatched Render + Publish to 24/7 Cloud Runner!");
        }
      } catch (err) {
        toast(`Cloud publish error: ${err.message}`, "err");
      }
      return;
    }

    try {
      const job = await apiFetch("/api/actions/publish", {
        method: "POST",
        body: JSON.stringify({
          selector: document.getElementById("studio-selector").value,
          hook: document.getElementById("studio-hook").value,
          privacy: document.getElementById("studio-privacy").value,
          skip_youtube: !document.getElementById("studio-pub-yt").checked,
          skip_tiktok: !document.getElementById("studio-pub-tt").checked,
          skip_instagram: !document.getElementById("studio-pub-ig").checked,
        }),
      });
      closeModal("modal-studio");
      toast("Publishing Short to selected platforms…");
      watchJob(job.job_id);
    } catch (err) {
      toast(`Publish failed: ${err.message}`, "err");
    }
  };

  function renderThemesAndEvents() {
    const themes = state.overview?.candidates_cache?.top_themes || [];
    const themesEl = document.getElementById("themes-list");
    themesEl.innerHTML = themes.length
      ? themes.map((t) => `
          <div class="list-item">
            <div class="list-item-row">
              <strong>${esc(t.theme)}</strong>
              <span class="pill pill-info">${esc(t.niche)} · ${Math.round(t.heat_score || 0)}</span>
            </div>
            <div class="muted-sm">${esc((t.sample_headlines || [])[0] || (t.keywords || []).join(", "))}</div>
          </div>
        `).join("")
      : `<div class="muted-sm">Click Rescan Trends to synthesize live themes.</div>`;

    const events = state.overview?.events || [];
    const evEl = document.getElementById("events-list");
    evEl.innerHTML = events.length
      ? events.map((e) => `
          <div class="list-item">
            <div class="list-item-row">
              <strong>${esc(e.name)}</strong>
              <button class="btn btn-danger btn-xs" onclick="deleteEvent('${encodeURIComponent(e.id)}')">Remove</button>
            </div>
            <div class="muted-sm">Niche: ${esc(e.niche)} · Keywords: ${esc((e.keywords || []).slice(0, 6).join(", "))}</div>
            ${e.drop_time_utc ? `<div class="muted-sm">Drop UTC: ${esc(e.drop_time_utc)}</div>` : ""}
          </div>
        `).join("")
      : `<div class="muted-sm">No watchlist events configured.</div>`;
  }

  function renderHealth() {
    if (state.doctorReport) {
      const checks = state.doctorReport.checks || [];
      document.getElementById("doctor-checks").innerHTML = checks.map((c) => {
        const cls = c.status === "ok" || c.status === "repaired" ? "pill-ok" : c.status === "disabled" ? "" : c.status === "warning" ? "pill-warn" : "pill-err";
        return `
          <div class="check-card">
            <div class="list-item-row"><strong>${esc(c.name)}</strong><span class="pill ${cls}">${esc(c.status)}</span></div>
            <div class="muted-sm" style="margin-top:4px;">${esc(c.detail)}</div>
          </div>`;
      }).join("");
    }

    const incs = state.overview?.incidents || [];
    const incEl = document.getElementById("incidents-list");
    incEl.innerHTML = incs.length
      ? incs.map((i) => `
          <div class="list-item">
            <div class="list-item-row">
              <span class="pill ${i.category === "quota_exceeded" ? "pill-warn" : "pill-err"}">${esc(i.stage)} · ${esc(i.category)}</span>
              <span class="muted-sm">${relTime(i.created_at)}</span>
            </div>
            <div style="font-size:12.5px;">${esc(i.message)}</div>
            <div class="muted-sm">Fix: ${esc(i.remediation)}</div>
          </div>
        `).join("")
      : `<div class="muted-sm">No recent incidents logged.</div>`;

    const quars = state.overview?.quarantined || [];
    const qEl = document.getElementById("quarantine-list");
    qEl.innerHTML = quars.length
      ? quars.map((q) => `
          <div class="list-item">
            <div class="list-item-row">
              <code>${esc(q.source_key)}</code>
              <button class="btn btn-ghost btn-xs" onclick="clearQuarantine('${encodeURIComponent(q.source_key)}')">Unban</button>
            </div>
            <div class="muted-sm">${esc(q.last_error)}</div>
          </div>
        `).join("")
      : `<div class="muted-sm">No quarantined clips.</div>`;
  }

  function renderSettingsForm() {
    const cfg = state.overview?.settings;
    if (!cfg) return;
    Object.entries(cfg).forEach(([k, v]) => {
      const el = document.getElementById(`set-${k}`);
      if (!el) return;
      if (el.type === "checkbox") el.checked = Boolean(v);
      else el.value = v ?? "";
    });
  }

  function renderJobsPill() {
    const jobs = state.overview?.jobs || [];
    const running = jobs.filter((j) => j.status === "running");
    const pill = document.getElementById("active-jobs-pill");
    pill.classList.toggle("hidden", running.length === 0);
    if (running.length) {
      document.getElementById("active-jobs-text").textContent = `${running.length} running`;
    }
  }

  function renderJobsModal() {
    const jobs = state.overview?.jobs || [];
    const el = document.getElementById("jobs-modal-list");
    if (!el) return;
    el.innerHTML = jobs.length
      ? jobs.map((j) => `
          <div class="list-item">
            <div class="list-item-row">
              <strong>${esc(j.title)}</strong>
              <div class="row-gap">
                ${j.html_url ? `<a class="btn btn-ghost btn-xs" href="${esc(j.html_url)}" target="_blank" rel="noopener">GitHub Log ↗</a>` : ""}
                <span class="pill ${j.status === "succeeded" ? "pill-ok" : j.status === "failed" ? "pill-err" : "pill-running"}">${esc(j.status)} · ${relTime(j.created_at)}</span>
              </div>
            </div>
            ${j.error ? `<div style="color:#fca5a5;font-size:12px;">${esc(j.error)}</div>` : ""}
            <pre class="log-box" style="max-height:150px;">${esc((j.logs || []).join("\n"))}</pre>
          </div>
        `).join("")
      : `<div class="muted-sm">No background jobs yet.</div>`;
  }

  function watchJob(jobId, onDone = null) {
    const poll = async () => {
      try {
        const j = await apiFetch(`/api/jobs/${encodeURIComponent(jobId)}`);
        if (state.overview) {
          const list = state.overview.jobs || [];
          const i = list.findIndex((x) => x.job_id === jobId);
          if (i >= 0) list[i] = j;
          else list.unshift(j);
          renderJobsPill();
          renderJobsModal();
          renderOverview();
        }
        if (j.status === "running") {
          setTimeout(poll, 1500);
        } else {
          if (j.status === "succeeded") toast(`${j.title} finished`);
          else toast(`${j.title} failed: ${j.error || "Check logs"}`, "err");
          if (j.kind === "doctor" && j.result) state.doctorReport = j.result;
          await refreshAll(false);
          if (onDone) onDone(j);
        }
      } catch (_) {}
    };
    setTimeout(poll, 700);
  }

  window.triggerDiscover = async function () {
    const scope = (document.getElementById("discover-scope")?.value || "").trim() || null;
    const limit = Number(document.getElementById("discover-limit")?.value || 15);
    if (state.activeBackend === "cloud") {
      try {
        const ok = await cloudDispatch("discover", { scope: scope || "trending", extra: { limit, game: scope } });
        if (ok) {
          openModal("modal-jobs");
          toast("Dispatched Live Candidate Scan to 24/7 Cloud Runner!");
        }
      } catch (err) {
        toast(`Cloud discover error: ${err.message}`, "err");
      }
      return;
    }
    try {
      const job = await apiFetch("/api/actions/discover", {
        method: "POST",
        body: JSON.stringify({ scope, game: scope, limit }),
      });
      toast("Scanning live viral clips across Twitch & YouTube…");
      watchJob(job.job_id);
    } catch (err) {
      toast(`Discover error: ${err.message}`, "err");
    }
  };

  window.triggerTrends = async function () {
    if (state.activeBackend === "cloud") {
      return window.triggerDiscover();
    }
    try {
      const job = await apiFetch("/api/actions/trends", { method: "POST", body: JSON.stringify({}) });
      toast("Scanning global trends & surges…");
      watchJob(job.job_id);
    } catch (err) {
      toast(`Trends error: ${err.message}`, "err");
    }
  };

  window.triggerDoctor = async function (fix = true) {
    if (state.activeBackend === "cloud") {
      try {
        const ok = await cloudDispatch("doctor", { extra: { fix } });
        if (ok) {
          openModal("modal-jobs");
          toast("Dispatched Cloud Doctor --fix!");
        }
      } catch (err) {
        toast(`Cloud doctor error: ${err.message}`, "err");
      }
      return;
    }
    try {
      const job = await apiFetch("/api/actions/doctor", {
        method: "POST",
        body: JSON.stringify({ fix, offline: false }),
      });
      switchTab("health");
      toast(fix ? "Running Doctor --fix…" : "Running Health Check…");
      watchJob(job.job_id);
    } catch (err) {
      toast(`Doctor error: ${err.message}`, "err");
    }
  };

  window.submitAutoCurate = async function () {
    const scope = (document.getElementById("auto-game").value || "").trim() || null;
    const limit = Number(document.getElementById("auto-limit").value || 15);
    const privacy = document.getElementById("auto-privacy").value;
    const model = (document.getElementById("auto-model").value || "").trim() || null;
    const dry_run = document.getElementById("auto-dry-run").checked;
    const skip_youtube = document.getElementById("auto-skip-yt").checked;
    const skip_tiktok = document.getElementById("auto-skip-tt").checked;
    const skip_instagram = document.getElementById("auto-skip-ig").checked;

    if (state.activeBackend === "cloud") {
      try {
        const ok = await cloudDispatch("curate", {
          scope: scope || "trending",
          dry_run,
          extra: { limit, privacy, model, game: scope, dry_run, skip_youtube, skip_tiktok, skip_instagram },
        });
        if (ok) {
          closeModal("modal-curate-auto");
          openModal("modal-jobs");
          toast("AI Curator started on 24/7 GitHub Cloud Runner!");
        }
      } catch (err) {
        toast(`Cloud Curator error: ${err.message}`, "err");
      }
      return;
    }

    try {
      const job = await apiFetch("/api/actions/curate", {
        method: "POST",
        body: JSON.stringify({ game: scope, limit, privacy, model, dry_run, skip_youtube, skip_tiktok, skip_instagram }),
      });
      closeModal("modal-curate-auto");
      openModal("modal-jobs");
      toast("AI Curator cycle started!");
      watchJob(job.job_id);
    } catch (err) {
      toast(`Curator failed: ${err.message}`, "err");
    }
  };

  window.quarantineKey = async function (encKey) {
    const key = decodeURIComponent(encKey);
    if (state.activeBackend === "cloud") {
      try {
        const ok = await updateCloudConfigFile((cfg) => {
          const set = new Set(cfg.quarantine_add || []);
          set.add(key);
          cfg.quarantine_add = Array.from(set);
          cfg.quarantine_remove = (cfg.quarantine_remove || []).filter((k) => k !== key);
        });
        if (ok) toast(`Queued quarantine for ${key} in Cloud Config`);
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }
    try {
      await apiFetch("/api/quarantine", { method: "POST", body: JSON.stringify({ source_key: key }) });
      toast(`Quarantined ${key}`);
      refreshAll(false);
    } catch (err) {
      toast(err.message, "err");
    }
  };

  window.clearQuarantine = async function (encKey) {
    const key = decodeURIComponent(encKey);
    if (state.activeBackend === "cloud") {
      try {
        const ok = await updateCloudConfigFile((cfg) => {
          const set = new Set(cfg.quarantine_remove || []);
          set.add(key);
          cfg.quarantine_remove = Array.from(set);
          cfg.quarantine_add = (cfg.quarantine_add || []).filter((k) => k !== key);
        });
        if (ok) toast(`Unbanned ${key} in Cloud Config`);
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }
    try {
      await apiFetch(`/api/quarantine/${encKey}`, { method: "DELETE" });
      toast("Removed from quarantine");
      refreshAll(false);
    } catch (err) {
      toast(err.message, "err");
    }
  };

  window.submitAddEvent = async function () {
    const name = (document.getElementById("ev-name").value || "").trim();
    if (!name) { toast("Enter an event name", "err"); return; }
    const slug = name.toLowerCase().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "custom-event";
    const evObj = {
      id: slug,
      name,
      keywords: (document.getElementById("ev-keywords").value || name).split(",").map((s) => s.trim().toLowerCase()).filter(Boolean),
      categories: (document.getElementById("ev-categories").value || "Just Chatting, Special Events").split(",").map((s) => s.trim()).filter(Boolean),
      creators: (document.getElementById("ev-creators").value || "").split(",").map((s) => s.trim().toLowerCase()).filter(Boolean),
      niche: document.getElementById("ev-niche").value,
      drop_time_utc: document.getElementById("ev-drop").value || null,
    };

    if (state.activeBackend === "cloud") {
      try {
        const ok = await updateCloudConfigFile((cfg) => {
          const list = (cfg.events || state.overview?.events || []).filter((e) => e.id !== slug);
          list.push(evObj);
          cfg.events = list;
        });
        if (ok) {
          closeModal("modal-add-event");
          toast("Event saved to 24/7 Cloud Config");
          refreshAll(false);
        }
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }

    try {
      await apiFetch("/api/events", { method: "POST", body: JSON.stringify(evObj) });
      closeModal("modal-add-event");
      toast("Watchlist event saved");
      refreshAll(false);
    } catch (err) {
      toast(err.message, "err");
    }
  };

  window.deleteEvent = async function (encId) {
    const id = decodeURIComponent(encId);
    if (state.activeBackend === "cloud") {
      try {
        const ok = await updateCloudConfigFile((cfg) => {
          cfg.events = (cfg.events || state.overview?.events || []).filter((e) => e.id !== id);
        });
        if (ok) {
          toast("Event removed from Cloud Config");
          refreshAll(false);
        }
      } catch (err) {
        toast(err.message, "err");
      }
      return;
    }
    try {
      await apiFetch(`/api/events/${encId}`, { method: "DELETE" });
      toast("Event removed");
      refreshAll(false);
    } catch (err) {
      toast(err.message, "err");
    }
  };

  window.saveSettings = async function () {
    const keys = [
      "GAME_NAME", "TREND_GEO", "PIPELINE_MODE", "SHORTS_LAYOUT",
      "CLIP_DURATION_SEC", "HOOK_DURATION_SEC", "MEME_SFX_MODE",
      "YOUTUBE_PRIVACY", "TIKTOK_MODE", "TIKTOK_PRIVACY",
      "GEMINI_MODEL", "LOOKBACK_HOURS", "TIKTOK_ENABLED",
      "INSTAGRAM_ENABLED", "SFX_ENABLED", "CTA_ENABLED", "TARGET_CREATORS",
    ];
    const body = {};
    keys.forEach((k) => {
      const el = document.getElementById(`set-${k}`);
      if (!el) return;
      body[k] = el.type === "checkbox" ? el.checked : el.value;
    });

    if (state.activeBackend === "cloud") {
      try {
        const ok = await updateCloudConfigFile((cfg) => {
          cfg.settings = Object.assign({}, cfg.settings || {}, body);
        });
        if (ok) {
          toast("Settings saved to 24/7 Cloud Config!");
          refreshAll(false);
        }
      } catch (err) {
        toast(`Cloud settings error: ${err.message}`, "err");
      }
      return;
    }

    try {
      await apiFetch("/api/settings", { method: "PATCH", body: JSON.stringify(body) });
      toast("Settings saved to .env");
      refreshAll(false);
    } catch (err) {
      toast(`Save failed: ${err.message}`, "err");
    }
  };

  // Connection & Cloud Setup Modal
  function populateConnectModal() {
    document.getElementById("connect-mode").value = state.connMode || "auto";
    document.getElementById("connect-gh-repo").value = state.ghRepo || DEFAULT_GH_REPO;
    document.getElementById("connect-gh-token").value = state.ghToken || "";
    document.getElementById("connect-url").value = state.serverUrl || (isBundledApp() ? "http://192.168.68.67:8787" : window.location.origin);
    document.getElementById("connect-pin").value = state.pin || "";
    document.getElementById("connect-status-msg").textContent = "";

    const lanUrls = state.overview?.network?.urls || [];
    const hint = document.getElementById("connect-lan-hint");
    const list = document.getElementById("connect-lan-list");
    if (lanUrls.length) {
      hint.classList.remove("hidden");
      list.innerHTML = lanUrls.map((u) => `
        <div class="lan-url-row">
          <code>${esc(u)}</code>
          <button class="btn btn-ghost btn-xs" onclick="copyTextPublic('${esc(u)}')">Copy</button>
        </div>
      `).join("");
    } else {
      hint.classList.add("hidden");
    }
  }

  window.copyTextPublic = (t) => copyText(t, "Server URL");
  window.copyLanUrl = () => {
    const url = document.getElementById("overview-lan-url").textContent;
    if (url) copyText(url.replace(/^☁️ Active:\s*/, ""), "URL");
  };

  window.allowWindowsFirewall = async function () {
    const btn = document.getElementById("btn-allow-fw");
    if (btn) { btn.disabled = true; btn.textContent = "Approve Windows Prompt…"; }
    try {
      await apiFetch("/api/network/allow-firewall", { method: "POST", body: JSON.stringify({}) });
      toast("Phone Wi-Fi Sync enabled in Windows Firewall!");
      await refreshAll(false);
    } catch (err) {
      toast(`Firewall rule not added: ${err.message}`, "err");
    } finally {
      if (btn) { btn.disabled = false; btn.textContent = "🔓 Allow Phone Sync"; }
    }
  };

  window.autoDiscoverServer = async function () {
    const statusEl = document.getElementById("connect-status-msg");
    if (statusEl) statusEl.textContent = "Scanning Wi-Fi for PC server…";
    const typed = (document.getElementById("connect-url")?.value || state.serverUrl || "").trim();
    const hostMatch = typed.match(/^https?:\/\/([^:/]+)/i);
    const hosts = [];
    if (hostMatch && hostMatch[1]) hosts.push(hostMatch[1]);
    if (!hosts.includes("192.168.68.67")) hosts.push("192.168.68.67");

    for (const h of hosts) {
      for (const p of [8787, 8788, 8789, 8790]) {
        const url = `http://${h}:${p}`;
        try {
          const r = await fetchWithTimeout(`${url}/api/ping`, {}, 1100);
          if (r.ok) {
            const d = await r.json();
            if (d && d.ok) {
              state.serverUrl = url;
              localStorage.setItem(LS_URL, url);
              if (typeof window.AndroidBridge !== "undefined") {
                try { window.AndroidBridge.saveServerConfig(url, state.pin); } catch (_) {}
              }
              const inp = document.getElementById("connect-url");
              if (inp) inp.value = url;
              if (statusEl) statusEl.textContent = `Found PC at ${url}!`;
              toast(`Found PC at ${url}`);
              await refreshAll(false);
              return;
            }
          }
        } catch (_) {}
      }
    }
    if (statusEl) statusEl.textContent = "PC appears off — using 24/7 Cloud Mode automatically.";
    toast("PC is off — active in 24/7 Cloud Mode!");
    await refreshAll(false);
  };

  window.saveServerConnection = async function () {
    const mode = document.getElementById("connect-mode").value || "auto";
    const repo = (document.getElementById("connect-gh-repo").value || DEFAULT_GH_REPO).trim();
    const ghTok = (document.getElementById("connect-gh-token").value || "").trim();
    const rawUrl = (document.getElementById("connect-url").value || "").trim().replace(/\/+$/, "");
    const pin = (document.getElementById("connect-pin").value || "").trim();
    const statusEl = document.getElementById("connect-status-msg");

    state.connMode = mode;
    state.ghRepo = repo;
    state.ghToken = ghTok;
    if (rawUrl) state.serverUrl = rawUrl;
    state.pin = pin;

    localStorage.setItem(LS_MODE, mode);
    localStorage.setItem(LS_GH_REPO, repo);
    localStorage.setItem(LS_GH_TOKEN, ghTok);
    if (rawUrl) localStorage.setItem(LS_URL, rawUrl);
    localStorage.setItem(LS_PIN, pin);

    if (typeof window.AndroidBridge !== "undefined") {
      try {
        if (rawUrl) window.AndroidBridge.saveServerConfig(rawUrl, pin);
        if (window.AndroidBridge.saveCloudConfig) {
          window.AndroidBridge.saveCloudConfig(mode, repo, ghTok);
        }
      } catch (_) {}
    }

    statusEl.textContent = "Connecting…";
    await refreshAll(false);
    if (state.connected) {
      closeModal("modal-connect");
      toast(state.activeBackend === "cloud" ? "Connected to 24/7 Cloud Mode!" : "Connected to PC Live Server!");
    } else {
      statusEl.textContent = "Could not connect yet — check your Repo / URL settings.";
    }
  };

  // Event bindings
  document.querySelectorAll("[data-tab]").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  document.querySelectorAll("#uploads-filters .chip").forEach((chip) => {
    chip.addEventListener("click", () => {
      state.uploadFilter = chip.dataset.filter;
      document.querySelectorAll("#uploads-filters .chip").forEach((c) => c.classList.toggle("active", c === chip));
      renderUploads();
    });
  });

  // Boot + Live Polling (every 5s on LAN, every 15s on Cloud so GitHub API rate limits stay untouched!)
  initConnectionConfig();
  refreshAll(false);
  setInterval(() => {
    if (document.hidden) return;
    state.tickCounter += 1;
    if (state.activeBackend === "lan") {
      refreshAll(false);
    } else if (state.tickCounter % 3 === 0) {
      refreshAll(false);
    }
  }, 5000);
})();
