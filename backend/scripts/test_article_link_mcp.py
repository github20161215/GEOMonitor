"""回归：MCP「关联文章链接」增删改查 + 文章上传文件字段。

覆盖 2026-11-30 需求：
- MCP 令牌（有内容管理权限）可对文章登记/修改/删除发布链接；
- 发布链接只存 article_links，不再写文章表（文章只有 source_path / online_url）；
- 平台名变更同步文章 published_platforms；删光后「已追踪」回退「发布中」；
- 无「内容管理」权限的令牌 403；
- 本地导入与「上传服务器」都保存文件到服务器并写 articles.online_url；
- 替换上传时清理上一份服务器副本。
"""
from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="article_link_mcp_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'links.db').as_posix()}"
os.environ["GEO_DATA_DIR"] = str(Path(_TMP) / "data")

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import HTTPException  # noqa: E402
from starlette.requests import Request  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import admin as admin_router  # noqa: E402
from app.routers import mcp_api  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _request(path: str) -> Request:
    return Request({
        "type": "http",
        "http_version": "1.1",
        "method": "GET",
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
    return mcp_api.McpContext(db, token, admin, _request("/api/mcp/articles"))


class _Upload:
    def __init__(self, filename: str, data: bytes):
        self.filename = filename
        self._data = data

    async def read(self, size: int = -1) -> bytes:
        if size is None or size < 0:
            data, self._data = self._data, b""
            return data
        chunk, self._data = self._data[:size], self._data[size:]
        return chunk


def _data_path(url: str) -> Path:
    marker = "/api/uploads/"
    rel = url[url.index(marker) + len(marker):] if marker in url else url
    return Path(os.environ["GEO_DATA_DIR"]) / "uploads" / rel


def _upload_request() -> Request:
    return _request("/api/admin/articles/import-files")


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        db.add_all([
            m.Brand(id="b1", brand_name="测试品牌", team_id="", status=1,
                    website=[], created_at=now_cn()),
            m.AdminUser(id=1, username="super", password_hash="x", is_super=True,
                        perms=[], enabled=True),
            m.AdminUser(id=2, username="weak", password_hash="x", is_super=False,
                        perms=[], enabled=True),
            m.Article(id="a1", brand_id="b1", title="测试文章", content="正文",
                      created_at=now_cn(), updated_at=now_cn()),
            m.Prompt(id="p1", brand_id="b1", query_str="测试提问",
                     created_at=now_cn()),
        ])
        db.commit()
        admin = db.get(m.AdminUser, 1)
        weak = db.get(m.AdminUser, 2)
        ctx = _ctx(db, admin, "t1")

        # 1) 添加：按域名识别知乎；发布链接只进关联链接，不写文章表
        out = mcp_api.mcp_article_link_add(
            "a1", mcp_api.ArticleLinkIn(url="https://zhuanlan.zhihu.com/p/123"), ctx)
        assert out["link"]["platform"] == "zhihu", out
        assert out["link"]["platform_name"] == "知乎", out
        a = db.get(m.Article, "a1")
        db.refresh(a)
        assert a.online_url == "", a.online_url
        assert a.source_path == "", a.source_path
        assert a.published_platforms == ["知乎"], a.published_platforms
        link_id = out["link"]["id"]

        # 2) 列表
        listed = mcp_api.mcp_article_link_list("a1", ctx)
        assert listed["total"] == 1 and listed["list"][0]["id"] == link_id, listed

        # 3) 改 URL：旧检测结果清空；文章字段不变
        link = db.get(m.ArticleLink, link_id)
        link.status, link.check_count, link.brand_mention = "ok", 2, 1
        db.commit()
        changed = mcp_api.mcp_article_link_update(
            link_id, mcp_api.ArticleLinkPatch(
                url="https://zhuanlan.zhihu.com/p/456"), ctx)
        assert changed["link"]["status"] == "pending", changed
        assert changed["link"]["check_count"] == 0, changed
        assert changed["link"]["brand_mention"] is False, changed
        db.refresh(a)
        assert a.online_url == "" and a.source_path == "", (a.online_url, a.source_path)

        # 4) 改平台名：文章平台列表跟随替换
        mcp_api.mcp_article_link_update(
            link_id, mcp_api.ArticleLinkPatch(platform_name="知乎专栏"), ctx)
        db.refresh(a)
        assert a.published_platforms == ["知乎专栏"], a.published_platforms

        # 5) 删除最后一条：已追踪回退发布中；文章上传字段不受影响
        a.article_state = "tracked"
        db.commit()
        mcp_api.mcp_article_link_delete(link_id, ctx)
        db.refresh(a)
        assert a.published_platforms == [], a.published_platforms
        assert a.article_state == "publishing", a.article_state
        assert a.online_url == "", a.online_url

        # 6) 无「内容管理」权限 403
        ctx_weak = _ctx(db, weak, "t2")
        try:
            mcp_api.mcp_article_link_list("a1", ctx_weak)
        except HTTPException as exc:
            assert exc.status_code == 403, exc
        else:
            raise AssertionError("无内容管理权限的令牌不应能访问关联文章链接")

        # 7) 保存文件助手（供导入/上传复用）
        url = admin_router._save_article_file(a, "原始文档.docx", b"hello")
        assert url.startswith("/api/uploads/article_sources/b1/"), url
        assert url.endswith(".docx"), url
        saved = _data_path(url)
        assert saved.is_file() and saved.read_bytes() == b"hello", saved
        assert admin_router._save_article_file(a, "x.exe", b"zz") == ""
        assert admin_router._save_article_file(a, "big.txt", b"x" * (21 * 1024 * 1024)) == ""

        # 8) 导入本地文件：原始文档落盘并写入 online_url（source_path 不自动填）
        imported = asyncio.run(admin_router.import_article_files(
            request=_upload_request(), brand_id="b1", query_id="p1",
            files=[_Upload("本地原文.md", "# 标题\n\n正文内容".encode("utf-8"))], db=db))
        assert len(imported["created"]) == 1 and not imported["failed"], imported
        new_article = db.get(m.Article, imported["created"][0]["id"])
        assert new_article.source_path == "", new_article.source_path
        assert new_article.online_url.startswith(
            "http://testserver/api/uploads/article_sources/b1/"), new_article.online_url
        assert _data_path(new_article.online_url).is_file(), new_article.online_url

        # 9) 「上传服务器」：必须先有本地原始文件路径；先删旧副本再写新文件
        a.source_path = "D:\\文档\\本地原文.docx"
        db.commit()
        first = asyncio.run(admin_router.upload_article_file(
            "a1", _upload_request(), _Upload("本地原文.docx", b"first"), db))
        assert first["url"].startswith("http://testserver/api/uploads/article_sources/"), first
        db.refresh(a)
        assert a.online_url == first["url"], a.online_url
        first_file = _data_path(first["url"])
        assert first_file.is_file()
        second = asyncio.run(admin_router.upload_article_file(
            "a1", _upload_request(), _Upload("本地原文.docx", b"second"), db))
        assert second["url"] != first["url"], second
        assert not first_file.exists(), "旧服务器副本应被清理"
        db.refresh(a)
        assert a.online_url == second["url"], a.online_url
        assert _data_path(second["url"]).read_bytes() == b"second"

        # 9.1) 启用新文件失败（os.replace 出错）：旧副本已先删除，online_url 清空并报错
        original_replace = os.replace

        def _fail_replace(src, dst):
            raise OSError("disk full")

        os.replace = _fail_replace
        try:
            try:
                asyncio.run(admin_router.upload_article_file(
                    "a1", _upload_request(), _Upload("本地原文.docx", b"third"), db))
            except HTTPException as exc:
                assert exc.status_code == 500 and "保存文件" in str(exc.detail), exc
            else:
                raise AssertionError("保存文件失败时应返回错误")
        finally:
            os.replace = original_replace
        db.refresh(a)
        assert a.online_url == "", a.online_url
        assert not _data_path(second["url"]).exists(), "失败前应已删除旧副本"

        # 9.2) 本地原始文件为空：拒绝上传并提示先填充
        a3 = m.Article(id="a3", brand_id="b1", title="无本地路径文章", content="x",
                       source_path="", created_at=now_cn(), updated_at=now_cn())
        db.add(a3)
        db.commit()
        try:
            asyncio.run(admin_router.upload_article_file(
                "a3", _upload_request(), _Upload("x.docx", b"x"), db))
        except HTTPException as exc:
            assert exc.status_code == 400 and "本地原始文件为空" in str(exc.detail), exc
        else:
            raise AssertionError("本地原始文件为空时不应允许上传")

        # 9.3) MP4：分块上传成功，online_url 以 .mp4 结尾
        a.source_path = "D:\\文档\\本地视频.mp4"
        db.commit()
        mp4 = asyncio.run(admin_router.upload_article_file(
            "a1", _upload_request(),
            _Upload("本地视频.mp4", b"\x00\x00\x00\x18ftypmp42" + b"x" * 100), db))
        assert mp4["url"].endswith(".mp4"), mp4
        assert _data_path(mp4["url"]).read_bytes().startswith(
            b"\x00\x00\x00\x18ftypmp42")

        # 9.4) 超过视频上限：拒绝，旧副本保留
        original_video_limit = admin_router._ARTICLE_VIDEO_MAX_BYTES
        admin_router._ARTICLE_VIDEO_MAX_BYTES = 10
        try:
            try:
                asyncio.run(admin_router.upload_article_file(
                    "a1", _upload_request(), _Upload("大视频.mp4", b"x" * 11), db))
            except HTTPException as exc:
                assert exc.status_code == 400 and "上限" in str(exc.detail), exc
            else:
                raise AssertionError("超过视频上限应拒绝")
        finally:
            admin_router._ARTICLE_VIDEO_MAX_BYTES = original_video_limit
        db.refresh(a)
        assert a.online_url == mp4["url"], a.online_url
        assert _data_path(mp4["url"]).is_file()

        # 10) 后台链接接口同样不再写文章发布链接；平台名仍同步
        a2 = m.Article(id="a2", brand_id="b1", title="后台链接文章",
                       content="x", created_at=now_cn(), updated_at=now_cn())
        db.add(a2)
        db.commit()
        added = admin_router.article_link_add(
            "a2", admin_router.ArticleLinkCreate(
                url="https://www.toutiao.com/article/7711646485712798248/"), db)
        assert added["link"]["platform_name"] == "今日头条", added
        db.refresh(a2)
        assert a2.online_url == "" and a2.source_path == "", (a2.online_url, a2.source_path)
        assert a2.published_platforms == ["今日头条"], a2.published_platforms
        admin_router.article_link_update(
            added["link"]["id"], admin_router.ArticleLinkUpdate(platform_name="头条号"), db)
        db.refresh(a2)
        assert a2.published_platforms == ["头条号"], a2.published_platforms
        admin_router.article_link_delete(added["link"]["id"], db)
        db.refresh(a2)
        assert a2.published_platforms == [], a2.published_platforms

        # 11) 详情保存 source_path；无关联链接不能标记「已追踪」
        admin_router.update_article_meta(
            "a2", admin_router.ArticleStateUpdate(source_path="D:\\文档\\本地原文.docx"), db)
        db.refresh(a2)
        assert a2.source_path == "D:\\文档\\本地原文.docx", a2.source_path
        try:
            admin_router.update_article_meta(
                "a2", admin_router.ArticleStateUpdate(article_state="tracked"), db)
        except HTTPException as exc:
            assert exc.status_code == 400 and "关联链接" in str(exc.detail), exc
            db.rollback()
        else:
            raise AssertionError("没有关联链接不应允许标记已追踪")
        # 有链接时可以标记「已追踪」
        relink = admin_router.article_link_add(
            "a2", admin_router.ArticleLinkCreate(
                url="https://zhuanlan.zhihu.com/p/888888"), db)
        admin_router.update_article_meta(
            "a2", admin_router.ArticleStateUpdate(article_state="tracked"), db)
        db.refresh(a2)
        assert a2.article_state == "tracked", a2.article_state
        admin_router.article_link_delete(relink["link"]["id"], db)
        db.refresh(a2)
        assert a2.article_state == "publishing", a2.article_state

        # 12) 导入已发布：URL 直接进关联链接，不写文章表
        imported_pub = admin_router.import_article_published(
            admin_router.ArticleImportPublished(
                brand_id="b1", title="导入已发布文章",
                publish_url="https://zhuanlan.zhihu.com/p/777777",
                query_id="p1"), db)
        pub_link = db.query(m.ArticleLink).filter(
            m.ArticleLink.article_id == imported_pub["id"]).one()
        assert pub_link.url == "https://zhuanlan.zhihu.com/p/777777", pub_link.url
        assert pub_link.platform_name == "知乎", pub_link.platform_name
        assert imported_pub["online_url"] == "" and imported_pub["source_path"] == "", imported_pub
        assert imported_pub["published_platforms"] == ["知乎"], imported_pub["published_platforms"]
    finally:
        db.close()
    print("article link MCP + upload file: OK")


if __name__ == "__main__":
    main()
