"""统一的回答分享链接抓取器（桌面端与服务端共用）。

顺序：网络分享接口 → 分享弹窗/复制 → 剪贴板混合文本 → 当前公开会话地址。
所有分享操作都限定在“本轮最后一条 assistant 回答”的容器内；找不到容器时不点全页
最后一个“分享”按钮，避免把历史回答或侧栏会话的链接写到本轮。

平台 API / URL 构造必须来自真实抓包；未确认的平台只走 DOM/剪贴板兜底，
不猜测接口或 URL 规则。
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

try:
    from .share_url import (
        build_share_url,
        first_share_url_from_text,
        normalize_share_url,
        platform_from_url,
    )
except ImportError:  # pragma: no cover - PyInstaller 直接运行
    from share_url import (  # type: ignore
        build_share_url,
        first_share_url_from_text,
        normalize_share_url,
        platform_from_url,
    )

MAX_ATTEMPTS = 3
# 2026-11-12：18 秒对 Kimi/千问的工具栏渲染与弹窗动画不够，统一至少 30 秒；
# Kimi/千问通过平台配置 share_deadline_secs 调到 40 秒。
DEADLINE_SECS = 30.0
# tooltip/图标扫描的硬上限：失败平台不能无限 hover。
MAX_CONTROLS_PER_CONTAINER = 20
MAX_CONTROLS_TOTAL = 40
# “复制链接”直接兜底：只在当前 assistant 消息行内查找，不点全页同名按钮。
DIRECT_COPY_SELECTORS = (
    '.bottom-operate-bar button:has-text("复制链接")',
    '[class*="bottom-operate"] button:has-text("复制链接")',
    '.chat-action button:has-text("复制链接")',
    '.simple-button:has-text("复制链接")',
    'button:has-text("复制链接")',
    '[role="button"]:has-text("复制链接")',
    '[role="menuitem"]:has-text("复制链接")',
    '[aria-label*="复制链接"]',
    '[title*="复制链接"]',
)
DIRECT_COPY_LABELS = ("复制链接", "复制分享链接")
# 请求分享/复制入口时，引用卡、来源卡、侧栏历史里的同名文字一律不算。
NOISE_SELECTOR = (
    '[class*="ref-list"], [class*="ref_card"], [class*="ref-item"], '
    '[class*="reference"], [class*="citation"], [class*="source-card"]'
)
TOOLTIP_WAIT_MS = 420
ARIA_TOOLTIP_WAIT_MS = 60
TOOLTIP_MAX_DISTANCE = 180
TOOLTIP_MAX_CHARS = 40
# 旧 tooltip 淡出后必须被识别为“旧”，不能绑定到下一个控件。
# 以 hover 前后 (文本, 几何) 快照差为主；清空等待只做短暂 settle，
# 否则 15+ 控件 × 600ms 会撑爆 18 秒 deadline（DeepSeek 实测）。
TOOLTIP_CLEAR_TIMEOUT_MS = 120
TOOLTIP_REFRESH_TIMEOUT_MS = 250
# 分享面板根节点：包含菜单/通用 panel，用于新面板识别。
PANEL_SELECTORS = (
    '[role="dialog"]', '[role="menu"]', '[class*="share"]',
    '[class*="modal"]', '[class*="dialog"]', '[class*="popover"]',
    '[class*="dropdown"]', '[class*="drawer"]', '[class*="panel"]',
    '[class*="menu"]',
)
# 只有真正的分享/弹窗语义才阻止全页文字兜底；侧栏 menu/panel 不算。
SHARE_PANEL_SELECTORS = (
    '[role="dialog"]', '[class*="share"]', '[class*="modal"]',
    '[class*="dialog"]', '[class*="popover"]', '[class*="dropdown"]',
    '[class*="drawer"]',
)
# 关闭浮层时使用的选择器；不含通用 menu/panel，避免永久侧栏触发多次 Escape。
CLOSE_OVERLAY_SELECTORS = (
    '[role="dialog"]', '[role="menu"]', '[class*="share"]', '[class*="modal"]',
    '[class*="dialog"]', '[class*="popover"]', '[class*="dropdown"]',
    '[class*="drawer"]',
)

DEFAULT_TRIGGERS = (
    'button:has-text("分享"), [role="button"]:has-text("分享"), '
    '[aria-label*="分享"]'
)
DEFAULT_COPIES = (
    'button:has-text("复制链接"), [role="menuitem"]:has-text("复制链接"), '
    'button:has-text("复制分享链接"), [role="menuitem"]:has-text("复制分享链接"), '
    '[aria-label*="复制链接"], [aria-label*="复制"]'
)
ERROR_WORDS = (
    "不可分享", "无法分享", "不支持分享", "暂无权限", "无权限", "分享失败",
    "操作频繁", "请求过于频繁", "限流", "分享已关闭",
)


@dataclass
class SharePlatformAdapter:
    platform_code: str
    share_api_patterns: list[str] = field(default_factory=list)
    share_trigger_selectors: list[str] = field(default_factory=list)
    share_copy_selectors: list[str] = field(default_factory=list)
    share_modal_selectors: list[str] = field(default_factory=list)
    share_error_selectors: list[str] = field(default_factory=list)
    share_url_builder: Callable[[str], str] | None = None
    answer_selectors: list[str] = field(default_factory=list)
    # 无文字/aria/title 的纯图标按钮（千问 div.cursor-pointer、Kimi .icon-button）。
    share_icon_selectors: list[str] = field(default_factory=list)
    # 平台改版后已确定的分享入口。命中时跳过点击前的“复制链接”全量扫描，
    # 避免在千问大页面上白耗 deadline（2026-11-27 新版工具栏）。
    preemptive_trigger_selectors: list[str] = field(default_factory=list)
    # 一条 assistant 回答/轮次的容器；用于把扫描限制在当前消息行。
    message_selectors: list[str] = field(default_factory=list)
    # 豆包等平台点击分享入口后才出现“复制链接”，点击前扫描既无效又可能
    # 耗尽 deadline；置 False 可直接进入分享入口点击。
    direct_copy_before_trigger: bool = True


def _adapter(code: str, triggers: list[str] | None = None,
             copies: list[str] | None = None,
             answers: list[str] | None = None,
             icons: list[str] | None = None,
             messages: list[str] | None = None,
             pre_copy: bool = True,
             preemptive: list[str] | None = None) -> SharePlatformAdapter:
    return SharePlatformAdapter(
        platform_code=code,
        share_trigger_selectors=triggers or [DEFAULT_TRIGGERS],
        share_copy_selectors=copies or [DEFAULT_COPIES],
        direct_copy_before_trigger=pre_copy,
        preemptive_trigger_selectors=preemptive or [],
        share_modal_selectors=[
            '[role="dialog"]', '[role="menu"]', '[class*="share"]',
            '[class*="modal"]', '[class*="dialog"]', '[class*="popover"]',
            '[class*="dropdown"]', '[class*="menu"]',
        ],
        answer_selectors=answers or [],
        share_icon_selectors=icons or [],
        message_selectors=messages or [],
    )


ADAPTERS: dict[str, SharePlatformAdapter] = {
    "yuanbao": SharePlatformAdapter(
        platform_code="yuanbao",
        # 2026-11-09 实测：创建分享接口 + shareId
        share_api_patterns=["/api/share/general_share"],
        share_trigger_selectors=[
            'div[aria-label="分享"]', '[aria-label*="分享"]',
            'button:has-text("分享")',
        ],
        share_copy_selectors=[
            'div[aria-label*="复制链接"]',
            '[role="button"][aria-label*="复制链接"]',
            'button:has-text("复制链接")',
            '[role="menuitem"]:has-text("复制链接")',
            '[aria-label*="复制"]',
        ],
        share_modal_selectors=[
            '[role="dialog"]', '[class*="share"]', '[class*="modal"]',
            '[class*="dialog"]',
        ],
        share_url_builder=lambda sid: build_share_url("yuanbao", sid),
        answer_selectors=[
            '[class*="hyc-common-markdown"]',
            '.agent-chat__list__content-wrapper [class*="markdown"]',
            '.agent-dialogue__content-wrapper [class*="markdown"]',
        ],
        message_selectors=[".agent-chat__list__item"],
    ),
    "deepseek": _adapter("deepseek", answers=[
        ".ds-assistant-message-main-content", ".ds-markdown",
    ], icons=[".ds-button"], messages=[".ds-message"]),
    "qwen": _adapter("qwen", answers=[
        ".answer-common-card", '[class*="answer-common-card"]',
    ], triggers=[
        # 2026-11-27 实测：千问新版回答工具栏只保留纯图标，分享入口是
        # 第 4 个 div.flex.size-6.cursor-pointer（右箭头 SVG），没有文字/
        # aria/title，hover 也不出 tooltip；旧版文字/aria 选择器全部扫不到。
        'div.flex.size-6.cursor-pointer:has(svg path[d^="M512 119.168"])',
        # 备用：分享图标紧跟在“点踩”图标（clipPath id="bad_svg__a"）后面。
        'div.flex.size-6.cursor-pointer:has(clipPath[id="bad_svg__a"]) + div.flex.size-6.cursor-pointer',
        # 旧版千问底部工具栏的“复制链接”直接入口；新版不存在。
        '.bottom-operate-bar button:has-text("复制链接")',
        '[class*="bottom-operate"] button:has-text("复制链接")',
        DEFAULT_TRIGGERS,
    ], icons=[
        "div.flex.size-6.cursor-pointer",
        'div.flex.size-6.cursor-pointer:has(svg path[d^="M512 119.168"])',
    ],
        # 新版工具栏存在时，不再先扫“复制链接”（千问大页面会白耗 40 秒
        # deadline，2026-11-20 起连续失败即因此）；旧版仍走原来的直接复制。
        preemptive=[
            'div.flex.size-6.cursor-pointer:has(svg path[d^="M512 119.168"])',
            'div.flex.size-6.cursor-pointer:has(clipPath[id="bad_svg__a"]) + div.flex.size-6.cursor-pointer',
        ],
        # 一轮回答里会有“思考卡 + 最终回答卡”两个 message-card，
        # 真正的一轮边界是 chat-answers-card-wrap。
        messages=[".chat-answers-card-wrap"]),
    "doubao": _adapter("doubao", answers=[
        '[data-testid="receive_message"] [class*="md-box-root"]',
        '[data-testid="receive_message"] [data-testid="message_text_content"]',
        '[data-testid="receive_message"]',
    ], triggers=[
        # 2026-11-09 实测：回答工具栏有直接分享按钮，优先精确命中。
        '[data-testid="message_action_share"]',
        DEFAULT_TRIGGERS,
    ], copies=[
        # 2026-11-16 实测：点分享后进入“选择对话”，底部出现
        # “分享图片 / 复制链接”；复制按钮是稳定 data-testid。
        'button[data-testid="thread_share_copy_btn"]',
        DEFAULT_COPIES,
    ], messages=['[data-testid="receive_message"]'],
        # 点击前扫描不到“复制链接”，只会白耗 deadline。
        pre_copy=False),
    "kimi": _adapter("kimi", answers=[
        # 2026-11-09 实测：回答单元是 .chat-content-item-assistant；
        # [class*="markdown"] 会命中正文里的 markdown-table，不能作为 scope。
        ".chat-content-item-assistant",
        ".segment-assistant",
    ], triggers=[
        # 2026-11-13 实测：新版 Kimi 的分享入口是无文字/aria 的图标按钮，
        # 图标 svg 带 name="Share_a"；只靠文本/aria 选择器会漏掉。
        'div.icon-button:has(svg[name="Share_a"])',
        '[role="button"]:has(svg[name="Share_a"])',
        'button:has(svg[name="Share_a"])',
        'svg[name="Share_a"]',
        DEFAULT_TRIGGERS,
    ], icons=[
        ".segment-assistant-actions .icon-button",
        "div.icon-button",
    ], messages=[
        ".chat-content-item-assistant", ".chat-content-item-user",
    ]),
}


@dataclass
class ShareCaptureResult:
    url: str = ""
    status: str = "missing"       # success | missing | blocked | private_only | captcha | timeout
    source: str = "none"          # network_api | clipboard | dom | page_url | none
    attempt: int = 0
    adapter: str = ""
    share_id: str = ""
    errors: list[str] = field(default_factory=list)
    duration_ms: int = 0
    # ---- 2026-11-12 诊断字段（写入 answer_records.raw.share_capture） ----
    answer_scope_selector: str = ""
    message_container_selector: str = ""
    scope_button_count: int = 0
    tried_selectors: list[str] = field(default_factory=list)
    direct_copy_found: bool = False
    clipboard_before: dict = field(default_factory=dict)
    clipboard_after: dict = field(default_factory=dict)
    final_source: str = ""
    # 仅用于失败诊断包，不写入数据库（可能较大且含当前回答正文）。
    scope_html: str = field(default="", repr=False)

    def to_meta(self) -> dict:
        return {
            "status": self.status,
            "source": self.source,
            "attempt": self.attempt,
            "adapter": self.adapter,
            "share_id": self.share_id,
            "errors": list(self.errors),
            "duration_ms": self.duration_ms,
            "answer_scope_selector": self.answer_scope_selector,
            "message_container_selector": self.message_container_selector,
            "scope_button_count": self.scope_button_count,
            "tried_selectors": list(self.tried_selectors)[:80],
            "direct_copy_found": self.direct_copy_found,
            "clipboard_before": dict(self.clipboard_before),
            "clipboard_after": dict(self.clipboard_after),
            "final_source": self.final_source or self.source,
        }


class ShareApiCapture:
    """监听分享创建接口；回调只记录 response，读取 body 放在主线程。"""

    def __init__(self, page, patterns: list[str]):
        self.page = page
        self.patterns = [p.strip().lower() for p in patterns if isinstance(p, str) and p.strip()]
        self._items: list[dict] = []
        self._attached = False
        self._on_response = self._handle_response

    def start(self) -> bool:
        if self._attached or not self.patterns:
            return False
        try:
            self.page.on("response", self._on_response)
            self._attached = True
            return True
        except Exception:
            return False

    def stop(self) -> None:
        if not self._attached:
            return
        try:
            self.page.remove_listener("response", self._on_response)
        except Exception:
            pass
        self._attached = False

    def _matches(self, url: str) -> bool:
        low = (url or "").lower()
        return any(p in low for p in self.patterns)

    def _handle_response(self, response) -> None:
        try:
            url = response.url or ""
            if not self._matches(url):
                return
            self._items.append({"url": url, "response": response})
        except Exception:
            pass

    def values(self) -> tuple[list[str], list[str]]:
        """返回 (完整分享 URL 列表, share ID 列表)。"""
        urls: list[str] = []
        ids: list[str] = []
        for item in self._items[-5:]:
            try:
                body = item["response"].body()
            except Exception:
                continue
            if not body:
                continue
            try:
                data = json.loads(body.decode("utf-8", "replace"))
            except (ValueError, UnicodeDecodeError):
                continue
            _walk_share_payload(data, urls, ids)
        return urls, ids


def _walk_share_payload(node: Any, urls: list[str], ids: list[str],
                        depth: int = 0) -> None:
    if depth > 8:
        return
    if isinstance(node, dict):
        for key, value in node.items():
            low = str(key or "").lower().replace("-", "_")
            if isinstance(value, str):
                text = value.strip()
                if not text:
                    continue
                if low in ("share_url", "shareurl", "share_link", "sharelink"):
                    urls.append(text)
                elif low in ("share_id", "shareid"):
                    ids.append(text)
                elif low in ("url", "link") and text.startswith("http") and (
                        "/share/" in text.lower() or "/s/" in text.lower()
                        or "/thread/" in text.lower()):
                    urls.append(text)
            elif isinstance(value, (int, float)) and low in ("share_id", "shareid"):
                ids.append(str(value))
            else:
                _walk_share_payload(value, urls, ids, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _walk_share_payload(item, urls, ids, depth + 1)


class ShareUrlCapturer:
    def __init__(self, page, platform_code: str, selectors: dict | None = None,
                 target_url: str = "", log: Callable[[str], None] | None = None,
                 captcha_check: Callable[[], str] | None = None,
                 clipboard_read: Callable[[], str] | None = None,
                 clipboard_clear: Callable[[], None] | None = None,
                 deadline_secs: float = DEADLINE_SECS,
                 diagnostics_dir: str = ""):
        self.page = page
        self.platform_code = (platform_code or "").strip().lower()
        self.selectors = selectors or {}
        self.target_url = (target_url or "").strip()
        self.log = log or (lambda _msg: None)
        self.captcha_check = captcha_check
        self._clipboard_read = clipboard_read or self._default_clipboard_read
        self._clipboard_clear = clipboard_clear or self._default_clipboard_clear
        self.adapter = ADAPTERS.get(self.platform_code) or _adapter(self.platform_code)
        self._scope_selector = '[data-ab-share-scope="1"]'
        # 最近一次点击的分享入口；用于优先绑定 aria-controls/aria-owns 面板。
        self._trigger_item: Any = None
        self.deadline_secs = max(1.0, float(deadline_secs or DEADLINE_SECS))
        self._deadline = 0.0
        self.diagnostics_dir = (diagnostics_dir or "").strip()
        self._message_scope_missing = False
        self._answer_scope_missing = False
        self._scope_answer_selector = ""
        self._scope_message_selector = ""

    def _expired(self) -> bool:
        return bool(self._deadline and time.monotonic() > self._deadline)

    # ---- 入口 ----
    def capture(self) -> ShareCaptureResult:
        started = time.time()
        self._deadline = time.monotonic() + self.deadline_secs
        result = ShareCaptureResult(adapter=self.platform_code or "generic")
        try:
            self._grant_clipboard()
        except Exception:
            pass
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if self._expired():
                result.status = "timeout"
                result.errors.append("deadline_exceeded")
                break
            result.attempt = attempt
            self._trigger_item = None
            self._message_scope_missing = False
            self._answer_scope_missing = False
            self._scope_answer_selector = ""
            self._scope_message_selector = ""
            attempt_errors: list[str] = []
            try:
                self._clear_panel_marks()
                self._close_overlay()
                self._clipboard_clear()
            except Exception:
                pass
            result.clipboard_before = self._clipboard_state()
            if not self._mark_answer_scope():
                if self._message_scope_missing:
                    attempt_errors.append("message_scope_not_found")
                if self._answer_scope_missing:
                    attempt_errors.append("answer_scope_not_found")
                result.errors.extend(dict.fromkeys(attempt_errors))
                self.page.wait_for_timeout(500)
                continue
            result.answer_scope_selector = self._scope_answer_selector
            result.message_container_selector = self._scope_message_selector
            result.scope_button_count = self._scope_button_count()
            capture = ShareApiCapture(self.page, self.adapter.share_api_patterns)
            capture.start()
            try:
                # 先快速探测当前回答行内可见的“复制链接”。千问/Kimi 的直接
                # 复制入口不需要先打开分享菜单；如果放到通用分享入口扫描之后，
                # 扫描会耗尽 deadline，私有链接分类和 clipboard_unchanged
                # 都不会被记录（Codex 2026-11-12 P0）。
                # 豆包等平台复制入口在分享选择栏里，点击前扫描只会耗 deadline。
                if (self.adapter.direct_copy_before_trigger
                        and not self._has_preemptive_trigger()
                        and self._try_direct_copy(result, attempt_errors)):
                    return self._finish(result, started)
                clicked = False
                if not self._expired():
                    clicked = self._click_share_trigger()
                if not clicked:
                    if not self._expired():
                        attempt_errors.append("share_trigger_not_found")
                else:
                    self.page.wait_for_timeout(500)
                    self._create_share_link()
                    self.page.wait_for_timeout(500)
                    self._click_copy()
                    self.page.wait_for_timeout(700)
                    if self.captcha_check:
                        hit = self.captcha_check() or ""
                        if hit:
                            result.status = "captcha"
                            result.errors.append(f"captcha:{hit[:80]}")
                            result.errors.extend(dict.fromkeys(attempt_errors))
                            break
                    error = self._share_error_text()
                    if error:
                        result.status = ("private_only"
                                         if "权限" in error or "关闭" in error
                                         else "blocked")
                        result.errors.append(f"share_error:{error[:80]}")
                        result.errors.extend(dict.fromkeys(attempt_errors))
                        break
                    # 1) 网络接口（最高优先级）
                    if self._accept_network(capture, result):
                        return self._finish(result, started)
                    # 2) 剪贴板混合文本
                    clipboard = self._clipboard_read() or ""
                    if self._accept_text(clipboard, result, "clipboard"):
                        return self._finish(result, started)
                    # 3) 分享弹窗内的 input/data-url/a[href]
                    if self._accept_modal(result):
                        return self._finish(result, started)
                # 4) 分享菜单打开后，再尝试菜单内的“复制链接”
                if clicked and not self._expired():
                    try:
                        self._close_overlay()
                        self._clear_panel_marks()
                    except Exception:
                        pass
                    if self._try_direct_copy(result, attempt_errors):
                        return self._finish(result, started)
                # 5) 当前公开会话地址（仅公开路径；私有地址会被规则拒绝）
                if self._accept_page_url(result):
                    return self._finish(result, started)
            finally:
                capture.stop()
                self._close_overlay()
                self._clear_panel_marks()
                self._trigger_item = None
            if self._expired():
                result.status = "timeout"
                attempt_errors.append("deadline_exceeded")
            result.errors.extend(dict.fromkeys(attempt_errors))
            if self._expired():
                break
        if result.status == "missing" and not result.errors:
            result.errors.append("share_url_not_found")
        result = self._finish(result, started)
        self._finalize_failure_diagnostics(result)
        return result

    @staticmethod
    def _finish(result: ShareCaptureResult, started: float) -> ShareCaptureResult:
        result.duration_ms = int((time.time() - started) * 1000)
        result.final_source = result.final_source or result.source
        return result

    # ---- 结果接收 ----
    def _accept_network(self, capture: ShareApiCapture,
                        result: ShareCaptureResult) -> bool:
        urls, ids = capture.values()
        for raw in urls:
            if self._accept_url(raw, result, "network_api"):
                return True
        for share_id in ids:
            built = (self.adapter.share_url_builder(share_id)
                     if self.adapter.share_url_builder else "")
            valid = normalize_share_url(built, self.platform_code)
            if valid:
                result.url = valid
                result.share_id = share_id
                result.status = "success"
                result.source = "network_api"
                result.final_source = "network_api"
                return True
        return False

    def _accept_text(self, text: str, result: ShareCaptureResult,
                     source: str = "clipboard") -> bool:
        valid = first_share_url_from_text(text or "", self.platform_code)
        if not valid:
            return False
        result.url = valid
        result.status = "success"
        result.source = source
        result.final_source = source
        return True

    def _accept_modal(self, result: ShareCaptureResult) -> bool:
        for raw in self._modal_values():
            if self._accept_url(raw, result, "dom"):
                return True
        return False

    def _accept_page_url(self, result: ShareCaptureResult) -> bool:
        try:
            page_url = self.page.url or ""
        except Exception:
            page_url = ""
        valid = normalize_share_url(page_url, self.platform_code)
        target = normalize_share_url(self.target_url, self.platform_code)
        if valid and valid != target:
            result.url = valid
            result.status = "success"
            result.source = "page_url"
            result.final_source = "page_url"
            return True
        return False

    def _accept_url(self, raw: str, result: ShareCaptureResult,
                    source: str) -> bool:
        valid = normalize_share_url(raw, self.platform_code)
        if not valid:
            return False
        result.url = valid
        result.status = "success"
        result.source = source
        result.final_source = source
        return True

    # ---- 直接“复制链接”兜底 ----
    def _clipboard_state(self) -> dict:
        try:
            text = self._clipboard_read() or ""
        except Exception:
            text = ""
        return {
            "length": len(text),
            "hash": (hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()[:16]
                     if text else ""),
        }

    def _wait_clipboard_change(self, before: dict, timeout: float = 2.0) -> dict:
        deadline = time.monotonic() + max(0.2, timeout)
        after = self._clipboard_state()
        while time.monotonic() < deadline:
            if after != before:
                return after
            self.page.wait_for_timeout(150)
            after = self._clipboard_state()
        return after

    def _try_direct_copy(self, result: ShareCaptureResult,
                         attempt_errors: list[str]) -> bool:
        """在当前 assistant 消息行内点“复制链接”，并要求剪贴板 hash 发生变化。"""
        selectors: list[str] = []
        configured = self.selectors.get("share_copy") or []
        if isinstance(configured, str):
            configured = [configured]
        for item in (*configured, *self.adapter.share_copy_selectors,
                     *DIRECT_COPY_SELECTORS):
            item = str(item or "").strip()
            if item:
                selectors.append(item)
        selectors = list(dict.fromkeys(selectors))
        containers = self._scope_containers()
        if containers:
            try:
                containers[0].hover(timeout=1200)
                self.page.wait_for_timeout(350)
            except Exception:
                pass
        for container in containers:
            for selector in selectors:
                if self._expired():
                    return False
                result.tried_selectors.append(selector)
                try:
                    item = self._visible_first(container.locator(selector))
                except Exception:
                    item = None
                if item is None or self._is_link(item) or self._is_noise(item):
                    continue
                try:
                    result.direct_copy_found = True
                    # 以“点击直接复制前”的剪贴板状态为准，避免把分享菜单
                    # 之前写入的内容误判成直接复制成功。
                    before = self._clipboard_state()
                    result.clipboard_before = before
                    item.click(timeout=2500)
                    after = self._wait_clipboard_change(before)
                    result.clipboard_after = after
                    text = self._clipboard_read() or ""
                    if after == before:
                        attempt_errors.append("clipboard_unchanged")
                        return False
                    if self._accept_text(text, result, "clipboard"):
                        return True
                    if re.search(r"https?://", text or ""):
                        attempt_errors.append("share_url_rejected")
                    return False
                except Exception:
                    continue
        if not result.direct_copy_found:
            # 纯图标按钮可能只有 tooltip。
            result.tried_selectors.extend(f"tooltip:{x}" for x in DIRECT_COPY_LABELS)
            if self._click_trigger_by_tooltip(DIRECT_COPY_LABELS[0]):
                result.direct_copy_found = True
                before = self._clipboard_state()
                result.clipboard_before = before
                after = self._wait_clipboard_change(before)
                result.clipboard_after = after
                if after == before:
                    attempt_errors.append("clipboard_unchanged")
                    return False
                if self._accept_text(self._clipboard_read() or "", result, "clipboard"):
                    return True
                attempt_errors.append("share_url_rejected")
                return False
            attempt_errors.append("copy_trigger_not_found")
        return False

    def _has_preemptive_trigger(self) -> bool:
        """平台改版后的已知分享入口是否已出现。

        千问新版工具栏没有“复制链接”文字入口，点击前全量扫描会在多个
        ancestor 容器上白耗 30-40 秒 deadline（2026-11-27）；这里只做
        两次选择器探测，命中就直接进入分享入口点击。
        """
        selectors = [str(s or "").strip()
                     for s in self.adapter.preemptive_trigger_selectors
                     if str(s or "").strip()]
        if not selectors:
            return False
        for container in self._scope_containers():
            if self._expired():
                return False
            for selector in selectors:
                try:
                    if self._visible_first(container.locator(selector)) is not None:
                        return True
                except Exception:
                    continue
        return False

    def _scope_button_count(self) -> int:
        try:
            scope = self.page.locator(self._scope_selector).last
            return int(scope.locator(self._control_selectors()).count())
        except Exception:
            return 0

    def _is_noise(self, item) -> bool:
        try:
            return bool(item.evaluate(
                "(el, sel) => !!el.closest(sel)", NOISE_SELECTOR))
        except Exception:
            return False

    def _finalize_failure_diagnostics(self, result: ShareCaptureResult) -> None:
        if result.status == "success":
            return
        try:
            scope = self.page.locator(self._scope_selector)
            if scope.count():
                result.scope_html = (scope.last.evaluate(
                    "el => el.outerHTML") or "")[:300_000]
        except Exception:
            pass
        if not self.diagnostics_dir:
            return
        try:
            folder = Path(self.diagnostics_dir) / (
                f"{time.strftime('%Y%m%d-%H%M%S')}-"
                f"{re.sub(r'[^A-Za-z0-9_-]', '_', self.platform_code or 'platform')}-share")
            suffix = 1
            base = folder
            while folder.exists():
                suffix += 1
                folder = Path(f"{base}-{suffix}")
            folder.mkdir(parents=True, exist_ok=False)
            (folder / "scope.html").write_text(
                result.scope_html or "", encoding="utf-8")
            (folder / "meta.json").write_text(
                json.dumps(result.to_meta(), ensure_ascii=False, indent=2),
                encoding="utf-8")
        except Exception:
            pass

    # ---- 当前回答定位 ----
    def _answer_selectors(self) -> list[str]:
        out: list[str] = []
        answer = str(self.selectors.get("answer") or "").strip()
        if answer and answer.lower() not in ("main", "body", "html"):
            out.append(answer)
        candidates = self.selectors.get("answer_candidates") or []
        if isinstance(candidates, str):
            candidates = [candidates]
        for item in candidates:
            item = str(item or "").strip()
            if item and item.lower() not in ("main", "body", "html"):
                out.append(item)
        out.extend(self.adapter.answer_selectors)
        if not out:
            # 没有平台专用回答选择器时，退到最后一个 markdown/answer 容器，
            # 仍然只在消息容器内找分享按钮，不使用全页最后一个按钮。
            out = ['[class*="markdown"]', '[class*="answer"]']
        return list(dict.fromkeys(out))

    def _mark_answer_scope(self) -> bool:
        """标记当前轮 assistant 消息范围。

        优先使用 adapter.message_selectors（Kimi=.chat-content-item-assistant、
        千问=.chat-answers-card-wrap），取最后一条“包含可见回答正文”的消息容器；
        精确容器命中时不再退回整页聊天列表。无 adapter 消息容器的旧平台才退回
        正文选择器 + 通用父容器逻辑。
        """
        selectors = self._answer_selectors()
        if self.adapter.message_selectors:
            for msg_selector in self.adapter.message_selectors:
                try:
                    loc = self.page.locator(msg_selector)
                    count = loc.count()
                except Exception:
                    continue
                chosen = None
                for i in range(count):
                    node = loc.nth(i)
                    try:
                        if not node.is_visible():
                            continue
                        if not self._contains_visible_answer(node, selectors):
                            continue
                        chosen = node
                    except Exception:
                        continue
                if chosen is not None:
                    try:
                        chosen.evaluate(
                            """el => {
                              document.querySelectorAll('[data-ab-share-scope]')
                                .forEach(x => x.removeAttribute('data-ab-share-scope'));
                              el.setAttribute('data-ab-share-scope', '1');
                            }"""
                        )
                        self._scope_message_selector = msg_selector
                        self._scope_answer_selector = msg_selector
                        return True
                    except Exception:
                        continue
            # 平台声明了消息容器却没有命中：记录分类，再按正文选择器兜底。
            self._message_scope_missing = True
        try:
            ok = bool(self.page.evaluate(
                """(selectors) => {
                  const visible = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden';
                  };
                  const scopeSel = '[data-message-id], '
                    + '[data-testid*="receive_message"], '
                    + '[class*="list__item"], [class*="chat-item"], '
                    + '[class*="conversation-item"], [class*="message"], '
                    + '[class*="conv-item"], [class*="dialogue"], '
                    + '[class*="answer-card"], article';
                  const mark = node => {
                    // 从父节点开始找消息容器，避免把“正文节点自身”当成容器，
                    // 导致分享按钮（在正文外的消息工具栏）落在范围之外。
                    let container = node.parentElement
                      ? node.parentElement.closest(scopeSel) : null;
                    if (!container) container = node.closest(scopeSel);
                    if (!container || container === document.body) container = node;
                    document.querySelectorAll('[data-ab-share-scope]')
                      .forEach(el => el.removeAttribute('data-ab-share-scope'));
                    container.setAttribute('data-ab-share-scope', '1');
                    return true;
                  };
                  // 元宝等平台的引用/来源卡也会命中 markdown 选择器；它们不是正文，
                  // 必须排除，否则会把范围标到来源卡上，找不到分享工具栏。
                  const noise = el => {
                    const cls = String(el.className || '');
                    if (/ref-list|ref_card|ref-item|reference|source|citation|site-logo/i.test(cls)) {
                      return true;
                    }
                    return !!el.closest(
                      '[class*="ref-list"], [class*="ref_card"], [class*="reference"], '
                      + '[class*="citation"]');
                  };
                  for (const sel of selectors) {
                    try {
                      const els = [...document.querySelectorAll(sel)]
                        .filter(visible).filter(el => !noise(el));
                      if (els.length) {
                        mark(els[els.length - 1]);
                        return sel;
                      }
                    } catch (e) {}
                  }
                  return '';
                }""",
                selectors,
            ))
        except Exception:
            ok = ""
        if ok:
            self._scope_answer_selector = str(ok)
            return True
        self._answer_scope_missing = True
        return False

    @staticmethod
    def _contains_visible_answer(node, answer_selectors: list[str]) -> bool:
        try:
            return bool(node.evaluate(
                """(el, selectors) => {
                  const visible = x => {
                    if (!x) return false;
                    const r = x.getBoundingClientRect();
                    const cs = getComputedStyle(x);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden';
                  };
                  for (const sel of selectors) {
                    try {
                      if (el.matches(sel) && visible(el)) return true;
                      for (const child of el.querySelectorAll(sel)) {
                        if (visible(child)) return true;
                      }
                    } catch (e) {}
                  }
                  return false;
                }""",
                answer_selectors,
            ))
        except Exception:
            return False

    # ---- 点击 ----
    def _visible_first(self, locator) -> Any:
        try:
            count = locator.count()
        except Exception:
            return None
        for i in range(count):
            try:
                item = locator.nth(i)
                if item.is_visible():
                    return item
            except Exception:
                continue
        return None

    def _click_share_trigger(self) -> bool:
        configured = self.selectors.get("share_trigger") or []
        if isinstance(configured, str):
            configured = [configured]
        # 适配器的精确入口（如豆包 data-testid）优先于通用文字选择器。
        triggers = list(dict.fromkeys(
            [*self.adapter.share_trigger_selectors, *configured]))
        if not triggers:
            triggers = [DEFAULT_TRIGGERS]
        scope = self.page.locator(self._scope_selector)
        # 许多平台工具栏只在鼠标移入当前回答后渲染；250ms 对千问的
        # 纯图标工具栏不够，会在图标渲染前扫描完并进入失败重试。
        try:
            scope.last.hover(timeout=1500)
            self.page.wait_for_timeout(700)
        except Exception:
            pass
        for container in self._scope_containers():
            for selector in triggers:
                selector = str(selector or "").strip()
                if not selector:
                    continue
                try:
                    item = self._visible_first(container.locator(selector))
                except Exception:
                    item = None
                if item is None or self._is_link(item) or self._is_noise(item):
                    continue
                try:
                    # 记录点击前的可见面板；只有点击后新出现/新可见的面板才算本次分享面板。
                    self._mark_visible_panels()
                    item.click(timeout=2500)
                    self._trigger_item = item
                    return True
                except Exception:
                    continue
        # DeepSeek/千问/Kimi 等平台使用无 aria/title/text 的纯图标按钮，
        # 只有 hover 后 tooltip 才是“分享”；必须在当前消息行内识别。
        if self._click_trigger_by_tooltip("分享"):
            return True
        # 豆包等可能把分享收在“更多”菜单里。
        return self._click_share_in_more_menu()

    def _scope_fingerprint(self, scope) -> dict:
        """用当前回答容器的 data-testid/稳定 class 作为“同一消息”指纹。"""
        try:
            return scope.evaluate(
                """el => {
                  const skip = /^(flex|grid|relative|absolute|fixed|w-full|h-full|block|inline|hidden|items-center|justify-center|rounded|group|contents)$/i;
                  const cls = [...el.classList].find(c => c.length >= 6 && !skip.test(c)) || '';
                  return {
                    testid: el.getAttribute('data-testid') || '',
                    cls: cls,
                    tag: (el.tagName || '').toLowerCase(),
                  };
                }"""
            ) or {}
        except Exception:
            return {}

    def _count_same_message(self, parent, fp: dict) -> int:
        try:
            if fp.get("testid"):
                return parent.locator(
                    f'[data-testid="{fp["testid"]}"]').count()
            if fp.get("cls"):
                return parent.locator(f'[class~="{fp["cls"]}"]').count()
            if fp.get("tag"):
                return parent.locator(fp["tag"]).count()
        except Exception:
            pass
        return 1

    def _count_turns(self, parent) -> int:
        """父容器里有几条同轮/同消息元素；0 表示父节点自己就是消息行。"""
        total = 0
        for selector in self.adapter.message_selectors:
            try:
                total += parent.locator(selector).count()
            except Exception:
                continue
        return total

    def _inside_turn(self, node) -> bool:
        for selector in self.adapter.message_selectors:
            try:
                if node.evaluate("(el, sel) => !!el.closest(sel)", selector):
                    return True
            except Exception:
                continue
        return False

    def _scope_containers(self) -> list[Any]:
        """当前消息行：scope + 父节点，直到父节点里出现第二条消息/轮次。

        可以向上找到正文卡片的兄弟工具栏/sticky action bar（最多 8 层），
        但一旦父节点包含第二条消息、侧栏/历史列表或到达 body/html 就停止，
        避免点到上一条回答或侧栏会话的分享按钮。
        """
        scope = self.page.locator(self._scope_selector)
        try:
            if not scope.count():
                return []
        except Exception:
            return []
        first = scope.last
        fp = self._scope_fingerprint(first)
        use_turns = bool(self.adapter.message_selectors)
        out = [first]
        current = first
        for _ in range(8):
            try:
                parent = current.locator("xpath=..")
                if not parent.count():
                    break
                if parent.evaluate(
                    """el => {
                      const tag = (el.tagName || '').toLowerCase();
                      if (tag === 'body' || tag === 'html' || tag === 'main') return true;
                      return el.matches(
                        'aside, [role="navigation"], [class~="sidebar"], '
                        + '[class*="sidebar-"], [class*="sidebar_"], '
                        + '[class*="conv-list"], [class*="history-list"]');
                    }"""
                ):
                    break
                count = self._count_turns(parent) if use_turns else 0
                if count == 0 and not (use_turns and self._inside_turn(parent)):
                    # 平台消息选择器没命中的 DOM 漂移场景，退回 scope 指纹，
                    # 不能把“0”当成安全而一路爬到整个消息列表。
                    count = self._count_same_message(parent, fp)
                if count > 1:
                    break
            except Exception:
                break
            out.append(parent)
            current = parent
        return out

    def _control_selectors(self) -> str:
        selectors = [
            'button', '[role="button"]', '[aria-label]', '[title]',
            '.ds-button', 'div.cursor-pointer', '.icon-button',
        ]
        selectors.extend(self.adapter.share_icon_selectors)
        return ", ".join(dict.fromkeys(s for s in selectors if s))

    def _is_link(self, item) -> bool:
        """链接和链接内部元素一律不点：引用预览卡也可能出现“分享”字样。"""
        try:
            return bool(item.evaluate(
                "el => !!(el.tagName === 'A' || el.closest('a[href]'))"))
        except Exception:
            return True

    def _visible_tooltip_text(self) -> str:
        try:
            return str(self.page.evaluate(
                """() => {
                  const visible = el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden'
                      && Number(cs.opacity || 1) > 0.05;
                  };
                  return [...document.querySelectorAll(
                    '[role="tooltip"], [class*="tooltip"], [class*="Tooltip"]'
                  )].filter(visible)
                    .map(el => (el.innerText || el.textContent || '').trim())
                    .filter(Boolean).join(' ');
                }"""
            ) or "")
        except Exception:
            return ""

    def _tooltip_boxes(self) -> list[dict]:
        try:
            return list(self.page.evaluate(
                """() => {
                  const visible = el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden'
                      && Number(cs.opacity || 1) > 0.05;
                  };
                  return [...document.querySelectorAll(
                    '[role="tooltip"], [class*="tooltip"], [class*="Tooltip"]'
                  )].filter(visible).map(el => {
                    const r = el.getBoundingClientRect();
                    return {
                      text: (el.innerText || el.textContent || '')
                        .replace(/\\s+/g, ' ').trim().slice(0, 200),
                      rect: [r.left, r.top, r.width, r.height],
                    };
                  }).filter(x => x.text);
                }"""
            ) or [])
        except Exception:
            return []

    @staticmethod
    def _tip_key(text: str, rect: Any) -> tuple[str, tuple[float, ...]]:
        values = list(rect or [0, 0, 0, 0])[:4]
        try:
            coords = tuple(round(float(v), 1) for v in values)
        except (TypeError, ValueError):
            coords = (0.0, 0.0, 0.0, 0.0)
        return (" ".join(str(text or "").split()), coords)

    def _tooltip_state(self) -> set[tuple[str, tuple[float, ...]]]:
        state: set[tuple[str, tuple[float, ...]]] = set()
        for tip in self._tooltip_boxes():
            text = " ".join(str(tip.get("text") or "").split())
            if text:
                state.add(self._tip_key(text, tip.get("rect")))
        return state

    def _wait_tooltips_clear(
            self, timeout_ms: float = TOOLTIP_CLEAR_TIMEOUT_MS) -> bool:
        """鼠标移开后等待可见 tooltip 清空；返回是否在超时前清空。"""
        end = time.monotonic() + max(0.0, float(timeout_ms)) / 1000.0
        while True:
            if not self._tooltip_boxes():
                return True
            if time.monotonic() >= end or self._expired():
                return False
            try:
                self.page.wait_for_timeout(50)
            except Exception:
                return False

    def _tooltip_for_control(self, item, baseline=None) -> str:
        """只读取属于刚 hover 控件的 tooltip，不做全页文本拼接。

        baseline 是 hover 前已可见的 (文本, 几何) 集合；几何匹配到的 tooltip
        若与 baseline 完全相同，说明它是上一个控件遗留的旧 tooltip，必须丢弃。
        """
        try:
            ids = str(item.get_attribute("aria-describedby") or "").split()
        except Exception:
            ids = []
        if ids:
            # aria-describedby 是控件与 tooltip 的显式绑定，不受 baseline 影响。
            try:
                text = self.page.evaluate(
                    """(ids) => ids.map(id => {
                        const el = document.getElementById(id);
                        if (!el) return '';
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        const visible = r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden';
                        return visible ? (el.innerText || el.textContent || '') : '';
                      }).filter(Boolean).join(' ')""",
                    ids,
                )
                text = " ".join(str(text or "").split())
                if text:
                    return text
            except Exception:
                pass
        try:
            box = item.bounding_box()
        except Exception:
            box = None
        if not box:
            return ""
        cx = box["x"] + box["width"] / 2
        cy = box["y"] + box["height"] / 2
        best: tuple[float, str] | None = None
        for tip in self._tooltip_boxes():
            text = " ".join(str(tip.get("text") or "").split())
            if not text or len(text) > TOOLTIP_MAX_CHARS:
                continue
            rect = tip.get("rect") or [0, 0, 0, 0]
            if baseline and self._tip_key(text, rect) in baseline:
                # 旧 tooltip 还没消失；不能把它当成当前控件的 tooltip。
                continue
            tcx = float(rect[0]) + float(rect[2]) / 2
            tcy = float(rect[1]) + float(rect[3]) / 2
            dist = abs(tcx - cx) + abs(tcy - cy)
            if dist > TOOLTIP_MAX_DISTANCE:
                continue
            if best is None or dist < best[0]:
                best = (dist, text)
        return best[1] if best else ""

    @staticmethod
    def _tooltip_matches(tip: str, label: str) -> bool:
        tip = " ".join((tip or "").split())
        if not tip or any(word in tip for word in ERROR_WORDS):
            return False
        if label.lower() == "more":
            return tip.strip().lower() == "more"
        return tip == label or tip.startswith(label + " ")

    def _control_matches_tooltip(self, item, labels: tuple[str, ...]) -> bool:
        """hover 单个控件并判断 tooltip；不点击。"""
        has_aria = bool(item.get_attribute("aria-describedby"))
        try:
            self.page.mouse.move(1, 1)
        except Exception:
            pass
        # 先等旧 tooltip 消失；超时未消失则记录 baseline，
        # hover 后只接受新出现/发生变化的 tooltip。
        cleared = self._wait_tooltips_clear()
        baseline = set() if cleared else self._tooltip_state()
        item.hover(timeout=600)
        self.page.wait_for_timeout(
            ARIA_TOOLTIP_WAIT_MS if has_aria else TOOLTIP_WAIT_MS)
        tip = self._tooltip_for_control(item, baseline)
        if any(self._tooltip_matches(tip, label) for label in labels):
            return True
        if not tip:
            # 冷页面 / 旧 tooltip 未消失时，新 tooltip 可能渲染得更慢。
            end = time.monotonic() + TOOLTIP_REFRESH_TIMEOUT_MS / 1000.0
            while time.monotonic() < end and not self._expired():
                self.page.wait_for_timeout(100)
                tip = self._tooltip_for_control(item, baseline)
                if any(self._tooltip_matches(tip, label) for label in labels):
                    return True
        return False

    def _find_control_by_tooltip(self, labels: tuple[str, ...]) -> Any:
        """在当前消息行内找到 tooltip 等于目标文案的控件；不点击。

        先扫描平台已知的纯图标选择器（千问 div.cursor-pointer、Kimi
        .icon-button 等），再退回完整控件集合；纯图标入口通常排在工具栏
        末尾，完整扫描容易在 deadline 前扫不到。
        """
        total = 0
        groups: list[str] = []
        icon_sels = [str(s).strip() for s in self.adapter.share_icon_selectors
                     if str(s).strip()]
        if icon_sels:
            groups.append(", ".join(dict.fromkeys(icon_sels)))
        groups.append(self._control_selectors())
        for group in groups:
            for container in self._scope_containers():
                if self._expired() or total >= MAX_CONTROLS_TOTAL:
                    return None
                try:
                    controls = container.locator(group)
                    count = controls.count()
                except Exception:
                    continue
                start = max(0, count - MAX_CONTROLS_PER_CONTAINER)
                for i in range(start, count):
                    if self._expired() or total >= MAX_CONTROLS_TOTAL:
                        return None
                    item = controls.nth(i)
                    try:
                        if not item.is_visible() or self._is_link(item):
                            continue
                        total += 1
                        if self._control_matches_tooltip(item, labels):
                            return item
                    except Exception:
                        continue
        return None

    def _click_trigger_by_tooltip(self, label: str) -> bool:
        item = self._find_control_by_tooltip((label,))
        if item is None or self._is_noise(item):
            return False
        try:
            self._mark_visible_panels()
            item.click(timeout=2000)
            self._trigger_item = item
            return True
        except Exception:
            return False

    def _visible_menus_near(self, item) -> list[Any]:
        try:
            box = item.bounding_box()
        except Exception:
            box = None
        roots: list[Any] = []
        for selector in (
            '[role="menu"]', '[role="dialog"]', '[class*="menu"]',
            '[class*="popover"]', '[class*="dropdown"]',
        ):
            try:
                loc = self.page.locator(selector)
                count = loc.count()
                for i in range(count - 1, max(-1, count - 21), -1):
                    node = loc.nth(i)
                    if not node.is_visible():
                        continue
                    if box:
                        try:
                            nb = node.bounding_box()
                        except Exception:
                            nb = None
                        if nb and (nb["y"] > box["y"] + 600
                                   or nb["y"] + nb["height"] < box["y"] - 600):
                            continue
                    roots.append(node)
            except Exception:
                continue
            if len(roots) >= 6:
                break
        return roots[:6]

    def _click_text_in_roots(self, roots: list[Any], label: str) -> bool:
        for root in roots:
            try:
                clicked = bool(root.evaluate(
                    """(root, label) => {
                      const vis = el => {
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden';
                      };
                      const norm = el => (el.innerText || el.textContent || '')
                        .replace(/\\s+/g, '').trim();
                      // 分享确认/复制阶段排除链接：面板内同名 a[href] 可能触发导航。
                      const isLink = el => !!el.closest('a[href]');
                      const nodes = [...root.querySelectorAll(
                        'button,[role="menuitem"],[role="button"],div,span'
                      )].filter(vis).filter(el => !isLink(el));
                      const el = nodes.find(e => norm(e) === label
                        && (e.children.length === 0 || e.tagName === 'BUTTON'
                            || e.getAttribute('role')));
                      if (!el) return false;
                      el.click();
                      return true;
                    }""",
                    label,
                ))
                if clicked:
                    self.page.wait_for_timeout(400)
                    return True
            except Exception:
                continue
        return False

    def _find_more_control(self) -> Any:
        """先按文字/aria/title 找“更多”，再按 tooltip 找纯图标“更多”。"""
        for container in self._scope_containers():
            if self._expired():
                return None
            try:
                controls = container.locator(
                    'button, [role="button"], [aria-label], [title]')
                count = controls.count()
            except Exception:
                continue
            for i in range(max(0, count - MAX_CONTROLS_PER_CONTAINER), count):
                item = controls.nth(i)
                try:
                    if (not item.is_visible() or self._is_link(item)
                            or self._is_noise(item)):
                        continue
                    value = " ".join((
                        str(item.inner_text(timeout=300) or ""),
                        str(item.get_attribute("aria-label") or ""),
                        str(item.get_attribute("title") or ""),
                    ))
                    if "更多" in value or "more" in value.lower():
                        return item
                except Exception:
                    continue
        return self._find_control_by_tooltip(("更多", "more"))

    def _click_share_in_more_menu(self) -> bool:
        item = self._find_more_control()
        if item is None:
            return False
        try:
            item.click(timeout=2000)
            self.page.wait_for_timeout(400)
            # “更多”菜单本身是本次点击打开的浮层；标记为 baseline，
            # 之后只把点击“分享”后新出现的面板当作分享面板。
            self._mark_visible_panels()
            roots = self._visible_menus_near(item)
            for root in roots:
                if self._click_text_in_roots([root], "分享"):
                    self._trigger_item = None
                    return True
            # 菜单里没有分享：关闭菜单，避免影响后续扫描。
            try:
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(200)
            except Exception:
                pass
        except Exception:
            pass
        return False

    def _clear_panel_marks(self) -> None:
        try:
            self.page.evaluate(
                """() => {
                  document.querySelectorAll(
                    '[data-ab-overlay-before], [data-ab-share-panel], '
                    + '[data-ab-share-panel-priority]'
                  ).forEach(el => {
                    el.removeAttribute('data-ab-overlay-before');
                    el.removeAttribute('data-ab-share-panel');
                    el.removeAttribute('data-ab-share-panel-priority');
                  });
                }"""
            )
        except Exception:
            pass

    def _mark_visible_panels(self) -> None:
        """给点击分享入口前已可见的浮层打 baseline 标记。"""
        try:
            self.page.evaluate(
                """(selectors) => {
                  const vis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    if (!(r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden'
                          && Number(cs.opacity || 1) > 0.05)) return false;
                    // 页面级永久容器 / 侧栏按钮不算分享面板。
                    if (el.matches('button, a[href], [role="button"], [role="menuitem"]')) {
                      return false;
                    }
                    const scope = document.querySelector('[data-ab-share-scope]');
                    if (scope && el.contains(scope)) return false;
                    return r.width * r.height < window.innerWidth * window.innerHeight * 0.95;
                  };
                  for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                      if (vis(el)) el.setAttribute('data-ab-overlay-before', '1');
                    }
                  }
                  // 自定义分享栏（如 DeepSeek 底部“创建分享链接”条）没有
                  // dialog/menu 语义；把点击前已存在的同名确认按钮也标为旧元素，
                  // 之后只接受点击后新出现的同名按钮。
                  const labels = ['创建分享链接', '创建并复制', '复制链接', '复制分享链接'];
                  const normText = el => (el.textContent || '')
                    .replace(/\\s+/g, '').trim();
                  const visText = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden'
                      && Number(cs.opacity || 1) > 0.05;
                  };
                  for (const el of document.querySelectorAll(
                      'button, [role="button"], [role="menuitem"], div, span')) {
                    // 先用 textContent 粗筛，避免对整页元素逐个 getComputedStyle。
                    if (!labels.includes(normText(el))) continue;
                    if (!visText(el)) continue;
                    if (el.children.length === 0 || el.tagName === 'BUTTON'
                        || el.getAttribute('role')) {
                      el.setAttribute('data-ab-overlay-before', '1');
                    }
                  }
                }""",
                list(PANEL_SELECTORS),
            )
        except Exception:
            pass

    def _tag_new_panels(self) -> None:
        """把点击后新出现/新可见的浮层标记为本次分享面板。"""
        try:
            self.page.evaluate(
                """(selectors) => {
                  const vis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    if (!(r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden'
                          && Number(cs.opacity || 1) > 0.05)) return false;
                    if (el.matches('button, a[href], [role="button"], [role="menuitem"]')) {
                      return false;
                    }
                    const scope = document.querySelector('[data-ab-share-scope]');
                    if (scope && el.contains(scope)) return false;
                    return r.width * r.height < window.innerWidth * window.innerHeight * 0.95;
                  };
                  const candidates = [];
                  for (const sel of selectors) {
                    for (const el of document.querySelectorAll(sel)) {
                      if (!vis(el)) continue;
                      if (el.hasAttribute('data-ab-overlay-before')) continue;
                      if (el.hasAttribute('data-ab-share-panel')) continue;
                      candidates.push(el);
                    }
                  }
                  // 页面上可能有大量 class 含 menu/panel 的普通节点；只标记
                  // 最像浮层的少量节点，避免后续 locator 逐个 is_visible 卡死。
                  const score = el => {
                    const cls = String(el.className || '');
                    let value = 0;
                    if (el.matches('[role="dialog"], [role="menu"]')) value += 5;
                    if (/share|modal|dialog|popover|dropdown|drawer/i.test(cls)) {
                      value += 3;
                    }
                    const r = el.getBoundingClientRect();
                    if (r.width * r.height
                        < window.innerWidth * window.innerHeight * 0.5) {
                      value += 1;
                    }
                    return value;
                  };
                  candidates.sort((a, b) => score(b) - score(a));
                  for (const el of candidates.slice(0, 12)) {
                    el.setAttribute('data-ab-share-panel', '1');
                  }
                }""",
                list(PANEL_SELECTORS),
            )
        except Exception:
            pass

    def _mark_trigger_panels(self) -> None:
        """优先绑定入口的 aria-controls/aria-owns，或入口最近的浮层根节点。"""
        item = self._trigger_item
        if item is None:
            return
        try:
            # 点击分享后入口可能已被重渲染/移除；短超时，避免 locator
            # 默认等待 30 秒 × 多次调用把整个 capture 卡到数分钟。
            ids = " ".join(
                str(item.get_attribute(name, timeout=800) or "")
                for name in ("aria-controls", "aria-owns")
            ).split()
        except Exception:
            self._trigger_item = None
            return
        if ids:
            try:
                self.page.evaluate(
                    """(ids) => {
                      const vis = el => {
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        return !!(r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden');
                      };
                      for (const id of ids) {
                        const el = document.getElementById(id);
                        if (!el || !vis(el)) continue;
                        if (el.hasAttribute('data-ab-overlay-before')) continue;
                        el.setAttribute('data-ab-share-panel', '1');
                        el.setAttribute('data-ab-share-panel-priority', '1');
                      }
                    }""",
                    ids,
                )
            except Exception:
                pass
        try:
            item.evaluate(
                """el => {
                  const vis = node => {
                    const r = node.getBoundingClientRect();
                    const cs = getComputedStyle(node);
                    return !!(r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden');
                  };
                  const sel = '[role="dialog"], [role="menu"], [class*="share"], '
                    + '[class*="modal"], [class*="dialog"], [class*="popover"], '
                    + '[class*="dropdown"], [class*="drawer"], [class*="panel"]';
                  const scope = document.querySelector('[data-ab-share-scope]');
                  let root = el.parentElement ? el.parentElement.closest(sel) : null;
                  while (root) {
                    if (vis(root) && !root.hasAttribute('data-ab-overlay-before')
                        && !(scope && root.contains(scope))) {
                      root.setAttribute('data-ab-share-panel', '1');
                      root.setAttribute('data-ab-share-panel-priority', '1');
                      break;
                    }
                    root = root.parentElement ? root.parentElement.closest(sel) : null;
                  }
                }""",
                timeout=800,
            )
        except Exception:
            pass

    def _visible_share_panels(self) -> bool:
        """页面上是否存在分享/弹窗语义的可见浮层（含上一轮遗留面板）。"""
        try:
            return bool(self.page.evaluate(
                """(selectors) => {
                  const vis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    if (!(r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden'
                          && Number(cs.opacity || 1) > 0.05)) return false;
                    if (el.matches('button, a[href], [role="button"], [role="menuitem"]')) {
                      return false;
                    }
                    const scope = document.querySelector('[data-ab-share-scope]');
                    if (scope && el.contains(scope)) return false;
                    return r.width * r.height < window.innerWidth * window.innerHeight * 0.95;
                  };
                  return selectors.some(sel =>
                    [...document.querySelectorAll(sel)].some(vis));
                }""",
                list(SHARE_PANEL_SELECTORS),
            ))
        except Exception:
            return False

    def _has_visible_overlay(self) -> bool:
        try:
            return bool(self.page.evaluate(
                """(selectors) => {
                  const vis = el => {
                    if (!el) return false;
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    if (!(r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden'
                          && Number(cs.opacity || 1) > 0.05)) return false;
                    if (el.matches('button, a[href], [role="button"], [role="menuitem"]')) {
                      return false;
                    }
                    const scope = document.querySelector('[data-ab-share-scope]');
                    if (scope && el.contains(scope)) return false;
                    return r.width * r.height < window.innerWidth * window.innerHeight * 0.95;
                  };
                  return selectors.some(sel =>
                    [...document.querySelectorAll(sel)].some(vis));
                }""",
                list(CLOSE_OVERLAY_SELECTORS),
            ))
        except Exception:
            return False

    def _modal_roots(self) -> list[Any]:
        """只返回本次分享点击后新出现/新可见的面板，不读取旧面板。"""
        return self._share_panel_roots()

    def _click_copy_outside_answer(self) -> bool:
        """在自定义分享栏内点“复制链接”：必须是新出现、在浮动容器内、非正文/链接。"""
        try:
            return bool(self.page.evaluate(
                """() => {
                  const vw = window.innerWidth;
                  const vh = window.innerHeight;
                  const labels = ['复制链接', '复制分享链接'];
                  const vis = el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden'
                      && Number(cs.opacity || 1) > 0.05
                      && r.left >= 0 && r.top >= 0
                      && r.right <= vw && r.bottom <= vh;
                  };
                  const norm = el => (el.innerText || el.textContent || '')
                    .replace(/\\s+/g, '').trim();
                  const isBottomBar = node => {
                    const r = node.getBoundingClientRect();
                    return r.height > 0 && r.height <= 140
                      && r.width >= window.innerWidth * 0.4
                      && r.top >= window.innerHeight * 0.5
                      && r.bottom >= window.innerHeight - 40;
                  };
                  const nearestFloat = el => {
                    let node = el;
                    for (let i = 0; i < 8 && node; i++) {
                      if (node.hasAttribute('data-ab-share-panel')
                          || node.hasAttribute('data-ab-overlay-before')) {
                        return node;
                      }
                      const pos = getComputedStyle(node).position;
                      if (pos === 'fixed' || pos === 'absolute'
                          || pos === 'sticky' || isBottomBar(node)) {
                        return node;
                      }
                      node = node.parentElement;
                    }
                    return null;
                  };
                  const bad = el => {
                    if (el.closest('[data-ab-share-scope]')) return true;
                    if (el.closest('a[href]')) return true;
                    // Kimi 根节点有 has-sidebar / sidebar-interactive 类；
                    // 若命中的“侧栏”容器包含当前回答 scope，说明它是页面
                    // 根节点而不是侧栏，不能整页排除。
                    const chrome = el.closest('aside, [role="navigation"], '
                        + '[class~="sidebar"], [class*="sidebar-"], '
                        + '[class*="sidebar_"], [class*="history"], '
                        + '[class*="conv-list"], [class*="recent"], '
                        + '[class*="markdown"]');
                    if (chrome) {
                      const scope = document.querySelector('[data-ab-share-scope]');
                      if (!(scope && chrome.contains(scope))) return true;
                    }
                    const root = nearestFloat(el);
                    // 只看最近浮层祖先：新分享栏可能渲染在点击前已存在的
                    // portal 容器里，但栏本身是新出现的、没有旧标记。
                    return !root || root.hasAttribute('data-ab-overlay-before');
                  };
                  for (const el of document.querySelectorAll(
                      'button, [role="button"], [role="menuitem"], div, span')) {
                    if (!(el.textContent || '').replace(/\\s+/g, '').trim()
                        .match(/^(复制链接|复制分享链接)$/)) continue;
                    if (norm(el) !== '复制链接' && norm(el) !== '复制分享链接') continue;
                    if (!(el.children.length === 0 || el.tagName === 'BUTTON'
                          || el.getAttribute('role'))) continue;
                    if (!vis(el)) continue;
                    if (bad(el)) continue;
                  el.click();
                    return true;
                  }
                  return false;
                }"""
            ))
        except Exception:
            return False

    def _click_copy(self) -> bool:
        copies = self.selectors.get("share_copy") or self.adapter.share_copy_selectors
        if isinstance(copies, str):
            copies = [copies]
        # 平台精确复制入口（如豆包 thread_share_copy_btn）：点击分享后才会
        # 显示，直接按 data-testid 命中，避免整页文字扫描拖慢/超时。
        precise: list[str] = []
        for source in (copies, self.adapter.share_copy_selectors):
            if isinstance(source, str):
                source = [source]
            precise.extend(str(x or "").strip() for x in (source or []))
        for selector in precise:
            selector = str(selector or "").strip()
            if "data-testid" not in selector:
                continue
            if self._expired():
                return False
            try:
                item = self._visible_first(self.page.locator(selector))
            except Exception:
                item = None
            if item is None or self._is_link(item):
                continue
            try:
                item.click(timeout=2500)
                self.page.wait_for_timeout(500)
                return True
            except Exception:
                continue
        for root in self._modal_roots():
            for selector in copies:
                selector = str(selector or "").strip()
                if not selector:
                    continue
                try:
                    item = self._visible_first(root.locator(selector))
                except Exception:
                    item = None
                if item is None or self._is_link(item) or self._is_noise(item):
                    continue
                try:
                    item.click(timeout=2500)
                    self.page.wait_for_timeout(500)
                    return True
                except Exception:
                    continue
        # 兜底 1：自定义分享栏（千问底部“复制链接”）没有 dialog/menu 语义，
        # 用一次页面内扫描找到新出现且位于浮动容器内的复制按钮。
        if self._click_copy_outside_answer():
            return True
        # 兜底 2：弹窗根节点可能取到“复制按钮自身”，root.locator 只查后代会漏掉。
        # 只在可见的分享栏/弹窗/菜单容器内点击，避免误点页面其他“复制”按钮。
        for selector in copies:
            selector = str(selector or "").strip()
            if not selector:
                continue
            if self._expired():
                return False
            try:
                loc = self.page.locator(selector)
                # 上限 50 个，避免自定义工具栏/大页面逐项 evaluate 拖垮 deadline。
                for i in range(min(loc.count(), 50)):
                    if self._expired():
                        return False
                    item = loc.nth(i)
                    if not item.is_visible() or self._is_link(item):
                        continue
                    inside = item.evaluate(
                        """el => {
                          // 只认本次点击新出现/新可见的复制入口；旧面板和
                          // 页面其他“复制表格”等一律不点。只看最近浮层祖先，
                          // 避免把新栏里新出现的按钮误判为旧元素。
                          if (el.closest('[data-ab-share-scope]')) return false;
                          if (el.closest('a[href]')) return false;
                          const isBottomBar = node => {
                            const r = node.getBoundingClientRect();
                            return r.height > 0 && r.height <= 140
                              && r.width >= window.innerWidth * 0.4
                              && r.top >= window.innerHeight * 0.5
                              && r.bottom >= window.innerHeight - 40;
                          };
                          let node = el;
                          for (let i = 0; i < 8 && node; i++) {
                            if (node.hasAttribute('data-ab-share-panel')) return true;
                            if (node.hasAttribute('data-ab-overlay-before')) return false;
                            const pos = getComputedStyle(node).position;
                            if (pos === 'fixed' || pos === 'absolute'
                                || pos === 'sticky' || isBottomBar(node)) {
                              return true;
                            }
                            node = node.parentElement;
                          }
                          return false;
                        }"""
                    )
                    if not inside:
                        continue
                    item.click(timeout=2500)
                    self.page.wait_for_timeout(500)
                    return True
            except Exception:
                continue
        return self._click_copy_by_text()

    def _share_panel_roots(self) -> list[Any]:
        """只返回本次分享点击后新出现/新可见的面板；旧面板视为不可信。

        优先返回入口 aria-controls/aria-owns 指向的节点或入口最近的浮层根节点。
        """
        self._tag_new_panels()
        self._mark_trigger_panels()
        roots: list[Any] = []
        try:
            priority = self.page.locator(
                '[data-ab-share-panel="1"][data-ab-share-panel-priority="1"]')
            rest = self.page.locator(
                '[data-ab-share-panel="1"]:not([data-ab-share-panel-priority="1"])')
            for loc in (priority, rest):
                count = loc.count()
                for i in range(min(count, 8)):
                    node = loc.nth(i)
                    try:
                        if node.is_visible():
                            roots.append(node)
                    except Exception:
                        continue
                if len(roots) >= 8:
                    break
        except Exception:
            pass
        return roots[:8]

    def _click_text_outside_answer(self, label: str) -> bool:
        """兜底：只在可见浮层内、且不在回答正文/侧栏/链接/旧面板中点文字按钮。

        比旧版更严格：元素必须完整位于视口内、必须属于一个未在点击前就存在的
        浮层容器；同名候选必须唯一（按钮/role 优先），页面同名诱饵一律不点。
        """
        try:
            return bool(self.page.evaluate(
                """(label) => {
                  const vw = window.innerWidth;
                  const vh = window.innerHeight;
                  const vis = el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden'
                      && Number(cs.opacity || 1) > 0.05
                      && r.left >= 0 && r.top >= 0
                      && r.right <= vw && r.bottom <= vh;
                  };
                  const norm = el => (el.innerText || el.textContent || '')
                    .replace(/\\s+/g, '').trim();
                  const panelSel = '[role="dialog"], [role="menu"], '
                    + '[class*="share"], [class*="modal"], [class*="dialog"], '
                    + '[class*="popover"], [class*="dropdown"], [class*="drawer"], '
                    + '[class*="panel"]';
                  const isBottomBar = node => {
                    const r = node.getBoundingClientRect();
                    return r.height > 0 && r.height <= 140
                      && r.width >= window.innerWidth * 0.4
                      && r.top >= window.innerHeight * 0.5
                      && r.bottom >= window.innerHeight - 40;
                  };
                  const nearestFloat = el => {
                    let node = el;
                    for (let i = 0; i < 8 && node; i++) {
                      if (node.hasAttribute('data-ab-share-panel')
                          || node.hasAttribute('data-ab-overlay-before')) {
                        return node;
                      }
                      if (node.matches(panelSel)) return node;
                      const pos = getComputedStyle(node).position;
                      if (pos === 'fixed' || pos === 'absolute'
                          || pos === 'sticky' || isBottomBar(node)) {
                        return node;
                      }
                      node = node.parentElement;
                    }
                    return null;
                  };
                  const bad = el => {
                    if (el.closest('[data-ab-share-scope]')) return true;
                    if (el.closest('a[href]')) return true;
                    // Kimi 根节点有 has-sidebar / sidebar-interactive 类；
                    // 若命中的“侧栏”容器包含当前回答 scope，说明它是页面
                    // 根节点而不是侧栏，不能整页排除。
                    const chrome = el.closest('aside, [role="navigation"], '
                        + '[class~="sidebar"], [class*="sidebar-"], '
                        + '[class*="sidebar_"], [class*="history"], '
                        + '[class*="conv-list"], [class*="recent"], '
                        + '[class*="markdown"]');
                    if (chrome) {
                      const scope = document.querySelector('[data-ab-share-scope]');
                      if (!(scope && chrome.contains(scope))) return true;
                    }
                    const root = nearestFloat(el);
                    // 自定义底部工具条（DeepSeek“创建分享链接”）不匹配
                    // dialog/menu；允许位于 fixed/absolute/sticky 定位容器内的
                    // 新按钮，但仍排除页面正文和点击前已存在的同名诱饵。
                    // 只看最近浮层祖先，避免把新栏里新出现的按钮误判为旧元素。
                    if (!root) return true;
                    if (root.hasAttribute('data-ab-overlay-before')) return true;
                    const scope = document.querySelector('[data-ab-share-scope]');
                    if (scope && root.contains(scope)) return true;
                    return false;
                  };
                  // 先用 textContent 粗筛，避免对整页 div/span 调 innerText /
                  // getComputedStyle（千问大页面上会拖到数分钟）。
                  const matches = [];
                  for (const e of document.querySelectorAll(
                      'button,[role="button"],[role="menuitem"],div,span')) {
                    if (!(e.textContent || '').includes(label)) continue;
                    if (norm(e) !== label) continue;
                    if (!(e.children.length === 0 || e.tagName === 'BUTTON'
                          || e.getAttribute('role'))) continue;
                    if (!vis(e) || bad(e)) continue;
                    matches.push(e);
                  }
                  if (!matches.length) return false;
                  // 按钮/role 优先，避免同时命中按钮与内部文本节点。
                  const interactive = matches.filter(
                    e => e.tagName === 'BUTTON' || e.getAttribute('role'));
                  const pool = interactive.length ? interactive : matches;
                  if (pool.length !== 1) return false;
                  pool[0].click();
                  return true;
                }""",
                label,
            ))
        except Exception:
            return False

    def _has_visible_copy_action(self) -> bool:
        """点击分享后是否已直接出现新的“复制链接”动作（千问/元宝等）。"""
        try:
            return bool(self.page.evaluate(
                """() => {
                  const vis = el => {
                    const r = el.getBoundingClientRect();
                    const cs = getComputedStyle(el);
                    return r.width > 0 && r.height > 0
                      && cs.display !== 'none' && cs.visibility !== 'hidden'
                      && Number(cs.opacity || 1) > 0.05;
                  };
                  const labels = ['复制链接', '复制分享链接'];
                  for (const el of document.querySelectorAll(
                      'button, [role="button"], [role="menuitem"], div, span')) {
                    const text = (el.textContent || '').replace(/\\s+/g, '').trim();
                    if (!labels.includes(text)) continue;
                    // Kimi 的“复制链接”是 div.simple-button > span，无 role。
                    if (!(el.children.length === 0 || el.tagName === 'BUTTON'
                          || el.getAttribute('role'))) continue;
                    if (el.closest('[data-ab-overlay-before]')) continue;
                    if (el.closest('[data-ab-share-scope]')) continue;
                    if (vis(el)) return true;
                  }
                  return false;
                }"""
            ))
        except Exception:
            return False

    def _create_share_link(self) -> bool:
        """完成平台的两阶段分享确认。

        DeepSeek 等平台先进入消息选择栏，再点“创建分享链接”，最后在
        确认弹窗点“创建并复制”。两步都只是创建/复制公开链接，不发送消息。
        优先限制在本次点击新打开的分享面板内；只要页面上存在分享面板
        （包括上一轮遗留面板），就不退到全页同名文字，避免点错诱饵。
        """
        if self._has_visible_copy_action():
            # 千问/元宝等点击分享后直接出现“复制链接”，无需“创建…”阶段。
            return False
        clicked = False
        for label, wait_ms in (("创建分享链接", 600), ("创建并复制", 900)):
            if self._expired():
                break
            roots = self._share_panel_roots()
            ok = self._click_text_in_roots(roots, label)
            if not ok and not roots and not self._visible_share_panels():
                # 完全没有任何分享面板时，才允许带严格校验的全页兜底。
                ok = self._click_text_outside_answer(label)
            if ok:
                clicked = True
                self.page.wait_for_timeout(wait_ms)
        return clicked

    def _click_copy_by_text(self) -> bool:
        """部分弹窗的“复制链接”是无 aria 的 div，按可见叶子文本兜底点击。"""
        for root in self._modal_roots():
            try:
                clicked = bool(root.evaluate(
                    """root => {
                      const vis = el => {
                        const r = el.getBoundingClientRect();
                        const cs = getComputedStyle(el);
                        return r.width > 0 && r.height > 0
                          && cs.display !== 'none' && cs.visibility !== 'hidden';
                      };
                      const nodes = [...root.querySelectorAll(
                        'div,span,button,[role="button"],[role="menuitem"]'
                      )].filter(vis).filter(e => !e.closest('a[href]'));
                      const el = nodes.find(e => {
                        const text = (e.innerText || '').replace(/\\s+/g, '');
                        return (text === '复制链接' || text === '复制分享链接')
                          && (e.children.length === 0 || e.tagName === 'BUTTON'
                              || e.getAttribute('role'));
                      });
                      if (el) { el.click(); return true; }
                      return false;
                    }"""
                ))
                if clicked:
                    self.page.wait_for_timeout(500)
                    return True
            except Exception:
                continue
        return False

    def _share_error_text(self) -> str:
        selectors = list(self.adapter.share_error_selectors)
        for root in self._modal_roots():
            try:
                text = (root.inner_text(timeout=1000) or "").strip()
            except Exception:
                continue
            if any(word in text for word in ERROR_WORDS):
                return text[:160]
        for selector in selectors:
            try:
                loc = self.page.locator(selector)
                if loc.count() and loc.first.is_visible():
                    return (loc.first.inner_text(timeout=800) or "")[:160]
            except Exception:
                continue
        return ""

    def _modal_values(self) -> list[str]:
        values: list[str] = []
        for root in self._modal_roots():
            try:
                values.extend(root.evaluate(
                    """root => {
                      const out = [];
                      for (const a of root.querySelectorAll('a[href]')) {
                        const r = a.getBoundingClientRect();
                        if (r.width > 0 && r.height > 0) out.push(a.href);
                      }
                      for (const el of root.querySelectorAll(
                          'input[value], textarea, [data-url], [data-href], [data-clipboard-text]')) {
                        const v = el.value || el.getAttribute('data-url')
                          || el.getAttribute('data-href')
                          || el.getAttribute('data-clipboard-text');
                        if (v) out.push(v);
                      }
                      const text = (root.innerText || '').replace(/\\s+/g, ' ');
                      out.push(...(text.match(/https?:\\/\\/[^\\s"'<>]+/g) || []));
                      return out;
                    }"""
                ))
            except Exception:
                continue
        return values

    # ---- 剪贴板 ----
    def _grant_clipboard(self) -> None:
        try:
            from urllib.parse import urlparse
            origin = urlparse(self.page.url)
            if origin.scheme in ("http", "https") and origin.netloc:
                self.page.context.grant_permissions(
                    ["clipboard-read", "clipboard-write"],
                    origin=f"{origin.scheme}://{origin.netloc}",
                )
        except Exception:
            pass

    def _default_clipboard_read(self) -> str:
        try:
            return str(self.page.evaluate(
                """async (timeout) => {
                    try {
                        if (!navigator.clipboard || !navigator.clipboard.readText) return "";
                        const read = Promise.resolve(navigator.clipboard.readText())
                          .then(v => (typeof v === "string" ? v : ""))
                          .catch(() => "");
                        return await Promise.race([
                          read,
                          new Promise(resolve => setTimeout(() => resolve(""), timeout)),
                        ]);
                    } catch (e) { return ""; }
                }""",
                1500,
            ) or "").strip()
        except Exception:
            return ""

    def _default_clipboard_clear(self) -> None:
        try:
            self.page.evaluate(
                """async () => {
                    try {
                        if (navigator.clipboard && navigator.clipboard.writeText) {
                            await Promise.race([
                              navigator.clipboard.writeText(""),
                              new Promise(resolve => setTimeout(resolve, 300)),
                            ]);
                        }
                    } catch (e) {}
                }"""
            )
        except Exception:
            pass

    def _close_overlay(self) -> bool:
        """连续按 Escape 直到可见浮层关闭；单次 Escape 对自定义浮层不够。"""
        try:
            for _ in range(3):
                if not self._has_visible_overlay():
                    return True
                self.page.keyboard.press("Escape")
                self.page.wait_for_timeout(250)
            return not self._has_visible_overlay()
        except Exception:
            return False
