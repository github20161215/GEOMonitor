"""Regression: AI collection can run against an already locked assignment share."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path
from unittest.mock import patch

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.routers import admin  # noqa: E402


def main() -> None:
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    old_job = dict(admin.PROMPT_RUN_JOB)
    try:
        with Session() as db:
            db.add(m.Brand(id="brand-test", brand_name="测试品牌"))
            db.add(m.PromptGroup(id="group-test", brand_id="brand-test", title_name="默认"))
            db.add_all([
                m.Prompt(
                    id=f"p{i}", brand_id="brand-test", group_id="group-test",
                    query_str=f"问题{i}", status=1,
                )
                for i in (1, 2, 3)
            ])
            db.add(m.CollectShare(
                id="share-test",
                brand_id="brand-test",
                token="token-test",
                prompt_ids=["p1", "p2", "p3"],
            ))
            db.add(m.CollectShareBatch(
                id="locked-batch",
                share_id="share-test",
                fingerprint="__unbound__",
                prompt_ids=["p1", "p2", "p3"],
                status="assigned",
                created_at=datetime(2026, 11, 3, 10, 0),
            ))
            db.commit()
            admin.PROMPT_RUN_JOB.update(
                status="idle", brand_id="", batch_id="", single_test=False,
            )
            payload = admin.PromptCollectRequest(
                prompt_ids=["p1", "p2", "p3"],
                adapter="http",
                share_id="share-test",
            )
            with (
                patch.object(admin, "_brand_of_prompts", return_value="brand-test"),
                patch.object(admin, "release_previous_day_ai_batches", return_value=[]),
                patch.object(admin.threading, "Thread") as thread_cls,
            ):
                result = admin.run_prompt_collection(payload, db)
            assert result["status"] == "running"
            assert admin.PROMPT_RUN_JOB["prompt_ids"] == ["p1", "p2", "p3"]
            assert thread_cls.return_value.start.called
            assert db.get(m.CollectShareBatch, "locked-batch").status == "running"
    finally:
        admin.PROMPT_RUN_JOB.clear()
        admin.PROMPT_RUN_JOB.update(old_job)
    print("assignment share AI run: OK")


if __name__ == "__main__":
    main()
