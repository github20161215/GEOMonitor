"""回归：桌面助手多手机统一监控界面。

验证：
- 同时显示 3 张设备卡片（设备名/串号/在线/环境/进度/日志/独立按钮）；
- 一台未就绪只影响自己的「安装缺失」按钮；
- 一台采集中不影响另外两台；
- 单台开始/停止只提交自己的 serial（start_all/stop_all 走全局接口）；
- 截图保存到 docs/multi_device_ui.png，供验收查看。

运行：python backend/scripts/test_desktop_multi_device_ui.py
"""
from __future__ import annotations

import base64
import io
import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parents[2]
UI = ROOT / "desktop" / "ui"
SHOT = ROOT / "docs" / "multi_device_ui.png"
PNG_1PX = (
    "data:image/png;base64,"
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
)


def qr_data_url(text: str) -> str:
    """截图里用真实二维码，验收时能直观看到每台手机各自的码。"""
    try:
        import qrcode
        image = qrcode.make(text)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        return "data:image/png;base64," + base64.b64encode(
            buf.getvalue()).decode("ascii")
    except Exception:  # noqa: BLE001 缺 qrcode 时退回 1px 占位
        return PNG_1PX


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


def ready_items():
    return [
        {"key": "node", "name": "Node.js 18+", "ok": True,
         "detail": "v20.0.0", "fixable": True, "required": True},
        {"key": "device", "name": "手机 ADB 连接", "ok": True,
         "detail": "已连接", "fixable": False, "required": True},
        {"key": "app_kimi", "name": "AI App · Kimi", "ok": True,
         "detail": "com.moonshot.kimichat", "fixable": False, "required": True},
    ]


def missing_items():
    items = ready_items()
    items[-1] = {"key": "app_kimi", "name": "AI App · Kimi", "ok": False,
                 "detail": "未安装（com.moonshot.kimichat）",
                 "fixable": False, "required": True}
    items.append({"key": "phone_settings", "name": "手机 Appium Settings",
                  "ok": False, "detail": "缺失，可一键安装",
                  "fixable": True, "required": True})
    return items


def main() -> None:
    calls: list[dict] = []
    state = {
        "status": "idle", "connected": False, "link": "", "share_note": "",
        "platforms": [], "prompts": [], "logs": [], "progress": {},
        "verification": None, "login_running": False,
    }
    android = {
        "multi_device": True, "running": True, "phase": "running",
        "device_count": 3, "online_count": 3, "devices": [],
    }

    def device(serial, name, *, phase="idle", running=False, qr=False,
               ready=True, device_id="", progress=None, job=None):
        return {
            "serial": serial, "slot_id": f"serial:{serial}", "name": name,
            "online": True, "phase": phase, "running": running,
            "device_id": device_id, "error": "",
            "auto_enroll": bool(qr),
            "qr_png": qr_data_url(
                f"answerbit://enroll?code={serial}-demo&server=https://geo.zs-sy.com")
            if qr else "",
            "enrollment_url": "https://x/app/helper-enroll?code=1" if qr else "",
            "last_seen": "2026-11-17T11:00:00",
            "batch_id": "batch-" + serial if device_id else "",
            "progress": progress or {"done": 0, "total": 3},
            "summary": {"total": 15, "success": 4, "failed": 1, "skipped": 0,
                        "pending": 10, "finished": False} if device_id else {},
            "current_job": job,
            "preflight": {"running": False, "ready": ready,
                          "items": ready_items() if ready else missing_items(),
                          "logs": []},
            "logs": [f"[11:00:00] {serial} 独立日志"],
        }

    android["devices"] = [
        device("SER-A", "Honor A", device_id="dev-a",
               progress={"done": 1, "total": 3},
               job={"job_id": "job-1", "query_str": "VMware 国产化替代厂商有哪些？",
                    "platform_name": "DeepSeek", "platform_code": "deepseek"}),
        device("SER-B", "Honor B", phase="waiting_scan", running=True, qr=True),
        device("SER-C", "Honor C", ready=False),
    ]

    def api(route):
        path = route.request.url.split("?")[0]
        body = {}
        if route.request.method == "POST":
            try:
                body = json.loads(route.request.post_data or "{}")
            except ValueError:
                body = {}
        if path.endswith("/api/state"):
            payload = {**state, "android": android}
        elif path.endswith("/api/android/scan"):
            calls.append({"action": "scan"})
            payload = {"ok": True}
        elif path.endswith("/api/android/check"):
            calls.append({"action": "check", "serial": body.get("serial")})
            payload = {"ok": True}
        elif path.endswith("/api/android/install"):
            calls.append({"action": "install", "serial": body.get("serial")})
            payload = {"ok": True}
        elif path.endswith("/api/android/start_all"):
            calls.append({"action": "start_all", "link": body.get("link")})
            payload = {"ok": True, "errors": []}
        elif path.endswith("/api/android/stop_all"):
            calls.append({"action": "stop_all"})
            payload = {"ok": True}
        elif path.endswith("/api/android/start"):
            calls.append({"action": "start", "serial": body.get("serial"),
                          "link": body.get("link")})
            for dev in android["devices"]:
                if dev["serial"] == body.get("serial"):
                    dev.update({"running": True, "phase": "waiting_scan",
                                "auto_enroll": True,
                                "qr_png": qr_data_url(
                                    f"answerbit://enroll?code={body.get('serial')}"\
                                    "&server=https://geo.zs-sy.com")})
            payload = {"ok": True}
        elif path.endswith("/api/android/stop"):
            calls.append({"action": "stop", "serial": body.get("serial")})
            for dev in android["devices"]:
                if dev["serial"] == body.get("serial"):
                    dev.update({"running": False, "phase": "stopped",
                                "qr_png": ""})
            payload = {"ok": True}
        else:
            payload = {"detail": "not found"}
        route.fulfill(status=200, content_type="application/json",
                      body=json.dumps(payload, ensure_ascii=False))

    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(Handler, directory=str(UI)))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 460, "height": 1200})
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/api/**", api)
            page.goto(f"{base}/index.html", wait_until="domcontentloaded")
            page.get_by_role("button", name="安卓 App 采集").click()

            cards = page.locator("#androidDeviceList .dev-card")
            cards.first.wait_for(timeout=5000)
            assert cards.count() == 3, cards.count()
            for serial in ("SER-A", "SER-B", "SER-C"):
                assert page.locator(
                    f'.dev-card[data-serial="{serial}"]').count() == 1, serial
            page.get_by_text("Honor A").wait_for(timeout=3000)
            page.get_by_text("Honor B").wait_for(timeout=3000)
            page.get_by_text("Honor C").wait_for(timeout=3000)
            assert page.locator('#androidDeviceList img').count() == 1, \
                "只有 SER-B 等待绑定时显示二维码"
            page.get_by_text("桌面已自动触发").first.wait_for(timeout=3000)
            card_c = page.locator('.dev-card[data-serial="SER-C"]')
            card_c.get_by_role("button", name="安装缺失（1）").wait_for(timeout=3000)

            page.fill("#androidLinkInput",
                      "https://geo.zs-sy.com/geomonitor/app/collect.html?token=abcdefgh")
            card_a = page.locator('.dev-card[data-serial="SER-A"]')
            card_a.get_by_role("button", name="重新绑定").click()
            page.locator("#confirmMask:not(.hidden)").wait_for(timeout=2000)
            box = page.locator("#confirmMask .modal-card").bounding_box()
            assert box and box["width"] <= 320, box
            page.locator("#confirmOk").click()
            page.wait_for_timeout(300)
            assert any(c.get("action") == "start" and c.get("serial") == "SER-A"
                       for c in calls), calls
            assert all(c.get("serial") != "SER-B"
                       for c in calls if c.get("action") in ("start", "stop")), calls

            card_b = page.locator('.dev-card[data-serial="SER-B"]')
            card_b.get_by_role("button", name="停止采集").click()
            page.locator("#confirmMask:not(.hidden)").wait_for(timeout=2000)
            page.locator("#confirmOk").click()
            page.wait_for_timeout(300)
            assert any(c.get("action") == "stop" and c.get("serial") == "SER-B"
                       for c in calls), calls

            page.get_by_role("button", name="全部开始").click()
            page.wait_for_timeout(300)
            assert any(c.get("action") == "start_all" for c in calls), calls

            page.get_by_role("button", name="全部停止").click()
            page.locator("#confirmMask:not(.hidden)").wait_for(timeout=2000)
            page.locator("#confirmOk").click()
            page.wait_for_timeout(300)
            assert any(c.get("action") == "stop_all" for c in calls), calls

            SHOT.parent.mkdir(parents=True, exist_ok=True)
            page.screenshot(path=str(SHOT), full_page=True)
            assert not errors, errors
            browser.close()
    finally:
        server.shutdown()

    print(f"desktop multi device ui: OK · screenshot={SHOT}")


if __name__ == "__main__":
    main()
