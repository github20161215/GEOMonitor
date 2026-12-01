"""回归：文章 URL 字段最终命名迁移（2026-11-30）。

最终列名：`online_url`（服务器文件完整链接）+ `source_path`（本地原始文件路径）。
依次模拟三种线上状态：
1. 当前生产：online_url + source_url（下午过渡）→ source_url 改回 source_path；
2. 上午过渡库：upload_url + source_path → upload_url 改名 online_url；
3. 老库：publish_url → online_url，同时历史本地路径转入 source_path、http(s) 转 article_links。
重复启动幂等，不会重复建链接。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import datetime
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="article_field_mig_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'mig.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import text  # noqa: E402

from app import migrate  # noqa: E402
from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _columns(conn) -> set[str]:
    return {r[1] for r in conn.execute(text("PRAGMA table_info(articles)"))}


def _insert_article(conn, aid: str, **values) -> None:
    cols = ["id", "brand_id", "title", "content", "published_platforms",
            "created_at", "updated_at", *values.keys()]
    vals = ["a" + aid, "b1", f"文章{aid}", "x", "[]", now_cn(), now_cn(),
            *values.values()]
    placeholders = ", ".join(f":v{i}" for i in range(len(vals)))
    conn.execute(text(
        f"INSERT INTO articles ({', '.join(cols)}) VALUES ({placeholders})"
    ), {f"v{i}": v for i, v in enumerate(vals)})


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        db.add_all([
            m.Brand(id="b1", brand_name="测试品牌", team_id="", status=1,
                    website=["https://www.example.com"], created_at=now_cn()),
            m.Article(id="a1", brand_id="b1", title="本地路径文章", content="x",
                      source_path="D:\\文档\\本地原文.docx", online_url="",
                      created_at=now_cn(), updated_at=now_cn()),
            m.Article(id="a2", brand_id="b1", title="知乎文章", content="x",
                      source_path="",
                      online_url="https://zhuanlan.zhihu.com/p/999999",
                      created_at=now_cn(), updated_at=now_cn()),
            m.Article(id="a3", brand_id="b1", title="官网文章", content="x",
                      source_path="",
                      online_url="https://www.example.com/news/1",
                      created_at=now_cn(), updated_at=now_cn()),
        ])
        db.commit()
    finally:
        db.close()

    # 阶段一：模拟当前生产（online_url + source_url）
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE articles RENAME COLUMN source_path TO source_url"))
    done = migrate.upgrade()
    assert any("source_path" in x for x in done), done

    with engine.connect() as conn:
        cols = _columns(conn)
        assert {"online_url", "source_path"}.issubset(cols), cols
        assert not ({"publish_url", "upload_url", "source_url"} & cols), cols
        a1 = conn.execute(text(
            "SELECT source_path, online_url FROM articles WHERE id='a1'")).first()
        assert a1[0] == "D:\\文档\\本地原文.docx" and a1[1] == "", a1
        a2 = conn.execute(text(
            "SELECT online_url, published_platforms FROM articles WHERE id='a2'")).first()
        assert a2[0] == "" and "知乎" in (a2[1] or ""), a2
        links = [tuple(r) for r in conn.execute(text(
            "SELECT article_id, platform, platform_name, url FROM article_links "
            "ORDER BY article_id"))]
        assert ("a2", "zhihu", "知乎", "https://zhuanlan.zhihu.com/p/999999") in links, links
        assert ("a3", "guanwang", "官网", "https://www.example.com/news/1") in links, links

    # 阶段二：模拟上午过渡库（upload_url + source_path）
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE articles RENAME COLUMN online_url TO upload_url"))
        _insert_article(conn, "4", upload_url="D:\\文档\\上午过渡原文.docx",
                        source_path="")
    migrate.upgrade()
    with engine.connect() as conn:
        cols = _columns(conn)
        assert "online_url" in cols and "upload_url" not in cols, cols
        a4 = conn.execute(text(
            "SELECT source_path, online_url FROM articles WHERE id='a4'")).first()
        assert a4[0] == "D:\\文档\\上午过渡原文.docx" and a4[1] == "", a4

    # 阶段三：模拟老库（publish_url）
    with engine.begin() as conn:
        conn.execute(text(
            "ALTER TABLE articles RENAME COLUMN online_url TO publish_url"))
        _insert_article(conn, "5", publish_url="D:\\文档\\老库原文.docx",
                        source_path="")
    migrate.upgrade()
    with engine.connect() as conn:
        cols = _columns(conn)
        assert "online_url" in cols and "publish_url" not in cols, cols
        a5 = conn.execute(text(
            "SELECT source_path, online_url FROM articles WHERE id='a5'")).first()
        assert a5[0] == "D:\\文档\\老库原文.docx" and a5[1] == "", a5

    # 幂等：再次启动不会重复建链接
    migrate.upgrade()
    with engine.connect() as conn:
        n = conn.execute(text("SELECT COUNT(*) FROM article_links")).scalar()
    assert n == 2, n
    print("article field migration: OK")


if __name__ == "__main__":
    main()
