"""Regression: previous-day batches auto-release without deleting history."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.batch_lifecycle import (  # noqa: E402
    release_previous_day_ai_batches,
    release_previous_day_assignment_batches,
)
from app.routers.collect_share import _claim_batch  # noqa: E402


def main() -> None:
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    today_start = datetime(2026, 11, 3)
    yesterday = datetime(2026, 11, 2, 15, 30)
    today = datetime(2026, 11, 3, 8, 30)

    with Session() as db:
        db.add(m.CollectShare(
            id="share-test",
            brand_id="brand-test",
            token="token-test",
            prompt_ids=["p1"],
        ))
        db.add_all([
            m.CollectShareBatch(
                id="assign-old", share_id="share-test", fingerprint="fp1",
                status="incomplete", prompt_ids=["p1"],
                prompt_results={"p1": "failed"}, created_at=yesterday,
            ),
            m.CollectShareBatch(
                id="assign-today", share_id="share-test", fingerprint="fp2",
                status="incomplete", prompt_ids=["p1"],
                prompt_results={"p1": "failed"}, created_at=today,
            ),
            m.CollectShareBatch(
                id="assign-running", share_id="share-test", fingerprint="fp3",
                status="running", prompt_ids=["p1"], created_at=yesterday,
            ),
            m.PromptCollectBatch(
                id="ai-old", brand_id="brand-test", status="incomplete",
                prompt_ids=["p1"], pending_prompt_ids=["p1"],
                incomplete_reason="qwen missing", created_at=yesterday,
            ),
            m.PromptCollectBatch(
                id="ai-today", brand_id="brand-test", status="incomplete",
                prompt_ids=["p1"], pending_prompt_ids=["p1"], created_at=today,
            ),
            m.PromptCollectBatch(
                id="ai-running", brand_id="brand-test", status="running",
                prompt_ids=["p1"], pending_prompt_ids=["p1"], created_at=yesterday,
            ),
        ])
        db.commit()

        released_assign = release_previous_day_assignment_batches(
            db, brand_id="brand-test", today_start=today_start,
        )
        assert released_assign == ["assign-old"], released_assign
        assert db.get(m.CollectShareBatch, "assign-old").status == "released"
        assert db.get(m.CollectShareBatch, "assign-old").prompt_results == {"p1": "failed"}
        assert db.get(m.CollectShareBatch, "assign-today").status == "incomplete"
        assert db.get(m.CollectShareBatch, "assign-running").status == "running"

        released_ai = release_previous_day_ai_batches(
            db, brand_id="brand-test", active_ids={"ai-running"},
            today_start=today_start,
        )
        assert released_ai == ["ai-old"], released_ai
        assert db.get(m.PromptCollectBatch, "ai-old").status == "released"
        assert db.get(m.PromptCollectBatch, "ai-old").pending_prompt_ids == []
        assert db.get(m.PromptCollectBatch, "ai-today").status == "incomplete"
        assert db.get(m.PromptCollectBatch, "ai-running").status == "running"

        db.add(m.CollectShare(
            id="share-claim",
            brand_id="brand-test",
            token="token-claim",
            prompt_ids=["p2"],
        ))
        db.add(m.CollectShareBatch(
            id="assign-claim-old",
            share_id="share-claim",
            fingerprint="same-fp",
            status="assigned",
            prompt_ids=["p2"],
            created_at=yesterday,
        ))
        db.commit()
        claim_share, claimed, exhausted = _claim_batch(db, "token-claim", "same-fp")
        assert claim_share.id == "share-claim"
        assert exhausted is False
        assert db.get(m.CollectShareBatch, "assign-claim-old").status == "released"
        assert claimed is not None and claimed.id != "assign-claim-old"
        assert claimed.status == "assigned"

    print("daily batch release: OK")


if __name__ == "__main__":
    main()
