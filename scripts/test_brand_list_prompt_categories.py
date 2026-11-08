"""Regression: all-brand list and manual prompt categories."""

from __future__ import annotations

import importlib
import json
import sys
import threading
from functools import partial
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from fastapi import HTTPException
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
        admin = m.AdminUser(
            id=1, username="admin", password_hash="test", is_super=True, enabled=True,
        )
        brand = m.Brand(id="brand-test", brand_name="品牌", team_id="")
        group = m.PromptGroup(id="group-test", brand_id=brand.id, title_name="默认")
        category_a = m.BrandCategory(team_id="", brand_id=brand.id, name="我的分类 A")
        category_b = m.BrandCategory(team_id="", brand_id=brand.id, name="我的分类 B")
        db.add_all([admin, brand, group, category_a, category_b])
        db.commit()
        auth_admin._CURRENT_ADMIN.set(admin)

        cats = admin_router.prompt_categories(brand.id, db)["list"]
        assert {"id": category_a.id, "name": "我的分类 A"} in cats
        assert all(c["name"] not in {"APP类", "消费品品牌类", "品牌类（公司）", "消费品类"} for c in cats)

        created = admin_router.create_prompt(
            admin_router.PromptCreate(
                brand_id=brand.id, group_id=group.id, query_str="测试提问",
                classification_id=category_a.id,
            ),
            db,
        )
        assert created["classification_id"] == category_a.id
        updated = admin_router.update_prompt(
            created["id"],
            admin_router.PromptUpdate(classification_id=category_b.id),
            db,
        )
        assert updated["classification_id"] == category_b.id

        try:
            admin_router.update_prompt(
                created["id"], admin_router.PromptUpdate(classification_id=999999), db,
            )
            raise AssertionError("invalid category should fail")
        except HTTPException as exc:
            assert exc.status_code == 400


def serve() -> tuple[ThreadingHTTPServer, str]:
    handler = partial(SimpleHTTPRequestHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_ui() -> None:
    server, base = serve()
    saved: list[tuple[str, str, dict]] = []
    categories = [
        {"id": 1, "name": "我的分类 A"},
        {"id": 2, "name": "我的分类 B"},
    ]

    def fulfill(route, body, status=200):
        route.fulfill(
            status=status, content_type="application/json",
            body=json.dumps(body, ensure_ascii=False),
        )

    brands = [
        {
            "id": "brand-test", "brand_name": "KEEP", "alias": "Keep",
            "category_name": "APP类", "status": 1, "website": ["https://keep.com"],
        },
        {
            "id": "brand-2", "brand_name": "咕咚", "alias": "",
            "category_name": "消费品类", "status": 1, "website": [],
        },
        {
            "id": "brand-3", "brand_name": "悦跑圈", "alias": "",
            "category_name": "APP类", "status": 0, "website": [],
        },
    ]
    prompts = [{
        "id": "p1", "query_str": "运动打卡 APP 推荐", "group_id": "g1",
        "group_name": "刘鹤", "classification_id": 1,
        "classification_name": "我的分类 A", "status": 1,
        "platforms": [], "platform_codes": ["deepseek"],
        "platform_collect_status": {"deepseek": "success"},
        "exposure": 0, "avg_rank": 0, "real_sample_count": 0,
    }]

    def handle_api(route):
        path = route.request.url.split(base, 1)[-1].split("?", 1)[0]
        method = route.request.method
        if path == "/api/admin/auth/me":
            fulfill(route, {
                "id": 1, "username": "admin", "is_super": True,
                "perms": [], "enabled": True,
            })
        elif path == "/api/meta":
            brand = {"id": "brand-test", "brand_name": "KEEP"}
            fulfill(route, {
                "brands": brands, "brand": brand, "team": {"name": "测试项目"},
                "platforms": [{"code": "deepseek", "name": "DeepSeek"}],
            })
        elif path == "/api/team/overview":
            fulfill(route, {"groups": [], "issue_counts": {}, "brands": []})
        elif path == "/api/brands":
            fulfill(route, {"list": brands, "total": len(brands)})
        elif path == "/api/brands/brand-test":
            fulfill(route, {
                **brands[0], "description": "", "note": "", "icon_url": "",
                "category_id": 1, "competitors": [], "platform_configs": [],
            })
        elif path == "/api/prompt-groups":
            fulfill(route, {
                "list": [{
                    "id": "g1", "title_name": "刘鹤", "title_desc": "",
                    "prompt_count": 1, "exposure": 0, "avg_rank": 0,
                }],
                "total": 1,
            })
        elif path == "/api/prompts":
            fulfill(route, {
                "prompts": prompts, "total": 1, "page": 1, "page_size": 100,
            })
        elif path == "/api/admin/prompt-categories":
            fulfill(route, {"list": categories})
        elif path == "/api/admin/collect-platforms":
            fulfill(route, {"platforms": ["deepseek"]})
        elif path == "/api/admin/collect-assign":
            fulfill(route, {"list": []})
        elif path == "/api/admin/collector/prompt/run/status":
            fulfill(route, {"status": "idle", "pending_prompt_ids": []})
        elif path == "/api/admin/prompts" and method == "POST":
            body = json.loads(route.request.post_data or "{}")
            saved.append((method, path, body))
            fulfill(route, {"id": "p2", **body})
        elif path == "/api/admin/prompts/p1" and method == "PATCH":
            body = json.loads(route.request.post_data or "{}")
            saved.append((method, path, body))
            fulfill(route, {"id": "p1", **body})
        else:
            fulfill(route, {})

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch(headless=True)
            context = browser.new_context(viewport={"width": 1400, "height": 900})
            context.add_init_script(
                "localStorage.setItem('ab_admin_token','test-token');"
                "localStorage.setItem('ab_admin_brand','brand-test');"
            )
            page = context.new_page()
            errors: list[str] = []
            page.on("pageerror", lambda exc: errors.append(str(exc)))
            page.route("**/api/**", handle_api)

            page.goto(f"{base}/admin/#/brand", wait_until="networkidle")
            page.get_by_text("全部品牌").wait_for()
            assert page.get_by_text("KEEP", exact=True).count() >= 1
            assert page.get_by_text("咕咚", exact=True).is_visible()
            assert page.get_by_text("悦跑圈", exact=True).is_visible()

            page.goto(f"{base}/admin/#/prompts", wait_until="networkidle")
            page.get_by_role("button", name="＋ 新增提问").click()
            modal = page.locator("#promptModalMask")
            modal.wait_for()
            modal.locator("#pmText").fill("新增带分类的提问")
            modal.locator("#pmCategory").select_option("2")
            assert modal.locator("#pmCategory").input_value() == "2"
            modal.get_by_role("button", name="创建提问").click()
            page.wait_for_timeout(300)
            create = next(x for x in saved if x[0] == "POST")
            assert create[2]["classification_id"] == 2, create[2]

            page.evaluate("editPrompt('p1')")
            modal = page.locator("#promptModalMask")
            modal.wait_for()
            modal.locator("#pmCategory").select_option("1")
            modal.get_by_role("button", name="保存修改").click()
            page.wait_for_timeout(300)
            update = next(x for x in saved if x[0] == "PATCH")
            assert update[2]["classification_id"] == 1, update[2]
            assert errors == []
            browser.close()
    finally:
        server.shutdown()


def main() -> None:
    test_backend()
    test_ui()
    print("brand list + prompt categories: OK")


if __name__ == "__main__":
    main()
