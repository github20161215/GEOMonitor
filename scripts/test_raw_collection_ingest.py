"""Regression: collection ingestion stores only the five allowed fields.

All collection paths call ``write_answer``: answer text, share link, citations,
title and platform must be stored; brand mentions / rank / sentiment must not be
created and there is no analyze=True escape hatch anymore.
"""

from __future__ import annotations

import sys
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.collector import Citation, RawAnswer, write_answer  # noqa: E402
from app.database import Base  # noqa: E402


def make_db():
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    return sessionmaker(bind=engine)()


def seed(db):
    brand = m.Brand(id="brand-1", brand_name="测试品牌", team_id="team-1")
    prompt = m.Prompt(id="prompt-1", brand_id="brand-1", group_id="group-1",
                      query_str="测试提问")
    db.add_all([brand, prompt])
    db.commit()
    return brand, prompt


def raw_answer():
    return RawAnswer(
        answer_text="这是一段完整的回答正文。",
        citations=[Citation(domain="example.com", url="https://example.com/a", title="来源")],
        share_url="https://platform.example/share/1",
    )


def main() -> None:
    db = make_db()
    brand, prompt = seed(db)
    rec = write_answer(db, brand, prompt, raw_answer(), "deepseek", surface="browser")
    db.commit()

    assert rec.answer_text == "这是一段完整的回答正文。"
    assert rec.query_str == "测试提问"
    assert rec.platform_code == "deepseek"
    assert rec.share_url == "https://platform.example/share/1"
    assert rec.rank == 0.0
    assert rec.mentioned is False
    assert rec.answer_html == ""
    assert rec.surface == ""
    assert rec.run_id == ""
    assert rec.login_state == ""
    assert rec.profile_id == ""
    assert rec.proxy_id == ""
    assert rec.model_version == ""
    assert rec.region == ""
    assert rec.parser_version == ""
    assert rec.raw == {}
    assert db.query(m.AnswerMention).count() == 0
    assert db.query(m.Citation).count() == 1

    print("raw collection ingest: OK")


if __name__ == "__main__":
    main()
