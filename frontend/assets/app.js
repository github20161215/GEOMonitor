/* 当前品牌：本地记忆 + /api/meta 校验。切换品牌后全站所有页面数据按该品牌加载。 */
let BRAND_ID = localStorage.getItem("ab_brand_id") || "2104844592137371648";
const TEAM_ID = "2104828187010662400";
const APP_ROOT_PATH = (() => {
  const parts = location.pathname.split("/").filter(Boolean);
  const appIndex = parts.lastIndexOf("app");
  return appIndex > 0 ? "/" + parts.slice(0, appIndex).join("/") : "";
})();

function withAppRoot(path) {
  return path.startsWith("/") ? `${APP_ROOT_PATH}${path}` : path;
}

const state = {
  meta: null,
  team: null,
  cache: {},
  route: "overview",
  promptFilter: { status: "all", group: "all", platforms: [] },
  recordFilter: { platform: "all", promptId: null, day: null, range: null, tab: "all", q: "", sel: null },
  hm: { view: "line", metric: "score" },
  articleFilter: "all",
  productFilter: "all",
  // 概览页维度筛选：空数组 = 不限（全部）
  ovFilter: { platforms: [], groups: [], competitors: [] },
  ovOptions: { platforms: [], groups: [], competitors: [] },
};

/* ---------------- utils ---------------- */
const $ = (sel, root = document) => root.querySelector(sel);
const $$ = (sel, root = document) => Array.from(root.querySelectorAll(sel));

async function api(path, options = {}) {
  const res = await fetch(withAppRoot(withBrandParam(path)), {
    credentials: "same-origin",
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  // 前台所有接口都要登录：会话过期直接弹回登录层
  if (res.status === 401) {
    showPortalLogin("登录已过期，请重新登录");
    throw new Error("401 未登录或登录已过期");
  }
  if (!res.ok) throw new Error(`${res.status} ${await res.text()}`);
  return res.json();
}

/* 前台按品牌隔离：所有 /api 请求都带上当前 brand_id，后端据此强制校验范围。
   /api/portal/* 与后台 /api/admin/* 不在此列。 */
function withBrandParam(path) {
  const p = String(path || "");
  if (!p.startsWith("/api/") || p.startsWith("/api/portal/") || p.startsWith("/api/admin/")) return p;
  if (/[?&]brand_id=/.test(p)) return p;
  return p + (p.includes("?") ? "&" : "?") + "brand_id=" + encodeURIComponent(BRAND_ID);
}

function esc(v) {
  return String(v ?? "").replace(/[&<>"']/g, (s) => ({
    "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;",
  }[s]));
}

function num(v, d = 2) {
  if (v === null || v === undefined || v === "") return "-";
  const n = Number(v);
  return Number.isFinite(n) ? n.toFixed(d) : "-";
}

function pct(v, d = 2) {
  if (v === null || v === undefined || v === "") return "-";
  return `${Number(v).toFixed(d)}%`;
}

function shortDate(v) {
  if (!v) return "-";
  return String(v).slice(0, 10);
}

function platformName(code) {
  const map = { doubao: "豆包", yuanbao: "元宝", deepseek: "DeepSeek", kimi: "Kimi", qwen: "千问", wenxin: "文心一言", baidu_ai: "百度AI+", chatgpt: "ChatGPT", claude: "Claude", gemini: "Gemini", perplexity: "Perplexity" };
  return map[code] || code || "-";
}

function sourceName(code) {
  const map = { 1: "平台生成", 2: "用户创作", 3: "官网文章" };
  return map[code] || "其他";
}

function statusTag(status) {
  // 数字状态只用于「启用/停用」，不要和文章发布状态混用（旧版把 2 映射成"停用"，
  // 而文章 status=2 实际语义是"发布中"）。
  const map = {
    pending: ["待确认", "amber"], processing: ["处理中", "blue"], verifying: ["待验证", "blue"],
    closed: ["已关闭", "green"], draft: ["草稿", "amber"], generated: ["已生成", "green"],
    1: ["启用", "green"], 0: ["停用", "dark"],
  };
  const [text, cls] = map[status] || [status, "dark"];
  return `<span class="tag ${cls}">${esc(text)}</span>`;
}

/* 文章状态：与后端 ARTICLE_STATUS 对齐 */
function articleStatusTag(status) {
  const map = { 1: ["草稿", "amber"], 2: ["发布中", "blue"], 3: ["已发布", "green"], 4: ["已下线", "dark"] };
  const [text, cls] = map[status] || [String(status), "dark"];
  return `<span class="tag ${cls}">${text}</span>`;
}

function table(headers, rows, opts = {}) {
  if (!rows.length) return `<div class="empty">${esc(opts.empty || "暂无数据")}</div>`;
  return `<div class="table-wrap"><table class="${opts.className || ""}">
    <thead><tr>${headers.map((h) => `<th>${h}</th>`).join("")}</tr></thead>
    <tbody>${rows.map((r) => `<tr>${r.map((c) => `<td>${c}</td>`).join("")}</tr>`).join("")}</tbody>
  </table></div>`;
}

function pageHead(title, sub, actions = "") {
  // 页标题与副标题已由外壳顶条展示，这里仅渲染操作按钮
  return actions ? `<div class="page-actions">${actions}</div>` : "";
}

function closeWelcome() {
  const el = $("#welcomeCard");
  if (el) el.style.display = "none";
}

function toast(msg) {
  const el = document.createElement("div");
  el.style.cssText = "position:fixed;left:50%;bottom:34px;transform:translateX(-50%);background:#0f172a;color:#fff;padding:9px 14px;border-radius:9px;font-size:12px;z-index:99;box-shadow:0 8px 24px rgba(15,23,42,.2)";
  el.textContent = msg;
  document.body.appendChild(el);
  setTimeout(() => el.remove(), 2200);
}

/* ---------------- 居中弹窗（替代原生 prompt/confirm，原生框固定在屏幕顶部且样式不可控） ---------------- */
function uiConfirm(message, opts) {
  const o = opts || {};
  return new Promise((resolve) => {
    const mask = document.createElement("div");
    mask.style.cssText = "position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:98;display:flex;align-items:center;justify-content:center";
    const done = (v) => { mask.remove(); resolve(v); };
    mask.innerHTML = `
      <div style="width:420px;max-width:90vw;background:#fff;border-radius:14px;box-shadow:0 20px 60px rgba(15,23,42,.25);padding:22px 24px">
        <h3 style="margin:0 0 10px;font-size:16px;color:var(--ink)">${esc(o.title || "操作确认")}</h3>
        <div style="font-size:13px;color:var(--ink-2);line-height:1.7;white-space:pre-line">${esc(message)}</div>
        <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:20px">
          <button class="btn" id="ucNo">${esc(o.cancelText || "取消")}</button>
          <button class="btn ${o.danger ? "" : "primary"}" id="ucYes" ${o.danger ? 'style="background:var(--red);border-color:var(--red);color:#fff"' : ""}>${esc(o.okText || "确定")}</button>
        </div>
      </div>`;
    mask.onclick = (e) => { if (e.target === mask) done(false); };
    mask.querySelector("#ucYes").onclick = () => done(true);
    mask.querySelector("#ucNo").onclick = () => done(false);
    document.body.appendChild(mask);
    mask.querySelector("#ucYes").focus();
  });
}

/* 居中表单弹窗：fields = [{key,label,value,placeholder,type,required}]，提交返回 {key:value}，取消返回 null */
function uiForm(fields, opts) {
  const o = opts || {};
  return new Promise((resolve) => {
    const mask = document.createElement("div");
    mask.style.cssText = "position:fixed;inset:0;background:rgba(15,23,42,.45);z-index:98;display:flex;align-items:center;justify-content:center";
    const close = (v) => { mask.remove(); resolve(v); };
    mask.innerHTML = `
      <div style="width:420px;max-width:90vw;background:#fff;border-radius:14px;box-shadow:0 20px 60px rgba(15,23,42,.25);padding:22px 24px">
        <h3 style="margin:0 0 14px;font-size:16px;color:var(--ink)">${esc(o.title || "填写信息")}</h3>
        ${fields.map((f, i) => `
          <div style="margin-bottom:12px">
            <label style="display:block;font-size:12px;color:var(--muted);margin-bottom:4px" for="uf_${i}">${esc(f.label)}${f.required ? ' <b style="color:var(--red)">*</b>' : ""}</label>
            <input id="uf_${i}" style="width:100%;box-sizing:border-box;padding:8px 10px;border:1px solid var(--line-2);border-radius:8px;font-size:13px;outline:none"
              type="${esc(f.type || "text")}" value="${esc(f.value ?? "")}" placeholder="${esc(f.placeholder || "")}" data-key="${esc(f.key)}">
          </div>`).join("")}
        <div style="display:flex;justify-content:flex-end;gap:10px;margin-top:16px">
          <button class="btn" id="ufNo">取消</button>
          <button class="btn primary" id="ufYes">${esc(o.okText || "确定")}</button>
        </div>
      </div>`;
    const submit = () => {
      const out = {};
      for (const [i, f] of fields.entries()) {
        const v = mask.querySelector(`#uf_${i}`).value.trim();
        if (f.required && !v) { toast(`${f.label.replace(/（.*）/, "")}不能为空`); mask.querySelector(`#uf_${i}`).focus(); return; }
        out[f.key] = v;
      }
      close(out);
    };
    mask.onclick = (e) => { if (e.target === mask) close(null); };
    mask.addEventListener("keydown", (e) => { if (e.key === "Enter") { e.preventDefault(); submit(); } });
    mask.querySelector("#ufYes").onclick = submit;
    mask.querySelector("#ufNo").onclick = () => close(null);
    document.body.appendChild(mask);
    mask.querySelector("#uf_0").focus();
  });
}

/* ---------------- charts ---------------- */
function lineChart(labels, series, opts = {}) {
  const w = 720, h = opts.height || 220;
  const pad = { l: 38, r: 14, t: 14, b: 26 };
  const all = series.flatMap((s) => s.values).filter((v) => Number.isFinite(Number(v)));
  const min = opts.min ?? Math.min(...all) * 0.92;
  const max = opts.max ?? Math.max(...all) * 1.06;
  const span = max - min || 1;
  // 只有一个采集日时把点放在中间，否则会贴在左边框上
  const x = (i) => labels.length === 1
    ? pad.l + (w - pad.l - pad.r) / 2
    : pad.l + (i / Math.max(labels.length - 1, 1)) * (w - pad.l - pad.r);
  const y = (v) => h - pad.b - ((Number(v) - min) / span) * (h - pad.t - pad.b);
  const tick = opts.tick || ((v) => num(v, 0));
  const grid = [0, 0.25, 0.5, 0.75, 1].map((t) => {
    const gy = pad.t + t * (h - pad.t - pad.b);
    const val = max - t * span;
    return `<line class="grid-line" x1="${pad.l}" y1="${gy}" x2="${w - pad.r}" y2="${gy}"></line>
      <text x="${pad.l - 8}" y="${gy + 4}" text-anchor="end" class="grid-tick">${esc(tick(val))}</text>`;
  }).join("");
  const xLabels = labels.map((l, i) => (i % Math.ceil(labels.length / 6) === 0 || i === labels.length - 1)
    ? `<text x="${x(i)}" y="${h - 8}" text-anchor="middle">${esc(l)}</text>` : "").join("");
  // Catmull-Rom → 贝塞尔平滑曲线（与原版一致的顺滑观感）
  const smoothPath = (vals) => {
    const pts = vals.map((v, i) => [x(i), y(v)]);
    if (pts.length < 3) return `M ${pts.map((p) => p.join(",")).join(" L ")}`;
    let dPath = `M ${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[Math.max(i - 1, 0)], p1 = pts[i], p2 = pts[i + 1], p3 = pts[Math.min(i + 2, pts.length - 1)];
      const c1x = p1[0] + (p2[0] - p0[0]) / 6, c1y = p1[1] + (p2[1] - p0[1]) / 6;
      const c2x = p2[0] - (p3[0] - p1[0]) / 6, c2y = p2[1] - (p3[1] - p1[1]) / 6;
      dPath += ` C ${c1x.toFixed(1)},${c1y.toFixed(1)} ${c2x.toFixed(1)},${c2y.toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
    }
    return dPath;
  };
  const paths = series.map((s) => {
    const line = smoothPath(s.values);
    const dash = s.dash ? ` stroke-dasharray="6 5"` : "";
    const area = opts.area === false ? "" : `<path d="${line} L ${x(s.values.length - 1)},${h - pad.b} L ${x(0)},${h - pad.b} Z" fill="${s.color}0f"></path>`;
    // 单点（只有一个采集日）时 path 只有 M 指令画不出东西，补一个圆点
    const dot = s.values.length === 1
      ? `<circle cx="${x(0)}" cy="${y(s.values[0])}" r="3.6" fill="${s.color}"></circle>`
      : "";
    return `${area}
      <path d="${line}" fill="none" stroke="${s.color}" stroke-width="2"${dash} stroke-linecap="round" stroke-linejoin="round"></path>${dot}`;
  }).join("");
  const crosshair = opts.crosshair
    ? `<line class="trend-cross" x1="0" y1="${pad.t}" x2="0" y2="${h - pad.b}" stroke="#c9cddb" stroke-width="1" stroke-dasharray="3 3" style="display:none"></line>` : "";
  return `<svg class="chart" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
    ${grid}${xLabels}${paths}${crosshair}
  </svg>`;
}

function barList(items, opts = {}) {
  const max = Math.max(...items.map((x) => Number(x.value || 0)), 1);
  return `<div class="bar-list">${items.map((x) => `
    <div class="bar-row">
      <span>${esc(x.label)}</span>
      <div class="bar-track"><div class="bar-fill ${x.cls || ""}" style="width:${Math.min(100, (Number(x.value || 0) / max) * 100)}%"></div></div>
      <span class="bar-value">${x.display || num(x.value)}</span>
    </div>`).join("")}</div>`;
}

function donut(items) {
  const total = items.reduce((s, x) => s + Number(x.count || 0), 0) || 1;
  // 顺序与后端 sen_keys 一致：正面/负面/褒贬不一/中性
  const colors = ["#22c55e", "#ef4444", "#f59e0b", "#94a3b8"];
  let offset = 0;
  const r = 46, c = 2 * Math.PI * r;
  const circles = items.map((x, i) => {
    const len = (Number(x.count || 0) / total) * c;
    const el = `<circle cx="63" cy="63" r="${r}" fill="none" stroke="${colors[i % colors.length]}" stroke-width="14"
      stroke-dasharray="${len} ${c - len}" stroke-dashoffset="${-offset}" transform="rotate(-90 63 63)"></circle>`;
    offset += len;
    return el;
  }).join("");
  return `<div class="donut-wrap">
    <svg class="donut" viewBox="0 0 126 126">${circles}<text x="63" y="60" text-anchor="middle" fill="#64748b" font-size="10">总样本</text><text x="63" y="78" text-anchor="middle" fill="#0f172a" font-size="18" font-weight="700">${total}</text></svg>
    <div class="donut-legend">${items.map((x, i) => `<span><i style="background:${colors[i % colors.length]}"></i>${esc(x.label)}<b>${x.count}</b></span>`).join("")}</div>
  </div>`;
}

function miniLine(values, color = "#2f6fed") {
  if (!values.length) return `<span class="faint">-</span>`;
  const w = 62, h = 20;
  const min = Math.min(...values), max = Math.max(...values);
  const span = max - min || 1;
  const pts = values.map((v, i) => `${(i / Math.max(values.length - 1, 1)) * w},${h - ((v - min) / span) * (h - 2) - 1}`).join(" ");
  return `<svg class="mini-line" viewBox="0 0 ${w} ${h}"><polyline points="${pts}" fill="none" stroke="${color}" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"></polyline></svg>`;
}

/* 创建人单元格：优先用接口返回的 creator_name，没有就显示"—"，不再兜底成写死的 admin */
function creatorCell(name, createdAt, id) {
  if (!name) return `<span class="faint">—</span><div class="tiny">${shortDate(createdAt)}</div>`;
  const initial = String(name).slice(0, 1).toUpperCase();
  return `<span class="avatar-mini" title="${esc(id || "")}">${esc(initial)}</span>${esc(name)}<div class="tiny">${shortDate(createdAt)}</div>`;
}

/* ---------------- shell / router ---------------- */
const routeMeta = {
  overview: ["概览", "一览品牌在大模型中的曝光、排名与趋势等核心监控指标"],
  prompts: ["用户提问", "管理品牌监控提问，追踪各提问在大模型中的曝光与排名表现"],
  analytics: ["洞察分析", "组合时间、监测词、AI 平台和指标，结果可追溯至原始回答"],
  records: ["大模型回答记录", "查看各大模型对品牌相关提问的回答内容与引用详情"],
  materials: ["素材库", "上传品牌资料作为 AI 生文的知识库，建议上传品牌介绍、产品文档、行业报告等"],
  articles: ["内容管理", "文章生成、发布、追踪可在此处全链路闭环，优化您的 GEO 分数"],
  products: ["商品 GEO", "商品卡与店铺在 AI 回答中的曝光与引用流向"],
  team: ["团队视图", "汇总团队内各品牌的提问、文章与排名表现"],
  billing: ["计量中心", "套餐用量、积分消耗与订阅管理"],
  "settings-brands": ["品牌管理", "管理监测品牌与竞品信息"],
  "settings-models": ["大模型监控配置", "配置各平台模型的监控范围与频率"],
  "settings-audit": ["团队日志", "团队成员操作审计记录"],
  agent: ["Answerbit agent", "面向 GEO 优化的智能分析助手"],
};

function setPageHead(route) {
  const [t, s] = routeMeta[route] || routeMeta.overview;
  $("#pageTitle").textContent = t;
  $("#pageSub").textContent = s;
}

function setActiveNav(route) {
  $$(".nav-item").forEach((el) => el.classList.toggle("active", el.dataset.route === route));
}

function navigate(route) {
  const target = `#/${route}`;
  // 点击当前页导航：hash 不变不会触发 hashchange，手动重渲染以刷新数据
  if (location.hash === target || (!location.hash && route === "overview")) {
    renderRoute();
    return;
  }
  location.hash = target;
}

/* 侧边栏导航点击：重置页面临时状态（内容管理的搜索/筛选/嵌入详情）再刷新 */
function navGo(route) {
  if (route === "articles") {
    state.arPage = null;   // 清空搜索、时间/平台筛选、Tab 等临时状态
    state.artTrack = null; // 退出嵌入的文章追踪详情，回到列表
  }
  navigate(route);
}

async function loadMeta() {
  try {
    // 两个首屏接口互不依赖，并行请求可少等一个完整网络往返。
    const [meta, team] = await Promise.all([
      api("/api/meta"),
      api("/api/team/overview"),
    ]);
    state.meta = meta;
    // 校验本地记录的品牌，失效则回落到列表第一个
    const brands = meta.brands || (meta.brand ? [meta.brand] : []);
    state.brands = brands;
    if (brands.length && !brands.some((b) => b.id === BRAND_ID)) {
      BRAND_ID = brands[0].id;
      localStorage.setItem("ab_brand_id", BRAND_ID);
    }
    const brand = brands.find((b) => b.id === BRAND_ID) || meta.brand;
    if (brand) {
      $(".workspace-avatar").textContent = brand.brand_name.slice(0, 1);
      $(".workspace-copy b").textContent = brand.brand_name;
    }
    buildBrandSwitcher();
    // 工作区副标题保持原版样式：公司名 + 入门版 标记，不用接口值覆盖（会丢 plan 标记）
    state.team = team;
    // 角标 = 当前品牌的提问数（原版遗留显示的是「未关闭问题数」，与提问无关，已改）
    const badge = $("#promptBadge");
    if (badge) {
      const brandRow = (team.brands || []).find((b) => b.brand_id === BRAND_ID);
      const pc = brandRow ? brandRow.prompt_count : 0;
      badge.textContent = pc > 0 ? String(pc) : "";
      badge.style.display = pc > 0 ? "" : "none";
    }
  } catch (e) {
    console.warn(e);
  }
}

/* ---------------- 品牌选择 / 新增 / 管理 ---------------- */
function buildBrandSwitcher() {
  const sw = $(".workspace-switch");
  if (!sw || sw.dataset.bound) return;
  sw.dataset.bound = "1";
  sw.style.cursor = "pointer";
  sw.addEventListener("click", (e) => {
    e.stopPropagation();
    toggleBrandMenu();
  });
  document.addEventListener("click", () => closeBrandMenu());
}

function toggleBrandMenu() {
  const exist = $("#brandMenu");
  if (exist) { exist.remove(); return; }
  const brands = state.brands || [];
  const menu = document.createElement("div");
  menu.id = "brandMenu";
  menu.style.cssText = `position:fixed;z-index:60;background:#fff;border:1px solid #e5e9f2;border-radius:12px;
    box-shadow:0 10px 32px rgba(15,23,42,.14);padding:8px;min-width:220px`;
  const rect = $(".workspace-switch").getBoundingClientRect();
  menu.style.left = `${rect.left}px`;
  menu.style.top = `${rect.bottom + 8}px`;
  menu.innerHTML = `
    <div style="font-size:11px;color:#94a3b8;padding:6px 10px 4px">选择品牌</div>
    ${brands.map((b) => `
      <div class="bm-item" onclick="switchBrand('${b.id}')" style="display:flex;align-items:center;justify-content:space-between;
        padding:8px 10px;border-radius:8px;font-size:13px;cursor:pointer">
        <span style="display:flex;align-items:center;gap:8px">
          <span style="width:22px;height:22px;border-radius:6px;background:#eef2ff;color:#4f6ef7;display:grid;place-items:center;font-weight:700;font-size:12px">${esc(b.brand_name.slice(0, 1))}</span>
          ${esc(b.brand_name)}
        </span>
        ${b.id === BRAND_ID ? '<span style="color:#16a34a;font-size:12px;font-weight:600">✓ 当前</span>' : ""}
      </div>`).join("")}
  `;
  document.body.appendChild(menu);
}

function closeBrandMenu() {
  $("#brandMenu")?.remove();
}

async function switchBrand(id) {
  if (id === BRAND_ID) { closeBrandMenu(); return; }
  BRAND_ID = id;
  localStorage.setItem("ab_brand_id", id);
  toast("已切换品牌，正在刷新数据…");
  setTimeout(() => location.reload(), 400);
}

async function addBrand() {
  const v = await uiForm([
    { key: "name", label: "品牌名称", required: true, placeholder: "如：伊利" },
    { key: "alias", label: "品牌别名（逗号分隔，可留空）", placeholder: "如：伊利集团,Yili" },
    { key: "desc", label: "品牌简介（可留空）", placeholder: "会作为监测与生成的背景信息" },
  ], { title: "新增品牌" });
  closeBrandMenu();
  if (!v) return;
  try {
    const b = await adminApi("/brands", { method: "POST", body: JSON.stringify({ brand_name: v.name, alias: v.alias || "", description: v.desc || "" }) });
    toast(`品牌「${b.brand_name}」已创建`);
    localStorage.setItem("ab_brand_id", b.id);
    setTimeout(() => location.reload(), 400);
  } catch (e) {
    toast(`创建失败：${e.message}`);
  }
}

async function deleteBrand(id, name) {
  const ok = await uiConfirm(`确认删除品牌「${name}」？\n其数据将保留但不再展示，且至少需保留一个品牌。`, { title: "删除品牌", okText: "删除", danger: true });
  if (!ok) return;
  try {
    await adminApi(`/brands/${id}`, { method: "DELETE" });
    toast("品牌已删除");
    if (id === BRAND_ID) {
      localStorage.removeItem("ab_brand_id");
      setTimeout(() => location.reload(), 400);
    } else {
      renderSettingsBrands();
    }
  } catch (e) {
    toast(`删除失败：${e.message}`);
  }
}

async function useBrand(id) {
  localStorage.setItem("ab_brand_id", id);
  toast("已切换品牌，正在刷新…");
  setTimeout(() => location.reload(), 400);
}

/* 前端页也走统一管理接口（复用 adminApi） */
async function adminApi(path, options = {}) {
  // 前台账号只读：后台写接口一律拦在本地，避免把 401 当作"登录过期"弹回登录层
  if (PORTAL_ME) throw new Error("前台为只读视图，请在管理后台操作");
  const res = await fetch(withAppRoot(`/api/admin${path}`), {
    headers: { "Content-Type": "application/json" },
    ...options,
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(data.detail || res.statusText);
  return data;
}

async function togglePlatform(brandId, code, enabled) {
  try {
    await adminApi(`/brands/${brandId}/platform-configs/${code}`, { method: "PATCH", body: JSON.stringify({ enabled }) });
    toast(`已${enabled ? "启用" : "停用"} ${platformName(code)}`);
    renderRoute();
  } catch (e) {
    toast(`操作失败：${e.message}`);
  }
}

const pages = {
  overview: renderOverview,
  prompts: renderPrompts,
  analytics: renderAnalytics,
  records: renderRecords,
  articles: renderArticles,
  materials: renderMaterials,
  products: renderProducts,
  team: renderTeam,
  billing: renderBilling,
  "settings-brands": renderSettingsBrands,
  "settings-models": renderSettingsModels,
  "settings-audit": renderSettingsAudit,
  agent: renderAgent,
};

async function renderRoute() {
  const hash = location.hash.replace(/^#\/?/, "") || "overview";
  const [route, query] = hash.split("?");
  const page = pages[route] ? route : "overview";
  state.route = page;
  setActiveNav(page);
  setPageHead(page);
  // 离开内容管理时丢弃嵌入的追踪详情态，避免回来后渲染成上一篇文章
  if (page !== "articles") state.artTrack = null;
  if (query) {
    const params = new URLSearchParams(query);
    if (params.get("prompt")) state.recordFilter.promptId = params.get("prompt");
  }
  const el = $("#page");
  el.innerHTML = `<div class="empty">加载中…</div>`;
  try {
    await pages[page]();
  } catch (e) {
    console.error(e);
    el.innerHTML = `<div class="card"><div class="empty">加载失败：${esc(e.message)}</div></div>`;
  }
}

/* ---------------- overview ---------------- */
/* 环比渲染：cur/prev 来自接口实算值。mode="pct" 表示百分点差，mode="abs" 表示绝对差。 */
function deltaHtml(cur, prev, mode = "pct") {
  const has = Number.isFinite(Number(cur)) && Number.isFinite(Number(prev));
  if (!has) return `<span class="faint">-</span>`;
  const diff = Number(cur) - Number(prev);
  const down = diff < 0;
  return `<span class="delta ${down ? "down" : "up"}"><i class="arrow">${down ? "↘" : "↗"}</i> ${Math.abs(diff).toFixed(2)}${mode === "abs" ? "" : "pp"}</span>`;
}

/* 概览页指标切换（点 KPI 卡切换趋势图/右侧排名面板） */
const OV_METRICS = {
  exposure: { label: "品牌提及率", key: "exposure", fmt: (v) => pct(v), tick: (v) => `${Math.round(v)}%`, min: 0, max: 100, lowerBetter: false, color: "#4f6ef7" },
  avg_rank: { label: "平均排名", key: "avg_rank", fmt: (v) => num(v), tick: (v) => num(v, 0), min: 0, max: 6, lowerBetter: true, color: "#f59e0b" },
  score: { label: "曝光效果分数", key: "score", fmt: (v) => num(v, 0), tick: (v) => num(v, 0), min: 0, max: 100, lowerBetter: false, color: "#2dbfa8" },
};

function setOverviewMetric(m) {
  if (!OV_METRICS[m] || !state.cache.overview) return;
  state.ovMetric = m;
  drawOverview(state.cache.overview);
}

/* 趋势图悬停：十字线 + 浮层。通用化：任何含 svg + .trend-cross + .trend-tip 的 trend-wrap 都可挂 */
function bindChartHover(wrapId, data) {
  const wrap = document.getElementById(wrapId);
  if (!wrap) return;
  const svg = wrap.querySelector("svg");
  const cross = wrap.querySelector(".trend-cross");
  const tip = wrap.querySelector(".trend-tip");
  if (!svg || !cross || !tip || !data) return;
  const PAD_L = 38, PAD_R = 14, VB_W = 720;
  svg.addEventListener("mousemove", (e) => {
    const rect = svg.getBoundingClientRect();
    const vx = (e.clientX - rect.left) / rect.width * VB_W;
    const n = data.labels.length;
    let idx = Math.round((vx - PAD_L) / (VB_W - PAD_L - PAD_R) * (n - 1));
    idx = Math.max(0, Math.min(n - 1, idx));
    const xr = n === 1
      ? PAD_L + (VB_W - PAD_L - PAD_R) / 2
      : PAD_L + idx / Math.max(n - 1, 1) * (VB_W - PAD_L - PAD_R);
    cross.setAttribute("x1", xr);
    cross.setAttribute("x2", xr);
    cross.style.display = "";
    tip.innerHTML = `<div class="tt-date">${esc(data.dates[idx])}</div>` +
      data.series.map((s) => `<div class="tt-row"><i class="tt-dot" style="background:${s.color}"></i><span class="tt-name">${esc(s.name)}</span><b>${s.fmt(s.values[idx])}</b></div>`).join("");
    const wr = wrap.getBoundingClientRect();
    let tx = e.clientX - wr.left + 16;
    if (tx + 150 > wr.width) tx = e.clientX - wr.left - 164;
    tip.style.left = tx + "px";
    tip.style.top = Math.max(4, e.clientY - wr.top - 14) + "px";
    tip.style.display = "block";
  });
  svg.addEventListener("mouseleave", () => { cross.style.display = "none"; tip.style.display = "none"; });
}

/* 概览页趋势图：数据挂在 window.__trend 上 */
function bindTrendHover() {
  bindChartHover("trendWrap", window.__trend);
}

/* ---------------- 概览页：时间筛选（自选区间） ---------------- */
const OV_PRESETS = [
  { key: "today", label: "今天" },
  { key: "yesterday", label: "昨天" },
  { key: "1w", label: "近一周" },
  { key: "2w", label: "近两周" },
  { key: "30d", label: "近30天" },
  { key: "90d", label: "近90天" },
];
const DP_WEEK = ["一", "二", "三", "四", "五", "六", "日"];

function isoDay(d) {
  const p = (n) => String(n).padStart(2, "0");
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
}
function parseDay(s) {
  const [y, m, d] = String(s).split("-").map(Number);
  return new Date(y, m - 1, d);
}
function addDays(d, n) {
  const x = new Date(d.getFullYear(), d.getMonth(), d.getDate());
  x.setDate(x.getDate() + n);
  return x;
}
function mdLabel(s) {
  const d = parseDay(s);
  return `${d.getMonth() + 1}月${d.getDate()}日`;
}
function presetRange(key) {
  const today = new Date();
  if (key === "today") return { start: isoDay(today), end: isoDay(today), label: "今天" };
  if (key === "yesterday") {
    const y = addDays(today, -1);
    return { start: isoDay(y), end: isoDay(y), label: "昨天" };
  }
  const n = { "1w": 7, "2w": 14, "30d": 30, "90d": 90 }[key] || 14;
  return { start: isoDay(addDays(today, -(n - 1))), end: isoDay(today), label: (OV_PRESETS.find((p) => p.key === key) || {}).label || "" };
}
/* 筛选作用域：同一套 chip 面板 / 日期日历在概览、洞察分析、内容管理等页复用
   可传 scope 覆盖（文章追踪详情传 "track"，此时 F_SCOPE 仍是 articles） */
let F_SCOPE = "overview";
function fscope(scope) {
  const S = scope || F_SCOPE;
  if (S === "track") {
    return {
      filter: () => (state.artTrack = state.artTrack || {}),
      options: () => ({}),
      range: () => (state.artTrack ? state.artTrack.range : null),
      days: () => (state.artTrack && state.artTrack.days) || 30,
      setRange: (r) => { if (state.artTrack) state.artTrack.range = r; },
      reload: () => artTrackLoad(),
    };
  }
  if (S === "analytics") {
    return {
      filter: () => state.anFilter,
      options: () => state.anOptions,
      range: () => state.anRange,
      days: () => state.anDays || 14,
      setRange: (r) => { state.anRange = r; },
      reload: () => renderAnalytics(),
      groupAll: "全部提问",
      groupAllChip: () => `全部提问 · ${state.anPromptTotal || 0}`,
    };
  }
  if (S === "articles") {
    return {
      filter: () => (state.arFilter = state.arFilter || {}),
      options: () => state.ovOptions,
      range: () => arSt().range,
      days: () => 30,
      setRange: (r) => { arSt().range = r; },
      reload: () => renderArticlesShell(), // 内容管理为前端过滤，无需重新请求
    };
  }
  if (S === "records") {
    return {
      filter: () => state.recordFilter,
      options: () => ({}),
      range: () => state.recordFilter.range,
      days: () => 30,
      setRange: (r) => { state.recordFilter.range = r; },
      reload: () => renderRecords(), // 重新渲染筛选行（chip 文案）+ 列表
    };
  }
  return {
    filter: () => state.ovFilter,
    options: () => state.ovOptions,
    range: () => state.ovRange,
    days: () => state.ovDays || 14,
    setRange: (r) => { state.ovRange = r; },
    reload: () => renderOverview(),
    groupAll: "全部分组",
    groupAllChip: null,
  };
}

/* 当前生效的时间范围；start 为空 = 走 days 默认口径 */
function ovRangeText() {
  const r = fscope().range();
  if (!r) return "近两周";
  if (r.label) return r.label;
  return `${mdLabel(r.start)} - ${mdLabel(r.end)}`;
}
function ovQuery() {
  const S = fscope();
  const r = S.range();
  let q = r && r.start && r.end ? `&start=${r.start}&end=${r.end}` : `&days=${S.days()}`;
  const f = S.filter() || {};
  if (f.platforms && f.platforms.length) q += `&platform=${encodeURIComponent(f.platforms.join(","))}`;
  if (f.groups && f.groups.length) q += `&group_id=${encodeURIComponent(f.groups.join(","))}`;
  if (F_SCOPE === "analytics" && f.promptId) q += `&prompt_id=${encodeURIComponent(f.promptId)}`;
  if (F_SCOPE === "overview" && f.competitors && f.competitors.length) q += `&competitors=${encodeURIComponent(f.competitors.join(","))}`;
  return q;
}

/* ---------------- 概览/洞察分析 维度筛选（大模型 / 分组 / 竞品） ---------------- */
function ovfDef(kind) {
  if (kind === "platform") {
    return {
      stateKey: "platforms", allText: "全部大模型", unit: "个大模型",
      valueOf: (o) => o.code, nameOf: (o) => o.name || platformName(o.code),
      countOf: (o) => o.sample_count,
    };
  }
  if (kind === "group") {
    return {
      stateKey: "groups", allText: fscope().groupAll, unit: "个分组",
      valueOf: (o) => o.id, nameOf: (o) => o.title_name,
      countOf: (o) => o.prompt_count,
    };
  }
  return {
    stateKey: "competitors", allText: "全部竞品", unit: "个竞品",
    valueOf: (o) => o.id, nameOf: (o) => o.name, countOf: null,
  };
}

/* chip 文案：未选=全部，单选=名称，多选=已选 N 个 */
function ovFilterChip(kind) {
  const def = ovfDef(kind);
  const sel = fscope().filter()[def.stateKey] || [];
  const opts = fscope().options()[def.stateKey] || [];
  let text = def.allText;
  if (kind === "group" && F_SCOPE === "analytics" && fscope().filter().promptId) {
    text = state.anSelPromptName || "已选提问";
    if (text.length > 14) text = text.slice(0, 14) + "…";
  } else if (kind === "group" && !sel.length && fscope().groupAllChip) {
    text = fscope().groupAllChip();
  } else if (sel.length === 1) {
    const o = opts.find((x) => def.valueOf(x) === sel[0]);
    text = o ? def.nameOf(o) : sel[0];
  } else if (sel.length > 1) {
    text = `已选 ${sel.length} ${def.unit}`;
  }
  const active = sel.length || (kind === "group" && F_SCOPE === "analytics" && fscope().filter().promptId) ? " active" : "";
  return `<button class="filter-chip${active}" id="ovChip_${kind}" onclick="ovfTogglePanel('${kind}')">${esc(text)}<i class="caret">⌄</i></button>`;
}

function ovfTogglePanel(kind) {
  const exist = document.getElementById("ovfPanel");
  if (exist && exist.dataset.kind === kind) { exist.remove(); return; }
  if (exist) exist.remove();
  const panel = document.createElement("div");
  panel.className = "ovf-panel";
  panel.id = "ovfPanel";
  panel.dataset.kind = kind;
  document.body.appendChild(panel);
  ovfRender();
  ovfPlace();
}

function ovfPlace() {
  const panel = document.getElementById("ovfPanel");
  if (!panel) return;
  const chip = document.getElementById(`ovChip_${panel.dataset.kind}`);
  if (!chip) return;
  const r = chip.getBoundingClientRect();
  panel.style.top = r.bottom + 8 + "px";
  panel.style.left = Math.min(r.left, window.innerWidth - panel.offsetWidth - 16) + "px";
}

function ovfClose() {
  const p = document.getElementById("ovfPanel");
  if (p) p.remove();
}

function ovfRender() {
  const panel = document.getElementById("ovfPanel");
  if (!panel) return;
  const kind = panel.dataset.kind;
  const def = ovfDef(kind);
  const sel = fscope().filter()[def.stateKey] || [];
  const opts = fscope().options()[def.stateKey] || [];
  const items = opts.map((o) => {
    const v = def.valueOf(o);
    const cnt = def.countOf ? def.countOf(o) : null;
    // 分组面板：分组行可展开显示组内提问，点提问单选
    if (kind === "group" && F_SCOPE === "analytics") {
      const open = !!((state.anQOpen = state.anQOpen || {})[v]);
      const kids = open ? ovfGroupKids(v) : "";
      return `<div class="ovf-gwrap">
        <div class="ovf-grow">
          <label class="ovf-item">
            <input type="checkbox" ${sel.includes(v) ? "checked" : ""} onchange="ovfToggle('group','${esc(v)}')">
            <span class="ovf-nm">${esc(def.nameOf(o))}</span>
            ${cnt === null || cnt === undefined ? "" : `<span class="ovf-cnt">${cnt}</span>`}
          </label>
          <span class="ovf-caret${open ? " open" : ""}" title="展开提问" onclick="ovfGroupExpand('${esc(v)}')">▸</span>
        </div>
        ${open ? `<div class="ovf-kids">${kids || `<div class="ovf-loading">加载中…</div>`}</div>` : ""}
      </div>`;
    }
    return `<label class="ovf-item">
      <input type="checkbox" ${sel.includes(v) ? "checked" : ""} onchange="ovfToggle('${kind}','${esc(v)}')">
      <span class="ovf-nm">${esc(def.nameOf(o))}</span>
      ${cnt === null || cnt === undefined ? "" : `<span class="ovf-cnt">${cnt}</span>`}
    </label>`;
  }).join("");
  const selPrompt = kind === "group" && F_SCOPE === "analytics" ? fscope().filter().promptId : null;
  panel.innerHTML = `
    <div class="ovf-head"><b>${def.allText}</b><span class="ovf-sub">${selPrompt ? "已选 1 个提问" : sel.length ? `已选 ${sel.length} / ${opts.length}` : `共 ${opts.length} 个`}</span></div>
    <div class="ovf-list">
      <label class="ovf-item ovf-all"><input type="checkbox" ${sel.length || selPrompt ? "" : "checked"} onchange="ovfClearSel()"><span class="ovf-nm">全部（不筛选）</span></label>
      ${items || `<div class="ovf-empty">暂无可选项</div>`}
    </div>
    <div class="ovf-foot">
      <a href="javascript:void(0)" onclick="ovfSelectAll()">全选</a>
      <a href="javascript:void(0)" onclick="ovfClearSel()">清空</a>
      <button class="btn primary" onclick="ovfClose()">完成</button>
    </div>`;
}

/* 分组展开：拉取组内提问（缓存），渲染为可选子行 */
async function ovfGroupExpand(gid) {
  state.anQOpen = state.anQOpen || {};
  state.anQOpen[gid] = !state.anQOpen[gid];
  state.cache.groupPrompts = state.cache.groupPrompts || {};
  if (state.anQOpen[gid] && !state.cache.groupPrompts[gid]) {
    state.cache.groupPrompts[gid] = null; // 占位：加载中
    try {
      const d = await api(`/api/prompts?brand_id=${BRAND_ID}&group_id=${encodeURIComponent(gid)}&page=1&page_size=200`);
      state.cache.groupPrompts[gid] = (d.prompts || []).map((p) => ({ id: p.id, query_str: p.query_str }));
    } catch { state.cache.groupPrompts[gid] = []; }
  }
  ovfRender();
}

function ovfGroupKids(gid) {
  const list = (state.cache.groupPrompts || {})[gid];
  if (!list) return ""; // 加载中占位
  const cur = fscope().filter().promptId;
  return list.map((p) => `
    <div class="ovf-item ovf-sub${cur === p.id ? " on" : ""}" onclick="ovfPickPrompt('${esc(p.id)}','${esc(gid)}','${esc((p.query_str || "").replace(/'/g, ""))}')">
      <span class="ovf-dot"></span><span class="ovf-nm" title="${esc(p.query_str || "")}">${esc(p.query_str || "（无提问原文）")}</span>
    </div>`).join("") || `<div class="ovf-loading">该分组暂无提问</div>`;
}

function ovfPickPrompt(pid, gid, name) {
  const S = fscope();
  const f = S.filter();
  if (f.promptId === pid) {
    f.promptId = null; // 再点一次取消
  } else {
    f.promptId = pid;
    f.groups = []; // 提问单选与分组多选互斥，避免 AND 过滤为空
    state.anSelPromptName = name || "已选提问";
  }
  ovfApply();
}

function ovfToggle(kind, value) {
  const def = ovfDef(kind);
  const S = fscope();
  const sel = (S.filter()[def.stateKey] || []).slice();
  const i = sel.indexOf(value);
  if (i >= 0) sel.splice(i, 1); else sel.push(value);
  S.filter()[def.stateKey] = sel;
  ovfApply();
}

function ovfSelectAll() {
  // 全选等价于"不筛选"：直接清空，chip 显示「全部」，请求里也不带该参数
  const panel = document.getElementById("ovfPanel");
  if (!panel) return;
  const def = ovfDef(panel.dataset.kind);
  fscope().filter()[def.stateKey] = [];
  if (panel.dataset.kind === "group" && F_SCOPE === "analytics") fscope().filter().promptId = null;
  ovfApply();
}

function ovfClearSel() {
  const panel = document.getElementById("ovfPanel");
  if (!panel) return;
  const def = ovfDef(panel.dataset.kind);
  fscope().filter()[def.stateKey] = [];
  if (panel.dataset.kind === "group" && F_SCOPE === "analytics") fscope().filter().promptId = null;
  ovfApply();
}

function ovResetFilters() {
  if (F_SCOPE === "analytics") state.anFilter = { platforms: [], groups: [], promptId: null };
  else state.ovFilter = { platforms: [], groups: [], competitors: [] };
  ovfClose();
  fscope().reload();
}

/* 筛选后重新取数；面板仍开着就刷新面板内容与位置（#page 重绘后 chip 是新节点） */
function ovfApply() {
  const panel = document.getElementById("ovfPanel");
  const kind = panel ? panel.dataset.kind : null;
  fscope().reload().then(() => {
    if (!kind || !document.getElementById("ovfPanel")) return;
    ovfRender();
    ovfPlace();
  });
}

/* 已选项在最新数据里不存在时清掉，避免筛选卡死在空结果上 */
function ovPruneFilters() {
  const S = fscope();
  const opts = S.options() || {};
  const keys = F_SCOPE === "analytics" ? ["platforms", "groups"] : ["platforms", "groups", "competitors"];
  keys.forEach((key) => {
    const list = opts[key];
    if (!list || !list.length) return;
    const def = ovfDef(key === "platforms" ? "platform" : key === "groups" ? "group" : "competitor");
    const valid = new Set(list.map((o) => def.valueOf(o)));
    S.filter()[key] = (S.filter()[key] || []).filter((v) => valid.has(v));
  });
}


function dpOpen(chipEl, scope) {
  dpClose();
  const dpScope = scope || F_SCOPE;
  state.dpScope = dpScope;
  const S = fscope(dpScope);
  const today = new Date();
  const curRange = S.range();
  // 记录页无范围 = 全部时间（日历不预选）；追踪详情无范围 = 按 days 天数预选；其余页默认近两周
  let cur;
  if (curRange && curRange.start) cur = { start: curRange.start, end: curRange.end };
  else if (dpScope === "records") cur = { start: null, end: null };
  else if (dpScope === "track") {
    const n = Math.min(Math.max((state.artTrack && state.artTrack.days) || 30, 1), 366);
    cur = { start: isoDay(addDays(today, -(n - 1))), end: isoDay(today) };
  }
  else cur = { start: isoDay(addDays(today, -13)), end: isoDay(today) };
  state.dp = { from: cur.start, to: cur.end, month: new Date(parseDay(cur.end || isoDay(today)).getFullYear(), parseDay(cur.end || isoDay(today)).getMonth(), 1) };

  const chip = chipEl || document.getElementById("ovTimeChip");
  const panel = document.createElement("div");
  panel.className = "dp-panel";
  panel.id = "dpPanel";
  panel.innerHTML = `
    <div class="dp-presets">
      ${(dpScope === "records" ? [...OV_PRESETS, { key: "all", label: "全部时间" }] : OV_PRESETS).map((p) => `<button class="dp-preset" data-key="${p.key}" onclick="dpPickPreset('${p.key}')">${p.label}</button>`).join("")}
    </div>
    <div class="dp-main">
      <div class="dp-head">
        <button class="dp-nav" onclick="dpShiftMonth(-1)">‹</button>
        <span class="dp-title" id="dpTitle"></span>
        <button class="dp-nav" onclick="dpShiftMonth(1)">›</button>
      </div>
      <div class="dp-week">${DP_WEEK.map((w) => `<span>${w}</span>`).join("")}</div>
      <div class="dp-grid" id="dpGrid"></div>
      <div class="dp-foot">
        <span class="dp-hint" id="dpHint"></span>
        <div class="dp-actions">
          <button class="btn" onclick="dpClose()">取消</button>
          <button class="btn primary" id="dpApplyBtn" onclick="dpApply()">应用</button>
        </div>
      </div>
    </div>`;
  document.body.appendChild(panel);
  if (chip) {
    const r = chip.getBoundingClientRect();
    panel.style.top = r.bottom + 8 + "px";
    panel.style.left = Math.min(r.left, window.innerWidth - panel.offsetWidth - 16) + "px";
  }
  dpRender();
}

function dpClose() {
  const p = document.getElementById("dpPanel");
  if (p) p.remove();
}

function dpShiftMonth(n) {
  const d = state.dp.month;
  state.dp.month = new Date(d.getFullYear(), d.getMonth() + n, 1);
  dpRender();
}

function dpPickPreset(key) {
  const S = fscope(state.dpScope);
  if (key === "all") {
    S.setRange(null);
    state.ovPresetKey = "all";
    dpClose();
    S.reload();
    return;
  }
  const r = presetRange(key);
  S.setRange(r);
  state.ovPresetKey = key;
  dpClose();
  S.reload();
}

function dpPickDay(s) {
  const dp = state.dp;
  if (!dp.from || (dp.from && dp.to && dp.from !== dp.to)) {
    // 起手：点一下设为起，等第二下落终
    dp.from = s;
    dp.to = s;
    dp.picking = true;
  } else if (dp.picking) {
    if (s < dp.from) { dp.to = dp.from; dp.from = s; } else { dp.to = s; }
    dp.picking = false;
  } else {
    dp.from = s;
    dp.to = s;
    dp.picking = true;
  }
  dpRender();
}

function dpRender() {
  const dp = state.dp;
  if (!dp) return;
  const y = dp.month.getFullYear();
  const mo = dp.month.getMonth();
  document.getElementById("dpTitle").textContent = `${y}年${mo + 1}月`;

  const firstWeekday = (new Date(y, mo, 1).getDay() + 6) % 7; // 周一 = 0
  const start = addDays(new Date(y, mo, 1), -firstWeekday);
  const todayStr = isoDay(new Date());
  const cells = [];
  for (let i = 0; i < 42; i++) {
    const d = addDays(start, i);
    const s = isoDay(d);
    const out = d.getMonth() !== mo;
    const inRange = dp.from && dp.to && s >= dp.from && s <= dp.to;
    const edge = s === dp.from || s === dp.to;
    cells.push(`<button class="dp-day${out ? " out" : ""}${inRange ? " in" : ""}${edge ? " edge" : ""}${s === todayStr ? " today" : ""}" onclick="dpPickDay('${s}')">${d.getDate()}</button>`);
  }
  document.getElementById("dpGrid").innerHTML = cells.join("");

  const hint = document.getElementById("dpHint");
  if (hint) hint.textContent = !dp.from ? "全部时间 · 可选预设或自定范围" : dp.picking ? "请选择结束日期" : `${mdLabel(dp.from)} - ${mdLabel(dp.to)} · 共 ${(parseDay(dp.to) - parseDay(dp.from)) / 86400000 + 1} 天`;

  document.querySelectorAll("#dpPanel .dp-preset").forEach((b) => {
    if (b.dataset.key === "all") { b.classList.toggle("active", !dp.from); return; }
    const r = presetRange(b.dataset.key);
    b.classList.toggle("active", !!dp.from && r.start === dp.from && r.end === dp.to);
  });
}

function dpApply() {
  const dp = state.dp;
  const S = fscope(state.dpScope);
  if (!dp || !dp.from) {
    if (dp && state.dpScope === "records") { S.setRange(null); dpClose(); S.reload(); return; }
    return dpClose();
  }
  const same = dp.from === dp.to;
  S.setRange({ start: dp.from, end: dp.to, label: same ? mdLabel(dp.from) : "" });
  state.ovPresetKey = null;
  dpClose();
  S.reload();
}

document.addEventListener("mousedown", (e) => {
  const p = document.getElementById("dpPanel");
  if (!p) return;
  if (p.contains(e.target) || (e.target.closest && (e.target.closest("#ovTimeChip") || e.target.closest("#recTimeChip") || e.target.closest("#atpTimeChip")))) return;
  dpClose();
});

/* 维度筛选面板：点面板外收起（chip 自身由 onclick 切换，不在此处理） */
document.addEventListener("mousedown", (e) => {
  const p = document.getElementById("ovfPanel");
  if (!p) return;
  if (p.contains(e.target)) return;
  if (e.target.closest && e.target.closest('[id^="ovChip_"]')) return;
  ovfClose();
});

let _ovSeq = 0; // 概览请求序号：连续切换筛选时，丢弃过期响应避免回跳
async function renderOverview() {
  F_SCOPE = "overview";
  const seq = ++_ovSeq;
  const d = await api(`/api/dashboard/overview?brand_id=${BRAND_ID}${ovQuery()}`);
  if (seq !== _ovSeq) return;
  state.cache.overview = d;
  state.ovOptions = d.filter_options || state.ovOptions;
  if (d.filters) {
    // 以后端实际生效的筛选为准（全选/空选都会被规范化）
    state.ovFilter = {
      platforms: d.filters.platforms || [],
      groups: d.filters.groups || [],
      competitors: d.filters.competitors || [],
    };
  }
  ovPruneFilters();
  state.ovDays = (d.range && d.range.days) || state.ovDays || 14;
  if (!state.ovMetric) state.ovMetric = "exposure";
  drawOverview(d);
}

/* 当前筛选范围的一行摘要（给趋势卡副标题用） */
function ovScopeText() {
  const parts = [];
  const pf = state.ovFilter.platforms || [];
  const gf = state.ovFilter.groups || [];
  const cf = state.ovFilter.competitors || [];
  if (pf.length) {
    const names = pf.map((c) => {
      const o = (state.ovOptions.platforms || []).find((x) => x.code === c);
      return o ? (o.name || platformName(c)) : platformName(c);
    });
    parts.push(names.length <= 2 ? names.join("、") : `${names.slice(0, 2).join("、")} 等 ${names.length} 个平台`);
  }
  if (gf.length) {
    const names = gf.map((id) => {
      const o = (state.ovOptions.groups || []).find((x) => x.id === id);
      return o ? o.title_name : id;
    });
    parts.push(names.length <= 2 ? names.join("、") : `${names.slice(0, 2).join("、")} 等 ${names.length} 个分组`);
  }
  if (cf.length) {
    const names = cf.map((id) => {
      const o = (state.ovOptions.competitors || []).find((x) => x.id === id);
      return o ? o.name : id;
    });
    parts.push(`对比 ${names.length <= 2 ? names.join("、") : names.length + " 个竞品"}`);
  }
  return parts.join(" · ");
}

function drawOverview(d) {
  const m = OV_METRICS[state.ovMetric || "exposure"];
  const t = d.trend;

  // 环比：直接用后端算好的绝对差，不在前端重算窗口
  const fl = {
    exposure: d.kpi.exposure_fluctuation,
    avg_rank: d.kpi.rank_fluctuation,
    score: d.kpi.score_fluctuation,
  };
  const deltaCell = (key) => {
    const raw = fl[key];
    if (raw === null || raw === undefined) return `<span class="faint">无对比数据</span>`;
    const v = Number(raw);
    if (!Number.isFinite(v) || v === 0) return `<span class="faint">持平</span>`;
    // 箭头 = 数值走向；颜色 = 好坏（平均排名越小越好）
    const good = key === "avg_rank" ? v < 0 : v > 0;
    return `<span class="delta ${good ? "up" : "down"}"><i class="arrow">${v < 0 ? "↘" : "↗"}</i> ${Math.abs(v).toFixed(2)}${key === "exposure" ? "pp" : ""}</span>`;
  };

  const labels = t.map((x) => x.date.slice(5));
  const dates = t.map((x) => x.date);
  const emptyTrend = t.length === 0;
  // 三条曲线全部来自后端实算：本级 + 竞品（competitor_trends）
  const ownColor = "#4f6ef7"; // 我的品牌恒为蓝紫色，不随返回顺序变化
  const compPalette = ["#35c26b", "#f59e0b", "#ef4444", "#a855f7", "#2dbfa8"]; // 竞品：绿/橙/红/紫/青，互区分
  let _ci = 0;
  // 后端已按日期轴对齐（缺数据给 null）。补洞规则：先用前一个有效值，开头缺则用后一个，
  // 避免折线出现 NaN 或整段塌到 0（排名 0 会被误读成第一）。
  const fillGaps = (arr) => {
    const a = (arr || []).map((v) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v)));
    let last = null;
    for (let i = 0; i < a.length; i++) { if (a[i] === null) a[i] = last; else last = a[i]; }
    let next = null;
    for (let i = a.length - 1; i >= 0; i--) { if (a[i] === null) a[i] = next; else next = a[i]; }
    return a;
  };
  const series = (d.competitor_trends || []).map((c) => {
    const raw = c[state.ovMetric] ?? (state.ovMetric === "exposure" ? c.values : null) ?? [];
    const vals = fillGaps(raw);
    if (!vals.some((v) => v !== null)) return null; // 该品牌整段无数据 → 不画这条线
    return {
      name: c.competitor_name,
      color: c.is_own ? ownColor : compPalette[(_ci++) % compPalette.length],
      values: vals.map((v) => (v === null ? 0 : v)),
      dash: !c.is_own,
      fmt: m.fmt,
    };
  }).filter(Boolean);
  window.__trend = { labels, dates, series };
  window.bindTrendHover = bindTrendHover;

  const noSample = Number(d.kpi.sample_count || 0) === 0;
  const kpiDefs = [
    { key: "exposure", label: "品牌提及率", val: noSample ? "无数据" : pct(d.kpi.exposure) },
    { key: "avg_rank", label: "平均排名", val: noSample ? "无数据" : num(d.kpi.avg_rank) },
    { key: "score", label: "曝光效果分数", val: noSample ? "无数据" : num(d.kpi.score, 0) },
  ];
  const kpiCells = kpiDefs.map((k) => `
    <div class="kpi-cell ${state.ovMetric === k.key ? "active" : ""}" style="cursor:pointer" onclick="setOverviewMetric('${k.key}')">
      <div class="kpi-label">${k.label} <i class="q">ⓘ</i></div>
      <div class="kpi-value">${k.val}</div>
      <div class="kpi-delta">环比 ${deltaCell(k.key)}</div>
      <div class="kpi-underline"><i style="width:${state.ovMetric === k.key ? "100%" : "0"}"></i></div>
    </div>`).join("");

  const ranked = [...d.competitors].sort((a, b) => m.lowerBetter
    ? (Number(a[m.key]) || 0) - (Number(b[m.key]) || 0)
    : (Number(b[m.key]) || 0) - (Number(a[m.key]) || 0));
  const vals = ranked.map((c) => Number(c[m.key]) || 0);
  const maxV = Math.max(...vals, 0.0001);
  const minV = Math.min(...vals);
  const myIdx = ranked.findIndex((c) => c.is_own || c.competitor_id === "0");
  const shareRows = ranked.map((c, i) => {
    const v = Number(c[m.key]) || 0;
    const frac = m.lowerBetter ? 1 - (v - minV) / (maxV - minV || 1) : v / maxV;
    return `<div class="share-row ${i === myIdx ? "own" : ""}">
      <span class="share-rank">${i + 1}</span>
      <span class="nm">${esc(c.competitor_name)}</span>
      <div class="share-track"><i style="width:${Math.max(6, frac * 100)}%"></i></div>
      <span class="val">${m.fmt(v)}</span>
    </div>`;
  }).join("");

  // 分组卡：三张全部读 groups_metrics，不再用 exposure*0.5+(5-rank)*6 现拼分数
  const groupCard = (title, key, fmt) => {
    const flKey = { exposure: "exposure_fluctuation", avg_rank: "rank_fluctuation", score: "score_fluctuation" }[key];
    const unit = key === "exposure" ? "pp" : "";
    // 箭头表示"数值走向"，颜色表示"好坏"：
    // 平均排名越小越好，所以 ↗(变大) 是变差；其余指标 ↗ 是变好。
    const arrowOf = (fv) => (fv < 0 ? "↘" : "↗");
    const goodOf = (fv) => (key === "avg_rank" ? fv < 0 : fv > 0);
    const rows = (d.groups_metrics || []).map((g) => {
      const empty = Number(g.sample_count || 0) === 0;
      const v = empty ? "—" : fmt(Number(g[key] ?? 0));
      const rawFl = g[flKey];
      let delta;
      if (empty) delta = `<span class="faint">—</span>`;
      else if (rawFl === null || rawFl === undefined) delta = `<span class="faint">无对比数据</span>`;
      else {
        const fv = Number(rawFl);
        delta = !Number.isFinite(fv) || fv === 0
          ? `<span class="faint">持平</span>`
          : `<span class="delta ${goodOf(fv) ? "up" : "down"}"><i class="arrow">${arrowOf(fv)}</i> ${Math.abs(fv).toFixed(2)}${unit}</span>`;
      }
      return [esc(g.title_name), `<b>${v}</b>`, delta];
    });
    return `<div class="card tight">
      <div class="section-head"><h3>${title}</h3></div>
      ${table(["分组", "当前值", "环比"], rows, { className: "mini-table" })}
    </div>`;
  };

  const domainRows = d.domains.map((x) => [
    `<b>${x.current_rank}</b>`,
    `<span class="mono" style="cursor:pointer;color:var(--accent)" onclick="dwOpen('${esc(x.domain)}')" title="查看该域名的引用详情">${esc(x.domain)}</span>${x.is_own ? ` <span class="tag blue">官网</span>` : ""}`,
    x.count,
    x.rank_change_status === "up" ? `<span class="delta up">↗ ${Math.abs(x.rank_change)}</span>`
      : x.rank_change_status === "down" ? `<span class="delta down">↘ ${Math.abs(x.rank_change)}</span>`
      : x.rank_change_status === "entered" ? `<span class="tag blue">新进</span>`
      : `<span class="faint">持平</span>`,
  ]);
  const articleRows = d.articles.map((x) => [
    `<b>${x.rank}</b>`,
    `<a href="javascript:void(0)" style="color:inherit;text-decoration:none" title="${x.article_id ? "打开该文章详情" : "进入内容管理查看"}" onclick="openCitedArticle('${x.article_id || ""}', this.textContent)">${esc(x.title)}</a>`,
    x.count,
  ]);
  const scopeText = ovScopeText();

  $("#page").innerHTML = `
    <div class="filters">
      <button class="filter-chip active" id="ovTimeChip" onclick="dpOpen()">
        <svg width="12" height="12" viewBox="0 0 16 16" fill="none" style="vertical-align:-1px;margin-right:4px"><rect x="2" y="3.2" width="12" height="10.6" rx="2" stroke="currentColor" stroke-width="1.3"/><path d="M2 6.4h12M5.4 1.8v2.6M10.6 1.8v2.6" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>${esc(ovRangeText())}<i class="caret">⌄</i>
      </button>
      ${ovFilterChip("platform")}
      ${ovFilterChip("group")}
      ${ovFilterChip("competitor")}
      ${(state.ovFilter.platforms.length || state.ovFilter.groups.length || state.ovFilter.competitors.length)
        ? `<button class="filter-chip" onclick="ovResetFilters()" title="清除大模型 / 分组 / 竞品筛选">✕ 清除筛选</button>` : ""}
      <button class="filter-chip" onclick="toast('提问标签筛选为演示占位')">提问标签<i class="caret">⌄</i></button>
    </div>
    <div class="kpi-strip">${kpiCells}</div>
    <div class="grid g21 mt">
      <div class="card">
        <div class="section-head"><h3>品牌趋势</h3><div class="legend"><span class="hint" style="margin-right:4px">${esc(ovRangeText())}${scopeText ? " · " + esc(scopeText) : ""} · ${t.length} 个采集日</span>${series.map((s) => `<span><i style="background:${s.color}"></i>${esc(s.name)}</span>`).join("")}</div></div>
        <div class="trend-wrap" id="trendWrap">
          ${emptyTrend ? `<div class="trend-empty">${scopeText ? "当前筛选条件下没有采集数据" : "所选区间内没有采集数据"}<br><span>${scopeText ? "放宽大模型 / 分组条件，或换一个时间段" : "换一个时间段，或先到「设置 → 采集」跑一次"}</span></div>` : lineChart(labels, series, { area: false, height: 240, tick: m.tick, min: m.min, max: m.max, crosshair: true })}
          <div class="trend-tip" id="trendTip"></div>
        </div>
      </div>
      <div class="card tight" style="padding:0;overflow:hidden">
        <div class="rank-mine">我的品牌: <b>${noSample ? "—" : "第" + (myIdx + 1) + "名"}</b> 周期值: <b>${noSample ? "—" : m.fmt(d.kpi[m.key])}</b> <span class="chip">环比 ${deltaCell(state.ovMetric)}</span></div>
        <div class="rank-panel-title"><span>${m.label}</span><span class="sort">⇅</span></div>
        ${noSample ? `<div class="rank-empty">所选区间内没有采集数据</div>` : shareRows}
      </div>
    </div>
    <div class="section-head mt"><h3>分组数据总览 <i class="q faint">ⓘ</i></h3></div>
    <div class="grid g3">
      ${groupCard("品牌提及率", "exposure", (v) => pct(v))}
      ${groupCard("平均排名", "avg_rank", (v) => num(v))}
      ${groupCard("曝光效果分数", "score", (v) => num(v, 0))}
    </div>
    <div class="grid g2 mt">
      <div class="card">
        <div class="section-head"><div><h3 style="display:inline">引用域名排行榜</h3>${scopeText ? `<span class="hint" style="margin-left:8px" title="域名引用是基于 brand 的全量快照，不随大模型 / 分组 / 竞品筛选变化">全量口径</span>` : ""}</div><a href="javascript:void(0)" onclick="drOpen()">查看全部</a></div>
        ${table(["排名", "域名", "引用次数", "变化"], domainRows, { className: "mini-table" })}
      </div>
      <div class="card">
        <div class="section-head"><div><h3 style="display:inline">引用文章排行榜</h3>${scopeText ? `<span class="hint" style="margin-left:8px" title="文章引用次数为累计值，不随大模型 / 分组 / 竞品筛选变化">全量口径</span>` : ""}</div><a href="javascript:void(0)" onclick="arOpen()">查看全部</a></div>
        ${table(["排名", "文章标题", "引用次数"], articleRows, { className: "mini-table" })}
      </div>
    </div>
    ${ovRepSection(d)}`;
  bindTrendHover();
  bindChartHover("ovRepTrendWrap", window.__ovRep); // 舆论变化图悬停
}

/* ---------------- prompts ---------------- */
/* 概览页品牌口碑板块：口碑分布 + 舆论变化（数据同洞察分析，口径一致） */
function ovRepSection(d) {
  const st = (d.reputation && d.reputation.sentiment_trend) || {};
  const dates = st.dates || [];
  const labels = dates.map((x) => x.slice(5));
  const senSeries = ["正面", "负面", "褒贬不一", "中性"]
    .map((k) => ({ name: k, color: SEN_COLORS[k], values: (st[k] || []).map((v) => Number(v) || 0), fmt: (v) => num(v, 0) }))
    .filter((s) => s.values.some((v) => v > 0));
  window.__ovRep = { labels, dates, series: senSeries };
  const trendChart = dates.length && senSeries.length
    ? `<div class="trend-wrap" id="ovRepTrendWrap">
        ${lineChart(labels, senSeries, { area: false, min: 0, tick: (v) => num(v, 0), crosshair: true })}
        <div class="trend-tip" id="ovRepTrendTip"></div>
      </div>`
    : `<div class="empty">暂无数据</div>`;
  const senItems = (d.reputation && d.reputation.sentiment) || [];
  return `
    <div class="mt">
      <div style="font-weight:600;font-size:15px;margin:0 0 8px 2px">品牌口碑 <span class="hint" style="font-weight:400;margin-left:8px">了解大模型如何评价您的品牌</span></div>
      <div class="grid g21">
        <div class="card"><div class="section-head"><h3>口碑分布</h3><span class="hint">样本情感构成</span></div>
          ${senItems.some((x) => x.count > 0) ? donut(senItems) : `<div class="empty">暂无数据</div>`}
        </div>
        <div class="card"><div class="section-head"><h3>舆论变化</h3><span class="hint">每日各情感样本数</span></div>
          ${trendChart}
        </div>
      </div>
    </div>`;
}

async function renderPrompts() {
  const [groups, prompts] = await Promise.all([
    api(`/api/prompt-groups?brand_id=${BRAND_ID}`),
    api(`/api/prompts?brand_id=${BRAND_ID}&page=1&page_size=200`),
  ]);
  state.cache.promptGroups = groups.list;
  state.cache.prompts = prompts.prompts;
  state.collapsedGroups = state.collapsedGroups || new Set();
  $("#page").innerHTML = `
    ${pageHead("用户提问", "管理品牌监控提问，追踪各提问在大模型中的曝光与排名表现")}
    <div class="filters">
      <button class="filter-chip ${state.promptFilter.status === "all" ? "active" : ""}" onclick="setPromptStatus('all', this)">全部</button>
      <button class="filter-chip ${state.promptFilter.status === "1" ? "active" : ""}" onclick="setPromptStatus('1', this)">已启用</button>
      <button class="filter-chip ${state.promptFilter.status === "2" ? "active" : ""}" onclick="setPromptStatus('2', this)">已停用</button>
      <select class="select" onchange="setPromptGroup(this.value)">
        <option value="all">全部分组</option>
        ${groups.list.map((g) => `<option value="${g.id}" ${state.promptFilter.group === g.id ? "selected" : ""}>${esc(g.title_name)}</option>`).join("")}
      </select>
      <button class="filter-chip pt-plat-chip ${pfPlatLabel().active ? "active" : ""}" id="ptPlatChip" onclick="ptPlatformMenu(event)">${esc(pfPlatLabel().text)}</button>
      <span class="faint" style="margin-left:auto;font-size:11px">已启用提问 ${prompts.prompts.filter((p) => p.status === 1).length}/${prompts.total}</span>
    </div>
    <div class="section-head" style="margin:4px 0 12px"><div><h3>提问分组（${groups.total}）</h3><span class="hint">已启用提问（${prompts.prompts.filter((p) => p.status === 1).length}/${prompts.total}）</span></div></div>
    <div class="card" style="padding:0;overflow:hidden">
      <div class="grid-table" id="promptGrid"></div>
    </div>`;
  renderPromptGrid();
}

/* 用户提问 · 大模型平台筛选（多选勾选，与内容管理同款面板） */
function pfPlatLabel() {
  const n = (state.promptFilter.platforms || []).length;
  return {
    text: n === 0 ? "大模型平台" : n === 1 ? platformName(state.promptFilter.platforms[0]) : `已选 ${n} 个平台`,
    active: n > 0,
  };
}

function ptPlatformMenu(ev) {
  ev.stopPropagation();
  arPlatformMenu(ev, "prompts");
}

function filteredPrompts() {
  let list = state.cache.prompts || [];
  const { status, group, platforms } = state.promptFilter;
  if (status !== "all") list = list.filter((p) => String(p.status) === status);
  if (group !== "all") list = list.filter((p) => p.group_id === group);
  if (platforms && platforms.length) list = list.filter((p) => (p.platform_codes || (p.platform_labels || [])).some((c) => platforms.includes(c)));
  return list;
}

/* 模型配置列平台标签：logo 图标 + 平台名 */
function platTagHtml(p) {
  const labels = p.platform_labels || [];
  if (!labels.length) return `<span class="tag">全部平台</span>`;
  return labels.map((n, i) => `<span class="tag dark">${plIcon((p.platform_codes || [])[i] || n)}${esc(n)}</span>`).join("");
}

function renderPromptGrid() {
  const grid = $("#promptGrid");
  if (!grid) return;
  const list = filteredPrompts();
  const pfPlats = state.promptFilter.platforms || [];
  const groups = (state.cache.promptGroups || [])
    .filter((g) => state.promptFilter.group === "all" || g.id === state.promptFilter.group)
    .filter((g) => !pfPlats.length || (g.platform_codes || (g.platform_labels || [])).some((c) => pfPlats.includes(c)));
  const head = `<div class="grid-head">
    <div>分组</div><div>模型配置</div><div>排名</div><div>提及率</div><div>趋势</div><div><span class="th-tip" data-tip="启用状态由后台采集配置决定，此处仅展示">启用状态</span></div><div>洞悉</div>
  </div>`;
  const rows = groups.map((g) => {
    const prompts = list.filter((p) => p.group_id === g.id);
    // 洞悉跳转用的名称映射（避免把 query 原文塞进 onclick 属性）
    state._insightNames = state._insightNames || {};
    state._insightNames["g:" + g.id] = g.title_name;
    prompts.forEach((p) => { state._insightNames[p.id] = p.query_str; });
    const enabled = prompts.filter((p) => p.status === 1).length;
    const collapsed = state.collapsedGroups.has(g.id);
    const groupRow = `<div class="grid-row grid-group">
      <div><span class="expander" onclick="togglePromptGroup('${g.id}')">${collapsed ? "›" : "⌄"}</span><b>${esc(g.title_name)}</b><div class="prompt-sub">${esc(g.title_desc || "—")}</div></div>
      <div>${platTagHtml(g)}</div>
      <div><b>${num(g.avg_rank)}</b></div>
      <div><b>${pct(g.exposure)}</b></div>
      <div class="faint">--</div>
      <div><span class="toggle-count">${enabled}/${g.prompt_count}</span></div>
      <div><a class="insight-link" title="查看「${esc(g.title_name)}」在洞察分析中的表现" onclick="goInsight('','${g.id}')">洞悉</a></div>
    </div>`;
    if (collapsed) return groupRow;
    const childRows = prompts.map((p) => `<div class="grid-row grid-child">
      <div class="query-cell query-cell-link" title="查看该提问的回答记录" onclick="goRecordByQuery('${p.id}')">${esc(p.query_str)}<span class="chevron">⌄</span></div>
      <div>${platTagHtml(p)}</div>
      <div><b>${num(p.avg_rank)}</b></div>
      <div><span class="${Number(p.exposure) >= 50 ? "" : "faint"}">${pct(p.exposure)}</span></div>
      <div>${(p.trend && p.trend.length > 1) ? miniLine(p.trend) : `<span class="faint">-</span>`}</div>
      <div>${p.status === 1 ? `<span class="tag blue">启用</span>` : `<span class="tag">停用</span>`}</div>
      <div><a class="insight-link" title="查看该提问在洞察分析中的表现" onclick="goInsight('${p.id}','')">洞悉</a></div>
    </div>`).join("");
    return groupRow + childRows;
  }).join("");
  const footer = `<div class="grid-footer"><span>每页行数: 10 ⌄</span><span>第 1 条到第 ${Math.min(list.length, 10)} 条，共 ${list.length} 条</span><span>‹ ›</span></div>`;
  grid.innerHTML = head + (rows || `<div class="empty">暂无提问</div>`) + footer;
}

function togglePromptGroup(id) {
  if (state.collapsedGroups.has(id)) state.collapsedGroups.delete(id);
  else state.collapsedGroups.add(id);
  renderPromptGrid();
}

/* 用户提问 → 洞悉列：跳到洞察分析并预选该提问（或分组），进入即看所选 query 的分析 */
function goInsight(pid, gid) {
  const names = state._insightNames || {};
  state.anFilter = { platforms: [], groups: gid ? [gid] : [], promptId: pid || null };
  if (pid) state.anSelPromptName = names[pid] || "已选提问";
  navigate("analytics");
}

/* 用户提问 → 点 query：跳到大模型回答记录，只看该提问的回答 */
function goRecordByQuery(pid) {
  const names = state._insightNames || {};
  state.recordFilter = Object.assign(state.recordFilter || {}, { promptId: pid, sel: null, q: "" });
  state.recordQueryName = names[pid] || "";
  navigate("records");
}

function setPromptStatus(status, el) {
  state.promptFilter.status = status;
  $$(".filter-chip:not(.pt-plat-chip)").forEach((x) => x.classList.remove("active"));
  el.classList.add("active");
  renderPromptGrid();
}

function setPromptGroup(group) {
  state.promptFilter.group = group;
  renderPromptGrid();
}

async function openPrompt(id) {
  const prompt = (state.cache.prompts || []).find((p) => p.id === id);
  if (!prompt) return;
  const records = await api(`/api/records?brand_id=${BRAND_ID}&page=1&page_size=100`);
  const related = records.list.filter((r) => r.prompt_id === id);
  openDrawer(prompt.query_str, `
    <div class="record-meta">${statusTag(prompt.status)}<span class="tag dark">${esc(prompt.group_name || "-")}</span>${(prompt.tags || []).map((t) => `<span class="tag blue">${esc(t.name)}</span>`).join("")}</div>
    <div class="grid g3 mt-s">
      <div class="card tight"><div class="kpi-label">提及率</div><div class="kpi-value small">${pct(prompt.exposure)}</div></div>
      <div class="card tight"><div class="kpi-label">平均排名</div><div class="kpi-value small">${num(prompt.avg_rank)}</div></div>
      <div class="card tight"><div class="kpi-label">关联文章</div><div class="kpi-value small">${prompt.trace_article_cnt || 0}</div></div>
    </div>
    <div class="section-head mt"><h3>关联回答</h3><span class="hint">${related.length} 条</span></div>
    ${table(["平台", "排名", "提及", "情感", "采集时间"], related.slice(0, 8).map((r) => [
      `<span class="tag blue">${platformName(r.platform_code)}</span>`, r.rank ? `TOP ${r.rank}` : "-",
      r.mentioned ? '<span class="tag green">已提及</span>' : '<span class="tag">未提及</span>',
      esc(r.sentiment), shortDate(r.collected_at),
    ]), { className: "mini-table", empty: "暂无回答记录" })}
    <div class="mt"><button class="btn primary" onclick="navigate('records')">查看全部回答记录</button></div>
  `);
}

/* ---------------- analytics ---------------- */
let _anSeq = 0; // 洞察分析请求序号：连续切换筛选时丢弃过期响应
async function renderAnalytics() {
  F_SCOPE = "analytics";
  if (!state.anFilter) state.anFilter = { platforms: [], groups: [], promptId: null };
  const seq = ++_anSeq;
  const d = await api(`/api/analytics/overview?brand_id=${BRAND_ID}${ovQuery()}`);
  if (seq !== _anSeq) return;
  state.cache.analytics = d;
  state.anOptions = d.filter_options || state.anOptions || { platforms: [], groups: [] };
  if (d.filters) {
    state.anFilter = {
      platforms: d.filters.platforms || [],
      groups: d.filters.groups || [],
      promptId: d.filters.prompt_id || null,
    };
  }
  ovPruneFilters();
  state.anDays = (d.range && d.range.days) || state.anDays || 14;
  state.anRange = d.range || null; // 回答证据 Tab 的时间过滤用（9.43）
  state.anPromptTotal = (state.anOptions.groups || []).reduce((s, g) => s + (g.prompt_count || 0), 0);
  renderAnalyticsPage(d);
}

function renderAnalyticsPage(d) {
  const tabs = [["core", "核心表现"], ["cross", "交叉诊断"], ["sources", "信源与内容"], ["evidence", "回答证据"]];
  const hasFilter = (state.anFilter.platforms || []).length || (state.anFilter.groups || []).length || state.anFilter.promptId;
  $("#page").innerHTML = `
    ${pageHead("品牌多维分析", "组合时间、监测词、AI 平台和指标，结果可追溯至原始回答", "")}
    <div class="filters">
      ${ovFilterChip("group")}
      <button class="filter-chip${state.anRange ? " active" : ""}" id="ovTimeChip" onclick="dpOpen()">
        <svg width="12" height="12" viewBox="0 0 16 16" fill="none" style="vertical-align:-1px;margin-right:4px"><rect x="2" y="3.2" width="12" height="10.6" rx="2" stroke="currentColor" stroke-width="1.3"/><path d="M2 6.4h12M5.4 1.8v2.6M10.6 1.8v2.6" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>${esc(ovRangeText())}<i class="caret">⌄</i>
      </button>
      ${ovFilterChip("platform")}
      ${hasFilter ? `<button class="filter-chip" onclick="ovResetFilters()" title="清除提问 / 平台筛选">✕ 清除筛选</button>` : ""}
      <span class="th-tip faint" style="margin-left:auto;font-size:11px" data-tip="有效回答 = 当前时间范围与筛选条件下，去重后的回答记录条数。它是提及率、平均排名、曝光效果分数等所有指标的计算分母；样本越多结论越稳定，样本过少时指标容易大幅波动。">有效回答 ${d.kpi.sample_count} · ${d.range ? `${d.range.start} ~ ${d.range.end}` : ""}</span>
    </div>
    <div class="filters" style="margin-top:8px">
      ${tabs.map(([key, label]) => `<button class="filter-chip analytics-tab ${state.analyticsTab === key ? "active" : ""}" onclick="switchAnalyticsTab('${key}', this)">${label}</button>`).join("")}
      <span class="th-tip th-tip-wide faint" style="margin-left:auto;font-size:11px" data-tip="数据完整率 = 五项必填字段填充率中最弱的一项 ÷ 回答记录总数 × 100%。五项检查：提及判定、排名、情感、提问关联、引用明细（取最弱项，即木桶短板口径）。它反映数据健康度，与品牌表现好坏无关；偏低说明部分记录缺字段（如未抓到引用信源），不代表指标不可用。">数据完整率 ${pct(d.quality ? d.quality.rate : 0)}</span>
    </div>
    <div id="analyticsBody"></div>`;
  state.analyticsTab = state.analyticsTab || "core";
  renderAnalyticsBody(d);
}

function switchAnalyticsTab(tab, el) {
  state.analyticsTab = tab;
  $$(".analytics-tab").forEach((x) => x.classList.remove("active"));
  el.classList.add("active");
  renderAnalyticsBody(state.cache.analytics);
}

/* ---------------- 品牌趋势 + 竞品对比（9.42，核心表现 Tab） ---------------- */
const BT_METRICS = {
  exposure: { label: "品牌提及率", key: "values", aggKey: "exposure", fmt: (v) => pct(v), deltaFmt: (v) => Math.abs(v).toFixed(1) + "pp", lowerBetter: false, max: 100 },
  score: { label: "曝光效果分数", key: "score", aggKey: "score", fmt: (v) => num(v, 1), deltaFmt: (v) => Math.abs(v).toFixed(1), lowerBetter: false, max: 100 },
  avg_rank: { label: "平均排名", key: "avg_rank", aggKey: "avg_rank", fmt: (v) => num(v, 2), deltaFmt: (v) => Math.abs(v).toFixed(2), lowerBetter: true, max: 5 },
};

function btFillGaps(arr) {
  const a = (arr || []).map((v) => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v)));
  let last = null;
  for (let i = 0; i < a.length; i++) { if (a[i] === null) a[i] = last; else last = a[i]; }
  let next = null;
  for (let i = a.length - 1; i >= 0; i--) { if (a[i] === null) a[i] = next; else next = a[i]; }
  return a;
}

function setBtMetric(key) {
  state.btMetric = key;
  renderAnalyticsBody(state.cache.analytics);
}

function btSection(d, labels) {
  const def = BT_METRICS[state.btMetric || "exposure"];
  const trends = d.competitor_trends || [];
  const ownColor = "#4f6ef7";
  const compPalette = ["#35c26b", "#f59e0b", "#ef4444", "#a855f7", "#2dbfa8"];
  let ci = 0;
  const series = trends.map((c) => {
    const vals = btFillGaps(c[def.key]);
    if (!vals.some((v) => v !== null)) return null; // 该品牌整段无数据 → 不画
    return {
      name: c.competitor_name,
      color: c.is_own ? ownColor : compPalette[ci++ % compPalette.length],
      values: vals.map((v) => (v === null ? 0 : v)),
      dash: !c.is_own,
      fmt: def.fmt,
    };
  }).filter(Boolean);
  // 悬停浮层数据：完整日期（浮层显示 2026-10-08 这种全格式，轴上仍用 MM-DD）
  const btDates = (d.trend || []).map((x) => x.date);
  window.__btTrend = { labels, dates: btDates, series };
  const chart = series.length
    ? `<div class="trend-wrap" id="btTrendWrap">
        ${lineChart(labels, series, { area: false, min: 0, max: def.max, crosshair: true, tick: (v) => (def.key === "values" ? Math.round(v) + "%" : def.key === "avg_rank" ? "第" + Math.round(v) + "名" : Math.round(v) + "分") })}
        <div class="trend-tip" id="btTrendTip"></div>
      </div>`
    : `<div class="empty">暂无趋势数据</div>`;
  const legend = series.map((s) => `<span class="bt-lgd"><i style="background:${s.color}"></i>${esc(s.name)}</span>`).join("");

  // 均值/增减徽标：全部品牌（我的+竞品）逐日均值，徽标显示区间最后一天，增减 = 最后一天 − 第一天
  const nDays = (d.trend || []).length;
  const avAll = [];
  for (let i = 0; i < nDays; i++) {
    const vs = trends.map((c) => (c[def.key] || [])[i]).map(Number).filter((v) => Number.isFinite(v) && (def.key !== "avg_rank" || v > 0)); // avg_rank=0 视为无数据
    if (vs.length) avAll.push(vs.reduce((s, x) => s + x, 0) / vs.length);
  }
  const unitOf = def.key === "values" ? "" : def.key === "score" ? "分" : "";
  const tipKey = def.lowerBetter ? "rank" : def.key === "values" ? "exposure" : def.key; // values→exposure、avg_rank→rank 口径文案
  let btTags = "";
  if (avAll.length) {
    btTags = `<span class="tag blue th-tip th-tip-wide" style="margin-left:10px" data-tip="${AVG_TIPS[tipKey] || ""}">均值 ${def.fmt(avAll[avAll.length - 1])}${unitOf}</span>`;
    if (avAll.length > 1) {
      const dd = avAll[avAll.length - 1] - avAll[0];
      btTags += def.lowerBetter
        ? `<span class="tag th-tip th-tip-wide" style="margin-left:6px" data-tip="${DELTA_TIPS.rank}">${dd <= 0 ? "降" : "增"}幅 ${Math.abs(dd).toFixed(2)}</span>`
        : `<span class="tag th-tip th-tip-wide" style="margin-left:6px" data-tip="${DELTA_TIPS.normal}">${dd >= 0 ? "增" : "减"} ${def.deltaFmt(Math.abs(dd))}</span>`;
    }
  }

  // 竞品对比条：用窗口聚合值（d.competitors）
  const rows = d.competitors || [];
  const metricOf = (c) => Number(c[def.aggKey]) || 0;
  const vals = rows.map(metricOf);
  const maxV = Math.max(...vals, 0.0001);
  const minV = Math.min(...vals);
  const sorted = rows.slice().sort((a, b) => (def.lowerBetter ? metricOf(a) - metricOf(b) : metricOf(b) - metricOf(a)));
  const myIdx = sorted.findIndex((c) => c.is_own);
  const myRank = myIdx >= 0 ? myIdx + 1 : "-";
  const ownRow = rows.find((c) => c.is_own);
  // 对比前5天：自有品牌序列最新值 vs 5 天前
  const ownT = trends.find((c) => c.is_own);
  let delta = null;
  if (ownT) {
    const arr = btFillGaps(ownT[def.key]);
    const n = arr.length;
    if (n >= 6 && arr[n - 1] !== null && arr[n - 6] !== null) delta = Number(arr[n - 1]) - Number(arr[n - 6]);
  }
  const deltaHtml = delta === null ? `<b class="faint">—</b>`
    : delta === 0 ? `<b class="faint">持平</b>`
    : `<b class="delta ${(def.lowerBetter ? delta < 0 : delta > 0) ? "up" : "down"}"><i class="arrow">${delta > 0 ? "↗" : "↘"}</i> ${def.deltaFmt(delta)}</b>`;
  const bars = sorted.map((c) => {
    const v = metricOf(c);
    const frac = def.lowerBetter ? 1 - (v - minV) / (maxV - minV || 1) : v / maxV;
    return `<div class="cp-row ${c.is_own ? "own" : ""}">
      <span class="cp-nm">${esc(c.competitor_name)}</span>
      <div class="cp-track"><i style="width:${Math.max(4, frac * 100)}%"></i></div>
      <span class="cp-val">${def.fmt(v)}</span>
    </div>`;
  }).join("");

  return `
    <div class="grid g21 mt">
      <div class="card">
        <div class="section-head">
          <div><h3 style="display:inline">品牌趋势</h3>${btTags}<span class="hint" style="margin-left:8px">${esc(ovRangeText())} · 实线 = 我的品牌，虚线 = 竞品</span></div>
          <div style="display:flex;gap:6px">
            ${Object.entries(BT_METRICS).map(([k, m]) => `<button class="hm-chip-btn ${(state.btMetric || "exposure") === k ? "active" : ""}" onclick="setBtMetric('${k}')">${m.label}</button>`).join("")}
          </div>
        </div>
        ${chart}
        <div class="bt-legend">${legend}</div>
      </div>
      <div class="card">
        <div class="section-head"><h3>竞品对比</h3><span class="hint">按${def.label}</span></div>
        <div class="cp-stats">
          <div class="cp-stat"><span>我的排名</span><b>第 ${myRank} 名</b></div>
          <div class="cp-stat"><span>最新</span><b>${ownRow ? def.fmt(metricOf(ownRow)) : "—"}</b></div>
          <div class="cp-stat"><span>对比前5天</span>${deltaHtml}</div>
        </div>
        <div class="cp-bars">${bars || `<div class="empty">暂无竞品数据</div>`}</div>
      </div>
    </div>`;
}

/* ---------------- 品牌口碑 + 高频关键词（9.43，品牌趋势下方） ---------------- */
const SEN_COLORS = { "正面": "#22c55e", "负面": "#ef4444", "褒贬不一": "#f59e0b", "中性": "#94a3b8" };

function setKwFilter(f) {
  state.kwFilter = f;
  renderAnalyticsBody(state.cache.analytics);
}

function reputationSection(d) {
  const st = (d.reputation && d.reputation.sentiment_trend) || {};
  const dates = st.dates || [];
  const labels = dates.map((x) => x.slice(5));
  const senSeries = ["正面", "负面", "褒贬不一", "中性"]
    .map((k) => ({ name: k, color: SEN_COLORS[k], values: (st[k] || []).map((v) => Number(v) || 0), fmt: (v) => num(v, 0) }))
    .filter((s) => s.values.some((v) => v > 0));
  window.__repTrend = { labels, dates, series: senSeries };
  const trendChart = dates.length && senSeries.length
    ? `<div class="trend-wrap" id="repTrendWrap">
        ${lineChart(labels, senSeries, { area: false, min: 0, tick: (v) => num(v, 0), crosshair: true })}
        <div class="trend-tip" id="repTrendTip"></div>
      </div>`
    : `<div class="empty">暂无数据</div>`;
  const senItems = d.sentiment || [];
  const kwF = state.kwFilter || "全部";
  const chips = ["全部", "正面", "负面", "褒贬不一", "中性"].map((k) =>
    `<button class="hm-chip-btn ${kwF === k ? "active" : ""}" onclick="setKwFilter('${k}')">${k}</button>`).join("");
  const kwAll = (d.reputation && d.reputation.keywords) || [];
  const kwRows = kwAll
    .map((r) => ({ ...r, show: kwF === "全部" ? r.count : (r.sentiments[kwF] || 0) }))
    .filter((r) => r.show > 0)
    .sort((a, b) => b.show - a.show)
    .slice(0, 15)
    .map((r, i) => [`<b>${i + 1}</b>`, esc(r.keyword), r.show, r.answers]);
  return `
    <div class="mt">
      <div style="font-weight:600;font-size:15px;margin:0 0 8px 2px">品牌口碑 <span class="hint" style="font-weight:400;margin-left:8px">了解大模型如何评价您的品牌</span></div>
      <div class="grid g21">
        <div class="card"><div class="section-head"><h3>口碑分布</h3><span class="hint">样本情感构成</span></div>
          ${senItems.some((x) => x.count > 0) ? donut(senItems) : `<div class="empty">暂无数据</div>`}
        </div>
        <div class="card"><div class="section-head"><h3>舆论变化</h3><span class="hint">每日各情感样本数</span></div>
          ${trendChart}
        </div>
      </div>
    </div>
    <div class="card mt">
      <div class="section-head"><h3>高频关键词</h3><span class="hint">大模型回答中关键词的提及及次数</span></div>
      <div style="display:flex;gap:6px;margin-bottom:10px">${chips}</div>
      ${kwRows.length ? table(["排名", "关键词", "提及次数", "相关回答"], kwRows, { className: "mini-table" }) : `<div class="empty">暂无关键词数据</div>`}
    </div>`;
}

function renderAnalyticsBody(d) {
  const el = $("#analyticsBody");
  const labels = d.trend.map((x) => x.date.slice(5));
  const tab = state.analyticsTab || "core";
  if (tab === "core") {
    el.innerHTML = `
      ${hmCard(d)}
      <div class="grid g4 mt">
        <div class="card"><div class="kpi-label">可见率</div><div class="kpi-value">${pct(d.kpi.exposure)}</div><div class="kpi-foot">提及 ${d.kpi.mention_count} / 样本 ${d.kpi.sample_count}</div></div>
        <div class="card"><div class="kpi-label">平均排名</div><div class="kpi-value">${num(d.kpi.avg_rank)}</div><div class="kpi-foot">目标 TOP3</div></div>
        <div class="card"><div class="kpi-label">曝光效果分数</div><div class="kpi-value">${num(d.kpi.score)}</div><div class="kpi-foot">0–100</div></div>
        <div class="card"><div class="kpi-label">有效回答</div><div class="kpi-value">${d.kpi.sample_count}</div><div class="kpi-foot">去重后样本</div></div>
      </div>
      ${btSection(d, labels)}
      ${reputationSection(d)}
      <div class="grid g21 mt">
        <div class="card"><div class="section-head"><h3>AI 平台可见率趋势</h3><span class="hint">${esc(ovRangeText())} · 每日提及比例</span></div>
          <div class="trend-wrap" id="anExpTrendWrap">
            ${lineChart(labels, [{ name: ((state.brands || []).find((b) => b.id === BRAND_ID) || {}).brand_name || "品牌", color: "#2f6fed", values: d.trend.map((x) => x.exposure), fmt: (v) => Math.round(v) + "%" }], { area: true, min: 0, max: 100, crosshair: true, tick: (v) => Math.round(v) + "%" })}
            <div class="trend-tip" id="anExpTrendTip"></div>
          </div>
        </div>
        <div class="card"><div class="section-head"><h3>平台可见率排行</h3><span class="hint">当前周期</span></div>
          ${barList(d.platforms.map((p) => ({ label: p.name, value: p.exposure, display: pct(p.exposure) })))}
        </div>
      </div>
      <div class="grid g2 mt">
        <div class="card"><div class="section-head"><h3>排名分布</h3><span class="hint">提及样本</span></div>
          ${barList(d.rank_distribution.map((x) => ({ label: x.label, value: x.count, display: `${x.count}`, cls: x.label === "未提及" ? "amber" : "" })))}
        </div>
        <div class="card"><div class="section-head"><h3>信源结构</h3><span class="hint">引用域名 Top5</span></div>
          ${table(["域名", "引用"], d.domains.slice(0, 5).map((x) => [`<span class="mono">${esc(x.domain)}</span>`, x.count]), { className: "mini-table" })}
        </div>
      </div>`;
  hmRender();
  window.__anExpTrend = {
    labels,
    dates: (d.trend || []).map((x) => x.date),
    series: [{
      name: ((state.brands || []).find((b) => b.id === BRAND_ID) || {}).brand_name || "品牌",
      color: "#2f6fed",
      values: d.trend.map((x) => x.exposure),
      fmt: (v) => Math.round(v) + "%",
    }],
  };
  bindChartHover("anExpTrendWrap", window.__anExpTrend); // 可见率趋势悬停十字线 + 浮层
  bindChartHover("btTrendWrap", window.__btTrend); // 品牌趋势图悬停十字线 + 浮层
  bindChartHover("repTrendWrap", window.__repTrend); // 舆论变化图悬停
  } else if (tab === "cross") {
    const dates = (d.platform_trends?.[0]?.values || []).slice(-7).map((x) => x.date.slice(5));
    const rows = (d.platform_trends || []).map((p) => {
      const vals = p.values.slice(-7);
      return [`<b>${esc(p.name)}</b>`, ...vals.map((v) => {
        const val = Number(v.exposure || 0);
        const alpha = Math.max(0.08, Math.min(0.9, val / 100));
        return `<span style="display:inline-block;min-width:44px;text-align:center;padding:4px 7px;border-radius:6px;background:rgba(47,111,237,${alpha});color:${alpha > 0.55 ? "#fff" : "#1e3a8a"};font-weight:600">${pct(val, 0)}</span>`;
      })];
    });
    el.innerHTML = `
      <div class="card">
        <div class="section-head"><h3>AI 平台 × 时间</h3><span class="hint">单元格展示可见率，颜色越深越高</span></div>
        ${table(["AI 平台", ...dates], rows)}
      </div>
      <div class="grid g2 mt">
        <div class="card"><div class="section-head"><h3>排名分布</h3><span class="hint">提及样本</span></div>
          ${barList(d.rank_distribution.map((x) => ({ label: x.label, value: x.count, display: `${x.count}`, cls: x.label === "未提及" ? "amber" : "" })))}
        </div>
        <div class="card"><div class="section-head"><h3>情感构成</h3><span class="hint">正面 / 中性 / 负面</span></div>${donut(d.sentiment)}</div>
      </div>`;
  } else if (tab === "sources") {
    el.innerHTML = `
      <div class="grid g2">
        <div class="card"><div class="section-head"><h3>引用域名排行</h3><span class="hint">近 30 天</span></div>
          ${table(["#", "域名", "引用", "自有"], d.domains.map((x, i) => [i + 1, `<span class="mono">${esc(x.domain)}</span>`, x.count, x.is_own ? '<span class="tag green">自有</span>' : '<span class="tag">第三方</span>']))}
        </div>
        <div class="card"><div class="section-head"><h3>高引用文章</h3><a href="javascript:void(0)" onclick="arOpen()">查看全部</a></div>
          ${table(["文章", "引用", "来源"], d.articles.map((x) => [esc(x.title), x.count, x.own ? '<span class="tag green">自有</span>' : '<span class="tag">外链</span>']))}
        </div>
      </div>`;
  } else {
    el.innerHTML = `<div class="card"><div class="section-head"><h3>回答证据</h3><span class="hint">${anEvScopeText()}</span><a href="javascript:void(0)" onclick="anEvOpenAll()">查看全部</a></div><div id="evidenceList" class="empty">加载中…</div></div>`;
    state.anEvPage = 1;
    anEvLoad(false);
  }
}

/* 回答证据的当前筛选摘要（与顶部筛选一致，9.43） */
function anEvScopeText() {
  const f = state.anFilter || {};
  const parts = [];
  if (f.promptId) parts.push("指定提问");
  if ((f.groups || []).length) parts.push(`${f.groups.length} 个提问分组`);
  if ((f.platforms || []).length) parts.push(`${f.platforms.length} 个平台`);
  if (state.anRange && state.anRange.start) parts.push(`${state.anRange.start} ~ ${state.anRange.end}`);
  return parts.length ? parts.join(" · ") : "全部记录";
}

/* 回答证据的筛选参数（分组/多平台/时间范围/promptId，9.43） */
function anEvQuery() {
  const f = state.anFilter || {};
  let q = "";
  if ((f.platforms || []).length) q += `&platforms=${encodeURIComponent(f.platforms.join(","))}`;
  if ((f.groups || []).length) q += `&groups=${encodeURIComponent(f.groups.join(","))}`;
  if (f.promptId) q += `&prompt_id=${encodeURIComponent(f.promptId)}`;
  if (state.anRange && state.anRange.start) {
    q += `&start=${encodeURIComponent(state.anRange.start)}&end=${encodeURIComponent(state.anRange.end || state.anRange.start)}`;
  }
  return q;
}

/* 「查看全部」带着当前筛选跳大模型回答记录页（平台/提问可直接映射，分组不支持则退化为提示） */
function anEvOpenAll() {
  const f = state.anFilter || {};
  state.recordFilter.promptId = f.promptId || null;
  state.recordFilter.platform = (f.platforms || []).length === 1 ? f.platforms[0] : "all";
  if ((f.groups || []).length > 1 || (f.promptId === null && !(f.platforms || []).length && !(f.groups || []).length)) {
    // 多分组/无筛选：直接跳即可，记录页按品牌全量展示
  } else if ((f.groups || []).length === 1 && !f.promptId) {
    toast("记录页暂不支持分组筛选，已按品牌展示全部记录");
  }
  navigate("records");
}

/* 回答证据预览：首屏 4 条，「加载更多」每次追加 4 条 */
function evCard(x) {
  return `<div class="record-card" onclick="openRecord('${x.id}')"><div class="record-top"><div class="record-query">${esc(x.query_str)}</div><span class="tag blue">${platformName(x.platform_code)}</span></div><div class="record-answer">${esc(x.answer_text).slice(0, 180)}…</div><div class="record-bottom"><span>${x.rank ? `TOP ${x.rank}` : "未提及"}</span><span>${(x.citations || []).length} 个引用</span><span>${shortDate(x.collected_at)}</span></div></div>`;
}
async function anEvLoad(append) {
  const r = await api(`/api/records?brand_id=${BRAND_ID}&page=${state.anEvPage}&page_size=4${anEvQuery()}`);
  const box = $("#evidenceList");
  if (!box) return;
  const html = (r.list || []).map(evCard).join("");
  box.className = "record-list";
  if (append) box.insertAdjacentHTML("beforeend", html);
  else box.innerHTML = html || `<div class="empty">暂无回答记录</div>`;
  let more = document.getElementById("evMoreWrap");
  if (!more) {
    more = document.createElement("div");
    more.id = "evMoreWrap";
    more.style.cssText = "text-align:center;padding:10px 0 2px";
    box.after(more);
  }
  const loaded = state.anEvPage * 4;
  if ((r.list || []).length && loaded < r.total) {
    more.innerHTML = `<button class="btn" onclick="anEvMore()">加载更多（已加载 ${loaded} / 共 ${r.total} 条）</button>`;
  } else {
    more.innerHTML = r.total > 4 ? `<span class="faint" style="font-size:11px">已加载全部 ${r.total} 条</span>` : "";
  }
}
async function anEvMore() {
  state.anEvPage += 1;
  try { await anEvLoad(true); } catch { state.anEvPage -= 1; }
}

/* ---------------- 曝光效果分数趋势 · 热力图（洞察分析，9.36/9.40 三指标） ---------------- */
const HM_COLORS = ["#eef1fb", "#dce3f8", "#b9c4f1", "#8391e9", "#4f5bd5"];
const HM_AVATARS = { doubao: "#10b981", yuanbao: "#e0508c", deepseek: "#3b82f6", kimi: "#111827", qwen: "#7c5cf0", wenxin: "#f59e0b", baidu_ai: "#2932e1", chatgpt: "#10a37f", claude: "#d97757", gemini: "#4285f4", perplexity: "#20808d" };

/* 大模型平台 logo（白色剪影 + 品牌色底）：DeepSeek/Kimi 为官方 path，豆包/元宝为近似手绘 */
const PL_LOGOS = {
  deepseek: {
    bg: "#4D6BFE",
    d: "M23.748 4.651c-.254-.124-.364.113-.512.233-.051.04-.094.09-.137.137-.372.397-.806.657-1.373.626-.829-.046-1.537.214-2.163.848-.133-.782-.575-1.248-1.247-1.548-.352-.155-.708-.311-.955-.65-.172-.24-.219-.509-.305-.774-.055-.16-.11-.323-.293-.35-.2-.031-.278.136-.356.276-.313.572-.434 1.202-.422 1.84.027 1.436.633 2.58 1.838 3.393.137.094.172.187.129.323-.082.28-.18.553-.266.833-.055.179-.137.218-.328.14a5.5 5.5 0 0 1-1.737-1.179c-.857-.828-1.631-1.743-2.597-2.46a12 12 0 0 0-.689-.47c-.985-.957.13-1.743.387-1.836.27-.098.094-.433-.778-.428-.872.003-1.67.295-2.687.685a3 3 0 0 1-.465.136 9.6 9.6 0 0 0-2.883-.101c-1.885.21-3.39 1.1-4.497 2.622C.082 8.776-.231 10.854.152 13.02c.403 2.284 1.568 4.175 3.36 5.653 1.857 1.533 3.997 2.284 6.438 2.14 1.482-.085 3.132-.284 4.994-1.86.47.234.962.328 1.78.398.629.058 1.235-.031 1.705-.129.735-.155.684-.836.418-.961-2.155-1.004-1.682-.595-2.112-.926 1.095-1.295 2.768-3.598 3.284-6.733.05-.346.115-.834.108-1.114-.004-.171.035-.238.23-.257a4.2 4.2 0 0 0 1.545-.475c1.397-.763 1.96-2.016 2.093-3.517.02-.23-.004-.467-.247-.588M11.58 18.168c-2.088-1.642-3.101-2.183-3.52-2.16-.39.024-.32.472-.234.763.09.288.207.487.371.74.114.167.192.416-.113.603-.673.416-1.842-.14-1.897-.168-1.361-.801-2.5-1.86-3.301-3.306-.775-1.393-1.225-2.888-1.299-4.482-.02-.385.094-.522.477-.592a4.7 4.7 0 0 1 1.53-.038c2.131.311 3.946 1.264 5.467 2.774.868.86 1.525 1.887 2.202 2.89.72 1.066 1.494 2.082 2.48 2.915.348.291.626.513.892.677-.802.09-2.14.109-3.055-.615zm1.001-6.44a.306.306 0 0 1 .415-.287.3.3 0 0 1 .113.074.3.3 0 0 1 .086.214c0 .17-.136.307-.308.307a.303.303 0 0 1-.306-.307m3.11 1.596c-.2.081-.4.151-.591.16a1.25 1.25 0 0 1-.798-.254c-.274-.23-.47-.358-.551-.758a1.7 1.7 0 0 1 .015-.588c.07-.327-.007-.537-.238-.727-.188-.156-.426-.199-.689-.199a.6.6 0 0 1-.254-.078.253.253 0 0 1-.114-.358 1 1 0 0 1 .192-.21c.356-.202.767-.136 1.146.016.352.144.618.408 1.001.782.392.451.462.576.685.915.176.264.336.536.446.848.066.194-.02.353-.25.45",
  },
  kimi: {
    bg: "#111827",
    d: "M21.765.351C22.998.351 24 1.353 24 2.586S22.998 4.82 21.765 4.82h-1.974c-.15 0-.26-.12-.26-.26V2.586A2.237 2.237 0 0 1 21.765.35M9.41 13.388l8.447-8.377c.16-.16.07-.471-.14-.471h-4.55s-.1.02-.14.06l-9.099 9.029c-.14.14-.35.02-.35-.21V4.81c0-.15-.1-.27-.221-.27H.22c-.12 0-.22.12-.22.27v18.57c0 .15.1.27.22.27h3.137c.12 0 .22-.12.22-.27v-3.79c0-.08.03-.16.08-.21l2.826-2.796c.07-.07.16-.08.241-.03l7.546 5.551a8.9 8.9 0 0 0 4.018 1.493c.12.01.23-.11.23-.27V19.76c0-.14-.08-.25-.19-.26a5.8 5.8 0 0 1-2.355-.942l-6.533-4.73c-.14-.09-.15-.32-.03-.441",
  },
  doubao: {
    bg: "#FF7A3C",
    d: "M12 3.6a8.4 8.4 0 1 0 0 16.8 8.4 8.4 0 0 0 0-16.8m0 2.1a2.6 2.6 0 1 1 0 5.2 2.6 2.6 0 0 1 0-5.2M7.2 14.9c1 1.5 2.7 2.4 4.8 2.4s3.8-.9 4.8-2.4",
  },
  yuanbao: {
    bg: "#00C26E",
    d: "M6.6 9.2C7.6 6.3 9.6 4.6 12 4.6s4.4 1.7 5.4 4.6c1.6.5 2.9 1.4 3.4 2.8.3.9-.2 1.8-1.1 2.1-1.4.4-2.7.2-3.9-.4a8.5 8.5 0 0 1-7.6 0c-1.2.6-2.5.8-3.9.4-.9-.3-1.4-1.2-1.1-2.1.5-1.4 1.8-2.3 3.4-2.8m1.5 6.1c1.2.5 2.5.8 3.9.8s2.7-.3 3.9-.8c.7.9 1.7 1.5 3 1.8-.6 1.6-2.2 2.5-4 2.1-.9-.2-1.9-.2-2.9-.2s-2 0-2.9.2c-1.8.4-3.4-.5-4-2.1 1.3-.3 2.3-.9 3-1.8",
  },
};

function plIcon(code) {
  const L = PL_LOGOS[code];
  if (L) return `<span class="pl-ic" style="background:${L.bg}"><svg viewBox="0 0 24 24" width="12" height="12" aria-hidden="true"><path d="${L.d}" fill="#fff"/></svg></span>`;
  return `<span class="pl-ic" style="background:${HM_AVATARS[code] || dwColor(code)}">${esc(platformName(code).slice(0, 1))}</span>`;
}
// 三个指标：score 曝光效果分数 / exposure 品牌提及率 / rank 平均排名（1 最佳，反序）
const HM_METRICS = {
  score: {
    key: "score", chip: "曝光效果分数", title: "曝光效果分数趋势",
    hint: "综合曝光效果分数，范围 0–100 分，分数越高表示曝光效果越好",
    rankTitle: "大模型曝光效果分数排行",
    val: (c) => (c ? Number(c.score || 0) : null), unit: "分",
    fmt: (v) => String(Math.round(Number(v))), fmtDelta: (d) => String(Math.round(Number(d))),
    rankFmt: (v) => Number(v).toFixed(2),
    yTicks: [0, 25, 50, 75, 100], yFmt: (v) => (v === 0 || v === 100 ? v + "分" : String(v)),
    invert: false, legend: ["较低", "优秀"],
  },
  exposure: {
    key: "exposure", chip: "品牌提及率", title: "品牌提及率趋势",
    hint: "目标品牌在模型回答中的提及比例，范围 0–100%，越高表示被提及越频繁",
    rankTitle: "大模型品牌提及率排行",
    val: (c) => (c ? Number(c.exposure || 0) : null), unit: "%",
    fmt: (v) => String(Math.round(Number(v))), fmtDelta: (d) => String(Math.round(Number(d))),
    rankFmt: (v) => Number(v).toFixed(2) + "%",
    yTicks: [0, 25, 50, 75, 100], yFmt: (v) => (v === 0 || v === 100 ? v + "%" : String(v)),
    invert: false, legend: ["较低", "优秀"],
  },
  rank: {
    key: "rank", chip: "平均排名", title: "平均排名趋势",
    hint: "目标品牌在模型回答中的平均排名，1 为最佳，图表已反序显示",
    rankTitle: "大模型平均排名排行",
    // 当天全部未提及时 avg_rank=0，排名视图视为「无数据」而非第 1 名
    val: (c) => (c && Number(c.avg_rank) > 0 ? Number(c.avg_rank) : null), unit: "",
    fmt: (v) => (Number(v) > 0 ? Number(v).toFixed(2) : "-"), fmtDelta: (d) => Number(d).toFixed(2),
    rankFmt: (v) => Number(v).toFixed(2),
    invert: true, legend: ["第1名", "靠后"], // Y 轴 1 在顶部
  },
};

function hmMt() {
  return HM_METRICS[state.hm.metric] || HM_METRICS.score;
}

// 「均值 / 增减」徽标的悬浮公式解释（随指标切换）
const AVG_TIPS = {
  score: "均值 = 当天各平台曝光效果分数的平均值（无数据平台剔除）。平台分数 = 0.6×提及率 + 0.4×排名分，范围 0–100 分。此处显示所选区间最后一个采集日的均值。",
  exposure: "均值 = 当天各平台品牌提及率的平均值（无数据平台剔除）。平台提及率 = 提及目标品牌的回答数 ÷ 该平台回答总数 × 100%。此处显示所选区间最后一个采集日的均值。",
  rank: "均值 = 当天各平台平均排名的平均值（无数据平台剔除，当天全部未提及视为无数据）。排名数值越小越好，1 为最佳。此处显示所选区间最后一个采集日的均值。",
};
const DELTA_TIPS = {
  normal: "变化量 = 区间最后一个采集日均值 − 第一个采集日均值。正值（增）表示区间内整体上升，负值（减）表示整体下降。",
  rank: "变化量 = 区间最后一天均值 − 第一天均值。「降幅」表示排名数值变小，即排名提升（更靠前）；「增幅」表示排名数值变大，即排名下滑。",
};

// 当日均值：avg[i] 是当天的原始 cell 数组，按当前指标现算均值（无效值剔除，不当 0 算）
function hmAvgVal(cs, mt) {
  mt = mt || hmMt();
  if (!cs || !cs.length) return null;
  const vs = cs.map((c) => mt.val(c)).filter((v) => v != null);
  return vs.length ? vs.reduce((s, x) => s + x, 0) / vs.length : null;
}

// 每日序列（按指标）：空白天为 null；avg 数组走当日均值
function hmSeriesVal(cellsOrAvg, mt) {
  mt = mt || hmMt();
  return cellsOrAvg.map((c) => (Array.isArray(c) ? hmAvgVal(c, mt) : c ? mt.val(c) : null));
}

function hmData(d) {
  const dates = d.trend_dates || [];
  const rows = (d.platform_trends || []).map((p) => {
    const by = {};
    (p.values || []).forEach((v) => { by[v.date] = v; });
    const cells = dates.map((dt) => by[dt] || null);
    return { code: p.platform, name: p.name, cells };
  });
  // 平均值行：每天保留有数据平台的原始 cells，指标值按当前指标现算（支持三指标切换不重算结构）
  const avg = dates.map((_, i) => rows.map((r) => r.cells[i]).filter(Boolean));
  return { dates, rows, avg };
}

function hmColor(v) {
  return HM_COLORS[Math.max(0, Math.min(4, Math.floor(Number(v || 0) / 20)))];
}

function hmCard(d) {
  return `<div class="card" id="hmCard"></div>`;
}

function hmHead() {
  const hm = state.hmCache;
  const mt = hmMt();
  // 均值徽标（设计图同款）+ 增/降幅：平均值最后一天 vs 第一天
  let avgTag = "", deltaTag = "";
  if (hm) {
    const av = hm.avg.map((cs) => hmAvgVal(cs, mt)).filter((x) => x != null);
    if (av.length) {
      avgTag = `<span class="tag blue th-tip th-tip-wide" style="margin-left:8px" data-tip="${AVG_TIPS[state.hm.metric] || ""}">均值 ${mt.fmt(av[av.length - 1])}${mt.unit}</span>`;
      if (av.length > 1) {
        const dd = av[av.length - 1] - av[0];
        deltaTag = mt.invert
          ? `<span class="tag th-tip th-tip-wide" style="margin-left:6px" data-tip="${DELTA_TIPS.rank}">${dd <= 0 ? "降" : "增"}幅 ${Math.abs(dd).toFixed(2)}</span>`
          : `<span class="tag th-tip th-tip-wide" style="margin-left:6px" data-tip="${DELTA_TIPS.normal}">${dd >= 0 ? "增" : "减"} ${mt.fmtDelta(Math.abs(dd))}${mt.unit}</span>`;
      }
    }
  }
  const ICONS = {
    score: `<svg width="12" height="12" viewBox="0 0 16 16" fill="currentColor"><path d="M8 1.5 9.6 6l4.6.2-3.6 2.9 1.2 4.5L8 11l-3.8 2.6 1.2-4.5L1.8 6.2 6.4 6 8 1.5z"/></svg>`,
    exposure: `<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><circle cx="8" cy="8" r="2.1" stroke="currentColor" stroke-width="1.4"/><path d="M10.1 8v1a1.9 1.9 0 0 0 3.8 0V8A5.9 5.9 0 1 0 11.5 12.9" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>`,
    rank: `<svg width="12" height="12" viewBox="0 0 16 16" fill="none"><path d="M5 2.5h6v3.2a3 3 0 0 1-6 0V2.5z" stroke="currentColor" stroke-width="1.3"/><path d="M5 3.5H3.1a2.4 2.4 0 0 0 2.5 2.7M11 3.5h1.9a2.4 2.4 0 0 1-2.5 2.7" stroke="currentColor" stroke-width="1.2"/><path d="M8 8.8v2M5.7 13.5h4.6M6.7 10.8h2.6" stroke="currentColor" stroke-width="1.3" stroke-linecap="round"/></svg>`,
  };
  const chip = (key) => `<button class="hm-chip-btn ${state.hm.metric === key ? "active" : ""}" onclick="hmMetric('${key}')">${ICONS[key]}${HM_METRICS[key].chip}</button>`;
  return `<div class="section-head">
    <div><h3 style="display:inline">${mt.title}</h3>${avgTag}${deltaTag}<div class="hint" style="margin-top:2px">${mt.hint}</div></div>
    <div class="hm-tools">
      <button class="hm-tool ${state.hm.view === "line" ? "active" : ""}" title="折线视图" onclick="hmView('line')"><svg width="14" height="14" viewBox="0 0 16 16" fill="none"><path d="M2 12.5 6 8l3 2.5L14 4" stroke="currentColor" stroke-width="1.6" stroke-linecap="round" stroke-linejoin="round"/></svg></button>
      <button class="hm-tool ${state.hm.view === "grid" ? "active" : ""}" title="热力图视图" onclick="hmView('grid')"><svg width="14" height="14" viewBox="0 0 16 16" fill="none"><rect x="2" y="2" width="5" height="5" rx="1" stroke="currentColor" stroke-width="1.4"/><rect x="9" y="2" width="5" height="5" rx="1" stroke="currentColor" stroke-width="1.4"/><rect x="2" y="9" width="5" height="5" rx="1" stroke="currentColor" stroke-width="1.4"/><rect x="9" y="9" width="5" height="5" rx="1" stroke="currentColor" stroke-width="1.4"/></svg></button>
      ${chip("score")}${chip("exposure")}${chip("rank")}
    </div>
  </div>`;
}

function hmLegend() {
  return `<div class="hm-legend">较低 ${HM_COLORS.map((c) => `<i style="background:${c}"></i>`).join("")} 优秀</div>`;
}

function hmView(v) {
  state.hm.view = v;
  hmRender();
}

function hmMetric(key) {
  state.hm.metric = key;
  hmRender();
}

function hmRender() {
  const wrap = document.getElementById("hmCard");
  if (!wrap) return;
  const d = state.cache.analytics;
  if (!d) return;
  const hm = hmData(d);
  state.hmCache = hm;
  if (!hm.rows.length) {
    wrap.innerHTML = hmHead() + `<div class="empty">暂无平台采集数据</div>`;
    return;
  }
  const mt = hmMt();
  // 颜色按「优劣」映射：rank 低=好 → 反向映射到 0-100（1名=100，5名=20，≥6名=0）
  const quality = (v) => (mt.invert ? Math.max(0, Math.min(100, 100 - (Number(v) - 1) * 20)) : Number(v));
  const cols = `grid-template-columns:170px repeat(${hm.dates.length},minmax(46px,1fr))`;
  if (state.hm.view === "line") {
    wrap.innerHTML = hmHead() + hmLineView(hm);
    return;
  }
  const cell = (c, ri, ci) => {
    const v = c ? mt.val(c) : null;
    if (v == null) return `<div class="hm-cell hm-empty" onmouseenter="hmTipHide()"></div>`;
    return `<div class="hm-cell" style="background:${hmColor(quality(v))};color:${quality(v) >= 60 ? "#fff" : "#3d4265"}" onmouseenter="hmTip(event,'${ri}','${ci}')" onmouseleave="hmTipHide()" onclick="hmOpenDay('${ri === "avg" ? "all" : hm.rows[ri].code}','${c.date}')">${mt.fmt(v)}</div>`;
  };
  const head = `<div class="hm-grid hm-headrow" style="${cols}"><div class="hm-corner">${mt.key === "rank" ? "模型" : "模型"}</div>${hm.dates.map((dt) => `<div class="hm-date">${dt.slice(5)}</div>`).join("")}</div>`;
  const rowHtml = hm.rows.map((r, ri) => {
    const cur = [...r.cells].reverse().find(Boolean);
    const color = HM_AVATARS[r.code] || dwColor(r.name);
    return `<div class="hm-grid" style="${cols}">
    <div class="hm-rowhead"><span class="hm-avatar" style="background:${color}">${esc(r.name.slice(0, 1))}</span><span class="hm-name">${esc(r.name)}</span><b class="hm-score" style="color:${color}">${(() => { const v = cur ? mt.val(cur) : null; return v == null ? "-" : mt.fmt(v) + mt.unit; })()}</b></div>
    ${r.cells.map((c, ci) => cell(c, ri, ci)).join("")}
  </div>`;
  }).join("");
  const avLast = hmAvgVal(hm.avg[hm.avg.length - 1], mt);
  const avgRow = `<div class="hm-grid hm-avgrow" style="${cols}">
    <div class="hm-rowhead"><span class="hm-name" style="color:#7c5cf0;font-weight:600">平均值</span><b class="hm-score" style="color:#7c5cf0">${avLast == null ? "-" : mt.fmt(avLast) + mt.unit}</b></div>
    ${hm.avg.map((cs, ci) => cell(cs.length ? { score: hmAvgVal(cs, mt), exposure: hmAvgVal(cs, mt), avg_rank: hmAvgVal(cs, mt), date: cs[0].date } : null, "avg", ci)).join("")}
  </div>`;
  const legendTxt = mt.legend || ["较低", "优秀"];
  wrap.innerHTML = hmHead() + `<div class="hm-scroll">${head}${rowHtml}${avgRow}</div><div class="hm-legend">${esc(legendTxt[0])} ${HM_COLORS.map((c) => `<i style="background:${c}"></i>`).join("")} ${esc(legendTxt[1])}</div>`;
}

function hmLineView(hm) {
  const mt = hmMt();
  const w = 760, h = 240;
  const pad = { l: 52, r: 18, t: 16, b: 30 };
  const n = hm.dates.length;
  // 值域：score/exposure 固定 0-100；rank 反序（1 在顶），上界取数据最大值向上取整且 ≥5
  const allVals = [];
  hm.rows.forEach((r) => r.cells.forEach((c) => { const v = mt.val(c); if (v != null) allVals.push(v); }));
  hm.avg.forEach((cs) => { const v = hmAvgVal(cs, mt); if (v != null) allVals.push(v); });
  const maxR = mt.invert ? Math.max(5, Math.ceil(Math.max(0, ...allVals))) : 100;
  const x = (i) => (n === 1 ? pad.l : pad.l + (i / (n - 1)) * (w - pad.l - pad.r));
  const y = mt.invert
    ? (v) => pad.t + (Math.max(1, Math.min(maxR, Number(v))) - 1) / Math.max(1, maxR - 1) * (h - pad.t - pad.b)
    : (v) => h - pad.b - (Math.max(0, Math.min(100, Number(v))) / 100) * (h - pad.t - pad.b);
  // 网格 + Y 轴刻度
  const ticks = mt.invert ? Array.from({ length: maxR }, (_, k) => k + 1) : mt.yTicks;
  const grid = ticks.map((v) => {
    const gy = y(v).toFixed(1);
    return `<line x1="${pad.l}" y1="${gy}" x2="${w - pad.r}" y2="${gy}" stroke="#eef0f5" stroke-width="1"></line>
      <text x="${pad.l - 8}" y="${Number(gy) + 4}" text-anchor="end" font-size="10.5" fill="#98a2b3">${mt.invert ? "第" + v + "名" : mt.yFmt(v)}</text>`;
  }).join("");
  // X 轴日期：每隔 ~3 天 + 末尾
  const step = Math.max(1, Math.ceil(n / 6));
  const xLabels = hm.dates.map((dt, i) => ((i % step === 0 || i === n - 1)
    ? `<text x="${x(i).toFixed(1)}" y="${h - 9}" text-anchor="middle" font-size="10.5" fill="#98a2b3">${esc(dt.slice(5))}</text>` : "")).join("");
  // 平滑曲线：只画真实数据点（空白天断线），每个真实点画圆点
  const smoothRun = (vals, from) => {
    const pts = vals.map((v, k) => [x(from + k), y(v)]);
    if (pts.length < 3) return `M ${pts.map((p) => p[0].toFixed(1) + "," + p[1].toFixed(1)).join(" L ")}`;
    let dPath = `M ${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
    for (let i = 0; i < pts.length - 1; i++) {
      const p0 = pts[Math.max(i - 1, 0)], p1 = pts[i], p2 = pts[i + 1], p3 = pts[Math.min(i + 2, pts.length - 1)];
      dPath += ` C ${(p1[0] + (p2[0] - p0[0]) / 6).toFixed(1)},${(p1[1] + (p2[1] - p0[1]) / 6).toFixed(1)} ${(p2[0] - (p3[0] - p1[0]) / 6).toFixed(1)},${(p2[1] - (p3[1] - p1[1]) / 6).toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
    }
    return dPath;
  };
  const seriesPath = (cells) => {
    // 把 cells 切成连续有效值的段，逐段画线（rank 无效日=断线）
    let out = "", run = [], start = 0;
    const flush = () => { if (run.length > 1) out += `<path d="${smoothRun(run, start)}" fill="none"></path>`; };
    cells.forEach((c, i) => {
      const v = c ? mt.val(c) : null;
      if (v != null) { if (!run.length) start = i; run.push(v); }
      else { flush(); run = []; }
    });
    flush();
    return out;
  };
  const dots = (cells, color) => cells.map((c, i) => {
    const v = c ? mt.val(c) : null;
    return v == null ? "" : `<circle cx="${x(i).toFixed(1)}" cy="${y(v).toFixed(1)}" r="3.2" fill="${color}" stroke="#fff" stroke-width="1.4"></circle>`;
  }).join("");
  const seriesSvg = hm.rows.map((r) => {
    const color = HM_AVATARS[r.code] || dwColor(r.name);
    return `<g stroke="${color}" stroke-width="2" stroke-linecap="round" stroke-linejoin="round">${seriesPath(r.cells)}</g>
      ${dots(r.cells, color)}`;
  }).join("");
  // 平均值：按指标现算每日均值
  const avgVals = hm.avg.map((cs) => hmAvgVal(cs, mt));
  const avgPath = seriesPath(avgVals.map((v) => (v == null ? null : { score: v, exposure: v, avg_rank: v })));
  const avgSvg = `<g stroke="#94a3b8" stroke-width="1.8" stroke-dasharray="6 5" stroke-linecap="round">${avgPath}</g>`;
  // 图例（顶部）：彩点 + 名称 + 平均值
  const legend = `<div class="hm-lgd">${hm.rows.map((r) => {
    const color = HM_AVATARS[r.code] || dwColor(r.name);
    return `<span class="hm-lgd-item"><i style="background:${color}"></i>${esc(r.name)}</span>`;
  }).join("")}<span class="hm-lgd-item"><i class="dash"></i>平均值</span></div>`;
  // 右侧排行榜：rank 升序（1 最佳），其余降序；值取最后一个有效数据日
  const curOf = (r) => { for (let j = r.cells.length - 1; j >= 0; j--) { const v = mt.val(r.cells[j]); if (v != null) return v; } return null; };
  const ranked = hm.rows.filter((r) => curOf(r) != null)
    .sort((a, b) => (mt.invert ? curOf(a) - curOf(b) : curOf(b) - curOf(a)));
  const rank = `<div class="hm-rank">
    <div class="hm-rank-head"><b>${mt.rankTitle}</b><span>共 ${ranked.length} 个模型</span></div>
    ${ranked.map((r, i) => {
      const color = HM_AVATARS[r.code] || dwColor(r.name);
      return `<div class="hm-rank-row"><span class="hm-rank-no ${i < 3 ? "top" + (i + 1) : ""}">${i + 1}</span>
        <span class="hm-avatar" style="width:24px;height:24px;font-size:11px;background:${color}">${esc(r.name.slice(0, 1))}</span>
        <span class="hm-rank-name">${esc(r.name)}</span>
        <b class="hm-rank-score">${mt.rankFmt(curOf(r))}</b></div>`;
    }).join("")}</div>`;
  return `<div class="hm-lgd-wrap">${legend}</div>
    <div class="hm-line-flex">
      <div class="hm-line-chart"><svg id="hmLnSvg" viewBox="0 0 ${w} ${h}" preserveAspectRatio="xMidYMid meet" style="width:100%;height:auto;display:block">${grid}${xLabels}${seriesSvg}${avgSvg}
        <line id="hmLnCross" y1="${pad.t}" y2="${h - pad.b}" stroke="#c9cddb" stroke-width="1" stroke-dasharray="3 3" style="display:none"></line>
        <rect x="${pad.l}" y="${pad.t}" width="${w - pad.l - pad.r}" height="${h - pad.t - pad.b}" fill="transparent" onmousemove="hmLnHover(event)" onmouseleave="hmLnLeave()"></rect>
      </svg></div>
      ${rank}
    </div>`;
}

/* 折线视图悬浮：竖向参考线 + 当日各模型分数提示框（设计图同款，9.39/9.40 三指标） */
const HM_LN = { w: 760, pad: { l: 52, r: 18, t: 16, b: 30 } };

function hmLnX(i, n) {
  return HM_LN.pad.l + (n <= 1 ? 0 : (i / (n - 1)) * (HM_LN.w - HM_LN.pad.l - HM_LN.pad.r));
}

function hmLnHover(ev) {
  const hm = state.hmCache;
  const svg = document.getElementById("hmLnSvg");
  if (!hm || !svg || !hm.dates.length) return;
  const mt = hmMt();
  const n = hm.dates.length;
  const rect = svg.getBoundingClientRect();
  const mx = ((ev.clientX - rect.left) / rect.width) * HM_LN.w;
  let i = Math.round(((mx - HM_LN.pad.l) / (HM_LN.w - HM_LN.pad.l - HM_LN.pad.r)) * (n - 1));
  i = Math.max(0, Math.min(n - 1, i));
  const cross = document.getElementById("hmLnCross");
  const cx = hmLnX(i, n);
  if (cross) { cross.setAttribute("x1", cx); cross.setAttribute("x2", cx); cross.style.display = "block"; }
  const box = hmTipBox();
  const valTxt = (v) => (v == null ? "—" : mt.fmt(v) + mt.unit);
  const rowLine = (r) => {
    const c = r.cells[i];
    const color = HM_AVATARS[r.code] || dwColor(r.name);
    return `<div class="hm-ln-row"><i class="hm-ln-dot" style="background:${color}"></i>
      <span class="hm-avatar" style="width:20px;height:20px;font-size:10px;background:${color}">${esc(r.name.slice(0, 1))}</span>
      <span class="hm-ln-name">${esc(r.name)}</span><b class="hm-ln-val">${valTxt(c ? mt.val(c) : null)}</b></div>`;
  };
  box.innerHTML = `
    <div class="hm-ln-title">${esc(hm.dates[i] || "")}</div>
    ${hm.rows.map(rowLine).join("")}
    <div class="hm-ln-row"><i class="hm-ln-dot dash"></i>
      <span class="hm-avatar" style="width:20px;height:20px;font-size:10px;background:#94a3b8">均</span>
      <span class="hm-ln-name">平均值</span><b class="hm-ln-val">${valTxt(hmAvgVal(hm.avg[i], mt))}</b></div>
    <div class="hm-ln-foot">单位：${mt.unit ? esc(mt.unit) + "。" : "名次。"}${mt.invert ? "排名越小越好。" : "数值按当前选中模型的当日有效数据计算。"}</div>`;
  box.style.display = "block";
  const screenX = rect.left + (cx / HM_LN.w) * rect.width;
  let left = screenX + 16;
  if (left + box.offsetWidth > window.innerWidth - 8) left = screenX - box.offsetWidth - 16;
  let top = ev.clientY - box.offsetHeight / 2;
  top = Math.max(8, Math.min(top, window.innerHeight - box.offsetHeight - 8));
  box.style.left = left + "px";
  box.style.top = top + "px";
}

function hmLnLeave() {
  const cross = document.getElementById("hmLnCross");
  if (cross) cross.style.display = "none";
  hmTipHide();
}

function hmTipBox() {
  let b = document.getElementById("hmTip");
  if (!b) { b = document.createElement("div"); b.id = "hmTip"; b.className = "hm-tip"; document.body.appendChild(b); }
  return b;
}

function hmSpark(values) {
  // 设计图同款：平滑曲线 + 淡紫面积 + 末端（悬停日）圆点
  if (!values || values.length < 2) return `<div class="hm-spark-empty">暂无足够趋势数据</div>`;
  const w = 200, h = 54, pad = 7;
  const min = Math.min(...values), max = Math.max(...values);
  const span = (max - min) || 1;
  const x = (i) => pad + (i / (values.length - 1)) * (w - pad * 2);
  const y = (v) => h - pad - ((v - min) / span) * (h - pad * 2);
  const pts = values.map((v, i) => [x(i), y(v)]);
  let dPath = `M ${pts[0][0].toFixed(1)},${pts[0][1].toFixed(1)}`;
  for (let i = 0; i < pts.length - 1; i++) {
    const p0 = pts[Math.max(i - 1, 0)], p1 = pts[i], p2 = pts[i + 1], p3 = pts[Math.min(i + 2, pts.length - 1)];
    dPath += ` C ${(p1[0] + (p2[0] - p0[0]) / 6).toFixed(1)},${(p1[1] + (p2[1] - p0[1]) / 6).toFixed(1)} ${(p2[0] - (p3[0] - p1[0]) / 6).toFixed(1)},${(p2[1] - (p3[1] - p1[1]) / 6).toFixed(1)} ${p2[0].toFixed(1)},${p2[1].toFixed(1)}`;
  }
  const last = pts[pts.length - 1];
  return `<svg class="hm-spark" viewBox="0 0 ${w} ${h}" preserveAspectRatio="none">
    <path d="${dPath} L ${last[0].toFixed(1)},${h - 1} L ${pts[0][0].toFixed(1)},${h - 1} Z" fill="rgba(79,91,213,0.09)"></path>
    <path d="${dPath}" fill="none" stroke="#4f5bd5" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" vector-effect="non-scaling-stroke"></path>
    <circle cx="${last[0].toFixed(1)}" cy="${last[1].toFixed(1)}" r="3" fill="#4f5bd5" stroke="#fff" stroke-width="1.4"></circle>
  </svg>`;
}

const HM_WEEKDAYS = ["周日", "周一", "周二", "周三", "周四", "周五", "周六"];

function hmTip(ev, ri, ci) {
  const hm = state.hmCache;
  if (!hm) return;
  const mt = hmMt();
  const isAvg = ri === "avg";
  const row = isAvg ? null : hm.rows[Number(ri)];
  const box = hmTipBox();
  // 当日值：普通行取 cell；平均值行取当日 cells 现算
  const cur = isAvg ? hmAvgVal(hm.avg[Number(ci)], mt) : (row && row.cells[Number(ci)] ? mt.val(row.cells[Number(ci)]) : null);
  if (cur == null) { box.style.display = "none"; return; }
  const prevVal = (j) => {
    if (j < 0) return null;
    if (isAvg) return hmAvgVal(hm.avg[j], mt);
    for (let k = j; k >= 0; k--) { const c = row.cells[k]; if (c) { const v = mt.val(c); if (v != null) return v; } }
    return null;
  };
  const prev = prevVal(Number(ci) - 1);
  const delta = prev != null ? cur - prev : null;
  // 近 10 天趋势（按指标）
  const series = [];
  for (let j = Math.max(0, Number(ci) - 9); j <= Number(ci); j++) {
    const v = isAvg ? hmAvgVal(hm.avg[j], mt) : (row && row.cells[j] ? mt.val(row.cells[j]) : null);
    if (v != null) series.push(v);
  }
  const deltaHtml = delta == null ? `<span class="faint">—</span>`
    : `<span style="color:${(mt.invert ? delta < 0 : delta > 0) ? "#16a34a" : (mt.invert ? delta > 0 : delta < 0) ? "#dc2626" : "#94a3b8"};font-weight:600">${mt.invert ? (delta > 0 ? "+" : "") : delta > 0 ? "+" : ""}${mt.fmtDelta(delta)}</span>`;
  const dateStr = hm.dates[Number(ci)] || "";
  const dt = dateStr ? new Date(Number(dateStr.slice(0, 4)), Number(dateStr.slice(5, 7)) - 1, Number(dateStr.slice(8, 10))) : null;
  const wd = dt ? HM_WEEKDAYS[dt.getDay()] : "";
  box.innerHTML = `
    <div class="hm-tip-date">${wd ? wd + "，" : ""}${esc(dateStr)}</div>
    <div class="hm-tip-name">${isAvg ? "平均值" : esc(row.name)} <b>${mt.fmt(cur)}${mt.unit}</b></div>
    <div class="hm-tip-row"><span>较昨日</span>${deltaHtml}</div>
    <div class="hm-tip-spark">${hmSpark(series)}</div>
    <div class="hm-tip-foot">点击查看每日追踪记录</div>`;
  box.style.display = "block";
  const rect = ev.currentTarget.getBoundingClientRect();
  let left = rect.left + rect.width / 2 - box.offsetWidth / 2;
  left = Math.max(8, Math.min(left, window.innerWidth - box.offsetWidth - 8));
  let top = rect.top - box.offsetHeight - 10;
  if (top < 8) top = rect.bottom + 10;
  box.style.left = left + "px";
  box.style.top = top + "px";
}

function hmTipHide() {
  const b = document.getElementById("hmTip");
  if (b) b.style.display = "none";
}

function hmOpenDay(code, date) {
  hmTipHide();
  state.recordFilter.platform = code || "all";
  state.recordFilter.day = date;
  navigate("records");
}

/* ---------------- records ---------------- */
/* 大模型回答记录 v2（设计稿同款）：左侧提问列表（搜索+提及Tab）+ 右侧聊天式详情（用户气泡 + 平台回答正文 + 引用资料） */

// 单条样本的曝光分数：与 metrics 层单样本公式一致（提及=0.6*100 + 0.4*排名分；未提及=0）
function recScore(r) {
  if (!r.mentioned) return 0;
  const rank = Number(r.rank || 5);
  return Math.round(60 + 0.4 * Math.max(0, Math.min(100, (5 - Math.max(1, rank)) / 4 * 100)));
}

function recScoreBadge(r) {
  const s = recScore(r);
  const cls = s >= 70 ? "green" : s >= 40 ? "orange" : "red";
  return `<span class="rec-score ${cls}">${s}</span>`;
}

// 轻量 Markdown：标题/加粗/无序列表/有序行/行内代码（先转义再转换，安全）
function recMd(text) {
  const lines = esc(text || "").split(/\r?\n/);
  let html = "", inUl = false;
  const inline = (s) => s
    .replace(/\*\*([^*]+)\*\*/g, "<b>$1</b>")
    .replace(/`([^`]+)`/g, '<code class="rec-code">$1</code>');
  for (const ln of lines) {
    const t = ln.trim();
    if (/^[-•]\s+/.test(t)) {
      if (!inUl) { html += '<ul class="rec-ul">'; inUl = true; }
      html += `<li>${inline(t.replace(/^[-•]\s+/, ""))}</li>`;
      continue;
    }
    if (inUl) { html += "</ul>"; inUl = false; }
    const h = t.match(/^(#{1,4})\s+(.*)$/);
    if (h) { html += `<div class="rec-h">${inline(h[2])}</div>`; continue; }
    if (!t) { html += '<div class="rec-sp"></div>'; continue; }
    html += `<p>${inline(t)}</p>`;
  }
  if (inUl) html += "</ul>";
  return html;
}

function recTimeMatch(r) {
  const rg = state.recordFilter.range;
  if (!rg || !rg.start) return true;
  const d = isoDay(new Date(r.collected_at.replace(" ", "T")));
  return d >= rg.start && d <= rg.end;
}

function recList() {
  const f = state.recordFilter;
  let list = state.cache.records || [];
  if (f.platform !== "all") list = list.filter((r) => r.platform_code === f.platform);
  if (f.promptId) list = list.filter((r) => r.prompt_id === f.promptId);
  if (f.tab === "mentioned") list = list.filter((r) => r.mentioned);
  if (f.tab === "missing") list = list.filter((r) => !r.mentioned);
  if (f.q) list = list.filter((r) => (r.query_str || "").toLowerCase().includes(f.q.toLowerCase()));
  return list.filter(recTimeMatch);
}

async function renderRecords() {
  F_SCOPE = "records";
  const dayQ = state.recordFilter.day ? `&day=${encodeURIComponent(state.recordFilter.day)}` : "";
  const d = await api(`/api/records?brand_id=${BRAND_ID}&page=1&page_size=200${dayQ}`);
  state.cache.records = d.list;
  // 从文章追踪页跳转：目标回答不在当前列表（分页外）时补拉详情塞进列表
  if (state.recordSelPending) {
    const pid = state.recordSelPending;
    state.recordSelPending = null;
    if (!(d.list || []).some((r) => r.id === pid)) {
      try {
        const detail = await api(`/api/records/${pid}`);
        d.list.unshift(detail);
        state.cache.records = d.list;
      } catch { /* 拉不到详情就按普通列表展示 */ }
    }
    state.recordFilter.sel = pid;
  }
  const platforms = [{ code: "all", name: "全部" }, { code: "doubao", name: "豆包" }, { code: "yuanbao", name: "元宝" }, { code: "deepseek", name: "DeepSeek" }, { code: "kimi", name: "Kimi" }, { code: "qwen", name: "千问" }];
  const f = state.recordFilter;
  $("#page").innerHTML = `
    ${pageHead("大模型回答记录", "查看各大模型对品牌相关提问的回答内容与引用详情", "")}
    <div class="filters">
      <button class="filter-chip rec-dp-chip${f.range && f.range.start ? " active" : ""}" id="recTimeChip" onclick="dpOpen(this)">📅 ${recTimeLabel()} <span class="dp-caret">▾</span></button>
      <span style="width:1px;height:18px;background:var(--line);margin:0 4px"></span>
      ${platforms.map((p) => `<button class="filter-chip ${f.platform === p.code ? "active" : ""}" onclick="setRecordPlatform('${p.code}', this)">${p.name}</button>`).join("")}
      ${f.promptId ? `<span class="tag blue" title="${esc(state.recordQueryName || "")}">按提问筛选${state.recordQueryName ? `：${esc(state.recordQueryName.length > 18 ? state.recordQueryName.slice(0, 18) + "…" : state.recordQueryName)}` : ""}</span><button class="filter-chip" onclick="clearPromptFilter()">清除</button>` : ""}
      ${f.day ? `<span class="tag blue">采集日期 ${f.day}</span><button class="filter-chip" onclick="clearRecordDay()">清除日期</button>` : ""}
    </div>
    <div class="rec-wrap">
      <div class="rec-side">
        <div class="rec-side-head">搜索提问</div>
        <input class="rec-search" placeholder="🔍 搜索提问…" value="${esc(f.q || "")}" oninput="recSearch(this.value)">
        <div class="rec-tabs">
          ${[["all", "全部"], ["mentioned", "已提及"], ["missing", "未提及"]].map(([k, label]) => `<button class="rec-tab ${f.tab === k ? "active" : ""}" onclick="recTab('${k}')">${label}</button>`).join("")}
        </div>
        <div class="rec-list" id="recList"></div>
      </div>
      <div class="rec-main" id="recMain"></div>
    </div>`;
  recRenderList();
}

function recRenderList() {
  const list = recList();
  const f = state.recordFilter;
  // 选中项不在当前列表里则选第一条
  if (f.sel && !list.some((r) => r.id === f.sel)) f.sel = null;
  if (!f.sel && list.length) f.sel = list[0].id;
  $("#recList").innerHTML = list.length ? list.map((r) => `
    <div class="rec-item ${r.id === f.sel ? "active" : ""}" onclick="recPick('${r.id}')">
      <div class="rec-item-title">${esc(r.query_str)}</div>
      <div class="rec-item-meta">
        <span class="faint tiny">${shortDate(r.collected_at)}</span>
        ${r.mentioned ? `<span class="tag green">TOP ${r.rank}</span>` : '<span class="tag red">未提及</span>'}
        ${recScoreBadge(r)}
      </div>
    </div>`).join("") : `<div class="empty">暂无回答记录</div>`;
  recRenderDetail();
}

async function recRenderDetail() {
  const box = $("#recMain");
  if (!box) return;
  const id = state.recordFilter.sel;
  const cached = (state.cache.records || []).find((r) => r.id === id);
  if (!cached) { box.innerHTML = `<div class="empty">未选择回答记录</div>`; return; }
  // 列表数据已带 citations/mentions 就直接用，缺字段再拉详情
  let r = cached;
  if (!r.mentions || !r.citations) {
    try { r = await api(`/api/records/${id}`); } catch { /* 用列表数据兜底 */ }
  }
  const cits = r.citations || [];
  const ments = r.mentions || [];
  box.innerHTML = `
    <div class="recd-head">
      <div class="recd-title">${esc(r.query_str)}</div>
      <div class="recd-actions">
        <button class="hm-tool" title="复制回答" onclick="recCopy()"><svg width="14" height="14" viewBox="0 0 16 16" fill="none"><rect x="5.5" y="5.5" width="8" height="8" rx="1.5" stroke="currentColor" stroke-width="1.4"/><path d="M10.5 5.5v-2A1.5 1.5 0 0 0 9 2H4a1.5 1.5 0 0 0-1.5 1.5V9A1.5 1.5 0 0 0 4 10.5h1.5" stroke="currentColor" stroke-width="1.4"/></svg></button>
      </div>
    </div>
    <div class="recd-meta">
      <span class="tag blue">${platformName(r.platform_code)}</span>
      ${r.mentioned ? `<span class="tag green">TOP ${r.rank}</span>` : '<span class="tag red">未提及</span>'}
      <span class="tag ${r.sentiment === "positive" ? "green" : r.sentiment === "negative" ? "red" : ""}">${esc(r.sentiment || "neutral")}</span>
      <span class="faint tiny">${shortDate(r.collected_at)}</span>
      <span class="recd-scorewrap">曝光分数 <b>${recScore(r)}</b>/100</span>
    </div>
    ${ments.length ? `<div class="recd-brands">${ments.map((x) => `
      <span class="recd-brand"><span class="hm-avatar" style="width:20px;height:20px;font-size:10px;background:${dwColor(x.brand_name)}">${esc((x.brand_name || "?").slice(0, 1))}</span>${esc(x.brand_name)}
      ${x.rank ? `<span class="tag green">第${x.rank}名</span>` : ""}<span class="tag ${x.sentiment === "positive" ? "green" : x.sentiment === "negative" ? "red" : ""}">${esc(x.sentiment)}</span></span>`).join("")}</div>` : ""}
    <div class="recd-chat">
      <div class="rec-qrow"><div class="rec-qbubble">${esc(r.query_str)}</div></div>
      <div class="rec-arow">
        <span class="hm-avatar" style="width:26px;height:26px;background:${HM_AVATARS[r.platform_code] || dwColor(platformName(r.platform_code))}">${esc(platformName(r.platform_code).slice(0, 1))}</span>
        <div class="rec-abody">
          <div class="rec-aname">${platformName(r.platform_code)}</div>
          <div class="rec-answer" id="recAnswerText">${recMd(r.answer_text)}</div>
          <div class="rec-citechip">🔎 引用 ${cits.length} 篇资料${ments.length ? ` · 品牌提及 ${ments.length} 个` : ""}</div>
          ${cits.length ? `<details class="rec-cites"><summary>展开引用信源（${cits.length}）</summary>${cits.map((c) => `
            <div class="rec-cite"><span class="mono">${esc(c.domain)}</span><span>${esc(c.title || "")}</span></div>`).join("")}</details>` : ""}
        </div>
      </div>
    </div>
    ${r.screenshot_path ? `<div class="rec-evid">
      <div class="rec-evid-head"><span class="rec-evid-ico">📷</span>代表性证据 <span class="rec-evid-n">(1)</span></div>
      <div class="rec-evid-card"><img src="${withAppRoot(`/api/answers/${r.id}/screenshot?brand_id=${encodeURIComponent(BRAND_ID)}`)}" alt="回答原始页面截图" title="点击查看原图" onclick="window.open(this.src, '_blank')"></div>
    </div>` : ""}`;
}

function recPick(id) {
  state.recordFilter.sel = id;
  recRenderList();
}

function recSearch(q) {
  state.recordFilter.q = q;
  // 顶部/侧栏两个搜索框同步
  document.querySelectorAll(".rec-topsearch,.rec-search").forEach((el) => { if (el.value !== q) el.value = q; });
  recRenderList();
}

function recTab(tab) {
  state.recordFilter.tab = tab;
  const f = state.recordFilter;
  f.sel = null;
  document.querySelectorAll(".rec-tab").forEach((el) => el.classList.toggle("active", el.textContent.trim() === { all: "全部", mentioned: "已提及", missing: "未提及" }[tab]));
  recRenderList();
}

function recTimeLabel() {
  const rg = state.recordFilter.range;
  if (!rg || !rg.start) return "全部时间";
  if (rg.label) return rg.label;
  return rg.start === rg.end ? rg.start.slice(5).replace("-", "/") : `${rg.start.slice(5).replace("-", "/")} ~ ${rg.end.slice(5).replace("-", "/")}`;
}

function recCopy() {
  const text = $("#recAnswerText")?.innerText || "";
  navigator.clipboard?.writeText(text);
  toast("已复制回答");
}

function setRecordPlatform(code, el) {
  state.recordFilter.platform = code;
  state.recordFilter.sel = null;
  $$(".filters .filter-chip").forEach((x) => x.classList.remove("active"));
  el.classList.add("active");
  recRenderList();
}

function clearPromptFilter() {
  state.recordFilter.promptId = null;
  renderRecords();
}

function clearRecordDay() {
  state.recordFilter.day = null;
  renderRecords();
}

async function openRecord(id) {
  const r = await api(`/api/records/${id}`);
  openDrawer(r.query_str, `
    <div class="record-meta">
      <span class="tag blue">${platformName(r.platform_code)}</span>
      ${r.rank ? `<span class="tag green">TOP ${r.rank}</span>` : '<span class="tag">未提及</span>'}
      <span class="tag ${r.sentiment === "positive" ? "green" : r.sentiment === "negative" ? "red" : ""}">${esc(r.sentiment)}</span>
      <span class="faint tiny">${shortDate(r.collected_at)}</span>
    </div>
    <div class="section-head mt"><h3>AI 原始回答</h3><button class="btn" onclick="copyText()">复制回答</button></div>
    <div class="answer-box" id="answerText">${esc(r.answer_text)}</div>
    <div class="section-head mt"><h3>品牌提及</h3><span class="hint">${r.mentions.length} 个</span></div>
    ${table(["品牌", "排名", "情感", "证据"], r.mentions.map((x) => [esc(x.brand_name), x.rank || "-", esc(x.sentiment), esc(x.evidence)]), { className: "mini-table" })}
    <div class="section-head mt"><h3>引用信源</h3><span class="hint">${r.citations.length} 个</span></div>
    ${table(["域名", "标题"], r.citations.map((x) => [`<span class="mono">${esc(x.domain)}</span>`, esc(x.title)]), { className: "mini-table", empty: "暂无引用" })}
  `);
}

function copyText() {
  const text = $("#answerText")?.innerText || "";
  navigator.clipboard?.writeText(text);
  toast("已复制回答");
}

/* ---------------- articles ---------------- */
/* 内容管理 v2：按设计稿改版 —— 筛选工具条 + 状态Tab + 卡片列表 + 右侧栏（文章标签 / 引用域名排行） */
const AR_TABS = [
  ["all", "全部"], ["draft", "待发布"], ["publishing", "发布中"], ["tracked", "已追踪"],
  ["failed", "生成失败"], ["ai", "平台生成"], ["local", "用户创作"], ["published", "官网文章"],
];

function arSt() {
  state.arPage = Object.assign(
    { search: "", time: "all", sort: "default", platform: "", platforms: [], user: "", mine: false, tab: "all", domains: null, range: null },
    state.arPage || {},
  );
  return state.arPage;
}

async function renderArticles() {
  F_SCOPE = "articles";
  const [d, dom] = await Promise.all([
    api(`/api/articles?brand_id=${BRAND_ID}&page=1&page_size=200`),
    api(`/api/domains?brand_id=${BRAND_ID}&days=30&limit=8`).catch(() => null),
  ]);
  state.cache.articles = d.list;
  arSt().data = d.list;
  arSt().domains = dom;
  renderArticlesShell();
}

function arTabMatch(a, t) {
  switch (t) {
    case "draft": return a.status === 1 && a.article_state !== "failed";
    case "publishing": return a.article_state === "publishing";
    case "tracked": return a.status === 3 || a.article_state === "published";
    case "failed": return a.article_state === "failed";
    case "ai": return a.origin === "ai";
    case "local": return a.origin === "local";
    case "published": return a.origin === "published";
    default: return true;
  }
}

function arFilteredArticles() {
  const s = arSt();
  let list = s.data || [];
  list = list.filter((a) => arTabMatch(a, s.tab));
  if (s.range && s.range.start && s.range.end) {
    // 日历面板选的时间区间（含快捷项）：按文章创建时间过滤
    const t0 = parseDay(s.range.start).getTime();
    const t1 = parseDay(s.range.end).getTime() + 86400000;
    list = list.filter((a) => { const t = new Date(a.created_at).getTime(); return t >= t0 && t < t1; });
  } else if (s.time !== "all") {
    const days = Number(s.time);
    const cut = Date.now() - days * 86400000;
    list = list.filter((a) => new Date(a.created_at).getTime() >= cut);
  }
  if (s.platforms && s.platforms.length) list = list.filter((a) => ((a.track && a.track.platforms) || []).some((p) => s.platforms.includes(p)));
  if (s.user) list = list.filter((a) => (a.creator_name || "System") === s.user);
  if (s.mine) list = list.filter((a) => a.own);
  const kw = s.search.trim().toLowerCase();
  if (kw) list = list.filter((a) => (a.title || "").toLowerCase().includes(kw));
  if (s.sort === "most") list = list.slice().sort((a, b) => Number(b.ref_count_actual || 0) - Number(a.ref_count_actual || 0));
  if (s.sort === "least") list = list.slice().sort((a, b) => Number(a.ref_count_actual || 0) - Number(b.ref_count_actual || 0));
  return list;
}

function arStateTag(a) {
  if (a.article_state === "failed") return `<span class="tag" style="background:#fee2e2;color:#dc2626">生成失败</span>`;
  if (a.article_state === "publishing") return `<span class="tag" style="background:#cffafe;color:#0891b2">发布中</span>`;
  if (a.status === 3 || a.article_state === "published") return `<span class="tag" style="background:#dcfce7;color:#16a34a">已追踪</span>`;
  return `<span class="tag" style="background:#dbeafe;color:#2563eb">待发布</span>`;
}

function arOriginTag(a) {
  const map = { local: ["草稿文章", "#fef3c7", "#d97706"], ai: ["平台生成", "#ede9fe", "#7c5cf0"], published: ["官网文章", "#e0e7ff", "#4f46e5"] };
  const m = map[a.origin || "local"];
  return m ? `<span class="tag" style="background:${m[1]};color:${m[2]}">${m[0]}</span>` : "";
}

function arCardHtml(a) {
  const cited = Number(a.ref_count_actual || 0);
  const trend = (a.ref_trends || []).map((x) => Number(x.count || 0));
  const plats = (a.track && a.track.platforms) || [];
  return `<div class="al-card" onclick="openArticle('${a.id}')">
    <div class="al-main">
      <div class="al-tags">${arStateTag(a)}${arOriginTag(a)}</div>
      <div class="al-title">${esc(a.title)}</div>
      <div class="al-meta">
        <span class="al-user"><span class="hm-avatar" style="width:16px;height:16px;font-size:9px;background:#98a2b3">S</span>${esc(a.creator_name || "System")}</span>
        <span>·</span><span>${shortDate(a.created_at)}</span>
        <a href="javascript:void(0)" onclick="event.stopPropagation();openArticle('${a.id}')">加入追踪</a>
      </div>
    </div>
    <div class="al-mid" onclick="event.stopPropagation()">
      <div class="al-trend">${trend.length > 1 ? miniLine(trend) : '<span style="display:inline-block;width:56px;height:2px;background:var(--line);border-radius:2px"></span>'}<span class="tiny faint">${cited} 次</span></div>
      <div class="al-pubs">
        <span class="tiny faint">已发布平台 (${plats.length})</span>
        <div class="al-pub-icons">${plats.slice(0, 3).map((p) => `<span class="al-pub-ic" style="background:${dwColor(p)}" title="${esc(p)}">${esc(p.slice(0, 1))}</span>`).join("")}</div>
      </div>
    </div>
    <div class="al-cited"><b>${cited}</b><span>次引用</span></div>
  </div>`;
}

/* ➕ 关联已有文章链接弹窗：粘贴发布链接，系统自动识别平台（后台 /articles/{id}/links） */
function arLinkAdd(ev, id) {
  ev.stopPropagation();
  const a = (arSt().data || []).find((x) => x.id === id) || {};
  const mask = document.createElement("div");
  mask.className = "alm-mask";
  mask.id = "almMask";
  mask.onclick = arLinkClose;
  mask.innerHTML = `
    <div class="alm" onclick="event.stopPropagation()">
      <div class="alm-head"><span class="alm-ico">⇄</span><b>关联已有文章链接</b></div>
      <div class="alm-sub">系统将自动识别平台，无需手动选择。粘贴已发布文章链接即可。<br>当前文章：${esc(a.title || "")}</div>
      <div id="almExist" class="alm-exist"><span class="alm-ex-loading">加载已关联链接…</span></div>
      <div id="almInputs"><input class="alm-input" placeholder="链接 *"></div>
      <button class="alm-add" onclick="arLinkMore()">＋ 添加链接</button>
      <div class="alm-hint">每条链接约消耗 10 套积分，持续追踪文章效果</div>
      <div class="alm-foot"><button class="btn" onclick="arLinkClose()">取消</button><button class="btn primary" onclick="arLinkSubmit('${id}')">确认关联</button></div>
    </div>`;
  document.body.appendChild(mask);
  document.addEventListener("keydown", arLinkEsc);
  arLinkExistLoad(id);
}

/* 已关联链接：加载 / 渲染 / 踢出 */
async function arLinkExistLoad(id) {
  const box = $("#almExist");
  if (!box) return;
  try {
    const d = await adminApi(`/articles/${id}/links`);
    const list = d.list || [];
    if (!list.length) { box.innerHTML = `<div class="alm-ex-empty">暂无已关联链接</div>`; return; }
    box.innerHTML = `
      <div class="alm-ex-title">已关联链接（${list.length}）</div>
      ${list.map((l) => `
        <div class="alm-ex-item" data-lid="${l.id}">
          <span class="al-pub-ic" style="background:${dwColor(l.platform_name)}" title="${esc(l.platform_name)}">${esc((l.platform_name || "?").slice(0, 1))}</span>
          <div class="alm-ex-main">
            <div class="alm-ex-url" title="${esc(l.url)}" onclick="window.open('${esc(l.url)}','_blank')">${esc(l.url)}</div>
            <div class="alm-ex-meta">${esc(l.platform_name)}${l.status === "ok" ? " · 可访问" : l.status === "fail" ? " · 不可访问" : " · 待检测"}</div>
          </div>
          <button class="alm-ex-del" title="踢出该链接" onclick="arLinkDel('${id}','${l.id}')">✕</button>
        </div>`).join("")}`;
  } catch (e) {
    box.innerHTML = `<div class="alm-ex-empty">已关联链接加载失败：${esc(e.message)}</div>`;
  }
}

async function arLinkDel(id, lid) {
  try {
    await adminApi(`/articles/links/${lid}`, { method: "DELETE" });
    toast("已踢出该链接");
  } catch (e) { toast(`踢出失败：${e.message}`); }
  arLinkExistLoad(id);
  if (typeof renderArticles === "function" && location.hash.includes("articles")) renderArticles();
}

function arLinkEsc(e) { if (e.key === "Escape") arLinkClose(); }
function arLinkClose() { $("#almMask")?.remove(); document.removeEventListener("keydown", arLinkEsc); }

function arLinkMore() {
  const box = $("#almInputs");
  if (!box) return;
  if (box.children.length >= 5) { toast("一次最多关联 5 条链接"); return; }
  const inp = document.createElement("input");
  inp.className = "alm-input";
  inp.placeholder = "链接";
  box.appendChild(inp);
  inp.focus();
}

async function arLinkSubmit(id) {
  const urls = [...document.querySelectorAll("#almInputs .alm-input")].map((i) => i.value.trim()).filter(Boolean);
  if (!urls.length) { toast("请至少填写一条链接"); return; }
  for (const u of urls) {
    if (!/^https?:\/\//.test(u)) { toast(`链接需以 http(s):// 开头：${u.slice(0, 40)}`); return; }
  }
  let ok = 0;
  try {
    for (const u of urls) {
      await adminApi(`/articles/${id}/links`, { method: "POST", body: JSON.stringify({ url: u }) });
      ok++;
    }
  } catch (e) {
    if (!ok) { toast(`关联失败：${e.message}`); return; }
    toast(`已关联 ${ok} 条，其余失败：${e.message}`);
  }
  toast(`已关联 ${ok} 条链接，开始追踪`);
  arLinkClose();
  renderArticles();
}

function arChipOptions(kind) {
  const s = arSt();
  if (kind === "time") return [["all", "全部时间"], ["7", "近 7 天"], ["30", "近 30 天"]];
  if (kind === "sort") return [["default", "默认排序"], ["most", "引用最多"], ["least", "引用最少"]];
  if (kind === "platform") {
    const set = [];
    (s.data || []).forEach((a) => ((a.track && a.track.platforms) || []).forEach((p) => { if (!set.includes(p)) set.push(p); }));
    return [["", "全部平台"], ...set.map((p) => [p, p])];
  }
  // platform 走 arPlatformMenu 多选面板，此分支仅为兜底
  if (kind === "user") {
    const set = [];
    (s.data || []).forEach((a) => { const n = a.creator_name || "System"; if (!set.includes(n)) set.push(n); });
    return [["", "全部用户"], ...set.map((n) => [n, n])];
  }
  return [];
}

function arChipValue(kind) {
  const s = arSt();
  return { time: s.time, sort: s.sort, platform: (s.platforms || []).join(","), user: s.user }[kind];
}

function arChipLabel(kind) {
  const s = arSt();
  if (kind === "time") {
    const r = s.range;
    if (!r || !r.start) return "时间筛选";
    if (r.label) return r.label;
    return `${mdLabel(r.start)} - ${mdLabel(r.end)}`;
  }
  if (kind === "sort") return s.sort === "default" ? "引用排序" : (s.sort === "most" ? "引用最多" : "引用最少");
  if (kind === "platform") {
    const n = (s.platforms || []).length;
    return n === 0 ? "大模型平台" : n === 1 ? platformName(s.platforms[0]) : `已选 ${n} 个平台`;
  }
  if (kind === "user") return s.user || "用户筛选";
  return "";
}

function arChipMenu(ev, kind) {
  ev.stopPropagation();
  if (kind === "time") { arMenuClose(); dpOpen(ev.currentTarget); return; } // 与概览同款日历面板
  if (kind === "platform") { arPlatformMenu(ev); return; }
  document.querySelectorAll(".ar2-menu").forEach((e) => e.remove());
  const cur = String(arChipValue(kind));
  const m = document.createElement("div");
  m.className = "ar2-menu";
  m.innerHTML = arChipOptions(kind).map(([v, t]) =>
    `<div class="ar2-menu-item ${String(v) === cur ? "on" : ""}" onclick="arChipPick('${kind}','${v}')">${esc(t)}</div>`).join("");
  document.body.appendChild(m);
  const r = ev.currentTarget.getBoundingClientRect();
  m.style.left = Math.min(r.left, window.innerWidth - 200) + "px";
  m.style.top = r.bottom + 6 + "px";
  setTimeout(() => document.addEventListener("click", arMenuClose, { once: true }), 0);
}

/* 大模型平台下拉：品牌 AI 平台多选（勾选 + 应用），logo 图标 + 平台名
   scope: "articles" 内容管理 | "prompts" 用户提问 | "track" 文章追踪详情 */
async function arPlatformMenu(ev, scope) {
  arMenuClose();
  scope = scope || "articles";
  state.platScope = scope;
  const chipRect = ev.currentTarget.getBoundingClientRect(); // await 后 currentTarget 会置空，先取坐标
  const isPrompt = scope === "prompts";
  const isTrack = scope === "track";
  const cur = isPrompt ? (state.promptFilter.platforms || [])
    : isTrack ? ((state.artTrack && state.artTrack.platforms) || [])
    : (arSt().platforms || []);
  state.platDraft = cur.slice();
  // 平台清单取品牌监测配置（platform_configs 中启用的 AI 平台）；接口失败回退为数据里出现过的平台
  let set = [];
  try {
    let meta = state.cache.brandDetail;
    if (!meta || meta.id !== BRAND_ID) meta = state.cache.brandDetail = await api(`/api/brands/${BRAND_ID}`);
    set = (meta.platform_configs || []).filter((c) => c.enabled !== false).map((c) => c.platform_code).filter(Boolean);
  } catch (e) { /* ignore */ }
  if (!set.length) {
    if (isPrompt) (state.cache.prompts || []).forEach((p) => (p.platform_codes || p.platform_labels || []).forEach((p2) => { if (!set.includes(p2)) set.push(p2); }));
    else if (isTrack) {
      const st = state.artTrack;
      if (st && st.data) {
        (st.data.platform_series || []).forEach((p) => { if (p.platform && !set.includes(p.platform)) set.push(p.platform); });
        (st.data.platform_ranks || []).forEach((p) => { if (p.platform && !set.includes(p.platform)) set.push(p.platform); });
      }
    }
    else (arSt().data || []).forEach((a) => ((a.track && a.track.platforms) || []).forEach((p) => { if (!set.includes(p)) set.push(p); }));
  }
  const draft = () => state.platDraft || [];
  const item = (p) => `
    <div class="ar2-menu-item ${draft().includes(p) ? "on" : ""}" data-code="${p}" onclick="arPlatToggle('${p}')">
      <span class="pl-ck"></span>${plIcon(p)}${esc(platformName(p))}
    </div>`;
  const m = document.createElement("div");
  m.className = "ar2-menu ar2-menu-multi";
  m.id = "platMenu";
  m.innerHTML = [
    `<div class="ar2-menu-item ${!draft().length ? "on" : ""}" data-code="" onclick="arPlatClear()"><span class="pl-ck"></span><span class="pl-ic" style="background:#eef2f7;color:#98a2b3">全</span>全部平台</div>`,
    ...set.map(item),
    `<div class="ar2-menu-foot"><button class="ar2-foot-btn" onclick="arPlatClear()">清空</button><button class="ar2-foot-btn primary" onclick="arPlatApply()">应用</button></div>`,
  ].join("");
  m.addEventListener("click", (e) => e.stopPropagation()); // 菜单内点击不触发外点关闭
  document.body.appendChild(m);
  m.style.left = Math.min(chipRect.left, window.innerWidth - 210) + "px";
  m.style.top = Math.min(chipRect.bottom + 6, window.innerHeight - m.offsetHeight - 12) + "px";
  setTimeout(() => document.addEventListener("click", arMenuClose, { once: true }), 0);
}

function arPlatSyncMenu() {
  const d = state.platDraft || [];
  document.querySelectorAll("#platMenu .ar2-menu-item").forEach((el) => {
    const code = el.dataset.code || "";
    el.classList.toggle("on", code ? d.includes(code) : !d.length);
  });
}

function arPlatToggle(code) {
  const d = state.platDraft || (state.platDraft = []);
  const i = d.indexOf(code);
  if (i >= 0) d.splice(i, 1); else d.push(code);
  arPlatSyncMenu();
}

function arPlatClear() {
  state.platDraft = [];
  arPlatSyncMenu();
}

function arPlatApply() {
  const sel = (state.platDraft || []).slice();
  if (state.platScope === "prompts") {
    state.promptFilter.platforms = sel;
    arMenuClose();
    const chip = document.getElementById("ptPlatChip");
    if (chip) {
      const lb = pfPlatLabel();
      chip.textContent = lb.text;
      chip.classList.toggle("active", lb.active);
    }
    renderPromptGrid();
    return;
  }
  if (state.platScope === "track") {
    if (state.artTrack) state.artTrack.platforms = sel;
    arMenuClose();
    artTrackLoad(); // 重新请求后整栏重渲染，chip 文案随之更新
    return;
  }
  arSt().platforms = sel;
  arMenuClose();
  renderArticlesShell();
}

function arMenuClose() { document.querySelectorAll(".ar2-menu").forEach((e) => e.remove()); }

function arChipPick(kind, v) {
  const s = arSt();
  s[kind] = v === "all" && kind === "time" ? "all" : v;
  arMenuClose();
  renderArticlesShell();
}

function arSetTab(t) { arSt().tab = t; renderArticlesShell(); }
function arMineToggle(v) { arSt().mine = v; renderArticlesShell(true); }
function arPageSearch(v) { arSt().search = v; renderArticlesShell(true); }

function arDomainCardHtml() {
  const dom = arSt().domains;
  if (!dom) return "";
  // 与概览页「引用域名排行」同款：排名 / favicon / 域名 / 引用次数 / 变化（新进、升降），点击域名查看详情
  const rows = (dom.list || []).map((x) => `
    <div class="dm-row">
      <b style="width:14px;flex:0 0 auto;color:var(--faint);font-size:12px">${x.current_rank}</b>
      <span class="dw-fav dr-fav" style="background:${dwColor(x.domain)}">${esc((x.site_name || x.domain).slice(0, 1))}</span>
      <span class="mono" style="cursor:pointer;color:var(--accent);flex:1;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap" onclick="dwOpen('${esc(x.domain)}')" title="查看该域名的引用详情">${esc(x.domain)}</span>
      ${x.is_own ? `<span class="tag blue" style="flex:0 0 auto">官网</span>` : ""}
      <div style="margin-left:auto;text-align:right;flex:0 0 auto"><div style="font-size:13px;font-weight:650;color:var(--ink)">${x.count}</div><div style="font-size:10px;color:var(--faint)">次引用</div></div>
      ${x.rank_change_status === "up" ? `<span class="delta up" style="flex:0 0 auto;width:34px;text-align:right">↗ ${Math.abs(x.rank_change)}</span>`
        : x.rank_change_status === "down" ? `<span class="delta down" style="flex:0 0 auto;width:34px;text-align:right">↘ ${Math.abs(x.rank_change)}</span>`
        : x.rank_change_status === "entered" ? `<span class="tag blue" style="flex:0 0 auto">新进</span>`
        : `<span class="faint" style="flex:0 0 auto;width:34px;text-align:right;font-size:11px">持平</span>`}
    </div>`).join("");
  return `<div class="al-side-card">
    <div class="section-head" style="margin-bottom:2px"><div><h3 style="display:inline">引用域名排行</h3><span class="hint" style="margin-left:6px">近 30 天</span></div></div>
    <div class="tiny faint" style="margin-bottom:6px">统计近 30 天内各大模型平台回答中引用的域名排行</div>
    ${rows || '<div class="empty">暂无数据</div>'}
    <div class="ar2-side-foot"><span>共 ${dom.total} 条</span><a onclick="drOpen()">查看全部 →</a></div>
  </div>`;
}

function renderArticlesShell(listOnly = false) {
  const s = arSt();
  const trackOpen = !!(state.artTrack && state.artTrack.open);
  const list = arFilteredArticles();
  if (trackOpen) {
    // 追踪详情：整栏替换为详情页（顶部面包屑 + 全宽版式）
    $("#page").innerHTML = `
      <div id="arListArea"><div class="ar2-wrap"><div class="ar2-list atp-full">${artTrackEmbedHtml()}</div>
      </div></div>`;
    if (state.artTrack.data && state.artTrack.tab === "track") bindChartHover("atpTrendWrap", window.__atpTrend);
    return;
  }  const icon = { time: "🕐", sort: "↕", platform: "◈", user: "👤" };
  const chips = ["time", "sort", "platform", "user"].map((k) =>
    `<button class="ar2-chip" onclick="arChipMenu(event,'${k}')"><span>${icon[k]}</span>${esc(arChipLabel(k))}<i>▾</i></button>`).join("");
  const toolbar = `<div class="card ar2-toolbar">
    ${chips}
    <div class="ar2-search"><span class="faint">⌕</span><input placeholder="搜索文章标题..." value="${esc(s.search)}" oninput="arPageSearch(this.value)"></div>
    <label class="ar2-mine"><input type="checkbox" ${s.mine ? "checked" : ""} onchange="arMineToggle(this.checked)">仅看我的</label>
    <span style="flex:1"></span>
    ${""/* 前台只读，新增文章请到后台内容管理 */}
    <button class="btn" onclick="toast('批量操作为演示占位')">批量操作</button>
  </div>`;
  const tabs = `<div class="ar2-tabs">${AR_TABS.map(([v, t]) =>
    `<div class="ar2-tab ${s.tab === v ? "on" : ""}" onclick="arSetTab('${v}')">${t}</div>`).join("")}</div>`;
  const cards = list.length ? list.map(arCardHtml).join("") : `<div class="empty">没有符合条件的文章</div>`;
  if (listOnly) {
    $("#arListArea").innerHTML = `<div class="ar2-count">共 ${list.length} 篇文章</div><div class="ar2-list">${cards}</div>`;
    return;
  }
  $("#page").innerHTML = `
    ${pageHead("内容管理", "文章生成、发布、追踪可在此处全链路闭环，优化 GEO 分数")}
    ${toolbar}
    ${tabs}
    <div id="arListArea"><div class="ar2-count">共 ${list.length} 篇文章</div><div class="ar2-wrap"><div class="ar2-list">${cards}</div>
      <div class="ar2-side">${arSideHtml(s)}</div>
    </div></div>`;
  tryOpenPendingArticle();
}

/* 右侧栏（文章标签 + 引用域名排行），列表/详情两态共用 */
function arSideHtml(s) {
  const tagsUnion = [];
  (s.data || []).forEach((a) => (a.tags || []).forEach((t) => {
    const n = typeof t === "string" ? t : (t.name || "");
    if (n && !tagsUnion.includes(n)) tagsUnion.push(n);
  }));
  const sideTags = `<div class="al-side-card">
    <div class="section-head" style="margin-bottom:8px"><div><h3 style="display:inline">♡ 文章标签</h3></div><a class="tiny" href="javascript:void(0)" onclick="toast('标签管理为演示占位')">管理</a></div>
    ${tagsUnion.length
      ? `<div style="display:flex;flex-wrap:wrap;gap:6px">${tagsUnion.map((t) => `<span class="tag dark">${esc(t)}</span>`).join("")}</div>`
      : `<div class="empty" style="padding:18px 0">暂无标签，点击创建</div>`}
  </div>`;
  return `${sideTags}${arDomainCardHtml()}`;
}

function arPageFiltered() { return arFilteredArticles(); }

/* 文章追踪详情（整栏替换内容管理右侧区域）：追踪效果 / 文章内容 / 纯文本 / 原文出处 */
async function openArticle(id) {
  state.artTrack = { id, tab: "track", days: 30, range: null, platforms: [], data: null, open: true, error: null };
  renderArticlesShell(); // 先渲染骨架（加载中）
  await artTrackLoad();
}

function artTrackClose() {
  state.artTrack = null;
  renderArticlesShell();
  setPageHead("articles"); // 还原顶部栏标题
}

async function artTrackLoad() {
  const st = state.artTrack;
  if (!st) return;
  const seq = (st.seq = (st.seq || 0) + 1); // 竞态防护：切周期/关闭后旧响应作废
  // 时间：自定区间优先，否则走 days 快捷口径；平台：多选逗号拼接
  let qs = st.range && st.range.start
    ? `start=${encodeURIComponent(st.range.start)}&end=${encodeURIComponent(st.range.end)}`
    : `days=${st.days}`;
  if ((st.platforms || []).length) qs += `&platform=${encodeURIComponent(st.platforms.join(","))}`;
  let d;
  try {
    d = await api(`/api/articles/${st.id}/tracking?${qs}`);
  } catch (e) {
    if (state.artTrack !== st || st.seq !== seq) return;
    st.error = String(e.message || e);
    renderArticlesShell();
    return;
  }
  if (state.artTrack !== st || st.seq !== seq) return;
  st.data = d;
  st.error = null;
  renderArticlesShell();
  const sub = $("#pageSub");
  if (sub) sub.textContent = d.article.title || ""; // 顶部栏副标题显示文章标题（同设计稿）
}

function artTrackEmbedHtml() {
  const st = state.artTrack;
  if (st.error) {
    return `<div class="card"><div class="empty">加载失败：${esc(st.error)}<div style="margin-top:10px"><button class="btn" onclick="artTrackClose()">← 返回列表</button></div></div></div>`;
  }
  if (!st.data) {
    return `<div class="card"><div class="empty">加载中…</div></div>`;
  }
  const a = st.data.article;
  const tabs = [
    ["track", "追踪效果"],
    ["content", "文章内容"],
    ["text", "纯文本"],
    ["source", "原文出处"],
  ];
  return `
    <div class="atp-head">
      <div class="atp-crumb">
        <button class="atp-back" onclick="artTrackClose()" title="返回列表">←</button>
        <div class="atp-crumb-path">
          <span class="faint">内容管理</span><i>/</i><b title="${esc(a.title)}">${esc(a.title)}</b>
        </div>
        <div class="atp-crumb-actions">
          ${""}
          <button class="btn sm" onclick="toast('分享链接已复制（演示）')">⇪ 分享</button>
          <button class="btn sm" onclick="toast('导出功能开发中')">⤓ 导出</button>
        </div>
      </div>
      <div class="atp-tabs">
        ${tabs.map(([k, t]) => `<div class="atp-tab ${st.tab === k ? "active" : ""}" onclick="artTrackTab('${k}')">${t}</div>`).join("")}
      </div>
    </div>
    <div id="atpBody" class="mt-s">${artTrackBody()}</div>`;
}

function artTrackTab(k) {
  state.artTrack.tab = k;
  renderArticlesShell();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function artTrackDays(v) {
  const st = state.artTrack;
  st.days = Number(v);
  st.range = null; // 快捷周期与自定区间互斥
  artTrackLoad();
}

/* 追踪效果筛选行文案 */
function atpTimeLabel() {
  const st = state.artTrack;
  if (!st) return "时间筛选";
  if (st.range && st.range.start) return st.range.label || `${mdLabel(st.range.start)} - ${mdLabel(st.range.end)}`;
  return `近 ${st.days} 天`;
}
function atpPlatLabel() {
  const n = ((state.artTrack && state.artTrack.platforms) || []).length;
  if (n === 0) return "全部";
  if (n === 1) return platformName(state.artTrack.platforms[0]);
  return `已选 ${n} 个`;
}

function artTrackBody() {
  const st = state.artTrack;
  const d = st.data;
  if (st.tab === "content") {
    return `<div class="card"><div class="atp-article">${renderSimpleMarkdown(d.article.content)}</div></div>`;
  }
  if (st.tab === "text") {
    return `<div class="card"><pre class="atp-plaintext">${esc(d.article.content || "（无正文）")}</pre></div>`;
  }
  if (st.tab === "source") {
    const a = d.article;
    const cits = (d.questions || []).filter((q) => q.cited_url).map((q) => q.cited_url);
    // 仅放行 http(s) 链接，拦截 javascript:/data: 等不可信协议
    const urls = [...new Set([a.publish_url, ...cits].filter(Boolean))].filter((u) => /^https?:\/\//i.test(u));
    return `<div class="card">${table(
      ["来源", "链接"],
      urls.map((u) => [u === a.publish_url ? "发布链接" : "模型引用", `<a href="${esc(u)}" target="_blank" rel="noopener" class="mono" style="color:#2563eb;word-break:break-all">${esc(u)}</a>`]),
      { className: "mini-table", empty: "暂无出处链接" },
    )}</div>`;
  }
  /* ---- 追踪效果 tab ---- */
  const s = d.stats;
  const delta = s.total_count - (s.previous_count || 0);
  const pal = ["#3b82f6", "#10b981", "#f59e0b", "#e0508c", "#20808d", "#7c5cf0"];
  const trendSeries = [
    { name: "每日总计", color: "#7c5cf0", values: (d.daily && d.daily.counts) || [], dash: false, fmt: (v) => Math.round(v) + " 次" },
  ];
  (d.platform_series || []).forEach((p, i) => trendSeries.push({ name: p.label || p.platform, color: pal[i % pal.length], values: p.counts || [], dash: true, fmt: (v) => Math.round(v) + " 次" }));
  window.__atpTrend = { dates: d.daily.dates, labels: d.daily.dates, series: trendSeries.filter((x) => x.values.some((v) => v > 0) || x.name === "每日总计") };
  const hasTrend = s.total_count > 0;
  const chart = hasTrend
    ? `<div class="trend-wrap" id="atpTrendWrap">${lineChart(d.daily.dates, window.__atpTrend.series, { area: false, min: 0, crosshair: true, height: 230, tick: (v) => (v === Math.round(v) ? String(Math.round(v)) : v.toFixed(1)) })}<div class="trend-tip" id="atpTrendTip"></div></div>`
    : `<div class="empty">当前周期暂无引用数据</div>`;
  const legend = `<div class="atp-legend">${window.__atpTrend.series.map((x) =>
    `<span><i style="background:${x.color}"></i>${esc(x.name)}</span>`).join("")}</div>`;
  const daysOpts = [[7, "近 7 天"], [14, "近 14 天"], [30, "近 30 天"], [90, "近 90 天"]];
  const filters = `
    <div class="atp-filters">
      <button class="filter-chip rec-dp-chip${st.range && st.range.start ? " active" : ""}" id="atpTimeChip" onclick="dpOpen(this, 'track')">📅 ${esc(atpTimeLabel())} <span class="dp-caret">▾</span></button>
      <span class="atp-f-label">数据来源</span>
      <button class="filter-chip${(st.platforms || []).length ? " active" : ""}" id="atpPlatChip" onclick="arPlatformMenu(event, 'track')">${esc(atpPlatLabel())} <span class="dp-caret">▾</span></button>
    </div>`;
  const ranks = (d.platform_ranks || []).length ? d.platform_ranks : [];
  const groups = d.groups || [];
  const qTotal = groups.reduce((n, g) => n + g.questions.length, 0);
  const gOpen = st.gOpen || {};
  return `
    ${filters}
    <div class="atp-life-row">
      <div class="atp-life-card">
        <div class="atp-life-label">文章生命周期</div>
        <div class="atp-life-val">${s.cited_days}<span>天</span></div>
        <div class="atp-life-sub">最早一次被引用：${s.first_date || "暂无"} · 最新一次被引用：${s.last_date || "暂无"}</div>
      </div>
      <div class="atp-life-card">
        <div class="atp-life-label">文章总引用次数</div>
        <div class="atp-life-val">${s.total_count}<span>次</span></div>
        <div class="atp-life-sub">生成数据预计引用${delta !== 0 ? ` · 较上期${delta > 0 ? "↑" : "↓"}${Math.abs(delta)}` : ""}</div>
      </div>
    </div>
    <div class="atp-main-grid">
      <div class="card atp-left-card">
        <div class="atp-sec-title">文章引用次数 <i class="atp-info" title="统计周期内该文章被 AI 回答引用的次数">ⓘ</i></div>
        <div class="atp-big-num">${s.total_count}${delta > 0 ? ` <em class="up">↑${delta}</em>` : delta < 0 ? ` <em class="down">↓${Math.abs(delta)}</em>` : ""}</div>
        <div class="atp-sub-title">模型引用排名</div>
        ${ranks.length ? ranks.map((p, i) => `
          <div class="atp-rank-row">
            <span class="atp-rank-no">${i + 1}.</span>
            ${p.platform ? plIcon(p.platform) : `<span class="pl-ic" style="background:#eef2f7;color:#98a2b3">—</span>`}
            <span class="atp-rank-nm">${esc(p.label || p.platform || "")}</span>
            <b class="atp-rank-cnt">${p.count}</b>
            <span class="atp-rank-dash"></span>
          </div>`).join("") : `<div class="empty" style="padding:14px 0">当前周期暂无引用</div>`}
      </div>
      <div class="card atp-trend-card">
        <div class="atp-trend-head">
          <div class="atp-sec-title">引用趋势（次）</div>
          <div class="atp-days">${daysOpts.map(([v, t]) => `<button class="atp-day ${!st.range && st.days === v ? "on" : ""}" onclick="artTrackDays(${v})">${t}</button>`).join("")}</div>
        </div>
        ${legend}
        ${chart}
      </div>
    </div>
    <div class="card atp-q-card">
      <div class="atp-q-head">
        <div class="atp-sec-title">引用提问</div>
        <span class="atp-q-count">${groups.length} 个分组 / ${qTotal} 个提问</span>
      </div>
      <div class="atp-q-table">
        <div class="atp-q-thead"><span>分组</span><span>模型引用分布</span></div>
        ${groups.length ? groups.map((g) => {
          const open = !!gOpen[g.id || "__none"];
          return `
          <div class="atp-qg">
            <div class="atp-qg-row" onclick="artTrackGroup('${g.id || "__none"}')">
              <div class="atp-qg-name">
                <span class="atp-caret ${open ? "open" : ""}">▸</span>
                <b>${esc(g.name)}</b>
                <span class="atp-qg-meta">${g.dim_count} 个维度 · 共引用 ${g.total} 次</span>
              </div>
              <div class="atp-qg-plats">
                ${(g.platforms || []).map((p) => `<span class="atp-qg-chip">${plIcon(p.platform)}引用 ${p.count}</span>`).join("")}
              </div>
            </div>
            ${open ? `<div class="atp-qg-body">${g.questions.map((q) => `
              <div class="atp-q-item">
                <div class="atp-q-main">
                  <div class="atp-q-text">${esc(q.query_str || "（无提问原文）")}</div>
                  ${q.answer_excerpt ? `<div class="atp-q-ex" title="${esc(q.answer_excerpt)}">${esc(q.answer_excerpt)}</div>` : ""}
                </div>
                <div class="atp-q-side">
                  <span class="atp-qg-chip">${plIcon(q.platform)}${esc(q.platform_label || q.platform)}</span>
                  <span class="atp-q-date">${shortDate(q.date)}</span>
                  <a class="atp-q-go" href="javascript:void(0)" onclick="event.stopPropagation();artTrackGoAnswer('${q.answer_id}')">回答 <i>→</i></a>
                </div>
              </div>`).join("")}</div>` : ""}
          </div>`;
        }).join("") : `<div class="empty" style="padding:20px 0">当前周期暂无引用提问</div>`}
      </div>
    </div>`;
}

function artTrackGroup(gid) {
  const st = state.artTrack;
  if (!st) return;
  st.gOpen = st.gOpen || {};
  st.gOpen[gid] = !st.gOpen[gid];
  const body = $("#atpBody");
  if (!body) return;
  body.innerHTML = artTrackBody();
  if (st.tab === "track") bindChartHover("atpTrendWrap", window.__atpTrend);
}

/* 引用提问 → 「大模型回答记录」页并直接选中该条回答详情 */
function artTrackGoAnswer(aid) {
  Object.assign(state.recordFilter, { platform: "all", promptId: null, day: null, time: "all", tab: "all", q: "", sel: aid });
  state.recordSelPending = aid; // renderRecords 加载后确保选中（不在列表时补拉详情）
  if (location.hash === "#/records") renderRoute();
  else navigate("records");
}

/* 极简 markdown 渲染（标题/列表/加粗/段落），用于「文章内容」tab */
function renderSimpleMarkdown(md) {
  if (!md) return `<div class="empty">（无正文）</div>`;
  const lines = String(md).split(/\r?\n/);
  const out = [];
  for (const ln of lines) {
    const t = ln.trim();
    if (!t) continue;
    let h = "";
    if (/^#\s/.test(t)) h = "h1";
    else if (/^##\s/.test(t)) h = "h2";
    else if (/^###\s/.test(t)) h = "h3";
    let html = esc(t.replace(/^#{1,4}\s*/, "").replace(/\*\*(.+?)\*\*/g, "<b>$1</b>"));
    if (h) out.push(`<${h}>${html}</${h}>`);
    else if (/^[-*·]\s/.test(t)) out.push(`<li>${html.replace(/^[-*·]\s*/, "")}</li>`);
    else out.push(`<p>${html}</p>`);
  }
  return out.join("");
}

function openArticleEditor(id) {
  const a = id ? (state.cache.articles || []).find((x) => x.id === id) : null;
  const tags = (a?.tags || []).map((t) => (typeof t === "string" ? t : t.name || "")).filter(Boolean).join(", ");
  openDrawer(a ? "编辑文章" : "新建文章", `
    <div class="card tight" style="display:flex;flex-direction:column;gap:10px">
      <label class="tiny muted">标题</label>
      <input id="editTitle" class="select" style="width:100%;padding:10px" value="${esc(a?.title || "")}" placeholder="请输入文章标题" />
      <label class="tiny muted">正文</label>
      <textarea id="editContent" class="select" style="width:100%;min-height:220px;padding:10px;resize:vertical" placeholder="请输入文章正文">${esc(a?.content || "")}</textarea>
      <label class="tiny muted">标签（逗号分隔）</label>
      <input id="editTags" class="select" style="width:100%;padding:10px" value="${esc(tags)}" placeholder="例如：品牌, 纯牛奶, FAQ" />
      <label class="tiny muted">状态</label>
      <select id="editStatus" class="select" style="width:100%;padding:10px">
        <option value="1" ${a?.status === 1 ? "selected" : ""}>待发布</option>
        <option value="3" ${a?.status === 3 ? "selected" : ""}>已追踪</option>
      </select>
      <div style="display:flex;justify-content:flex-end;gap:8px;margin-top:6px">
        <button class="btn" onclick="closeDrawer()">取消</button>
        <button class="btn primary" onclick="saveArticle('${a?.id || ""}')">保存文章</button>
      </div>
    </div>`);
}

async function saveArticle(id) {
  const title = $("#editTitle").value.trim();
  if (!title) return toast("请填写文章标题");
  const payload = {
    title,
    content: $("#editContent").value,
    tags: $("#editTags").value.split(",").map((x) => x.trim()).filter(Boolean),
    status: Number($("#editStatus").value),
  };
  if (id) {
    await api(`/api/articles/${id}`, { method: "PATCH", body: JSON.stringify(payload) });
  } else {
    await api("/api/articles", { method: "POST", body: JSON.stringify({ brand_id: BRAND_ID, ...payload }) });
  }
  closeDrawer();
  toast("文章已保存");
  await renderArticles();
  if (state.artTrack && state.artTrack.open && state.artTrack.id === (id || state.artTrack.id)) artTrackLoad();
}

/* ---------------- materials ---------------- */
async function renderMaterials() {
  const d = await api(`/api/materials?brand_id=${BRAND_ID}`);
  const rows = d.list.map((m) => [
    `<div class="prompt-main">${esc(m.title)}</div><div class="prompt-sub">${m.is_dir === 1 ? "目录" : "文件"} · ${shortDate(m.updated_at)}</div>`,
    m.parse_status === 1 ? '<span class="tag green">已解析</span>' : '<span class="tag amber">待解析</span>',
    `<span class="faint">${m.content ? "已提取正文" : "仅文件"}</span>`,
    `<button class="btn" onclick="toast('预览功能为演示占位')">预览</button>`,
  ]);
  $("#page").innerHTML = `
    ${pageHead("素材库", "上传品牌资料作为 AI 生文的知识库，建议上传品牌介绍、产品文档、行业报告等",
      `<button class="btn" onclick="toast('上传功能为演示占位')">上传文件</button><button class="btn primary" onclick="toast('新建文件夹功能为演示占位')">新建文件夹</button>`)}
    <div class="grid g3">
      <div class="card"><div class="kpi-label">素材总数</div><div class="kpi-value">${d.total}</div></div>
      <div class="card"><div class="kpi-label">已解析</div><div class="kpi-value">${d.list.filter((x) => x.parse_status === 1).length}</div></div>
      <div class="card"><div class="kpi-label">待解析</div><div class="kpi-value">${d.list.filter((x) => x.parse_status !== 1).length}</div></div>
    </div>
    <div class="card mt">
      <div class="section-head"><h3>根目录</h3><span class="hint">${d.total} 个文件</span></div>
      ${table(["文件名", "解析状态", "内容", "操作"], rows)}
    </div>`;
}

/* ---------------- products ---------------- */
async function renderProducts() {
  const [flow, cards] = await Promise.all([
    api(`/api/products/flow?brand_id=${BRAND_ID}`),
    api(`/api/product-cards?brand_id=${BRAND_ID}`),
  ]);
  state.cache.flow = flow;
  state.cache.cards = cards.list;
  const node = (x, cls, col) => `<div class="flow-node ${cls}" data-flow-col="${col}" data-flow-value="${x.value}">
    <b>${esc(x.label)}</b><span>${esc(x.sub || "")}</span>
    <div class="flow-bar"><i style="width:${Math.min(100, x.value / Math.max(...x.max, 1) * 100)}%"></i></div>
  </div>`;
  const groups = flow.groups.map((g) => ({ label: g.name, sub: `${g.count} 条提问 · ${g.card_count} 张卡`, value: g.count, max: flow.groups.map((x) => x.count) }));
  const types = flow.card_types.map((t) => ({ label: t.name, sub: `${t.count} 张`, value: t.count, max: flow.card_types.map((x) => x.count), cls: t.type }));
  const products = flow.products.slice(0, 6).map((p) => ({ label: p.name, sub: `${p.brand_name} · 覆盖 ${p.exposure} 个提问`, value: p.exposure, max: flow.products.map((x) => x.exposure), cls: p.type }));
  const stores = flow.stores.map((s) => ({ label: s.name, sub: `覆盖 ${s.exposure} 个提问`, value: s.exposure, max: flow.stores.map((x) => x.exposure) }));
  const cardRows = (state.productFilter === "all" ? cards.list : cards.list.filter((x) => x.card_type === state.productFilter)).map((x) => [
    x.position, `<div class="prompt-main">${esc(x.product_name)}</div><div class="prompt-sub">${esc(x.brand_name)} · ${esc(x.shop_name)}</div>`,
    `¥${num(x.price)}`, x.card_type === "own" ? '<span class="tag green">本品牌</span>' : '<span class="tag amber">竞品</span>', x.exposure_count,
  ]);
  const snapAt = flow.summary.snapshot_at ? String(flow.summary.snapshot_at).slice(0, 16).replace("T", " ") : "—";
  $("#page").innerHTML = `
    ${pageHead("商品 GEO", "洞察提问分组、商品卡、商品到店铺的曝光流向",
      `<button class="btn" onclick="toast('商品卡能力需套餐开通')">商品卡配置</button>`)}
    <div class="grid g4">
      <div class="card"><div class="kpi-label">商品卡数量</div><div class="kpi-value">${flow.summary.card_count}</div><div class="kpi-foot">本品牌 ${flow.summary.own_count} · 竞品 ${flow.summary.other_count}</div></div>
      <div class="card"><div class="kpi-label">本品牌商品卡占比</div><div class="kpi-value">${pct(flow.summary.own_share)}</div><div class="kpi-foot">覆盖提问 ${flow.summary.own_exposure}</div></div>
      <div class="card"><div class="kpi-label">商品平均排名</div><div class="kpi-value">${num(flow.summary.avg_position)}</div><div class="kpi-foot">数值越小越靠前</div></div>
      <div class="card"><div class="kpi-label">触达店铺数</div><div class="kpi-value">${flow.summary.reach_stores}</div><div class="kpi-foot">竞品覆盖 ${flow.summary.other_exposure}</div></div>
    </div>
    <div class="card mt" style="padding:10px 14px">
      <span class="hint">商品卡数据来自采集快照（${snapAt}），代表该时点的卡位状态，非逐次曝光累计。</span>
    </div>
    <div class="card mt">
      <div class="section-head"><h3>曝光流向</h3><span class="hint">提问分组 → 商品卡 → 商品 → 店铺</span></div>
      <div class="flow-board" id="flowBoard">
        <svg class="flow-svg"></svg>
        <div class="flow-col"><div class="flow-col-title"><span>提问分组</span><span>${flow.groups.length}</span></div>${groups.map((x) => node(x, "", 0)).join("")}</div>
        <div class="flow-col"><div class="flow-col-title"><span>商品卡</span><span>${flow.card_types.length}</span></div>${types.map((x) => node(x, x.cls, 1)).join("")}</div>
        <div class="flow-col"><div class="flow-col-title"><span>商品</span><span>${flow.products.length}</span></div>${products.map((x) => node(x, x.cls, 2)).join("")}</div>
        <div class="flow-col"><div class="flow-col-title"><span>店铺</span><span>${flow.stores.length}</span></div>${stores.map((x) => node(x, "", 3)).join("")}</div>
      </div>
      <div class="flow-legend"><span><i style="background:#93c5fd"></i>本品牌</span><span><i style="background:#fcd34d"></i>竞品</span><span><i style="background:#e2e8f0"></i>不含商品卡</span></div>
    </div>
    <div class="card mt">
      <div class="section-head"><h3>商品卡明细</h3>
        <div><button class="filter-chip ${state.productFilter === "all" ? "active" : ""}" onclick="setProductFilter('all', this)">全部</button>
        <button class="filter-chip ${state.productFilter === "own" ? "active" : ""}" onclick="setProductFilter('own', this)">本品牌</button>
        <button class="filter-chip ${state.productFilter === "other" ? "active" : ""}" onclick="setProductFilter('other', this)">竞品</button></div>
      </div>
      ${table(["位置", "商品", "价格", "归属", "曝光"], cardRows)}
    </div>
    <div class="grid g2 mt">
      <div class="card"><div class="section-head"><h3>同框竞品</h3><span class="hint">与当前商品同框出现</span></div>
        ${table(["竞品商品", "品牌", "位置", "曝光"], flow.competitor_products.map((x) => [esc(x.name), esc(x.brand_name), x.position, x.exposure]), { className: "mini-table", empty: "暂无同框竞品" })}
      </div>
      <div class="card"><div class="section-head"><h3>商品卡类型分布</h3><span class="hint">全周期</span></div>
        ${barList(flow.card_types.map((x) => ({ label: x.name, value: x.count, display: `${x.count}`, cls: x.type === "own" ? "" : x.type === "other" ? "amber" : "" })))}
      </div>
    </div>`;
  setTimeout(drawFlowLines, 60);
}

function setProductFilter(v, el) {
  state.productFilter = v;
  renderProducts();
}

function drawFlowLines() {
  const board = $("#flowBoard");
  if (!board) return;
  const svg = board.querySelector(".flow-svg");
  const br = board.getBoundingClientRect();
  const nodes = $$(".flow-node", board);
  const cols = [0, 1, 2, 3].map((c) => nodes.filter((n) => Number(n.dataset.flowCol) === c));
  let paths = "";
  for (let c = 0; c < 3; c++) {
    const src = cols[c], dst = cols[c + 1];
    src.forEach((s) => {
      const sr = s.getBoundingClientRect();
      const x1 = sr.right - br.left, y1 = sr.top - br.top + sr.height / 2;
      dst.forEach((t) => {
        const tr = t.getBoundingClientRect();
        const x2 = tr.left - br.left, y2 = tr.top - br.top + tr.height / 2;
        const mid = (x1 + x2) / 2;
        paths += `<path d="M ${x1},${y1} C ${mid},${y1} ${mid},${y2} ${x2},${y2}" fill="none" stroke="#93c5fd" stroke-width="1.2" opacity="0.28"></path>`;
      });
    });
  }
  svg.setAttribute("viewBox", `0 0 ${board.clientWidth} ${board.clientHeight}`);
  svg.innerHTML = paths;
}

/* ---------------- team / billing / settings ---------------- */
async function renderTeam() {
  const d = await api("/api/team/overview");
  const rows = d.brands.map((b) => [
    `<b>${esc(b.brand_name)}</b>`, pct(b.exposure), num(b.avg_rank), num(b.score), b.prompt_count, b.answer_count, b.issue_count,
    `<button class="btn" onclick="navigate('overview')">详情</button>`,
  ]);
  $("#page").innerHTML = `
    ${pageHead("团队视图", "汇总团队内各品牌的提问、文章与排名表现")}
    <div class="grid g4">
      <div class="card"><div class="kpi-label">品牌数</div><div class="kpi-value">${d.summary.brand_count}</div></div>
      <div class="card"><div class="kpi-label">提问数</div><div class="kpi-value">${d.summary.prompt_count}</div></div>
      <div class="card"><div class="kpi-label">回答样本</div><div class="kpi-value">${d.summary.answer_count}</div></div>
      <div class="card"><div class="kpi-label">未关闭问题</div><div class="kpi-value">${d.summary.open_issue_count}</div></div>
    </div>
    <div class="card mt"><div class="section-head"><h3>品牌维度</h3><span class="hint">共 ${d.summary.brand_count} 个品牌</span></div>
      ${table(["品牌", "提及率", "平均排名", "曝光分数", "提问数", "回答数", "问题", "操作"], rows)}
    </div>`;
}

async function renderBilling() {
  const d = await api("/api/billing");
  const p = d.plan || {}, s = d.subscription || {}, c = d.credit || {};
  const quotas = (p.quotas || []).map((q) => [esc(q.quota_type), q.quota_limit < 0 ? "不限" : q.quota_limit]);
  $("#page").innerHTML = `
    ${pageHead("计量中心", "套餐、积分与资源配额", `<button class="btn primary" onclick="toast('升级功能为演示占位')">升级套餐</button>`)}
    <div class="grid g3">
      <div class="card"><div class="kpi-label">当前套餐</div><div class="kpi-value small">${esc(s.plan_name || p.name || "-")}</div><div class="kpi-foot">${esc(p.description || "")}</div></div>
      <div class="card"><div class="kpi-label">积分已用</div><div class="kpi-value">${s.credit_used ?? 0}</div><div class="kpi-foot">总额 ${s.credit_total ?? 0} · 剩余 ${(s.credit_total ?? 0) - (s.credit_used ?? 0)}</div></div>
      <div class="card"><div class="kpi-label">到期时间</div><div class="kpi-value small">${shortDate(s.expired_at)}</div><div class="kpi-foot">续费后恢复数据采集</div></div>
    </div>
    <div class="card mt"><div class="section-head"><h3>资源配额</h3><span class="hint">${esc(p.name || "")}</span></div>
      ${table(["配额", "上限"], quotas)}
    </div>`;
}

async function renderSettingsBrands() {
  const [list, d] = await Promise.all([api("/api/brands"), api(`/api/brands/${BRAND_ID}`)]);
  $("#page").innerHTML = `
    ${pageHead("品牌管理", PORTAL_ME ? "查看品牌信息与竞品" : "新增、切换与管理监控品牌", PORTAL_ME ? "" : `<button class="btn primary" onclick="addBrand()">＋ 新增品牌</button>`)}
    <div class="card">
      <div class="section-head"><h3>全部品牌</h3><span class="hint">${list.total} 个</span></div>
      ${table(["品牌", "别名", "竞品数", "状态", "操作"], list.list.map((b) => [
        `<span style="display:inline-flex;align-items:center;gap:8px">
          <span style="width:24px;height:24px;border-radius:7px;background:#eef2ff;color:#4f6ef7;display:grid;place-items:center;font-weight:700;font-size:12px">${esc(b.brand_name.slice(0, 1))}</span>
          <b>${esc(b.brand_name)}</b>
        </span>`,
        esc(b.alias || "-"),
        b.competitors.length,
        b.id === BRAND_ID ? '<span class="tag green">当前使用</span>' : '<span class="tag">未选中</span>',
        (b.id === BRAND_ID ? "" : `<button class="btn" style="padding:4px 10px;font-size:12px;margin-right:6px" onclick="useBrand('${b.id}')">使用</button>`)
          + (PORTAL_ME ? "" : `<button class="btn" style="padding:4px 10px;font-size:12px;margin-right:6px" onclick="editBrandDialog('${b.id}')">编辑</button>`
          + `<button class="btn" style="padding:4px 10px;font-size:12px;color:#dc2626" onclick="deleteBrand('${b.id}','${esc(b.brand_name).replace(/'/g, "&#39;")}')">删除</button>`),
      ]), { empty: "暂无品牌，点击右上角新增" })}
    </div>
    <div class="grid g2 mt">
      <div class="card">
        <div class="section-head"><h3>${esc(d.brand_name)} · 详情</h3><span class="tag blue">${esc(d.default_language)}</span></div>
        <div class="metric-row"><span>品牌别名</span><b>${esc(d.alias)}</b></div>
        <div class="metric-row"><span>官网</span><span class="mono">${esc((d.website || []).join(", "))}</span></div>
        <div class="metric-row"><span>品牌状态</span><b>监控中</b></div>
        <p class="muted" style="line-height:1.8;font-size:12px">${esc(d.description)}</p>
      </div>
      <div class="card"><div class="section-head"><h3>竞品列表</h3><span class="hint">${d.competitors.length} 个</span></div>
        ${table(["竞品", "别名", "官网"], d.competitors.map((c) => [esc(c.name), esc(c.alias || "-"), `<span class="mono">${esc(c.website || "-")}</span>`]))}
      </div>
    </div>
    <div class="card mt"><div class="section-head"><h3>监测平台</h3><span class="hint">每日采集</span></div>
      ${table(["平台", "状态", "频率", "关联提问"], d.platform_configs.map((x) => [
        platformName(x.platform_code), x.enabled ? '<span class="tag green">启用</span>' : '<span class="tag">停用</span>',
        `${x.frequency_count} 次/${x.frequency_unit}`, x.associated_prompt_count,
      ]))}
    </div>`;
}

async function editBrandDialog(brandId) {
  const list = await api("/api/brands");
  const b = list.list.find((x) => x.id === brandId);
  if (!b) return;
  const v = await uiForm([
    { key: "name", label: "品牌名称", required: true, value: b.brand_name },
    { key: "alias", label: "品牌别名（逗号分隔）", value: b.alias || "" },
    { key: "desc", label: "品牌简介", value: b.description || "" },
  ], { title: `编辑品牌「${b.brand_name}」` });
  if (!v) return;
  try {
    await adminApi(`/brands/${brandId}`, { method: "PATCH", body: JSON.stringify({ brand_name: v.name, alias: v.alias, description: v.desc }) });
    toast("品牌已更新");
    renderSettingsBrands();
    loadMeta();
  } catch (e) {
    toast(`更新失败：${e.message}`);
  }
}

async function renderSettingsModels() {
  const [d, meta] = await Promise.all([api(`/api/brands/${BRAND_ID}`), api("/api/meta")]);
  const cfg = new Map(d.platform_configs.map((x) => [x.platform_code, x]));
  $("#page").innerHTML = `
    ${pageHead("大模型监控配置", "选择需要监测的 AI 平台与监测频率")}
    <div class="card">
      <div class="section-head"><h3>平台能力</h3><span class="hint">国内 / 国外 · 点击操作列可启停</span></div>
      ${table(["平台", "市场", "联网", "引用", "商品卡", "监测频率", "状态", "操作"], (meta.platforms || []).map((p) => {
        const c = cfg.get(p.code);
        return [
          esc(p.name), p.market_group === "domestic" ? "国内" : "国外",
          p.capabilities?.web_search ? "✓" : "-", p.capabilities?.citation ? "✓" : "-", p.capabilities?.product_card ? "✓" : "-",
          c ? `${c.frequency_count} 次/${c.frequency_unit}` : "未配置",
          c?.enabled ? '<span class="tag green">启用</span>' : '<span class="tag">未启用</span>',
          c ? (PORTAL_ME ? (c.enabled ? '<span class="tag green">启用</span>' : '<span class="tag">停用</span>') : `<button class="btn" style="padding:4px 10px;font-size:12px" onclick="togglePlatform('${BRAND_ID}','${p.code}',${c.enabled ? "false" : "true"})">${c.enabled ? "停用" : "启用"}</button>`) : "-",
        ];
      }))}
    </div>`;
}

async function renderSettingsAudit() {
  const d = await api("/api/audit");
  $("#page").innerHTML = `
    ${pageHead("团队日志", "追踪人工、AI 与 API 的关键操作", `<button class="btn" onclick="toast('导出日志任务已创建')">导出日志</button>`)}
    <div class="card">${table(["时间", "操作人", "动作", "对象", "对象 ID", "IP"], d.list.map((x) => [
      esc(String(x.created_at || "").replace("T", " ").slice(0, 19)), esc(x.user_name), esc(x.action),
      esc(x.target_type), `<span class="mono">${esc(x.target_id)}</span>`, esc(x.ip),
    ]))}</div>`;
}

/* ---------------- agent ---------------- */
async function renderAgent() {
  const team = state.team || await api("/api/team/overview");
  const overview = state.cache.overview || await api(`/api/dashboard/overview?brand_id=${BRAND_ID}&days=14`);
  $("#page").innerHTML = `
    ${pageHead("GEO 分析助手", "与 AI 对话分析品牌 GEO 表现，生成报告与洞察建议")}
    <div class="agent-layout">
      <div class="card chat-card">
        <div class="section-head"><h3>GEO 分析助手</h3><span class="pill">BETA</span></div>
        <div class="chat-log" id="chatLog">
          <div class="msg agent">你好，我是 GEO 分析助手。可以帮你分析当前品牌的 GEO 表现、竞品差距、引用信源和优化方向。</div>
        </div>
        <div class="chat-input">
          <input id="agentInput" placeholder="例如：帮我分析当前品牌近一周的 GEO 表现" onkeydown="if(event.key==='Enter') agentSend()" />
          <button class="btn primary" onclick="agentSend()">发送</button>
        </div>
      </div>
      <div class="card">
        <div class="section-head"><h3>推荐提问</h3><span class="hint">基于当前数据</span></div>
        <div class="suggest">
          <button onclick="agentAsk('当前品牌表现如何？')">当前品牌表现如何？</button>
          <button onclick="agentAsk('竞品谁最强？')">竞品谁最强？</button>
          <button onclick="agentAsk('有哪些风险？')">有哪些风险？</button>
          <button onclick="agentAsk('推荐优化方向')">推荐优化方向</button>
          <button onclick="agentAsk('引用信源结构怎么样？')">引用信源结构怎么样？</button>
        </div>
        <div class="section-head mt"><h3>数据摘要</h3></div>
        <div class="metric-row"><span>品牌</span><b>${esc(state.meta?.brand?.brand_name || "-")}</b></div>
        <div class="metric-row"><span>提及率</span><b>${pct(overview.kpi.exposure)}</b></div>
        <div class="metric-row"><span>平均排名</span><b>${num(overview.kpi.avg_rank)}</b></div>
        <div class="metric-row"><span>曝光分数</span><b>${num(overview.kpi.score)}</b></div>
        <div class="metric-row"><span>团队品牌数</span><b>${team.summary.brand_count}</b></div>
      </div>
    </div>`;
}

function agentAsk(text) {
  const input = $("#agentInput");
  input.value = text;
  agentSend();
}

async function agentSend() {
  const input = $("#agentInput");
  const text = input.value.trim();
  if (!text) return;
  input.value = "";
  const log = $("#chatLog");
  log.insertAdjacentHTML("beforeend", `<div class="msg user">${esc(text)}</div>`);
  const d = state.cache.overview || await api(`/api/dashboard/overview?brand_id=${BRAND_ID}&days=14`);
  let reply = "";
  if (text.includes("表现") || text.includes("如何")) {
    reply = `${esc(state.meta?.brand?.brand_name || "当前品牌")}品牌提及率 ${pct(d.kpi.exposure)}，平均排名 ${num(d.kpi.avg_rank)}，曝光效果分数 ${num(d.kpi.score)}。竞品中伊利提及率 ${pct(d.competitors[1]?.exposure)}，光明 ${pct(d.competitors[2]?.exposure)}。建议优先补齐低提及率提问的内容与信源。`;
  } else if (text.includes("竞品") || text.includes("最强")) {
    const sorted = [...d.competitors].sort((a, b) => b.score - a.score);
    reply = `按曝光效果分数排序：${sorted.map((c, i) => `${i + 1}. ${c.competitor_name}（${num(c.score)} 分，提及率 ${pct(c.exposure)}）`).join("；")}。当前第一名为 ${sorted[0]?.competitor_name}。`;
  } else if (text.includes("风险") || text.includes("问题")) {
    reply = `当前未关闭问题 ${Object.values(d.issue_counts || {}).reduce((a, b) => a + Number(b || 0), 0)} 个，主要集中在提及率下滑、竞品反超和自有信源不足。建议进入问题中心逐条处理并复测。`;
  } else if (text.includes("优化") || text.includes("方向")) {
    reply = `建议从三处入手：1）优先优化提及率低于 40% 的提问；2）补充知乎、抖音等高频引用域名的自有内容；3）对高引用文章做结构化改写（结论先行、数据引用、FAQ），发布后持续复测。`;
  } else if (text.includes("信源") || text.includes("引用")) {
    reply = `当前引用域名前五为：${d.domains.slice(0, 5).map((x) => `${x.domain}（${x.count} 次）`).join("、")}。其中自有信源占比偏低，建议增加官网、公众号与品牌白皮书在回答中的可引用性。`;
  } else {
    reply = `我可以基于当前工作空间的数据回答品牌表现、竞品差距、引用信源、问题风险和优化方向。你可以试试左侧的推荐提问。`;
  }
  setTimeout(() => {
    log.insertAdjacentHTML("beforeend", `<div class="msg agent">${esc(reply)}</div>`);
    log.scrollTop = log.scrollHeight;
  }, 350);
}

/* ---------------- drawer ---------------- */
function ensureDrawer() {
  if ($("#drawerMask")) return;
  document.body.insertAdjacentHTML("beforeend", `
    <div class="drawer-mask" id="drawerMask" onclick="closeDrawer()"></div>
    <aside class="drawer" id="drawer">
      <div class="drawer-head"><h3 id="drawerTitle"></h3><button class="drawer-close" onclick="closeDrawer()">×</button></div>
      <div class="drawer-body" id="drawerBody"></div>
    </aside>`);
}

function openDrawer(title, body) {
  ensureDrawer();
  $("#drawerTitle").textContent = title;
  $("#drawerBody").innerHTML = body;
  $("#drawerMask").classList.add("show");
  $("#drawer").classList.add("show");
}

function closeDrawer() {
  $("#drawerMask")?.classList.remove("show");
  $("#drawer")?.classList.remove("show");
}

/* ---------------- 门户登录（/app 需登录才能看数据） ---------------- */
let PORTAL_ME = null;

function showPortalLogin(msg) {
  const box = document.getElementById("portalLogin");
  if (box) box.classList.remove("hide");
  const shell = document.getElementById("shell");
  if (shell) shell.style.display = "none";
  const u = document.getElementById("qdUser");
  if (u) u.style.display = "none";
  const err = document.getElementById("plErr");
  if (err) err.textContent = msg || "";
}

async function portalFetchMe() {
  try {
    const res = await fetch(withAppRoot("/api/portal/auth/me"), { credentials: "same-origin" });
    if (!res.ok) return null;
    const d = await res.json();
    return d.user || null;
  } catch (e) {
    return null;
  }
}

async function startPortal(me) {
  PORTAL_ME = me;
  const login = document.getElementById("portalLogin");
  if (login) login.classList.add("hide");
  const shell = document.getElementById("shell");
  if (shell) shell.style.display = "";
  const u = document.getElementById("qdUser");
  if (u) {
    u.style.display = "flex";
    document.getElementById("qdUserName").textContent = me.display_name || me.username;
  }
  // 本地记住的品牌不在授权范围内时，回落到第一个授权品牌
  const allowed = me.brand_ids || [];
  if (allowed.length && !allowed.includes(BRAND_ID)) {
    BRAND_ID = allowed[0];
    localStorage.setItem("ab_brand_id", BRAND_ID);
  }
  await loadMeta();
  await renderRoute();
}

async function portalLogin() {
  const userEl = document.getElementById("plUser");
  const passEl = document.getElementById("plPass");
  const err = document.getElementById("plErr");
  const btn = document.getElementById("plBtn");
  const username = (userEl.value || "").trim();
  const password = passEl.value || "";
  err.textContent = "";
  if (!username || !password) { err.textContent = "请输入用户名和密码"; return; }
  btn.disabled = true;
  btn.textContent = "登录中…";
  try {
    const res = await fetch(withAppRoot("/api/portal/auth/login"), {
      method: "POST",
      credentials: "same-origin",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify({ username, password }),
    });
    const d = await res.json().catch(() => ({}));
    if (!res.ok) { err.textContent = d.detail || "登录失败"; return; }
    passEl.value = "";
    await startPortal(d.user);
    const ok = d.user && (d.user.brands || []).length;
    if (!ok) toast("登录成功，但该账号还没有分配可查看的品牌");
  } catch (e) {
    err.textContent = "网络异常，请稍后重试";
  } finally {
    btn.disabled = false;
    btn.textContent = "登 录";
  }
}

async function portalLogout() {
  try {
    await fetch(withAppRoot("/api/portal/auth/logout"), { method: "POST", credentials: "same-origin" });
  } catch (e) { /* 忽略网络错误，直接刷新回登录层 */ }
  location.reload();
}

/* ---------------- init ---------------- */
window.addEventListener("hashchange", renderRoute);
window.addEventListener("resize", () => {
  if (state.route === "products") drawFlowLines();
});
document.addEventListener("DOMContentLoaded", async () => {
  ensureDrawer();
  $$(".nav-item").forEach((el) => el.addEventListener("click", () => navGo(el.dataset.route)));
  document.getElementById("plPass")?.addEventListener("keydown", (e) => { if (e.key === "Enter") portalLogin(); });
  document.getElementById("plUser")?.addEventListener("keydown", (e) => {
    if (e.key === "Enter") document.getElementById("plPass").focus();
  });
  const me = await portalFetchMe();
  if (!me) { showPortalLogin(); return; }
  await startPortal(me);
});

/* ---------------- 域名详情抽屉（概览 · 引用域名排行榜点行弹出） ---------------- */
let dwState = { domain: null, platform: "", search: "", ownOnly: false, data: null };
const DW_COLORS = ["#4f6ef7", "#16a34a", "#f59e0b", "#ef4444", "#a855f7", "#2dbfa8", "#e879a0", "#64748b"];

function dwColor(domain) {
  let h = 0;
  for (const ch of String(domain)) h = (h * 31 + ch.charCodeAt(0)) >>> 0;
  return DW_COLORS[h % DW_COLORS.length];
}

function dwClose() {
  document.querySelectorAll(".dw-mask, .dw").forEach((e) => e.remove());
  dwState = { domain: null, platform: "", search: "", ownOnly: false, data: null };
}

async function dwOpen(domain) {
  dwState = { domain, platform: dwState.platform === domain ? "" : "", search: "", ownOnly: false, data: null };
  const mask = document.createElement("div");
  mask.className = "dw-mask";
  mask.onclick = dwClose;
  const box = document.createElement("div");
  box.className = "dw";
  box.innerHTML = `<div class="dw-body"><div class="empty">加载中…</div></div>`;
  document.body.append(mask, box);
  document.addEventListener("keydown", dwEscClose);
  try {
    await dwLoad();
  } catch (e) {
    box.innerHTML = `<div class="dw-head"><div class="dw-top"><div class="dw-titles"><div class="dw-title">${esc(domain)}</div></div><div class="dw-actions"><button class="dw-x" onclick="dwClose()">×</button></div></div></div><div class="dw-body"><div class="empty">加载失败：${esc(e.message)}</div></div>`;
  }
}

function dwEscClose(e) { if (e.key === "Escape") dwClose(); }

async function dwLoad() {
  const box = document.querySelector(".dw");
  if (!box || !dwState.domain) return;
  const p = dwState.platform ? `&platform=${encodeURIComponent(dwState.platform)}` : "";
  const d = await api(`/api/domains/detail?brand_id=${BRAND_ID}&domain=${encodeURIComponent(dwState.domain)}&days=30${p}`);
  dwState.data = d;
  box.innerHTML = dwHtml(d);
  dwRenderArticles();
  bindChartHover("dwTrendWrap", window.__dwTrend); // 引用趋势悬停十字线 + 浮层
}

function dwTab(code) {
  dwState.platform = code;
  dwLoad();
}

function dwFilteredArticles() {
  const d = dwState.data;
  if (!d) return [];
  const kw = dwState.search.trim().toLowerCase();
  return (d.articles || []).filter((a) =>
    (!dwState.ownOnly || a.own) &&
    (!kw || (a.title || "").toLowerCase().includes(kw) || (a.url || "").toLowerCase().includes(kw)));
}

function dwArtSearch(v) { dwState.search = v; dwRenderArticles(); }

function dwOwnToggle(el) {
  dwState.ownOnly = !dwState.ownOnly;
  el.classList.toggle("on", dwState.ownOnly);
  dwRenderArticles();
}

function dwRenderArticles() {
  const wrap = document.getElementById("dwArtList");
  if (!wrap) return;
  const list = dwFilteredArticles();
  wrap.innerHTML = !list.length
    ? `<div class="empty">${dwState.search || dwState.ownOnly ? "没有匹配的文章" : "暂无数据"}</div>`
    : list.map((a, i) => `
      <div class="dw-art">
        <span class="no">${i + 1}</span>
        <div class="tt">
          ${a.url ? `<a href="${esc(a.url)}" target="_blank" rel="noopener">${esc(a.title || a.url)}</a>` : esc(a.title || "(无标题)")}
          <div class="meta"><span class="tag ${a.own ? "blue" : ""}">${a.own ? "我的文章" : "外链文章"}</span></div>
        </div>
        <div class="cnt-col"><div class="n">${a.count}</div><div class="l">引用次数</div></div>
      </div>`).join("");
  const head = document.getElementById("dwArtCount");
  if (head) head.textContent = `共 ${list.length} 篇`;
}

function dwGenArticle() {
  dwClose();
  location.hash = "#/articles";
}

function dwRecords() {
  dwClose();
  location.hash = "#/records";
}

function dwHtml(d) {
  const site = d.site_name || d.domain;
  const color = dwColor(d.domain);
  const fav = site.slice(0, 1).toUpperCase();
  const total = d.total || 0;

  const tabs = [`<button class="dw-tab ${dwState.platform === "" ? "active" : ""}" onclick="dwTab('')">全部 <span class="cnt">${d.platforms.reduce((s, x) => s + x.total, 0)}</span></button>`]
    .concat(d.platforms.map((p) => `
      <button class="dw-tab ${dwState.platform === p.code ? "active" : ""}" onclick="dwTab('${esc(p.code)}')">
        <i style="width:7px;height:7px;border-radius:50%;background:${dwColor(p.code)};display:inline-block"></i>
        ${esc(p.name)} <span class="cnt">${p.total}</span>
      </button>`)).join("");

  // 用户创作块：该域名下"我的引用"为 0 时空状态；>0 展示我的文章
  const ownArts = (d.articles || []).filter((a) => a.own);
  const creation = d.own_total > 0
    ? `<div class="dw-card">
        <h4>用户创作</h4>
        <div class="tiny faint" style="margin-bottom:8px">你在该域名发布的内容被 AI 引用 <b style="color:var(--ink)">${d.own_total}</b> 次（占全部引用 ${d.own_ratio}%）</div>
        ${ownArts.slice(0, 5).map((a) => `
          <div class="dw-art">
            <div class="tt">${a.url ? `<a href="${esc(a.url)}" target="_blank" rel="noopener">${esc(a.title || a.url)}</a>` : esc(a.title || "(无标题)")}
              <div class="meta"><span class="tag blue">我的文章</span></div></div>
            <div class="cnt-col"><div class="n">${a.count}</div><div class="l">引用次数</div></div>
          </div>`).join("")}
      </div>`
    : `<div class="dw-card"><div class="dw-empty">
        <div class="ico">💡</div>
        <p>你在该域名暂无文章</p>
        <div class="sub">该域名已有 ${d.article_count} 篇文章 AI 引用 ${total} 次，其中 0 次发布文章带来的引用占比 ${d.own_ratio || 0}%。<br>发布你的文章到该域名，抢回品牌曝光。</div>
        <button class="btn primary" style="margin-top:10px" onclick="dwGenArticle()">✍️ 去生成文章</button>
      </div></div>`;

  // 引用趋势：全部 vs 我的（我的恒为绿色实线）；带悬停十字线 + 浮层
  const tl = (d.trend || []).map((x) => x.date.slice(5));
  const dwSeries = [
    { name: "全部引用次数", color: "#4f6ef7", values: d.trend.map((x) => x.total), fmt: (v) => num(v, 0) },
    { name: "我的引用次数", color: "#16a34a", values: d.trend.map((x) => x.own), fmt: (v) => num(v, 0) },
  ];
  window.__dwTrend = { labels: tl, dates: (d.trend || []).map((x) => x.date), series: dwSeries };
  const trendChart = !tl.length
    ? `<div class="empty">暂无引用数据</div>`
    : `<div class="trend-wrap" id="dwTrendWrap">
        ${lineChart(tl, dwSeries, { area: false, height: 190, tick: (v) => num(v, 0), crosshair: true })}
        <div class="trend-tip" id="dwTrendTip"></div>
      </div>`;

  const maxPlat = Math.max(...d.platforms.map((x) => x.total), 1);
  const platRows = !d.platforms.length
    ? `<div class="empty">暂无数据</div>`
    : d.platforms.map((p) => `
        <div class="dw-plat">
          <span style="width:76px;overflow:hidden;text-overflow:ellipsis;white-space:nowrap">${esc(p.name)}</span>
          <span class="bar"><i style="width:${Math.round(p.total / maxPlat * 100)}%"></i></span>
          <span class="num">${p.own ? `${p.own} 我的 / ` : ""}${p.total} 次</span>
        </div>`).join("");

  return `
    <div class="dw-head">
      <div class="dw-top">
        <span class="dw-fav" style="background:${color}">${esc(fav)}</span>
        <div class="dw-titles">
          <div class="dw-title">${esc(site)} <span class="dw-domain">${esc(d.domain)}</span>${d.own_total > 0 ? `<span class="tag blue">有我的文章</span>` : ""}</div>
        </div>
        <div class="dw-actions">
          <button class="btn" onclick="dwRecords()">查看回答记录</button>
          <button class="dw-x" onclick="dwClose()">×</button>
        </div>
      </div>
      <div class="dw-range">时间范围：${d.range[0]} ~ ${d.range[1]}（近 ${d.days} 天 · 累计引用 ${total} 次，其中我的引用 ${d.own_total} 次）</div>
    </div>
    <div class="dw-body">
      <div class="dw-tabs">${tabs}</div>
      ${creation}
      <div class="dw-grid2">
        <div class="dw-card" style="margin-bottom:0">
          <h4>引用趋势 <span class="tiny faint" style="font-weight:400;margin-left:6px">🟦 全部引用次数 &nbsp;🟩 我的引用次数</span></h4>
          ${trendChart}
          <div class="dw-foot-hint">「全部引用次数」为该域名下被 AI 回答引用的总次数；「我的引用次数」为你的文章在该域名被引用的次数，两者可能因统计口径不同而有差异。</div>
        </div>
        <div class="dw-card" style="margin-bottom:0">
          <h4>平台分布</h4>
          ${platRows}
          <div class="dw-foot-hint">☐ 你的文章在 ${d.platforms.length} 个平台中被引用 ${d.own_total} 次${d.own_total > 0 ? "" : ` · <span style="color:var(--accent)">在「内容管理」给文章登记发布链接（或发布到品牌官网域名），AI 回答引用该链接后即自动关联</span>`}</div>
        </div>
      </div>
      <div class="dw-card" style="margin-bottom:0">
        <div class="dw-art-head">
          <h4>文章排行</h4>
          <span class="tiny faint" id="dwArtCount"></span>
          <input placeholder="搜索文章" value="${esc(dwState.search)}" oninput="dwArtSearch(this.value)">
          <span class="dw-switch ${dwState.ownOnly ? "on" : ""}" onclick="dwOwnToggle(this)"><i></i>仅看我的</span>
        </div>
        <div id="dwArtList"></div>
      </div>
    </div>`;
}

/* ---------------- 引用域名排行榜 · 查看全部抽屉（概览） ---------------- */
let drState = { search: "", data: null };

function drClose() {
  document.querySelectorAll(".dw-mask, .dw").forEach((e) => e.remove());
  drState = { search: "", data: null };
  document.removeEventListener("keydown", drEscClose);
}

function drEscClose(e) { if (e.key === "Escape") drClose(); }

async function drOpen() {
  drState = { search: "", data: null };
  const mask = document.createElement("div");
  mask.className = "dw-mask";
  mask.onclick = drClose;
  const box = document.createElement("div");
  box.className = "dw dr";
  box.innerHTML = `<div class="dw-body"><div class="empty">加载中…</div></div>`;
  document.body.append(mask, box);
  document.addEventListener("keydown", drEscClose);
  try {
    const d = await api(`/api/domains?brand_id=${BRAND_ID}&days=30&limit=500`);
    drState.data = d;
    box.innerHTML = drHtml(d);
    drRenderList();
  } catch (e) {
    box.innerHTML = `<div class="dw-head"><div class="dw-top"><div class="dw-titles"><div class="dw-title">引用域名排行榜</div></div><div class="dw-actions"><button class="dw-x" onclick="drClose()">×</button></div></div></div><div class="dw-body"><div class="empty">加载失败：${esc(e.message)}</div></div>`;
  }
}

function drHtml(d) {
  return `
    <div class="dw-head">
      <div class="dw-top">
        <span class="dw-fav" style="background:#4f6ef7">
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none"><path d="M6.6 9.4 9.4 6.6M7.2 4.9l1.5-1.5a3.1 3.1 0 0 1 4.4 4.4l-1.5 1.5M8.8 11.1l-1.5 1.5a3.1 3.1 0 0 1-4.4-4.4l1.5-1.5" stroke="#fff" stroke-width="1.3" stroke-linecap="round"/></svg>
        </span>
        <div class="dw-titles"><div class="dw-title">引用域名排行榜</div></div>
        <div class="dw-actions"><button class="dw-x" onclick="drClose()">×</button></div>
      </div>
      <div class="dw-range">${d.range[0]} - ${d.range[1]}（近 ${d.days} 天 · 共 ${d.total} 个域名被引用）</div>
      <div class="tiny faint" style="margin-top:4px">统计时间范围内，各大模型平台回答中被引用的域名排行</div>
    </div>
    <div class="dw-body">
      <input class="dr-search" placeholder="🔍 搜索域名" value="${esc(drState.search)}" oninput="drSearch(this.value)">
      <div id="drList"></div>
      <div class="dr-total" id="drTotal"></div>
    </div>`;
}

function drFiltered() {
  const d = drState.data;
  if (!d) return [];
  const kw = drState.search.trim().toLowerCase();
  return (d.list || []).filter((x) =>
    !kw || (x.domain || "").toLowerCase().includes(kw) || (x.site_name || "").toLowerCase().includes(kw));
}

function drRenderList() {
  const wrap = document.getElementById("drList");
  if (!wrap) return;
  const list = drFiltered();
  wrap.innerHTML = !list.length
    ? `<div class="empty">${drState.search ? "没有匹配的域名" : "暂无数据"}</div>`
    : list.map((x, i) => {
        const color = dwColor(x.domain);
        const rankCls = i === 0 ? "r1" : i === 1 ? "r2" : i === 2 ? "r3" : "";
        const fav = (x.site_name || x.domain).slice(0, 1).toUpperCase();
        return `<div class="dr-row" onclick="drDetail('${esc(x.domain)}')" title="查看该域名的引用详情">
          <span class="dr-rank ${rankCls}">${i + 1}</span>
          <span class="dw-fav dr-fav" style="background:${color}">${esc(fav)}</span>
          <div class="dr-info">
            <div class="dr-nm">${esc(x.site_name || x.domain)}${x.is_own ? ` <span class="tag blue">官网</span>` : ""}</div>
            <div class="dr-dm">${esc(x.domain)}</div>
          </div>
          <span class="tag dr-cross" title="该域名尚未做引用交叉核验">未交叉</span>
          <div style="margin-left:auto;text-align:right;flex:0 0 auto"><div style="font-size:15px;font-weight:650;color:var(--ink)">${x.count}</div><div style="font-size:10.5px;color:var(--faint)">次引用</div></div>
        </div>`;
      }).join("");
  const total = document.getElementById("drTotal");
  if (total) total.textContent = drState.search ? `共匹配 ${list.length} 个域名` : `共 ${list.length} 个域名`;
}

function drSearch(v) { drState.search = v; drRenderList(); }

function drDetail(domain) {
  drClose();
  dwOpen(domain);
}

/* ---------------- 引用文章排行榜 · 查看全部抽屉（概览） ---------------- */
let arState = { search: "", data: null };

function arClose() {
  document.querySelectorAll(".dw-mask, .dw").forEach((e) => e.remove());
  arState = { search: "", data: null };
  document.removeEventListener("keydown", arEscClose);
}

function arEscClose(e) { if (e.key === "Escape") arClose(); }

async function arOpen() {
  arState = { search: "", data: null };
  const mask = document.createElement("div");
  mask.className = "dw-mask";
  mask.onclick = arClose;
  const box = document.createElement("div");
  box.className = "dw dr";
  box.innerHTML = `<div class="dw-body"><div class="empty">加载中…</div></div>`;
  document.body.append(mask, box);
  document.addEventListener("keydown", arEscClose);
  try {
    const d = await api(`/api/articles/rank?brand_id=${BRAND_ID}&days=30&limit=500`);
    arState.data = d;
    box.innerHTML = arHtml(d);
    arRenderList();
  } catch (e) {
    box.innerHTML = `<div class="dw-head"><div class="dw-top"><div class="dw-titles"><div class="dw-title">引用文章排行榜</div></div><div class="dw-actions"><button class="dw-x" onclick="arClose()">×</button></div></div></div><div class="dw-body"><div class="empty">加载失败：${esc(e.message)}</div></div>`;
  }
}

function arHtml(d) {
  return `
    <div class="dw-head">
      <div class="dw-top">
        <span class="dw-fav" style="background:#7c5cf0">
          <svg width="15" height="15" viewBox="0 0 16 16" fill="none"><rect x="2.4" y="1.8" width="11.2" height="12.4" rx="2" stroke="#fff" stroke-width="1.3"/><path d="M5 5h6M5 7.6h6M5 10.2h3.6" stroke="#fff" stroke-width="1.3" stroke-linecap="round"/></svg>
        </span>
        <div class="dw-titles"><div class="dw-title">引用文章排行榜</div></div>
        <div class="dw-actions"><button class="dw-x" onclick="arClose()">×</button></div>
      </div>
      <div class="dw-range">${d.range[0]} - ${d.range[1]}（近 ${d.days} 天 · 共 ${d.total} 篇文章被引用）</div>
      <div class="tiny faint" style="margin-top:4px">统计时间范围内，各大模型平台回答中引用的文章排行</div>
    </div>
    <div class="dw-body">
      <input class="dr-search" placeholder="🔍 搜索文章标题或域名" value="${esc(arState.search)}" oninput="arSearch(this.value)">
      <div class="ar-head"><span style="width:20px"></span><span style="flex:1">文章标题</span><span style="width:56px;text-align:right">引用次数</span></div>
      <div id="arList"></div>
      <div class="dr-total" id="arTotal"></div>
    </div>`;
}

function arFiltered() {
  const d = arState.data;
  if (!d) return [];
  const kw = arState.search.trim().toLowerCase();
  return (d.list || []).filter((x) =>
    !kw || (x.title || "").toLowerCase().includes(kw) || (x.domain || "").toLowerCase().includes(kw) || (x.url || "").toLowerCase().includes(kw));
}

function arRows(list) {
  return list.map((x) => {
    const color = dwColor(x.domain || x.title || "?");
    const fav = (x.domain || x.title || "?").slice(0, 1).toUpperCase();
    // 点击文章标题：关抽屉并进入「内容管理」页（自有文章自动打开详情）；外链图标仍可开原文
    const titleHtml = `<a href="javascript:void(0)" class="ar-tt" title="进入内容管理查看" onclick="arGo('${x.article_id || ""}', this.textContent)">${esc(x.title)}</a>`;
    return `<div class="dr-row ar-row">
      <span class="dr-rank ${x.rank <= 3 ? "r" + x.rank : ""}">${x.rank}</span>
      <span class="dw-fav dr-fav" style="background:${color}">${esc(fav)}</span>
      <div class="dr-info">
        <div class="ar-title">${titleHtml}${x.own ? ` <span class="tag blue">我的文章</span>` : ""}</div>
        ${x.domain ? `<div class="dr-dm">${esc(x.domain)}</div>` : ""}
      </div>
      ${x.url ? `<a class="ar-ext" href="${esc(x.url)}" target="_blank" rel="noopener" title="打开原文"><svg width="13" height="13" viewBox="0 0 16 16" fill="none"><path d="M6.5 3.5H4a1.5 1.5 0 0 0-1.5 1.5v7A1.5 1.5 0 0 0 4 13.5h7A1.5 1.5 0 0 0 12.5 12V9.5M9.5 2.5H13.5V6.5M13.2 2.8 7.8 8.2" stroke="#98a2b3" stroke-width="1.2" stroke-linecap="round"/></svg></a>` : ""}
      <div style="margin-left:auto;text-align:right;flex:0 0 auto"><div style="font-size:15px;font-weight:650;color:var(--ink)">${x.count}</div><div style="font-size:10.5px;color:var(--faint)">次引用</div></div>
    </div>`;
  }).join("");
}

// 点文章：关抽屉 → 进入内容管理；有 article_id（系统内登记过的文章）则自动打开详情，
// 否则把标题带过去做列表搜索，方便定位/收录
function openCitedArticle(id, title) {
  arClose();
  state.artTrack = null; // 丢弃残留的嵌入详情，保证目标文章能正常打开
  if (id) state.pendingArticleId = id;
  else if (title && String(title).trim()) arSt().search = String(title).trim();
  if (location.hash === "#/articles") {
    if (id) tryOpenPendingArticle();
    else renderArticles(); // 已在内容管理页：hash 不变，手动重渲染以应用搜索
  } else {
    navigate("articles");
  }
}

function arGo(id, title) { openCitedArticle(id, title); }

function tryOpenPendingArticle() {
  const id = state.pendingArticleId;
  if (!id) return;
  const a = (state.cache.articles || []).find((x) => x.id === id);
  if (!a) return; // 文章列表尚未加载完，renderArticles 结束后会再调
  state.pendingArticleId = null;
  openArticle(id);
}

function arRenderList() {
  const wrap = document.getElementById("arList");
  if (!wrap) return;
  const list = arFiltered();
  wrap.innerHTML = !list.length
    ? `<div class="empty">${arState.search ? "没有匹配的文章" : "暂无数据"}</div>`
    : arRows(list);
  const total = document.getElementById("arTotal");
  if (total) total.textContent = arState.search ? `共匹配 ${list.length} 篇文章` : `共 ${list.length} 篇文章`;
}

function arSearch(v) { arState.search = v; arRenderList(); }
