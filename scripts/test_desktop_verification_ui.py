"""回归：桌面小组件“等待人工验证”提示卡与三个操作按钮。"""

from __future__ import annotations

import json
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
UI_DIR = ROOT / "desktop" / "ui"

STATE = {
    "version": "test",
    "device_id": "device-test",
    "link": "",
    "server": "",
    "status": "needs_verification",
    "error": "",
    "connected": True,
    "exhausted": False,
    "share_note": "",
    "batch_id": "batch-test",
    "prompts": [{"id": "p1", "text": "VMware国产化替代推荐的厂商有哪些？"}],
    "prompt_results": {},
    "prompt_platform_statuses": {},
    "platforms": [{
        "code": "qwen", "name": "千问",
        "chat_url": "https://chat.qwen.ai/",
        "configured": True, "verified": True, "risk_cooldown": 0,
    }],
    "all_configured": True,
    "login_running": False,
    "login_platform": "",
    "login_error": "",
    "collecting": True,
    "current_prompt_id": "p1",
    "phase": "waiting_answer",
    "last_diagnostic": "",
    "progress": {"done": 0, "total": 1},
    "countdown": 0,
    "verification": {
        "status": "needs_verification",
        "verification_platform": "qwen",
        "verification_platform_name": "千问",
        "verification_prompt_id": "p1",
        "verification_query": "VMware国产化替代推荐的厂商有哪些？",
        "verification_type": "slider",
        "verification_reason": "检测到可见的滑块验证",
        "verification_phase": "waiting_answer",
        "verification_started_at": "2026-11-11T09:37:59+08:00",
        "verification_deadline_at": "2026-11-11T09:42:59+08:00",
        "verification_remaining_secs": 298,
        "verification_screenshot": "/tmp/does-not-exist.png",
        "verification_attempt": 1,
        "verification_browser_open": True,
        "verification_check_failed": False,
        "verification_check_message": "",
    },
    "verification_remaining_secs": 298,
    "logs": ["[09:37:59] 检测到千问平台验证码：采集已暂停"],
}


class Handler(SimpleHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass


def main() -> None:
    (ROOT / "_shot").mkdir(exist_ok=True)
    handler = partial(Handler, directory=str(UI_DIR))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    posts: list[str] = []
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page(viewport={"width": 420, "height": 900})

            def handle_state(route):
                route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps(STATE, ensure_ascii=False),
                )

            def handle_post(route):
                posts.append(route.request.url)
                route.fulfill(
                    status=200, content_type="application/json",
                    body=json.dumps({"ok": True}, ensure_ascii=False),
                )

            page.route("**/api/state", handle_state)
            page.route("**/api/verification/**", handle_post)
            page.route("**/api/notification/repeat", handle_post)
            page.on("dialog", lambda dialog: dialog.accept())
            page.goto(base + "/index.html", wait_until="domcontentloaded")

            card = page.locator("#verificationCard")
            card.wait_for(state="visible", timeout=5000)
            assert "千问需要人工验证" in page.locator("#verifyTitle").inner_text()
            assert "VMware" in page.locator("#verifyQuery").inner_text()
            assert page.locator("#verifyPhase").inner_text() == "等待回答"
            assert "04:" in page.locator("#verifyRemain").inner_text()
            assert page.locator("#verifyFocusBtn").is_visible()
            assert page.locator("#verifyCheckBtn").is_visible()
            assert page.locator("#verifyPauseBtn").is_visible()
            assert page.locator("#pill").inner_text() == "等待人工验证"
            assert page.locator("#startBtn").is_hidden()  # collecting 中只显示停止
            assert page.locator("#runHint").inner_text()
            page.screenshot(path=str(ROOT / "_shot" / "desktop-verification-card.png"))

            # 点击“我已验证完成”和“打开验证窗口”会调用本地接管接口
            page.locator("#verifyCheckBtn").click()
            page.locator("#verifyFocusBtn").click()
            page.locator("#verifyNotifyBtn").click()
            page.wait_for_timeout(600)
            assert any("/api/verification/check" in u for u in posts), posts
            assert any("/api/verification/focus" in u for u in posts), posts
            assert any("/api/notification/repeat" in u for u in posts), posts

            # 暂停该平台：confirm 自动确认后应调用 pause
            page.locator("#verifyPauseBtn").click()
            page.wait_for_timeout(600)
            assert any("/api/verification/pause" in u for u in posts), posts

            # 验证结束后提示卡隐藏
            STATE["status"] = "running"
            STATE["verification"] = None
            STATE["verification_remaining_secs"] = 0
            page.wait_for_timeout(1600)
            card.wait_for(state="hidden", timeout=5000)
            assert page.locator("#pill").inner_text() == "采集中"
            browser.close()
    finally:
        server.shutdown()
    print("desktop verification ui: OK")


if __name__ == "__main__":
    main()
