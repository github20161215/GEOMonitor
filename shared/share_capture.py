"""统一的回答分享链接抓取器（桌面端与服务端共用）。

顺序：网络分享接口 → 分享弹窗/复制 → 剪贴板混合文本 → 当前公开会话地址。
所有分享操作都限定在“本轮最后一条 assistant 回答”的容器内；找不到容器时不点全页
最后一个“分享”按钮，避免把历史回答或侧栏会话的链接写到本轮。

平台 API / URL 构造必须来自真实抓包；未确认的平台只走 DOM/剪贴板兜底，
不猜测接口或 URL 规则。
"""

from __future__ import annotations

import json
import re
import time
from dataclasses import dataclass, field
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
DEADLINE_SECS = 18.0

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


def _adapter(code: str, triggers: list[str] | None = None,
             copies: list[str] | None = None,
             answers: list[str] | None = None) -> SharePlatformAdapter:
    return SharePlatformAdapter(
        platform_code=code,
        share_trigger_selectors=triggers or [DEFAULT_TRIGGERS],
        share_copy_selectors=copies or [DEFAULT_COPIES],
        share_modal_selectors=[
            '[role="dialog"]', '[role="menu"]', '[class*="share"]',
            '[class*="modal"]', '[class*="dialog"]', '[class*="popover"]',
            '[class*="dropdown"]', '[class*="menu"]',
        ],
        answer_selectors=answers or [],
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
    ),
    "deepseek": _adapter("deepseek", answers=[
        ".ds-assistant-message-main-content", ".ds-markdown",
    ]),
    "qwen": _adapter("qwen", answers=[
        ".answer-common-card", '[class*="answer-common-card"]',
    ]),
    "doubao": _adapter("doubao", answers=[
        '[data-testid="receive_message"] [class*="md-box-root"]',
        '[data-testid="receive_message"] [data-testid="message_text_content"]',
        '[data-testid="receive_message"]',
    ]),
    "kimi": _adapter("kimi", answers=[
        '[class*="markdown"]',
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

    def to_meta(self) -> dict:
        return {
            "status": self.status,
            "source": self.source,
            "attempt": self.attempt,
            "adapter": self.adapter,
            "share_id": self.share_id,
            "errors": list(self.errors),
            "duration_ms": self.duration_ms,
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
                 clipboard_clear: Callable[[], None] | None = None):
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

    # ---- 入口 ----
    def capture(self) -> ShareCaptureResult:
        started = time.time()
        result = ShareCaptureResult(adapter=self.platform_code or "generic")
        try:
            self._grant_clipboard()
        except Exception:
            pass
        for attempt in range(1, MAX_ATTEMPTS + 1):
            if time.time() - started > DEADLINE_SECS:
                result.status = "timeout"
                result.errors.append("deadline_exceeded")
                break
            result.attempt = attempt
            try:
                self._close_overlay()
                self._clipboard_clear()
            except Exception:
                pass
            if not self._mark_answer_scope():
                result.errors.append("answer_scope_not_found")
                self.page.wait_for_timeout(500)
                continue
            capture = ShareApiCapture(self.page, self.adapter.share_api_patterns)
            capture.start()
            try:
                clicked = self._click_share_trigger()
                if not clicked:
                    result.errors.append("share_trigger_not_found")
                    continue
                self.page.wait_for_timeout(500)
                self._click_copy()
                self.page.wait_for_timeout(700)
                if self.captcha_check:
                    hit = self.captcha_check() or ""
                    if hit:
                        result.status = "captcha"
                        result.errors.append(f"captcha:{hit[:80]}")
                        break
                error = self._share_error_text()
                if error:
                    result.status = ("private_only"
                                     if "权限" in error or "关闭" in error
                                     else "blocked")
                    result.errors.append(f"share_error:{error[:80]}")
                    break
                # 1) 网络接口（最高优先级）
                urls, ids = capture.values()
                for raw in urls:
                    valid = normalize_share_url(raw, self.platform_code)
                    if valid:
                        result.url = valid
                        result.status = "success"
                        result.source = "network_api"
                        return self._finish(result, started)
                for share_id in ids:
                    built = self.adapter.share_url_builder(share_id) if self.adapter.share_url_builder else ""
                    valid = normalize_share_url(built, self.platform_code)
                    if valid:
                        result.url = valid
                        result.share_id = share_id
                        result.status = "success"
                        result.source = "network_api"
                        return self._finish(result, started)
                # 2) 剪贴板混合文本
                clipboard = self._clipboard_read() or ""
                valid = first_share_url_from_text(clipboard, self.platform_code)
                if valid:
                    result.url = valid
                    result.status = "success"
                    result.source = "clipboard"
                    return self._finish(result, started)
                # 3) 分享弹窗内的 input/data-url/a[href]
                for raw in self._modal_values():
                    valid = normalize_share_url(raw, self.platform_code)
                    if valid:
                        result.url = valid
                        result.status = "success"
                        result.source = "dom"
                        return self._finish(result, started)
                # 4) 当前公开会话地址（仅公开路径；私有地址会被规则拒绝）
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
                    return self._finish(result, started)
            finally:
                capture.stop()
                self._close_overlay()
        if result.status == "missing" and not result.errors:
            result.errors.append("share_url_not_found")
        return self._finish(result, started)

    @staticmethod
    def _finish(result: ShareCaptureResult, started: float) -> ShareCaptureResult:
        result.duration_ms = int((time.time() - started) * 1000)
        return result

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
        selectors = self._answer_selectors()
        try:
            return bool(self.page.evaluate(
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
                      if (els.length) return mark(els[els.length - 1]);
                    } catch (e) {}
                  }
                  return false;
                }""",
                selectors,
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
        triggers = self.selectors.get("share_trigger") or self.adapter.share_trigger_selectors
        if isinstance(triggers, str):
            triggers = [triggers]
        scope = self.page.locator(self._scope_selector)
        for selector in triggers:
            selector = str(selector or "").strip()
            if not selector:
                continue
            try:
                item = self._visible_first(scope.locator(selector))
            except Exception:
                item = None
            if item is None:
                continue
            try:
                item.click(timeout=2500)
                return True
            except Exception:
                continue
        return False

    def _modal_roots(self) -> list[Any]:
        roots = []
        for selector in self.adapter.share_modal_selectors:
            try:
                loc = self.page.locator(selector)
                for i in range(loc.count() - 1, -1, -1):
                    item = loc.nth(i)
                    if item.is_visible():
                        roots.append(item)
            except Exception:
                continue
        return roots[:10]

    def _click_copy(self) -> bool:
        copies = self.selectors.get("share_copy") or self.adapter.share_copy_selectors
        if isinstance(copies, str):
            copies = [copies]
        for root in self._modal_roots():
            for selector in copies:
                selector = str(selector or "").strip()
                if not selector:
                    continue
                try:
                    item = self._visible_first(root.locator(selector))
                except Exception:
                    item = None
                if item is None:
                    continue
                try:
                    item.click(timeout=2500)
                    self.page.wait_for_timeout(500)
                    return True
                except Exception:
                    continue
        # 兜底：弹窗根节点可能取到“复制按钮自身”，root.locator 只查后代会漏掉。
        # 只在可见的分享栏/弹窗/菜单容器内点击，避免误点页面其他“复制”按钮。
        for selector in copies:
            selector = str(selector or "").strip()
            if not selector:
                continue
            try:
                loc = self.page.locator(selector)
                for i in range(loc.count()):
                    item = loc.nth(i)
                    if not item.is_visible():
                        continue
                    inside = item.evaluate(
                        """el => !!el.closest(
                          '[class*="share"], [role="dialog"], [role="menu"], '
                          + '[class*="modal"], [class*="popover"], [class*="dropdown"]')"""
                    )
                    if not inside:
                        continue
                    item.click(timeout=2500)
                    self.page.wait_for_timeout(500)
                    return True
            except Exception:
                continue
        return self._click_copy_by_text()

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
                      )].filter(vis);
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

    def _close_overlay(self) -> None:
        try:
            self.page.keyboard.press("Escape")
        except Exception:
            pass
