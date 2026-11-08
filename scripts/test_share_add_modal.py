"""Regression: share-link dialog auto-detects platform and links a real prompt."""

from __future__ import annotations

import importlib
import json
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.routers import auth_admin  # noqa: E402

admin_router = importlib.import_module("app.routers.admin")


def test_backend() -> None:
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        admin = m.AdminUser(id=1, username="admin", password_hash="x", is_super=True, enabled=True)
        brand = m.Brand(id="brand-test", brand_name="测试品牌")
        prompt = m.Prompt(id="prompt-1", brand_id=brand.id, query_str="测试提问")
        prompt2 = m.Prompt(id="prompt-2", brand_id=brand.id, query_str="修正后的提问")
        db.add_all([admin, brand, prompt, prompt2])
        db.commit()
        auth_admin._CURRENT_ADMIN.set(admin)
        original = admin_router._fetch_share_thumb
        admin_router._fetch_share_thumb = lambda _url: ""
        try:
            created = admin_router.create_share_record(
                admin_router.ShareRecordCreate(
                    brand_id=brand.id,
                    share_url="https://www.doubao.com/thread/test",
                    prompt_id=prompt.id,
                ),
                db,
            )
        finally:
            admin_router._fetch_share_thumb = original
        rec = created["record"]
        assert rec["platform_code"] == "doubao"
        assert rec["prompt_id"] == prompt.id
        assert rec["query_str"] == prompt.query_str
        changed = admin_router.update_record_prompt(
            rec["id"], admin_router.RecordPromptUpdate(prompt_id=prompt2.id), db,
        )
        assert changed["prompt_id"] == prompt2.id
        assert changed["query_str"] == prompt2.query_str


def test_ui() -> None:
    server = ThreadingHTTPServer(
        ("127.0.0.1", 0), partial(SimpleHTTPRequestHandler, directory=str(ROOT))
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    posted = {}
    changed = {}

    def fulfill(route, body, status=200):
        route.fulfill(status=status, content_type="application/json",
                      body=json.dumps(body, ensure_ascii=False))

    def handle(route):
        path = route.request.url.split(base, 1)[-1].split("?", 1)[0]
        if path == "/api/admin/auth/me":
            fulfill(route, {"id": 1, "username": "admin", "is_super": True, "perms": [], "enabled": True})
        elif path == "/api/meta":
            brand = {"id": "brand-test", "brand_name": "测试品牌"}
            fulfill(route, {"brand": brand, "brands": [brand], "team": {"name": "测试"},
                            "platforms": [{"code": "deepseek", "name": "DeepSeek"}]})
        elif path == "/api/team/overview":
            fulfill(route, {"groups": [], "issue_counts": {}, "brands": []})
        elif path == "/api/records":
            fulfill(route, {"list": [{
                "id": "r1", "prompt_id": None, "query_str": "", "platform_code": "doubao",
                "share_url": "https://www.doubao.com/thread/test",
                "citations": [{"domain": "a.example"}, {"domain": "b.example"}],
                "answer_text": "测试回答",
                "positive_rate": 100,
                "accuracy_rate": 66.6,
                "mentioned": True,
                "rank": 3,
                "ai_judgement": {
                    "mention_rate": 1,
                    "positive_rate": 100,
                    "accuracy_rate": 66.6,
                    "positive_reason": "回答推荐本品牌",
                    "negative_quotes": ["客服响应较慢"],
                    "accuracy_reason": "核心信息正确",
                    "inaccurate_items": [{
                        "quote": "错误的市场数据",
                        "reason": "与知识库不一致",
                    }],
                },
                "collected_at": "2026-11-08T16:00:00",
            }], "total": 1})
        elif path == "/api/prompts":
            fulfill(route, {"prompts": [{"id": "prompt-1", "query_str": "测试提问",
                                           "classification_name": "APP"}], "total": 1})
        elif path == "/api/admin/records/share" and route.request.method == "POST":
            posted.update(json.loads(route.request.post_data or "{}"))
            fulfill(route, {"ok": True, "record": {"id": "r1", "share_thumb": ""}})
        elif path == "/api/admin/records/r1/prompt" and route.request.method == "PATCH":
            changed.update(json.loads(route.request.post_data or "{}"))
            fulfill(route, {"ok": True, "id": "r1", "prompt_id": "prompt-1", "query_str": "测试提问"})
        else:
            fulfill(route, {})

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            ctx = browser.new_context(viewport={"width": 1450, "height": 900})
            ctx.add_init_script("localStorage.setItem('ab_admin_token','t');"
                                "localStorage.setItem('ab_admin_brand','brand-test');")
            page = ctx.new_page()
            page.route("**/api/**", handle)
            page.goto(base + "/admin/#/records", wait_until="networkidle")
            assert page.get_by_role("button", name="AI 详情（2）（4字）").count() == 1
            assert page.locator("th", has_text="引用").count() == 0
            assert page.locator("th", has_text="提及").count() == 1
            assert page.locator("th", has_text="排名").count() == 1
            assert page.get_by_text("TOP 3").first.is_visible()
            page.get_by_role("button", name="预览").click()
            assert page.get_by_text("AI判定依据").is_visible()
            assert page.get_by_text("提及：1").is_visible()
            assert page.get_by_text("品牌排名：TOP 3").is_visible()
            assert page.get_by_text("回答推荐本品牌").is_visible()
            assert page.get_by_text("客服响应较慢").is_visible()
            assert page.get_by_text("错误的市场数据").is_visible()
            assert page.get_by_text("与知识库不一致").is_visible()
            page.locator("#prClose").click()
            page.get_by_role("button", name="分享链接添加").click()
            page.locator("#sa_url").fill("https://www.doubao.com/thread/test")
            assert page.locator("#sa_platform").input_value() == "doubao"
            page.locator("#sa_prompt").select_option("prompt-1")
            page.locator("#sa_ok").click()
            page.wait_for_timeout(200)
            assert posted["platform_code"] == "doubao"
            assert posted["prompt_id"] == "prompt-1"
            page.get_by_role("button", name="关联提问").first.click()
            page.locator("[data-rp-select]").select_option("prompt-1")
            page.get_by_role("button", name="保存关联").click()
            page.wait_for_timeout(200)
            assert changed["prompt_id"] == "prompt-1"
            browser.close()
    finally:
        server.shutdown()


def main() -> None:
    test_backend()
    test_ui()
    print("share add modal: OK")


if __name__ == "__main__":
    main()
