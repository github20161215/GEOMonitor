"""回归：后台管理员品牌权限（admin_users.brand_ids）。

覆盖：
- NULL=全部品牌 / []=无品牌 / [id...]=指定品牌
- admin_brand_ids / admin_can_access_brand
- 公开 /api 品牌列表、_brand_or_404 按管理员范围过滤
- guard 对查询参数 brand_id 的 403
- MCP _brand_check 按令牌所属管理员范围过滤
- 管理员创建/更新时的品牌 ID 校验
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="admin_brand_scope_")
os.environ["DATABASE_URL"] = (
    f"sqlite:///{(Path(_TMP) / 'brand_scope.db').as_posix()}"
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import admin as admin_router  # noqa: E402
from app.routers import api as api_router  # noqa: E402
from app.routers import auth_admin  # noqa: E402
from app.routers import mcp_api  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _request(path: str, query: str = "", token: str = "") -> Request:
    headers = [(b"authorization", f"Bearer {token}".encode())] if token else []
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": query.encode(),
        "root_path": "",
        "headers": headers,
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
    })


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        db.add_all([
            m.Brand(id="b1", brand_name="品牌一", team_id="", status=1, created_at=now_cn()),
            m.Brand(id="b2", brand_name="品牌二", team_id="", status=1, created_at=now_cn()),
        ])
        db.add_all([
            m.AdminUser(id=1, username="super", password_hash="x", is_super=True,
                        perms=[], brand_ids=None, enabled=True),
            m.AdminUser(id=2, username="all", password_hash="x", is_super=False,
                        perms=list(auth_admin.PERM_ALL), brand_ids=None, enabled=True),
            m.AdminUser(id=3, username="none", password_hash="x", is_super=False,
                        perms=list(auth_admin.PERM_ALL), brand_ids=[], enabled=True),
            m.AdminUser(id=4, username="one", password_hash="x", is_super=False,
                        perms=list(auth_admin.PERM_ALL), brand_ids=["b1"], enabled=True),
        ])
        db.commit()

        super_admin = db.get(m.AdminUser, 1)
        all_admin = db.get(m.AdminUser, 2)
        none_admin = db.get(m.AdminUser, 3)
        one_admin = db.get(m.AdminUser, 4)

        # 1) helper 语义
        assert auth_admin.admin_brand_ids(super_admin) is None
        assert auth_admin.admin_brand_ids(all_admin) is None
        assert auth_admin.admin_brand_ids(none_admin) == set()
        assert auth_admin.admin_brand_ids(one_admin) == {"b1"}
        assert auth_admin.admin_can_access_brand(one_admin, "b1") is True
        assert auth_admin.admin_can_access_brand(one_admin, "b2") is False
        assert auth_admin.admin_can_access_brand(none_admin, "b1") is False
        assert auth_admin.admin_can_access_brand(all_admin, "b2") is True

        # 2) 品牌列表过滤
        auth_admin._CURRENT_ADMIN.set(one_admin)
        assert [b.id for b in api_router._scoped_brands(db)] == ["b1"]
        auth_admin._CURRENT_ADMIN.set(none_admin)
        assert api_router._scoped_brands(db) == []
        auth_admin._CURRENT_ADMIN.set(all_admin)
        assert [b.id for b in api_router._scoped_brands(db)] == ["b1", "b2"]

        # 3) _brand_or_404 / _assert_brand_access
        auth_admin._CURRENT_ADMIN.set(one_admin)
        assert api_router._brand_or_404(db, "b1").id == "b1"
        try:
            api_router._brand_or_404(db, "b2")
            raise AssertionError("b2 should be forbidden")
        except HTTPException as exc:
            assert exc.status_code == 403, exc
        try:
            admin_router._brand_or_404(db, "b2")
            raise AssertionError("admin b2 should be forbidden")
        except HTTPException as exc:
            assert exc.status_code == 403, exc

        # 3.5) 新增品牌仅超管：普通管理员即使有 brand 权限也被拒
        auth_admin._CURRENT_ADMIN.set(all_admin)
        try:
            admin_router.create_brand(
                admin_router.BrandCreate(brand_name="越权品牌"), db)
            raise AssertionError("non-super should not create brand")
        except HTTPException as exc:
            assert exc.status_code == 403, exc
            assert "只有超级管理员才能新增品牌" in exc.detail, exc.detail
        auth_admin._CURRENT_ADMIN.set(super_admin)
        nb = admin_router.create_brand(
            admin_router.BrandCreate(brand_name="超管新品牌"), db)
        assert nb["brand_name"] == "超管新品牌", nb

        # 4) 后台 guard：查询参数 brand_id 越权 → 403
        auth_admin.TOKENS["t-one"] = {"id": 4, "exp": now_cn().replace(year=2099)}
        try:
            asyncio.run(auth_admin.guard(
                _request("/api/admin/articles", "brand_id=b2", "t-one"), db))
            raise AssertionError("guard should reject b2")
        except HTTPException as exc:
            assert exc.status_code == 403, exc
        asyncio.run(auth_admin.guard(
            _request("/api/admin/articles", "brand_id=b1", "t-one"), db))

        # 5) 公开 /api 品牌守卫：查询参数 + /api/brands/{id}
        try:
            asyncio.run(auth_admin.admin_brand_guard(
                _request("/api/articles", "brand_id=b2", "t-one"), admin=one_admin))
            raise AssertionError("admin_brand_guard should reject b2")
        except HTTPException as exc:
            assert exc.status_code == 403, exc
        try:
            asyncio.run(auth_admin.admin_brand_guard(
                _request("/api/brands/b2", "", "t-one"), admin=one_admin))
            raise AssertionError("admin_brand_guard should reject path b2")
        except HTTPException as exc:
            assert exc.status_code == 403, exc
        asyncio.run(auth_admin.admin_brand_guard(
            _request("/api/articles", "brand_id=b1", "t-one"), admin=one_admin))

        # 6) MCP _brand_check 按令牌所属管理员过滤
        mcp_api._CURRENT_MCP_ADMIN.set(one_admin)
        assert mcp_api._brand_check(db, "b1").id == "b1"
        try:
            mcp_api._brand_check(db, "b2")
            raise AssertionError("mcp b2 should be forbidden")
        except HTTPException as exc:
            assert exc.status_code == 403, exc

        # 7) 管理员创建/更新的品牌 ID 校验
        created = auth_admin.create_manager(
            auth_admin.ManagerCreate(
                username="limited", password="pw", perms=["articles"],
                brand_ids=["b1", "b1"],
            ), db)
        limited = db.get(m.AdminUser, created["id"])
        assert limited.brand_ids == ["b1"], limited.brand_ids
        auth_admin.update_manager(
            limited.id, auth_admin.ManagerUpdate(brand_ids=["b2"]), db)
        db.expire_all()
        assert db.get(m.AdminUser, limited.id).brand_ids == ["b2"]
        auth_admin.update_manager(
            limited.id, auth_admin.ManagerUpdate(brand_ids=None), db)
        db.expire_all()
        assert db.get(m.AdminUser, limited.id).brand_ids is None
        try:
            auth_admin.create_manager(
                auth_admin.ManagerCreate(
                    username="bad", password="pw", brand_ids=["missing"]), db)
            raise AssertionError("missing brand should be rejected")
        except HTTPException as exc:
            assert exc.status_code == 422, exc

        print("admin brand scope: OK")
    finally:
        db.close()


if __name__ == "__main__":
    main()
