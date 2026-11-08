"""Browser regression: the collection-rule dialog is read-only and has exactly 5 items."""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent

RULES = [
    {"title": "问答", "desc": "只采集用户提问与 AI 回答正文。"},
    {"title": "分享链接", "desc": "采集平台分享/会话链接；平台没有或获取失败时留空，不影响正文采集。"},
    {"title": "信源", "desc": "采集回答引用的来源链接；没有引用时留空，不影响正文采集。"},
    {"title": "标题", "desc": "记录提问标题（提问内容）。"},
    {"title": "平台", "desc": "记录回答所属平台。"},
]


def serve() -> tuple[ThreadingHTTPServer, str]:
    handler = partial(SimpleHTTPRequestHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def fulfill(route, body, status=200):
    route.fulfill(
        status=status,
        content_type="application/json",
        body=json.dumps(body, ensure_ascii=False),
    )


def main() -> None:
    server, base = serve()
    try:
        def handle_api(route):
            path = route.request.url.split(base, 1)[-1].split("?", 1)[0]
            if path == "/api/admin/auth/me":
                fulfill(route, {
                    "id": 1, "username": "admin", "is_super": True,
                    "perms": ["records"], "enabled": True,
                })
            elif path == "/api/meta":
                brand = {"id": "brand-test", "brand_name": "测试品牌"}
                fulfill(route, {
                    "brands": [brand], "brand": brand, "team": {"name": "测试团队"},
                    "platforms": [{"code": "deepseek", "name": "DeepSeek"}],
                })
            elif path in {"/api/records", "/api/prompts"}:
                fulfill(route, {"list": [], "prompts": [], "total": 0})
            elif path == "/api/admin/collect-rules":
                fulfill(route, {"rules": RULES})
            else:
                fulfill(route, {"detail": f"unexpected route {route.request.method} {path}"}, 404)

        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1400, "height": 900})
            context.add_init_script(
                "localStorage.setItem('ab_admin_token','test-token');"
                "localStorage.setItem('ab_admin_brand','brand-test');"
            )
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/api/**", handle_api)
            page.goto(f"{base}/admin/#/records", wait_until="networkidle")

            button = page.get_by_role("button", name="📋 采集规则")
            button.wait_for(timeout=15000)
            assert page.get_by_role("button", name="⚙ 自定义AI采集规则").count() == 0
            assert page.get_by_role("button", name="📋 AI采集规则").count() == 0
            button.click()

            modal = page.locator("[data-rulecenter='1']")
            modal.wait_for()
            text = modal.inner_text()
            for rule in RULES:
                assert rule["title"] in text, rule["title"]
                assert rule["desc"] in text, rule["desc"]
            for old in ("自定义参数", "平台生效值", "采集归属统计", "保存"):
                assert old not in text, old
            assert errors == []
            browser.close()
    finally:
        server.shutdown()
    print("collection rule center UI: OK")


if __name__ == "__main__":
    main()
