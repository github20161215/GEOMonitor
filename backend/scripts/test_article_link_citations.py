"""回归：文章发布链接的“信源关联”必须按品牌隔离。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="article_link_citations_")
os.environ["DATABASE_URL"] = (
    f"sqlite:///{(Path(_TMP) / 'article_links.db').as_posix()}"
)

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import admin  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    url = "https://example.com/shared-article"
    title = "同一篇文章"
    try:
        db.add_all([
            m.Brand(id="brand-a", brand_name="品牌 A"),
            m.Brand(id="brand-b", brand_name="品牌 B"),
            m.Prompt(id="prompt-a", brand_id="brand-a", query_str="A 的问题"),
            m.Prompt(id="prompt-b", brand_id="brand-b", query_str="B 的问题"),
            m.Article(id="article-a", brand_id="brand-a", title=title),
            m.Article(id="article-b", brand_id="brand-b", title=title),
            m.ArticleLink(
                id="link-a", brand_id="brand-a", article_id="article-a",
                platform="other", platform_name="测试平台", url=url,
            ),
            m.AnswerRecord(
                id="answer-a", brand_id="brand-a", prompt_id="prompt-a",
                platform_code="qwen", query_str="A 的问题",
                answer_text="A 品牌的回答正文", collected_at=now_cn(),
            ),
            m.AnswerRecord(
                id="answer-b", brand_id="brand-b", prompt_id="prompt-b",
                platform_code="deepseek", query_str="B 的问题",
                answer_text="B 品牌的回答正文", collected_at=now_cn(),
            ),
            m.Citation(
                id=1, answer_id="answer-a", domain="example.com",
                url=url, title=title,
            ),
            m.Citation(
                id=2, answer_id="answer-b", domain="example.com",
                url=url, title=title,
            ),
        ])
        db.commit()

        result = admin.article_link_citations("link-a", db=db)
        assert result["total"] == 1, result
        assert result["answers"] == 1, result
        assert result["platforms"] == [
            {"code": "qwen", "label": "qwen", "count": 1}
        ], result["platforms"]
        assert [row["answer_id"] for row in result["list"]] == ["answer-a"], result
        print("article link citations brand isolation: OK")
    finally:
        db.close()


if __name__ == "__main__":
    main()
