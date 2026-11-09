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
sys.path.insert(0, str(ROOT / "backend"))

from app.collector_browser import BrowserAdapter  # noqa: E402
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
    "/captcha-hidden": """<!doctype html><meta charset="utf-8">
      <div contenteditable="true" class="chat-input"></div>
      <iframe style="display:none" srcdoc="<div>请拖动下方滑块完成验证</div>"></iframe>""",
    "/captcha-hidden-text": """<!doctype html><meta charset="utf-8">
      <div contenteditable="true" class="chat-input"></div>
      <div style="display:none">请拖动下方滑块完成验证</div>""",
    "/captcha-visible-iframe": """<!doctype html><meta charset="utf-8">
      <div contenteditable="true" class="chat-input"></div>
      <iframe style="width:400px;height:200px"
              srcdoc="<div>请拖动下方滑块完成验证</div>"></iframe>""",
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

                # 隐藏 iframe / 隐藏文本中的残留验证码不能误报
                page.goto(base + "/captcha-hidden", wait_until="domcontentloaded")
                collector.verify_login(
                    page,
                    {"code": "qwen", "chat_url": base + "/captcha-hidden"},
                    "隐藏验证码 iframe",
                )
                page.goto(base + "/captcha-hidden-text",
                          wait_until="domcontentloaded")
                collector.verify_login(
                    page,
                    {"code": "qwen", "chat_url": base + "/captcha-hidden-text"},
                    "隐藏验证码文本",
                )

                # 可见 iframe 内的验证码仍必须拦截
                page.goto(base + "/captcha-visible-iframe",
                          wait_until="domcontentloaded")
                try:
                    collector.verify_login(
                        page,
                        {"code": "qwen",
                         "chat_url": base + "/captcha-visible-iframe"},
                        "可见验证码 iframe",
                    )
                except CaptchaError:
                    pass
                else:
                    raise AssertionError("可见 iframe 验证码不能被忽略")

                # 服务端浏览器适配器也使用可见性判断
                adapter = BrowserAdapter.__new__(BrowserAdapter)
                page.goto(base + "/captcha-hidden", wait_until="domcontentloaded")
                adapter._check_captcha(page, "服务端隐藏验证码")
                page.goto(base + "/captcha-visible-iframe",
                          wait_until="domcontentloaded")
                try:
                    adapter._check_captcha(page, "服务端可见验证码")
                except RuntimeError:
                    pass
                else:
                    raise AssertionError("服务端可见 iframe 验证码不能被忽略")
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
