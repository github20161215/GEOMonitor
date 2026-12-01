"""回归：MCP「提问更新」只允许修改分类（classification_id）。

覆盖：
- 只改 classification_id，提问内容/分组/状态等不受影响；
- classification_id=0 改为未分类；
- 分类必须属于提问所在品牌（422）；
- 提问不存在 404；
- 无 prompts 权限 403；管理员品牌范围不含该品牌 403。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="mcp_query_update_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'qu.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import mcp_api  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _request(path: str) -> Request:
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "PUT",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode(),
        "query_string": b"",
        "root_path": "",
        "headers": [(b"host", b"testserver")],
        "server": ("testserver", 80),
        "client": ("127.0.0.1", 12345),
    })


def _ctx(db, admin: m.AdminUser, token_id: str) -> "mcp_api.McpContext":
    token = m.McpToken(
        id=token_id, admin_id=admin.id, admin_name=admin.username,
        token_hash=f"{token_id:0<64}"[:64], enabled=True,
    )
    db.add(token)
    db.commit()
    db.refresh(token)
    return mcp_api.McpContext(db, token, admin, _request("/api/mcp/queries/p1"))


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        db.add_all([
            m.Brand(id="b1", brand_name="品牌一", team_id="", status=1, created_at=now_cn()),
            m.Brand(id="b2", brand_name="品牌二", team_id="", status=1, created_at=now_cn()),
        ])
        c1 = m.BrandCategory(brand_id="b1", name="分类一",
                             created_at=now_cn(), updated_at=now_cn())
        c2 = m.BrandCategory(brand_id="b2", name="分类二",
                             created_at=now_cn(), updated_at=now_cn())
        g1 = m.PromptGroup(id="g1", brand_id="b1", title_name="分组一", created_at=now_cn())
        p1 = m.Prompt(id="p1", brand_id="b1", group_id="g1", query_str="原始提问",
                      status=1, classification_id=0,
                      created_at=now_cn(), updated_at=now_cn())
        db.add_all([c1, c2, g1, p1])
        qadmin = m.AdminUser(id=1, username="qadmin", password_hash="x", is_super=False,
                             perms=["prompts"], brand_ids=None, enabled=True)
        noperm = m.AdminUser(id=2, username="noperm", password_hash="x", is_super=False,
                             perms=["articles"], brand_ids=None, enabled=True)
        limited = m.AdminUser(id=3, username="limited", password_hash="x", is_super=False,
                              perms=["prompts"], brand_ids=[], enabled=True)
        db.add_all([qadmin, noperm, limited])
        db.commit()

        # 正常修改分类：只动 classification_id，其它字段保持
        mcp_api._CURRENT_MCP_ADMIN.set(qadmin)
        ctx = _ctx(db, qadmin, "tq1")
        out = mcp_api.update_query_category(
            "p1", mcp_api.QueryCategoryUpdateIn(classification_id=c1.id), ctx)
        assert out["classification_id"] == c1.id, out
        assert out["classification_name"] == "分类一", out
        assert out["query_str"] == "原始提问", out
        assert out["status"] == 1, out
        db.expire_all()
        assert db.get(m.Prompt, "p1").classification_id == c1.id

        # 0 = 未分类
        out = mcp_api.update_query_category(
            "p1", mcp_api.QueryCategoryUpdateIn(classification_id=0), ctx)
        assert out["classification_id"] == 0, out
        assert out["classification_name"] == "", out

        # 分类必须属于提问所在品牌
        try:
            mcp_api.update_query_category(
                "p1", mcp_api.QueryCategoryUpdateIn(classification_id=c2.id), ctx)
            raise AssertionError("跨品牌分类应被拒绝")
        except HTTPException as exc:
            assert exc.status_code == 422, exc
        db.expire_all()
        assert db.get(m.Prompt, "p1").classification_id == 0

        # 提问不存在
        try:
            mcp_api.update_query_category(
                "missing", mcp_api.QueryCategoryUpdateIn(classification_id=c1.id), ctx)
            raise AssertionError("不存在的提问应 404")
        except HTTPException as exc:
            assert exc.status_code == 404, exc

        # 无 prompts 权限
        try:
            mcp_api.update_query_category(
                "p1", mcp_api.QueryCategoryUpdateIn(classification_id=c1.id),
                _ctx(db, noperm, "tq2"))
            raise AssertionError("无 prompts 权限应 403")
        except HTTPException as exc:
            assert exc.status_code == 403, exc

        # 管理员品牌范围不含该品牌
        mcp_api._CURRENT_MCP_ADMIN.set(limited)
        try:
            mcp_api.update_query_category(
                "p1", mcp_api.QueryCategoryUpdateIn(classification_id=c1.id),
                _ctx(db, limited, "tq3"))
            raise AssertionError("品牌范围外应 403")
        except HTTPException as exc:
            assert exc.status_code == 403, exc

        # 操作日志记录了工具名
        tools = {r.tool for r in db.query(m.McpOperationLog).all()}
        assert "answerbit_query_update" in tools, tools
        print("mcp query update: OK")
    finally:
        db.close()


if __name__ == "__main__":
    main()
