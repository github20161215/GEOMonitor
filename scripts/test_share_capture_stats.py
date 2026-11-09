"""回归：后台分享链接抓取统计（answer_records.raw.share_capture 聚合）。"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import collector  # noqa: E402
from app import models as m  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers.admin import share_capture_stats  # noqa: E402


def main() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        brand = m.Brand(id="brand-share-stats", brand_name="分享统计测试")
        prompt = m.Prompt(id="prompt-share-stats", brand_id=brand.id, query_str="测试")
        db.add_all([brand, prompt])
        db.flush()
        cases = [
            {"status": "success", "source": "network_api", "attempt": 1,
             "adapter": "yuanbao", "share_id": "a", "errors": []},
            {"status": "success", "source": "dom", "attempt": 2,
             "adapter": "deepseek", "share_id": "", "errors": []},
            {"status": "success", "source": "manual", "attempt": 1,
             "adapter": "qwen", "share_id": "", "errors": []},
            {"status": "missing", "source": "none", "attempt": 3,
             "adapter": "doubao", "share_id": "",
             "errors": ["share_trigger_not_found"]},
        ]
        for meta in cases:
            collector.write_answer(
                db, brand, prompt,
                collector.RawAnswer(answer_text="回答", share_capture=meta),
                "yuanbao" if meta["adapter"] == "yuanbao" else meta["adapter"],
            )
        db.commit()

        result = share_capture_stats("brand-share-stats", 7, db)
        overall = result["overall"]
        assert overall["records"] == 4, overall
        assert overall["capture_attempts"] == 7, overall
        assert overall["auto_success"] == 2, overall
        assert overall["manual_success"] == 1, overall
        assert overall["network_hits"] == 1, overall
        assert overall["dom_fallbacks"] == 1, overall
        assert overall["auto_success_rate"] == 66.7, overall
        assert overall["final_rate"] == 75.0, overall
        assert overall["status_counts"]["missing"] == 1, overall
        assert overall["failure_reasons"][0]["reason"] == "share_trigger_not_found", overall
        platforms = {p["platform"]: p for p in result["platforms"]}
        assert platforms["yuanbao"]["records"] == 1, platforms
        assert platforms["doubao"]["status_counts"]["missing"] == 1, platforms
    print("share capture stats: OK")


if __name__ == "__main__":
    main()
