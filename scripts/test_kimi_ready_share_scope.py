"""回归：Kimi 新编辑器就绪 + Kimi/千问当前回答分享范围。

覆盖 docs/tasks_claude.md 2026-11-12 P0：
1. Kimi `.chat-input-editor[contenteditable=false]` 点击后变 true 才能就绪；
2. 页面延迟渲染编辑器时仍等到可编辑，不误判失败；
3. Kimi 首次就绪失败最多 reload 一次，第二次失败保存诊断包；
4. Kimi 分享按钮在当前 `.chat-content-item-assistant` 的兄弟 action bar，
   引用卡里的“分享”文字不会被误点；
5. 千问 `.bottom-operate-bar` 直接“复制链接”可作为分享兜底；
6. 私有 `/chat/` 地址被拒绝并记录 share_url_rejected；
7. 分享失败诊断包只保存当前 assistant 消息 HTML 与元数据。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector, PageReadyTimeout  # noqa: E402
from shared.share_capture import ADAPTERS, ShareUrlCapturer  # noqa: E402


KIMI_READY = """<!doctype html><meta charset="utf-8">
<div class="chat-editor" data-testid="chat-editor">
  <div class="chat-input-editor" contenteditable="false"
       onclick="this.setAttribute('contenteditable','true')">输入框</div>
  <div class="chat-input-placeholder">尽管问...</div>
</div>
<div class="send-button-container disabled"></div>
"""

KIMI_DELAYED = """<!doctype html><meta charset="utf-8">
<div class="chat-editor" data-testid="chat-editor">
  <div id="editor" class="chat-input-editor" contenteditable="false">输入框</div>
</div>
<script>setTimeout(() => {
  document.getElementById('editor').setAttribute('contenteditable','true');
}, 2000);</script>
"""

KIMI_ALWAYS_FALSE = """<!doctype html><meta charset="utf-8">
<div class="chat-editor" data-testid="chat-editor">
  <div class="chat-input-editor" contenteditable="false">输入框</div>
</div>
"""

KIMI_SHARE = """<!doctype html><meta charset="utf-8">
<div class="chat-content-list">
  <div class="chat-content-item chat-content-item-assistant" id="old">
    <div class="segment segment-assistant">
      <div class="markdown">上一条回答</div>
      <div class="segment-assistant-actions">
        <div class="icon-button" id="old-share" onclick="
          document.getElementById('old-dialog').style.display='block'">分享</div>
      </div>
    </div>
    <div id="old-dialog" style="display:none">
      <input value="https://www.kimi.com/share/old">
    </div>
  </div>
  <div class="chat-content-item chat-content-item-assistant" id="current">
    <div class="segment segment-assistant">
      <div class="markdown">当前回答。正文里提到分享与收藏。</div>
      <div class="ref_card" id="ref-card"
           onclick="window.__refClicked=true">分享</div>
    </div>
    <div class="segment-assistant-actions">
      <button id="current-share" onclick="
        document.getElementById('current-dialog').style.display='block'">分享</button>
    </div>
    <div id="current-dialog" role="dialog" style="display:none">
      <input value="https://www.kimi.com/share/current">
    </div>
  </div>
</div>
"""

QWEN_DIRECT_COPY = """<!doctype html><meta charset="utf-8">
<div class="chat-answers-card-wrap">
  <div class="answer-common-card"><div class="markdown">当前回答</div></div>
  <div class="bottom-operate-bar">
    <div class="bottom-operate-content">
      <button id="copy-link" onclick="
        window.__copied='https://qianwen.my.cn/share/chat/current'">复制链接</button>
    </div>
  </div>
</div>
"""

QWEN_PRIVATE_COPY = """<!doctype html><meta charset="utf-8">
<div class="chat-answers-card-wrap">
  <div class="answer-common-card"><div class="markdown">当前回答</div></div>
  <div class="bottom-operate-bar">
    <button id="copy-link" onclick="
      window.__copied='https://www.qianwen.com/chat/private-session'">复制链接</button>
  </div>
</div>
"""

QWEN_NO_ACTION = """<!doctype html><meta charset="utf-8">
<div class="chat-answers-card-wrap">
  <div class="answer-common-card"><div class="markdown">当前回答，没有任何工具栏</div></div>
</div>
"""

QWEN_COPY_NOOP = """<!doctype html><meta charset="utf-8">
<div class="chat-answers-card-wrap">
  <div class="answer-common-card"><div class="markdown">当前回答</div></div>
  <div class="bottom-operate-bar">
    <button id="copy-link" onclick="window.__clicked=true">复制链接</button>
  </div>
</div>
"""

# 2026-11-27 新版千问：回答工具栏只剩纯图标，分享入口是第 4 个
# div.flex.size-6.cursor-pointer（右箭头 SVG，无文字/aria/tooltip），
# 点开后底部才出现“复制链接”。
QWEN_NEW_TOOLBAR = """<!doctype html><meta charset="utf-8">
<div class="chat-answers-card-wrap">
  <div class="answer-common-card"><div class="markdown">当前回答</div></div>
  <div class="mb-2 mt-4" data-answer-feedback-toolbar="true">
    <div class="flex size-6 cursor-pointer" id="copy-icon"
         onclick="window.__copyIconClicked=true">
      <svg viewBox="0 0 1024 1024"><path d="M832 64a96 96 0 0 1 96 96v480"/></svg>
    </div>
    <div class="flex size-6 cursor-pointer" id="bad-icon">
      <svg viewBox="0 0 16 16"><defs><clipPath id="bad_svg__a"></clipPath></defs>
        <path d="M2.5 2h8.77"/></svg>
    </div>
    <div class="flex size-6 cursor-pointer" id="share-icon" onclick="
      window.__shareClicked=true;
      document.getElementById('share-bar').style.display='block'">
      <svg viewBox="0 0 1024 1024">
        <path d="M512 119.168c0-49.024 59.264-73.6 93.952-38.976"/></svg>
    </div>
    <div class="flex size-6 cursor-pointer" id="regen-icon">
      <svg viewBox="0 0 16 16"><path d="M14.949 9.059"/></svg>
    </div>
  </div>
  <div id="share-bar" style="display:none" class="share-selection-fixture">
    <div class="share-selection-text">全选</div>
    <button id="copy-link" onclick="
      window.__copied='https://qianwen.my.cn/share/chat/new-ui'">复制链接</button>
  </div>
</div>
"""


class Handler(BaseHTTPRequestHandler):
    loads = 0

    def log_message(self, *args):  # noqa: A003
        pass

    def _send(self, html: str) -> None:
        body = html.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/ready":
            self._send(KIMI_READY)
        elif path == "/delayed":
            self._send(KIMI_DELAYED)
        elif path == "/always-false":
            Handler.loads += 1
            self._send(KIMI_ALWAYS_FALSE)
        elif path == "/kimi-share":
            self._send(KIMI_SHARE)
        elif path == "/qwen-direct":
            self._send(QWEN_DIRECT_COPY)
        elif path == "/qwen-private":
            self._send(QWEN_PRIVATE_COPY)
        elif path == "/qwen-none":
            self._send(QWEN_NO_ACTION)
        elif path == "/qwen-copy-noop":
            self._send(QWEN_COPY_NOOP)
        elif path == "/qwen-new-toolbar":
            self._send(QWEN_NEW_TOOLBAR)
        else:
            self._send("<!doctype html><div>ok</div>")


def _capture(page, code: str, answer: str, path: str, base: str,
             clipboard_get=None, clipboard_clear=None, deadline: float = 8.0,
             diagnostics_dir: str = ""):
    capturer = ShareUrlCapturer(
        page, code, {"answer": answer}, base + path,
        clipboard_read=clipboard_get or (lambda: ""),
        clipboard_clear=clipboard_clear or (lambda: None),
        deadline_secs=deadline,
        diagnostics_dir=diagnostics_dir,
    )
    return capturer.capture()


def main() -> None:
    # 2026-11-27 千问新版工具栏：纯图标分享入口，不能再先扫“复制链接”
    # 白耗 40 秒 deadline；旧版直接复制入口保留在 trigger 兜底里。
    qwen_adapter = ADAPTERS["qwen"]
    assert qwen_adapter.direct_copy_before_trigger is True
    assert any("M512 119.168" in s
               for s in qwen_adapter.preemptive_trigger_selectors)
    assert any("M512 119.168" in s
               for s in qwen_adapter.share_trigger_selectors)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    try:
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory(prefix="answerbit-kimi-test-") as tmp, \
                sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            logs: list[str] = []
            failures = Path(tmp) / "failures"
            collector = LocalCollector(
                str(Path(tmp) / "profiles"), lambda msg: logs.append(str(msg)),
                str(failures),
            )
            cfg = {"code": "kimi", "chat_url": base + "/ready", "selectors": {}}
            kimi_sel = LocalCollector.selectors_for({"code": "kimi"})
            assert kimi_sel["ready_timeout"] == 35, kimi_sel
            assert kimi_sel["ready_timeout_cold"] == 45, kimi_sel
            assert ".chat-input-editor" in kimi_sel["input"], kimi_sel

            # 1) 初始 contenteditable=false，点击编辑区后变 true
            page.goto(base + "/ready", wait_until="domcontentloaded")
            info = collector.wait_ready(page, cfg, timeout=3)
            assert info["editor_found"] is True, info
            assert info["editor_clicked"] is True, info
            assert info["contenteditable_after"] == "true", info

            # 2) 首次加载半天没有可编辑区，2 秒后才出现：仍在预算内通过
            page.goto(base + "/delayed", wait_until="domcontentloaded")
            started = time.monotonic()
            info = collector.wait_ready(page, cfg, timeout=5)
            elapsed = time.monotonic() - started
            assert 1.5 <= elapsed <= 5.5, elapsed
            assert info["editor_found"] is True, info

            # 3) 首次超时 reload 一次，第二次仍失败保存诊断包
            Handler.loads = 0
            cfg_false = {"code": "kimi", "chat_url": base + "/always-false",
                         "selectors": {}}
            page.goto(base + "/always-false", wait_until="domcontentloaded")
            try:
                collector.ensure_page_ready(page, cfg_false, timeout=1,
                                            initial_url=base + "/always-false")
            except PageReadyTimeout as exc:
                assert "刷新重试 1 次" in str(exc), exc
            else:
                raise AssertionError("Kimi always-false should time out")
            assert Handler.loads == 2, Handler.loads  # 初始加载 + reload 一次
            diag_dirs = list(failures.glob("*-kimi"))
            assert diag_dirs, list(failures.iterdir())
            meta = json.loads((diag_dirs[0] / "meta.json").read_text("utf-8"))
            ready_diag = meta.get("ready_diag") or {}
            assert ready_diag.get("reload_attempted") is True, ready_diag
            assert ready_diag.get("chat_input_editor_count") == 1, ready_diag
            assert "contenteditable_before" in ready_diag, ready_diag

            # 4) Kimi 分享入口在当前 assistant 消息行的兄弟 action bar
            page.goto(base + "/kimi-share", wait_until="domcontentloaded")
            result = _capture(
                page, "kimi", ".chat-content-item-assistant", "/kimi-share", base,
                clipboard_get=lambda: page.evaluate("window.__copied || ''"),
                clipboard_clear=lambda: page.evaluate("window.__copied=''"),
            )
            assert result.url == "https://www.kimi.com/share/current", result
            assert result.message_container_selector == ".chat-content-item-assistant", result
            assert page.evaluate("window.__refClicked || false") is False

            # 5) 千问 bottom-operate-bar 直接“复制链接”
            page.goto(base + "/qwen-direct", wait_until="domcontentloaded")
            result = _capture(
                page, "qwen", ".answer-common-card", "/qwen-direct", base,
                clipboard_get=lambda: page.evaluate("window.__copied || ''"),
                clipboard_clear=lambda: page.evaluate("window.__copied=''"),
            )
            assert result.url == "https://qianwen.my.cn/share/chat/current", result
            assert result.source == "clipboard", result
            assert result.direct_copy_found is True, result
            assert "share_trigger_not_found" not in result.errors, result.errors

            # 5.1) 新版千问：纯图标分享入口 -> 分享选择栏 -> 复制链接
            page.goto(base + "/qwen-new-toolbar", wait_until="domcontentloaded")
            result = _capture(
                page, "qwen", ".answer-common-card", "/qwen-new-toolbar", base,
                clipboard_get=lambda: page.evaluate("window.__copied || ''"),
                clipboard_clear=lambda: page.evaluate("window.__copied=''"),
            )
            assert result.url == "https://qianwen.my.cn/share/chat/new-ui", result
            assert result.source == "clipboard", result
            assert page.evaluate("window.__shareClicked || false") is True
            assert page.evaluate("window.__copyIconClicked || false") is False

            # 6) 私有 /chat/ 地址被拒绝并记录 share_url_rejected
            page.goto(base + "/qwen-private", wait_until="domcontentloaded")
            result = _capture(
                page, "qwen", ".answer-common-card", "/qwen-private", base,
                clipboard_get=lambda: page.evaluate("window.__copied || ''"),
                clipboard_clear=lambda: page.evaluate("window.__copied=''"),
                deadline=4.0,
            )
            assert result.url == "", result
            assert "share_url_rejected" in result.errors, result.errors

            # 6.1) 直接复制后剪贴板 hash 不变 -> clipboard_unchanged
            page.goto(base + "/qwen-copy-noop", wait_until="domcontentloaded")
            result = _capture(
                page, "qwen", ".answer-common-card", "/qwen-copy-noop", base,
                clipboard_get=lambda: "", clipboard_clear=lambda: None,
                deadline=4.0,
            )
            assert result.url == "", result
            assert "clipboard_unchanged" in result.errors, result.errors
            assert page.evaluate("window.__clicked || false") is True

            # 7) 分享失败诊断包：只保存当前 assistant 消息 HTML + 元数据
            page.goto(base + "/qwen-none", wait_until="domcontentloaded")
            diag_root = Path(tmp) / "share-diag"
            result = _capture(
                page, "qwen", ".answer-common-card", "/qwen-none", base,
                deadline=1.5, diagnostics_dir=str(diag_root),
            )
            assert result.status in ("missing", "timeout"), result
            assert result.scope_html and "当前回答" in result.scope_html, result.scope_html[:200]
            diags = list(diag_root.glob("*-qwen-share"))
            assert diags, list(diag_root.iterdir())
            html = (diags[0] / "scope.html").read_text("utf-8")
            assert "当前回答" in html and "cookie" not in html.lower(), html[:200]
            diag_meta = json.loads((diags[0] / "meta.json").read_text("utf-8"))
            assert diag_meta["message_container_selector"] == ".chat-answers-card-wrap", diag_meta
            assert diag_meta["scope_button_count"] >= 0, diag_meta
            assert "tried_selectors" in diag_meta, diag_meta

            browser.close()
    finally:
        server.shutdown()

    print("kimi ready + share scope: OK")


if __name__ == "__main__":
    main()
