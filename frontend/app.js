/* Colab Station 前端交互控制器 */

let globalState = {
  overview: null,
  settings: null,
  presets: [],
  forwardPresets: [],
  installPollTimer: null,
  provisionPollTimer: null,
  autoRefreshTimer: null,
  metricsTimer: null,
  syncWatcherTimer: null,
  eventSource: null,
  announcedProvisionKeys: new Set(),
  handledProvisionFinishes: new Set(),
  refreshing: null,
  initialReady: false,
  didAutoRouteUnauth: false,
  lastStateRevision: null,
  lastRefreshAt: null,
  detectedTunnelUrl: null,
  probingDrive: new Set(),
  probingMetrics: new Set(),
  metricsPaused: new Set(),
  runtimeMetrics: {},
  provisionLogHeights: {},
  busyActions: new Map(),
  installingComponent: "",
  activeLocalScript: null,
  localScriptModal: { info: null, values: {}, editId: "", discovered: [] },
  installPollErrors: 0,
  provisionPollErrors: 0,
  sseReconnectTimer: null,
  pendingForwards: [],
};

const AUTO_REFRESH_MS = 60000;
const METRICS_POLL_MS = 5000;
const MAX_CONSOLE_CHARS = 300000;
const LS_AUTO_REFRESH = "colab_station_auto_refresh";
const LS_LAST_TAB = "colab_station_last_tab";

/* ==================== 基础工具 ==================== */

function getApiToken() {
  const meta = document.querySelector('meta[name="colab-station-token"]');
  return meta ? String(meta.getAttribute("content") || "").trim() : "";
}

async function api(path, method = "GET", body = null, timeoutMs = 90000) {
  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), timeoutMs);
  const headers = { "X-Colab-Source": "ui" };
  const apiToken = getApiToken();
  if (apiToken) headers["X-Colab-Token"] = apiToken;
  const opts = { method, headers, signal: controller.signal };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  let resp;
  try {
    resp = await fetch(path, opts);
  } catch (err) {
    if (err && err.name === "AbortError") {
      throw new Error("本地服务请求超时，请检查后端状态后重试");
    }
    throw err;
  } finally {
    clearTimeout(timer);
  }
  const data = await resp.json().catch(() => ({}));
  if (!resp.ok) {
    let msg = `请求失败 (${resp.status})`;
    if (typeof data.detail === "string" && data.detail) {
      msg = data.detail;
    } else if (Array.isArray(data.detail)) {
      msg = data.detail
        .map((item) => {
          if (typeof item === "string") return item;
          const loc = Array.isArray(item.loc) ? item.loc.slice(1).join(".") : "";
          return loc ? `${loc}: ${item.msg || JSON.stringify(item)}` : item.msg || JSON.stringify(item);
        })
        .join("; ");
    } else if (data.detail && typeof data.detail === "object") {
      msg = JSON.stringify(data.detail);
    }
    throw new Error(msg);
  }
  return data.data;
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;")
    .replaceAll("'", "&#39;");
}

/** 生成可安全嵌入 HTML 属性内联事件的 JS 字符串字面量 */
function jsArg(value) {
  return escapeHtml(JSON.stringify(String(value ?? "")));
}

/** 生成 SVG 图标（引用 index.html 中的 symbol） */
function icon(name, cls = "") {
  return `<svg class="ic ${cls}"><use href="#i-${name}"/></svg>`;
}

function emptyState(iconName, title, desc = "", actionHtml = "") {
  return `
    <div class="empty-state">
      <div class="empty-icon">${icon(iconName)}</div>
      ${title ? `<strong>${title}</strong>` : ""}
      ${desc ? `<div>${desc}</div>` : ""}
      ${actionHtml}
    </div>`;
}

const TOAST_ICONS = { ok: "check-circle", err: "x-circle", warn: "alert", info: "info" };

function toast(msg, type = "ok") {
  const container = document.getElementById("toast-container");
  const kind = TOAST_ICONS[type] ? type : "ok";
  const dur = kind === "err" ? 6500 : 4200;
  while (container.children.length >= 5) container.firstElementChild.remove();

  const el = document.createElement("div");
  el.className = `toast toast-${kind}`;
  el.style.setProperty("--dur", `${dur}ms`);
  el.innerHTML = `${icon(TOAST_ICONS[kind])}<div class="toast-msg"></div><button class="toast-close" title="关闭">${icon("x", "ic-sm")}</button>`;
  el.querySelector(".toast-msg").textContent = msg;

  const dismiss = () => {
    if (el.classList.contains("leaving")) return;
    el.classList.add("leaving");
    setTimeout(() => el.remove(), 200);
  };
  el.querySelector(".toast-close").addEventListener("click", dismiss);
  container.appendChild(el);
  setTimeout(dismiss, dur);
}

/** 将按钮切换为加载态（首个图标替换为旋转 loader） */
function setBusy(btn, busy, busyLabel = "") {
  if (!btn) return;
  if (busy) {
    if (btn.dataset.busy === "1") return;
    btn.dataset.busy = "1";
    btn.dataset.html = btn.innerHTML;
    btn.disabled = true;
    btn.classList.add("is-busy");
    if (busyLabel) {
      btn.innerHTML = `${icon("loader", "spin")}${escapeHtml(busyLabel)}`;
    } else {
      const svg = btn.querySelector("svg.ic");
      if (svg) svg.outerHTML = icon("loader", "spin");
      else btn.insertAdjacentHTML("afterbegin", icon("loader", "spin"));
    }
  } else {
    if (btn.dataset.busy !== "1") return;
    btn.innerHTML = btn.dataset.html || btn.innerHTML;
    btn.disabled = false;
    btn.classList.remove("is-busy");
    delete btn.dataset.busy;
    delete btn.dataset.html;
  }
}

async function withBusy(btn, fn, busyLabel = "") {
  if (btn && (btn.dataset.busy === "1" || btn.disabled)) return undefined;
  setBusy(btn, true, busyLabel);
  try {
    return await fn();
  } finally {
    setBusy(btn, false);
  }
}

/** 跨 DOM 重绘持久化的异步按钮防重入锁（支持整卡联动锁定） */
async function withBusyKey(key, btn, fn, busyLabel = "", rerenderCard = false) {
  if (key && globalState.busyActions.has(key)) return undefined;
  if (btn && (btn.dataset.busy === "1" || btn.disabled)) return undefined;
  if (key) globalState.busyActions.set(key, busyLabel || "处理中...");
  if (rerenderCard && globalState.overview) {
    renderOverview(globalState.overview);
  } else {
    setBusy(btn, true, busyLabel);
  }
  try {
    return await fn();
  } finally {
    if (key) globalState.busyActions.delete(key);
    setBusy(btn, false);
    if ((rerenderCard || (btn && !document.body.contains(btn))) && globalState.overview) {
      renderOverview(globalState.overview);
    }
  }
}

function syncMissingAccountBannerAction(activeTab) {
  const btn = document.getElementById("btn-banner-goto-accounts");
  if (!btn) return;
  const tab = activeTab || document.querySelector(".nav-item.active")?.dataset.tab || "runtimes";
  btn.textContent = tab === "accounts" ? "+ 添加 Google 账号" : "前往账号授权 →";
}

function handleMissingAccountAction() {
  const activeTab = document.querySelector(".nav-item.active")?.dataset.tab;
  if (activeTab === "accounts") {
    document.getElementById("btn-add-account")?.click();
    return;
  }
  switchTab("accounts");
}

function switchTab(tabName) {
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
  syncMissingAccountBannerAction(tabName);
  try {
    localStorage.setItem(LS_LAST_TAB, tabName);
  } catch {}
  const main = document.querySelector(".main");
  if (main) main.scrollTop = 0;
  if (tabName === "runtimes" && typeof pollAllRuntimeMetrics === "function") {
    pollAllRuntimeMetrics(false);
  }
}

/* ==================== 弹窗 ==================== */

let confirmResolver = null;
let promptResolver = null;

function anyModalOpen() {
  return Boolean(document.querySelector(".modal:not(.hidden)"));
}

function openModal(id) {
  const modal = document.getElementById(id);
  if (!modal) return;
  modal.classList.remove("hidden");
  setTimeout(() => {
    const first = modal.querySelector(
      "input:not([type=hidden]):not([readonly]):not([type=checkbox]):not([type=file]), textarea"
    );
    if (first) first.focus();
  }, 30);
}

function closeModals() {
  if (typeof closeActiveCustomSelect === "function") closeActiveCustomSelect();
  document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
  if (confirmResolver) confirmResolver(false);
  if (promptResolver) promptResolver(null);
}

/** 替代原生 confirm()，返回 Promise<boolean> */
function confirmDialog({ title = "确认操作", message = "", okText = "确定", danger = false } = {}) {
  return new Promise((resolve) => {
    if (confirmResolver) confirmResolver(false);
    const modal = document.getElementById("modal-confirm");
    document.getElementById("confirm-title").textContent = title;
    document.getElementById("confirm-message").textContent = message;
    const okBtn = document.getElementById("confirm-ok");
    okBtn.textContent = okText;
    okBtn.className = `btn ${danger ? "btn-danger-solid" : "btn-primary"}`;
    const iconBox = document.getElementById("confirm-icon");
    iconBox.className = `confirm-icon ${danger ? "is-danger" : ""}`;
    iconBox.innerHTML = icon(danger ? "alert" : "info");
    modal.classList.remove("hidden");
    setTimeout(() => (danger ? document.getElementById("confirm-cancel") : okBtn).focus(), 30);
    confirmResolver = (val) => {
      confirmResolver = null;
      modal.classList.add("hidden");
      resolve(val);
    };
  });
}

/** 替代原生 prompt()，返回 Promise<string|null> */
function promptDialog({ title = "请输入", label = "", placeholder = "", value = "", okText = "确定" } = {}) {
  return new Promise((resolve) => {
    if (promptResolver) promptResolver(null);
    const modal = document.getElementById("modal-prompt");
    const input = document.getElementById("prompt-input");
    document.getElementById("prompt-title").textContent = title;
    document.getElementById("prompt-label").textContent = label;
    document.getElementById("prompt-ok").textContent = okText;
    input.placeholder = placeholder;
    input.value = value;
    modal.classList.remove("hidden");
    setTimeout(() => input.focus(), 30);
    promptResolver = (val) => {
      promptResolver = null;
      modal.classList.add("hidden");
      resolve(val);
    };
  });
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制到剪贴板", "info");
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    toast("已复制到剪贴板", "info");
  }
}

/* ==================== 主题切换（深色 / 浅色） ==================== */

function applyTheme(theme) {
  const mode = theme === "dark" ? "dark" : "light";
  document.documentElement.setAttribute("data-theme", mode);
  try {
    localStorage.setItem("colab_station_theme", mode);
  } catch {}
  const btn = document.getElementById("btn-theme-toggle");
  if (btn) {
    btn.innerHTML = mode === "light" ? `${icon("moon")}<span>深色</span>` : `${icon("sun")}<span>浅色</span>`;
    btn.title = mode === "light" ? "切换深色模式" : "切换浅色模式";
  }
}

async function toggleTheme() {
  const current = document.documentElement.getAttribute("data-theme") === "dark" ? "dark" : "light";
  const next = current === "light" ? "dark" : "light";
  applyTheme(next);
  try {
    await api("/api/settings", "POST", { updates: { theme: next } });
  } catch {}
}

/* ==================== 全局刷新与渲染 ==================== */

function updateLastRefreshText() {
  const el = document.getElementById("last-refresh-text");
  if (!el) return;
  if (!globalState.lastRefreshAt) {
    el.textContent = "尚未刷新";
    return;
  }
  const t = globalState.lastRefreshAt;
  el.textContent = `更新于 ${t.toLocaleTimeString("zh-CN", { hour12: false })}`;
}

function getAuthLockReason() {
  if (!globalState.overview) return "";
  if (!globalState.overview.env?.colab_installed) return "请先安装 google-colab-cli";
  if (!(globalState.overview.accounts || []).length) return "请先登录 Google 账号";
  return "";
}

function applyAuthLockState() {
  if (!globalState.overview) return;
  const reason = getAuthLockReason();
  ["btn-unassign-all", "btn-open-new-modal", "btn-exec-sync"].forEach((id) => {
    const btn = document.getElementById(id);
    if (!btn || btn.classList.contains("is-syncing") || btn.dataset.busy === "1") return;
    btn.disabled = Boolean(reason);
    if (reason) {
      btn.title = reason;
    } else if (btn.title === "请先安装 google-colab-cli" || btn.title === "请先登录 Google 账号" || btn.title === "正在同步登录与运行时状态...") {
      btn.removeAttribute("title");
    }
  });
}

function setHeaderActionsSyncing(syncing) {
  ["btn-unassign-all", "btn-open-new-modal"].forEach((id) => {
    const btn = document.getElementById(id);
    if (!btn) return;
    if (syncing) {
      btn.classList.add("is-syncing");
      btn.setAttribute("aria-busy", "true");
      btn.title = "正在同步 CLI 与运行时选项...";
      setBusy(btn, true);
    } else {
      btn.classList.remove("is-syncing");
      btn.removeAttribute("aria-busy");
      btn.removeAttribute("title");
      setBusy(btn, false);
    }
  });
  if (!syncing) {
    applyAuthLockState();
  }
}

function isAuthorizedAccount(acc) {
  if (!acc) return false;
  const colabAuth = String(acc.colab_auth || "").trim().toLowerCase();
  const email = String(acc.email || "").trim();
  if (colabAuth && !colabAuth.startsWith("missing")) return true;
  return Boolean(email && email !== "-" && email.includes("@"));
}

function syncEnvAuthCardFromAccounts(accounts) {
  if (!globalState.overview) return;
  const list = Array.isArray(accounts) ? accounts : [];
  const authed = list.filter(isAuthorizedAccount);
  const activeAcc = authed.find((a) => a.active) || authed[0] || null;
  const env = globalState.overview.env || (globalState.overview.env = {});
  if (activeAcc) {
    env.accounts_configured = true;
    const email = String(activeAcc.email || "").trim();
    const label = email && email !== "-" ? `${email} (${activeAcc.name})` : activeAcc.name;
    env.account_summary = `活跃账号: ${label}`;
  } else {
    env.accounts_configured = false;
    env.account_summary = list.length
      ? `已添加 ${list.length} 个账号，但尚未完成授权`
      : "请添加并授权 Google 账号后使用云端算力";
  }
  renderEnvChecks(env);
}

function refreshOverviewBackground(forceEnv = false) {
  if (globalState.refreshing) {
    globalState.refreshing
      .catch(() => {})
      .finally(() => {
        refreshOverview(false, forceEnv).catch(() => {});
      });
    return;
  }
  refreshOverview(false, forceEnv).catch(() => {});
}

async function refreshOverview(showToast = false, forceEnv = false) {
  if (globalState.refreshing) return globalState.refreshing;
  const btn = document.getElementById("btn-global-refresh");
  const lockHeader = !globalState.initialReady || forceEnv;
  setBusy(btn, true);
  if (lockHeader) setHeaderActionsSyncing(true);
  globalState.refreshing = (async () => {
    try {
      const q = forceEnv ? "?force=true" : "";
      const data = await api(`/api/overview${q}`);
      globalState.overview = data;
      if (typeof data.state_revision === "number") {
        globalState.lastStateRevision = data.state_revision;
      }
      globalState.lastRefreshAt = new Date();
      updateLastRefreshText();
      renderOverview(data);
      syncEnvAuthCardFromAccounts(data.accounts || []);
      renderAccounts(data.accounts || []);
      globalState.initialReady = true;
      if (showToast) toast("全局状态已刷新");
    } catch (err) {
      toast(`刷新失败: ${err.message}`, "err");
    } finally {
      setBusy(btn, false);
      if (lockHeader) setHeaderActionsSyncing(false);
      globalState.refreshing = null;
    }
  })();
  return globalState.refreshing;
}

function connectServerEvents() {
  if (typeof EventSource === "undefined") return;
  if (globalState.eventSource) {
    try {
      globalState.eventSource.close();
    } catch {}
    globalState.eventSource = null;
  }

  const apiToken = getApiToken();
  const eventsUrl = apiToken ? `/api/events?token=${encodeURIComponent(apiToken)}` : "/api/events";
  const es = new EventSource(eventsUrl);
  globalState.eventSource = es;

  es.onerror = () => {
    if (es.readyState === EventSource.CLOSED && !globalState.sseReconnectTimer) {
      globalState.sseReconnectTimer = setTimeout(() => {
        globalState.sseReconnectTimer = null;
        if (!document.hidden) connectServerEvents();
      }, 3000);
    }
  };

  const parseMsg = (ev) => {
    try {
      return JSON.parse(ev.data);
    } catch {
      return null;
    }
  };

  es.addEventListener("connected", (ev) => {
    const msg = parseMsg(ev);
    const d = msg?.data || {};
    if (d.provision) {
      renderProvisionBox(d.provision);
      const tasks = extractProvisionTasks(d.provision);
      if (tasks.some((t) => t.running) && !globalState.provisionPollTimer) {
        globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
      }
    }
    if (
      typeof d.state_revision === "number" &&
      globalState.lastStateRevision !== null &&
      d.state_revision !== globalState.lastStateRevision &&
      !globalState.refreshing
    ) {
      globalState.lastStateRevision = d.state_revision;
      refreshOverview(false, false);
    }
  });

  es.addEventListener("provision", (ev) => {
    const msg = parseMsg(ev);
    if (!msg || !msg.data) return;
    handleProvisionStateUpdate(msg.data, msg.source || "cli");
  });

  es.addEventListener("state_changed", (ev) => {
    const msg = parseMsg(ev);
    if (!msg || !msg.data) return;
    const d = msg.data;
    if (typeof d.state_revision === "number") {
      globalState.lastStateRevision = d.state_revision;
    }
    if (msg.source === "ui") return;

    if (d.message) {
      toast(`[CLI] ${d.message}`);
    }
    if ((d.action === "drive_mount" || d.action === "drive_unmount") && d.session_name) {
      updateCachedDriveState(d.session_name, Boolean(d.mounted));
      return;
    }
    if (d.action === "forward_preset_save" || d.action === "forward_preset_delete") {
      loadSettingsUI();
      return;
    }
    refreshOverview(false, Boolean(d.force_env));
  });

  es.addEventListener("metrics_updated", (ev) => {
    const msg = parseMsg(ev);
    const d = msg?.data;
    if (!d || !d.session_name || !d.metrics) return;
    globalState.runtimeMetrics[d.session_name] = {
      data: d.metrics,
      error: "",
      updatedAt: new Date().toLocaleTimeString("zh-CN", { hour12: false }),
    };
    patchRuntimeMetricsDom(d.session_name);
  });

  es.addEventListener("exec_started", (ev) => {
    const msg = parseMsg(ev);
    if (!msg || msg.source === "ui" || !msg.data) return;
    const { session_name: sn, language, code } = msg.data;
    const sel = document.getElementById("console-session-select");
    if (sel && sn && Array.from(sel.options).some((o) => o.value === sn)) sel.value = sn;
    const langEl = document.getElementById("console-lang");
    if (langEl && language) langEl.value = language;
    const codeEl = document.getElementById("console-code");
    if (codeEl && typeof code === "string") codeEl.value = code;
    const outEl = document.getElementById("console-output");
    if (outEl) {
      prepareConsoleOutputForCommand(outEl, sn, `CLI · ${language || "bash"}`, code || "");
      outEl.textContent += `[CLI 执行中] 正在向 [${sn}] 投递 ${language || "bash"} 代码...\n`;
      outEl.scrollTop = outEl.scrollHeight;
    }
    setConsoleStatus("run", "CLI 执行中", `${sn} — ${language || "bash"}`);
    toast(`[CLI] 正在 [${sn}] 执行远端指令...`, "info");
  });

  es.addEventListener("exec_finished", (ev) => {
    const msg = parseMsg(ev);
    if (!msg || msg.source === "ui" || !msg.data) return;
    const { session_name: sn, language, result, error } = msg.data;
    const outEl = document.getElementById("console-output");
    if (error) {
      if (outEl) {
        outEl.textContent += `[CLI 执行异常]\n${error}\n`;
        outEl.scrollTop = outEl.scrollHeight;
      }
      setConsoleStatus("err", "执行失败", `${sn} — ${language || "bash"}`);
      toast(`[CLI] 指令执行失败: ${error}`, "err");
      return;
    }
    if (result) {
      const footer = `\n=== [CLI] ${result.ok ? "执行成功" : "执行失败"} (耗时 ${result.elapsed_sec}s, 尝试 ${result.attempts} 次) ===\n`;
      if (outEl) {
        outEl.textContent += (result.stdout || "") + (result.stderr ? `\n[STDERR]\n${result.stderr}` : "") + footer;
        outEl.scrollTop = outEl.scrollHeight;
      }
      setConsoleStatus(result.ok ? "ok" : "err", result.ok ? `成功 · ${result.elapsed_sec}s` : "执行失败", `${sn} — ${language || "bash"}`);
      if (result.detected_tunnel_url) setDetectedTunnel(result.detected_tunnel_url);
      toast(`[CLI] [${sn}] 指令执行${result.ok ? "完成" : "失败"}`, result.ok ? "ok" : "warn");
    }
  });
}

async function checkExternalServerSync() {
  if (!globalState.initialReady || document.hidden || globalState.refreshing || globalState.provisionPollTimer) return;
  try {
    const snap = await api("/api/runtimes/provision-status");
    const tasks = extractProvisionTasks(snap);
    if (tasks.some((t) => t.running)) {
      renderProvisionBox(snap);
      if (!globalState.provisionPollTimer) {
        globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
      }
      return;
    }
    if (
      snap &&
      typeof snap.state_revision === "number" &&
      globalState.lastStateRevision !== null &&
      snap.state_revision !== globalState.lastStateRevision
    ) {
      globalState.lastStateRevision = snap.state_revision;
      await refreshOverview(false, false);
    }
  } catch {}
}

function setupAutoRefresh(enabled) {
  if (globalState.autoRefreshTimer) {
    clearInterval(globalState.autoRefreshTimer);
    globalState.autoRefreshTimer = null;
  }
  try {
    localStorage.setItem(LS_AUTO_REFRESH, enabled ? "1" : "0");
  } catch {}
  if (!enabled) return;
  globalState.autoRefreshTimer = setInterval(() => {
    if (document.hidden || anyModalOpen() || globalState.refreshing) return;
    refreshOverview(false, false);
  }, AUTO_REFRESH_MS);
}

function gpuInfo(hardware) {
  const h = String(hardware || "").toUpperCase();
  if (h.includes("H100")) return { cls: "g-h100", short: "H100" };
  if (h.includes("A100")) return { cls: "g-a100", short: "A100" };
  if (h.includes("G4") || h.includes("RTX")) return { cls: "g-g4", short: "G4" };
  if (h.includes("L4")) return { cls: "g-l4", short: "L4" };
  if (h.includes("T4")) return { cls: "g-t4", short: "T4" };
  if (h.includes("TPU")) return { cls: "g-a100", short: "TPU" };
  if (!h || h.includes("CPU") || h.includes("NONE")) return { cls: "g-cpu", short: "CPU" };
  return { cls: "", short: h.slice(0, 4) };
}

function statusClass(status) {
  const s = String(status || "").toUpperCase();
  if (["ONLINE", "RUNNING", "READY", "CONNECTED"].some((k) => s.includes(k))) return "is-ok";
  if (["PEND", "START", "CREAT", "ALLOC", "BOOT"].some((k) => s.includes(k))) return "is-warn";
  if (["ERR", "FAIL", "DEAD", "OFFLINE", "STOP"].some((k) => s.includes(k))) return "is-err";
  return "";
}

function renderOverview(data) {
  const env = data.env || {};
  const usage = data.usage || {};
  const accounts = data.accounts || [];
  const runtimes = data.runtimes || [];
  const forwards = data.forwards || [];

  const pill = document.getElementById("cli-pill");
  const cliBanner = document.getElementById("missing-cli-banner");
  const accBanner = document.getElementById("missing-account-banner");
  if (env.colab_installed) {
    pill.textContent = `colab v${env.colab_version || "?"} 已就绪`;
    pill.className = "pill pill-ok";
    cliBanner.classList.add("hidden");
  } else {
    pill.textContent = "未安装 colab CLI";
    pill.className = "pill pill-err";
    cliBanner.classList.remove("hidden");
  }
  if (accBanner) {
    if (env.colab_installed && !accounts.length) {
      accBanner.classList.remove("hidden");
      syncMissingAccountBannerAction();
    } else {
      accBanner.classList.add("hidden");
    }
  }
  const errBanner = document.getElementById("overview-errors-banner");
  const errText = document.getElementById("overview-errors-text");
  const errs = Array.isArray(data.errors) ? data.errors.filter(Boolean) : [];
  if (errBanner && errText) {
    if (errs.length) {
      errText.textContent = errs.join("；");
      errBanner.classList.remove("hidden");
    } else {
      errText.textContent = "";
      errBanner.classList.add("hidden");
    }
  }

  const activeAcc = accounts.find((a) => a.active) || accounts[0];
  document.getElementById("kpi-account").textContent = activeAcc ? activeAcc.name : "未登录";
  document.getElementById("kpi-email").textContent = activeAcc ? activeAcc.email : "请前往「账号与设置」登录";
  document.getElementById("kpi-balance").textContent =
    usage.balance_cu != null ? `${usage.balance_cu.toFixed(2)} CU` : "--";
  const balSub = document.getElementById("kpi-balance-sub");
  if (balSub) {
    if (usage.balance_cu != null && usage.usage_rate_hr > 0) {
      const hrs = usage.balance_cu / usage.usage_rate_hr;
      balSub.textContent = `按当前速率约可用 ${hrs >= 100 ? Math.round(hrs) : hrs.toFixed(1)} 小时`;
    } else {
      balSub.textContent = "Google Colab Compute Units";
    }
  }
  document.getElementById("kpi-rate").textContent =
    usage.usage_rate_hr != null ? `${usage.usage_rate_hr.toFixed(2)} /hr` : "--";
  document.getElementById("kpi-assignments").textContent = `活跃分配数: ${usage.active_assignments ?? "--"}`;
  if (typeof window.renderHardwareOptionsFromOverview === "function") {
    window.renderHardwareOptionsFromOverview();
  }
  document.getElementById("kpi-cli").textContent = env.colab_installed ? `v${env.colab_version}` : "未安装";
  document.getElementById("kpi-ssh").textContent =
    `SSH: ${env.ssh_installed ? "已就绪" : "缺失"} · 密钥: ${env.ssh_key_exists ? "正常" : "缺失"}`;

  if (data.provision) {
    const tasks = extractProvisionTasks(data.provision);
    tasks.forEach((t) => {
      if (!t.running && t.task_id) {
        globalState.handledProvisionFinishes.add(`${t.task_id}:${t.finished_seq ?? 0}:${t.status}`);
      }
    });
    renderProvisionBox(data.provision);
    if (tasks.some((t) => t.running) && !globalState.provisionPollTimer) {
      globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
    }
  }

  document.getElementById("runtime-count-badge").textContent = `${runtimes.length} 台`;
  const navCount = document.getElementById("nav-runtime-count");
  if (navCount) navCount.textContent = String(runtimes.length);

  const listEl = document.getElementById("runtimes-list");
  if (!runtimes.length) {
    if (!env.colab_installed) {
      listEl.innerHTML = emptyState(
        "wrench",
        "尚未安装 google-colab-cli",
        "请先前往「CLI 检测与安装」完成环境配置后再管理或启动运行时。",
        `<button class="btn btn-primary btn-sm" onclick="switchTab('setup')">${icon("wrench")}前往一键安装</button>`
      );
    } else if (!accounts.length) {
      listEl.innerHTML = emptyState(
        "user",
        "请先登录 Google 账号",
        "添加并授权 Google 账号后，即可启动运行时实例、连接 SSH 终端、挂载云盘与端口转发。",
        `<button class="btn btn-primary btn-sm" onclick="switchTab('accounts')">${icon("user-plus")}前往账号授权</button>`
      );
    } else {
      listEl.innerHTML = emptyState(
        "server",
        "当前没有运行中的 Colab 实例",
        "申请一台 GPU / CPU 运行时后，即可在此一键连接 SSH 终端、控制台、云盘挂载与端口转发。",
        `<button class="btn btn-primary btn-sm" onclick="document.getElementById('btn-open-new-modal').click()">${icon("plus")}启动新运行时</button>`
      );
    }
  } else {
    listEl.innerHTML = runtimes.map((rt) => renderRuntimeCard(rt)).join("");
    probeMissingDriveStatus(runtimes);
  }
  syncMetricsPollingForRuntimes(runtimes);

  renderForwardsList(forwards);

  const sel = document.getElementById("console-session-select");
  const prev = sel.value;
  const named = runtimes.filter((r) => r.adopted && r.session_name);
  const authLock = getAuthLockReason();
  if (authLock) {
    sel.innerHTML = `<option value="">${escapeHtml(authLock)}</option>`;
    sel.disabled = true;
  } else if (!named.length) {
    sel.innerHTML = `<option value="">无可用已命名运行时</option>`;
    sel.disabled = false;
  } else {
    sel.innerHTML = named
      .map(
        (r) =>
          `<option value="${escapeHtml(r.session_name)}">${escapeHtml(r.session_name)} · ${escapeHtml(r.hardware)} · ${escapeHtml(r.endpoint)}</option>`
      )
      .join("");
    sel.disabled = false;
    if (prev && named.some((r) => r.session_name === prev)) {
      sel.value = prev;
    }
  }

  applyAuthLockState();

  if (!globalState.didAutoRouteUnauth) {
    globalState.didAutoRouteUnauth = true;
    if (env.colab_installed && !accounts.length) {
      switchTab("accounts");
    }
  }
}

function renderForwardsList(serverForwards = null) {
  const realForwards = Array.isArray(serverForwards)
    ? serverForwards
    : (globalState.overview && Array.isArray(globalState.overview.forwards) ? globalState.overview.forwards : []);
  const realPorts = new Set(realForwards.map((f) => Number(f.local_port)));
  const pending = (globalState.pendingForwards || []).filter((p) => !realPorts.has(Number(p.local_port)));
  const allForwards = [...pending, ...realForwards];

  const fwBadge = document.getElementById("forward-count-badge");
  if (fwBadge) {
    fwBadge.textContent = pending.length
      ? `${allForwards.length} 条（${pending.length} 创建中）`
      : `${allForwards.length} 条`;
  }
  const fwEl = document.getElementById("forwards-list");
  if (!fwEl) return;
  if (!allForwards.length) {
    fwEl.innerHTML = emptyState(
      "plug",
      "",
      "暂无端口转发。在运行时卡片点击「转发端口」即可将远端服务映射到本地 127.0.0.1。"
    );
  } else {
    fwEl.innerHTML = allForwards.map((fw) => renderForwardCard(fw)).join("");
  }
}

function renderForwardCard(fw) {
  if (fw.pending) {
    return `
      <div class="runtime-card" style="border-style:dashed;opacity:0.92;">
        <div class="runtime-card-top">
          <div class="runtime-main">
            <div class="gpu-chip g-cpu">${icon("plug", "ic-lg")}</div>
            <div>
              <div class="runtime-title">
                <span>${escapeHtml(fw.local_url)}</span>
                <span class="muted" style="font-weight:500;">→ ${escapeHtml(fw.session_name)} :${escapeHtml(fw.remote_port)}</span>
              </div>
              <div class="runtime-sub">本机端口 ${escapeHtml(fw.local_port)} · 远端端口 ${escapeHtml(fw.remote_port)} · 正在建立 SSH 隧道，请稍候...</div>
            </div>
          </div>
          <div class="btn-group">
            <span class="status-dot is-warn"><span class="spinner" style="width:11px;height:11px;border-width:2px;margin-right:4px;vertical-align:-1px;"></span>创建中...</span>
            <button class="btn btn-sm btn-secondary" disabled>${icon("external")}打开</button>
            <button class="btn btn-sm btn-secondary" disabled>${icon("copy")}复制</button>
          </div>
        </div>
      </div>`;
  }
  const state = fw.listening ? "is-ok" : fw.alive ? "is-warn" : "is-err";
  const stateText = fw.listening ? "监听中" : fw.alive ? "连接中" : "已断开";
  const modeTag = fw.transport === "asyncssh" ? " · 单层直连" : "";
  return `
    <div class="runtime-card">
      <div class="runtime-card-top">
        <div class="runtime-main">
          <div class="gpu-chip g-cpu">${icon("plug", "ic-lg")}</div>
          <div>
            <div class="runtime-title">
              <span>${escapeHtml(fw.local_url)}</span>
              <span class="muted" style="font-weight:500;">→ ${escapeHtml(fw.session_name)} :${escapeHtml(fw.remote_port)}</span>
            </div>
            <div class="runtime-sub">本机端口 ${escapeHtml(fw.local_port)} · 远端端口 ${escapeHtml(fw.remote_port)}${modeTag}</div>
          </div>
        </div>
        <div class="btn-group">
          <span class="status-dot ${state}">${stateText}</span>
          <button class="btn btn-sm btn-secondary" onclick="openForwardUrl(${Number(fw.local_port)})">${icon("external")}打开</button>
          <button class="btn btn-sm btn-secondary" onclick="copyText(${jsArg(fw.local_url)})">${icon("copy")}复制</button>
          <button class="btn btn-sm btn-danger" onclick="stopForward(${Number(fw.local_port)}, this)">${icon("x")}关闭转发</button>
        </div>
      </div>
      ${fw.last_error ? `<div class="runtime-note" style="color:var(--danger);margin-top:10px;">${icon("alert", "ic-sm")}错误: ${escapeHtml(fw.last_error)}</div>` : ""}
    </div>`;
}

function metricToneClass(pct) {
  const n = Number(pct);
  if (!Number.isFinite(n)) return "";
  if (n >= 85) return "is-err";
  if (n >= 60) return "is-warn";
  return "";
}

function compactMetricError(raw) {
  const s = String(raw || "")
    .replace(/[╭╮╰╯│┃─━┌┐└┘├┤┬┴┼]+/g, " ")
    .replace(/\s+/g, " ")
    .trim();
  if (!s) return "采样失败";
  const m = s.match(/([A-Za-z_][A-Za-z0-9_.]*(?:Error|Exception|Exit|Timeout)\s*:[^]*)$/);
  const text = m ? m[1].trim() : s;
  return text.length > 96 ? `${text.slice(0, 93)}...` : text;
}

function formatGpuSummary(gpu, hasData = false) {
  if (!hasData) {
    return {
      pctText: "--",
      pct: 0,
      hasGpu: false,
      subText: "等待连接采样",
      vramPct: 0,
      vramText: "",
    };
  }
  if (!gpu || !gpu.available || !Array.isArray(gpu.items) || !gpu.items.length) {
    return {
      pctText: "--",
      pct: 0,
      hasGpu: false,
      subText: "当前为 CPU / TPU 运行环境",
      vramPct: 0,
      vramText: "",
    };
  }
  const primary = gpu.items[0];
  const count = gpu.items.length;
  const pct = Number(primary.util_pct || 0);
  const usedGb = (Number(primary.mem_used_mb || 0) / 1024).toFixed(1);
  const totalGb = (Number(primary.mem_total_mb || 0) / 1024).toFixed(1);
  const vramPct = Number(primary.mem_pct || 0);
  const tempPart = primary.temp_c ? ` · ${Math.round(primary.temp_c)}°C` : "";
  const countPart = count > 1 ? ` ×${count}` : "";
  return {
    pctText: `${pct.toFixed(1)}%`,
    pct,
    hasGpu: true,
    subText: `${primary.name || "GPU"}${countPart}${tempPart}`,
    vramPct,
    vramText: `显存 ${usedGb} / ${totalGb} GB (${vramPct.toFixed(1)}%)`,
  };
}

function renderRuntimeMetricsInner(sn) {
  const entry = globalState.runtimeMetrics[sn] || {};
  const data = entry.data || null;
  const loading = globalState.probingMetrics.has(sn);
  const paused = globalState.metricsPaused.has(sn);
  const err = entry.error || "";
  const a = jsArg(sn);

  let statusText = "等待首次采样...";
  let statusCls = "metrics-sub";
  if (err && !data) {
    statusText = `采样失败: ${compactMetricError(err)}`;
    statusCls = "metrics-sub is-err";
  } else if (err && data && entry.updatedAt) {
    statusText = `上次 ${entry.updatedAt} · 刷新异常`;
    statusCls = "metrics-sub is-err";
  } else if (data && entry.updatedAt) {
    statusText = `${paused ? "已暂停 · " : "5s 实时 · "}更新于 ${entry.updatedAt}`;
  } else if (loading) {
    statusText = "正在采集负载数据...";
  } else if (paused) {
    statusText = "实时监控已暂停";
  }

  const cpuPct = data?.cpu?.percent;
  const cpuTone = metricToneClass(cpuPct);
  const cpuVal = cpuPct != null ? `${Number(cpuPct).toFixed(1)}%` : "--";
  const cpuWidth = cpuPct != null ? Math.max(0, Math.min(100, Number(cpuPct))) : 0;
  const cpuSub = data
    ? `${data.cpu?.cores ?? "--"} vCPU · 负载 ${data.cpu?.load_1m ?? "--"}${
        data.memory?.total_gb ? ` · 内存 ${Number(data.memory.used_gb).toFixed(1)}/${Number(data.memory.total_gb).toFixed(1)}G` : ""
      }`
    : "等待连接采样";

  const g = formatGpuSummary(data?.gpu, Boolean(data));
  const gpuTone = g.hasGpu ? metricToneClass(g.pct) : "";
  const vramTone = g.hasGpu ? metricToneClass(g.vramPct) : "";

  const diskPct = data?.disk?.percent;
  const diskTone = metricToneClass(diskPct);
  const diskVal = diskPct != null ? `${Number(diskPct).toFixed(1)}%` : "--";
  const diskWidth = diskPct != null ? Math.max(0, Math.min(100, Number(diskPct))) : 0;
  const diskSub = data?.disk?.total_gb
    ? `已用 ${Number(data.disk.used_gb).toFixed(1)} GB / ${Number(data.disk.total_gb).toFixed(1)} GB（余 ${Number(data.disk.free_gb).toFixed(1)} GB）`
    : "等待连接采样";

  return `
    <div class="metrics-head">
      <div class="metrics-title">
        ${icon("gauge")}
        <span>负载监视器</span>
        <span class="${statusCls}" title="${escapeHtml(err || statusText)}">${escapeHtml(statusText)}</span>
      </div>
      <div class="metrics-ctrl">
        <button type="button" class="metrics-toggle ${paused ? "" : "is-live"}" onclick="toggleMetricsLive(${a})" title="${paused ? "开启 5s 实时自动刷新" : "暂停自动刷新"}">
          ${icon(paused ? "play" : "pause")}<span>${paused ? "已暂停" : "实时监控"}</span>
        </button>
        <button type="button" class="btn btn-xs btn-secondary btn-icon" onclick="fetchRuntimeMetrics(${a}, true)" title="立即采样一次" ${loading ? "disabled" : ""}>
          ${icon(loading ? "loader" : "refresh", loading ? "spin" : "")}
        </button>
      </div>
    </div>
    <div class="metrics-grid">
      <div class="metric-item">
        <div class="metric-top">
          <span class="metric-name">${icon("cpu")}CPU</span>
          <span class="metric-val ${cpuTone}">${cpuVal}</span>
        </div>
        <div class="metric-bar"><div class="metric-fill ${cpuTone}" style="width: ${cpuWidth}%;"></div></div>
        <div class="metric-sub" title="${escapeHtml(cpuSub)}">${escapeHtml(cpuSub)}</div>
      </div>
      <div class="metric-item">
        <div class="metric-top">
          <span class="metric-name">${icon("activity")}GPU</span>
          <span class="metric-val ${gpuTone}">${g.pctText}</span>
        </div>
        <div class="metric-bar"><div class="metric-fill ${gpuTone}" style="width: ${g.hasGpu ? Math.max(0, Math.min(100, g.pct)) : 0}%;"></div></div>
        ${
          g.hasGpu
            ? `<div class="metric-bar is-vram" title="${escapeHtml(g.vramText)}"><div class="metric-fill ${vramTone}" style="width: ${Math.max(0, Math.min(100, g.vramPct))}%;"></div></div>
               <div class="metric-sub" title="${escapeHtml(`${g.subText} · ${g.vramText}`)}">${escapeHtml(g.vramText)} · ${escapeHtml(g.subText)}</div>`
            : `<div class="metric-sub">${escapeHtml(g.subText)}</div>`
        }
      </div>
      <div class="metric-item">
        <div class="metric-top">
          <span class="metric-name">${icon("drive")}硬盘</span>
          <span class="metric-val ${diskTone}">${diskVal}</span>
        </div>
        <div class="metric-bar"><div class="metric-fill ${diskTone}" style="width: ${diskWidth}%;"></div></div>
        <div class="metric-sub" title="${escapeHtml(diskSub)}">${escapeHtml(diskSub)}</div>
      </div>
    </div>
  `;
}

function patchRuntimeMetricsDom(sn) {
  const box = Array.from(document.querySelectorAll(".runtime-metrics")).find(
    (el) => el.dataset.metricsSession === sn
  );
  if (box) {
    box.innerHTML = renderRuntimeMetricsInner(sn);
  }
}

async function fetchRuntimeMetrics(sn, force = false) {
  if (!sn || globalState.probingMetrics.has(sn)) return;
  if (!force && globalState.metricsPaused.has(sn)) return;
  globalState.probingMetrics.add(sn);
  patchRuntimeMetricsDom(sn);
  try {
    const data = await api("/api/runtimes/metrics", "POST", { session_name: sn });
    globalState.runtimeMetrics[sn] = {
      data,
      error: "",
      updatedAt: new Date().toLocaleTimeString("zh-CN", { hour12: false }),
    };
  } catch (err) {
    const prev = globalState.runtimeMetrics[sn] || {};
    globalState.runtimeMetrics[sn] = {
      data: prev.data || null,
      error: err.message || "采样失败",
      updatedAt: prev.updatedAt || "",
    };
  } finally {
    globalState.probingMetrics.delete(sn);
    patchRuntimeMetricsDom(sn);
  }
}

function toggleMetricsLive(sn) {
  if (!sn) return;
  if (globalState.metricsPaused.has(sn)) {
    globalState.metricsPaused.delete(sn);
    patchRuntimeMetricsDom(sn);
    fetchRuntimeMetrics(sn, true);
  } else {
    globalState.metricsPaused.add(sn);
    patchRuntimeMetricsDom(sn);
  }
}

function isRuntimeMonitorActive(rt) {
  if (!rt || !rt.adopted || !rt.session_name) return false;
  const st = String(rt.status || "").toUpperCase();
  return !st || ["ONLINE", "RUNNING", "READY", "CONNECTED"].some((k) => st.includes(k));
}

function pollAllRuntimeMetrics(onlyMissing = false) {
  const runtimes = globalState.overview?.runtimes || [];
  if (!runtimes.length || document.hidden || anyModalOpen()) return;
  const onRuntimesTab = document.getElementById("tab-runtimes")?.classList.contains("active");
  if (!onRuntimesTab) return;

  for (const rt of runtimes) {
    if (!isRuntimeMonitorActive(rt)) continue;
    const sn = rt.session_name;
    if (globalState.metricsPaused.has(sn)) continue;
    if (onlyMissing && globalState.runtimeMetrics[sn]?.data) continue;
    fetchRuntimeMetrics(sn, false);
  }
}

function syncMetricsPollingForRuntimes(runtimes) {
  const aliveSet = new Set((runtimes || []).filter((r) => r.adopted && r.session_name).map((r) => r.session_name));
  for (const key of Object.keys(globalState.runtimeMetrics)) {
    if (!aliveSet.has(key)) delete globalState.runtimeMetrics[key];
  }
  for (const sn of Array.from(globalState.metricsPaused)) {
    if (!aliveSet.has(sn)) globalState.metricsPaused.delete(sn);
  }

  const hasMonitorTargets = (runtimes || []).some(isRuntimeMonitorActive);
  if (!hasMonitorTargets) {
    if (globalState.metricsTimer) {
      clearInterval(globalState.metricsTimer);
      globalState.metricsTimer = null;
    }
    return;
  }

  pollAllRuntimeMetrics(true);
  if (!globalState.metricsTimer) {
    globalState.metricsTimer = setInterval(() => pollAllRuntimeMetrics(false), METRICS_POLL_MS);
  }
}

function renderRuntimeCard(rt) {
  const sn = rt.session_name;
  const ka = rt.keepalive;
  const kaOn = Boolean(ka && ka.running);
  const driveState = rt.drive_mounted === true ? "on" : rt.drive_mounted === false ? "off" : "unknown";
  const driveBtnClass = driveState === "on" ? "btn-on" : "btn-secondary";
  const driveBtnText =
    driveState === "on" ? "云盘：已挂载" : driveState === "off" ? "云盘：未挂载" : "云盘：检测中...";
  const driveIcon = driveState === "unknown" ? icon("loader", "spin") : icon("drive");
  const kaBtnText = kaOn ? `心跳：已开启 · ${ka.ok_count || 0}` : "心跳：已关闭";
  const kaTitle = kaOn ? `防休眠心跳运行中 · 最近状态：${ka.last_status || "就绪"}` : "开启后台防休眠心跳";
  const a = jsArg(sn || "");
  const gpu = gpuInfo(rt.hardware);

  let actionsHtml = "";
  if (rt.adopted && sn) {
    const sshBusy = globalState.busyActions.get(`ssh:${sn}`);
    const driveBusy = globalState.busyActions.get(`drive:${sn}`);
    const kaBusy = globalState.busyActions.get(`keepalive:${sn}`);
    const resetBusy = globalState.busyActions.get(`reset:${sn}`);
    const clearBusy = globalState.busyActions.get(`clear:${sn}`);
    const stopBusy = globalState.busyActions.get(`stop:${sn}`);
    // 当执行第二排三个维护/危险按钮（重置、清空 /content、销毁）之一时，整卡所有按钮进入加载锁定态
    const cardLocked = Boolean(resetBusy || clearBusy || stopBusy);
    const lockAttr = cardLocked ? "disabled" : "";
    const lockCls = cardLocked ? "is-busy" : "";

    const sshDisabled = cardLocked || Boolean(sshBusy);
    const driveDisabled = cardLocked || driveState === "unknown" || Boolean(driveBusy);
    const kaDisabled = cardLocked || Boolean(kaBusy);
    const resetDisabled = cardLocked;
    const clearDisabled = cardLocked;
    const stopDisabled = cardLocked;

    actionsHtml = `
      <div class="runtime-actions-row">
        <button class="btn btn-primary ${sshBusy || cardLocked ? "is-busy" : ""}" onclick="actionOpenSsh(${a}, this)" ${sshDisabled ? "disabled" : ""}>${sshBusy || cardLocked ? icon("loader", "spin") : icon("terminal")}${escapeHtml(sshBusy || "SSH 终端")}</button>
        <button class="btn btn-secondary ${lockCls}" onclick="jumpToConsole(${a})" ${lockAttr}>${cardLocked ? icon("loader", "spin") : icon("zap")}控制台</button>
        <span class="divider"></span>
        <button class="btn ${driveBtnClass} ${driveBusy || cardLocked ? "is-busy" : ""}" onclick="toggleMountDrive(${a}, ${jsArg(driveState)}, this)" ${driveDisabled ? "disabled" : ""}>${driveBusy || cardLocked ? icon("loader", "spin") : driveIcon}${escapeHtml(driveBusy || driveBtnText)}</button>
        <button class="btn ${kaOn ? "btn-on" : "btn-secondary"} ${kaBusy || cardLocked ? "is-busy" : ""}" title="${escapeHtml(kaTitle)}" onclick="toggleKeepalive(${a}, ${kaOn ? "true" : "false"}, this)" ${kaDisabled ? "disabled" : ""}>${kaBusy || cardLocked ? icon("loader", "spin") : icon("activity")}${escapeHtml(kaBusy || kaBtnText)}</button>
        <span class="divider"></span>
        <button class="btn btn-ghost ${lockCls}" onclick="openForwardModal(${a})" ${lockAttr}>${cardLocked ? icon("loader", "spin") : icon("plug")}转发端口</button>
      </div>
      <div class="runtime-actions-row runtime-actions-row-danger">
        <button class="btn btn-secondary ${resetBusy || cardLocked ? "is-busy" : ""}" title="重启全部内核并释放显存/残留进程（保留当前 GPU 实例与文件）" onclick="actionResetRuntime(${a}, this)" ${resetDisabled ? "disabled" : ""}>${resetBusy || cardLocked ? icon("loader", "spin") : icon("refresh")}${escapeHtml(resetBusy || "重置运行时")}</button>
        <button class="btn btn-secondary ${clearBusy || cardLocked ? "is-busy" : ""}" title="先卸载 Google Drive（若已挂载），再清空 /content 下的本地文件与目录" onclick="actionClearContent(${a}, this)" ${clearDisabled ? "disabled" : ""}>${clearBusy || cardLocked ? icon("loader", "spin") : icon("trash")}${escapeHtml(clearBusy || "清空 /content")}</button>
        <span class="spacer"></span>
        <button class="btn btn-danger ${stopBusy || cardLocked ? "is-busy" : ""}" onclick="actionStopRuntime(${a}, this)" ${stopDisabled ? "disabled" : ""}>${stopBusy || cardLocked ? icon("loader", "spin") : icon("stop")}${escapeHtml(stopBusy || "销毁实例")}</button>
      </div>
    `;
  } else {
    const epArg = jsArg(rt.endpoint || "");
    const hwArg = jsArg(rt.hardware || "");
    actionsHtml = `
      <div class="runtime-actions-row">
        <div class="runtime-note">${icon("info", "ic-sm")}此为网页端或外部创建的未命名实例，接管后可使用 SSH 终端、负载监视与端口转发。</div>
        <span class="spacer"></span>
        <button class="btn btn-primary" onclick="actionAdoptExternal(${epArg}, ${hwArg}, this)">${icon("link")}接管实例</button>
      </div>
    `;
  }

  return `
    <div class="runtime-card ${rt.adopted ? "" : "is-external"}">
      <div class="runtime-card-top">
        <div class="runtime-main">
          <div class="gpu-chip ${gpu.cls}">${escapeHtml(gpu.short)}</div>
          <div style="min-width:0;">
            <div class="runtime-title">
              <span>${escapeHtml(rt.display_name)}</span>
              <span class="badge ${rt.adopted ? "badge-ok" : "badge-warn"}">${rt.adopted ? "已纳管" : "外部实例"}</span>
            </div>
            <div class="runtime-sub">
              <span>${escapeHtml(rt.hardware)} · ${escapeHtml(rt.shape)} · ${escapeHtml(rt.variant)}</span>
              <code title="点击复制 Endpoint" onclick="copyText(${jsArg(rt.endpoint)})">${escapeHtml(rt.endpoint)}</code>
            </div>
          </div>
        </div>
        <span class="status-dot ${statusClass(rt.status)}">${escapeHtml(rt.status)}</span>
      </div>
      ${rt.adopted && sn ? `<div class="runtime-metrics" data-metrics-session="${escapeHtml(sn)}">${renderRuntimeMetricsInner(sn)}</div>` : ""}
      <div class="runtime-actions">${actionsHtml}</div>
    </div>
  `;
}

function renderEnvChecks(env) {
  const grid = document.getElementById("env-checks-grid");
  const elapsed = env.elapsed_ms != null ? `检测耗时 ${env.elapsed_ms} ms` : "本地秒检";
  const elBadge = document.getElementById("env-elapsed-badge");
  if (elBadge) elBadge.textContent = elapsed;

  const colabExtMissing = Boolean(env.colab_installed && env.colab_ext_installed === false);
  const colabDetail = env.colab_path
    ? colabExtMissing
      ? `${env.colab_path}（缺少 colab-ext 多账号扩展，点击升级自动补全）`
      : env.colab_path
    : "未找到 colab.exe，安装时将自动集成 colab-ext";

  const installing = globalState.installingComponent || "";
  const isBusyComp = (comp) => installing === comp;
  const compBtn = (comp, ok, activeLabel, idleLabel, busyLabel) => {
    const busy = isBusyComp(comp);
    const disabled = Boolean(installing);
    return `<button type="button" class="btn btn-xs ${ok ? "btn-secondary" : "btn-primary"} ${busy ? "is-busy" : ""}" data-env-comp="${comp}" onclick="installEnvComponent('${comp}', this)" ${disabled ? "disabled" : ""}>${busy ? icon("loader", "spin") : icon(ok ? "arrow-up" : "download")}${busy ? busyLabel : ok ? activeLabel : idleLabel}</button>`;
  };

  // 严格按照从底层依赖到上层授权的安装顺序排列
  const cards = [
    {
      id: "uv",
      iconName: "box",
      title: "1. uv 包管理器",
      ok: env.uv_installed,
      badge: env.uv_installed ? "已就绪" : "未安装",
      detail: env.uv_version || "推荐前置安装，用于隔离管理 google-colab-cli",
      actionHtml: compBtn("uv", env.uv_installed, "升级 uv", "一键安装", "安装中..."),
    },
    {
      id: "colab",
      iconName: "terminal",
      title: "2. google-colab-cli",
      ok: Boolean(env.colab_installed && !colabExtMissing),
      badge: env.colab_installed ? `v${env.colab_version || "?"}` : "未安装",
      detail: colabDetail,
      actionHtml: compBtn("colab", Boolean(env.colab_installed && !colabExtMissing), "安装 / 升级", "一键安装", "安装中..."),
    },
    {
      id: "openssh",
      iconName: "shield",
      title: "3. Windows OpenSSH",
      ok: env.ssh_installed,
      badge: env.ssh_installed ? "已就绪" : "缺失",
      detail: env.ssh_path || "用于交互式 SSH 终端与原生端口转发",
      actionHtml: compBtn("openssh", env.ssh_installed, "安装 / 升级", "一键安装", "安装中..."),
    },
    {
      id: "sshkey",
      iconName: "key",
      title: "4. SSH 公钥",
      ok: env.ssh_key_exists,
      badge: env.ssh_key_exists ? "已存在" : "缺失",
      detail: env.ssh_pubkey_path || "尚未检测到 ~/.ssh/id_ed25519.pub，可一键生成",
      actionHtml: `<button type="button" class="btn btn-xs ${env.ssh_key_exists ? "btn-secondary" : "btn-primary"}" onclick="generateSshKeyFromCard(this)">${icon("key")}${env.ssh_key_exists ? "重新检测 / 生成" : "生成 SSH 密钥"}</button>`,
    },
    {
      id: "auth",
      iconName: "user",
      title: "5. Google 账号授权",
      ok: env.accounts_configured,
      badge: env.accounts_configured ? "已配置" : "未登录",
      detail: env.account_summary || "请添加并授权 Google 账号后使用云端算力",
      actionHtml: `<button type="button" class="btn btn-xs ${env.accounts_configured ? "btn-secondary" : "btn-primary"}" onclick="promptAddAccountFromEnv()">${icon("user-plus")}添加账号</button>`,
    },
    {
      id: "wt",
      iconName: "monitor",
      title: "6. Windows Terminal",
      ok: env.wt_installed,
      badge: env.wt_installed ? "已就绪" : "回落 PowerShell",
      detail: env.wt_path || env.shell_path || "未检测到 wt.exe 时将使用 PowerShell 新窗口",
      actionHtml: "",
    },
  ];
  grid.innerHTML = cards
    .map(
      (c) => `
    <div class="env-card ${c.ok ? "" : "is-warn"}" id="env-card-${c.id}">
      <div class="env-icon">${icon(c.iconName)}</div>
      <div class="env-body">
        <div class="env-card-title">
          <span>${escapeHtml(c.title)}</span>
          <span class="badge ${c.ok ? "badge-ok" : "badge-warn"}">${escapeHtml(c.badge)}</span>
        </div>
        <div class="env-card-detail">${escapeHtml(c.detail)}</div>
        ${c.actionHtml ? `<div class="env-card-actions">${c.actionHtml}</div>` : ""}
      </div>
    </div>
  `
    )
    .join("");
}

function renderAccounts(accounts) {
  const el = document.getElementById("accounts-list");
  if (!accounts.length) {
    el.innerHTML = emptyState("user", "尚未配置任何 Google 账号", "点击右上角「添加新 Google 账号」开始授权。");
    return;
  }
  el.innerHTML = accounts
    .map((acc) => {
      const a = jsArg(acc.name);
      const initial = escapeHtml(String(acc.name || acc.email || "?").trim().charAt(0) || "?");
      return `
    <div class="runtime-card">
      <div class="runtime-card-top">
        <div class="account-row">
          <div class="avatar ${acc.active ? "" : "is-idle"}">${initial}</div>
          <div class="account-info">
            <div class="account-name">
              ${escapeHtml(acc.name)}
              <span class="badge ${acc.active ? "badge-ok" : ""}">${acc.active ? "当前活跃" : "备用"}</span>
            </div>
            <div class="account-email">${escapeHtml(acc.email)}</div>
          </div>
        </div>
        <div class="btn-group">
          ${!acc.active ? `<button class="btn btn-sm btn-primary" onclick="switchAccount(${a}, this)">${icon("swap")}切换为此账号</button>` : ""}
          <button class="btn btn-sm btn-secondary" onclick="reloginAccount(${a}, this)">${icon("key")}重新授权</button>
          <button class="btn btn-sm btn-danger" onclick="removeAccount(${a}, ${acc.active ? "true" : "false"}, this)">${icon("trash")}删除</button>
        </div>
      </div>
      <div class="runtime-meta">
        <span class="meta-tag">Colab 认证: ${escapeHtml(acc.colab_auth)}</span>
        <span class="meta-tag">Drive 认证: ${escapeHtml(acc.drive_auth)}</span>
        <span class="meta-tag">会话: ${escapeHtml(acc.sessions_summary)}</span>
      </div>
    </div>`;
    })
    .join("");
}

/* ==================== 一键指令 CRUD & 导入导出 ==================== */

function renderPresets() {
  const box = document.getElementById("preset-buttons");
  const list = globalState.presets || [];
  if (!list.length) {
    box.innerHTML = `<span class="muted">暂无一键指令，点击上方「导入本地脚本」或「新建」添加。</span>`;
    return;
  }
  box.innerHTML = list
    .map((p, idx) => {
      const isLocal = p.source_type === "local_script";
      const isPy = (p.language || "bash") === "python";
      const tagHtml = isLocal
        ? `<span class="lang-tag local">本地</span>`
        : `<span class="lang-tag ${isPy ? "py" : ""}">${isPy ? "py" : "sh"}</span>`;
      const editHandler = isLocal ? `openLocalScriptModalFromPreset(${idx})` : `openPresetModal(${idx})`;
      return `
    <div class="preset-chip" title="${escapeHtml(p.description || p.command || p.local_script_path || "")}">
      <button class="preset-chip-run" onclick="applyPreset(${idx})">${tagHtml}${escapeHtml(p.name)}</button>
      <button class="preset-chip-op" title="编辑指令" onclick="${editHandler}">${icon("edit")}</button>
      <button class="preset-chip-op preset-chip-del" title="删除指令" onclick="deletePreset(${jsArg(p.id)}, ${jsArg(p.name)})">${icon("trash")}</button>
    </div>`;
    })
    .join("");
}

function buildLocalScriptPreview(info, values, extraArgs = "") {
  if (!info || !info.script_name) return "请先选择本地脚本";
  const launcher = info.script_type === "python" ? "python3 -u" : "bash";
  const quoteArg = (v) => {
    const s = String(v);
    return /^[A-Za-z0-9_./:=+-]+$/.test(s) ? s : `'${s.replaceAll("'", "'\\''")}'`;
  };
  const parts = [launcher, quoteArg(info.script_name)];
  const params = info.params || [];
  for (const p of params) {
    const flag = p.flag;
    if (!flag || !(flag in (values || {}))) continue;
    const val = values[flag];
    if (p.kind === "bool") {
      const bval = Boolean(val);
      if (p.action === "store_false") {
        if (!bval) parts.push(flag);
      } else if (p.action === "BooleanOptionalAction") {
        if (bval !== Boolean(p.default)) parts.push(bval ? flag : `--no-${flag.replace(/^--+/, "")}`);
      } else if (bval) {
        parts.push(flag);
      }
      continue;
    }
    const sval = val == null ? "" : String(val).trim();
    if (!sval) continue;
    if (!p.required && p.default != null && String(p.default) === sval) continue;
    parts.push(flag, quoteArg(sval));
  }
  const extra = String(extraArgs || "").trim();
  if (extra) parts.push(extra);
  return parts.join(" ");
}

function renderActiveLocalScriptBar() {
  const bar = document.getElementById("console-local-script-bar");
  if (!bar) return;
  const active = globalState.activeLocalScript;
  if (!active || !active.script_path) {
    bar.classList.add("hidden");
    return;
  }
  bar.classList.remove("hidden");
  const nameEl = document.getElementById("console-ls-name");
  const compEl = document.getElementById("console-ls-companion");
  const argsEl = document.getElementById("console-ls-args-summary");
  const mainName = active.script_path.split(/[\\/]/).pop() || active.script_path;
  if (nameEl) nameEl.textContent = mainName;
  if (compEl) {
    if (active.companion_py_path) {
      const pyName = active.companion_py_path.split(/[\\/]/).pop() || active.companion_py_path;
      compEl.textContent = `+ ${pyName}`;
      compEl.classList.remove("hidden");
    } else {
      compEl.textContent = "";
      compEl.classList.add("hidden");
    }
  }
  if (argsEl) {
    argsEl.textContent = active.preview_cmd || "";
  }
}

function clearActiveLocalScript(silent = false) {
  globalState.activeLocalScript = null;
  renderActiveLocalScriptBar();
  if (!silent) toast("已解除本地脚本绑定，当前将直接执行编辑器内容", "info");
}

function applyPreset(idx) {
  const p = (globalState.presets || [])[idx];
  if (!p) return;
  document.getElementById("console-lang").value = p.language || "bash";
  const codeEl = document.getElementById("console-code");
  if (p.source_type === "local_script" && p.local_script_path) {
    globalState.activeLocalScript = {
      preset_id: p.id || "",
      preset_name: p.name || "",
      script_path: p.local_script_path,
      companion_py_path: p.companion_py_path || "",
      script_args: { ...(p.script_args || {}) },
      extra_args: p.extra_args || "",
      preview_cmd: p.command || p.local_script_path,
    };
    codeEl.value = p.command || p.local_script_path;
    renderActiveLocalScriptBar();
    toast(`已加载本地脚本指令：${p.name}`, "info");
    return;
  }
  clearActiveLocalScript(true);
  codeEl.value = p.command || "";
  codeEl.focus();
  toast(`已填充指令：${p.name}`, "info");
}

/* ==================== 本地脚本导入与参数配置弹窗 ==================== */

function updateLocalScriptPreview() {
  const { info, values } = globalState.localScriptModal;
  const extra = document.getElementById("ls-extra-args")?.value || "";
  const preview = buildLocalScriptPreview(info, values, extra);
  const el = document.getElementById("ls-cmd-preview");
  if (el) el.textContent = preview;
}

function setLocalScriptParamValue(flag, val) {
  globalState.localScriptModal.values[flag] = val;
  renderLocalScriptParams();
  updateLocalScriptPreview();
}

function renderLocalScriptParams() {
  const container = document.getElementById("ls-params-container");
  const countBadge = document.getElementById("ls-param-count-badge");
  const { info, values } = globalState.localScriptModal;
  if (!container) return;

  if (!info) {
    if (countBadge) countBadge.textContent = "未解析";
    container.innerHTML = `<div class="empty-state" style="padding: 18px;">选择或输入本地脚本路径后，将自动列出所有可勾选/选择的参数（如 --model、--ctx、--tunnel）。</div>`;
    return;
  }

  const params = info.params || [];
  if (countBadge) countBadge.textContent = params.length ? `${params.length} 个参数` : "无 CLI 参数";
  if (!params.length) {
    container.innerHTML = `<div class="empty-state" style="padding: 14px;">未检测到命令行参数，可直接执行或通过下方附加参数补充。</div>`;
    return;
  }

  container.innerHTML = params
    .map((p, idx) => {
      const flag = p.flag;
      const curVal = flag in values ? values[flag] : p.default;
      const helpHtml = p.help ? `<div class="ls-param-help">${escapeHtml(p.help)}</div>` : "";
      const defLabel = p.default !== null && p.default !== undefined && p.default !== "" ? `默认: ${escapeHtml(String(p.default))}` : "";

      if (p.kind === "bool") {
        const checked = Boolean(curVal);
        return `
          <div class="ls-param-card">
            <label class="checkbox-inline" style="justify-content: space-between; width: 100%;">
              <span style="display:flex;align-items:center;gap:8px;">
                <input type="checkbox" data-ls-flag="${escapeHtml(flag)}" data-ls-kind="bool" ${checked ? "checked" : ""} />
                <span class="ls-param-flag">${escapeHtml(flag)}</span>
              </span>
              <span class="muted" style="font-size:12px;">${checked ? "已启用" : "未启用"}</span>
            </label>
            ${helpHtml}
          </div>`;
      }

      if (p.kind === "choice" && Array.isArray(p.choices) && p.choices.length) {
        const curStr = curVal == null ? "" : String(curVal);
        const btns = p.choices
          .map((ch) => {
            const sel = String(ch) === curStr ? "is-selected" : "";
            return `<button type="button" class="ls-seg-btn ${sel}" onclick="setLocalScriptParamValue(${jsArg(flag)}, ${jsArg(ch)})">${escapeHtml(ch)}</button>`;
          })
          .join("");
        return `
          <div class="ls-param-card">
            <div class="ls-param-head">
              <span class="ls-param-flag">${escapeHtml(flag)}</span>
              <span class="muted" style="font-size:12px;">${defLabel}</span>
            </div>
            ${helpHtml}
            <div class="ls-param-control">
              <div class="ls-seg-group">${btns}</div>
            </div>
          </div>`;
      }

      const inputType = p.kind === "int" || p.kind === "float" ? "number" : "text";
      const valStr = curVal == null ? "" : String(curVal);
      const suggs = Array.isArray(p.suggestions) ? p.suggestions : [];
      const suggHtml = suggs.length
        ? `<div class="ls-sugg-row">${suggs
            .map((s) => {
              const sv = String(s.value ?? "");
              const sl = String(s.label ?? sv);
              const sel = sv === valStr ? "is-selected" : "";
              return `<button type="button" class="ls-sugg-chip ${sel}" onclick="setLocalScriptParamValue(${jsArg(flag)}, ${jsArg(sv)})">${escapeHtml(sl)}</button>`;
            })
            .join("")}</div>`
        : "";

      return `
        <div class="ls-param-card">
          <div class="ls-param-head">
            <label class="ls-param-flag" for="ls-param-input-${idx}">${escapeHtml(flag)}</label>
            <span class="muted" style="font-size:12px;">${defLabel}</span>
          </div>
          ${helpHtml}
          <div class="ls-param-control">
            <input id="ls-param-input-${idx}" type="${inputType}" data-ls-flag="${escapeHtml(flag)}" data-ls-kind="${escapeHtml(p.kind)}" value="${escapeHtml(valStr)}" placeholder="${escapeHtml(p.default != null ? String(p.default) : "")}" />
            ${suggHtml}
          </div>
        </div>`;
    })
    .join("");

  container.querySelectorAll("[data-ls-flag]").forEach((el) => {
    const flag = el.dataset.lsFlag;
    const kind = el.dataset.lsKind;
    if (kind === "bool") {
      el.addEventListener("change", () => {
        globalState.localScriptModal.values[flag] = el.checked;
        const statusSpan = el.closest("label")?.querySelector(".muted");
        if (statusSpan) statusSpan.textContent = el.checked ? "已启用" : "未启用";
        updateLocalScriptPreview();
      });
    } else {
      el.addEventListener("input", () => {
        globalState.localScriptModal.values[flag] = el.value;
        el.closest(".ls-param-control")?.querySelectorAll(".ls-sugg-chip").forEach((chip) => {
          chip.classList.toggle("is-selected", chip.textContent === el.value || chip.getAttribute("onclick")?.includes(JSON.stringify(el.value)));
        });
        updateLocalScriptPreview();
      });
    }
  });
}

function renderDiscoveredLocalScripts() {
  const box = document.getElementById("ls-discovered-list");
  if (!box) return;
  const list = globalState.localScriptModal.discovered || [];
  const curPath = (document.getElementById("ls-script-path")?.value || "").trim().toLowerCase();
  if (!list.length) {
    box.innerHTML = `<span class="muted" style="font-size: 12px;">未在 dist / 项目目录发现 .sh 或 .py 脚本，可点击下方「浏览...」从本机任意位置选择。</span>`;
    return;
  }
  box.innerHTML = list
    .map((item, idx) => {
      const active = curPath && String(item.script_path || "").toLowerCase() === curPath ? "is-active" : "";
      const compTag = item.companion_py_name ? ` + ${item.companion_py_name}` : "";
      const pCount = Number(item.param_count ?? (item.params || []).length);
      return `<button type="button" class="ls-discover-chip ${active}" onclick="selectDiscoveredLocalScript(${idx})">${icon("file", "ic-sm")}<span>${escapeHtml(item.script_name + compTag)}</span><span class="badge">${pCount} 参数</span></button>`;
    })
    .join("");
}

function selectDiscoveredLocalScript(idx) {
  const item = (globalState.localScriptModal.discovered || [])[idx];
  if (!item) return;
  applyInspectedLocalScript(item, null, true);
  renderDiscoveredLocalScripts();
}

function applyInspectedLocalScript(info, overrideValues = null, overwriteName = false) {
  globalState.localScriptModal.info = info;
  const values = {};
  for (const p of info.params || []) {
    if (overrideValues && p.flag in overrideValues) {
      values[p.flag] = overrideValues[p.flag];
    } else {
      values[p.flag] = p.kind === "bool" ? Boolean(p.default) : p.default ?? "";
    }
  }
  globalState.localScriptModal.values = values;

  const spEl = document.getElementById("ls-script-path");
  const cpEl = document.getElementById("ls-companion-path");
  const nameEl = document.getElementById("ls-preset-name");
  const descEl = document.getElementById("ls-preset-desc");
  const compGrp = document.getElementById("ls-companion-group");

  if (spEl) spEl.value = info.script_path || "";
  if (cpEl) cpEl.value = info.companion_py_path || "";
  if (compGrp) compGrp.classList.toggle("hidden", info.script_type === "python");
  if (nameEl && (overwriteName || !nameEl.value.trim())) {
    nameEl.value = info.suggested_name || info.script_name || "";
  }
  if (descEl && (overwriteName || !descEl.value.trim()) && info.description) {
    descEl.value = info.description;
  }
  renderLocalScriptParams();
  updateLocalScriptPreview();
}

async function loadDiscoveredLocalScripts(autoSelectFirst = false) {
  try {
    const items = await api("/api/local-scripts/discover");
    globalState.localScriptModal.discovered = items || [];
    renderDiscoveredLocalScripts();
    if (autoSelectFirst && items && items.length && !document.getElementById("ls-script-path")?.value.trim()) {
      applyInspectedLocalScript(items[0], null, true);
      renderDiscoveredLocalScripts();
    }
  } catch (err) {
    const box = document.getElementById("ls-discovered-list");
    if (box) box.innerHTML = `<span class="muted" style="font-size:12px;">扫描失败: ${escapeHtml(err.message)}</span>`;
  }
}

async function inspectLocalScriptInModal(scriptPath, companionPath = "", overrideValues = null, overwriteName = false) {
  const cleanPath = String(scriptPath || "").trim();
  if (!cleanPath) return toast("请先选择或输入本地脚本路径", "warn");
  try {
    const info = await api("/api/local-scripts/inspect", "POST", {
      script_path: cleanPath,
      companion_py_path: String(companionPath || "").trim(),
    });
    applyInspectedLocalScript(info, overrideValues, overwriteName);
    renderDiscoveredLocalScripts();
  } catch (err) {
    toast(`解析本地脚本失败: ${err.message}`, "err");
  }
}

async function browseLocalScriptPath(kind) {
  const btn = document.getElementById(kind === "python" ? "btn-ls-browse-py" : "btn-ls-browse-main");
  await withBusy(btn, async () => {
    try {
      const res = await api("/api/local-scripts/browse", "POST", { kind });
      if (res?.cancelled || !res?.path) return;
      if (kind === "python") {
        document.getElementById("ls-companion-path").value = res.path;
        await inspectLocalScriptInModal(
          document.getElementById("ls-script-path").value,
          res.path,
          globalState.localScriptModal.values,
          false
        );
      } else {
        document.getElementById("ls-script-path").value = res.path;
        document.getElementById("ls-companion-path").value = "";
        await inspectLocalScriptInModal(res.path, "", null, true);
      }
    } catch (err) {
      toast(`打开文件选择框失败: ${err.message}`, "err");
    }
  });
}

async function openLocalScriptModal(opts = {}) {
  const editPreset = opts.preset || null;
  const active = opts.active || null;

  globalState.localScriptModal.info = null;
  globalState.localScriptModal.values = {};
  globalState.localScriptModal.editId = editPreset?.id || active?.preset_id || "";

  document.getElementById("ls-edit-id").value = globalState.localScriptModal.editId;
  document.getElementById("ls-modal-title").textContent = editPreset ? "编辑本地脚本指令与参数" : "导入本地脚本并配置参数";
  document.getElementById("ls-script-path").value = editPreset?.local_script_path || active?.script_path || "";
  document.getElementById("ls-companion-path").value = editPreset?.companion_py_path || active?.companion_py_path || "";
  document.getElementById("ls-preset-name").value = editPreset?.name || active?.preset_name || "";
  document.getElementById("ls-preset-desc").value = editPreset?.description || "";
  document.getElementById("ls-extra-args").value = editPreset?.extra_args || active?.extra_args || "";

  renderLocalScriptParams();
  updateLocalScriptPreview();
  openModal("modal-local-script");

  const initPath = document.getElementById("ls-script-path").value.trim();
  const initComp = document.getElementById("ls-companion-path").value.trim();
  const initArgs = editPreset?.script_args || active?.script_args || null;

  await loadDiscoveredLocalScripts(!initPath);
  if (initPath) {
    await inspectLocalScriptInModal(initPath, initComp, initArgs, false);
  }
}

function openLocalScriptModalFromPreset(idx) {
  const p = (globalState.presets || [])[idx];
  if (!p) return;
  openLocalScriptModal({ preset: p });
}

async function submitLocalScriptModal({ savePreset = true, applyToConsole = true, runNow = false } = {}) {
  const sp = (document.getElementById("ls-script-path")?.value || "").trim();
  const cp = (document.getElementById("ls-companion-path")?.value || "").trim();
  const extra = (document.getElementById("ls-extra-args")?.value || "").trim();
  if (!sp) return toast("请先选择本地脚本文件", "warn");

  if (!globalState.localScriptModal.info || globalState.localScriptModal.info.script_path !== sp) {
    await inspectLocalScriptInModal(sp, cp, globalState.localScriptModal.values, false);
  }
  const info = globalState.localScriptModal.info;
  if (!info) return;

  const preview = buildLocalScriptPreview(info, globalState.localScriptModal.values, extra);
  const nameVal = (document.getElementById("ls-preset-name")?.value || "").trim() || info.suggested_name || info.script_name;
  const descVal = (document.getElementById("ls-preset-desc")?.value || "").trim();
  const editId = (document.getElementById("ls-edit-id")?.value || "").trim();

  let savedId = editId;
  if (savePreset) {
    const payload = {
      id: editId || null,
      name: nameVal,
      description: descVal,
      language: info.script_type === "python" ? "python" : "bash",
      command: preview,
      log_path: "/tmp/colab_task.log",
      mount_drive_first: false,
      source_type: "local_script",
      local_script_path: info.script_path,
      companion_py_path: info.companion_py_path || "",
      script_args: { ...globalState.localScriptModal.values },
      extra_args: extra,
    };
    const presets = await api("/api/presets", "POST", payload);
    globalState.presets = presets;
    renderPresets();
    const matched = presets.find((x) => x.name === nameVal && x.local_script_path === info.script_path);
    if (matched) savedId = matched.id;
    toast(`已保存本地脚本指令：${nameVal}`);
  }

  if (applyToConsole || runNow) {
    globalState.activeLocalScript = {
      preset_id: savedId || "",
      preset_name: nameVal,
      script_path: info.script_path,
      companion_py_path: info.companion_py_path || "",
      script_args: { ...globalState.localScriptModal.values },
      extra_args: extra,
      preview_cmd: preview,
    };
    document.getElementById("console-lang").value = info.script_type === "python" ? "python" : "bash";
    document.getElementById("console-code").value = preview;
    renderActiveLocalScriptBar();
  }

  closeModals();
  if (runNow) {
    runConsoleSync();
  }
}

function openPresetModal(idx = null, fromCurrent = false) {
  const isEdit = idx !== null && globalState.presets[idx];
  document.getElementById("preset-modal-title").textContent = isEdit ? "编辑一键指令" : "新建一键指令";
  if (isEdit) {
    const p = globalState.presets[idx];
    document.getElementById("preset-edit-id").value = p.id || "";
    document.getElementById("preset-edit-name").value = p.name || "";
    document.getElementById("preset-edit-lang").value = p.language || "bash";
    document.getElementById("preset-edit-desc").value = p.description || "";
    document.getElementById("preset-edit-cmd").value = p.command || "";
  } else {
    document.getElementById("preset-edit-id").value = "";
    document.getElementById("preset-edit-name").value = "";
    document.getElementById("preset-edit-lang").value = fromCurrent
      ? document.getElementById("console-lang").value
      : "bash";
    document.getElementById("preset-edit-desc").value = "";
    document.getElementById("preset-edit-cmd").value = fromCurrent ? document.getElementById("console-code").value : "";
  }
  openModal("modal-preset");
}

async function savePresetFromModal() {
  const idVal = document.getElementById("preset-edit-id").value.trim();
  const payload = {
    id: idVal || null,
    name: document.getElementById("preset-edit-name").value.trim(),
    language: document.getElementById("preset-edit-lang").value,
    description: document.getElementById("preset-edit-desc").value.trim(),
    log_path: "/tmp/colab_task.log",
    command: document.getElementById("preset-edit-cmd").value,
    mount_drive_first: false,
  };
  if (!payload.name) return toast("请填写指令名称", "warn");
  if (!payload.command.trim()) return toast("请填写命令 / 代码内容", "warn");
  await withBusy(document.getElementById("btn-preset-save-modal"), async () => {
    try {
      const presets = await api("/api/presets", "POST", payload);
      globalState.presets = presets;
      renderPresets();
      closeModals();
      toast(`已保存指令：${payload.name}`);
    } catch (err) {
      toast(`保存指令失败: ${err.message}`, "err");
    }
  });
}

async function deletePreset(id, name) {
  const ok = await confirmDialog({
    title: "删除一键指令",
    message: `确定要删除一键指令「${name}」吗？此操作不可撤销。`,
    okText: "删除",
    danger: true,
  });
  if (!ok) return;
  try {
    const presets = await api(`/api/presets/${encodeURIComponent(id)}`, "DELETE");
    globalState.presets = presets;
    renderPresets();
    toast(`已删除指令：${name}`);
  } catch (err) {
    toast(`删除指令失败: ${err.message}`, "err");
  }
}

function exportPresets() {
  const text = JSON.stringify(globalState.presets || [], null, 2);
  const blob = new Blob([text], { type: "application/json;charset=utf-8" });
  const url = URL.createObjectURL(blob);
  const a = document.createElement("a");
  a.href = url;
  a.download = "colab_presets.json";
  a.click();
  URL.revokeObjectURL(url);
  toast("已导出指令文件 colab_presets.json");
}

async function confirmImportPresets() {
  const raw = document.getElementById("preset-import-text").value.trim();
  const mode = document.getElementById("preset-import-mode").value;
  if (!raw) return toast("请先选择文件或粘贴 JSON", "warn");
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (e) {
    return toast(`JSON 格式有误: ${e.message}`, "err");
  }
  const items = Array.isArray(parsed) ? parsed : [parsed];
  if (mode === "replace") {
    const ok = await confirmDialog({
      title: "替换全部指令",
      message: `将用导入的 ${items.length} 条指令替换现有全部指令，确定继续？`,
      okText: "替换",
      danger: true,
    });
    if (!ok) return;
  }
  try {
    const presets = await api("/api/presets/import", "POST", { items, mode });
    globalState.presets = presets;
    renderPresets();
    closeModals();
    toast(`成功导入 ${items.length} 条指令`);
  } catch (err) {
    toast(`导入失败: ${err.message}`, "err");
  }
}

/* ==================== 运行时动作 ==================== */

async function actionOpenSsh(sn, btn) {
  await withBusyKey(
    `ssh:${sn}`,
    btn,
    async () => {
      try {
        const res = await api("/api/runtimes/open-ssh", "POST", { session_name: sn });
        toast(`已通过 ${res.launcher} 打开 [${sn}] SSH 终端`);
      } catch (err) {
        toast(`启动 SSH 终端失败: ${err.message}`, "err");
      }
    },
    "启动中..."
  );
}

function buildAdoptSuggestedName(endpoint, hardware) {
  const prefix = (gpuInfo(hardware).short || "RT").toUpperCase();
  const suffixRaw = String(endpoint || "").replace(/[^A-Za-z0-9]/g, "").slice(-4).toUpperCase();
  const used = new Set((globalState.overview?.runtimes || []).map((r) => String(r.session_name || "").toUpperCase()));
  if (suffixRaw.length === 4 && !used.has(`${prefix}-${suffixRaw}`)) {
    return `${prefix}-${suffixRaw}`;
  }
  const chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
  for (let i = 0; i < 16; i += 1) {
    let code = "";
    for (let j = 0; j < 4; j += 1) code += chars[Math.floor(Math.random() * chars.length)];
    const candidate = `${prefix}-${code}`;
    if (!used.has(candidate)) return candidate;
  }
  return `${prefix}-${Date.now().toString(36).slice(-4).toUpperCase()}`;
}

async function actionAdoptExternal(endpoint, hardware, btn) {
  const defaultName = buildAdoptSuggestedName(endpoint, hardware);
  const inputName = await promptDialog({
    title: "接管外部运行时",
    label: "设置接管后的本地会话名称",
    placeholder: "例如 L4-ABCD 或 CPU-0VCJ",
    value: defaultName,
    okText: "确认接管",
  });
  if (inputName === null) return;
  const sessionName = inputName.trim();
  if (!sessionName) {
    toast("会话名称不能为空", "warn");
    return;
  }
  const existing = (globalState.overview?.runtimes || []).find(
    (r) => r.adopted && String(r.session_name || "").toLowerCase() === sessionName.toLowerCase()
  );
  if (existing) {
    toast(`会话名称 [${sessionName}] 已被其他实例占用，请换一个名称`, "warn");
    return;
  }

  await withBusy(btn, async () => {
    try {
      await api("/api/runtimes/adopt", "POST", {
        session_name: sessionName,
        endpoint: endpoint || null,
        gpu: hardware || null,
      });
      toast(`已接管外部实例 [${sessionName}]`);
      await refreshOverview(false, false);
    } catch (err) {
      toast(`接管实例失败: ${err.message}`, "err");
    }
  });
}

function updateCachedDriveState(sn, mounted) {
  const list = globalState.overview?.runtimes || [];
  let changed = false;
  for (const rt of list) {
    if (rt.session_name === sn) {
      rt.drive_mounted = mounted;
      changed = true;
    }
  }
  if (changed && globalState.overview) {
    renderOverview(globalState.overview);
  }
}

async function probeMissingDriveStatus(runtimes) {
  for (const rt of runtimes) {
    const sn = rt.session_name;
    if (!rt.adopted || !sn || (rt.drive_mounted !== null && rt.drive_mounted !== undefined)) continue;
    if (globalState.probingDrive.has(sn)) continue;
    globalState.probingDrive.add(sn);
    api("/api/runtimes/drive-status", "POST", { session_name: sn })
      .then((res) => {
        updateCachedDriveState(sn, typeof res.mounted === "boolean" ? res.mounted : false);
      })
      .catch(() => {})
      .finally(() => {
        globalState.probingDrive.delete(sn);
      });
  }
}

async function toggleMountDrive(sn, driveState, btn) {
  const busyText = driveState === "on" ? "云盘：卸载中..." : "云盘：挂载中...";
  await withBusyKey(
    `drive:${sn}`,
    btn,
    async () => {
      if (driveState === "on") {
        toast(`正在为 [${sn}] 卸载 Google Drive...`, "info");
        try {
          await api("/api/runtimes/unmount-drive", "POST", { session_name: sn });
          toast(`[${sn}] 云盘已卸载`);
          updateCachedDriveState(sn, false);
        } catch (err) {
          toast(`卸载云盘失败: ${err.message}`, "err");
        }
        return;
      }
      toast(`正在为 [${sn}] 静默挂载 Google Drive...`, "info");
      try {
        await api("/api/runtimes/mount-drive", "POST", { session_name: sn });
        toast(`[${sn}] 云盘挂载成功`);
        updateCachedDriveState(sn, true);
      } catch (err) {
        toast(`挂载云盘失败: ${err.message}`, "err");
      }
    },
    busyText
  );
}

function isRuntimeCardLocked(sn) {
  return (
    globalState.busyActions.has(`reset:${sn}`) ||
    globalState.busyActions.has(`clear:${sn}`) ||
    globalState.busyActions.has(`stop:${sn}`)
  );
}

async function actionResetRuntime(sn, btn) {
  if (isRuntimeCardLocked(sn)) return;
  const ok = await confirmDialog({
    title: `快速重置运行时 [${sn}]`,
    message:
      "确定要快速重置该运行时吗？\n将终止占用 GPU 显存的残留进程并重启全部 Jupyter 内核。\n（保留当前 GPU 实例、/content 文件与 Google Drive 挂载）",
    okText: "确认重置",
    danger: true,
  });
  if (!ok) return;
  await withBusyKey(
    `reset:${sn}`,
    btn,
    async () => {
      toast(`正在重置运行时 [${sn}]（释放显存与内核）...`, "info");
      try {
        const res = await api("/api/runtimes/reset", "POST", { session_name: sn });
        const gpuCnt = Array.isArray(res?.killed_gpu_pids) ? res.killed_gpu_pids.length : 0;
        const bgCnt = Array.isArray(res?.killed_bg_pids) ? res.killed_bg_pids.length : 0;
        const kCnt = Number(res?.deleted_kernels || 0);
        const bgPart = bgCnt > 0 ? `、${bgCnt} 个后台服务进程` : "";
        toast(`[${sn}] 重置完成：清理 ${gpuCnt} 个 GPU 进程${bgPart}，重置 ${kCnt} 个内核`);
        fetchRuntimeMetrics(sn, true);
      } catch (err) {
        toast(`重置运行时失败: ${err.message}`, "err");
      }
    },
    "重置中...",
    true
  );
}

async function actionClearContent(sn, btn) {
  if (isRuntimeCardLocked(sn)) return;
  const rt = (globalState.overview?.runtimes || []).find((r) => r.session_name === sn);
  const driveMounted = rt?.drive_mounted === true;
  const confirmMsg = driveMounted
    ? "检测到当前实例已挂载 Google Drive 云盘！\n为防止误删云盘数据，确认后将【先自动卸载云盘】，卸载完成后再永久删除 /content 下的全部本地文件与目录。\n此操作不可撤销，确定继续吗？"
    : "确定要永久删除 /content 下的全部本地文件与子目录吗？\n（若检测到已挂载 Google Drive 将自动先卸载云盘再清空，确保云盘数据安全）\n此操作不可撤销！";
  const ok = await confirmDialog({
    title: `清空 [${sn}] 的 /content 目录`,
    message: confirmMsg,
    okText: driveMounted ? "先卸载云盘并清空" : "确认清空",
    danger: true,
  });
  if (!ok) return;
  await withBusyKey(
    `clear:${sn}`,
    btn,
    async () => {
      toast(
        driveMounted
          ? `正在为 [${sn}] 先卸载 Google Drive，随后清空 /content...`
          : `正在检查云盘并清空 [${sn}] 的 /content 本地文件...`,
        "info"
      );
      try {
        const res = await api("/api/runtimes/clear-content", "POST", { session_name: sn });
        if (res?.unmounted_drive || res?.drive_mounted === false) {
          updateCachedDriveState(sn, false);
        }
        const cnt = Number(res?.removed_count || 0);
        const freed = Number(res?.freed_mb || 0);
        const unmTip = res?.unmounted_drive ? "已自动卸载云盘，" : "";
        toast(`[${sn}] ${unmTip}清空 ${cnt} 项，释放约 ${freed} MB`);
        fetchRuntimeMetrics(sn, true);
      } catch (err) {
        toast(`清空 /content 失败: ${err.message}`, "err");
      }
    },
    driveMounted ? "卸载并清空中..." : "清空中...",
    true
  );
}

async function actionStopRuntime(sn, btn) {
  if (isRuntimeCardLocked(sn)) return;
  const ok = await confirmDialog({
    title: `销毁实例 [${sn}]`,
    message: "确定要销毁该运行时实例吗？\n未保存到云盘的文件将全部丢失。",
    okText: "销毁实例",
    danger: true,
  });
  if (!ok) return;
  let succeeded = false;
  await withBusyKey(
    `stop:${sn}`,
    btn,
    async () => {
      try {
        const res = await api("/api/runtimes/stop", "POST", { session_name: sn });
        const closedCount = Array.isArray(res?.closed_forwards) ? res.closed_forwards.length : 0;
        if (globalState.overview) {
          globalState.overview.runtimes = (globalState.overview.runtimes || []).filter(
            (r) => r.session_name !== sn
          );
          globalState.overview.forwards = (globalState.overview.forwards || []).filter(
            (f) => f.session_name !== sn
          );
          if (globalState.overview.keepalives && sn in globalState.overview.keepalives) {
            delete globalState.overview.keepalives[sn];
          }
          renderOverview(globalState.overview);
        }
        toast(closedCount > 0 ? `已销毁实例 [${sn}]，并自动关闭 ${closedCount} 条端口转发` : `已销毁实例 [${sn}]`);
        succeeded = true;
      } catch (err) {
        toast(`销毁失败: ${err.message}`, "err");
      }
    },
    "销毁中...",
    true
  );
  if (succeeded) refreshOverviewBackground(false);
}

async function toggleKeepalive(sn, isRunning, btn) {
  let succeeded = false;
  await withBusyKey(
    `keepalive:${sn}`,
    btn,
    async () => {
      try {
        if (isRunning) {
          await api("/api/keepalive/stop", "POST", { session_name: sn });
          if (globalState.overview) {
            if (globalState.overview.keepalives) delete globalState.overview.keepalives[sn];
            (globalState.overview.runtimes || []).forEach((r) => {
              if (r.session_name === sn) r.keepalive = null;
            });
            renderOverview(globalState.overview);
          }
          toast(`已关闭 [${sn}] 后台防休眠心跳`);
        } else {
          const res = await api("/api/keepalive/start", "POST", { session_name: sn });
          if (globalState.overview) {
            const ka = res && typeof res === "object" && res.session_name
              ? res
              : { session_name: sn, running: true, ok_count: 0, last_status: "已启动" };
            globalState.overview.keepalives = globalState.overview.keepalives || {};
            globalState.overview.keepalives[sn] = ka;
            (globalState.overview.runtimes || []).forEach((r) => {
              if (r.session_name === sn) r.keepalive = ka;
            });
            renderOverview(globalState.overview);
          }
          toast(`已开启 [${sn}] 后台防休眠心跳`);
        }
        succeeded = true;
      } catch (err) {
        toast(`切换心跳失败: ${err.message}`, "err");
      }
    },
    isRunning ? "关闭中..." : "开启中..."
  );
  if (succeeded) refreshOverviewBackground(false);
}

function jumpToConsole(sn) {
  document.getElementById("console-session-select").value = sn;
  switchTab("console");
  setTimeout(() => document.getElementById("console-code").focus(), 60);
}

function renderForwardPresets() {
  const el = document.getElementById("fw-quick-ports");
  if (!el) return;
  const list = globalState.forwardPresets || [];
  const curRemote = Number(document.getElementById("fw-remote-port")?.value || 0);
  const curLocal = Number(document.getElementById("fw-local-port")?.value || 0);
  if (!list.length) {
    el.innerHTML = '<span class="muted" style="font-size:12px;">暂无常用配置，点击右上角「+ 添加转发配置」新建。</span>';
    return;
  }
  el.innerHTML = list
    .map((p, idx) => {
      const rp = Number(p.remote_port);
      const lp = Number(p.local_port);
      const active = rp === curRemote && lp === curLocal ? "is-active" : "";
      const note = String(p.note || "").trim();
      const portText = `${rp} → ${lp}`;
      const noteHtml = note ? `<span class="quick-port-note">· ${escapeHtml(note)}</span>` : "";
      const tip = `${note ? `${note}：` : ""}远端 ${rp} 映射到本地 ${lp}`;
      const idArg = jsArg(p.id || "");
      return `
        <div class="quick-port-chip ${active}" title="${escapeHtml(tip)}">
          <button type="button" class="quick-port-main" onclick="selectForwardPreset(${idx})">
            <span>${escapeHtml(portText)}</span>${noteHtml}
          </button>
          <button type="button" class="quick-port-del" onclick="deleteForwardPreset(${idArg}, event)" title="删除该常用配置">×</button>
        </div>
      `;
    })
    .join("");
}

function selectForwardPreset(idx) {
  const p = (globalState.forwardPresets || [])[idx];
  if (!p) return;
  const rpEl = document.getElementById("fw-remote-port");
  const lpEl = document.getElementById("fw-local-port");
  if (rpEl) rpEl.value = p.remote_port;
  if (lpEl) lpEl.value = p.local_port;
  renderForwardPresets();
}

function toggleAddForwardPreset(forceOpen = null) {
  const box = document.getElementById("fw-add-preset-box");
  if (!box) return;
  const show = forceOpen === null ? box.classList.contains("hidden") : Boolean(forceOpen);
  box.classList.toggle("hidden", !show);
  if (show) {
    const noteEl = document.getElementById("fw-preset-note");
    const rpEl = document.getElementById("fw-preset-remote");
    const lpEl = document.getElementById("fw-preset-local");
    if (noteEl) noteEl.value = "";
    if (rpEl) rpEl.value = document.getElementById("fw-remote-port")?.value || "";
    if (lpEl) lpEl.value = document.getElementById("fw-local-port")?.value || "";
    setTimeout(() => noteEl?.focus(), 20);
  }
}

async function saveForwardPreset() {
  const note = (document.getElementById("fw-preset-note")?.value || "").trim();
  const remote_port = Number(document.getElementById("fw-preset-remote")?.value);
  const local_port = Number(document.getElementById("fw-preset-local")?.value);
  const valid = (p) => Number.isInteger(p) && p >= 1 && p <= 65535;
  if (!valid(remote_port) || !valid(local_port)) {
    return toast("远端端口和本地端口需为 1 – 65535 之间的整数", "warn");
  }
  try {
    const list = await api("/api/forward-presets", "POST", { note, remote_port, local_port });
    globalState.forwardPresets = list || [];
    const rpEl = document.getElementById("fw-remote-port");
    const lpEl = document.getElementById("fw-local-port");
    if (rpEl) rpEl.value = remote_port;
    if (lpEl) lpEl.value = local_port;
    toggleAddForwardPreset(false);
    renderForwardPresets();
    toast("已添加常用端口配置");
  } catch (err) {
    toast(`保存失败: ${err.message}`, "err");
  }
}

async function deleteForwardPreset(id, ev) {
  if (ev) ev.stopPropagation();
  if (!id) return;
  try {
    const list = await api(`/api/forward-presets/${encodeURIComponent(id)}`, "DELETE");
    globalState.forwardPresets = list || [];
    renderForwardPresets();
    toast("已删除常用端口配置");
  } catch (err) {
    toast(`删除失败: ${err.message}`, "err");
  }
}

function openForwardModal(sn) {
  document.getElementById("fw-session-name").value = sn;
  toggleAddForwardPreset(false);
  renderForwardPresets();
  openModal("modal-forward");
  setTimeout(() => document.getElementById("fw-remote-port").select(), 40);
}

async function stopForward(localPort, btn) {
  let succeeded = false;
  await withBusy(btn, async () => {
    try {
      await api("/api/forwards/stop", "POST", { local_port: localPort });
      if (globalState.overview) {
        globalState.overview.forwards = (globalState.overview.forwards || []).filter(
          (f) => Number(f.local_port) !== Number(localPort)
        );
        (globalState.overview.runtimes || []).forEach((r) => {
          if (Array.isArray(r.forwards)) {
            r.forwards = r.forwards.filter((f) => Number(f.local_port) !== Number(localPort));
          }
        });
        renderOverview(globalState.overview);
      }
      toast(`已关闭本地端口 ${localPort} 转发`);
      succeeded = true;
    } catch (err) {
      toast(`关闭转发失败: ${err.message}`, "err");
    }
  });
  if (succeeded) refreshOverviewBackground(false);
}

async function openForwardUrl(localPort) {
  try {
    await api("/api/forwards/open", "POST", { local_port: localPort });
  } catch (err) {
    toast(`打开失败: ${err.message}`, "err");
  }
}

/* ==================== 运行时异步申请与提醒（支持多任务并行） ==================== */

function extractProvisionTasks(prov) {
  if (!prov) return [];
  if (Array.isArray(prov.tasks)) {
    return prov.tasks.filter((t) => t && t.status && t.status !== "idle" && !t.dismissed);
  }
  if (Array.isArray(prov)) {
    return prov.filter((t) => t && t.status && t.status !== "idle" && !t.dismissed);
  }
  if (prov.status && prov.status !== "idle" && !prov.dismissed) {
    return [prov];
  }
  return [];
}

function getProvisionCardMeta(prov) {
  const tid = prov.task_id || "";
  const tidArg = jsArg(tid);
  const logsText = (prov.logs || []).join("\n") || "准备中...";

  let badgeClass = "badge";
  let badgeHtml = "等待中";
  let titleText = `正在申请运行时 [${prov.session_name}]`;
  let actionsHtml = "";
  let progClass = "progress";
  let progPct = 100;

  if (prov.status === "running") {
    badgeClass = "badge badge-warn";
    badgeHtml = `${icon("loader", "spin ic-sm")}尝试 ${escapeHtml(prov.attempt)}/${escapeHtml(prov.max_retries)}`;
    titleText = `正在申请运行时 [${prov.session_name}] · 目标 ${prov.requested_spec || ""}`;
    actionsHtml = `<button class="btn btn-sm btn-danger" onclick="cancelProvision(${tidArg}, this)">${icon("stop")}取消申请</button>`;
    const max = Number(prov.max_retries) || 1;
    const cur = Number(prov.attempt) || 0;
    progClass = "progress is-running";
    progPct = Math.max(8, Math.min(100, (cur / max) * 100));
  } else if (prov.status === "success") {
    const res = prov.result || {};
    const sn = res.session_name || prov.session_name;
    const a = jsArg(sn);
    badgeClass = "badge badge-ok";
    badgeHtml = `${icon("check-circle", "ic-sm")}创建成功`;
    titleText = `[${sn}] 已就绪 · ${res.hardware || ""} ${res.shape || ""}`;
    actionsHtml = `
      <button class="btn btn-sm btn-primary" onclick="actionOpenSsh(${a}, this)">${icon("terminal")}SSH 终端</button>
      <button class="btn btn-sm btn-secondary" onclick="dismissProvisionBox(${tidArg}, this)">${icon("x")}关闭</button>
    `;
    progClass = "progress is-ok";
  } else if (prov.status === "cancelled") {
    badgeClass = "badge";
    badgeHtml = "已取消";
    titleText = `已取消申请 [${prov.session_name}]`;
    actionsHtml = `<button class="btn btn-sm btn-secondary" onclick="dismissProvisionBox(${tidArg}, this)">${icon("x")}关闭</button>`;
    progClass = "progress";
  } else {
    badgeClass = "badge badge-err";
    badgeHtml = `${icon("x-circle", "ic-sm")}申请失败`;
    titleText = prov.error || `申请 [${prov.session_name}] 失败`;
    actionsHtml = `<button class="btn btn-sm btn-secondary" onclick="dismissProvisionBox(${tidArg}, this)">${icon("x")}关闭</button>`;
    progClass = "progress is-err";
  }

  return { tid, logsText, badgeClass, badgeHtml, titleText, actionsHtml, progClass, progPct };
}

function renderSingleProvisionCard(prov) {
  const m = getProvisionCardMeta(prov);
  const savedH = globalState.provisionLogHeights[m.tid] || "";
  const styleExtra = savedH ? `margin-top: 12px; height: ${escapeHtml(savedH)};` : "margin-top: 12px;";

  return `
    <div class="panel-card provision-card" data-task-id="${escapeHtml(m.tid)}" data-status="${escapeHtml(prov.status || "")}">
      <div class="runtime-card-top">
        <div class="runtime-title">
          <span class="${m.badgeClass} provision-badge">${m.badgeHtml}</span>
          <span class="provision-title-text">${escapeHtml(m.titleText)}</span>
        </div>
        <div class="btn-group provision-actions">${m.actionsHtml}</div>
      </div>
      <div class="${m.progClass} provision-progress"><div class="progress-bar provision-progress-bar" style="width: ${m.progPct}%;"></div></div>
      <pre class="terminal-output standalone provision-logs" style="${styleExtra}">${escapeHtml(m.logsText)}</pre>
    </div>
  `;
}

function renderProvisionBox(prov) {
  const listEl = document.getElementById("provision-list");
  if (!listEl) return;

  listEl.querySelectorAll(".provision-card").forEach((card) => {
    const tid = card.dataset.taskId || "";
    const pre = card.querySelector(".provision-logs");
    if (tid && pre && pre.style.height) {
      globalState.provisionLogHeights[tid] = pre.style.height;
    }
  });

  const tasks = extractProvisionTasks(prov);
  if (!tasks.length) {
    listEl.innerHTML = "";
    listEl.classList.add("hidden");
    return;
  }
  listEl.classList.remove("hidden");

  const existingCards = Array.from(listEl.querySelectorAll(".provision-card"));
  const sameOrder =
    existingCards.length === tasks.length &&
    existingCards.every((el, idx) => (el.dataset.taskId || "") === (tasks[idx].task_id || ""));

  if (sameOrder) {
    existingCards.forEach((card, idx) => {
      const t = tasks[idx];
      const m = getProvisionCardMeta(t);
      const badge = card.querySelector(".provision-badge");
      if (badge) {
        badge.className = `${m.badgeClass} provision-badge`;
        badge.innerHTML = m.badgeHtml;
      }
      const titleEl = card.querySelector(".provision-title-text");
      if (titleEl && titleEl.textContent !== m.titleText) {
        titleEl.textContent = m.titleText;
      }
      const actionsEl = card.querySelector(".provision-actions");
      if (actionsEl && card.dataset.status !== (t.status || "")) {
        actionsEl.innerHTML = m.actionsHtml;
        card.dataset.status = t.status || "";
      }
      const prog = card.querySelector(".provision-progress");
      const bar = card.querySelector(".provision-progress-bar");
      if (prog) prog.className = `${m.progClass} provision-progress`;
      if (bar) bar.style.width = `${m.progPct}%`;
      const logsEl = card.querySelector(".provision-logs");
      if (logsEl && logsEl.textContent !== m.logsText) {
        logsEl.textContent = m.logsText;
        logsEl.scrollTop = logsEl.scrollHeight;
      }
    });
    return;
  }

  listEl.innerHTML = tasks.map(renderSingleProvisionCard).join("");
  listEl.querySelectorAll(".terminal-output").forEach((el) => {
    el.scrollTop = el.scrollHeight;
  });
}

function handleProvisionStateUpdate(prov, source = "ui") {
  const tasks = extractProvisionTasks(prov);
  renderProvisionBox(prov);
  const isExternal = Boolean(source && source !== "ui");
  let newlyFinished = false;

  for (const t of tasks) {
    const tid = t.task_id || t.session_name || "";
    if (t.running) {
      if (isExternal) {
        const key = `${tid}|${t.session_name}`;
        if (!globalState.announcedProvisionKeys.has(key)) {
          globalState.announcedProvisionKeys.add(key);
          if (!anyModalOpen()) switchTab("runtimes");
          toast(`[CLI] 正在申请运行时 [${t.session_name}] (${t.requested_spec || ""})`, "info");
        }
      }
      continue;
    }

    const finKey = `${tid}:${t.finished_seq ?? 0}:${t.status}`;
    if (!globalState.handledProvisionFinishes.has(finKey)) {
      globalState.handledProvisionFinishes.add(finKey);
      newlyFinished = true;
      const prefix = isExternal ? "[CLI] " : "";
      if (t.status === "success") {
        toast(`${prefix}运行时 [${t.session_name}] 创建成功！`);
        if (globalState.overview && t.session_name) {
          const existing = globalState.overview.runtimes || [];
          const res = t.result || {};
          if (!existing.some((r) => r.session_name === t.session_name)) {
            globalState.overview.runtimes = [
              ...existing,
              {
                session_name: t.session_name,
                display_name: t.session_name,
                hardware: res.hardware || t.hardware || t.requested_spec || "GPU",
                shape: res.shape || t.shape || "Standard",
                variant: res.variant || t.variant || "GPU",
                endpoint: res.endpoint || t.endpoint || "正在同步...",
                status: "ONLINE",
                adopted: true,
                drive_mounted: typeof res.drive_mounted === "boolean" ? res.drive_mounted : null,
                forwards: [],
                keepalive: null,
              },
            ];
            renderOverview(globalState.overview);
          }
        }
      } else if (t.status === "error") {
        toast(`${prefix}运行时 [${t.session_name}] 创建失败: ${t.error}`, "err");
      }
    }
  }

  const anyRunning = tasks.some((t) => Boolean(t.running));
  if (!anyRunning && globalState.provisionPollTimer) {
    clearInterval(globalState.provisionPollTimer);
    globalState.provisionPollTimer = null;
  } else if (anyRunning && !globalState.provisionPollTimer) {
    globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
  }

  if (newlyFinished) {
    refreshOverviewBackground(false);
  }
}

async function dismissProvisionBox(taskId = "", btn = null) {
  // 立即局部移除卡片 DOM，不等待网络往返
  const listEl = document.getElementById("provision-list");
  if (listEl) {
    if (taskId) {
      const card = Array.from(listEl.querySelectorAll(".provision-card")).find(
        (el) => (el.dataset.taskId || "") === taskId
      );
      if (card) card.remove();
      if (!listEl.querySelector(".provision-card")) listEl.classList.add("hidden");
    } else {
      listEl.innerHTML = "";
      listEl.classList.add("hidden");
    }
  }
  try {
    const res = await api("/api/runtimes/provision-dismiss", "POST", taskId ? { task_id: taskId } : {});
    renderProvisionBox(res);
  } catch (err) {
    toast(err.message, "err");
  }
}

async function cancelProvision(taskId, btn) {
  await withBusy(btn, async () => {
    try {
      await api("/api/runtimes/provision-cancel", "POST", taskId ? { task_id: taskId } : {});
      toast("已发送取消请求", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

async function pollProvisionStatus() {
  if (document.hidden) return;
  try {
    const prov = await api("/api/runtimes/provision-status", "GET", null, 15000);
    globalState.provisionPollErrors = 0;
    handleProvisionStateUpdate(prov, "ui");
  } catch {
    globalState.provisionPollErrors += 1;
    if (globalState.provisionPollErrors >= 6 && globalState.provisionPollTimer) {
      clearInterval(globalState.provisionPollTimer);
      globalState.provisionPollTimer = null;
      toast("获取运行时申请状态连续失败，已暂停自动轮询，请点击刷新重试", "err");
    }
  }
}

/* ==================== 控制台执行 ==================== */

function setConsoleStatus(state, text, title = null) {
  const el = document.getElementById("console-status");
  if (el) {
    el.className = `term-status ${state ? `is-${state}` : ""}`;
    el.textContent = text;
  }
  if (title !== null) {
    const t = document.getElementById("console-term-title");
    if (t) t.textContent = title;
  }
}

function setDetectedTunnel(url) {
  const box = document.getElementById("detected-tunnel-box");
  if (!url || !box) return;
  globalState.detectedTunnelUrl = url;
  document.getElementById("detected-tunnel-url").textContent = url;
  box.classList.remove("hidden");
}

function clearDetectedTunnel() {
  const box = document.getElementById("detected-tunnel-box");
  globalState.detectedTunnelUrl = null;
  const urlEl = document.getElementById("detected-tunnel-url");
  if (urlEl) urlEl.textContent = "";
  if (box) box.classList.add("hidden");
}

async function stopConsoleExec() {
  const sn = globalState.execStreamSession || document.getElementById("console-session-select")?.value || "";
  if (globalState.execStreamController) {
    try {
      globalState.execStreamController.abort();
    } catch {}
    globalState.execStreamController = null;
  }
  if (!sn) return;
  try {
    const res = await api("/api/exec/stop", "POST", { session_name: sn }, 15000);
    if (res && res.interrupted) {
      toast("已中断远端执行进程", "info");
    } else {
      toast("已断开流式输出（远端未检测到活跃内核可中断）", "warn");
    }
  } catch (err) {
    toast(`发送停止信号失败: ${err.message}`, "err");
  }
}

const CONSOLE_AUTO_CLEAR_KEY = "colab_console_auto_clear";
const CONSOLE_PLACEHOLDER_TEXT = "等待执行命令...";

function isConsoleAutoClearEnabled() {
  const el = document.getElementById("console-auto-clear");
  return !!(el && el.checked);
}

function initConsoleAutoClearToggle() {
  const el = document.getElementById("console-auto-clear");
  if (!el) return;
  try {
    const saved = localStorage.getItem(CONSOLE_AUTO_CLEAR_KEY);
    el.checked = saved === "1";
  } catch {
    el.checked = false;
  }
  el.addEventListener("change", () => {
    try {
      localStorage.setItem(CONSOLE_AUTO_CLEAR_KEY, el.checked ? "1" : "0");
    } catch {}
  });
}

function prepareConsoleOutputForCommand(outEl, sessionName, runLabel, commandText) {
  if (!outEl) return;
  const autoClear = isConsoleAutoClearEnabled();
  const prevRaw = outEl.textContent || "";
  const prevTrim = prevRaw.trim();
  const hasHistory = !autoClear && prevTrim.length > 0 && prevTrim !== CONSOLE_PLACEHOLDER_TEXT;

  const ts = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const isPython = String(runLabel || "").toLowerCase().includes("python");
  const promptPrefix = isPython ? ">>> " : "$ ";
  const cleanCmd = String(commandText || "").trim();
  const cmdBlock = cleanCmd
    ? cleanCmd
        .split(/\r?\n/)
        .map((line, idx) => (idx === 0 ? `${promptPrefix}${line}` : `  ${line}`))
        .join("\n")
    : `${promptPrefix}(未提供命令)`;

  let prefix = "";
  if (hasHistory) {
    prefix = prevRaw.endsWith("\n") ? "" : "\n";
    prefix += "────────────────────────────────────────\n";
  }
  const banner = `[${ts}] [${sessionName} · ${runLabel}]\n${cmdBlock}\n`;
  let next = (hasHistory ? prevRaw + prefix : "") + banner;
  if (next.length > MAX_CONSOLE_CHARS) {
    const keepLen = Math.floor(MAX_CONSOLE_CHARS * 0.85);
    next = `[输出已超过 ${Math.round(MAX_CONSOLE_CHARS / 1000)}K 字符，已自动裁剪早期日志...]\n` + next.slice(-keepLen);
  }
  outEl.textContent = next;
  outEl.scrollTop = outEl.scrollHeight;
}

async function runConsoleSync() {
  const lockReason = getAuthLockReason();
  if (lockReason) return toast(lockReason, "warn");
  const sn = document.getElementById("console-session-select").value;
  const code = document.getElementById("console-code").value.trim();
  const language = document.getElementById("console-lang").value;
  let activeLs = globalState.activeLocalScript;
  if (!sn) return toast("请先选择一个已命名运行时会话", "warn");
  // 若用户在输入框中将命令彻底改成了与绑定脚本无关的命令，则按普通命令执行
  let overrideCmd = "";
  if (activeLs && activeLs.script_path) {
    const scriptFileName = activeLs.script_path.split(/[\\/]/).pop() || "";
    const origPreview = String(activeLs.preview_cmd || "").trim();
    if (code && scriptFileName && !code.toLowerCase().includes(scriptFileName.toLowerCase())) {
      activeLs = null;
    } else if (code && code !== origPreview) {
      overrideCmd = code;
    }
  }
  if (!activeLs && !code) return toast("请输入要执行的命令或代码", "warn");

  const btn = document.getElementById("btn-exec-sync");
  const stopBtn = document.getElementById("btn-exec-stop");
  const outEl = document.getElementById("console-output");

  const appendChunk = (text) => {
    if (!text) return;
    const nearBottom = outEl.scrollHeight - outEl.scrollTop - outEl.clientHeight < 64;
    let next = outEl.textContent + text;
    if (next.length > MAX_CONSOLE_CHARS) {
      const keepLen = Math.floor(MAX_CONSOLE_CHARS * 0.85);
      next = `[输出已超过 ${Math.round(MAX_CONSOLE_CHARS / 1000)}K 字符，已自动裁剪早期日志...]\n` + next.slice(-keepLen);
    }
    outEl.textContent = next;
    if (nearBottom) outEl.scrollTop = outEl.scrollHeight;
  };

  await withBusy(btn, async () => {
    // 必须在 withBusy 防重入检查通过后再初始化并写入全局 AbortController，防止重复触发覆写正在运行任务的句柄
    const controller = new AbortController();
    globalState.execStreamController = controller;
    globalState.execStreamSession = sn;
    if (stopBtn) stopBtn.classList.remove("hidden");
    const runLabel = activeLs ? `本地脚本 (${activeLs.script_path.split(/[\\/]/).pop()})` : language;
    const displayCmd = code || (activeLs && activeLs.preview_cmd) || "";
    prepareConsoleOutputForCommand(outEl, sn, runLabel, displayCmd);
    const connectingHint = `[连接中] 正在向 [${sn}] 建立流式 ${runLabel} 执行通道...\n`;
    let connectingHintActive = true;
    appendChunk(connectingHint);
    const clearConnectingHint = () => {
      if (!connectingHintActive) return;
      connectingHintActive = false;
      if (outEl.textContent.endsWith(connectingHint)) {
        outEl.textContent = outEl.textContent.slice(0, -connectingHint.length);
      }
    };
    setConsoleStatus("run", "流式执行中", `${sn} — ${runLabel}`);
    let receivedAnyChunk = false;
    let finished = false;
    try {
      const reqBody = { session_name: sn, code, language, idle_timeout: 600 };
      if (activeLs && activeLs.script_path) {
        reqBody.local_script = {
          script_path: activeLs.script_path,
          companion_py_path: activeLs.companion_py_path || "",
          script_args: activeLs.script_args || {},
          extra_args: activeLs.extra_args || "",
          override_command: overrideCmd,
        };
      }
      const streamHeaders = {
        "Content-Type": "application/json",
        "X-Colab-Source": "ui",
      };
      const apiToken = getApiToken();
      if (apiToken) streamHeaders["X-Colab-Token"] = apiToken;
      const resp = await fetch("/api/exec/stream", {
        method: "POST",
        headers: streamHeaders,
        body: JSON.stringify(reqBody),
        signal: controller.signal,
      });
      if (!resp.ok || !resp.body) {
        const errText = await resp.text().catch(() => "");
        throw new Error(errText || `HTTP ${resp.status}`);
      }

      const reader = resp.body.getReader();
      const decoder = new TextDecoder("utf-8");
      let buf = "";

      const handleFrame = (rawFrame) => {
        const lines = rawFrame.split(/\r?\n/);
        let evType = "message";
        const dataLines = [];
        for (const line of lines) {
          if (line.startsWith("event:")) evType = line.slice(6).trim();
          else if (line.startsWith("data:")) dataLines.push(line.slice(5).trimStart());
        }
        if (!dataLines.length) return;
        let payload = null;
        try {
          payload = JSON.parse(dataLines.join("\n"));
        } catch {
          return;
        }
        const t = payload.type || evType;
        if (t === "started") {
          clearConnectingHint();
          return;
        }
        if (t === "chunk") {
          if (!receivedAnyChunk) {
            receivedAnyChunk = true;
            clearConnectingHint();
          }
          if (payload.text) appendChunk(payload.text);
          if (payload.detected_tunnel_url) setDetectedTunnel(payload.detected_tunnel_url);
          return;
        }
        if (t === "done") {
          clearConnectingHint();
          finished = true;
          if (payload.detected_tunnel_url) setDetectedTunnel(payload.detected_tunnel_url);
          const sec = payload.elapsed_sec ?? "--";
          if (payload.cancelled) {
            appendChunk(`\n=== 已手动停止执行 (耗时 ${sec}s) ===\n`);
            setConsoleStatus("warn", `已停止 · ${sec}s`);
          } else if (payload.ok) {
            appendChunk(`${outEl.textContent && !outEl.textContent.endsWith("\n") ? "\n" : ""}=== 执行成功 (耗时 ${sec}s) ===\n`);
            setConsoleStatus("ok", `成功 · ${sec}s`);
          } else {
            const extraErr = payload.error ? ` · ${payload.error}` : "";
            appendChunk(`${outEl.textContent && !outEl.textContent.endsWith("\n") ? "\n" : ""}=== 执行失败 (退出码 ${payload.returncode ?? -1}, 耗时 ${sec}s)${extraErr} ===\n`);
            setConsoleStatus("err", `失败 · rc=${payload.returncode ?? -1}`);
          }
          return;
        }
        if (t === "error") {
          clearConnectingHint();
          finished = true;
          appendChunk(`\n[错误] ${payload.error || "远端执行失败"}\n`);
          setConsoleStatus("err", "错误");
        }
      };

      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buf += decoder.decode(value, { stream: true });
        let sepIdx;
        while ((sepIdx = buf.indexOf("\n\n")) !== -1) {
          const frame = buf.slice(0, sepIdx);
          buf = buf.slice(sepIdx + 2);
          if (frame.trim() && !frame.trim().startsWith(":")) {
            handleFrame(frame);
          }
        }
      }
      if (buf.trim() && !buf.trim().startsWith(":")) {
        handleFrame(buf);
      }
      if (!finished) {
        setConsoleStatus("ok", "已结束");
      }
    } catch (err) {
      clearConnectingHint();
      if (err && err.name === "AbortError") {
        appendChunk("\n=== 已停止执行 ===\n");
        setConsoleStatus("warn", "已停止");
      } else {
        appendChunk(`\n[错误] ${err.message}\n`);
        setConsoleStatus("err", "错误");
      }
    } finally {
      if (stopBtn) stopBtn.classList.add("hidden");
      if (globalState.execStreamController === controller) {
        globalState.execStreamController = null;
      }
      globalState.execStreamSession = "";
    }
  });
}

/* ==================== CLI 一键安装与设置 ==================== */

function appendInstallLog(line) {
  const logEl = document.getElementById("install-log-output");
  if (!logEl) return;
  const ts = new Date().toLocaleTimeString("zh-CN", { hour12: false });
  const prev = logEl.textContent || "";
  const placeholder = "点击上方对应卡片中的安装";
  logEl.textContent = prev.startsWith(placeholder) ? `[${ts}] ${line}` : `${prev}\n[${ts}] ${line}`;
  logEl.scrollTop = logEl.scrollHeight;
}

async function installEnvComponent(component, btn) {
  try {
    const res = await api("/api/env/install-component", "POST", { component, method: "auto", upgrade: true });
    if (!res.started) {
      return toast(res.message || "已有安装/升级任务正在运行中", "warn");
    }
    toast(res.message, "info");
    globalState.installingComponent = component;
    if (globalState.overview?.env) {
      renderEnvChecks(globalState.overview.env);
    } else if (btn) {
      setBusy(btn, true);
    }
    if (globalState.installPollTimer) clearInterval(globalState.installPollTimer);
    globalState.installPollTimer = setInterval(pollInstallStatus, 1000);
    pollInstallStatus();
  } catch (err) {
    toast(`启动任务失败: ${err.message}`, "err");
  }
}

async function generateSshKeyFromCard(btn) {
  let succeeded = false;
  await withBusy(btn, async () => {
    try {
      const res = await api("/api/env/ssh-keygen", "POST");
      appendInstallLog(`${res.message}${res.pubkey_path ? ` (${res.pubkey_path})` : ""}`);
      if (globalState.overview) {
        globalState.overview.env = globalState.overview.env || {};
        globalState.overview.env.ssh_key_exists = true;
        if (res.pubkey_path) globalState.overview.env.ssh_pubkey_path = res.pubkey_path;
        renderOverview(globalState.overview);
        renderEnvChecks(globalState.overview.env);
      }
      toast(res.message);
      succeeded = true;
    } catch (err) {
      appendInstallLog(`[错误] 生成 SSH 密钥失败: ${err.message}`);
      toast(err.message, "err");
    }
  });
  if (succeeded) refreshOverviewBackground(true);
}

async function promptAddAccountFromEnv() {
  document.getElementById("btn-add-account")?.click();
}

async function pollInstallStatus() {
  if (document.hidden) return;
  try {
    const snap = await api("/api/env/install-status", "GET", null, 15000);
    globalState.installPollErrors = 0;
    const logEl = document.getElementById("install-log-output");
    if (logEl) {
      logEl.textContent = (snap.logs || []).join("\n") || "准备中...";
      logEl.scrollTop = logEl.scrollHeight;
    }
    if (!snap.running && globalState.installPollTimer) {
      clearInterval(globalState.installPollTimer);
      globalState.installPollTimer = null;
      globalState.installingComponent = "";
      document.querySelectorAll("[data-env-comp]").forEach((el) => setBusy(el, false));
      const names = { uv: "uv 包管理器", colab: "google-colab-cli", openssh: "Windows OpenSSH" };
      const label = names[snap.component] || "组件";
      if (snap.status === "success") {
        if (snap.environment) {
          if (globalState.overview) {
            globalState.overview.env = snap.environment;
            renderOverview(globalState.overview);
            syncEnvAuthCardFromAccounts(globalState.overview.accounts || []);
          } else {
            renderEnvChecks(snap.environment);
          }
        }
        toast(`${label} 安装 / 升级成功！`);
        refreshOverviewBackground(true);
      } else if (snap.status === "error") {
        if (globalState.overview?.env) renderEnvChecks(globalState.overview.env);
        toast(`${label} 安装失败: ${snap.error}`, "err");
      }
    }
  } catch {
    globalState.installPollErrors += 1;
    if (globalState.installPollErrors >= 5) {
      if (globalState.installPollTimer) {
        clearInterval(globalState.installPollTimer);
        globalState.installPollTimer = null;
      }
      globalState.installingComponent = "";
      document.querySelectorAll("[data-env-comp]").forEach((el) => setBusy(el, false));
      if (globalState.overview?.env) renderEnvChecks(globalState.overview.env);
      toast("获取安装状态连续失败，已恢复按钮状态，请检查后端服务后重试", "err");
    }
  }
}

async function loadSettingsUI() {
  const cfg = await api("/api/settings");
  globalState.settings = cfg;
  globalState.presets = cfg.preset_scripts || [];
  globalState.forwardPresets = cfg.forward_presets || [];
  applyTheme(cfg.theme || "light");
  document.getElementById("set-colab-exe").value = cfg.colab_exe || "";
  document.getElementById("set-proxy-url").value = cfg.proxy_url || "";
  document.getElementById("set-ka-interval").value = cfg.keepalive_interval_sec || 600;
  const closeSel = document.getElementById("set-close-action");
  if (closeSel) closeSel.value = cfg.close_action || "ask";
  const authSel = document.getElementById("set-browser-authuser");
  if (authSel) authSel.value = cfg.browser_authuser || "";
  renderPresets();
  renderForwardPresets();
}

async function switchAccount(name, btn) {
  let succeeded = false;
  await withBusy(btn, async () => {
    try {
      await api("/api/accounts/switch", "POST", { account_name: name });
      if (globalState.overview) {
        const nextAccounts = (globalState.overview.accounts || []).map((a) => ({
          ...a,
          active: a.name === name,
        }));
        globalState.overview.accounts = nextAccounts;
        renderAccounts(nextAccounts);
        syncEnvAuthCardFromAccounts(nextAccounts);
        renderOverview(globalState.overview);
      }
      toast(`已切换至账号 ${name}`);
      succeeded = true;
    } catch (err) {
      toast(`切换失败: ${err.message}`, "err");
    }
  });
  if (succeeded) refreshOverviewBackground(false);
}

async function reloginAccount(name, btn) {
  await withBusy(btn, async () => {
    try {
      await api("/api/env/account-login", "POST", { account_name: name, is_new: false });
      toast("已打开终端授权窗口，请按提示完成登录", "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });
}

async function removeAccount(name, isActive, btn) {
  const tip = isActive
    ? `「${name}」是当前活跃账号，确定要强制删除该账号及其本地登录状态吗？`
    : `确定要删除备用账号「${name}」吗？`;
  const ok = await confirmDialog({ title: "删除账号", message: tip, okText: "删除", danger: true });
  if (!ok) return;
  let succeeded = false;
  await withBusy(btn, async () => {
    try {
      await api("/api/accounts/remove", "POST", { account_name: name });
      if (globalState.overview) {
        const remaining = (globalState.overview.accounts || []).filter((a) => a.name !== name);
        if (isActive && remaining.length && !remaining.some((a) => a.active)) {
          remaining[0] = { ...remaining[0], active: true };
        }
        globalState.overview.accounts = remaining;
        renderAccounts(remaining);
        syncEnvAuthCardFromAccounts(remaining);
        renderOverview(globalState.overview);
      }
      toast(`已删除账号 [${name}]`);
      succeeded = true;
    } catch (err) {
      toast(`删除账号失败: ${err.message}`, "err");
    }
  });
  if (succeeded) refreshOverviewBackground(true);
}

/* ==================== 自定义下拉框（替代原生 OS select 弹出菜单） ==================== */

let activeCustomSelect = null;

function closeActiveCustomSelect() {
  if (!activeCustomSelect) return false;
  const { close } = activeCustomSelect;
  close();
  return true;
}

function enhanceSelect(sel) {
  if (!sel || sel.dataset.cselectInit === "1" || sel.classList.contains("hidden")) return;
  sel.dataset.cselectInit = "1";

  const wrap = document.createElement("div");
  wrap.className = "cselect-wrap";
  if (sel.style.width) {
    wrap.style.width = sel.style.width;
    wrap.style.flex = "0 0 auto";
  }

  sel.parentNode.insertBefore(wrap, sel);
  wrap.appendChild(sel);
  sel.classList.add("cselect-native");
  sel.tabIndex = -1;

  const btn = document.createElement("button");
  btn.type = "button";
  btn.className = "cselect-btn";
  btn.setAttribute("aria-haspopup", "listbox");
  btn.setAttribute("aria-expanded", "false");
  btn.innerHTML =
    `<span class="cselect-label"></span>` +
    `<svg class="cselect-arrow" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="m6 9 6 6 6-6"/></svg>`;
  wrap.appendChild(btn);

  const labelEl = btn.querySelector(".cselect-label");
  let menu = null;
  let focusedIdx = -1;

  const syncState = () => {
    const selectedOpt =
      sel.selectedIndex >= 0 && sel.options[sel.selectedIndex]
        ? sel.options[sel.selectedIndex]
        : sel.options[0] || null;
    labelEl.textContent = selectedOpt ? selectedOpt.textContent.trim() : "";
    btn.disabled = Boolean(sel.disabled);
    if (menu) renderMenuOptions();
  };

  const renderMenuOptions = () => {
    if (!menu) return;
    menu.innerHTML = "";
    const curVal = sel.value;
    Array.from(sel.options).forEach((opt, idx) => {
      const item = document.createElement("button");
      item.type = "button";
      item.className = "cselect-opt";
      item.setAttribute("role", "option");
      const isSelected = idx === sel.selectedIndex || (opt.value === curVal && sel.selectedIndex < 0);
      if (isSelected) {
        item.classList.add("is-selected");
        item.setAttribute("aria-selected", "true");
        if (focusedIdx < 0) focusedIdx = idx;
      } else {
        item.setAttribute("aria-selected", "false");
      }
      if (opt.disabled) item.disabled = true;

      const textSpan = document.createElement("span");
      textSpan.className = "cselect-opt-text";
      textSpan.textContent = opt.textContent.trim();

      item.appendChild(textSpan);
      item.insertAdjacentHTML(
        "beforeend",
        `<svg class="cselect-check" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.5" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M20 6 9 17l-5-5"/></svg>`
      );

      item.addEventListener("click", (e) => {
        e.preventDefault();
        e.stopPropagation();
        if (opt.disabled) return;
        const changed = sel.value !== opt.value || sel.selectedIndex !== idx;
        sel.selectedIndex = idx;
        sel.value = opt.value;
        closeMenu(true);
        if (changed) {
          sel.dispatchEvent(new Event("change", { bubbles: true }));
        }
      });
      menu.appendChild(item);
    });
    updateFocusedOption(focusedIdx);
  };

  const updateFocusedOption = (nextIdx) => {
    if (!menu) return;
    const opts = Array.from(menu.querySelectorAll(".cselect-opt"));
    if (!opts.length) return;
    const clamped = Math.max(0, Math.min(nextIdx, opts.length - 1));
    focusedIdx = clamped;
    opts.forEach((el, i) => el.classList.toggle("is-focused", i === clamped));
    opts[clamped]?.scrollIntoView({ block: "nearest" });
  };

  const positionMenu = () => {
    if (!menu) return;
    const rect = btn.getBoundingClientRect();
    const gap = 6;
    const vw = window.innerWidth;
    const vh = window.innerHeight;
    const minW = Math.max(rect.width, 140);
    menu.style.minWidth = `${minW}px`;
    menu.style.maxWidth = `${Math.max(minW, Math.min(vw - 16, 420))}px`;

    const menuH = Math.min(menu.scrollHeight || 220, 260);
    const spaceBelow = vh - rect.bottom - gap - 8;
    const spaceAbove = rect.top - gap - 8;
    const openUp = spaceBelow < menuH && spaceAbove > spaceBelow;
    const top = openUp
      ? Math.max(8, rect.top - Math.min(menuH, spaceAbove) - gap)
      : Math.min(vh - 8 - Math.min(menuH, spaceBelow), rect.bottom + gap);

    const menuW = Math.max(menu.offsetWidth || minW, minW);
    const left = Math.max(8, Math.min(rect.left, vw - menuW - 8));
    menu.style.top = `${Math.round(top)}px`;
    menu.style.left = `${Math.round(left)}px`;
    menu.style.maxHeight = `${Math.max(110, Math.min(260, openUp ? spaceAbove : spaceBelow))}px`;
  };

  const closeMenu = (restoreFocus = false) => {
    if (!menu) return;
    menu.remove();
    menu = null;
    focusedIdx = -1;
    btn.setAttribute("aria-expanded", "false");
    if (activeCustomSelect && activeCustomSelect.sel === sel) {
      activeCustomSelect = null;
    }
    if (restoreFocus && !btn.disabled) btn.focus();
  };

  const openMenu = () => {
    if (btn.disabled) return;
    if (activeCustomSelect && activeCustomSelect.sel === sel) {
      closeMenu(false);
      return;
    }
    closeActiveCustomSelect();
    focusedIdx = sel.selectedIndex;
    menu = document.createElement("div");
    menu.className = "cselect-menu";
    menu.setAttribute("role", "listbox");
    document.body.appendChild(menu);
    btn.setAttribute("aria-expanded", "true");
    renderMenuOptions();
    positionMenu();
    activeCustomSelect = { sel, btn, menu, close: () => closeMenu(false) };
  };

  btn.addEventListener("click", (e) => {
    e.preventDefault();
    e.stopPropagation();
    openMenu();
  });

  btn.addEventListener("keydown", (e) => {
    if (["Enter", " ", "ArrowDown", "ArrowUp"].includes(e.key)) {
      e.preventDefault();
      if (!menu) {
        openMenu();
        return;
      }
      if (e.key === "ArrowDown") {
        updateFocusedOption((focusedIdx < 0 ? 0 : focusedIdx + 1));
      } else if (e.key === "ArrowUp") {
        updateFocusedOption((focusedIdx < 0 ? 0 : focusedIdx - 1));
      } else if (e.key === "Enter" || e.key === " ") {
        const opts = menu.querySelectorAll(".cselect-opt");
        if (focusedIdx >= 0 && opts[focusedIdx]) opts[focusedIdx].click();
      }
    } else if (e.key === "Tab" && menu) {
      closeMenu(false);
    }
  });

  // 将对原生 select.value / selectedIndex 的读写同步到视觉按钮
  const valueDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "value");
  if (valueDesc && valueDesc.get && valueDesc.set) {
    Object.defineProperty(sel, "value", {
      configurable: true,
      get() {
        return valueDesc.get.call(this);
      },
      set(val) {
        valueDesc.set.call(this, val);
        syncState();
      },
    });
  }
  const idxDesc = Object.getOwnPropertyDescriptor(HTMLSelectElement.prototype, "selectedIndex");
  if (idxDesc && idxDesc.get && idxDesc.set) {
    Object.defineProperty(sel, "selectedIndex", {
      configurable: true,
      get() {
        return idxDesc.get.call(this);
      },
      set(val) {
        idxDesc.set.call(this, val);
        syncState();
      },
    });
  }

  sel.addEventListener("change", syncState);
  sel.addEventListener("focus", () => {
    if (!btn.disabled) btn.focus();
  });

  const observer = new MutationObserver(() => syncState());
  observer.observe(sel, {
    childList: true,
    subtree: true,
    characterData: true,
    attributes: true,
    attributeFilter: ["disabled"],
  });

  syncState();
}

function initCustomSelects() {
  document.querySelectorAll("select").forEach(enhanceSelect);
  document.addEventListener("pointerdown", (e) => {
    if (!activeCustomSelect) return;
    const { menu, btn } = activeCustomSelect;
    if (menu.contains(e.target) || btn.contains(e.target)) return;
    closeActiveCustomSelect();
  });
  window.addEventListener(
    "scroll",
    (e) => {
      if (!activeCustomSelect) return;
      if (e.target === activeCustomSelect.menu || activeCustomSelect.menu.contains(e.target)) return;
      closeActiveCustomSelect();
    },
    true
  );
  window.addEventListener("resize", () => closeActiveCustomSelect());
}

/* ==================== 事件绑定 ==================== */

document.addEventListener("DOMContentLoaded", async () => {
  initCustomSelects();
  setHeaderActionsSyncing(true);
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });
  try {
    const lastTab = localStorage.getItem(LS_LAST_TAB);
    if (lastTab && document.getElementById(`tab-${lastTab}`)) switchTab(lastTab);
  } catch {}

  document.getElementById("btn-theme-toggle").addEventListener("click", toggleTheme);
  document.getElementById("btn-global-refresh").addEventListener("click", () => refreshOverview(true, false));

  // 自动刷新（默认开启）
  const autoChk = document.getElementById("chk-auto-refresh");
  let autoOn = true;
  try {
    autoOn = localStorage.getItem(LS_AUTO_REFRESH) !== "0";
  } catch {}
  autoChk.checked = autoOn;
  autoChk.addEventListener("change", () => setupAutoRefresh(autoChk.checked));
  setupAutoRefresh(autoOn);
  document.addEventListener("visibilitychange", () => {
    if (!document.hidden && autoChk.checked && globalState.lastRefreshAt) {
      if (Date.now() - globalState.lastRefreshAt.getTime() > AUTO_REFRESH_MS) refreshOverview(false, false);
    }
    if (!document.hidden && typeof pollAllRuntimeMetrics === "function") {
      pollAllRuntimeMetrics(false);
    }
    if (!document.hidden) {
      if (!globalState.eventSource || globalState.eventSource.readyState === EventSource.CLOSED) {
        connectServerEvents();
      }
      checkExternalServerSync();
    }
  });

  // 通用确认 / 输入弹窗
  document.getElementById("confirm-ok").addEventListener("click", () => confirmResolver && confirmResolver(true));
  document.getElementById("confirm-cancel").addEventListener("click", () => confirmResolver && confirmResolver(false));
  document.getElementById("prompt-ok").addEventListener("click", () => {
    if (promptResolver) promptResolver(document.getElementById("prompt-input").value);
  });
  document.getElementById("prompt-cancel").addEventListener("click", () => promptResolver && promptResolver(null));
  document.getElementById("prompt-input").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && promptResolver) {
      e.preventDefault();
      promptResolver(e.target.value);
    }
  });

  // 点击遮罩关闭弹窗
  document.querySelectorAll(".modal").forEach((modal) => {
    modal.addEventListener("mousedown", (e) => {
      if (e.target !== modal) return;
      if (modal.id === "modal-confirm") return confirmResolver && confirmResolver(false);
      if (modal.id === "modal-prompt") return promptResolver && promptResolver(null);
      closeModals();
    });
  });

  // 全局快捷键
  document.addEventListener("keydown", (e) => {
    if (e.key === "Escape") {
      if (closeActiveCustomSelect()) {
        e.preventDefault();
        return;
      }
      if (confirmResolver) return confirmResolver(false);
      if (promptResolver) return promptResolver(null);
      if (anyModalOpen()) return closeModals();
    }
    if (e.key === "F5") {
      e.preventDefault();
      refreshOverview(true, false);
      return;
    }
    if (e.altKey && !e.ctrlKey && ["1", "2", "3", "4"].includes(e.key) && !anyModalOpen()) {
      e.preventDefault();
      switchTab(["runtimes", "console", "setup", "accounts"][Number(e.key) - 1]);
    }
  });

  const sessionNameInput = document.getElementById("new-session-name");
  const gpuSelect = document.getElementById("new-gpu");
  const runtimeTypeSelect = document.getElementById("new-runtime-type");
  const runtimeVersionSelect = document.getElementById("new-runtime-version");
  const a100OnlyGroup = document.getElementById("new-a100-only-group");
  const avoid40gCheckbox = document.getElementById("new-avoid-a100-40g");
  const highMemCheckbox = document.getElementById("new-high-mem");
  const highMemLabel = document.getElementById("new-high-mem-label");
  const highMemHint = document.getElementById("new-high-mem-hint");
  const autoMountCheckbox = document.getElementById("new-auto-mount-drive");
  const notifyCheckbox = document.getElementById("new-notify-on-success");
  const gpuPicker = document.getElementById("gpu-picker");
  const gpuEligibilityHint = document.getElementById("gpu-eligibility-hint");
  let userPreferredHighMem = false;

  const ACCELERATOR_META = {
    L4: { name: "L4", vram: "24GB VRAM", kind: "gpu" },
    T4: { name: "T4", vram: "16GB VRAM", kind: "gpu" },
    G4: { name: "G4", vram: "96GB RTX PRO 6000", kind: "gpu" },
    A100: { name: "A100", vram: "40GB / 80GB", kind: "gpu" },
    H100: { name: "H100", vram: "80GB VRAM", kind: "gpu" },
    V6E1: { name: "V6E1", vram: "TPU v6e-1", kind: "tpu" },
    V5E1: { name: "V5E1", vram: "TPU v5e-1", kind: "tpu" },
    CPU: { name: "CPU", vram: "免费 · 0 CCU/h", kind: "cpu" },
  };
  const DEFAULT_ORDER = ["L4", "T4", "G4", "A100", "H100", "V6E1", "V5E1", "CPU"];

  function buildEligibleAcceleratorList(usage) {
    if (!usage || !Array.isArray(usage.eligible_gpus)) {
      return ["L4", "T4", "G4", "A100", "H100", "CPU"].map((code) => ({
        code,
        ...ACCELERATOR_META[code],
      }));
    }
    const eligibleGpuSet = new Set(usage.eligible_gpus.map((x) => String(x).toUpperCase()));
    const eligibleTpuSet = new Set((usage.eligible_tpus || []).map((x) => String(x).toUpperCase()));
    const combined = new Set([...eligibleGpuSet, ...eligibleTpuSet, "CPU"]);
    const ordered = [];
    for (const code of DEFAULT_ORDER) {
      if (combined.has(code)) {
        ordered.push({ code, ...ACCELERATOR_META[code] });
        combined.delete(code);
      }
    }
    for (const extra of combined) {
      const isTpu = eligibleTpuSet.has(extra) || extra.startsWith("V");
      ordered.push({
        code: extra,
        name: extra,
        vram: isTpu ? "TPU 加速器" : "GPU 加速器",
        kind: isTpu ? "tpu" : "gpu",
      });
    }
    return ordered;
  }

  function renderHardwareOptionsFromOverview() {
    const usage = globalState.overview?.usage || null;
    const activeAcc = (globalState.overview?.accounts || []).find((a) => a.active);
    const items = buildEligibleAcceleratorList(usage);
    const prev = gpuSelect.value;

    gpuSelect.innerHTML = items
      .map((item) => `<option value="${escapeHtml(item.code)}" data-kind="${escapeHtml(item.kind)}">${escapeHtml(item.name)} · ${escapeHtml(item.vram)}</option>`)
      .join("");
    gpuPicker.innerHTML = items
      .map(
        (item) =>
          `<button type="button" class="gpu-opt" data-gpu="${escapeHtml(item.code)}" data-kind="${escapeHtml(item.kind)}"><span class="gpu-name">${escapeHtml(item.name)}</span><span class="gpu-vram">${escapeHtml(item.vram)}</span></button>`
      )
      .join("");

    if (items.some((i) => i.code === prev)) {
      gpuSelect.value = prev;
    } else if (items.length) {
      gpuSelect.value = items[0].code;
    }

    if (gpuEligibilityHint) {
      if (usage && Array.isArray(usage.eligible_gpus)) {
        const who = activeAcc?.name ? `账号 ${activeAcc.name}` : "当前账号";
        const excluded = (usage.ineligible_gpus || []).filter(Boolean);
        gpuEligibilityHint.textContent = excluded.length
          ? `${who}可用（已隐藏不可用: ${excluded.join(" / ")}）`
          : `已按${who}权限过滤`;
      } else {
        gpuEligibilityHint.textContent = "";
      }
    }

    const rtOpts = globalState.overview?.runtime_options;
    if (rtOpts) {
      if (runtimeTypeSelect && Array.isArray(rtOpts.runtime_types) && rtOpts.runtime_types.length) {
        const prevType = runtimeTypeSelect.value || "python3";
        runtimeTypeSelect.innerHTML = rtOpts.runtime_types
          .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
          .join("");
        runtimeTypeSelect.value = rtOpts.runtime_types.some((o) => o.value === prevType) ? prevType : rtOpts.runtime_types[0].value;
      }
      if (runtimeVersionSelect && Array.isArray(rtOpts.runtime_versions) && rtOpts.runtime_versions.length) {
        const prevVer = runtimeVersionSelect.value ?? "";
        runtimeVersionSelect.innerHTML = rtOpts.runtime_versions
          .map((o) => `<option value="${escapeHtml(o.value)}">${escapeHtml(o.label)}</option>`)
          .join("");
        runtimeVersionSelect.value = rtOpts.runtime_versions.some((o) => o.value === prevVer) ? prevVer : "";
      }
    }

    syncGpuPicker();
  }
  window.renderHardwareOptionsFromOverview = renderHardwareOptionsFromOverview;

  function randomShortCode(len = 4) {
    const chars = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789";
    let res = "";
    for (let i = 0; i < len; i += 1) {
      res += chars[Math.floor(Math.random() * chars.length)];
    }
    return res;
  }

  function buildHardwareSessionName(hw, keepExistingSuffix = false) {
    const prefix = String(hw || "L4").trim().toUpperCase();
    const cur = sessionNameInput.value.trim();
    const m = cur.match(/^[A-Z0-9_]+-([A-Za-z0-9]{4})$/i);
    if (keepExistingSuffix && m) {
      return `${prefix}-${m[1].toUpperCase()}`;
    }
    const used = new Set((globalState.overview?.runtimes || []).map((r) => String(r.session_name || "").toUpperCase()));
    for (let i = 0; i < 10; i += 1) {
      const candidate = `${prefix}-${randomShortCode(4)}`;
      if (!used.has(candidate.toUpperCase())) return candidate;
    }
    return `${prefix}-${randomShortCode(4)}`;
  }

  function syncGpuPicker() {
    gpuPicker.querySelectorAll(".gpu-opt").forEach((b) => {
      b.classList.toggle("selected", b.dataset.gpu === gpuSelect.value);
    });
  }

  function syncHighMemAvailability(gpuCode) {
    const hw = String(gpuCode || "L4").toUpperCase();
    const fixedSet = new Set(
      (globalState.overview?.runtime_options?.high_mem_fixed_accelerators || ["L4", "G4", "H100", "V28", "V5E1", "V6E1"]).map(
        (x) => String(x).toUpperCase()
      )
    );
    const balance = globalState.overview?.usage?.balance_cu;
    if (fixedSet.has(hw)) {
      // 与 Colab 网页端 c_c()/e0c() 一致：固定单规格高内存硬件强制选中且不可取消
      highMemCheckbox.checked = true;
      highMemCheckbox.disabled = true;
      highMemLabel.classList.add("is-disabled");
      highMemHint.textContent = "（固定高内存规格）";
    } else if (balance != null && balance <= 0) {
      // 与 Colab 网页端 uU(subscription) 一致：无付费 CU 余额时无法选用高内存
      highMemCheckbox.checked = false;
      highMemCheckbox.disabled = true;
      highMemLabel.classList.add("is-disabled");
      highMemHint.textContent = "（需付费算力额度）";
    } else {
      highMemCheckbox.disabled = false;
      highMemCheckbox.checked = userPreferredHighMem;
      highMemLabel.classList.remove("is-disabled");
      highMemHint.textContent = "";
    }
  }

  highMemCheckbox.addEventListener("change", () => {
    if (!highMemCheckbox.disabled) {
      userPreferredHighMem = highMemCheckbox.checked;
    }
  });

  function syncNewRuntimeModalFields({ resetName = false, hardwareChanged = false } = {}) {
    const gpu = gpuSelect.value;
    const isA100 = gpu === "A100";
    a100OnlyGroup.classList.toggle("hidden", !isA100);
    if (!isA100) {
      avoid40gCheckbox.checked = false;
    }
    syncHighMemAvailability(gpu);
    if (resetName) {
      sessionNameInput.dataset.manual = "false";
      sessionNameInput.value = buildHardwareSessionName(gpu, false);
    } else if (hardwareChanged) {
      const cur = sessionNameInput.value.trim();
      const isAutoFmt = /^[A-Z0-9_]+-[A-Za-z0-9]{4}$/i.test(cur);
      if (sessionNameInput.dataset.manual !== "true" || !cur || isAutoFmt) {
        sessionNameInput.dataset.manual = "false";
        sessionNameInput.value = buildHardwareSessionName(gpu, isAutoFmt);
      }
    }
    syncGpuPicker();
  }

  sessionNameInput.addEventListener("input", () => {
    const cur = sessionNameInput.value.trim();
    const isAutoFmt = /^[A-Z0-9_]+-[A-Za-z0-9]{4}$/i.test(cur);
    sessionNameInput.dataset.manual = cur && !isAutoFmt ? "true" : "false";
  });

  gpuSelect.addEventListener("change", () => {
    syncNewRuntimeModalFields({ hardwareChanged: true });
  });

  gpuPicker.addEventListener("click", (e) => {
    const opt = e.target.closest(".gpu-opt");
    if (!opt || opt.dataset.gpu === gpuSelect.value) return;
    gpuSelect.value = opt.dataset.gpu;
    gpuSelect.dispatchEvent(new Event("change"));
  });

  document.getElementById("btn-open-new-modal").addEventListener("click", () => {
    renderHardwareOptionsFromOverview();
    syncNewRuntimeModalFields({ resetName: true });
    openModal("modal-new");
  });

  document.getElementById("btn-confirm-new").addEventListener("click", async () => {
    const hwCode = gpuSelect.value;
    const selectedOpt = gpuSelect.options[gpuSelect.selectedIndex];
    const hwKind = selectedOpt?.dataset?.kind || ACCELERATOR_META[hwCode]?.kind || "gpu";
    const gpu = hwKind === "tpu" ? null : hwCode;
    const tpu = hwKind === "tpu" ? hwCode : null;
    const runtime_type = runtimeTypeSelect ? runtimeTypeSelect.value : "python3";
    const runtime_version = runtimeVersionSelect ? runtimeVersionSelect.value : "";
    const session_name = sessionNameInput.value.trim() || buildHardwareSessionName(hwCode, false);
    const high_mem = !highMemCheckbox.disabled && highMemCheckbox.checked;
    const max_retries = Math.min(999, Math.max(1, Math.round(Number(document.getElementById("new-max-retries").value) || 3)));
    const retry_delay_sec = Math.min(600, Math.max(1, Math.round(Number(document.getElementById("new-retry-delay").value) || 5)));
    const avoid_40g = hwCode === "A100" && avoid40gCheckbox.checked;
    const min_vram_gb = avoid_40g ? 50 : 0;
    const mismatch_action = document.getElementById("new-mismatch-action").value;
    const auto_mount_drive = Boolean(autoMountCheckbox?.checked);
    const notify_on_success = Boolean(notifyCheckbox?.checked);

    closeModals();
    try {
      const prov = await api("/api/runtimes/create", "POST", {
        session_name,
        gpu,
        tpu,
        high_mem,
        runtime_type,
        runtime_version,
        max_retries,
        retry_delay_sec,
        min_vram_gb,
        avoid_40g,
        auto_mount_drive,
        mismatch_action,
        notify_on_success,
      });
      renderProvisionBox(prov);
      switchTab("runtimes");
      toast(`已开始申请 ${hwCode} 运行时 [${session_name}]`, "info");
      if (!globalState.provisionPollTimer) {
        globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
      }
    } catch (err) {
      toast(`启动申请失败: ${err.message}`, "err");
    }
  });

  // 端口转发弹窗：常用端口自定义增删与输入框联动
  document.getElementById("btn-toggle-add-fw-preset")?.addEventListener("click", () => toggleAddForwardPreset());
  document.getElementById("btn-cancel-fw-preset")?.addEventListener("click", () => toggleAddForwardPreset(false));
  document.getElementById("btn-save-fw-preset")?.addEventListener("click", saveForwardPreset);
  document.getElementById("fw-remote-port")?.addEventListener("input", renderForwardPresets);
  document.getElementById("fw-local-port")?.addEventListener("input", renderForwardPresets);

  document.getElementById("btn-confirm-forward").addEventListener("click", async () => {
    const session_name = document.getElementById("fw-session-name").value;
    const remote_port = Number(document.getElementById("fw-remote-port").value);
    const local_port = Number(document.getElementById("fw-local-port").value);
    const valid = (p) => Number.isInteger(p) && p >= 1 && p <= 65535;
    if (!valid(remote_port) || !valid(local_port)) return toast("端口号需为 1 – 65535 之间的整数", "warn");
    closeModals();
    const pendingId = `pf_${Date.now()}_${Math.random().toString(36).slice(2, 7)}`;
    const pendingEntry = {
      pending_id: pendingId,
      pending: true,
      session_name,
      remote_port,
      local_port,
      local_url: `http://127.0.0.1:${local_port}`,
    };
    globalState.pendingForwards = [
      pendingEntry,
      ...(globalState.pendingForwards || []).filter((p) => Number(p.local_port) !== Number(local_port)),
    ];
    renderForwardsList();
    document.getElementById("forwards-list")?.scrollIntoView({ behavior: "smooth", block: "nearest" });
    toast(`正在建立本地转发 127.0.0.1:${local_port} -> ${session_name}:${remote_port}...`, "info");
    try {
      const fw = await api("/api/forwards/start", "POST", { session_name, remote_port, local_port });
      globalState.pendingForwards = (globalState.pendingForwards || []).filter((p) => p.pending_id !== pendingId);
      if (globalState.overview) {
        const entry =
          fw && typeof fw === "object" && fw.local_port
            ? fw
            : {
                session_name,
                remote_port,
                local_port,
                local_url: `http://127.0.0.1:${local_port}`,
                listening: true,
                alive: true,
              };
        const rest = (globalState.overview.forwards || []).filter(
          (f) => Number(f.local_port) !== Number(local_port)
        );
        rest.push(entry);
        globalState.overview.forwards = rest;
        (globalState.overview.runtimes || []).forEach((r) => {
          if (r.session_name === session_name) {
            const rf = (r.forwards || []).filter((f) => Number(f.local_port) !== Number(local_port));
            rf.push(entry);
            r.forwards = rf;
          }
        });
        renderOverview(globalState.overview);
      } else {
        renderForwardsList();
      }
      toast(`端口转发就绪: http://127.0.0.1:${local_port}`);
      refreshOverviewBackground(false);
    } catch (err) {
      globalState.pendingForwards = (globalState.pendingForwards || []).filter((p) => p.pending_id !== pendingId);
      renderForwardsList();
      toast(`端口转发失败: ${err.message}`, "err");
    }
  });

  document.getElementById("btn-unassign-all").addEventListener("click", async (e) => {
    const btn = e.currentTarget;
    const ok = await confirmDialog({
      title: "销毁所有实例",
      message: "确定要强制销毁服务端所有活跃 Colab 实例吗？\n包括本工具纳管与网页端创建的全部实例。",
      okText: "全部销毁",
      danger: true,
    });
    if (!ok) return;
    let succeeded = false;
    await withBusy(btn, async () => {
      try {
        const res = await api("/api/runtimes/unassign-all", "POST");
        if (globalState.overview) {
          globalState.overview.runtimes = [];
          globalState.overview.forwards = [];
          globalState.overview.keepalives = {};
          if (res?.usage) globalState.overview.usage = res.usage;
          renderOverview(globalState.overview);
        }
        toast(`已销毁全部 ${res.count} 个实例，当前消耗 ${res.usage?.usage_rate_hr ?? 0}/hr`);
        succeeded = true;
      } catch (err) {
        toast(`销毁所有实例失败: ${err.message}`, "err");
      }
    });
    if (succeeded) refreshOverviewBackground(false);
  });

  // 本地脚本导入与参数配置弹窗事件
  document.getElementById("btn-local-script-open")?.addEventListener("click", () => openLocalScriptModal());
  document.getElementById("btn-console-ls-config")?.addEventListener("click", () => {
    if (globalState.activeLocalScript) {
      openLocalScriptModal({ active: globalState.activeLocalScript });
    } else {
      openLocalScriptModal();
    }
  });
  document.getElementById("btn-console-ls-unbind")?.addEventListener("click", () => clearActiveLocalScript(false));
  document.getElementById("console-code")?.addEventListener("input", (e) => {
    if (!globalState.activeLocalScript) return;
    const argsEl = document.getElementById("console-ls-args-summary");
    if (argsEl) {
      const cur = String(e.target.value || "").trim();
      argsEl.textContent = cur || globalState.activeLocalScript.preview_cmd || "";
    }
  });
  document.getElementById("btn-ls-rediscover")?.addEventListener("click", () => loadDiscoveredLocalScripts(false));
  document.getElementById("btn-ls-browse-main")?.addEventListener("click", () => browseLocalScriptPath("script"));
  document.getElementById("btn-ls-browse-py")?.addEventListener("click", () => browseLocalScriptPath("python"));
  document.getElementById("btn-ls-clear-py")?.addEventListener("click", () => {
    document.getElementById("ls-companion-path").value = "";
    inspectLocalScriptInModal(
      document.getElementById("ls-script-path").value,
      "",
      null,
      false
    );
  });
  document.getElementById("btn-ls-inspect")?.addEventListener("click", () =>
    inspectLocalScriptInModal(
      document.getElementById("ls-script-path").value,
      document.getElementById("ls-companion-path").value,
      null,
      false
    )
  );
  document.getElementById("ls-extra-args")?.addEventListener("input", updateLocalScriptPreview);
  document.getElementById("btn-ls-apply-only")?.addEventListener("click", async (e) => {
    await withBusy(e.currentTarget, async () => {
      try {
        await submitLocalScriptModal({ savePreset: false, applyToConsole: true, runNow: false });
      } catch (err) {
        toast(`加载失败: ${err.message}`, "err");
      }
    });
  });
  document.getElementById("btn-ls-save-preset")?.addEventListener("click", async (e) => {
    await withBusy(e.currentTarget, async () => {
      try {
        await submitLocalScriptModal({ savePreset: true, applyToConsole: true, runNow: false });
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      }
    });
  });
  document.getElementById("btn-ls-save-and-run")?.addEventListener("click", async (e) => {
    await withBusy(e.currentTarget, async () => {
      try {
        await submitLocalScriptModal({ savePreset: true, applyToConsole: true, runNow: true });
      } catch (err) {
        toast(`执行失败: ${err.message}`, "err");
      }
    });
  });

  // 一键指令管理事件
  document.getElementById("btn-preset-new").addEventListener("click", () => openPresetModal(null, false));
  document.getElementById("btn-preset-save-current").addEventListener("click", () => openPresetModal(null, true));
  document.getElementById("btn-preset-save-modal").addEventListener("click", savePresetFromModal);
  document.getElementById("btn-preset-export").addEventListener("click", exportPresets);
  document.getElementById("btn-preset-import").addEventListener("click", () => {
    document.getElementById("preset-import-text").value = "";
    document.getElementById("preset-import-file").value = "";
    openModal("modal-preset-import");
  });
  document.getElementById("preset-import-file").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    document.getElementById("preset-import-text").value = await file.text();
  });
  document.getElementById("btn-preset-confirm-import").addEventListener("click", confirmImportPresets);

  // 控制台按钮
  initConsoleAutoClearToggle();
  document.getElementById("btn-exec-sync").addEventListener("click", runConsoleSync);
  document.getElementById("btn-exec-stop")?.addEventListener("click", stopConsoleExec);
  document.getElementById("console-code").addEventListener("keydown", (e) => {
    if (e.key === "Enter" && (e.ctrlKey || e.metaKey)) {
      e.preventDefault();
      runConsoleSync();
    } else if (e.key === "Tab" && !e.shiftKey) {
      // 编辑器内 Tab 插入缩进
      e.preventDefault();
      const ta = e.target;
      const s = ta.selectionStart;
      ta.setRangeText("    ", s, ta.selectionEnd, "end");
    }
  });
  document.getElementById("btn-copy-output").addEventListener("click", () => {
    copyText(document.getElementById("console-output").textContent || "");
  });
  document.getElementById("btn-clear-output").addEventListener("click", () => {
    document.getElementById("console-output").textContent = "";
    setConsoleStatus("", "空闲");
  });
  document.getElementById("btn-open-detected-tunnel").addEventListener("click", () => {
    if (globalState.detectedTunnelUrl) window.open(globalState.detectedTunnelUrl, "_blank");
  });
  document.getElementById("btn-copy-detected-tunnel").addEventListener("click", () => {
    if (globalState.detectedTunnelUrl) copyText(globalState.detectedTunnelUrl);
  });
  document.getElementById("btn-close-detected-tunnel")?.addEventListener("click", clearDetectedTunnel);

  // 环境向导按钮
  document.getElementById("btn-recheck-env").addEventListener("click", (e) =>
    withBusy(e.currentTarget, () => refreshOverview(true, true))
  );
  document.getElementById("btn-check-cli-update").addEventListener("click", (e) =>
    withBusy(e.currentTarget, async () => {
      try {
        const env = await api("/api/env?check_update=true");
        const box = document.getElementById("update-check-result");
        if (box) {
          box.textContent = env.update_status || "已是最新版本";
          box.style.display = "block";
        }
        toast("版本检查完成");
      } catch (err) {
        toast(err.message, "err");
      }
    })
  );
  document.getElementById("btn-add-account").addEventListener("click", async () => {
    const name = await promptDialog({
      title: "添加新 Google 账号",
      label: "账号别名",
      placeholder: "例如 work 或 personal",
      okText: "下一步：授权",
    });
    if (!name || !name.trim()) return;
    try {
      await api("/api/env/account-login", "POST", { account_name: name.trim(), is_new: true });
      toast(`已打开终端窗口引导添加账号 [${name.trim()}]`, "info");
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // 设置保存
  document.getElementById("btn-save-settings").addEventListener("click", (e) =>
    withBusy(e.currentTarget, async () => {
      const closeSel = document.getElementById("set-close-action");
      const close_action = closeSel ? closeSel.value : "ask";
      const authSel = document.getElementById("set-browser-authuser");
      const browser_authuser = authSel ? authSel.value : "";
      try {
        await api("/api/settings", "POST", {
          updates: {
            colab_exe: document.getElementById("set-colab-exe").value.trim(),
            proxy_url: document.getElementById("set-proxy-url").value.trim(),
            keepalive_interval_sec: Number(document.getElementById("set-ka-interval").value) || 600,
            close_action,
            browser_authuser,
          },
        });
        toast("配置已保存");
        await loadSettingsUI();
        await refreshOverview(false, true);
      } catch (err) {
        toast(`保存失败: ${err.message}`, "err");
      }
    })
  );

  // 关闭确认应用内弹窗
  window.openCloseConfirmModal = () => {
    const chk = document.getElementById("close-remember-choice");
    if (chk) chk.checked = false;
    openModal("modal-close-confirm");
  };

  async function submitCloseWindowAction(action) {
    const remember = Boolean(document.getElementById("close-remember-choice")?.checked);
    closeModals();
    try {
      await api("/api/app/window-action", "POST", { action, remember });
      if (remember) {
        const closeSel = document.getElementById("set-close-action");
        if (closeSel) closeSel.value = action;
      }
    } catch (err) {
      toast(`窗口操作失败: ${err.message}`, "err");
    }
  }

  document.getElementById("btn-close-tray").addEventListener("click", () => submitCloseWindowAction("tray"));
  document.getElementById("btn-close-exit").addEventListener("click", () => submitCloseWindowAction("exit"));

  try {
    await loadSettingsUI();
  } catch (err) {
    toast(`加载设置失败: ${err.message}`, "err");
  }
  await refreshOverview(false, false);
  connectServerEvents();
  if (!globalState.syncWatcherTimer) {
    globalState.syncWatcherTimer = setInterval(checkExternalServerSync, 5000);
  }
});
