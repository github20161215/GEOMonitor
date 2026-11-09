"""Regression: DeepSeek current answer is merged from all .ds-markdown blocks.

A single answer may be split across several .ds-markdown blocks. The extractor
must merge only the blocks of the current assistant message, not old answers,
and must not double-count nested blocks.
"""

from __future__ import annotations

import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector  # noqa: E402

PAGE = """<!doctype html><meta charset="utf-8">
<div class="ds-assistant-message-main-content" id="old">
  <div class="ds-markdown">旧回答一</div>
  <div class="ds-markdown">旧回答二</div>
</div>
<div class="ds-assistant-message-main-content" id="new">
  <div class="ds-markdown">当前回答第一段</div>
  <div class="ds-markdown">当前回答第二段</div>
</div>
<div class="ds-assistant-message-main-content" id="nested">
  <div class="ds-markdown" id="outer">外层
    <div class="ds-markdown">内层</div>
  </div>
</div>"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        payload = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A003
        pass


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            collector = LocalCollector(
                str(Path(tmp) / "profiles"),
                lambda _msg: None,
                str(Path(tmp) / "failures"),
            )
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(base + "/", wait_until="domcontentloaded")

                # 最后一个区块属于当前回答，合并当前消息的两个区块
                current = collector._answer_node_text(
                    page, ".ds-markdown", 3, "deepseek")
                assert current == "当前回答第一段\n当前回答第二段", repr(current)

                # 旧消息的区块只合并旧消息，不串到当前回答
                old = collector._answer_node_text(
                    page, ".ds-markdown", 0, "deepseek")
                assert old == "旧回答一\n旧回答二", repr(old)

                # 父子嵌套的 .ds-markdown 不能重复计数
                nested = collector._answer_node_text(
                    page, ".ds-markdown", 4, "deepseek")
                assert nested.count("内层") == 1, repr(nested)
                assert "外层" in nested and "内层" in nested, repr(nested)

                browser.close()
    finally:
        server.shutdown()
    print("deepseek dom: OK")


if __name__ == "__main__":
    main()
