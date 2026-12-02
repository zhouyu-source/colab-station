/* Colab Station 前端交互控制器 */

let globalState = {
  overview: null,
  settings: null,
  presets: [],
  installPollTimer: null,
  tailPollTimer: null,
  provisionPollTimer: null,
  detectedTunnelUrl: null,
  probingDrive: new Set(),
};

async function api(path, method = "GET", body = null) {
  const opts = { method, headers: {} };
  if (body !== null) {
    opts.headers["Content-Type"] = "application/json";
    opts.body = JSON.stringify(body);
  }
  const resp = await fetch(path, opts);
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

function toast(msg, type = "ok") {
  const container = document.getElementById("toast-container");
  const el = document.createElement("div");
  el.className = `toast ${type === "err" ? "toast-err" : "toast-ok"}`;
  el.textContent = msg;
  container.appendChild(el);
  setTimeout(() => el.remove(), 4200);
}

function escapeHtml(str) {
  return String(str ?? "")
    .replaceAll("&", "&amp;")
    .replaceAll("<", "&lt;")
    .replaceAll(">", "&gt;")
    .replaceAll('"', "&quot;");
}

function switchTab(tabName) {
  document.querySelectorAll(".nav-item").forEach((b) => {
    b.classList.toggle("active", b.dataset.tab === tabName);
  });
  document.querySelectorAll(".tab-panel").forEach((p) => {
    p.classList.toggle("active", p.id === `tab-${tabName}`);
  });
}

function closeModals() {
  document.querySelectorAll(".modal").forEach((m) => m.classList.add("hidden"));
}

async function copyText(text) {
  try {
    await navigator.clipboard.writeText(text);
    toast("已复制到剪贴板");
  } catch {
    const ta = document.createElement("textarea");
    ta.value = text;
    document.body.appendChild(ta);
    ta.select();
    document.execCommand("copy");
    ta.remove();
    toast("已复制到剪贴板");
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
    btn.textContent = mode === "light" ? "🌙 切换深色模式" : "☀️ 切换浅色模式";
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

async function refreshOverview(showToast = false, forceEnv = false) {
  try {
    const q = forceEnv ? "?force=true" : "";
    const data = await api(`/api/overview${q}`);
    globalState.overview = data;
    renderOverview(data);
    renderEnvChecks(data.env);
    renderAccounts(data.accounts || []);
    if (showToast) toast("全局状态已刷新");
  } catch (err) {
    toast(`刷新失败: ${err.message}`, "err");
  }
}

function renderOverview(data) {
  const env = data.env || {};
  const usage = data.usage || {};
  const accounts = data.accounts || [];
  const runtimes = data.runtimes || [];
  const forwards = data.forwards || [];

  const pill = document.getElementById("cli-pill");
  const banner = document.getElementById("missing-cli-banner");
  if (env.colab_installed) {
    pill.textContent = `colab v${env.colab_version || "?"} 已就绪`;
    pill.className = "pill pill-ok";
    banner.classList.add("hidden");
  } else {
    pill.textContent = "未安装 colab CLI";
    pill.className = "pill pill-err";
    banner.classList.remove("hidden");
  }

  const activeAcc = accounts.find((a) => a.active) || accounts[0];
  document.getElementById("kpi-account").textContent = activeAcc ? activeAcc.name : "未登录";
  document.getElementById("kpi-email").textContent = activeAcc ? activeAcc.email : "请前往环境向导登录";
  document.getElementById("kpi-balance").textContent =
    usage.balance_cu != null ? `${usage.balance_cu.toFixed(2)} CU` : "--";
  document.getElementById("kpi-rate").textContent =
    usage.usage_rate_hr != null ? `${usage.usage_rate_hr.toFixed(2)} /hr` : "--";
  document.getElementById("kpi-assignments").textContent =
    `活跃分配数: ${usage.active_assignments ?? "--"}`;
  document.getElementById("kpi-cli").textContent = env.colab_installed ? `v${env.colab_version}` : "未安装";
  document.getElementById("kpi-ssh").textContent =
    `SSH: ${env.ssh_installed ? "已就绪" : "缺失"} · 密钥: ${env.ssh_key_exists ? "正常" : "缺失"}`;

  if (data.provision && data.provision.status && data.provision.status !== "idle") {
    renderProvisionBox(data.provision);
    if (data.provision.running && !globalState.provisionPollTimer) {
      globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
    }
  }

  document.getElementById("runtime-count-badge").textContent = `${runtimes.length} 台`;
  const listEl = document.getElementById("runtimes-list");
  if (!runtimes.length) {
    listEl.innerHTML = `<div class="empty-state">当前没有运行中的 Colab 实例，点击右上角「＋ 启动新运行时」即可创建。</div>`;
  } else {
    listEl.innerHTML = runtimes.map((rt) => renderRuntimeCard(rt)).join("");
    probeMissingDriveStatus(runtimes);
  }

  const fwEl = document.getElementById("forwards-list");
  if (!forwards.length) {
    fwEl.innerHTML = `<div class="empty-state">暂无端口转发。在运行时卡片点击「🔌 转发端口」即可将远端服务映射到本地 127.0.0.1。</div>`;
  } else {
    fwEl.innerHTML = forwards
      .map(
        (fw) => `
      <div class="runtime-card">
        <div class="runtime-card-top">
          <div class="runtime-title">
            <span class="badge ${fw.listening ? "badge-ok" : fw.alive ? "badge-warn" : "badge-err"}">
              ${fw.listening ? "监听中" : fw.alive ? "连接中" : "已断开"}
            </span>
            <span>${escapeHtml(fw.session_name)}: ${fw.local_url} → 远端 :${fw.remote_port}</span>
          </div>
          <div class="btn-group">
            <button class="btn btn-sm btn-secondary" onclick="openForwardUrl(${fw.local_port})">🌐 打开</button>
            <button class="btn btn-sm btn-secondary" onclick="copyText('${fw.local_url}')">📋 复制</button>
            <button class="btn btn-sm btn-danger" onclick="stopForward(${fw.local_port})">关闭转发</button>
          </div>
        </div>
        ${fw.last_error ? `<div class="muted" style="color:var(--danger);margin-top:6px;">错误: ${escapeHtml(fw.last_error)}</div>` : ""}
      </div>
    `
      )
      .join("");
  }

  const sel = document.getElementById("console-session-select");
  const prev = sel.value;
  const named = runtimes.filter((r) => r.adopted && r.session_name);
  if (!named.length) {
    sel.innerHTML = `<option value="">无可用已命名运行时</option>`;
  } else {
    sel.innerHTML = named
      .map(
        (r) =>
          `<option value="${escapeHtml(r.session_name)}">${escapeHtml(r.session_name)} · ${escapeHtml(r.hardware)} · ${escapeHtml(r.endpoint)}</option>`
      )
      .join("");
    if (prev && named.some((r) => r.session_name === prev)) {
      sel.value = prev;
    }
  }
}

function renderRuntimeCard(rt) {
  const sn = rt.session_name;
  const ka = rt.keepalive;
  const kaOn = Boolean(ka && ka.running);
  const driveState = rt.drive_mounted === true ? "on" : rt.drive_mounted === false ? "off" : "unknown";
  const driveBtnClass = driveState === "on" ? "btn-accent" : "btn-secondary";
  const driveBtnText =
    driveState === "on"
      ? "💾 云盘：已挂载"
      : driveState === "off"
        ? "💾 云盘：未挂载"
        : "💾 云盘：检测中...";
  const driveMeta =
    driveState === "on" ? "已挂载" : driveState === "off" ? "未挂载" : "检测中";
  const kaBtnText = kaOn
    ? `💓 心跳：已开启 · ${ka.ok_count || 0}`
    : "💤 心跳：已关闭";
  const escapedSn = escapeHtml(sn || "");
  const escapedEp = escapeHtml(rt.endpoint);

  let actionsHtml = "";
  if (rt.adopted && sn) {
    actionsHtml = `
      <button class="btn btn-primary" onclick="actionOpenBrowser('${escapedSn}')">🌐 网页直连</button>
      <button class="btn btn-secondary" onclick="actionCopyUrl('${escapedSn}')">📋 复制直连 URL</button>
      <button class="btn btn-accent" onclick="actionOpenSsh('${escapedSn}')">💻 SSH 终端</button>
      <button class="btn ${driveBtnClass}" onclick="toggleMountDrive('${escapedSn}', '${driveState}')">${driveBtnText}</button>
      <button class="btn btn-secondary" onclick="openForwardModal('${escapedSn}')">🔌 转发端口</button>
      <button class="btn ${kaOn ? "btn-accent" : "btn-secondary"}" onclick="toggleKeepalive('${escapedSn}', ${kaOn ? "true" : "false"})">
        ${kaBtnText}
      </button>
      <button class="btn btn-secondary" onclick="jumpToConsole('${escapedSn}')">🚀 控制台</button>
      <button class="btn btn-danger" onclick="actionStopRuntime('${escapedSn}')">⏹ 停止计费</button>
    `;
  } else {
    actionsHtml = `<span class="muted">此为网页端或外部创建的未命名实例，如需释放计费请点击右上角「🧹 幽灵实例清零」。</span>`;
  }

  return `
    <div class="runtime-card">
      <div class="runtime-card-top">
        <div class="runtime-title">
          <span class="badge ${rt.adopted ? "badge-ok" : "badge-warn"}">${rt.adopted ? "已纳管" : "外部实例"}</span>
          <span>${escapeHtml(rt.display_name)}</span>
          <span class="badge">${escapeHtml(rt.hardware)} · ${escapeHtml(rt.shape)}</span>
        </div>
        <span class="badge">${escapeHtml(rt.status)}</span>
      </div>
      <div class="runtime-meta">
        <span>Endpoint: <code>${escapedEp}</code></span>
        <span>类型: ${escapeHtml(rt.variant)}</span>
        <span>云盘: ${driveMeta}</span>
        <span>心跳: ${kaOn ? `已开启 (${escapeHtml(ka.last_status || "就绪")})` : "已关闭"}</span>
      </div>
      <div class="runtime-actions">${actionsHtml}</div>
    </div>
  `;
}

function renderEnvChecks(env) {
  const grid = document.getElementById("env-checks-grid");
  const elapsed = env.elapsed_ms != null ? `检测耗时 ${env.elapsed_ms} ms` : "本地秒检";
  const elBadge = document.getElementById("env-elapsed-badge");
  if (elBadge) elBadge.textContent = elapsed;

  const cards = [
    {
      title: "google-colab-cli",
      ok: env.colab_installed,
      badge: env.colab_installed ? `v${env.colab_version}` : "未安装",
      detail: env.colab_path || "未找到 colab.exe",
    },
    {
      title: "uv 包管理器",
      ok: env.uv_installed,
      badge: env.uv_installed ? "已就绪" : "未安装",
      detail: env.uv_version || "安装 CLI 时自动拉取或回落 pip",
    },
    {
      title: "Google 账号授权",
      ok: env.accounts_configured,
      badge: env.accounts_configured ? "已配置" : "未登录",
      detail: env.account_summary || "请点击下方登录授权 Google 账号",
    },
    {
      title: "Windows OpenSSH",
      ok: env.ssh_installed,
      badge: env.ssh_installed ? "已就绪" : "缺失",
      detail: env.ssh_path || "用于交互式终端与原生端口转发",
    },
    {
      title: "SSH 公钥",
      ok: env.ssh_key_exists,
      badge: env.ssh_key_exists ? "已存在" : "缺失",
      detail: env.ssh_pubkey_path || "可点击下方「生成 SSH 密钥」自动创建",
    },
    {
      title: "Windows Terminal",
      ok: env.wt_installed,
      badge: env.wt_installed ? "已就绪" : "回落 PowerShell",
      detail: env.wt_path || env.shell_path || "将使用 PowerShell 新窗口打开",
    },
  ];
  grid.innerHTML = cards
    .map(
      (c) => `
    <div class="env-card">
      <div class="env-card-title">
        <span>${c.title}</span>
        <span class="badge ${c.ok ? "badge-ok" : "badge-warn"}">${escapeHtml(c.badge)}</span>
      </div>
      <div class="env-card-detail">${escapeHtml(c.detail)}</div>
    </div>
  `
    )
    .join("");
}

function renderAccounts(accounts) {
  const el = document.getElementById("accounts-list");
  if (!accounts.length) {
    el.innerHTML = `<div class="empty-state">尚未配置任何 Google 账号，请点击「＋ 添加新 Google 账号」。</div>`;
    return;
  }
  el.innerHTML = accounts
    .map(
      (acc) => `
    <div class="runtime-card">
      <div class="runtime-card-top">
        <div class="runtime-title">
          <span class="badge ${acc.active ? "badge-ok" : ""}">${acc.active ? "当前活跃" : "备用"}</span>
          <span>${escapeHtml(acc.name)}</span>
          <span class="muted">${escapeHtml(acc.email)}</span>
        </div>
        <div class="btn-group">
          ${!acc.active ? `<button class="btn btn-sm btn-primary" onclick="switchAccount('${escapeHtml(acc.name)}')">切换为此账号</button>` : ""}
          <button class="btn btn-sm btn-secondary" onclick="reloginAccount('${escapeHtml(acc.name)}')">重新授权</button>
          <button class="btn btn-sm btn-danger" onclick="removeAccount('${escapeHtml(acc.name)}', ${acc.active ? "true" : "false"})">🗑️ 删除</button>
        </div>
      </div>
      <div class="runtime-meta">
        <span>Colab 认证: ${escapeHtml(acc.colab_auth)}</span>
        <span>Drive 认证: ${escapeHtml(acc.drive_auth)}</span>
        <span>会话: ${escapeHtml(acc.sessions_summary)}</span>
      </div>
    </div>
  `
    )
    .join("");
}

/* ==================== 一键指令 CRUD & 导入导出 ==================== */

function renderPresets() {
  const box = document.getElementById("preset-buttons");
  const list = globalState.presets || [];
  if (!list.length) {
    box.innerHTML = `<span class="muted">暂无一键指令，点击上方「＋ 新建指令」或「📥 导入」添加。</span>`;
    return;
  }
  box.innerHTML = list
    .map(
      (p, idx) => `
    <div class="preset-chip" title="${escapeHtml(p.description || p.command)}">
      <button class="preset-chip-run" onclick="applyPreset(${idx})">📌 ${escapeHtml(p.name)}</button>
      <button class="preset-chip-op" title="编辑指令" onclick="openPresetModal(${idx})">✏️</button>
      <button class="preset-chip-op preset-chip-del" title="删除指令" onclick="deletePreset('${escapeHtml(p.id)}', '${escapeHtml(p.name)}')">🗑️</button>
    </div>
  `
    )
    .join("");
}

function applyPreset(idx) {
  const p = (globalState.presets || [])[idx];
  if (!p) return;
  document.getElementById("console-lang").value = p.language || "bash";
  document.getElementById("console-code").value = p.command || "";
  document.getElementById("console-log-path").value = p.log_path || "/tmp/colab_task.log";
  toast(`已填充指令：${p.name}`);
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
    document.getElementById("preset-edit-log").value = p.log_path || "/tmp/colab_task.log";
    document.getElementById("preset-edit-cmd").value = p.command || "";
  } else {
    document.getElementById("preset-edit-id").value = "";
    document.getElementById("preset-edit-name").value = "";
    document.getElementById("preset-edit-lang").value = fromCurrent
      ? document.getElementById("console-lang").value
      : "bash";
    document.getElementById("preset-edit-desc").value = "";
    document.getElementById("preset-edit-log").value = fromCurrent
      ? document.getElementById("console-log-path").value || "/tmp/colab_task.log"
      : "/tmp/colab_task.log";
    document.getElementById("preset-edit-cmd").value = fromCurrent
      ? document.getElementById("console-code").value
      : "";
  }
  document.getElementById("modal-preset").classList.remove("hidden");
}

async function savePresetFromModal() {
  const idVal = document.getElementById("preset-edit-id").value.trim();
  const payload = {
    id: idVal || null,
    name: document.getElementById("preset-edit-name").value.trim(),
    language: document.getElementById("preset-edit-lang").value,
    description: document.getElementById("preset-edit-desc").value.trim(),
    log_path: document.getElementById("preset-edit-log").value.trim() || "/tmp/colab_task.log",
    command: document.getElementById("preset-edit-cmd").value,
    mount_drive_first: false,
  };
  try {
    const presets = await api("/api/presets", "POST", payload);
    globalState.presets = presets;
    renderPresets();
    closeModals();
    toast(`已保存指令：${payload.name}`);
  } catch (err) {
    toast(`保存指令失败: ${err.message}`, "err");
  }
}

async function deletePreset(id, name) {
  if (!confirm(`确定要删除一键指令「${name}」吗？`)) return;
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
  if (!raw) return toast("请先选择文件或粘贴 JSON", "err");
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch (e) {
    return toast(`JSON 格式有误: ${e.message}`, "err");
  }
  const items = Array.isArray(parsed) ? parsed : [parsed];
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

async function actionOpenBrowser(sn) {
  try {
    const res = await api("/api/runtimes/open-browser", "POST", { session_name: sn });
    const who = res.account_email ? ` (${res.account_email})` : "";
    toast(`已在浏览器打开 [${sn}] 附着页面${who}`);
  } catch (err) {
    toast(`网页直连失败: ${err.message}`, "err");
  }
}

async function actionCopyUrl(sn) {
  try {
    const res = await api("/api/runtimes/url", "POST", { session_name: sn });
    await copyText(res.url);
  } catch (err) {
    toast(`获取直连 URL 失败: ${err.message}`, "err");
  }
}

async function actionOpenSsh(sn) {
  try {
    const res = await api("/api/runtimes/open-ssh", "POST", { session_name: sn });
    toast(`已通过 ${res.launcher} 打开 [${sn}] SSH 终端`);
  } catch (err) {
    toast(`启动 SSH 终端失败: ${err.message}`, "err");
  }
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
    if (!rt.adopted || !sn || rt.drive_mounted !== null && rt.drive_mounted !== undefined) continue;
    if (globalState.probingDrive.has(sn)) continue;
    globalState.probingDrive.add(sn);
    api("/api/runtimes/drive-status", "POST", { session_name: sn })
      .then((res) => {
        if (typeof res.mounted === "boolean") {
          updateCachedDriveState(sn, res.mounted);
        } else {
          updateCachedDriveState(sn, false);
        }
      })
      .catch(() => {})
      .finally(() => {
        globalState.probingDrive.delete(sn);
      });
  }
}

async function toggleMountDrive(sn, driveState) {
  if (driveState === "on") {
    toast(`正在为 [${sn}] 卸载 Google Drive...`);
    try {
      await api("/api/runtimes/unmount-drive", "POST", { session_name: sn });
      toast(`[${sn}] 云盘已卸载`);
      updateCachedDriveState(sn, false);
    } catch (err) {
      toast(`卸载云盘失败: ${err.message}`, "err");
    }
    return;
  }
  toast(`正在为 [${sn}] 静默挂载 Google Drive...`);
  try {
    await api("/api/runtimes/mount-drive", "POST", { session_name: sn });
    toast(`[${sn}] 云盘挂载成功`);
    updateCachedDriveState(sn, true);
  } catch (err) {
    toast(`挂载云盘失败: ${err.message}`, "err");
  }
}

async function actionStopRuntime(sn) {
  if (!confirm(`确定要停止并销毁运行时 [${sn}] 吗？未保存到云盘的文件将丢失。`)) return;
  try {
    await api("/api/runtimes/stop", "POST", { session_name: sn });
    toast(`已停止运行时 [${sn}]`);
    await refreshOverview();
  } catch (err) {
    toast(`停止失败: ${err.message}`, "err");
  }
}

async function toggleKeepalive(sn, isRunning) {
  try {
    if (isRunning) {
      await api("/api/keepalive/stop", "POST", { session_name: sn });
      toast(`已关闭 [${sn}] 后台防休眠心跳`);
    } else {
      await api("/api/keepalive/start", "POST", { session_name: sn });
      toast(`已开启 [${sn}] 后台防休眠心跳`);
    }
    await refreshOverview();
  } catch (err) {
    toast(`切换心跳失败: ${err.message}`, "err");
  }
}

function jumpToConsole(sn) {
  document.getElementById("console-session-select").value = sn;
  switchTab("console");
}

function openForwardModal(sn) {
  document.getElementById("fw-session-name").value = sn;
  document.getElementById("modal-forward").classList.remove("hidden");
}

async function stopForward(localPort) {
  try {
    await api("/api/forwards/stop", "POST", { local_port: localPort });
    toast(`已关闭本地端口 ${localPort} 转发`);
    await refreshOverview();
  } catch (err) {
    toast(`关闭转发失败: ${err.message}`, "err");
  }
}

async function openForwardUrl(localPort) {
  await api("/api/forwards/open", "POST", { local_port: localPort });
}

/* ==================== 运行时异步申请与提醒 ==================== */

function renderProvisionBox(prov) {
  const box = document.getElementById("provision-box");
  if (!prov || prov.status === "idle") {
    box.classList.add("hidden");
    return;
  }
  box.classList.remove("hidden");
  const badge = document.getElementById("provision-badge");
  const title = document.getElementById("provision-title");
  const actions = document.getElementById("provision-actions");
  const logsEl = document.getElementById("provision-logs");

  logsEl.textContent = (prov.logs || []).join("\n") || "准备中...";
  logsEl.scrollTop = logsEl.scrollHeight;

  if (prov.status === "running") {
    badge.className = "badge badge-warn";
    badge.textContent = `尝试 ${prov.attempt}/${prov.max_retries}`;
    title.textContent = `正在申请运行时 [${prov.session_name}] · 目标 ${prov.requested_spec}`;
    actions.innerHTML = `<button class="btn btn-sm btn-danger" onclick="cancelProvision()">⏹ 取消申请</button>`;
  } else if (prov.status === "success") {
    const res = prov.result || {};
    const sn = escapeHtml(res.session_name || prov.session_name);
    badge.className = "badge badge-ok";
    badge.textContent = "创建成功";
    title.textContent = `[${res.session_name || prov.session_name}] 已就绪 · ${res.hardware || ""} ${res.shape || ""}`;
    actions.innerHTML = `
      <button class="btn btn-sm btn-primary" onclick="actionOpenBrowser('${sn}')">🌐 网页直连</button>
      <button class="btn btn-sm btn-accent" onclick="actionOpenSsh('${sn}')">💻 SSH 终端</button>
      <button class="btn btn-sm btn-secondary" onclick="dismissProvisionBox()">关闭</button>
    `;
  } else if (prov.status === "cancelled") {
    badge.className = "badge";
    badge.textContent = "已取消";
    title.textContent = `已取消申请 [${prov.session_name}]`;
    actions.innerHTML = `<button class="btn btn-sm btn-secondary" onclick="dismissProvisionBox()">关闭</button>`;
  } else {
    badge.className = "badge badge-err";
    badge.textContent = "申请失败";
    title.textContent = prov.error || `申请 [${prov.session_name}] 失败`;
    actions.innerHTML = `<button class="btn btn-sm btn-secondary" onclick="dismissProvisionBox()">关闭</button>`;
  }
}

function dismissProvisionBox() {
  document.getElementById("provision-box").classList.add("hidden");
}

async function cancelProvision() {
  try {
    await api("/api/runtimes/provision-cancel", "POST");
    toast("已发送取消请求");
  } catch (err) {
    toast(err.message, "err");
  }
}

async function pollProvisionStatus() {
  try {
    const prov = await api("/api/runtimes/provision-status");
    renderProvisionBox(prov);
    if (!prov.running && globalState.provisionPollTimer) {
      clearInterval(globalState.provisionPollTimer);
      globalState.provisionPollTimer = null;
      if (prov.status === "success") {
        toast(`运行时 [${prov.session_name}] 创建成功！`);
      } else if (prov.status === "error") {
        toast(`运行时创建失败: ${prov.error}`, "err");
      }
      await refreshOverview();
    }
  } catch {}
}

/* ==================== 控制台执行 ==================== */

function setDetectedTunnel(url) {
  const box = document.getElementById("detected-tunnel-box");
  if (!url) return;
  globalState.detectedTunnelUrl = url;
  document.getElementById("detected-tunnel-url").textContent = url;
  box.classList.remove("hidden");
}

async function runConsoleSync() {
  const sn = document.getElementById("console-session-select").value;
  const code = document.getElementById("console-code").value.trim();
  const language = document.getElementById("console-lang").value;
  if (!sn) return toast("请先选择一个已命名运行时会话", "err");
  if (!code) return toast("请输入要执行的命令或代码", "err");

  const outEl = document.getElementById("console-output");
  outEl.textContent = `[执行中] 正在向 [${sn}] 投递 ${language} 代码...`;
  try {
    const res = await api("/api/exec", "POST", { session_name: sn, code, language, timeout: 35, retries: 3 });
    const header = `=== ${res.ok ? "执行成功" : "执行失败"} (耗时 ${res.elapsed_sec}s, 尝试 ${res.attempts} 次) ===\n`;
    outEl.textContent = header + (res.stdout || "") + (res.stderr ? `\n[STDERR]\n${res.stderr}` : "");
    if (res.detected_tunnel_url) setDetectedTunnel(res.detected_tunnel_url);
  } catch (err) {
    outEl.textContent = `[错误] ${err.message}`;
  }
}

async function tailRemoteLog(isAutoPoll = false) {
  const sn = document.getElementById("console-session-select").value;
  const log_path = document.getElementById("console-log-path").value.trim() || "/tmp/colab_task.log";
  const outEl = document.getElementById("console-output");
  const btn = document.getElementById("btn-tail-log");
  if (!sn) {
    if (!isAutoPoll) {
      toast("请先选择一个目标会话", "err");
      outEl.textContent = "[提示] 当前未选择或无活跃的已命名运行时会话。";
    }
    return;
  }
  if (btn && !isAutoPoll) {
    btn.disabled = true;
    btn.textContent = "⏳ 拉取中...";
    outEl.textContent = `[拉取中] 正在从 [${sn}] 读取 ${log_path} ...`;
  }
  try {
    const res = await api("/api/exec/tail", "POST", { session_name: sn, log_path, lines: 100 });
    const body = res.stdout || res.stderr || "(空)";
    outEl.textContent = `[${new Date().toLocaleTimeString()}] ${log_path} (${res.ok ? "成功" : "异常"})\n${body}`;
    outEl.scrollTop = outEl.scrollHeight;
    if (res.detected_tunnel_url) setDetectedTunnel(res.detected_tunnel_url);
    if (!isAutoPoll) {
      toast(res.ok ? "远端日志已刷新" : `拉取日志返回异常: ${res.stderr || "请检查会话连接"}`, res.ok ? "ok" : "err");
    }
  } catch (err) {
    if (!isAutoPoll) {
      outEl.textContent = `[错误] 拉取远端日志失败: ${err.message}`;
      toast(`拉取日志失败: ${err.message}`, "err");
    }
  } finally {
    if (btn) {
      btn.disabled = false;
      btn.textContent = "📄 拉取远端日志";
    }
  }
}

/* ==================== CLI 一键安装与设置 ==================== */

async function startInstallCli() {
  const method = document.getElementById("install-method").value;
  try {
    const res = await api("/api/env/install-cli", "POST", { method, upgrade: true });
    toast(res.message);
    if (globalState.installPollTimer) clearInterval(globalState.installPollTimer);
    globalState.installPollTimer = setInterval(pollInstallStatus, 1200);
    pollInstallStatus();
  } catch (err) {
    toast(`启动安装失败: ${err.message}`, "err");
  }
}

async function pollInstallStatus() {
  try {
    const snap = await api("/api/env/install-status");
    const logEl = document.getElementById("install-log-output");
    logEl.textContent = (snap.logs || []).join("\n") || "准备中...";
    logEl.scrollTop = logEl.scrollHeight;
    if (!snap.running && globalState.installPollTimer) {
      clearInterval(globalState.installPollTimer);
      globalState.installPollTimer = null;
      if (snap.status === "success") {
        toast("google-colab-cli 安装/升级成功！");
        await refreshOverview(false, true);
      } else if (snap.status === "error") {
        toast(`安装失败: ${snap.error}`, "err");
      }
    }
  } catch {}
}

async function loadSettingsUI() {
  const cfg = await api("/api/settings");
  globalState.settings = cfg;
  globalState.presets = cfg.preset_scripts || [];
  applyTheme(cfg.theme || "light");
  document.getElementById("set-colab-exe").value = cfg.colab_exe || "";
  document.getElementById("set-proxy-url").value = cfg.proxy_url || "";
  document.getElementById("set-ka-interval").value = cfg.keepalive_interval_sec || 600;
  const closeSel = document.getElementById("set-close-action");
  if (closeSel) closeSel.value = cfg.close_action || "ask";
  const authSel = document.getElementById("set-browser-authuser");
  if (authSel) authSel.value = cfg.browser_authuser || "";
  renderPresets();
}

async function switchAccount(name) {
  try {
    await api("/api/accounts/switch", "POST", { account_name: name });
    toast(`已切换至账号 ${name}`);
    await refreshOverview();
  } catch (err) {
    toast(`切换失败: ${err.message}`, "err");
  }
}

async function reloginAccount(name) {
  try {
    await api("/api/env/account-login", "POST", { account_name: name, is_new: false });
    toast("已打开终端授权窗口，请按提示完成登录");
  } catch (err) {
    toast(err.message, "err");
  }
}

async function removeAccount(name, isActive) {
  const tip = isActive
    ? `「${name}」是当前活跃账号，确定要强制删除该账号及其本地登录状态吗？`
    : `确定要删除备用账号「${name}」吗？`;
  if (!confirm(tip)) return;
  try {
    await api("/api/accounts/remove", "POST", { account_name: name });
    toast(`已删除账号 [${name}]`);
    await refreshOverview(false, true);
  } catch (err) {
    toast(`删除账号失败: ${err.message}`, "err");
  }
}

/* ==================== 事件绑定 ==================== */

document.addEventListener("DOMContentLoaded", async () => {
  document.querySelectorAll(".nav-item").forEach((btn) => {
    btn.addEventListener("click", () => switchTab(btn.dataset.tab));
  });

  document.getElementById("btn-theme-toggle").addEventListener("click", toggleTheme);
  document.getElementById("btn-global-refresh").addEventListener("click", () => refreshOverview(true, false));

  const sessionNameInput = document.getElementById("new-session-name");
  const gpuSelect = document.getElementById("new-gpu");
  const a100OnlyGroup = document.getElementById("new-a100-only-group");
  const avoid40gCheckbox = document.getElementById("new-avoid-a100-40g");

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
    const m = cur.match(/^(?:L4|T4|G4|A100|H100|CPU)-([A-Za-z0-9]{4})$/i);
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

  function syncNewRuntimeModalFields({ resetName = false, hardwareChanged = false } = {}) {
    const gpu = gpuSelect.value;
    const isA100 = gpu === "A100";
    a100OnlyGroup.classList.toggle("hidden", !isA100);
    if (!isA100) {
      avoid40gCheckbox.checked = false;
    }
    if (resetName) {
      sessionNameInput.dataset.manual = "false";
      sessionNameInput.value = buildHardwareSessionName(gpu, false);
    } else if (hardwareChanged) {
      const cur = sessionNameInput.value.trim();
      const isAutoFmt = /^(?:L4|T4|G4|A100|H100|CPU)-[A-Za-z0-9]{4}$/i.test(cur);
      if (sessionNameInput.dataset.manual !== "true" || !cur || isAutoFmt) {
        sessionNameInput.dataset.manual = "false";
        sessionNameInput.value = buildHardwareSessionName(gpu, isAutoFmt);
      }
    }
  }

  sessionNameInput.addEventListener("input", () => {
    const cur = sessionNameInput.value.trim();
    const isAutoFmt = /^(?:L4|T4|G4|A100|H100|CPU)-[A-Za-z0-9]{4}$/i.test(cur);
    sessionNameInput.dataset.manual = cur && !isAutoFmt ? "true" : "false";
  });

  gpuSelect.addEventListener("change", () => {
    syncNewRuntimeModalFields({ hardwareChanged: true });
  });

  document.getElementById("btn-open-new-modal").addEventListener("click", () => {
    syncNewRuntimeModalFields({ resetName: true });
    document.getElementById("modal-new").classList.remove("hidden");
  });

  const notifyToggleBtn = document.getElementById("btn-toggle-notify");
  notifyToggleBtn.addEventListener("click", () => {
    const enabled = notifyToggleBtn.dataset.enabled === "true";
    const next = !enabled;
    notifyToggleBtn.dataset.enabled = next ? "true" : "false";
    notifyToggleBtn.className = `btn btn-sm ${next ? "btn-accent" : "btn-secondary"}`;
    notifyToggleBtn.textContent = next ? "🔔 创建成功后提醒我：已开启" : "🔕 创建成功后提醒我：已关闭";
  });

  document.getElementById("btn-confirm-new").addEventListener("click", async () => {
    const gpu = gpuSelect.value;
    const session_name = sessionNameInput.value.trim() || buildHardwareSessionName(gpu, false);
    const high_mem = document.getElementById("new-high-mem").checked;
    const max_retries = Math.min(999, Math.max(1, Math.round(Number(document.getElementById("new-max-retries").value) || 3)));
    const retry_delay_sec = Math.min(600, Math.max(1, Math.round(Number(document.getElementById("new-retry-delay").value) || 5)));
    const avoid_40g = gpu === "A100" && avoid40gCheckbox.checked;
    const min_vram_gb = avoid_40g ? 50 : 0;
    const mismatch_action = document.getElementById("new-mismatch-action").value;
    const notify_on_success = notifyToggleBtn.dataset.enabled === "true";

    closeModals();
    try {
      const prov = await api("/api/runtimes/create", "POST", {
        session_name,
        gpu,
        high_mem,
        max_retries,
        retry_delay_sec,
        min_vram_gb,
        avoid_40g,
        mismatch_action,
        notify_on_success,
      });
      renderProvisionBox(prov);
      toast(`已开始申请 ${gpu} 运行时 [${session_name}]`);
      if (globalState.provisionPollTimer) clearInterval(globalState.provisionPollTimer);
      globalState.provisionPollTimer = setInterval(pollProvisionStatus, 1500);
    } catch (err) {
      toast(`启动申请失败: ${err.message}`, "err");
    }
  });

  document.getElementById("btn-confirm-forward").addEventListener("click", async () => {
    const session_name = document.getElementById("fw-session-name").value;
    const remote_port = Number(document.getElementById("fw-remote-port").value);
    const local_port = Number(document.getElementById("fw-local-port").value);
    closeModals();
    toast(`正在建立本地转发 127.0.0.1:${local_port} -> ${session_name}:${remote_port}...`);
    try {
      await api("/api/forwards/start", "POST", { session_name, remote_port, local_port });
      toast(`端口转发就绪: http://127.0.0.1:${local_port}`);
      await refreshOverview();
    } catch (err) {
      toast(`端口转发失败: ${err.message}`, "err");
    }
  });

  document.getElementById("btn-unassign-all").addEventListener("click", async () => {
    if (!confirm("确定要强制释放服务端所有活跃 Colab 实例吗？")) return;
    try {
      const res = await api("/api/runtimes/unassign-all", "POST");
      toast(`清场完成：共释放 ${res.count} 个实例，当前消耗 ${res.usage?.usage_rate_hr ?? 0}/hr`);
      await refreshOverview();
    } catch (err) {
      toast(`清场失败: ${err.message}`, "err");
    }
  });

  // 一键指令管理事件
  document.getElementById("btn-preset-new").addEventListener("click", () => openPresetModal(null, false));
  document.getElementById("btn-preset-save-current").addEventListener("click", () => openPresetModal(null, true));
  document.getElementById("btn-preset-save-modal").addEventListener("click", savePresetFromModal);
  document.getElementById("btn-preset-export").addEventListener("click", exportPresets);
  document.getElementById("btn-preset-import").addEventListener("click", () => {
    document.getElementById("preset-import-text").value = "";
    document.getElementById("preset-import-file").value = "";
    document.getElementById("modal-preset-import").classList.remove("hidden");
  });
  document.getElementById("preset-import-file").addEventListener("change", async (e) => {
    const file = e.target.files?.[0];
    if (!file) return;
    document.getElementById("preset-import-text").value = await file.text();
  });
  document.getElementById("btn-preset-confirm-import").addEventListener("click", confirmImportPresets);

  // 控制台按钮
  document.getElementById("btn-exec-sync").addEventListener("click", runConsoleSync);
  document.getElementById("btn-tail-log").addEventListener("click", () => tailRemoteLog(false));
  document.getElementById("chk-auto-tail").addEventListener("change", (e) => {
    if (globalState.tailPollTimer) {
      clearInterval(globalState.tailPollTimer);
      globalState.tailPollTimer = null;
    }
    if (e.target.checked) {
      tailRemoteLog(false);
      globalState.tailPollTimer = setInterval(() => tailRemoteLog(true), 5000);
    }
  });
  document.getElementById("btn-open-detected-tunnel").addEventListener("click", () => {
    if (globalState.detectedTunnelUrl) window.open(globalState.detectedTunnelUrl, "_blank");
  });
  document.getElementById("btn-copy-detected-tunnel").addEventListener("click", () => {
    if (globalState.detectedTunnelUrl) copyText(globalState.detectedTunnelUrl);
  });

  // 环境向导按钮
  document.getElementById("btn-recheck-env").addEventListener("click", () => refreshOverview(true, true));
  document.getElementById("btn-check-cli-update").addEventListener("click", async () => {
    try {
      const env = await api("/api/env?check_update=true");
      document.getElementById("update-check-result").textContent = env.update_status || "已是最新版本";
      toast("版本检查完成");
    } catch (err) {
      toast(err.message, "err");
    }
  });
  document.getElementById("btn-install-cli").addEventListener("click", startInstallCli);
  document.getElementById("btn-gen-ssh-key").addEventListener("click", async () => {
    try {
      const res = await api("/api/env/ssh-keygen", "POST");
      toast(res.message);
      await refreshOverview(false, true);
    } catch (err) {
      toast(err.message, "err");
    }
  });
  document.getElementById("btn-add-account").addEventListener("click", async () => {
    const name = prompt("请输入新账号别名（例如 work 或 personal）：");
    if (!name) return;
    try {
      await api("/api/env/account-login", "POST", { account_name: name.trim(), is_new: true });
      toast(`已打开终端窗口引导添加账号 [${name.trim()}]`);
    } catch (err) {
      toast(err.message, "err");
    }
  });

  // 设置保存
  document.getElementById("btn-save-settings").addEventListener("click", async () => {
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
  });

  await loadSettingsUI();
  await refreshOverview(false, false);
});
