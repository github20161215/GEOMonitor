"""回归：分享链接超时/失败不能影响正文入库（2026-11-12 P0）。

页面能正常产出回答，但没有分享/复制入口；ShareUrlCapturer 超时后
collector.ask() 仍必须返回完整正文，只把失败原因写入 last_share_capture。
"""

from __future__ import annotations

import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector  # noqa: E402

ANSWER = "这是一个完整的回答正文，用于验证分享链接失败时正文仍然可以入库。"
PAGE = """<!doctype html><meta charset="utf-8">
<div id="input" contenteditable="true"
     style="border:1px solid #999;min-height:40px"></div>
<div id="answer"></div>
<script>
window.fillAnswer = () => {
  document.getElementById('answer').textContent = %s;
};
</script>
""" % repr(ANSWER).replace("'", '"')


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
        with tempfile.TemporaryDirectory(prefix="answerbit-share-fail-") as tmp, \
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
                    "share_deadline_secs": 0.8,
                },
            }
            collector._fill_input = lambda *_a, **_k: {
                "locator": page.locator("#input"), "editable": True,
            }
            collector._send = lambda *_a, **_k: page.evaluate("fillAnswer()")

            answer, links = collector.ask(page, cfg, "分享失败但正文成功", first=True)
            assert ANSWER in answer, answer
            meta = collector.last_share_capture
            assert meta.get("status") not in ("success",), meta
            assert meta.get("errors"), meta
            assert any(
                err in ("copy_trigger_not_found", "share_trigger_not_found",
                        "deadline_exceeded", "share_url_not_found")
                for err in meta["errors"]
            ), meta
            browser.close()
    finally:
        server.shutdown()
    print("share failure keeps answer: OK")


if __name__ == "__main__":
    main()
