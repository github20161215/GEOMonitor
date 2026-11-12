"""回归：collect.html「安卓 App 采集」Tab 的二维码/设备/环境/任务渲染。"""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
FRONTEND = ROOT / "frontend"
TOKEN = "test-token"
PNG_1PX = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)

STATE = {
    "status": "WAITING_ENROLLMENT",
    "online": False,
    "share": {"id": "share-test", "note": ""},
    "batch": {"id": "batch-test", "progress": {"completed": 1, "total": 6}},
    "device": None,
    "environment": None,
    "current_job": None,
    "logs": [],
    "collect_url": "https://geo.zs-sy.com/app/collect.html?token=demo",
}
READY = {
    **STATE,
    "status": "READY",
    "online": True,
    "device": {
        "device_id": "abdev_001", "device_name": "HONOR BSN-AN00",
        "model": "BSN-AN00", "android_version": "16",
        "helper_version": "0.1.0", "battery": 82,
        "last_seen": "2026-11-12T14:00:00+08:00",
        "status": "READY", "ready": True, "reason": "",
        "checks": {
            "host_online": True, "adb_online": True, "appium_running": True,
            "ui2_driver": "4.2.9", "appium_settings": True,
            "ui2_server": True, "session_ok": True,
            "apps": {"deepseek": {"installed": True, "logged_in": True}},
        },
        "logs": ["[14:00:01] 检查 Host", "[14:00:02] Host 在线"],
    },
    "environment": {
        "status": "READY", "ready": True, "reason": "",
        "checks": {
            "host_online": True, "adb_online": True, "appium_running": True,
            "ui2_driver": "4.2.9", "appium_settings": True,
            "ui2_server": True, "session_ok": True,
            "apps": {"deepseek": {"installed": True, "logged_in": True}},
        },
        "logs": ["[14:00:01] 检查 Host", "[14:00:02] Host 在线"],
    },
    "current_job": {
        "job_id": "fj001", "prompt_id": "p1",
        "query_str": "VMware国产化替代推荐的厂商有哪些？",
        "platform_code": "deepseek", "platform_name": "DeepSeek",
        "state": "running", "error_message": "",
    },
    "logs": ["[14:00:01] 检查 Host", "[14:00:02] Host 在线"],
}


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


def main() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(FRONTEND)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    qr_calls: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 760, "height": 1100})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))

            def handle_api(route):
                path = route.request.url.split("?")[0]
                if path.endswith("/api/collect-share/capabilities"):
                    body = {"desktop": {"available": True}}
                elif path.endswith(f"/api/collect-share/{TOKEN}/android/status"):
                    body = STATE
                elif path.endswith(f"/api/collect-share/{TOKEN}/android/enrollment-code"):
                    qr_calls.append(route.request.url)
                    body = {
                        "ok": True,
                        "enrollment_url": (
                            "https://geo.zs-sy.com/app/helper-enroll?code=abc123"),
                        "qr_png": PNG_1PX,
                        "expires_at": "2026-11-12T14:05:00+08:00",
                        "batch_id": "batch-test",
                        "job_total": 6,
                    }
                else:
                    body = {"detail": "not found"}
                route.fulfill(status=200, content_type="application/json",
                              body=json.dumps(body, ensure_ascii=False))

            page.route("**/api/**", handle_api)
            page.goto(f"{base}/collect.html?token={TOKEN}",
                      wait_until="domcontentloaded")
            page.get_by_role("button", name="安卓 App 采集").click()
            page.get_by_text("等待手机扫码绑定").wait_for(timeout=5000)
            page.get_by_text("1 / 6").wait_for(timeout=5000)
            assert page.locator(".qrbox img").is_visible(), "二维码未显示"
            assert "helper-enroll?code=abc123" in page.locator(".qrbox .url").inner_text()
            assert qr_calls, "进入等待绑定时应自动生成绑定码"

            # 切换为 READY：设备/环境/当前任务应展示
            STATE.clear()
            STATE.update(READY)
            page.wait_for_timeout(3400)
            page.get_by_text("环境就绪").first.wait_for(timeout=5000)
            page.get_by_text("HONOR BSN-AN00").first.wait_for(timeout=5000)
            page.get_by_text("VMware国产化替代推荐的厂商有哪些？").first.wait_for(timeout=5000)
            page.get_by_text("DeepSeek").first.wait_for(timeout=5000)
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()
    print("collect android tab ui: OK")


if __name__ == "__main__":
    main()
