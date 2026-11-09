"""浏览器模拟适配器：用 Playwright 打开 C 端对话页，模拟真实用户提问。

适用范围
--------
官方 API 拿不到 C 端完整体验（产品卡、联网默认态、模型灰度、引用展示形态）。
本适配器通过真实浏览器操作获取"用户看到的答案"，作为 API 口径的补充/校准。

配置（写在 brand_platform_configs.execution_config）
----------------------------------------------------
    chat_url      https://www.qianwen.com/         对话页地址（必填）
    profile_dir   D:/data/profiles/qwen             持久化登录态目录（推荐，9.28 已接入）：
                                                    launch_persistent_context，登录态/IndexedDB/
                                                    设备缓存跨重启保留；与 storage_state 二选一，
                                                    填了 profile_dir 时忽略 storage_state
    storage_state D:/data/states/qwen.json          旧版登录态文件（兼容保留）
    headless      false                             是否无头运行（默认 false：有头更不易被风控）
    channel       chrome                            浏览器通道：chrome=系统真实 Chrome（推荐，
                                                    真 TLS 指纹），启动失败自动退回内置 chromium
    browser_args  ["--proxy-server=..."]            附加启动参数（代理等；不要加 --no-sandbox）
    selectors     {"new_chat": "...", "input": "...", "send": "...",
                   "answer": "...", "cite": "a[href]", "stop": "..."}   DOM 选择器
    timeout       90                                单条问答超时秒数
    interval      [3, 8]                            相邻两条之间的随机间隔秒数（调用方负责执行）

运行前置
--------
    pip install patchright && patchright install chromium   # 推荐：patchright 为 Playwright 反检测
    # 分支，API 完全兼容；未安装时自动退回 playwright
    # channel=chrome 需系统已安装 Google Chrome
    # 注意：浏览器 context 在一次采集任务内跨回答复用（每账号每平台串行），任务结束 close() 释放

合规提示
--------
仅用于内部评估与已授权范围内的监测，需遵守各平台用户协议；建议串行低频，
单账号每日提问量控制在平台正常使用范围内。
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from datetime import datetime
from urllib.parse import urlparse

from . import models as m
from .browser_runtime import chromium_sandbox_enabled
from .collector import (
    MAX_CITATIONS,
    PARSER_VERSION,
    Citation,
    PlatformAdapter,
    RawAnswer,
    normalize_citation_url,
    register_adapter,
)

log = logging.getLogger("collector.browser")

DATA_DIR = os.environ.get("GEO_DATA_DIR") or os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "data"
)
# 失败诊断包放 backend/data/diagnostics，与 Docker 挂载的 ./data:/app/backend/data 一致
DIAG_DIR = os.environ.get("GEO_DIAG_DIR") or os.path.join(DATA_DIR, "diagnostics")

# 通用来源面板展开：只在当前回答附近找“N 篇资料 / N 个网页 / 参考来源 / 查看全部”，
# 不点外链，不点整页导航。
SOURCE_TOGGLE_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0
      && cs.display !== 'none' && cs.visibility !== 'hidden'
      && Number(cs.opacity || 1) > 0.1;
  };
  const answerSelectors = [
    '.ds-assistant-message-main-content',
    '.answer-common-card',
    '[class*="assistant-message"]',
    '[class*="agent-dialogue__content"]',
    '[class*="markdown"]'
  ];
  const answers = [...document.querySelectorAll(answerSelectors.join(','))]
    .filter(visible);
  const answer = answers.pop();
  if (!answer) return false;
  // 从父节点找消息容器，DeepSeek 的“N 个网页”可能在主内容外的 footer 里
  const scope = (answer.parentElement
    && answer.parentElement.closest(
      '[class*="message"], [class*="conv"], [class*="dialogue"], [class*="answer"], article'
    )) || answer.closest(
      '[class*="message"], [class*="conv"], [class*="dialogue"], [class*="answer"], article'
    ) || answer.parentElement || answer;
  const re = /(?:\\d+\\s*(?:篇资料|个网页|个来源|条来源|个资料|篇来源)|参考来源|参考资料|查看全部|全部来源|查看来源|view\\s*all\\s*sources?|view\\s*all|sources?)/i;
  const nodes = [...scope.querySelectorAll(
    'button, [role="button"], span, a, div'
  )].filter(el => {
    if (!visible(el)) return false;
    if (el.tagName === 'A' && /^https?:/i.test(el.href || '')) return false;
    const text = (el.textContent || '').replace(/\\s+/g, ' ').trim();
    if (!text || text.length > 40 || !re.test(text)) return false;
    return el.children.length === 0
      || el.tagName === 'BUTTON'
      || el.getAttribute('role') === 'button';
  });
  const preferred = nodes.filter(el =>
    el.tagName === 'BUTTON' || el.getAttribute('role') === 'button');
  const el = (preferred.length ? preferred : nodes).pop();
  if (!el) return false;
  el.click();
  return true;
}
"""

SOURCE_PANEL_LINKS_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0
      && cs.display !== 'none' && cs.visibility !== 'hidden'
      && Number(cs.opacity || 1) > 0.1;
  };
  const roots = [...document.querySelectorAll(
    '[role="dialog"], [class*="source-panel"], [class*="source-list"], '
    + '[class*="source-card"], [class*="source-item"], '
    + '[class*="reference"], [class*="cite"], [class*="link-title"]'
  )].filter(visible);
  if (!roots.length) return [];
  const out = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('a[href], [data-url], [data-href]')) {
      if (el.tagName === 'A' && !visible(el)) continue;
      const url = el.href || el.getAttribute('data-url')
        || el.getAttribute('data-href') || '';
      if (!/^https?:\\/\\//i.test(url)) continue;
      out.push({
        href: url,
        text: (el.innerText || el.textContent || '')
          .replace(/\\s+/g, ' ').trim()
      });
    }
  }
  const seen = new Set();
  return out.filter(x => seen.has(x.href) ? false : (seen.add(x.href), true));
}
"""

SOURCE_PANEL_SCROLL_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0
      && cs.display !== 'none' && cs.visibility !== 'hidden';
  };
  const roots = [...document.querySelectorAll(
    '[role="dialog"], [class*="source-panel"], [class*="source-list"], '
    + '[class*="reference"], [class*="cite"]'
  )].filter(visible);
  for (const root of roots) {
    const scrollables = [root, ...root.querySelectorAll('*')]
      .filter(el => el.scrollHeight > el.clientHeight + 20)
      .slice(0, 8);
    for (const el of scrollables) el.scrollTop = el.scrollHeight;
  }
}
"""

DEFAULT_SELECTORS = {
    "new_chat": "",
    "input": "textarea",
    "send": "button[type=submit]",
    "answer": "main",
    "answer_candidates": [],
    "cite": "",
    "stop": "",
    "share_trigger": (
        'button:has-text("分享"), [role="button"]:has-text("分享"), '
        '[aria-label*="分享"]'
    ),
    "share_copy": (
        'button:has-text("复制链接"), [role="menuitem"]:has-text("复制链接"), '
        'button:has-text("复制分享链接"), [role="menuitem"]:has-text("复制分享链接")'
    ),
    # 桌面端网络层完成判定（2026-11-06）：命中平台完成接口的 URL 片段 / 解析器名
    "stream_urls": [],
    "stream_parser": "",
    "stream_settle_secs": 0,
}

# 各平台实测过的选择器预设（用户配置的 selectors 优先级更高）
PLATFORM_SELECTORS = {
    # 通义千问已跳转 www.qianwen.com：输入框是 contenteditable div，回答区无 <main>；
    # 引用来源折叠在「共参考 N 篇资料」面板里，需展开 + hover 来源卡才渲染出 <a>
    "qwen": {
        "new_chat": "text=新对话",
        "input": '[contenteditable="true"]',
        "send": "",
        "answer": ".answer-common-card",
        "cite": ".answer-common-card a[href]",
        "cite_expand": True,
        # 千问验证码频繁：检测到可见验证后先给人工过码窗口，超时才按风控中止
        "captcha_grace_secs": 120,
        # 桌面端网络层完成判定（2026-11-06 实测 chat2.qianwen.com/api/v2/chat）
        "stream_urls": ["/api/v2/chat"],
        "stream_parser": "qwen",
        "stream_settle_secs": 1.0,
    },
    # 豆包未登录时输入框也存在（这是之前采到侧边栏垃圾的原因），靠未登录标记拦截。
    # 等待参数：流式输出前有「思考/联网搜索」阶段，正文会短暂静止，2.5s 稳定窗会提前返回
    # 导致抓到半截回答（实测 32 字）；至少等 12s、稳定窗 6s、正文不足 200 字不认为渲染完。
    # 2026-11-06：新版工作台 UI 的「细化搜索」思考区被误判为正文，增加停止按钮与正文容器。
    "doubao": {
        "new_chat": '[data-testid="create_conversation_button"]',
        "input": '[contenteditable="true"]',
        "send": "",
        "login_indicator": '[data-testid="to_login_button"], [data-testid="not_login_about_us"]',
        "answer_candidates": [
            '[data-testid="receive_message"] [class*="md-box-root"]',
            '[data-testid="receive_message"] [data-testid="message_text_content"]',
        ],
        "cite": '[data-testid="receive_message"] a[href]',
        "cite_expand": True,
        # 生成中才可见的「停止」按钮；:visible 让常驻隐藏节点不参与计数
        "stop": '[data-testid="chat_input_local_break_button"]:visible',
        "min_wait_secs": 12,
        "stable_secs": 6,
        "min_answer_chars": 200,
        "answer_start_timeout": 180,
        # 桌面端网络层完成判定（2026-11-06 实测 www.doubao.com/chat/completion）
        "stream_urls": ["/chat/completion"],
        "stream_parser": "doubao",
        "stream_settle_secs": 1.0,
    },
    # DeepSeek 前端使用稳定类名（其自身滚动定位也用 ds-assistant-message-main-content）：
    # 正文容器天然不含 ds-think-content 思考区；推理型回答中途停顿远超 2.5s，必须放宽稳定窗。
    "deepseek": {
        "new_chat": "text=新对话",
        "input": "textarea",
        "send": "",
        "answer": ".ds-assistant-message-main-content",
        "answer_candidates": [
            ".ds-markdown",
            "[class*='ds-assistant-message-main-content']",
        ],
        "cite": ".ds-assistant-message-main-content a[href], .ds-markdown a[href]",
        "cite_expand": True,
        "min_wait_secs": 20,
        "stable_secs": 10,
        "min_answer_chars": 300,
        "answer_start_timeout": 240,
        # 桌面端据此在发送前挂网络监听，流结束即判定生成完成
        "stream_urls": [
            "/api/v0/chat/completion",
            "/api/v0/chat/resume_stream",
            "/api/v0/chat/continue",
        ],
        "stream_parser": "deepseek",
        "stream_settle_secs": 1.0,
    },
    # Kimi：新版输入框是 contenteditable，发送键 .send-button-container；
    # 完成接口是 Connect 流 application/connect+json（2026-11-06 实测）。
    "kimi": {
        "new_chat": "text=新建会话",
        "input": '[contenteditable="true"]',
        "send": ".send-button-container",
        "login_indicator": (
            ".login-modal-next-mask, .login-desktop-cn, "
            '[data-testid="login-phone-input"], '
            '[data-testid="login-code-input"], '
            '[data-testid="login-submit"]'
        ),
        "login_trigger": 'header button:has-text("登录"), button:has-text("登录")',
        # Kimi 暂无稳定的回答区引用选择器：保持为空，不抓全页；信源仅靠网络流补充
        "cite": "",
        # 有来源面板时允许通用展开；找不到入口会直接跳过，不会退回全页链接
        "cite_expand": True,
        "min_wait_secs": 12,
        "stable_secs": 8,
        "min_answer_chars": 300,
        "answer_start_timeout": 240,
        "stream_urls": ["/kimi.gateway.chat.v1.ChatService/Chat"],
        "stream_parser": "kimi",
        "stream_settle_secs": 1.0,
    },
    # 元宝（2026-10 实测类名）：answer 用明确回答区，answer_candidates 供提取兜底；
    # 类名漂移时仍保留文本锚点（登录/新建对话）与结构选择器
    "yuanbao": {
        "new_chat": 'text="新建对话"',
        "input": '[contenteditable="true"], textarea',
        # 新版 UI 的发送键是 aria-label="发送" 的 div；旧版是 #yuanbao-send-btn，两者都保留
        "send": 'div[aria-label="发送"], #yuanbao-send-btn',
        "login_indicator": ".agent-dialogue__tool__login, .hyc-login__dialog",
        "answer": (
            ".agent-chat__list__content-wrapper [class*='markdown'], "
            ".agent-dialogue__content-wrapper [class*='markdown'], "
            "[class*='hyc-common-markdown']"
        ),
        "answer_candidates": [
            ".agent-chat__list__content-wrapper [class*='markdown']",
            ".agent-dialogue__content-wrapper [class*='markdown']",
            "[class*='hyc-common-markdown']",
            ".agent-chat__list__content-wrapper [class*='conv-item']",
        ],
        "cite": (
            ".hyc-common-markdown__ref_card a[href], "
            ".agent-chat__list__content-wrapper a[href]"
        ),
        # 桌面端网络层完成判定（2026-11-06 实测 yuanbao.tencent.com/api/chat/<id>）
        "stream_urls": [
            r"re:/api/chat/(?:[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*|[A-Za-z0-9_-]{8,})(?:\?|$)"
        ],
        "stream_parser": "yuanbao",
        "stream_settle_secs": 1.0,
    },
}

def merge_platform_selectors(platform_code: str, configured: dict | None) -> dict:
    """DEFAULT → 平台预设 → 用户配置。

    空字符串/空数组视为「未配置」：管理端保存时会给所有白名单键写空值，
    若直接覆盖会把平台预设降级为空（2026-11-06 修）。
    """
    out = {**DEFAULT_SELECTORS, **PLATFORM_SELECTORS.get(platform_code or "", {})}
    for key, value in (configured or {}).items():
        if value is None or value == "" or value == [] or value == {}:
            continue
        out[key] = value
    return out


# 新消息锚点：试采诊断时统计命中数，也用于判断页面是否真的出现了新消息
ACTIVITY_SELECTORS = [
    '[data-testid*="message"]',
    '[data-testid*="chat-item"]',
    '[class*="conv-item"]',
    '[class*="message-item"]',
    '[class*="chat-item"]',
    '[class*="user-message"]',
    '[class*="user_message"]',
    '[class*="question-item"]',
    '[class*="receive-message"]',
    "article",
]

# 回答正文提取兜底链：配置选择器失败后依次尝试（不放 body——页面框架文本会当垃圾入库）
# 顺序＝精确到宽泛：消息节点 → 回答卡 → markdown 正文 → 最容易误伤的 main
ANSWER_FALLBACKS = [
    ".answer-common-card",
    ".agent-chat__list__content-wrapper [class*='markdown']",
    ".agent-dialogue__content-wrapper [class*='markdown']",
    "[class*='hyc-common-markdown']",
    ".agent-chat__list__content-wrapper [class*='conv-item']",
    ".agent-dialogue__content-wrapper [class*='content']",
    '[data-testid*="receive_message"]',
    '[data-testid*="assistant"]',
    '[data-testid*="message"]',
    '[class*="receive-message"]',
    '[class*="receive_message"]',
    '[class*="message-content"]',
    '[class*="wrapper-answer"]',
    '[class*="markdown"]',
    "main",
]

# 页面框架文案（侧边栏、工具入口、时间戳、操作按钮）：抓正文时必须剔除，
# 否则「main」这类宽泛容器会把整站导航当回答入库（豆包曾出现「对话/图像生成/PPT 生成…」）。
UI_CHROME_LABELS = {
    "对话", "新对话", "新建对话", "图像生成", "图片生成", "PPT 生成", "帮我写作", "写作",
    "视频生成", "录音转写", "音乐生成", "更多", "专家", "智能体", "AI 搜索", "深度思考",
    "联网搜索", "发送", "停止生成", "复制", "重新生成", "分享", "点赞", "点踩", "编辑",
    "展开", "收起", "登录", "注册", "首页", "发现", "我的", "文档", "翻译", "学习", "工作",
    "回到顶部", "上传", "附件", "语音", "清空对话",
    "相关视频", "参考来源", "参考资料", "为你推荐", "猜你想问",
}
UI_CHROME_RES = (
    re.compile(r"^(今天|昨天|前天|刚刚|上午|下午|晚上)\s*\d{0,2}:?\d{0,2}$"),
    re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$"),
    re.compile(r"^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?$"),
)
# 这些选择器太宽泛，只能作为最后兜底（必须配合清洗与打分）
GENERIC_CONTAINERS = ("main", "body", "#app", "#root", "div")


class BrowserAdapter(PlatformAdapter):
    code = "browser"
    name = "浏览器模拟（Patchright/Playwright）"
    surface = "browser"

    def __init__(self, platform_code: str = "browser"):
        self.platform_code = platform_code
        self.cfg: dict = {}
        self.selectors: dict = dict(DEFAULT_SELECTORS)
        # 浏览器生命周期（9.28）：一次采集任务内跨回答复用，结束后 close() 统一释放。
        # 旧实现每条回答 sync_playwright() 启停一次，成本高且丢 cookie。
        self._pw = None          # Playwright/Patchright 实例
        self._browser = None     # 经典路径的 Browser（无 profile_dir 时）
        self._ctx = None         # 当前上下文（持久或经典）
        self._ctx_key = None     # 当前上下文对应的 (平台, profile, storage_state) 键
        self._pw_flavor = ""     # patchright / playwright
        self._last_selector_counts: dict = {}
        self._last_diagnostic = ""
        self.selector_counts_enabled = False  # 试采时打开，常规采集不额外统计

    # ---- 配置注入 ----
    def prepare(self, db, brand: m.Brand, platform_code: str, profile_dir: str | None = None,
                headless: bool | None = None,
                storage_state: str | None = None) -> None:
        """profile_dir：外部覆盖的浏览器档案目录（分配采集按访客指纹隔离登录态）。
        传入后强制走持久化档案路径并清掉 storage_state，验证也按覆盖后的值做。
        headless：外部覆盖是否无头运行（分配采集工作台勾选框），None = 用平台配置值。
        storage_state：外部覆盖登录态文件，用于服务器端忽略客户端本机绝对路径。"""
        self.platform_code = platform_code
        c = (
            db.query(m.BrandPlatformConfig)
            .filter(
                m.BrandPlatformConfig.brand_id == brand.id,
                m.BrandPlatformConfig.platform_code == platform_code,
            )
            .first()
        )
        ec = (c.execution_config if c and c.execution_config else {}) or {}
        if not ec.get("chat_url"):
            raise RuntimeError(f"平台 {platform_code} 未配置对话页地址 chat_url")
        if profile_dir:
            ec = {**ec, "profile_dir": profile_dir, "storage_state": ""}
        elif storage_state is not None:
            ec = {**ec, "storage_state": storage_state}
        if headless is not None:
            ec = {**ec, "headless": bool(headless)}
        # 提前校验登录态，避免 Playwright 内部抛难懂的 JSONDecodeError
        state = (ec.get("storage_state") or "").strip()
        profile = (ec.get("profile_dir") or "").strip()
        if state:
            if not os.path.exists(state):
                raise RuntimeError(f"登录态文件不存在：{state}（请先按说明文档生成 storage_state.json）")
            try:
                with open(state, "r", encoding="utf-8") as f:
                    data = json.load(f)
                if not isinstance(data, dict) or "cookies" not in data:
                    raise ValueError("缺少 cookies 字段")
            except Exception as exc:  # noqa: BLE001
                raise RuntimeError(
                    f"登录态文件不是有效的 Playwright storage_state JSON（{state}）：{exc}。"
                    "请按「采集使用说明」重新生成 storage_state，或清空该字段"
                ) from exc
        elif profile:
            if not os.path.isdir(profile):
                raise RuntimeError(f"profile 目录不存在：{profile}")
        self.cfg = ec
        self.selectors = merge_platform_selectors(platform_code, ec.get("selectors"))

    # ---- 驱动与上下文生命周期（9.28）----
    def _load_pw(self):
        """优先 patchright（Playwright 反检测分支，补 Runtime.enable 等 CDP 泄漏），
        未安装退回原版 playwright。实例跨回答复用。"""
        if self._pw is None:
            try:
                from patchright.sync_api import sync_playwright  # type: ignore

                self._pw = sync_playwright().start()
                self._pw_flavor = "patchright"
            except ImportError:
                try:
                    from playwright.sync_api import sync_playwright

                    self._pw = sync_playwright().start()
                    self._pw_flavor = "playwright"
                except ImportError as exc:
                    raise RuntimeError(
                        "未安装 patchright/playwright："
                        "pip install patchright && patchright install chromium"
                    ) from exc
            log.info("浏览器驱动：%s", self._pw_flavor)
        return self._pw

    def _ensure_ctx(self):
        """取当前平台上下文；平台/登录态配置变化时重建，同一配置跨回答复用。

        - profile_dir → launch_persistent_context（真实 Chrome + 持久登录态，推荐）
        - 否则退回旧路径：storage_state + 经典 launch（兼容）
        - headless 默认 false；不自定义 viewport（持久路径 no_viewport，避免不一致暴露）
        """
        key = (
            self.platform_code,
            (self.cfg.get("profile_dir") or "").strip(),
            (self.cfg.get("storage_state") or "").strip(),
            bool(self.cfg.get("headless", False)),
        )
        if self._ctx is not None and self._ctx_key == key:
            return self._ctx
        self._close_ctx()
        p = self._load_pw()
        headless = bool(self.cfg.get("headless", False))
        args = [a for a in (self.cfg.get("browser_args") or []) if a]
        profile = (self.cfg.get("profile_dir") or "").strip()
        if profile:
            channel = (self.cfg.get("channel") or "chrome").strip()
            try:
                self._ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, channel=channel, headless=headless,
                    no_viewport=True, locale="zh-CN", args=args,
                    chromium_sandbox=chromium_sandbox_enabled(),
                )
            except Exception:  # noqa: BLE001
                if channel == "chromium":
                    raise
                # 未装系统 Chrome 时退回内置 chromium（补丁仍然生效）
                log.warning("channel=%s 启动失败（未安装系统 Chrome？），退回内置 chromium", channel)
                self._ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, headless=headless,
                    no_viewport=True, locale="zh-CN", args=args,
                    chromium_sandbox=chromium_sandbox_enabled(),
                )
            self._ctx_key = key
            return self._ctx
        # 兼容旧路径：storage_state + 经典 launch
        try:
            self._browser = p.chromium.launch(
                headless=headless,
                chromium_sandbox=chromium_sandbox_enabled(),
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"Chromium 启动失败：{str(exc)[:200]}") from exc
        try:
            self._ctx = self._browser.new_context(
                locale="zh-CN",
                viewport={"width": 1440, "height": 900},
                storage_state=self.cfg.get("storage_state") or None,
            )
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                f"浏览器上下文创建失败（通常是登录态文件问题）：{str(exc)[:200]}"
            ) from exc
        self._ctx_key = key
        return self._ctx

    def meta(self) -> dict:
        profile = (self.cfg.get("profile_dir") or "").strip()
        state = (self.cfg.get("storage_state") or "").strip()
        return {
            "login_state": "logged_in" if (profile or state) else "fresh",
            "profile_id": os.path.basename(profile.replace("\\", "/").rstrip("/")) if profile else "",
            "parser_version": PARSER_VERSION,
        }

    def close(self) -> None:
        """释放浏览器与 Playwright 实例。幂等；采集结束统一调用。"""
        self._close_ctx()
        if self._pw is not None:
            try:
                self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None

    def _close_ctx(self) -> None:
        for attr in ("_ctx", "_browser"):
            obj = getattr(self, attr, None)
            if obj is not None:
                try:
                    obj.close()
                except Exception:  # noqa: BLE001
                    pass
                setattr(self, attr, None)
        self._ctx_key = None

    # ---- 主流程 ----
    def fetch_answer(self, prompt: m.Prompt, brand: m.Brand, competitors: list[m.Competitor]) -> RawAnswer:
        timeout = int(self.cfg.get("timeout") or 90) * 1000
        text, links, share_url = "", [], ""
        started = time.time()
        self._last_selector_counts = {}
        self._last_diagnostic = ""

        ctx = self._ensure_ctx()
        page = ctx.new_page()
        try:
            # 诊断包覆盖从 goto 开始的所有失败（页面已创建，可截图/存 DOM）
            try:
                page.set_default_timeout(timeout)
                page.goto(self.cfg["chat_url"], wait_until="domcontentloaded")
                self._check_captcha(page, "打开对话页时")
                self._check_login(page)

                # 1) 新建会话，保证独立样本
                if self.selectors.get("new_chat"):
                    try:
                        page.click(self.selectors["new_chat"], timeout=8000)
                    except Exception:  # noqa: BLE001
                        log.info("未找到新会话按钮，沿用当前页")

                # 2) 输入并发送（选择器未命中自动兜底，避免 90s 空等）
                self._fill_input(page, prompt.query_str)
                self._send(page)

                # 3) 等回答完成：停止按钮消失 + 正文长度稳定，二者取先满足
                self._wait_answer(page, timeout)

                # 4) 只抓正文、引用信源、分享链接；不再保存成功采集截图
                text = self._extract_answer(page, prompt.query_str)
                links = self._harvest_links(page)
                share_url = self._extract_share_url(page, self.cfg.get("chat_url") or "")
                if self.selector_counts_enabled:
                    self._last_selector_counts = self._count_selectors(page)
            except Exception as exc:
                # 失败现场：仅保留诊断包，不把截图作为回答采集内容
                try:
                    self._last_selector_counts = self._count_selectors(page)
                except Exception:  # noqa: BLE001
                    pass
                try:
                    self._last_diagnostic = self._save_failure_bundle(
                        page, brand, prompt, exc, started
                    )
                except Exception:  # noqa: BLE001
                    pass
                raise
        finally:
            # 只关页面，不关 context——同一平台的下一条回答继续复用（保留登录态与缓存）
            try:
                page.close()
            except Exception:  # noqa: BLE001
                pass

        citations = self._citations(links)
        raw = RawAnswer(
            answer_text=text, citations=citations, share_url=share_url,
        )
        return raw

    # ---- 内部 ----
    _CAPTCHA_KEYWORDS = (
        "请拖动下方滑块", "拖动滑块", "完成验证", "安全验证", "请完成以下操作",
        "通过验证以确保正常访问",
        # 字节系「语义推理」类验证：选图拖拽，之前没覆盖到，导致干等 90s 后把侧边栏当回答入库
        "请选择所有符合", "拖拽到下方", "请按住滑块", "请完成下列验证", "点击此处完成验证",
        "验证码", "请拖拽", "语义推理",
    )
    # 风控/验证 iframe：只认这几家验证服务，且必须是「可见」的 iframe——
    # 页面常常预加载隐藏的验证 iframe，只看 URL 会误判，把正常采集拦下来。
    _CAPTCHA_URL_HINTS = (
        "verifycenter/captcha",
        "verify.zijieapi.com",
        "captcha/v2",
        "captcha-delivery",
        "geetest",
        "nocaptcha",
    )
    _VISIBLE_IFRAMES_JS = """
    () => Array.from(document.querySelectorAll('iframe')).filter(el => {
      const r = el.getBoundingClientRect();
      if (r.width <= 60 || r.height <= 60) return false;
      // 祖级 display:none / visibility:hidden / opacity:0 也要算隐藏
      let n = el;
      while (n && n !== document.documentElement) {
        const cs = getComputedStyle(n);
        if (cs.display === 'none' || cs.visibility === 'hidden'
            || Number(cs.opacity || 1) < 0.05) return false;
        n = n.parentElement;
      }
      return true;
    }).map(el => el.src || '')
    """
    _VISIBLE_TEXT_JS = """
    (keywords) => {
      const out = [];
      const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
      let node;
      while ((node = walker.nextNode()) && out.length < 6) {
        const text = (node.nodeValue || '').replace(/\\s+/g, ' ').trim();
        if (!text || !keywords.some(k => text.includes(k))) continue;
        const el = node.parentElement;
        if (!el) continue;
        const rect = el.getBoundingClientRect();
        const cs = getComputedStyle(el);
        if (rect.width > 0 && rect.height > 0
            && cs.display !== 'none' && cs.visibility !== 'hidden'
            && Number(cs.opacity || 1) > 0.05) {
          out.push(text.slice(0, 240));
        }
      }
      return out;
    }
    """

    def _answer_scopes(self, page) -> list:
        """回答正文可能在同站 iframe 里（豆包聊天区就是 /chat/<id> 子页，外层只有侧栏）。"""
        scopes = [page]
        for frame in page.frames:
            try:
                if frame == page.main_frame:
                    continue
                url = frame.url or ""
            except Exception:  # noqa: BLE001
                continue
            if "/chat/" in url or "/chat" in url.rstrip("/"):
                scopes.append(frame)
        return scopes

    def _check_captcha(self, page, where: str) -> None:
        """风控检测：滑块/选图验证一旦出现立即失败，避免干等超时后抓到侧边栏垃圾。

        1) 页面上**可见**的 iframe 指向验证服务（豆包/头条系用 rmc.bytedance.com）；
           跨域 iframe 读不到文本，只能看 src，所以要求可见，避免被预加载的隐藏 iframe 误判。
        2) 任何 frame 的正文命中验证关键词。
        """
        try:
            visible_srcs = page.evaluate(self._VISIBLE_IFRAMES_JS) or []
        except Exception:  # noqa: BLE001
            visible_srcs = []
        for src in visible_srcs:
            low = (src or "").lower()
            if any(h in low for h in self._CAPTCHA_URL_HINTS):
                raise RuntimeError(
                    f"{where}触发了平台风控（检测到可见的验证弹窗），本次未采集。"
                    "建议：① 勾选「无头运行」关闭改用有头模式；② 降低采集频率；③ 稍后重试"
                )
        for frame in page.frames:
            try:
                if frame.parent_frame is not None:
                    el = frame.frame_element()
                    if not el.is_visible():
                        continue
                hits = frame.evaluate(
                    self._VISIBLE_TEXT_JS, list(self._CAPTCHA_KEYWORDS)) or []
            except Exception:  # noqa: BLE001
                continue
            if hits:
                text = str(hits[0])[:240]
                hit = next(
                    (kw for kw in self._CAPTCHA_KEYWORDS if kw in text),
                    text[:60],
                )
                raise RuntimeError(
                    f"{where}触发了平台风控（检测到「{hit}」验证弹窗），本次未采集。"
                    "建议：① 去掉「无头运行」勾选改用有头模式；② 降低采集频率；③ 稍后重试"
                )

    def _check_login(self, page) -> None:
        """登录态有效性检测：页面存在「未登录」标记节点立即失败，防止把页面框架当回答入库。

        等待最多 5 秒让页面完成水合（SPA 渲染慢，goto 后立刻查会漏）；节点存在即判定，
        不用可见性——侧栏收起等布局会让按钮不可见。
        """
        ind = self.selectors.get("login_indicator")
        if not ind:
            return
        try:
            page.locator(ind).first.wait_for(state="attached", timeout=5000)
            raise RuntimeError(
                "登录态已失效（页面处于未登录状态），本次未采集。"
                "请回到「浏览器模拟」页执行「生成登录态」重新登录；若账号已被封禁请先更换账号"
            )
        except RuntimeError:
            raise
        except Exception:  # noqa: BLE001
            pass  # 5 秒内未出现未登录标记 → 视为已登录，放行

    def _clean_answer(self, text: str, query: str = "") -> tuple[str, int]:
        """剔除页面框架文案与回显的提问，返回 (清洗后正文, 被剔除的行数)。

        豆包/千问这类 SPA 把侧边栏（对话/图像生成/PPT 生成…）也放在 main 里，
        直接 inner_text("main") 会把导航当回答入库，所以统一清洗后再打分。
        """
        q = (query or "").strip()
        kept, dropped = [], 0
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line:
                continue
            if line in UI_CHROME_LABELS:
                dropped += 1
                continue
            if any(r.match(line) for r in UI_CHROME_RES):
                dropped += 1
                continue
            if q and line == q:  # 回显的第一句提问
                dropped += 1
                continue
            kept.append(line)
        return "\n".join(kept).strip(), dropped

    def _answer_selectors(self) -> list[str]:
        configured = (self.selectors.get("answer") or "").strip()
        candidates = self.selectors.get("answer_candidates") or []
        if isinstance(candidates, str):
            candidates = [candidates]
        return [
            s for s in dict.fromkeys([configured, *candidates, *ANSWER_FALLBACKS])
            if s and s.strip()
        ]

    def _extract_answer(self, page, query: str = "") -> str:
        """抓回答正文：多选择器 × 末几个节点候选，清洗后按「信息量−噪声」打分取最高。

        泛容器（main/div 等）排在最后，且必须通过清洗打分才可能胜出，
        避免再把整站导航当回答。
        """
        merged = self._answer_selectors()
        specific = [s for s in merged if s not in GENERIC_CONTAINERS]
        generic = [s for s in merged if s in GENERIC_CONTAINERS]
        candidates = specific + generic

        best, best_score, tried = "", -1.0, []
        for scope in self._answer_scopes(page):
            for sel in candidates:
                if sel not in tried:
                    tried.append(sel)
                try:
                    loc = scope.locator(sel)
                    total = loc.count()
                except Exception:  # noqa: BLE001
                    continue
                if not total:
                    continue
                # 回答基本是页面最后一段消息：取末尾 3 个节点，越靠后给小加权；
                # 隐藏节点直接跳过，避免每个选择器都空等一个 inner_text 超时
                for idx in range(max(0, total - 3), total):
                    try:
                        node = loc.nth(idx)
                        if not node.is_visible():
                            continue
                        raw = node.inner_text(timeout=2000) or ""
                    except Exception:  # noqa: BLE001
                        continue
                    cleaned, dropped = self._clean_answer(raw, query)
                    if len(cleaned) < 20:  # 太短的多半是按钮/空壳，跳过
                        continue
                    # 噪声惩罚：被剔除的行越多，说明这个容器越像整页
                    score = len(cleaned) / (1 + dropped * 0.8) + idx * 0.5
                    if score > best_score:
                        best, best_score = cleaned, score
        if best:
            if best_score < 120:  # 明显是噪声堆（清洗后几乎没内容）
                log.warning("回答正文提取疑似噪声（score=%.0f），正文：%s", best_score, best[:80])
            return best
        # 全部失败：先查风控弹窗，给出更准确的失败原因
        self._check_captcha(page, "抓取回答时")
        raise RuntimeError(
            f"未抓到回答正文（试过 {', '.join(tried[:4])}）。"
            "请在 selectors.answer 里配置该平台实际的回答区选择器"
        )

    def _fill_input(self, page, text: str) -> None:
        """往输入框填问题：配置选择器 → textarea → contenteditable，逐级兜底。"""
        tried = []
        for sel in dict.fromkeys([self.selectors.get("input") or "", "textarea", '[contenteditable="true"]']):
            if not sel:
                continue
            tried.append(sel)
            try:
                loc = page.locator(sel).first
                loc.wait_for(state="visible", timeout=5000)
                if "contenteditable" in sel:
                    loc.click()
                    page.keyboard.insert_text(text)
                else:
                    loc.fill(text)
                return
            except Exception:  # noqa: BLE001
                continue
        raise RuntimeError(
            f"未找到输入框（试过 {', '.join(tried)}）。"
            "请在「AI 采集设置」的 selectors.input 里配置该平台实际的输入框选择器"
        )

    def _send(self, page) -> str:
        """发送：优先配置的按钮（短超时），未命中自动回车兜底。"""
        send = self.selectors.get("send")
        if send:
            try:
                page.click(send, timeout=6000)
                return "click"
            except Exception:  # noqa: BLE001
                log.info("发送按钮 %s 未命中，改用回车发送", send)
        page.keyboard.press("Enter")
        return "enter"

    def _answer_len(self, page) -> int:
        """跨 frame 取回答区文本长度（豆包聊天区在 /chat/ iframe 里，外层只有侧边栏）。

        只看最后一个可见节点：多个兜底选择器可能命中隐藏模板，直接 inner_text
        会在每个选择器上等到超时，导致一次采样耗时几十秒。
        """
        best = 0
        sels = self._answer_selectors()
        for scope in self._answer_scopes(page):
            for sel in sels:
                try:
                    loc = scope.locator(sel)
                    total = loc.count()
                    if not total:
                        continue
                    node = loc.nth(total - 1)
                    if not node.is_visible():
                        continue
                    n = len(node.inner_text(timeout=1000) or "")
                except Exception:  # noqa: BLE001
                    continue
                if n > best:
                    best = n
        return best

    def _wait_answer(self, page, timeout_ms: int) -> None:
        """判定流式输出结束。整个等待期周期性检测风控弹窗，命中立即抛错。

        平台可通过 selectors 覆盖等待参数（都给默认值，不配置则维持原行为）：
        - min_wait_secs：发送后至少等待的秒数（防刚回显就判稳定）；
        - stable_secs：正文长度需连续不变的秒数（默认 2.5）；
        - min_answer_chars：正文少于此字数不认为渲染完成（拦截「思考中」卡片当正文）。
        参数不满足时等到 deadline 按当前内容落库，不会丢数据，只是多等。
        """
        stop = self.selectors.get("stop")
        stable_need = float(self.selectors.get("stable_secs") or 2.5)
        min_len = int(self.selectors.get("min_answer_chars") or 0)
        min_wait = float(self.selectors.get("min_wait_secs") or 0)
        started = time.time()
        deadline = started + timeout_ms / 1000
        last_len, stable_since = -1, time.time()
        tick = 0
        while time.time() < deadline:
            time.sleep(1.2)
            tick += 1
            # 每 3 次循环（约 4 秒）查一次风控：滑块验证可能在发送后延迟弹出
            if tick % 3 == 0:
                self._check_captcha(page, "发送提问后")
            if stop:
                try:
                    # 生成中（stop 按钮可见）就持续重置稳定计时，绝不判完成；
                    # 不能反过来「stop 不存在就 return」——按钮通常晚于第一轮渲染。
                    if page.locator(stop).count() > 0:
                        last_len, stable_since = -1, time.time()
                        continue
                except Exception:  # noqa: BLE001
                    pass
            cur = self._answer_len(page)
            if cur == last_len and cur > 0:
                if (time.time() - stable_since >= stable_need
                        and cur >= min_len
                        and time.time() - started >= min_wait):
                    return
            else:
                last_len, stable_since = cur, time.time()
        log.warning("等待回答超时（%s），按当前内容落库（len=%s）",
                    int(time.time() - started), last_len)

    def _count_selectors(self, page) -> dict:
        """统计每个配置选择器/兜底选择器在当前页面的命中数（试采与诊断用）。"""
        targets: list[tuple[str, str]] = []
        for key in ("new_chat", "input", "send", "answer", "cite", "stop", "login_indicator"):
            value = (self.selectors.get(key) or "").strip()
            if value:
                targets.append((key, value))
        candidates = self.selectors.get("answer_candidates") or []
        if isinstance(candidates, str):
            candidates = [candidates]
        for i, value in enumerate(candidates):
            if isinstance(value, str) and value.strip():
                targets.append((f"answer_candidates[{i}]", value.strip()))
        for i, value in enumerate(ANSWER_FALLBACKS):
            targets.append((f"answer_fallback[{i}]", value))
        for i, value in enumerate(ACTIVITY_SELECTORS):
            targets.append((f"activity[{i}]", value))

        scopes = self._answer_scopes(page)
        out = {}
        for label, target in targets:
            counts = []
            for scope in scopes:
                try:
                    counts.append(scope.locator(target).count())
                except Exception:  # noqa: BLE001
                    counts.append(-1)
            out[label] = {"selector": target, "counts": counts}
        return out

    def _save_failure_bundle(self, page, brand: m.Brand, prompt: m.Prompt,
                             exc: Exception, started: float) -> str:
        """失败现场：截图 + HTML + body 文本 + meta.json（选择器命中数/耗时/版本）。"""
        try:
            stamp = time.strftime("%Y%m%d-%H%M%S")
            folder = os.path.join(DIAG_DIR, f"{stamp}-{self.platform_code}")
            suffix = 1
            while os.path.exists(folder):
                suffix += 1
                folder = os.path.join(DIAG_DIR, f"{stamp}-{self.platform_code}-{suffix}")
            os.makedirs(folder, exist_ok=False)

            meta = {
                "time": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                "platform": self.platform_code,
                "brand_id": brand.id,
                "brand_name": brand.brand_name,
                "chat_url": self.cfg.get("chat_url") or "",
                "url": "",
                "query": prompt.query_str,
                "error_type": type(exc).__name__,
                "error": str(exc)[:2000],
                "elapsed_seconds": round(time.time() - started, 2),
                "browser_version": "",
                "user_agent": "",
                "selector_counts": self._last_selector_counts or {},
            }
            try:
                meta["url"] = page.url
            except Exception:  # noqa: BLE001
                pass
            try:
                meta["user_agent"] = page.evaluate("() => navigator.userAgent") or ""
            except Exception:  # noqa: BLE001
                pass
            try:
                meta["browser_version"] = getattr(page.context.browser, "version", "") or ""
            except Exception:  # noqa: BLE001
                pass
            try:
                with open(os.path.join(folder, "page.html"), "w", encoding="utf-8") as f:
                    f.write(page.content())
            except Exception as err:  # noqa: BLE001
                meta["html_error"] = str(err)[:200]
            try:
                body = page.inner_text("body", timeout=5000)
                with open(os.path.join(folder, "body.txt"), "w", encoding="utf-8") as f:
                    f.write(body[:300_000])
            except Exception as err:  # noqa: BLE001
                meta["body_error"] = str(err)[:200]
            with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            return folder
        except Exception as err:  # noqa: BLE001
            log.warning("保存浏览器失败诊断包失败：%s", err)
            return ""

    @staticmethod
    def _valid_share_url(value: str, platform_code: str = "") -> str:
        value = (value or "").strip()
        if len(value) > 1000 or not re.match(r"https?://", value, re.I):
            return ""
        try:
            parsed = urlparse(value)
            if not parsed.hostname:
                return ""
            host = (parsed.hostname or "").lower()
            path = parsed.path or ""
            if re.search(r"/share/", path, re.I):
                return value
            if (platform_code or "").lower() == "doubao" or host.endswith("doubao.com"):
                if re.search(r"/thread/", path, re.I):
                    return value
            return ""
        except ValueError:
            return ""

    @staticmethod
    def _clipboard_text(page) -> str:
        try:
            return str(page.evaluate(
                "async () => { try { return await navigator.clipboard.readText(); } catch (e) { return ''; } }"
            ) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _extract_share_url(self, page, target_url: str = "") -> str:
        """尝试点击平台“分享/复制链接”，提取单条回答分享地址。

        优先读取点击“复制链接”后发生变化的剪贴板内容，其次读取分享弹窗中的
        可见链接，最后才使用带会话路径的当前页面地址。任何失败都不影响正文采集。
        """
        trigger_sel = (self.selectors.get("share_trigger") or "").strip()
        copy_sel = (self.selectors.get("share_copy") or "").strip()
        before = self._clipboard_text(page)
        clicked = False
        try:
            origin = urlparse(page.url)
            if origin.scheme in ("http", "https") and origin.netloc:
                page.context.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin=f"{origin.scheme}://{origin.netloc}",
                )
        except Exception:  # noqa: BLE001
            pass
        if trigger_sel:
            try:
                triggers = page.locator(trigger_sel)
                for i in range(triggers.count() - 1, -1, -1):
                    item = triggers.nth(i)
                    if item.is_visible():
                        item.click(timeout=3000)
                        clicked = True
                        break
            except Exception:  # noqa: BLE001
                pass
        if clicked:
            page.wait_for_timeout(500)
            if copy_sel:
                try:
                    copies = page.locator(copy_sel)
                    for i in range(copies.count() - 1, -1, -1):
                        item = copies.nth(i)
                        if item.is_visible():
                            item.click(timeout=3000)
                            page.wait_for_timeout(600)
                            break
                except Exception:  # noqa: BLE001
                    pass
            after = self._clipboard_text(page)
            candidate = self._valid_share_url(after, self.platform_code)
            if candidate and after != before:
                self._close_share_overlay(page)
                return candidate
            try:
                candidate = self._valid_share_url(page.evaluate(
                    """() => {
                        const visible = el => {
                            const r = el.getBoundingClientRect();
                            const cs = getComputedStyle(el);
                            return r.width > 0 && r.height > 0
                                && cs.display !== 'none' && cs.visibility !== 'hidden';
                        };
                        const roots = Array.from(document.querySelectorAll(
                            '[role="dialog"], [role="menu"], [class*="share"], [class*="modal"], [class*="dialog"]'
                        )).filter(visible).slice(-10);
                        const values = [];
                        for (const root of roots) {
                            for (const a of root.querySelectorAll('a[href]')) {
                                if (visible(a)) values.push(a.href);
                            }
                            for (const el of root.querySelectorAll('input[value], textarea')) {
                                if (visible(el) && el.value) values.push(el.value);
                            }
                            for (const el of root.querySelectorAll('[data-clipboard-text], [data-url]')) {
                                const value = el.getAttribute('data-clipboard-text') || el.getAttribute('data-url');
                                if (value) values.push(value);
                            }
                            const text = (root.innerText || '').replace(/\\s+/g, ' ');
                            values.push(...(text.match(/https?:\\/\\/[^\\s\"'<>]+/g) || []));
                        }
                        return values.find(v => /^https?:\\/\\//i.test(v)
                            && /(share|thread)/i.test(v)) || '';
                    }"""
                ), self.platform_code)
            except Exception:  # noqa: BLE001
                candidate = ""
            self._close_share_overlay(page)
            if candidate:
                return candidate
        try:
            current = self._valid_share_url(page.url, self.platform_code)
            target = self._valid_share_url(target_url, self.platform_code)
            if current and current.split("#", 1)[0] != target.split("#", 1)[0]:
                return current
        except Exception:  # noqa: BLE001
            pass
        return ""

    @staticmethod
    def _close_share_overlay(page) -> None:
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass

    def _harvest_links(self, page) -> list[dict]:
        """收集引用外链（带上链接可见文本，作为标题的第一来源）。

        返回 [{href, text}]：text 是链接自身可见文字（如知乎标题、Google Play 应用名），
        拿不到真实标题时由 _citations 回退到域名。
        """
        links: list[dict] = []
        if self.selectors.get("cite"):
            try:
                links += page.eval_on_selector_all(
                    self.selectors["cite"],
                    """els => els.map(e => ({
                        href: e.href,
                        text: (e.innerText || e.textContent || '').replace(/\\s+/g, ' ').trim(),
                    })).filter(x => x.href)""",
                )
            except Exception:  # noqa: BLE001
                pass
        if self.selectors.get("cite_expand"):
            links += self._expand_citations(page)
        return links

    def _expand_citations(self, page) -> list[dict]:
        """通用展开“N 篇资料 / N 个网页 / 来源”面板，只从面板取链接。

        只点当前回答附近的入口，不点外链，不回退全页 a[href]；最多 200 条。
        """
        try:
            clicked = bool(page.evaluate(SOURCE_TOGGLE_JS))
        except Exception:  # noqa: BLE001
            clicked = False
        if not clicked:
            log.info("未找到来源面板展开入口，跳过面板展开")
            return []
        page.wait_for_timeout(1800)
        out: list[dict] = []
        seen: set[str] = set()
        stale = 0
        for _ in range(3):
            try:
                items = page.evaluate(SOURCE_PANEL_LINKS_JS) or []
            except Exception:  # noqa: BLE001
                items = []
            new = 0
            for item in items:
                if not isinstance(item, dict):
                    continue
                href = item.get("href") or ""
                if not isinstance(href, str) or not href.startswith("http"):
                    continue
                key = href.split("#", 1)[0]
                if key in seen:
                    continue
                seen.add(key)
                out.append({"href": href, "text": item.get("text") or ""})
                new += 1
                if len(out) >= 200:
                    break
            if len(out) >= 200:
                break
            if not new:
                stale += 1
                if stale >= 2:
                    break
            else:
                stale = 0
            self._hover_source_items(page)
            try:
                page.evaluate(SOURCE_PANEL_SCROLL_JS)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(900)
        self._close_source_panel(page)
        return out[:200]

    @staticmethod
    def _hover_source_items(page) -> None:
        """逐项 hover 来源卡，触发懒渲染；最多 30 个/轮。"""
        selectors = (
            '[role="dialog"] [class*="link-title"], '
            '[class*="source-panel"] [class*="link"], '
            '[class*="source-list"] [class*="item"], '
            '[class*="reference"] [class*="link-title"], '
            '[class*="reference-item"], [class*="source-item"]'
        )
        try:
            items = page.locator(selectors)
            total = min(items.count(), 30)
            for i in range(total):
                try:
                    item = items.nth(i)
                    if item.is_visible():
                        item.hover(timeout=600)
                        page.wait_for_timeout(80)
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _close_source_panel(page) -> None:
        """尽力关闭来源面板，避免遮挡下一条操作。"""
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass
        try:
            close = page.locator(
                '[role="dialog"] button[aria-label*="关闭"], '
                '[role="dialog"] [class*="close"]'
            )
            for i in range(min(close.count(), 3)):
                try:
                    if close.nth(i).is_visible():
                        close.nth(i).click(timeout=1000)
                        break
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _clean_link_text(text: str) -> str:
        """链接可见文本 → 可用标题；明显不是标题的（空、纯域名、按钮文案）返回空。"""
        t = re.sub(r"\s+", " ", (text or "")).strip()
        if len(t) < 2 or len(t) > 120:
            return ""
        low = t.lower()
        if low in {"链接", "查看", "详情", "网页", "原文", "来源", "link", "source", "here"}:
            return ""
        # 纯域名/裸 URL 不算标题
        if t.startswith("http") or "/" in t:
            return ""
        if "." in t and " " not in t and all(ch.isascii() for ch in t):
            return ""
        return t

    def _citations(self, links) -> list[Citation]:
        # 平台自身域名（chat_url 的 host）不算引用信源
        own = (urlparse(self.cfg.get("chat_url") or "").hostname or "").lower()
        seen: set[str] = set()
        out: list[Citation] = []
        for it in links or []:
            # 兼容旧调用：元素可能是 URL 字符串，也可能是 {href, text}
            if isinstance(it, dict):
                url = it.get("href") or ""
                text = it.get("text") or ""
            else:
                url, text = it or "", ""
            key, host = normalize_citation_url(
                url, own_host=own, platform_code=self.platform_code)
            if not key or key in seen:
                continue
            seen.add(key)
            # 标题优先用链接可见文本（真实文章名/应用名），取不到才回退域名
            title = self._clean_link_text(text) or host
            out.append(Citation(domain=host, url=key, title=title))
            if len(out) >= MAX_CITATIONS:
                break
        return out


register_adapter(BrowserAdapter)


# --------------------------------------------------------------------------
# CLI：python -m app.collector_browser run --platform qwen --brand <id> --limit 3
# --------------------------------------------------------------------------
def main() -> int:
    from .collector import run_collection

    import argparse

    ap = argparse.ArgumentParser(description="浏览器模拟采集")
    sub = ap.add_subparsers(dest="cmd", required=True)
    run_p = sub.add_parser("run")
    run_p.add_argument("--platform", required=True, help="平台 code，如 qwen / doubao")
    run_p.add_argument("--brand")
    run_p.add_argument("--limit", type=int)
    run_p.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    # browser 适配器按平台 code 调用：临时注册别名
    from . import collector as c

    c.ADAPTERS[args.platform] = BrowserAdapter
    stats = run_collection(args.platform, args.brand, args.limit, args.dry_run)
    print(stats)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
