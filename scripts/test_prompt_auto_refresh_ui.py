"""Browser regression: prompt metrics auto-refresh without resetting selections."""

from __future__ import annotations

import json
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent


def serve() -> tuple[ThreadingHTTPServer, str]:
    handler = partial(SimpleHTTPRequestHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main() -> None:
    server, base = serve()
    prompt_calls = 0

    def fulfill(route, body, status=200):
        route.fulfill(
            status=status,
            content_type="application/json",
            body=json.dumps(body, ensure_ascii=False),
        )

    def handle_api(route):
        nonlocal prompt_calls
        path = route.request.url.split(base, 1)[-1].split("?", 1)[0]
        if path == "/api/admin/auth/me":
            fulfill(route, {
                "id": 1, "username": "admin", "is_super": True,
                "perms": [], "enabled": True,
            })
        elif path == "/api/meta":
            brand = {"id": "brand-test", "brand_name": "测试品牌"}
            fulfill(route, {
                "brands": [brand], "brand": brand,
                "team": {"name": "测试团队"},
                "platforms": [{"code": "deepseek", "name": "DeepSeek"}],
            })
        elif path == "/api/team/overview":
            fulfill(route, {"brands": [{"brand_id": "brand-test", "prompt_count": 1}]})
        elif path == "/api/prompt-groups":
            fulfill(route, {"list": [], "total": 0})
        elif path == "/api/prompts":
            prompt_calls += 1
            exposure = 0.0 if prompt_calls == 1 else 100.0
            fulfill(route, {
                "prompts": [{
                    "id": "p1", "query_str": "测试提问", "group_name": "默认",
                    "platforms": ["deepseek"], "platform_codes": ["deepseek"],
                    "platform_collect_status": {"deepseek": "failed"},
                    "exposure": exposure, "avg_rank": 1.0,
                    "real_sample_count": 0, "last_failed": True, "status": 1,
                }],
                "total": 1, "page": 1, "page_size": 100,
            })
        elif path == "/api/admin/collect-platforms":
            fulfill(route, {"platforms": ["deepseek"]})
        elif path == "/api/admin/collect-assign":
            fulfill(route, {"list": []})
        elif path == "/api/admin/collector/prompt/run/status":
            fulfill(route, {
                "status": "incomplete", "brand_id": "brand-test",
                "pending_prompt_ids": ["p1"],
            })
        else:
            fulfill(route, {"detail": f"unexpected route {path}"}, 404)

    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1400, "height": 900})
            context.add_init_script(
                "localStorage.setItem('ab_admin_token','test-token');"
                "localStorage.setItem('ab_admin_brand','brand-test');"
            )
            page = context.new_page()
            errors = []
            console_errors = []
            page.on("pageerror", lambda e: errors.append(str(e)))
            page.on(
                "console",
                lambda m: console_errors.append(m.text) if m.type == "error" else None,
            )
            page.route("**/api/**", handle_api)
            page.goto(f"{base}/admin/#/prompts", wait_until="networkidle")
            try:
                page.wait_for_selector(".pSel", timeout=15000)
            except Exception:
                raise AssertionError({
                    "body": page.locator("body").inner_text()[:1000],
                    "page_errors": errors,
                    "console_errors": console_errors,
                })
            assert page.get_by_text("0.00%", exact=True).count() >= 1
            assert page.get_by_role("button", name="分配采集").is_visible()
            assert page.locator("thead").get_by_role("button", name="AI采集").count() == 0
            assert page.get_by_role("button", name="释放AI锁").count() == 0
            page.get_by_role("button", name="分配采集").click()
            page.get_by_role("button", name="采集平台配置").click()
            page.wait_for_selector("#asBody")
            assert page.locator("#asBody").get_by_text("DeepSeek", exact=True).is_visible()
            assert page.locator("#asBody").get_by_role("button", name="保存平台").is_visible()
            assert page.get_by_role("button", name="AI采集", exact=True).is_visible()
            page.get_by_role("button", name="关闭").click()
            checkbox = page.locator(".pSel").first
            assert checkbox.is_checked()
            assert not checkbox.is_disabled()
            assert page.get_by_role("button", name="释放AI锁").count() == 0
            checkbox.uncheck()
            page.wait_for_timeout(9000)
            assert page.get_by_text("100.00%", exact=True).count() >= 1
            assert not page.locator(".pSel").first.is_checked()
            browser.close()
    finally:
        server.shutdown()
    print("prompt auto refresh UI: OK")


if __name__ == "__main__":
    main()
