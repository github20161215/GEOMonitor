"""Regression: a new Beijing calendar day does not inherit yesterday's skip status."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.collector import successful_platforms  # noqa: E402


def main() -> None:
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    today_start = datetime(2026, 11, 3)
    with Session() as db:
        db.add_all([
            m.AnswerRecord(
                id="yesterday-deepseek",
                brand_id="brand-test",
                prompt_id="p1",
                platform_code="deepseek",
                surface="api",
                answer_text="昨天",
                collected_at=datetime(2026, 11, 2, 18, 0),
            ),
            m.AnswerRecord(
                id="today-kimi",
                brand_id="brand-test",
                prompt_id="p1",
                platform_code="kimi",
                surface="api",
                answer_text="今天",
                collected_at=datetime(2026, 11, 3, 9, 0),
            ),
        ])
        db.commit()
        all_time = successful_platforms(db, "brand-test", ["p1"])
        today = successful_platforms(
            db, "brand-test", ["p1"], since=today_start,
        )
        assert all_time["p1"] == {"deepseek", "kimi"}, all_time
        assert today["p1"] == {"kimi"}, today
    print("daily recollect: OK")


if __name__ == "__main__":
    main()
