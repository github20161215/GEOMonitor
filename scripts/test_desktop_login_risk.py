"""Regression tests for desktop login detection and risk-control cooldown."""

from __future__ import annotations

import tempfile
import threading
import sys
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import (
    DOMESTIC_DIRECT_BYPASS,
    KIMI_CHAT_URL,
    CaptchaError,
    LocalCollector,
    LoginExpiredError,
)

PAGES = {
    "/kimi": """<!doctype html><meta charset="utf-8">
      <div contenteditable="true" class="chat-input"></div>
      <div class="login-modal-next-mask"><div class="login-desktop-cn">
        手机号码登录 <input placeholder="验证码">
      </div></div>""",
    "/clean": """<!doctype html><meta charset="utf-8">
      <div contenteditable="true" class="chat-input"></div>""",
    "/captcha": """<!doctype html><meta charset="utf-8">
      <div contenteditable="true" class="chat-input"></div>
      <div class="risk-box">请拖动下方滑块完成验证</div>""",
}


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PAGES.get(self.path)
        if body is None:
            self.send_error(404)
            return
        payload = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A003
        pass


def serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main() -> None:
    server, base = serve()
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

                page.goto(base + "/kimi", wait_until="domcontentloaded")
                try:
                    collector.verify_login(
                        page,
                        {"code": "kimi", "chat_url": base + "/kimi"},
                        "测试登录保存",
                    )
                except LoginExpiredError:
                    pass
                else:
                    raise AssertionError("Kimi 登录框必须被识别为登录失效")

                page.goto(base + "/clean", wait_until="domcontentloaded")
                collector.verify_login(
                    page,
                    {"code": "kimi", "chat_url": base + "/clean"},
                    "测试采集前",
                )
                assert collector.is_login_verified("kimi")

                page.goto(base + "/captcha", wait_until="domcontentloaded")
                try:
                    collector.verify_login(
                        page,
                        {"code": "qwen", "chat_url": base + "/captcha"},
                        "测试风控",
                    )
                except CaptchaError:
                    pass
                else:
                    raise AssertionError("真实验证码不能被忽略")
                browser.close()

            collector.clear_risk_state("doubao")
            first = collector.record_risk_hit("doubao")
            second = collector.record_risk_hit("doubao")
            assert first == 10 * 60, first
            assert second == 60 * 60, second
            assert collector.risk_cooldown_remaining("doubao") > 0
            collector.mark_logged_in("doubao")
            assert collector.risk_cooldown_remaining("doubao") == 0

            assert "*.kimi.com" in DOMESTIC_DIRECT_BYPASS
            assert "*.doubao.com" in DOMESTIC_DIRECT_BYPASS
            assert "*.qianwen.com" in DOMESTIC_DIRECT_BYPASS
            assert collector.chat_url_for({
                "code": "kimi", "chat_url": "https://kimi.moonshot.cn"
            }) == KIMI_CHAT_URL
    finally:
        server.shutdown()
    print("desktop login/risk: OK")


if __name__ == "__main__":
    main()
