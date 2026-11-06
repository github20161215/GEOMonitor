"""回归 / 技术验证：用 Playwright 捕获本地 SSE 流。

回答三个问题（Playwright 1.64.1）：
1. SSE 正常结束时 requestfinished 是否会触发；
2. requestfinished 之后 response.body() 是否还能读到完整 SSE 正文；
3. StreamCapture 的 terminal / read_bodies / parse_stream 是否按预期工作。

用 HTTP/1.0 + Connection: close 模拟「服务端主动结束流」。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector  # noqa: E402
from desktop.stream_capture import StreamCapture  # noqa: E402
from desktop.stream_parsers import parse_stream  # noqa: E402

FRAMES = [
    {"v": {"response": {"message_id": 1, "fragments": []}}},
    {"p": "response/fragments", "o": "APPEND",
     "v": [{"type": "RESPONSE", "content": "第一段"}]},
    {"p": "response/fragments/0/content", "o": "APPEND", "v": "，第二段。"},
    {"p": "response/finish_reason", "o": "SET", "v": "stop"},
]
EXPECTED = "第一段，第二段。"

PAGE = """<!doctype html><meta charset="utf-8">
<button id="go" onclick="go()">go</button>
<script>
async function go() {
  const resp = await fetch('/api/stream', {method: 'POST'});
  const reader = resp.body.getReader();
  while (true) { const {done} = await reader.read(); if (done) break; }
  window.__ab_done = true;
}
</script>
"""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.0"

    def do_GET(self):  # noqa: N802
        body = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):  # noqa: N802
        if self.path != "/api/stream":
            self.send_error(404)
            return
        self.send_response(200)
        # 故意不带 charset：验证 _repair_encoding 能修复 CDP 的 latin-1 双重编码
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()
        for ev in FRAMES:
            self.wfile.write(("data: " + json.dumps(ev, ensure_ascii=False) + "\n\n").encode("utf-8"))
            self.wfile.flush()
            time.sleep(0.05)
        self.wfile.write(b"data: [DONE]\n\n")
        self.wfile.flush()
        self.close_connection = True

    def log_message(self, fmt, *args):  # noqa: A003
        pass


def serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main() -> None:
    server, base = serve()
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.goto(base + "/", wait_until="domcontentloaded")

            capture = StreamCapture(page, ["/api/stream"])
            assert capture.start() is True
            page.evaluate("() => { go(); }")

            state = {}
            deadline = time.time() + 20
            while time.time() < deadline:
                state = capture.poll()
                if state.get("terminal"):
                    break
                page.wait_for_timeout(200)

            print("poll state:", {
                "matched": state.get("matched"),
                "finished": state.get("finished"),
                "terminal": state.get("terminal"),
                "latest": state.get("latest"),
            })
            assert state.get("terminal"), f"未识别到流完成：{state}"

            capture.read_bodies()
            body, summary = capture.latest_body()
            print("body type:", type(body).__name__, "| bytes:", len(body))
            print("body tail:", repr(body[-180:]))
            print("utf8 decode:", body.decode("utf-8", "replace")[-120:].encode("unicode_escape"))
            assert body, "response.body() 为空：Chromium 未保留 SSE 正文"

            parsed = parse_stream("deepseek", body, summary.get("content_type", ""))
            print("parsed:", parsed.text.encode("ascii", "replace").decode(),
                  "| complete:", parsed.complete)
            assert parsed.text == EXPECTED, repr(parsed.text)
            assert parsed.complete is True

            capture.stop()
            # stop() 之后监听器必须真正移除，否则一整批提问会不断累积回调
            before = len(capture.summaries())
            page.evaluate("() => { go(); }")
            page.wait_for_timeout(1500)
            assert len(capture.summaries()) == before, "stop() 后监听器仍在接收事件"

            # ---- 集成：_wait_answer 收到 capture 的 terminal 后应立即返回 ----
            page.goto(base + "/", wait_until="domcontentloaded")
            tmp = tempfile.TemporaryDirectory(prefix="answerbit-stream-test-")
            collector = LocalCollector(
                str(Path(tmp.name) / "profiles"), lambda _m: None,
                str(Path(tmp.name) / "failures"),
            )
            sel = {
                "answer": "#answer",
                "stop": "",
                "stream_urls": ["/api/stream"],
                "stream_parser": "deepseek",
                "stream_settle_secs": 0.2,
                "answer_start_timeout": 30,
            }
            snap = collector._snapshot(page, sel)
            capture = StreamCapture(page, sel["stream_urls"])
            capture.start()
            page.evaluate("() => { go(); }")
            collector._wait_answer(page, sel, 30, snap, "测试问题", capture=capture)
            assert collector.last_completion_source == "stream"
            assert collector.last_complete is True
            assert collector.last_stream_answer == EXPECTED, repr(collector.last_stream_answer)
            capture.stop()

            browser.close()
    finally:
        server.shutdown()
    print("stream capture: OK")


if __name__ == "__main__":
    main()
