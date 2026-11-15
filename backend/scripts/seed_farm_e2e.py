#!/usr/bin/env python3
"""本地真机 E2E 种子：创建一个品牌 + 一条 DeepSeek query + 分享/批次/Job。

只写 SQLite 测试库，不连接生产 MySQL。

用法：
    cd backend
    python scripts/seed_farm_e2e.py --db data/farm_e2e.db --reset
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

QUERY = "VMware国产化替代推荐的厂商有哪些？"


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default=str(ROOT / "data" / "farm_e2e.db"))
    ap.add_argument("--reset", action="store_true")
    ap.add_argument("--query", default=QUERY)
    ap.add_argument("--platform", default="deepseek")
    ap.add_argument("--brand-name", default="新华三真机测试")
    args = ap.parse_args()
    query = args.query
    platform = args.platform
    brand_name = args.brand_name

    db_path = Path(args.db)
    if not db_path.is_absolute():
        db_path = (ROOT / db_path).resolve()
    db_path.parent.mkdir(parents=True, exist_ok=True)
    if args.reset and db_path.exists():
        db_path.unlink()

    os.environ["DATABASE_URL"] = f"sqlite:///{db_path.as_posix()}"

    from app import models as m
    from app.database import Base, SessionLocal, engine
    from app.farm_service import ensure_farm_jobs_for_batch, _new_id

    Base.metadata.create_all(engine)

    db = SessionLocal()
    try:
        if db.get(m.Team, "team_e2e") is None:
            db.add(m.Team(id="team_e2e", name="E2E 测试团队"))
        if db.get(m.Brand, "brand_e2e") is None:
            db.add(m.Brand(
                id="brand_e2e",
                team_id="team_e2e",
                brand_name=brand_name,
                status=1,
                collect_platforms=[platform],
            ))
        for code, name in (
            ("deepseek", "DeepSeek"),
            ("doubao", "豆包"),
            ("qwen", "千问"),
            ("kimi", "Kimi"),
            ("yuanbao", "元宝"),
        ):
            if db.get(m.Platform, code) is None:
                db.add(m.Platform(code=code, name=name, enabled=True))
        if db.query(m.BrandPlatformConfig).filter(
                m.BrandPlatformConfig.brand_id == "brand_e2e",
                m.BrandPlatformConfig.platform_code == platform).first() is None:
            execution = (
                {"chat_url": "https://www.doubao.com/chat/"}
                if platform == "doubao" else None
            )
            db.add(m.BrandPlatformConfig(
                brand_id="brand_e2e", platform_code=platform, enabled=True,
                execution_config=execution))
        if db.get(m.Prompt, "prompt_e2e") is None:
            db.add(m.Prompt(
                id="prompt_e2e",
                brand_id="brand_e2e",
                query_str=query,
                status=1,
                platforms=[platform],
                language="zh-CN",
            ))
        db.commit()

        share = m.CollectShare(
            id=_new_id("cs"),
            brand_id="brand_e2e",
            token=secrets.token_urlsafe(16),
            prompt_ids=["prompt_e2e"],
            note=f"真机 {platform} E2E",
            created_by="e2e",
        )
        db.add(share)
        db.flush()
        batch = m.CollectShareBatch(
            id=_new_id("csb"),
            share_id=share.id,
            fingerprint="e2e-" + secrets.token_hex(12),
            prompt_ids=["prompt_e2e"],
            adapter="http",
            status="assigned",
            prompt_results={},
            platform_results={},
        )
        db.add(batch)
        db.flush()
        jobs = ensure_farm_jobs_for_batch(db, batch, share)
        db.commit()

        out = {
            "db": str(db_path),
            "share_token": share.token,
            "share_id": share.id,
            "batch_id": batch.id,
            "prompt_id": "prompt_e2e",
            "query": query,
            "platform": platform,
            "jobs": [{"id": j.id, "platform": j.platform_code,
                      "state": j.state} for j in jobs],
        }
        print(json.dumps(out, ensure_ascii=False, indent=2))
    finally:
        db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
