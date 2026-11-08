"""Regression test for row-level positive_rate / accuracy_rate DOUBLE fields."""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))


def main() -> None:
    db_file = tempfile.NamedTemporaryFile(prefix="answerbit-accuracy-", suffix=".db", delete=False)
    db_file.close()
    os.environ["DATABASE_URL"] = f"sqlite:///{db_file.name}"
    try:
        from app import models as m
        from app.database import Base, SessionLocal, engine
        from app.migrate import COLUMNS, upgrade

        Base.metadata.create_all(engine)
        for column in ("positive_rate", "accuracy_rate"):
            assert column in m.AnswerRecord.__table__.columns
        assert "ai_judgement" in m.AnswerRecord.__table__.columns
        assert ("answer_records", "positive_rate", "DOUBLE NULL") in COLUMNS
        assert ("answer_records", "accuracy_rate", "DOUBLE NULL") in COLUMNS
        assert "accuracy_evidence" not in m.AnswerMention.__table__.columns

        with SessionLocal() as db:
            db.add_all([
                m.Team(id="team-accuracy", name="Accuracy Test"),
                m.Brand(id="brand-accuracy", team_id="team-accuracy", brand_name="Accuracy Brand"),
                m.Prompt(
                    id="prompt-accuracy", brand_id="brand-accuracy",
                    query_str="accuracy rate test",
                ),
                m.AnswerRecord(
                    id="answer-accuracy", brand_id="brand-accuracy",
                    prompt_id="prompt-accuracy", platform_code="manual",
                    query_str="accuracy rate test", answer_text="test answer",
                    positive_rate=82.5, accuracy_rate=87.55,
                ),
                m.AnswerMention(
                    answer_id="answer-accuracy", brand_name="Accuracy Brand",
                    is_target=True, rank=1, accuracy_rate=87.55,
                ),
            ])
            db.commit()
            record = db.get(m.AnswerRecord, "answer-accuracy")
            assert record.positive_rate == 82.5
            assert record.accuracy_rate == 87.55

        # Existing columns must be a no-op for the idempotent migration.
        assert all(("positive_rate" not in sql and "accuracy_rate" not in sql)
                   for sql in upgrade())
        print("accuracy rate schema: OK")
    finally:
        try:
            from app.database import engine
            engine.dispose()
        except Exception:  # noqa: BLE001
            pass
        try:
            os.unlink(db_file.name)
        except OSError:
            pass


if __name__ == "__main__":
    main()
