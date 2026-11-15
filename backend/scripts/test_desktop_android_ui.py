"""回归：桌面助手「安卓 App 采集」环境检测 + 一键启动。

验证：
- 环境未就绪时只显示检测清单和「一键安装缺失环境」，不显示采集链接输入框；
- 检测就绪后才出现链接输入框和一键启动按钮；
- 启动调用 /api/android/start，二维码和等待扫码状态正常显示。
"""
from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "desktop" / "ui"
PNG_1PX = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


def preflight_ready(ready: bool) -> dict:
    items = [
        {"key": "node", "name": "Node.js 18+", "ok": True,
         "detail": "v20.0.0", "fixable": True, "required": True},
        {"key": "py_appium", "name": "内置 Appium Python 客户端", "ok": True,
         "detail": "已就绪", "fixable": False, "required": True},
    ]
    if not ready:
        items.append({"key": "appium_server", "name": "Appium Server",
                      "ok": False, "detail": "未运行", "fixable": True,
                      "required": True})
    return {
        "running": False, "ready": ready, "items": items,
        "logs": ["环境检测完成：" + ("全部就绪" if ready else "仍有缺失项")],
    }


def main() -> None:
    calls: list[str] = []
    android = {
        "running": False, "phase": "idle", "error": "", "qr_png": "",
        "enrollment_url": "", "device_id": "", "serial": "",
        "server_status": {}, "logs": [],
        "preflight": preflight_ready(False),
    }
    web_state = {
        "status": "idle", "connected": False, "link": "", "share_note": "",
        "platforms": [], "prompts": [], "logs": [], "progress": {},
        "verification": None, "login_running": False,
    }

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(UI)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 420, "height": 900})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def api(route):
                path = route.request.url.split("?")[0]
                if path.endswith("/api/state"):
                    body = {**web_state, "android": android}
                elif path.endswith("/api/android/check"):
                    calls.append("check")
                    android["preflight"] = preflight_ready(True)
                    body = {"ok": True}
                elif path.endswith("/api/android/install"):
                    calls.append("install")
                    android["preflight"] = preflight_ready(True)
                    body = {"ok": True}
                elif path.endswith("/api/android/start"):
                    calls.append("start")
                    android.update({
                        "running": True, "phase": "waiting_scan",
                        "qr_png": PNG_1PX,
                        "enrollment_url": "https://x/app/helper-enroll?code=1",
                        "logs": ["请用手机扫码"],
                    })
                    body = {"ok": True}
                elif path.endswith("/api/android/stop"):
                    android.update({"running": False, "phase": "stopped"})
                    body = {"ok": True}
                else:
                    body = {"detail": "not found"}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(body, ensure_ascii=False))

            page.route("**/api/**", api)
            page.goto(f"{base}/index.html", wait_until="domcontentloaded")
            page.get_by_role("button", name="安卓 App 采集").click()
            page.get_by_text("电脑 / 手机环境检测").wait_for(timeout=5000)
            page.get_by_text("Appium Server").first.wait_for(timeout=5000)
            page.get_by_role("button", name="一键安装缺失环境（1）").wait_for(timeout=5000)
            assert page.locator("#androidStartArea").evaluate(
                "el => el.classList.contains('hidden')"), "环境未就绪时不应显示链接输入"

            page.get_by_role("button", name="重新检测").click()
            page.wait_for_function(
                "!document.getElementById('androidStartArea').classList.contains('hidden')",
                timeout=5000)
            assert "check" in calls, calls
            page.get_by_text("环境全部就绪").first.wait_for(timeout=5000)

            link = "https://geo.zs-sy.com/geomonitor/app/collect.html?token=abcdefgh"
            page.fill("#androidLinkInput", link)
            page.get_by_role("button", name="一键启动安卓采集").click()
            page.wait_for_timeout(300)
            assert "start" in calls, calls
            page.wait_for_function(
                "document.getElementById('androidPhase').textContent === '等待扫码'",
                timeout=5000)
            assert page.locator("#androidQr").is_visible(), "二维码未显示"
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
    print("desktop android ui: OK")


if __name__ == "__main__":
    main()
