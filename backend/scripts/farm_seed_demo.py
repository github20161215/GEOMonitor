"""本地真机验收用最小数据（SQLite / 开发库）。

只用于 Helper MVP 验收：创建一个 demo 品牌、提问、分配分享和一个批次，
随后用 scripts/farm_provision_device.py 创建设备与 DeepSeek job。
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--database-url", required=True)
    parser.add_argument("--brand-id", default="brand-farm-demo")
    parser.add_argument("--prompt-id", default="prompt-farm-demo")
    parser.add_argument("--share-id", default="share-farm-demo")
    parser.add_argument("--batch-id", default="batch-farm-demo")
    args = parser.parse_args()
    os.environ["DATABASE_URL"] = args.database_url

    from app import models as m
    from app.database import Base, SessionLocal, engine
    from app.timeutil import now_cn

    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        brand = db.get(m.Brand, args.brand_id)
        if not brand:
            brand = m.Brand(id=args.brand_id, brand_name="Farm Demo 品牌")
            db.add(brand)
        platform = db.get(m.Platform, "deepseek")
        if not platform:
            db.add(m.Platform(code="deepseek", name="DeepSeek", enabled=True))
        cfg = (db.query(m.BrandPlatformConfig)
               .filter_by(brand_id=args.brand_id, platform_code="deepseek").first())
        if not cfg:
            db.add(m.BrandPlatformConfig(
                brand_id=args.brand_id, platform_code="deepseek", enabled=True,
                execution_config={"chat_url": "https://chat.deepseek.com/"}))
        prompt = db.get(m.Prompt, args.prompt_id)
        if not prompt:
            prompt = m.Prompt(id=args.prompt_id, brand_id=args.brand_id,
                              query_str="请用一句话介绍你自己", platforms=["deepseek"])
            db.add(prompt)
        share = db.get(m.CollectShare, args.share_id)
        if not share:
            share = m.CollectShare(id=args.share_id, brand_id=args.brand_id,
                                   token="farm-demo-token", prompt_ids=[args.prompt_id],
                                   note="Helper MVP 真机验收")
            db.add(share)
        batch = db.get(m.CollectShareBatch, args.batch_id)
        if not batch:
            batch = m.CollectShareBatch(
                id=args.batch_id, share_id=args.share_id, fingerprint="__unbound__",
                prompt_ids=[args.prompt_id], adapter="browser", status="assigned",
                prompt_results={}, platform_results={}, created_at=now_cn(),
            )
            db.add(batch)
        db.commit()
        print(f"brand_id={brand.id}")
        print(f"prompt_id={prompt.id}")
        print(f"share_id={share.id}")
        print(f"batch_id={batch.id}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
