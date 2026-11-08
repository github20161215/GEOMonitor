"""Browser regression: distribution and AI collection rules are shown separately."""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent

RULES = [
    {"scope": "分配采集", "title": "问答", "desc": "采集用户提问与 AI 回答正文。"},
    {"scope": "分配采集", "title": "分享链接", "desc": "采集公开分享链接。"},
    {"scope": "分配采集", "title": "信源", "desc": "采集回答引用的来源链接。"},
    {"scope": "AI采集 / 单条AI抓取", "title": "问答", "desc": "采集接口返回的问答正文。"},
    {"scope": "AI采集 / 单条AI抓取", "title": "分享链接", "desc": "接口有公开分享链接时一并采集。"},
    {"scope": "AI采集 / 单条AI抓取", "title": "信源", "desc": "接口有引用信源时一并采集。"},
    {"scope": "MCP分享链接采集", "title": "answer_id 模式", "desc": "没有分享链接立即终止，可附 prompt_id。"},
    {"scope": "MCP分享链接采集", "title": "分享链接模式", "desc": "传 prompt_id 和分享链接新建记录。"},
    {"scope": "MCP分享链接采集", "title": "问答与信源", "desc": "从分享页提取问答和可识别信源。"},
    {"scope": "MCP分享链接采集", "title": "分享页整页截图", "desc": "额外保存分享页整页截图；对话长图手动生成。"},
    {"scope": "MCP分享链接采集", "title": "对话长图", "desc": "不自动生成，由用户手动一键生成。"},
    {"scope": "共同字段", "title": "标题与平台", "desc": "记录提问标题和所属平台。"},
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
            assert "分配采集" in text
            assert "AI采集 / 单条AI抓取" in text
            assert "MCP分享链接采集" in text
            assert "分享页整页截图" in text
            assert "对话长图" in text
            assert "共同字段" in text
            for rule in RULES:
                assert rule["title"] in text, rule["title"]
                assert rule["desc"] in text, rule["desc"]
            for old in ("自定义参数", "平台生效值", "采集归属统计", "保存修改"):
                assert old not in text, old
            assert errors == []
            browser.close()
    finally:
        server.shutdown()
    print("collection rule center UI: OK")


if __name__ == "__main__":
    main()
