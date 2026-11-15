"""回归：collect.html 分享页只提供下载/说明。

安卓 App 采集的二维码和一键启动已经移到桌面助手；分享页的安卓 Tab
只显示「下载桌面助手 + 复制链接 + 使用步骤」。
"""
from __future__ import annotations

import json
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
from browser_launch import launch_chromium  # noqa: E402

FRONTEND = ROOT / "frontend"
TOKEN = "test-token"


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


def main() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(FRONTEND)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_playwright() as p:
            browser = launch_chromium(p, headless=True)
            page = browser.new_page(viewport={"width": 760, "height": 1100})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def handle_api(route):
                path = route.request.url.split("?")[0]
                if path.endswith("/api/collect-share/capabilities"):
                    body = {"desktop": {"available": True}}
                else:
                    body = {"detail": "not found"}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(body, ensure_ascii=False))

            page.route("**/api/**", handle_api)
            page.goto(f"{base}/collect.html?token={TOKEN}",
                      wait_until="domcontentloaded")
            page.get_by_role("button", name="下载桌面助手").wait_for(timeout=5000)
            page.get_by_text("使用步骤").wait_for(timeout=5000)

            page.get_by_role("button", name="安卓 App 采集").click()
            page.get_by_text("桌面助手一键启动").wait_for(timeout=5000)
            page.get_by_text("手机只扫码").wait_for(timeout=5000)
            page.get_by_text("一键启动安卓采集").first.wait_for(timeout=5000)
            assert page.get_by_role("button", name="下载桌面助手").is_visible()
            assert page.get_by_role("button", name="复制本页链接").is_visible()
            assert "生成绑定二维码" not in page.content()
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
    print("collect android tab ui: OK")


if __name__ == "__main__":
    main()
