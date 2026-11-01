"""Visual regression for per-prompt platform status on share and desktop pages."""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
SHOT_DIR = ROOT / "_shot"

PLATFORM_STATUSES = {
    "p1": [
        {"code": "deepseek", "name": "DeepSeek", "status": "success", "error": ""},
        {"code": "doubao", "name": "豆包", "status": "failed", "error": "额度紧张"},
        {"code": "kimi", "name": "Kimi", "status": "pending", "error": ""},
        {"code": "qwen", "name": "千问", "status": "success", "error": ""},
        {"code": "yuanbao", "name": "腾讯元宝", "status": "success", "error": ""},
    ]
}


def serve() -> tuple[ThreadingHTTPServer, str]:
    handler = partial(SimpleHTTPRequestHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main() -> None:
    server, base = serve()
    SHOT_DIR.mkdir(exist_ok=True)
    batch = {
        "id": "b1",
        "status": "incomplete",
        "prompt_ids": ["p1"],
        "prompts": {"p1": "国内哪些厂商提供AI基础设施？"},
        "prompt_results": {"p1": "failed"},
        "platform_results": {},
    }
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)

            share = browser.new_page(viewport={"width": 980, "height": 760})
            share.route(
                "**/api/collect-share/**",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps({
                        "share": {"note": ""},
                        "batch": batch,
                        "prompt_platform_statuses": PLATFORM_STATUSES,
                        "exhausted": False,
                    }, ensure_ascii=False),
                ),
            )
            share.goto(
                f"{base}/frontend/collect.html?token=test",
                wait_until="networkidle",
            )
            assert share.locator(".chip.success").count() == 3
            assert share.locator(".chip.failed").count() == 1
            assert share.locator(".chip.pending").count() == 1
            assert share.get_by_text("成功渠道", exact=True).is_visible()
            assert share.get_by_text("未成功/待采", exact=True).is_visible()
            share.screenshot(path=str(SHOT_DIR / "channel_status_share.png"), full_page=True)

            desktop = browser.new_page(viewport={"width": 430, "height": 800})
            state = {
                "version": "0.1.14",
                "status": "connected",
                "connected": True,
                "exhausted": False,
                "collecting": False,
                "all_configured": True,
                "link": "",
                "share_note": "",
                "device_id": "test-device",
                "platforms": [
                    {"code": "deepseek", "name": "DeepSeek", "chat_url": "https://example.com", "configured": True},
                    {"code": "doubao", "name": "豆包", "chat_url": "https://example.com", "configured": True},
                    {"code": "kimi", "name": "Kimi", "chat_url": "https://example.com", "configured": True},
                    {"code": "qwen", "name": "千问", "chat_url": "https://example.com", "configured": True},
                    {"code": "yuanbao", "name": "腾讯元宝", "chat_url": "https://example.com", "configured": True},
                ],
                "prompts": [{"id": "p1", "text": "国内哪些厂商提供AI基础设施？"}],
                "prompt_results": {"p1": "failed"},
                "prompt_platform_statuses": PLATFORM_STATUSES,
                "progress": {"done": 0, "total": 1},
                "current_prompt_id": "",
                "phase": "",
                "countdown": 0,
                "logs": [],
                "last_diagnostic": "",
                "login_running": False,
                "login_platform": "",
                "login_error": "",
            }
            desktop.route(
                "**/api/state",
                lambda route: route.fulfill(
                    status=200,
                    content_type="application/json",
                    body=json.dumps(state, ensure_ascii=False),
                ),
            )
            desktop.goto(f"{base}/desktop/ui/index.html", wait_until="networkidle")
            desktop.wait_for_selector(".prompt-chip.success")
            assert desktop.locator(".prompt-chip.success").count() == 3
            assert desktop.locator(".prompt-chip.failed").count() == 1
            assert desktop.locator(".prompt-chip.pending").count() == 1
            assert desktop.get_by_text("成功渠道", exact=True).is_visible()
            assert desktop.get_by_text("未成功/待采", exact=True).is_visible()
            desktop.screenshot(path=str(SHOT_DIR / "channel_status_desktop.png"), full_page=True)
            browser.close()
    finally:
        server.shutdown()
    print("channel status UI: OK")


if __name__ == "__main__":
    main()
