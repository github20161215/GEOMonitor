"""回归：桌面助手安卓 Tab 的单手机兼容 UI。

多设备改造后仍要保证只连一台手机时的流程可用：
- 一张设备卡片 + 环境检测缺失项；
- 点「重新检测」后卡片变为环境就绪；
- 填写链接后单台开始只提交该串号。

运行：python backend/scripts/test_desktop_android_ui.py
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


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


def items(ready: bool) -> list[dict]:
    rows = [
        {"key": "node", "name": "Node.js 18+", "ok": True,
         "detail": "v20.0.0", "fixable": True, "required": True},
        {"key": "py_appium", "name": "内置 Appium Python 客户端", "ok": True,
         "detail": "已就绪", "fixable": False, "required": True},
    ]
    if not ready:
        rows.append({"key": "appium_server", "name": "Appium Server",
                     "ok": False, "detail": "未运行", "fixable": True,
                     "required": True})
    return rows


def main() -> None:
    calls: list[dict] = []
    device = {
        "serial": "SER-ONLY", "slot_id": "serial:SER-ONLY", "name": "Honor Solo",
        "online": True, "phase": "idle", "running": False, "device_id": "",
        "error": "", "qr_png": "", "enrollment_url": "",
        "last_seen": "", "batch_id": "", "progress": {"done": 0, "total": 0},
        "summary": {}, "current_job": None,
        "preflight": {"running": False, "ready": False, "items": items(False),
                      "logs": ["开始环境检测…"]},
        "logs": ["[10:00:00] 等待检测"],
    }
    android = {"multi_device": True, "devices": [device],
               "running": False, "phase": "idle"}
    web_state = {
        "status": "idle", "connected": False, "link": "", "share_note": "",
        "platforms": [], "prompts": [], "logs": [], "progress": {},
        "verification": None, "login_running": False,
    }

    def api(route):
        path = route.request.url.split("?")[0]
        body = {}
        if route.request.method == "POST":
            try:
                body = json.loads(route.request.post_data or "{}")
            except ValueError:
                body = {}
        if path.endswith("/api/state"):
            payload = {**web_state, "android": android}
        elif path.endswith("/api/android/check"):
            calls.append({"action": "check", "serial": body.get("serial")})
            device["preflight"] = {"running": False, "ready": True,
                                   "items": items(True), "logs": ["全部就绪"]}
            payload = {"ok": True}
        elif path.endswith("/api/android/start"):
            calls.append({"action": "start", "serial": body.get("serial")})
            device.update({"running": True, "phase": "waiting_scan",
                           "qr_png": ""})
            payload = {"ok": True}
        else:
            payload = {"ok": True}
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps(payload, ensure_ascii=False))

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
            page.route("**/api/**", api)
            page.goto(f"{base}/index.html", wait_until="domcontentloaded")
            page.get_by_role("button", name="安卓 App 采集").click()
            page.get_by_text("Honor Solo").wait_for(timeout=5000)
            assert page.locator("#androidDeviceList .dev-card").count() == 1
            page.get_by_text("缺少 1 项").first.wait_for(timeout=3000)

            page.get_by_role("button", name="重新检测").click()
            page.get_by_text("环境就绪").first.wait_for(timeout=5000)
            assert any(c.get("action") == "check"
                       and c.get("serial") == "SER-ONLY" for c in calls), calls

            link = "https://geo.zs-sy.com/geomonitor/app/collect.html?token=abcdefgh"
            page.fill("#androidLinkInput", link)
            page.get_by_role("button", name="开始采集").click()
            page.wait_for_timeout(300)
            assert any(c.get("action") == "start"
                       and c.get("serial") == "SER-ONLY" for c in calls), calls
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
    print("desktop android ui (single device): OK")


if __name__ == "__main__":
    main()
