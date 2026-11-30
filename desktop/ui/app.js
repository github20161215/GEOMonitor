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
  waiting_scan: "等待手机绑定",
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
let ANDROID_SIG = "";

function escCheck(v) {
  return String(v ?? "").replace(/[&<>"']/g, (s) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[s]));
}

function androidDevices(s) {
  return (s && s.android && s.android.devices) || [];
}

async function androidPost(path, body) {
  return api(path, body || {});
}

async function doAndroidScan() {
  try {
    await androidPost("/api/android/scan", {});
    toast("已重新扫描 ADB 设备");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidCheck(serial) {
  try {
    await androidPost("/api/android/check", { serial: serial || "" });
    toast(serial ? "开始检测该手机环境…" : "开始检测全部手机环境…");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidInstall(serial) {
  try {
    await androidPost("/api/android/install", { serial: serial || "" });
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

/* 紧凑的自定义确认框，替代原生 confirm（原生弹窗在小窗口里太宽）。 */
function uiConfirm(message, opts = {}) {
  const mask = $("confirmMask");
  const ok = $("confirmOk");
  const cancel = $("confirmCancel");
  $("confirmTitle").textContent = opts.title || "确认操作";
  $("confirmMsg").textContent = message;
  ok.textContent = opts.okText || "确定";
  ok.className = "btn " + (opts.danger === false ? "primary" : "danger");
  mask.classList.remove("hidden");
  return new Promise((resolve) => {
    const done = (value) => {
      mask.classList.add("hidden");
      ok.onclick = null;
      cancel.onclick = null;
      mask.onclick = null;
      resolve(value);
    };
    ok.onclick = () => done(true);
    cancel.onclick = () => done(false);
    mask.onclick = (e) => { if (e.target === mask) done(false); };
  });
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

let REFRESH_FAILS = 0;
async function refresh() {
  try {
    STATE = await api("/api/state");
    REFRESH_FAILS = 0;
    render();
  } catch (e) {
    REFRESH_FAILS += 1;
    if (REFRESH_FAILS === 5) {
      toast("本地服务已断开，请关闭窗口后重新打开桌面助手");
    }
  }
}

/* 把 fetch 网络层错误翻译成人话，避免只显示英文 Failed to fetch */
function friendlyErr(e) {
  const msg = (e && e.message) || String(e);
  if (/failed to fetch|networkerror|load failed/i.test(msg)) {
    return "本地服务已断开，请关闭窗口后重新打开桌面助手";
  }
  return msg;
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
    !!p.login_free,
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
    } else if (p.login_free) {
      act = '<span class="tag green">✔ 无需登录</span>';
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

function androidCleanLogs(logs) {
  return (logs || []).filter((line) => !line.includes("[env] READY")).slice(-8);
}

function androidEnvText(dev) {
  const p = dev.preflight || {};
  const items = p.items || [];
  const missing = items.filter((x) => !x.ok);
  if (p.running) return "环境检测中…";
  if (!items.length) return dev.online ? "未检测" : "手机离线";
  if (!missing.length) return "环境就绪";
  return "缺少 " + missing.length + " 项：" + missing
    .map((x) => x.name).slice(0, 3).join("、");
}

function androidCard(dev) {
  const p = dev.preflight || {};
  const items = p.items || [];
  const missing = items.filter((x) => !x.ok);
  const fixable = missing.filter((x) => x.fixable);
  const phase = !dev.online ? "离线"
    : (ANDROID_PHASE_TEXT[dev.phase] || dev.phase || "未启动");
  const phaseClass = !dev.online ? "gray"
    : (ANDROID_PHASE_CLASS[dev.phase] || (dev.phase === "idle" ? "gray" : "blue"));
  const summary = dev.summary || {};
  const prog = dev.progress || {};
  const job = dev.current_job || {};
  const heartbeat = (dev.last_seen || "").replace("T", " ").slice(11, 19);
  const qrHint = dev.auto_enroll
    ? `桌面已自动触发 <b>${esc(dev.serial)}</b> 绑定，无需扫码；若手机未响应可扫上面的码`
    : `请用 <b>${esc(dev.serial)}</b> 这台手机扫码`;
  const qr = dev.qr_png ? `<div class="dev-qr"><img src="${esc(dev.qr_png)}" alt="扫码绑定">
      <p class="hint">${qrHint}</p></div>` : "";
  const progressText = prog.total
    ? `进度 ${Number(prog.done || 0)}/${Number(prog.total || 0)}`
    : (dev.batch_id ? "进度 0/3" : "尚未领取批次");
  const summaryText = summary.total
    ? `成功 ${summary.success || 0} · 失败 ${summary.failed || 0}` +
      (summary.skipped ? ` · 跳过 ${summary.skipped}` : "") +
      (summary.finished ? " · 已结束" : ` · 待执行 ${summary.pending || 0}`)
    : "";
  const currentText = job.query_str
    ? `「${esc(String(job.query_str).slice(0, 42))}」· ${esc(job.platform_name || job.platform_code || "")}`
    : (dev.running ? "等待 Host 领取任务…" : "暂无当前任务");
  const envDetail = items.length ? `<details class="dev-checks">
      <summary>环境检测详情（${items.length} 项）</summary>
      ${items.map((x) => `<div class="check"><span class="dot ${x.ok ? "ok" : (x.fixable ? "warn" : "bad")}"></span>
        <div><span class="nm">${escCheck(x.name)}</span><span class="dt">${escCheck(x.detail || "")}</span></div></div>`).join("")}
    </details>` : "";
  const logs = androidCleanLogs(dev.logs);
  return `<div class="dev-card" data-serial="${esc(dev.serial)}">
    <div class="dev-head">
      <b>${esc(dev.name || dev.serial || "手机")}</b>
      <span class="code">${esc(dev.serial || "-")}</span>
      <span class="tag ${dev.online ? "green" : "gray"}">${dev.online ? "在线" : "离线"}</span>
      <span class="tag ${phaseClass}">${esc(phase)}</span>
      ${dev.device_id ? '<span class="tag green">已绑定</span>'
        : (dev.qr_png ? '<span class="tag amber">待扫码</span>' : "")}
    </div>
    <div class="dev-meta">
      <span>设备 ${esc((dev.device_id || "-").slice(0, 14))}</span>
      <span>心跳 ${esc(heartbeat || "-")}</span>
      <span>${esc(androidEnvText(dev))}</span>
    </div>
    ${envDetail}
    <div class="dev-progress">
      <div>${esc(progressText)} <span class="hint">${esc(summaryText)}</span></div>
      <div class="dev-current">${currentText}</div>
    </div>
    ${qr}
    ${dev.error ? `<p class="hint error">${esc(dev.error)}</p>` : ""}
    <div class="dev-actions">
      <button class="mini" data-dev="check" data-serial="${esc(dev.serial)}" ${p.running ? "disabled" : ""}>${p.running ? "检测中…" : "重新检测"}</button>
      ${fixable.length ? `<button class="mini primary" data-dev="install" data-serial="${esc(dev.serial)}" ${p.running ? "disabled" : ""}>安装缺失（${fixable.length}）</button>` : ""}
      ${dev.running
        ? `<button class="mini" data-dev="stop" data-serial="${esc(dev.serial)}">停止采集</button>` +
          (dev.phase === "waiting_scan"
            ? `<button class="mini" data-dev="rebind" data-serial="${esc(dev.serial)}">重新绑定</button>`
            : "")
        : `<button class="mini primary" data-dev="${dev.device_id ? "rebind" : "start"}" data-serial="${esc(dev.serial)}">${dev.device_id ? "重新绑定" : "开始采集"}</button>`}
    </div>
    <details class="dev-logbox"><summary>独立日志</summary>
      <div class="dev-log">${esc(logs.join("\n") || "等待日志…")}</div>
    </details>
  </div>`;
}

function renderAndroid(a) {
  if (!a) return;
  const devices = a.devices || [];
  $("androidEmptyHint").classList.toggle("hidden", !!devices.length);

  const sig = JSON.stringify(devices.map((d) => [
    d.serial, d.online, d.phase, d.running, d.device_id, d.qr_png,
    d.auto_enroll, d.error, d.device_name, d.last_seen, d.batch_id, d.progress,
    d.summary, d.current_job && d.current_job.job_id,
    (d.preflight || {}).running, (d.preflight || {}).ready,
    ((d.preflight || {}).items || []).map((x) => [x.key, x.ok, x.detail]),
    androidCleanLogs(d.logs),
  ]));
  if (sig !== ANDROID_SIG) {
    ANDROID_SIG = sig;
    $("androidDeviceList").innerHTML = devices.map(androidCard).join("");
  }

  const online = devices.filter((d) => d.online);
  const ready = devices.filter((d) => (d.preflight || {}).ready);
  const anyFixable = devices.some((d) => ((d.preflight || {}).items || [])
    .some((x) => !x.ok && x.fixable));
  const envStatus = $("androidEnvStatus");
  envStatus.textContent = devices.length
    ? `在线 ${online.length}/${devices.length} · 环境就绪 ${ready.length}/${devices.length}`
    : "未检测到手机";
  envStatus.className = "tag " + (devices.length && online.length === devices.length
    && ready.length === devices.length ? "green" : (devices.length ? "amber" : "gray"));

  const installAll = $("androidInstallAllBtn");
  installAll.classList.toggle("hidden", !anyFixable);
  $("androidEnvHint").textContent = devices.length
    ? "每台手机独立检测、独立领取 3 条 query、独立启动/停止；一台异常不影响其他手机。"
    : "未检测到手机：请连接 USB 并开启调试授权，然后点「重新扫描设备」。";
  $("androidCheckAllBtn").disabled = devices.some((d) => (d.preflight || {}).running);
  $("androidStartAllBtn").disabled = !online.length;
  $("androidStopAllBtn").disabled = !devices.some((d) => d.running);

  if (MODE === "android" && !devices.length && !ANDROID_AUTO_SCAN) {
    ANDROID_AUTO_SCAN = true;
    doAndroidScan();
  }
}

let ANDROID_AUTO_SCAN = false;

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

let VERIFY_SIG = "";

function restoreTitle() {
  if (VERIFY_SIG) {
    VERIFY_SIG = "";
    document.title = "AnswerBit 采集小组件";
  }
}

function renderVerification(s) {
  const v = s.verification;
  const card = $("verificationCard");
  if (!card) return;
  if (MODE === "android") {
    card.classList.add("hidden");
    restoreTitle();
    return;
  }
  card.classList.toggle("hidden", !v);
  if (!v) {
    restoreTitle();
    return;
  }

  const name = v.verification_platform_name || v.verification_platform || "平台";
  // 新出现的人工验证：窗口标题提醒 + 自动滚动到验证卡片，避免用户
  // 停留在采集日志区域而错过 5 分钟验证窗口。
  const verifySig = `${v.verification_platform}|${v.verification_started_at}|${v.status}`;
  if (verifySig !== VERIFY_SIG) {
    VERIFY_SIG = verifySig;
    document.title = `⚠ ${name}需要人工验证 · AnswerBit 采集小组件`;
    try {
      card.scrollIntoView({ behavior: "smooth", block: "center" });
    } catch (e) { /* 老内核不支持 smooth，忽略 */ }
  }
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
  if (!/[?&]token=/i.test(link) && !/\/collect-share\/[A-Za-z0-9_-]{8,}/.test(link)) {
    toast("链接缺少 token，请从网页工作台点「复制本页链接」后粘贴完整链接");
    return;
  }
  CONNECTING = true;
  renderButtons(STATE || {});
  try {
    await api("/api/connect", { link });
    await refresh();
    toast("任务已连接");
  } catch (e) {
    toast(friendlyErr(e));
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
  if (!(await uiConfirm("将清除该平台在本机的登录数据并重新打开登录窗口，确定吗？",
    { title: "重新登录", okText: "清除并登录" }))) return;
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
  if (!(await uiConfirm("确定停止本次采集吗？当前这条回答结束后停止，已完成的结果会保留。",
    { title: "停止采集", okText: "停止" }))) return;
  try {
    await api("/api/stop", {});
    toast("已请求停止");
    refresh();
  } catch (e) {
    toast(e.message);
  }
}

async function doQuit() {
  if (!(await uiConfirm("退出采集小组件？正在进行的采集会停止。",
    { title: "退出小组件", okText: "退出" }))) return;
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
  if (!(await uiConfirm("暂停该平台？当前问题保留未完成，平台会进入风控冷却。",
    { title: "暂停该平台", okText: "暂停" }))) return;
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

/* ---------- 安卓 App 采集（多设备） ---------- */
function androidLink() {
  const link = $("androidLinkInput").value.trim();
  if (!link) { toast("请先粘贴分配采集链接"); return ""; }
  return link;
}

async function doAndroidStart(serial) {
  const link = androidLink();
  if (!link) return;
  try {
    await androidPost("/api/android/start", { link, serial });
    toast(serial ? "已启动，请用该手机扫码" : "已启动");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidStop(serial) {
  if (!(await uiConfirm("停止这台手机的安卓采集？正在执行的任务会中断，其他手机不受影响。",
    { title: "停止这台手机", okText: "停止" }))) return;
  try {
    await androidPost("/api/android/stop", { serial });
    toast("已停止该手机采集");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidRebind(serial) {
  if (!(await uiConfirm("重新绑定这台手机？会停止当前采集并生成新的专属二维码，其他手机不受影响。",
    { title: "重新绑定", okText: "重新绑定" }))) return;
  const link = androidLink();
  if (!link) return;
  try {
    await androidPost("/api/android/stop", { serial });
    await androidPost("/api/android/start", { link, serial });
    toast("已重新生成该手机的二维码");
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidStartAll() {
  const link = androidLink();
  if (!link) return;
  try {
    const r = await androidPost("/api/android/start_all", { link });
    const errors = (r && r.errors) || [];
    toast(errors.length ? `部分手机未启动：${errors[0]}` : "已启动全部手机，请分别扫码");
    const box = $("androidGlobalError");
    box.textContent = errors.join("；");
    box.classList.toggle("hidden", !errors.length);
    refresh();
  } catch (e) { toast(e.message); }
}

async function doAndroidStopAll() {
  if (!(await uiConfirm("停止全部手机的安卓采集？各手机已完成的结果会保留。",
    { title: "停止全部手机", okText: "全部停止" }))) return;
  try {
    await androidPost("/api/android/stop_all", {});
    toast("已停止全部手机采集");
    refresh();
  } catch (e) { toast(e.message); }
}

async function onDeviceAction(ev) {
  const btn = ev.target.closest("[data-dev]");
  if (!btn) return;
  const serial = btn.dataset.serial || "";
  const action = btn.dataset.dev;
  if (action === "check") await doAndroidCheck(serial);
  else if (action === "install") await doAndroidInstall(serial);
  else if (action === "start") await doAndroidStart(serial);
  else if (action === "stop") await doAndroidStop(serial);
  else if (action === "rebind") await doAndroidRebind(serial);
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
$("androidScanBtn").onclick = doAndroidScan;
$("androidCheckAllBtn").onclick = () => doAndroidCheck("");
$("androidInstallAllBtn").onclick = () => doAndroidInstall("");
$("androidStartAllBtn").onclick = doAndroidStartAll;
$("androidStopAllBtn").onclick = doAndroidStopAll;
$("androidDeviceList").addEventListener("click", onDeviceAction);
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

/* 窗口关闭时通知本地服务及时退出；刷新页面会发 resume 取消 */
function notifyResume() {
  try { navigator.sendBeacon("/api/resume"); } catch (e) { /* 忽略 */ }
}
window.addEventListener("pagehide", () => {
  try { navigator.sendBeacon("/api/window_closed"); } catch (e) { /* 忽略 */ }
});
window.addEventListener("pageshow", notifyResume);
notifyResume();
