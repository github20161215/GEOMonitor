"""Regression: project-level brand categories and permissions."""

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
api_router = importlib.import_module("app.routers.api")


def test_backend() -> None:
    assert ("/brand-categories", "brand") in auth_admin.PERM_MAP
    assert ("/query-categories", "prompts") in auth_admin.PERM_MAP
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        team = m.Team(id="team-test", name="测试项目")
        brand = m.Brand(id="brand-test", team_id=team.id, brand_name="测试品牌")
        brand2 = m.Brand(id="brand-test-2", team_id=team.id, brand_name="第二品牌")
        normal = m.AdminUser(
            id=18, username="普通管理员", password_hash="x", enabled=True, is_super=False,
        )
        super_admin = m.AdminUser(
            id=1, username="admin", password_hash="x", enabled=True, is_super=True,
        )
        db.add_all([team, brand, brand2, normal, super_admin])
        db.commit()

        auth_admin._CURRENT_ADMIN.set(normal)
        created = admin_router.create_brand_category(
            admin_router.BrandCategoryBody(brand_id=brand.id, name="消费品牌"), db,
        )
        assert created["name"] == "消费品牌"
        assert created["brand_id"] == brand.id
        same_name_other_brand = admin_router.create_brand_category(
            admin_router.BrandCategoryBody(brand_id=brand2.id, name="消费品牌"), db,
        )
        assert same_name_other_brand["brand_id"] == brand2.id

        renamed = admin_router.update_brand_category(
            created["id"],
            admin_router.BrandCategoryBody(brand_id=brand.id, name="快消品牌"),
            db,
        )
        assert renamed["name"] == "快消品牌"
        brand.category_id = created["id"]
        group = m.PromptGroup(id="group-test", brand_id=brand.id, title_name="测试分组")
        prompt = m.Prompt(
            id="prompt-test", brand_id=brand.id, group_id=group.id,
            query_str="测试提问", classification_id=created["id"],
        )
        db.add_all([group, prompt])
        db.commit()
        detail = api_router._brand_data(db, brand)
        assert detail["category_name"] == "快消品牌"

        try:
            admin_router.delete_brand_category(created["id"], brand.id, db)
            raise AssertionError("普通管理员不应能删除分类")
        except HTTPException as exc:
            assert exc.status_code == 403

        auth_admin._CURRENT_ADMIN.set(super_admin)
        result = admin_router.delete_brand_category(created["id"], brand.id, db)
        assert result == {"ok": True, "unassigned_brands": 1, "unassigned_prompts": 1}
        db.refresh(brand)
        db.refresh(prompt)
        assert brand.category_id == 0
        assert prompt.classification_id == 0
        admin_router.delete_brand_category(same_name_other_brand["id"], brand2.id, db)


def serve() -> tuple[ThreadingHTTPServer, str]:
    handler = partial(SimpleHTTPRequestHandler, directory=str(ROOT))
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def test_ui() -> None:
    server, base = serve()
    categories = [{"id": 1, "name": "APP", "used_count": 1}]
    requests: list[tuple[str, str]] = []

    def fulfill(route, body, status=200):
        route.fulfill(
            status=status, content_type="application/json",
            body=json.dumps(body, ensure_ascii=False),
        )

    def handle_api(route):
        nonlocal categories
        path = route.request.url.split(base, 1)[-1].split("?", 1)[0]
        method = route.request.method
        requests.append((method, path))
        if path == "/api/admin/auth/me":
            fulfill(route, {
                "id": 1, "username": "admin", "is_super": True,
                "perms": [], "enabled": True,
            })
        elif path == "/api/meta":
            brand = {"id": "brand-test", "brand_name": "测试品牌"}
            fulfill(route, {
                "brands": [brand], "brand": brand,
                "team": {"name": "测试项目"},
                "platforms": [{"code": "deepseek", "name": "DeepSeek"}],
            })
        elif path == "/api/team/overview":
            fulfill(route, {"groups": [], "issue_counts": {}, "brands": []})
        elif path == "/api/brands":
            fulfill(route, {
                "list": [{
                    "id": "brand-test", "brand_name": "测试品牌", "alias": "",
                    "status": 1, "website": [],
                }],
                "total": 1,
            })
        elif path == "/api/brands/brand-test":
            fulfill(route, {
                "id": "brand-test", "brand_name": "测试品牌", "alias": "",
                "website": [], "description": "", "note": "", "icon_url": "",
                "status": 1,
                "competitors": [], "platform_configs": [],
            })
        elif path == "/api/prompt-groups":
            fulfill(route, {
                "list": [{
                    "id": "g1", "title_name": "默认", "title_desc": "",
                    "prompt_count": 0, "exposure": 0, "avg_rank": 0,
                }],
                "total": 1,
            })
        elif path == "/api/prompts":
            fulfill(route, {"prompts": [], "total": 0, "page": 1, "page_size": 100})
        elif path == "/api/admin/collect-platforms":
            fulfill(route, {"platforms": ["deepseek"]})
        elif path == "/api/admin/collect-assign":
            fulfill(route, {"list": []})
        elif path == "/api/admin/collector/prompt/run/status":
            fulfill(route, {"status": "idle", "pending_prompt_ids": []})
        elif path == "/api/admin/prompt-categories" and method == "GET":
            fulfill(route, {"list": categories})
        elif path == "/api/admin/query-categories" and method == "GET":
            fulfill(route, {"list": categories, "total": len(categories)})
        elif path == "/api/admin/query-categories" and method == "POST":
            payload = json.loads(route.request.post_data or "{}")
            row = {"id": 2, "name": payload["name"], "used_count": 0}
            categories.append(row)
            fulfill(route, row)
        elif path == "/api/admin/query-categories/1" and method == "PUT":
            payload = json.loads(route.request.post_data or "{}")
            categories[0]["name"] = payload["name"]
            fulfill(route, categories[0])
        elif path == "/api/admin/query-categories/1" and method == "DELETE":
            categories = [c for c in categories if c["id"] != 1]
            fulfill(route, {"ok": True, "unassigned_brands": 0, "unassigned_prompts": 1})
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
            page.get_by_role("button", name="编辑品牌").click()
            modal = page.locator("#brandModalMask")
            modal.wait_for()
            assert modal.locator("#bmLang").count() == 0
            assert modal.locator("#bmCategory").count() == 0
            assert modal.get_by_text("分类（项目级）").count() == 0
            page.evaluate("closeBrandModal()")

            page.goto(f"{base}/admin/#/prompts", wait_until="networkidle")
            page.get_by_role("button", name="＋ 新增提问").click()
            prompt_modal = page.locator("#promptModalMask")
            prompt_modal.wait_for()
            assert prompt_modal.locator("#pmCategory option").all_text_contents() == ["未分类", "APP"]
            prompt_modal.get_by_role("button", name="管理").click()
            manager = page.locator("[data-query-category-manager='1']")
            manager.wait_for()
            assert manager.get_by_text("提问分类管理").is_visible()
            assert manager.locator("[data-category-name='1']").input_value() == "APP"

            manager.locator("#bcNewName").fill("消费品")
            manager.get_by_role("button", name="＋ 新增分类").click()
            manager.locator("[data-category-name='2']").wait_for()
            assert manager.locator("[data-category-name='2']").input_value() == "消费品"
            assert any(method == "POST" and path == "/api/admin/query-categories" for method, path in requests)

            first_name = manager.locator("[data-category-name='1']")
            first_name.fill("APP 类")
            manager.locator("[data-category-save='1']").click()
            page.get_by_text("分类已更新").wait_for()
            assert any(method == "PUT" and path == "/api/admin/query-categories/1" for method, path in requests)

            manager.locator("[data-category-delete='1']").click()
            page.get_by_role("button", name="确定删除").click()
            page.get_by_text("分类已删除，关联提问已转为未分类").wait_for()
            assert any(method == "DELETE" and path == "/api/admin/query-categories/1" for method, path in requests)
            assert errors == []
            browser.close()
    finally:
        server.shutdown()


def main() -> None:
    test_backend()
    test_ui()
    print("brand categories: OK")


if __name__ == "__main__":
    main()
