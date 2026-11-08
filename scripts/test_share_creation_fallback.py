"""Regression: AI incompleteness must not block assignment sharing; unclaimed links are replaceable."""

from __future__ import annotations

import sys
from datetime import datetime
from pathlib import Path

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.timeutil import now_cn  # noqa: E402
from app.routers.collect_share import ShareCreateBody, _claim_batch, create_share  # noqa: E402


def main() -> None:
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    now = now_cn()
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
            id="old-unclaimed",
            brand_id="brand-test",
            token="old-token",
            prompt_ids=["p1", "p2", "p3"],
            created_at=now,
        ))
        db.add(m.PromptCollectBatch(
            id="ai-incomplete",
            brand_id="brand-test",
            adapter="http",
            status="incomplete",
            prompt_ids=["p1", "p2", "p3"],
            pending_prompt_ids=["p1", "p2", "p3"],
            created_at=now,
        ))
        db.commit()

        result = create_share(
            ShareCreateBody(prompt_ids=["p1", "p2", "p3"], note="重新分享"),
            db,
        )
        assert result["replaced_unclaimed"] == 1, result
        assert db.get(m.CollectShare, "old-unclaimed") is None
        assert db.get(m.CollectShare, result["id"]) is not None
        assert db.get(m.PromptCollectBatch, "ai-incomplete").status == "incomplete"
        locked = db.get(m.CollectShareBatch, result["batch_id"])
        assert locked is not None and locked.status == "assigned"
        assert locked.fingerprint == "__unbound__"
        claimed_share, claimed_batch, exhausted = _claim_batch(
            db, result["token"], "device-test"
        )
        assert exhausted is False
        assert claimed_share.id == result["id"]
        assert claimed_batch.id == result["batch_id"]
        assert claimed_batch.fingerprint == "device-test"
    print("share creation fallback: OK")


if __name__ == "__main__":
    main()
