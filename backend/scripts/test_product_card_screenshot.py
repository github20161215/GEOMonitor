"""回归：商品列表「商品卡截图」字段（最近一次回答的本地快照）。"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="product_card_shot_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'cards.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app import share_snapshot as ss  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import api  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def main() -> None:
    Base.metadata.create_all(engine)
    ss.SNAPSHOT_ROOT = Path(_TMP) / "snapshots"
    db = SessionLocal()
    try:
        db.add(m.Brand(id="brand-a", brand_name="品牌 A"))
        db.add(m.AnswerRecord(
            id="answer-a", brand_id="brand-a", platform_code="doubao",
            query_str="问题", share_url="https://doubao.com/thread/a",
            answer_text="", collected_at=now_cn(), raw={},
        ))
        db.add(m.ProductCard(
            id="card-a", brand_id="brand-a", answer_id="answer-a",
            platform_code="doubao", product_name="有截图商品", pid="pid-a",
            card_type="own", exposure_count=1,
        ))
        db.add(m.ProductCard(
            id="card-b", brand_id="brand-a", answer_id="",
            platform_code="kimi", product_name="无截图商品", pid="pid-b",
            card_type="competitor", exposure_count=1,
            image_url="https://cdn.example.com/p.png",
        ))
        db.commit()

        folder = ss.snapshot_dir("answer-a")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "page.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 100)

        out = api.product_cards(brand_id="brand-a", db=db)
        products = {p["name"]: p for p in out["products"]}
        a = products["有截图商品"]
        assert a["answer_id"] == "answer-a", a
        assert a["screenshot_url"] == "/api/share-snapshots/answer-a/page.png", a
        b = products["无截图商品"]
        assert b["screenshot_url"] == "", b
        assert b["image_url"] == "https://cdn.example.com/p.png"
        print("product card screenshot: OK")
    finally:
        db.close()


if __name__ == "__main__":
    main()
