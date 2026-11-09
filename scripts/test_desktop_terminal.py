"""Regression: a finished SSE stream must not mark a truncated DOM as complete.

DeepSeek's terminal event can arrive while the parsed stream has no usable
answer fragment. The old code set last_complete=True immediately; the new code
must continue with DOM stability and leave last_complete=False at timeout.
"""

from __future__ import annotations

import sys
import tempfile
import threading
import time as real_time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

import desktop.collector as collector_module  # noqa: E402
from desktop.collector import LocalCollector  # noqa: E402

PAGE = """<!doctype html><meta charset="utf-8">
<div id="answer2">短片段</div>
<div contenteditable="true" class="chat-input"></div>"""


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


class FakeCapture:
    """Stream is terminal, but parsing yields no answer text."""

    def poll(self):
        return {"started": True, "terminal": True, "in_flight": False}

    def read_bodies(self):
        return None

    def latest_body(self):
        return (
            b'data: {"v": "SEARCHING", "debug": '
            b'"https://example.com/x?token=secret"}\n\n',
            {"content_type": "text/event-stream"},
        )

    def summaries(self):
        return []


class FakeGoodCapture:
    """Stream has a complete RESPONSE fragment; terminal should mark complete."""

    def poll(self):
        return {"started": True, "terminal": True, "in_flight": False}

    def read_bodies(self):
        return None

    def latest_body(self):
        body = (
            'data: {"v": {"response": {"fragments": ['
            '{"type": "RESPONSE", "content": "网络流完整回答"}]}}}\n\n'
            'data: {"p": "response/finish_reason", "o": "SET", "v": "stop"}\n\n'
            'data: [DONE]\n\n'
        )
        return (
            body.encode("utf-8"),
            {"content_type": "text/event-stream"},
        )

    def summaries(self):
        return []


class FakeTime:
    strftime = staticmethod(real_time.strftime)

    def __init__(self):
        self.now = 1000.0

    def time(self):
        self.now += 1.0
        return self.now

    def sleep(self, _seconds):
        return None


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            collector = LocalCollector(
                str(Path(tmp) / "profiles"),
                lambda msg: logs.append(str(msg)),
                str(Path(tmp) / "failures"),
            )
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(base + "/", wait_until="domcontentloaded")
                sel = {
                    "input": '[contenteditable="true"]',
                    "answer": "#answer2",
                    "answer_candidates": [],
                    "stop": "",
                    "stable_secs": 1,
                    "min_wait_secs": 0,
                    "min_answer_chars": 300,
                    "answer_start_timeout": 30,
                    "stream_parser": "deepseek",
                    "stream_settle_secs": 0,
                }
                snap = collector._snapshot(page, sel)
                page.evaluate(
                    "document.getElementById('answer2').textContent = '短片段，新增内容'"
                )
                fake_time = FakeTime()
                with patch.object(collector_module, "time", fake_time):
                    collector._wait_answer(
                        page, sel, 20, snap, "测试问题", capture=FakeCapture()
                    )
                assert collector.last_complete is False, "解析失败的 terminal 不能标记完成"
                assert collector.last_stream_answer == ""
                assert any("未确认正文完整" in x for x in logs), logs
                # 解析失败要落盘原始 SSE，且 token 已脱敏
                bundles = list((Path(tmp) / "failures").glob("*-stream"))
                assert bundles, "解析失败未保存原始 SSE"
                raw = (bundles[0] / "stream.txt").read_text(encoding="utf-8")
                assert "SEARCHING" in raw, raw
                assert "secret" not in raw, raw
                assert "token=***" in raw, raw

                # 正向：流正文解析成功且 complete=True，才能按网络流完成
                fake_time = FakeTime()
                with patch.object(collector_module, "time", fake_time):
                    collector._wait_answer(
                        page, sel, 20, snap, "测试问题",
                        capture=FakeGoodCapture(),
                    )
                assert collector.last_complete is True
                assert collector.last_completion_source == "stream"
                assert collector.last_stream_answer == "网络流完整回答"
                browser.close()
    finally:
        server.shutdown()
    print("desktop terminal: OK")


if __name__ == "__main__":
    main()
