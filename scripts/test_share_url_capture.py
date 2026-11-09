"""回归：统一分享链接规则与 ShareUrlCapturer。

覆盖：
- 公开/私有 URL 规则（平台域名、路径、utm/fragment、混合文本）
- 网络分享接口返回 URL / 只返回 shareId（元宝 URL builder）
- div + aria-label 分享入口、弹窗 input/data-url、剪贴板混合文本
- 只取本轮最后一条回答、接口失败回退剪贴板、重试后成功/失败
"""

from __future__ import annotations

import json
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector  # noqa: E402
from shared.share_capture import ShareUrlCapturer  # noqa: E402
from shared.share_url import (  # noqa: E402
    first_share_url_from_text,
    normalize_share_url,
    platform_from_url,
)

YUANBAO = "https://yb.tencent.com/s/FHJh76TEpVn8"


def test_url_rules() -> None:
    # 公开链接
    assert normalize_share_url("https://chat.deepseek.com/share/abc", "deepseek") == \
        "https://chat.deepseek.com/share/abc"
    assert normalize_share_url("https://www.doubao.com/thread/abc", "doubao") == \
        "https://www.doubao.com/thread/abc"
    assert normalize_share_url("https://qianwen.my.cn/share/chat/abc", "qwen") == \
        "https://qianwen.my.cn/share/chat/abc"
    assert normalize_share_url(YUANBAO, "yuanbao") == YUANBAO
    # 自动识别平台
    assert platform_from_url(YUANBAO) == "yuanbao"
    assert platform_from_url("https://www.kimi.com/share/abc") == "kimi"
    # 去 fragment / utm / 保留其余 query
    cleaned = normalize_share_url(
        "https://chat.deepseek.com/share/abc?utm_source=x&keep=1#frag", "deepseek")
    assert cleaned == "https://chat.deepseek.com/share/abc?keep=1", cleaned
    # 私有会话地址
    for bad, code in (
        ("https://chat.deepseek.com/a/chat/s/abc", "deepseek"),
        ("https://www.qianwen.com/chat/abc", "qwen"),
        ("https://example.com/conversation/abc", ""),
        ("https://example.com/not-a-share", ""),
    ):
        assert normalize_share_url(bad, code) == "", (bad, code)
    # 平台与域名冲突
    assert normalize_share_url("https://www.doubao.com/thread/x", "deepseek") == ""
    # share/manual 是占位平台，按通用公开规则处理
    assert normalize_share_url("https://chat.example/share/x", "share") == \
        "https://chat.example/share/x"
    # 混合文本（元宝真实剪贴板形态）
    assert first_share_url_from_text(
        "数据中心交换机主流厂商分析\r\n" + YUANBAO + "\r\n", "yuanbao") == YUANBAO


HTML_BASE = """
<div class="conv-item">
  <div class="hyc-common-markdown">回答正文</div>
  <div id="share" aria-label="分享"><span>分享</span></div>
  <div id="dialog" role="dialog" style="display:none">__DIALOG__</div>
</div>
<script>
  const dialog = document.querySelector('#dialog');
  document.addEventListener('keydown', e => {
    if (e.key === 'Escape') dialog.style.display = 'none';
  });
  document.querySelector('#share').addEventListener('click', async () => {
    dialog.style.display = 'block';
    __ACTION__
  });
</script>
"""


def page_html(dialog: str = "", action: str = "") -> str:
    return HTML_BASE.replace("__DIALOG__", dialog).replace("__ACTION__", action)


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):  # noqa: A003
        pass

    def _send(self, body: bytes, ctype: str = "text/html; charset=utf-8",
              status: int = 200) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/share/general_share":
            payload = ({"data": {"share_url": "https://yb.tencent.com/s/full-url"}}
                       if "full=1" in self.path
                       else {"data": {"shareId": "abc123"}})
            self._send(json.dumps(payload).encode(), "application/json")
            return
        if path == "/api/share/broken":
            self._send(b"<html>temporary error</html>", "text/html", 500)
            return
        if path == "/wrong-session":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">第一条回答</div>
              <div id="share1" aria-label="分享">分享</div>
              <div id="d1" role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/first">
              </div>
            </div>
            <div class="conv-item">
              <div class="hyc-common-markdown">第二条回答</div>
              <div id="share2" aria-label="分享">分享</div>
              <div id="d2" role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/second">
              </div>
            </div>
            <script>
              document.querySelector('#share1').onclick = () =>
                document.querySelector('#d1').style.display = 'block';
              document.querySelector('#share2').onclick = () =>
                document.querySelector('#d2').style.display = 'block';
            </script>
            """
            self._send(html.encode())
            return
        if path == "/share-bar":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div id="share" aria-label="分享">分享</div>
              <div id="bar" class="agent-chat__share-bar" style="display:none">
                <div class="agent-chat__share-bar__item">
                  <div class="agent-chat__share-bar__item__logo"
                       data-share-type="link" aria-label="复制链接" role="button"
                       onclick="window.__copied='https://yb.tencent.com/s/copied'">复制</div>
                </div>
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () =>
                document.querySelector('#bar').style.display = 'block';
            </script>
            """
            self._send(html.encode())
            return
        if path == "/ref-noise":
            html = """
            <div class="conv-item">
              <div class="hyc-common-markdown">回答正文</div>
              <div class="hyc-common-markdown__ref-list__item">
                <input value="https://yb.tencent.com/s/ref-wrong">
              </div>
              <div id="share" aria-label="分享">分享</div>
              <div role="dialog" style="display:none">
                <input value="https://yb.tencent.com/s/correct-answer">
              </div>
            </div>
            <script>
              document.querySelector('#share').onclick = () =>
                document.querySelector('[role=dialog]').style.display = 'block';
            </script>
            """
            self._send(html.encode())
            return
        if path == "/retry":
            html = page_html(
                '<input id="url" value="">',
                """window.__clicks = (window.__clicks || 0) + 1;
                   if (window.__clicks >= 2) {
                     document.querySelector('#url').value =
                       'https://yb.tencent.com/s/retry-ok';
                   }""")
            self._send(html.encode())
            return
        if path == "/missing":
            self._send(page_html("<span>暂无链接</span>").encode())
            return
        if path == "/modal":
            self._send(page_html(
                '<input value="https://yb.tencent.com/s/modal">').encode())
            return
        if path == "/private":
            self._send(page_html(
                '<input value="https://chat.deepseek.com/a/chat/s/private">')
                .encode())
            return
        if path == "/broken":
            self._send(page_html(
                "", "try { await fetch('/api/share/broken'); } catch (e) {}")
                .encode())
            return
        if path == "/full-url":
            self._send(page_html(
                "", "try { await fetch('/api/share/general_share?full=1'); } catch (e) {}")
                .encode())
            return
        if path == "/network":
            self._send(page_html(
                "", "try { await fetch('/api/share/general_share'); } catch (e) {}")
                .encode())
            return
        self._send(page_html().encode())


def main() -> None:
    test_url_rules()

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{port}"

    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()

            def run(path: str, clipboard: str = "", platform: str = "yuanbao"):
                page.goto(base + path, wait_until="domcontentloaded")
                capturer = ShareUrlCapturer(
                    page, platform, {"answer": '[class*="hyc-common-markdown"]'},
                    base + path,
                    clipboard_read=lambda: clipboard,
                    clipboard_clear=lambda: None,
                )
                return capturer.capture()

            # 1) 网络接口返回 shareId -> 元宝 URL builder
            result = run("/network")
            assert result.url == "https://yb.tencent.com/s/abc123", result
            assert result.source == "network_api" and result.status == "success", result

            # 2) 网络接口直接返回分享 URL
            result = run("/full-url")
            assert result.url == "https://yb.tencent.com/s/full-url", result
            assert result.source == "network_api", result

            # 3) 接口返回 500 -> 剪贴板混合文本兜底
            result = run("/broken", clipboard="标题\n" + YUANBAO)
            assert result.url == YUANBAO and result.source == "clipboard", result

            # 4) 纯剪贴板混合文本
            result = run("/missing", clipboard="标题\n" + YUANBAO)
            assert result.url == YUANBAO and result.source == "clipboard", result

            # 5) 弹窗 input
            result = run("/modal")
            assert result.url == "https://yb.tencent.com/s/modal", result
            assert result.source == "dom", result

            # 6) 私有链接拒绝
            result = run("/private", platform="deepseek")
            assert result.url == "" and result.status == "missing", result

            # 7) 不串历史回答：只取最后一条
            page.goto(base + "/wrong-session", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/wrong-session",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "https://yb.tencent.com/s/second", result

            # 7.1) 引用/来源卡命中 markdown 选择器时不能被当成回答容器
            result = run("/ref-noise")
            assert result.url == "https://yb.tencent.com/s/correct-answer", result

            # 7.2) 元宝分享栏：复制按钮在 share-bar 内，点击后写入剪贴板
            page.goto(base + "/share-bar", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/share-bar",
                clipboard_read=lambda: page.evaluate("window.__copied || ''"),
                clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "https://yb.tencent.com/s/copied", result

            # 8) 第一次失败、第二次重试成功
            page.goto(base + "/retry", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/retry",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "https://yb.tencent.com/s/retry-ok", result
            assert result.attempt == 2, result

            # 9) 两次重试后仍没有链接 -> missing
            page.goto(base + "/missing", wait_until="domcontentloaded")
            capturer = ShareUrlCapturer(
                page, "yuanbao", {"answer": '[class*="hyc-common-markdown"]'},
                base + "/missing",
                clipboard_read=lambda: "", clipboard_clear=lambda: None,
            )
            result = capturer.capture()
            assert result.url == "" and result.status == "missing", result
            assert result.attempt == 3, result

            browser.close()
    finally:
        server.shutdown()

    print("share url capture: OK")


if __name__ == "__main__":
    main()
