const $ = (id) => document.getElementById(id);
let STATE = null;
let MODE = "web";
let PLATFORM_SIG = "";
let LOG_SIG = "";
let AUTO_SCROLL = true;
let LINK_INIT = false;
let CONNECTING = false;

const ANDROID_PHASE_TEXT = {
  idle: "未启动",
  qr: "申请二维码",
  waiting_scan: "等待扫码",
  starting: "启动 Appium",
  running: "采集中",
  finished: "已结束",
  stopped: "已停止",
  error: "出错",
};
const ANDROID_PHASE_CLASS = {
  waiting_scan: "warn",
  starting: "run",
  running: "run",
  finished: "run",
  error: "bad",
};
let ANDROID_PREFLIGHT_AUTO = false;
/* 环境全部通过后只自动收起一次；用户手动展开后不再强制收起。 */
let ANDROID_CHECKS_AUTO_COLLAPSED = false;

function escCheck(v) {
  return String(v ?? "").replace(/[&<>"']/g, (s) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[s]));
}

async function doAndroidCheck() {
  try {
    await api("/api/android/check", {});
    toast("开始检测电脑和手机环境…");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidInstall() {
  try {
    await api("/api/android/install", {});
    toast("开始安装缺失环境，请按提示操作…");
    refresh();
  } catch (e) { toast(e.message); }
}

const STATUS_TEXT = {
  idle: "未连接",
  connected: "已连接",
  exhausted: "已分配完",
  running: "采集中",
  needs_verification: "等待人工验证",
  incomplete: "本批未完成",
  done: "已完成",
  failed: "风控中止",
  stopped: "已停止",
  error: "出错",
};
const STATUS_CLASS = {
  connected: "ok",
  done: "ok",
  running: "run",
  needs_verification: "warn",
  incomplete: "bad",
  failed: "bad",
  error: "bad",
  exhausted: "bad",
};

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (s) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[s]));
}

function toast(msg) {
  const t = $("toast");
  t.textContent = msg;
  t.classList.add("on");
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove("on"), 3200);
}

async function api(path, body) {
  const opts = body === undefined ? {} : {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  };
  const r = await fetch(path, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || r.statusText);
  return d;
}

async function refresh() {
  try {
    STATE = await api("/api/state");
    render();
  } catch (e) {
    /* 本地服务正在退出时忽略 */
  }
}

function render() {
  const s = STATE;
  if (!s) return;

  const androidMode = MODE === "android";
  const androidState = s.android || {};
  const pill = $("pill");
  if (androidMode) {
    pill.textContent = ANDROID_PHASE_TEXT[androidState.phase] || "未启动";
    pill.className = "pill " + (ANDROID_PHASE_CLASS[androidState.phase] || "idle");
  } else {
    pill.textContent = STATUS_TEXT[s.status] || s.status;
    pill.className = "pill " + (STATUS_CLASS[s.status] || "idle");
  }

  if (!LINK_INIT && s.link) {
    $("linkInput").value = s.link;
    LINK_INIT = true;
  }

  const connected = !!s.connected;
  $("cardAndroid").classList.toggle("hidden", !androidMode);
  $("cardConnect").classList.toggle("hidden", androidMode);
  $("cardLogin").classList.toggle("hidden", androidMode || !connected);
  $("cardRun").classList.toggle("hidden", androidMode || !connected);
  $("shareBox").classList.toggle("hidden", androidMode || !connected || !s.share_note);
  $("exhaustedBox").classList.toggle("hidden", androidMode || s.status !== "exhausted");
  $("connectHint").textContent = connected
    ? "已连接任务；如需切换任务，粘贴另一条分享链接后点「连接任务」。"
    : "在网页版工作台点「复制本页链接」，粘贴到这里。";

  if (connected) {
    if (s.share_note) $("shareBox").textContent = "任务说明：" + s.share_note;
    renderPlatforms(s);
    renderPrompts(s);
    renderProgress(s);
    renderLogs(s);
  }
  renderAndroid(androidState);
  renderLogin(s);
  renderVerification(s);
  renderButtons(s);

  const diag = $("diagnosticText");
  if (diag) {
    diag.textContent = s.last_diagnostic ? "失败诊断包：" + s.last_diagnostic : "";
    diag.classList.toggle("hidden", !s.last_diagnostic);
    diag.title = s.last_diagnostic ? "点击复制路径" : "";
    diag.onclick = s.last_diagnostic
      ? () => { navigator.clipboard?.writeText(s.last_diagnostic); toast("诊断包路径已复制"); }
      : null;
    diag.style.cursor = s.last_diagnostic ? "pointer" : "";
  }

  $("deviceText").textContent = (s.device_id ? "设备 " + s.device_id.slice(0, 8) : "")
    + (s.version ? " · v" + s.version : "");
}

function renderPlatforms(s) {
  const sig = JSON.stringify(s.platforms.map((p) => [
    p.code, p.configured, p.verified, !!p.chat_url, p.risk_cooldown,
  ]));
  if (sig === PLATFORM_SIG) return;
  PLATFORM_SIG = sig;
  const box = $("platformList");
  const duration = (seconds) => {
    const min = Math.max(1, Math.ceil(Number(seconds || 0) / 60));
    return min >= 60 ? `${Math.ceil(min / 60)} 小时` : `${min} 分钟`;
  };
  box.innerHTML = s.platforms.map((p) => {
    let act;
    if (!p.chat_url) {
      act = '<span class="tag amber">未配置对话页</span>';
    } else if (Number(p.risk_cooldown || 0) > 0) {
      act = `<span class="tag red">风控冷却 ${duration(p.risk_cooldown)}</span><button class="mini" data-reset="${esc(p.code)}">重新登录</button>`;
    } else if (p.configured && p.verified) {
      act = `<span class="tag green">✔ 登录有效</span><button class="mini" data-reset="${esc(p.code)}">重新登录</button>`;
    } else if (p.configured) {
      act = `<span class="tag amber">登录已保存 · 待校验</span><button class="mini" data-reset="${esc(p.code)}">重新登录</button>`;
    } else {
      act = `<button class="mini primary" data-login="${esc(p.code)}">去登录</button>`;
    }
    return `<div class="plat">
      <div class="plat-main"><b>${esc(p.name)}</b><span class="code">${esc(p.code)}</span></div>
      <div class="plat-act">${act}</div>
    </div>`;
  }).join("");
  box.querySelectorAll("[data-login]").forEach((b) => {
    b.onclick = () => doLogin(b.dataset.login);
  });
  box.querySelectorAll("[data-reset]").forEach((b) => {
    b.onclick = () => doResetLogin(b.dataset.reset);
  });
}

function renderPrompts(s) {
  const results = s.prompt_results || {};
  const channelStatuses = s.prompt_platform_statuses || {};
  const current = s.current_prompt_id || "";
  const phaseText = {
    typing: "输入中",
    waiting_answer: "等待回答",
    reporting: "回传中",
  };
  $("promptList").innerHTML = (s.prompts || []).map((p, i) => {
    const r = results[p.id];
    let tag = '<span class="tag">待采集</span>';
    if (r === "success") tag = '<span class="tag green">✔ 完成</span>';
    else if (r === "failed") tag = '<span class="tag red">✕ 未完成</span>';
    else if (r === "skipped") tag = '<span class="tag amber">⊘ 跳过</span>';
    // 只有当前正在处理的那一条显示“输入/等待/回传”，其余未开始项保持“待采集”
    else if (current && p.id === current) {
      tag = `<span class="tag blue">${phaseText[s.phase] || "采集中"}</span>`;
    }
    const rows = channelStatuses[p.id] || [];
    const alreadySuccess = row => (
      row.status === "success"
      || (row.status === "skipped" && /已有成功回答|补采略过/.test(row.error || ""))
    );
    const chip = row => {
      const state = alreadySuccess(row) ? "success"
        : row.status === "failed" || row.status === "skipped" ? "failed" : "pending";
      const title = row.error ? ` title="${esc(row.error)}"` : "";
      return `<span class="prompt-chip ${state}"${title}>${esc(row.name || row.code)}</span>`;
    };
    const ok = rows.filter(alreadySuccess);
    const bad = rows.filter(row => !alreadySuccess(row));
    const channels = rows.length ? `<div class="prompt-channels">
      <div class="prompt-chline"><span class="prompt-chlabel">成功渠道</span>${ok.length
        ? ok.map(chip).join("") : '<span class="prompt-chip empty">暂无</span>'}</div>
      <div class="prompt-chline"><span class="prompt-chlabel">未成功/待采</span>${bad.length
        ? bad.map(chip).join("") : '<span class="prompt-chip empty">暂无</span>'}</div>
    </div>` : "";
    return `<div class="prompt">
      <div class="prompt-main"><span class="no">${i + 1}</span><span class="txt">${esc(p.text)}</span>${tag}</div>
      ${channels}
    </div>`;
  }).join("");
}

function renderProgress(s) {
  const done = (s.progress && s.progress.done) || 0;
  const total = (s.progress && s.progress.total) || 0;
  $("progressText").textContent = `${done}/${total}`;
  $("bar").style.width = total ? Math.round((done / total) * 100) + "%" : "0%";
  $("countdown").textContent = s.countdown > 0 ? `下一条约 ${s.countdown}s 后` : "";
  const phaseText = {
    typing: "正在输入问题…",
    waiting_answer: "已发送，等待平台回答…",
    reporting: "回答已抓到，正在回传…",
    gap: "拟人间隔中，下一条尚未开始。",
  };
  $("runHint").textContent = s.collecting
    ? (phaseText[s.phase] || "采集进行中，浏览器窗口会自动操作；请勿手动关闭窗口或切走登录账号。")
    : "采集时浏览器窗口会自动打开；可随时停止。";
}

function renderLogs(s) {
  const lines = s.logs || [];
  const text = lines.join("\n");

  if (text === LOG_SIG) return;
  LOG_SIG = text;
  const box = $("log");
  box.textContent = text || "等待连接…";
  if (AUTO_SCROLL) box.scrollTop = box.scrollHeight;
}

function renderAndroid(a) {
  if (!a) return;
  const p = a.preflight || {};
  const preRunning = !!p.running;
  const preReady = !!p.ready;
  const items = p.items || [];
  const missing = items.filter((x) => !x.ok);
  const fixable = missing.filter((x) => x.fixable);

  const checksBox = $("androidChecksBox");
  const checksSummary = $("androidChecksSummary");
  if (checksSummary) {
    checksSummary.textContent = "环境检测详情" + (
      preRunning ? "（检测中…）" :
      items.length
        ? `（${items.length} 项${missing.length ? "，缺少 " + missing.length + " 项" : "，全部通过"}）`
        : "");
  }
  if (checksBox) {
    if (!preReady || preRunning || !items.length) {
      checksBox.open = true;
      ANDROID_CHECKS_AUTO_COLLAPSED = false;
    } else if (!ANDROID_CHECKS_AUTO_COLLAPSED) {
      checksBox.open = false;
      ANDROID_CHECKS_AUTO_COLLAPSED = true;
    }
  }

  const envStatus = $("androidEnvStatus");
  envStatus.textContent = preRunning ? "检测中…" :
    (preReady ? "环境就绪" : (items.length ? "缺少 " + missing.length + " 项" : "未检测"));
  envStatus.className = "tag " + (preRunning ? "blue" : preReady ? "green" :
    (items.length ? "red" : "gray"));

  const checkBox = $("androidChecks");
  const sig = JSON.stringify(items.map((x) => [x.key, x.ok, x.detail, x.fixable]));
  if (checkBox.dataset.sig !== sig) {
    checkBox.dataset.sig = sig;
    checkBox.innerHTML = items.map((x) => {
      const dot = x.ok ? "ok" : (x.fixable ? "warn" : "bad");
      return `<div class="check"><span class="dot ${dot}"></span>` +
        `<div><span class="nm">${escCheck(x.name)}</span>` +
        `<span class="dt">${escCheck(x.detail || "")}</span></div></div>`;
    }).join("");
  }

  const checkBtn = $("androidCheckBtn");
  checkBtn.disabled = preRunning;
  checkBtn.textContent = preRunning ? "检测中…" : (items.length ? "重新检测" : "开始检测");
  const installBtn = $("androidInstallBtn");
  installBtn.classList.toggle("hidden", !fixable.length);
  installBtn.disabled = preRunning;
  installBtn.textContent = preRunning ? "处理中…" :
    "一键安装缺失环境（" + fixable.length + "）";
  $("androidEnvHint").textContent = preRunning
    ? "正在检测/安装，请稍候；日志见下方。"
    : (preReady
      ? "环境全部就绪，可以填写采集链接。"
      : (fixable.length
        ? "可一键安装：" + fixable.map((x) => x.name).join("、") + "；其余项需按提示手动处理。"
        : "请先按提示处理缺失环境，然后点「重新检测」。"));
  const envLog = $("androidEnvLog");
  const envText = (p.logs || []).slice(-20).join("\n");
  if (envLog.dataset.sig !== envText) {
    envLog.dataset.sig = envText;
    envLog.textContent = envText || "等待环境检测…";
    envLog.scrollTop = envLog.scrollHeight;
  }
  $("androidStartArea").classList.toggle("hidden", !preReady);
  if (!preReady && !preRunning && !items.length && !ANDROID_PREFLIGHT_AUTO) {
    ANDROID_PREFLIGHT_AUTO = true;
    doAndroidCheck();
  }

  $("androidPhase").textContent = ANDROID_PHASE_TEXT[a.phase] || a.phase || "-";
  const batch = (a.server_status && a.server_status.batch) || {};
  const summary = batch.summary || null;
  const summaryBox = $("androidSummary");
  if (summary && summary.total) {
    const parts = ["成功 " + (summary.success || 0),
                   "失败 " + (summary.failed || 0)];
    if (summary.skipped) parts.push("跳过 " + summary.skipped);
    if (!summary.finished) parts.push("待执行 " + (summary.pending || 0));
    summaryBox.textContent =
      (summary.finished ? "本批次已结束：" : "本批次进行中：") +
      parts.join(" · ") + " · 共 " + summary.total + " 条";
    summaryBox.classList.toggle("summary-done", !!summary.finished);
    summaryBox.classList.remove("hidden");
    if (summary.finished) $("androidPhase").textContent = "已结束";
  } else {
    summaryBox.textContent = "";
    summaryBox.classList.add("hidden");
  }
  const dev = a.server_status && a.server_status.device;
  $("androidDevice").textContent = a.device_id
    ? ((dev && (dev.device_name || dev.model)) || a.device_id)
    : "-";
  $("androidSerial").textContent = a.serial || "-";
  const err = $("androidError");
  err.textContent = a.error || "";
  err.classList.toggle("hidden", !a.error);

  const qrBox = $("androidQrBox");
  const qr = $("androidQr");
  if (a.qr_png) {
    if (qr.dataset.src !== a.qr_png) {
      qr.src = a.qr_png;
      qr.dataset.src = a.qr_png;
    }
    qrBox.classList.remove("hidden");
  } else {
    qrBox.classList.add("hidden");
  }
  const urlBox = $("androidUrl");
  if (urlBox) {
    urlBox.textContent = (!a.qr_png && a.enrollment_url)
      ? "二维码生成失败，可直接复制绑定链接：" + a.enrollment_url : "";
    urlBox.classList.toggle("hidden", !urlBox.textContent);
  }

  const startBtn = $("androidStartBtn");
  const stopBtn = $("androidStopBtn");
  startBtn.disabled = !!a.running;
  startBtn.textContent = a.running ? "安卓采集运行中" : "一键启动安卓采集";
  stopBtn.classList.toggle("hidden", !a.running);
}

function renderLogin(s) {
  const running = !!s.login_running;
  $("loginBar").classList.toggle("hidden", !running);
  const err = $("loginError");
  err.textContent = s.login_error || "";
  err.classList.toggle("hidden", !s.login_error);
  if (running) {
    const name = s.login_platform || "";
    $("loginHint").textContent =
      "浏览器窗口已打开" + (name ? `（${name}）` : "") +
      "：请用你自己的账号登录，完成后点下面按钮保存。";
  }
}

const VERIFY_PHASE_TEXT = {
  before_send: "发送前",
  after_send_before_answer: "已发送、等待回答",
  waiting_answer: "等待回答",
  before_share: "回答完成、分享前",
  sharing: "分享过程中",
};

function fmtRemain(seconds) {
  const total = Math.max(0, Number(seconds || 0));
  const mm = Math.floor(total / 60);
  const ss = Math.floor(total % 60);
  return `${String(mm).padStart(2, "0")}:${String(ss).padStart(2, "0")}`;
}

function renderVerification(s) {
  const v = s.verification;
  const card = $("verificationCard");
  if (!card) return;
  card.classList.toggle("hidden", MODE === "android" || !v);
  if (!v) return;

  const name = v.verification_platform_name || v.verification_platform || "平台";
  $("verifyTitle").textContent = `${name}需要人工验证`;
  $("verifyReason").textContent = v.status === "manual_paused"
    ? "已暂停该平台，当前问题保留未完成。"
    : "检测到滑块/验证码，采集已暂停。请在打开的浏览器窗口完成验证。";
  $("verifyQuery").textContent = v.verification_query || "（未知问题）";
  $("verifyPlatform").textContent = name;
  $("verifyPhase").textContent = VERIFY_PHASE_TEXT[v.verification_phase] || v.verification_phase || "-";
  const started = (v.verification_started_at || "").replace("T", " ").slice(11, 19);
  $("verifyStarted").textContent = started || "-";
  const remain = Number(
    s.verification_remaining_secs != null
      ? s.verification_remaining_secs
      : (v.verification_remaining_secs || 0)
  );
  const closed = v.status === "waiting_verification_resume"
    || v.verification_browser_open === false;
  $("verifyRemain").textContent = closed ? "验证窗口已关闭" : fmtRemain(remain);

  const shot = $("verifyShot");
  const sig = v.verification_started_at || v.verification_screenshot || "";
  if (v.verification_screenshot) {
    if (shot.dataset.sig !== sig) {
      shot.src = "/api/verification/screenshot?t=" + encodeURIComponent(sig);
      shot.dataset.sig = sig;
    }
    shot.classList.remove("hidden");
  } else {
    shot.classList.add("hidden");
  }

  const msg = $("verifyCheckMsg");
  let message = "";
  if (v.verification_check_failed && v.verification_check_message) {
    message = "仍未检测到验证完成：" + v.verification_check_message
      + "。连续失败将暂停该平台并进入风控冷却。";
  } else if (closed) {
    message = "验证窗口已关闭：请重新打开该平台窗口完成验证，或点「暂停该平台」。";
  }
  msg.textContent = message;
  msg.classList.toggle("hidden", !message);

  $("verifyCheckBtn").disabled = closed;
  $("verifyFocusBtn").disabled = closed;
}

function renderButtons(s) {
  const connectBtn = $("connectBtn");
  connectBtn.disabled = CONNECTING;
  connectBtn.textContent = CONNECTING ? "连接中…" : (s.connected ? "重新连接" : "连接任务");

  const startBtn = $("startBtn");
  const stopBtn = $("stopBtn");
  const saveBtn = $("saveLoginBtn");

  if (saveBtn) saveBtn.disabled = !s.login_running;
  const cancelBtn = $("cancelLoginBtn");
  if (cancelBtn) cancelBtn.disabled = !s.login_running;

  if (s.collecting) {
    startBtn.classList.add("hidden");
    stopBtn.classList.remove("hidden");
  } else {
    startBtn.classList.remove("hidden");
    stopBtn.classList.add("hidden");
    const verifying = !!s.verification;
    const requiredOk = (s.required_configured != null)
      ? s.required_configured : s.all_configured;
    const required = new Set(
      (s.required_platforms && s.required_platforms.length)
        ? s.required_platforms
        : (s.platforms || []).map((p) => p.code)
    );
    const cooling = (s.platforms || []).some(
      (p) => required.has(p.code) && p.chat_url && Number(p.risk_cooldown || 0) > 0
    );
    const can = s.connected && requiredOk && !s.login_running && !cooling && !verifying;
    startBtn.disabled = !can;
    if (!s.connected) startBtn.textContent = "请先连接任务";
    else if (s.login_running) startBtn.textContent = "请先完成登录保存";
    else if (!requiredOk) startBtn.textContent = "请先完成待采平台登录";
    else if (verifying) startBtn.textContent = "请先处理人工验证";
    else if (cooling) startBtn.textContent = "有平台风控冷却，请重新登录或稍后再试";
    else if (s.status === "incomplete") startBtn.textContent = "补采未完成项";
    else startBtn.textContent = "开始采集";
  }
}

/* ---------- 操作 ---------- */
async function doConnect() {
  const link = $("linkInput").value.trim();
  if (!link) { toast("请先粘贴分配采集链接"); return; }
  CONNECTING = true;
  renderButtons(STATE || {});
  try {
    await api("/api/connect", { link });
    await refresh();
    toast("任务已连接");
  } catch (e) {
    toast(e.message);
  } finally {
    CONNECTING = false;
    if (STATE) renderButtons(STATE);
  }
}

async function doLogin(code) {
  try {
    await api("/api/login", { platform: code });
    toast("正在打开浏览器，请登录…");
    refresh();
  } catch (e) {
    const msg = e.message || "";
    if (msg.includes("登录流程") || msg.includes("取消登录")) {
      toast("请先点「取消登录」，再重新去登录");
    } else {
      toast(msg);
    }
  }
}

async function doCancelLogin() {
  try {
    await api("/api/login_cancel", {});
    toast("已取消登录");
    refresh();
  } catch (e) {
    toast(e.message);
  }
}

async function doResetLogin(code) {
  if (!confirm("将清除该平台在本机的登录数据并重新打开登录窗口，确定吗？")) return;
  try {
    await api("/api/reset_platform", { platform: code });
    PLATFORM_SIG = "";
    await refresh();
    await doLogin(code);
  } catch (e) {
    toast(e.message);
  }
}

async function doSaveLogin() {
  try {
    await api("/api/login_save", {});
    toast("正在保存登录态…");
    refresh();
  } catch (e) {
    toast(e.message);
  }
}

async function doStart() {
  try {
    await api("/api/start", {});
    toast("开始采集");
    refresh();
  } catch (e) {
    toast(e.message);
  }
}

async function doStop() {
  if (!confirm("确定停止本次采集吗？当前这条回答结束后停止，已完成的结果会保留。")) return;
  try {
    await api("/api/stop", {});
    toast("已请求停止");
    refresh();
  } catch (e) {
    toast(e.message);
  }
}

async function doQuit() {
  if (!confirm("退出采集小组件？正在进行的采集会停止。")) return;
  try { await api("/api/quit", {}); } catch (e) { /* 退出时忽略 */ }
  window.close();
}

/* ---------- 人工验证 ---------- */
async function doVerifyFocus() {
  try {
    const r = await api("/api/verification/focus", {});
    if (r && r.ok === false) toast(r.detail || "验证窗口已关闭");
    else toast("已切到验证窗口，请完成滑块/验证码");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doVerifyCheck() {
  try {
    const r = await api("/api/verification/check", {});
    if (r && r.ok === false) toast(r.detail || "验证窗口已关闭");
    else toast("正在检查验证结果…");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doVerifyPause() {
  if (!confirm("暂停该平台？当前问题保留未完成，平台会进入风控冷却。")) return;
  try {
    await api("/api/verification/pause", {});
    toast("已暂停该平台");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doVerifyNotify() {
  try {
    await api("/api/notification/repeat", {});
    toast("已再次发送人工验证通知");
  } catch (e) { toast(e.message); }
}

/* ---------- 安卓 App 采集 ---------- */
async function doAndroidStart() {
  const link = $("androidLinkInput").value.trim();
  if (!link) { toast("请先粘贴分配采集链接"); return; }
  $("androidStartBtn").disabled = true;
  try {
    await api("/api/android/start", { link });
    toast("已启动，请用手机扫码");
    refresh();
  } catch (e) {
    toast(e.message);
  } finally {
    if (STATE) renderAndroid(STATE.android);
  }
}

async function doAndroidStop() {
  if (!confirm("停止安卓采集？正在执行的任务会中断。")) return;
  try {
    await api("/api/android/stop", {});
    toast("已停止安卓采集");
    refresh();
  } catch (e) { toast(e.message); }
}

/* ---------- 绑定 ---------- */
document.querySelectorAll(".mode").forEach((btn) => {
  btn.onclick = () => {
    MODE = btn.dataset.mode || "web";
    document.querySelectorAll(".mode").forEach((x) => {
      x.classList.toggle("on", x === btn);
    });
    render();
  };
});
$("androidCheckBtn").onclick = doAndroidCheck;
$("androidInstallBtn").onclick = doAndroidInstall;
$("androidStartBtn").onclick = doAndroidStart;
$("androidStopBtn").onclick = doAndroidStop;
$("connectBtn").onclick = doConnect;
$("linkInput").addEventListener("keydown", (e) => { if (e.key === "Enter") doConnect(); });
$("saveLoginBtn").onclick = doSaveLogin;
$("cancelLoginBtn").onclick = doCancelLogin;
$("startBtn").onclick = doStart;
$("stopBtn").onclick = doStop;
$("verifyFocusBtn").onclick = doVerifyFocus;
$("verifyCheckBtn").onclick = doVerifyCheck;
$("verifyPauseBtn").onclick = doVerifyPause;
$("verifyNotifyBtn").onclick = doVerifyNotify;
$("quitBtn").onclick = doQuit;
$("log").addEventListener("scroll", () => {
  const box = $("log");
  AUTO_SCROLL = box.scrollHeight - box.scrollTop - box.clientHeight < 24;
});

refresh();
setInterval(refresh, 1000);
