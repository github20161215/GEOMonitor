"""回归：豆包额度不足时半截回答不得返回/入库（2026-11-12 P0）。

collector.ask() 在发送后检测到额度提示必须抛 QuotaExceededError；
调用方（engine）据此把当前平台标记 failed，其他平台继续。本测试锁定
“正文只输出一半 + 页面出现额度不足”时 ask 不返回回答。
"""

from __future__ import annotations

import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import (  # noqa: E402
    LocalCollector, QuotaExceededError,
)

PAGE = """<!doctype html><meta charset="utf-8">
<div id="input" contenteditable="true"
     style="border:1px solid #999;min-height:40px"></div>
<div id="answer"></div>
<div id="quota" style="display:none">额度紧张，晚点我要休息一下了。</div>
<script>
window.startQuota = () => {
  document.getElementById('answer').textContent =
    '这是只输出了一半的回答，平台随后提示额度不足。';
  document.getElementById('quota').style.display = 'block';
};
</script>
"""


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # noqa: A003
        pass


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        from playwright.sync_api import sync_playwright
        with tempfile.TemporaryDirectory(prefix="answerbit-quota-partial-") as tmp, \
                sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            page = browser.new_page()
            collector = LocalCollector(
                str(Path(tmp) / "profiles"), lambda _msg: None,
                str(Path(tmp) / "failures"),
            )
            cfg = {
                "code": "doubao", "chat_url": base + "/", "name": "豆包",
                "selectors": {
                    "input": '[contenteditable="true"]',
                    "answer": "#answer",
                    "send": "",
                    "min_wait_secs": 1,
                    "stable_secs": 1,
                    "min_answer_chars": 10,
                    "answer_start_timeout": 10,
                },
            }
            collector._fill_input = lambda *_a, **_k: {
                "locator": page.locator("#input"), "editable": True,
            }
            collector._send = lambda *_a, **_k: page.evaluate("startQuota()")

            try:
                collector.ask(page, cfg, "豆包额度不足测试", first=True)
            except QuotaExceededError as exc:
                assert "额度" in str(exc), exc
            else:
                raise AssertionError("quota-exhausted half answer must not be returned")
            assert collector.last_share_url == ""
            browser.close()
    finally:
        server.shutdown()
    print("quota partial answer: OK")


if __name__ == "__main__":
    main()
