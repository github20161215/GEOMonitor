"""回归：安卓扫码也按「每台设备每天 3 条」领取。

覆盖：
- 分享创建只预建首批 3 条（不是整池）；
- 安卓首次生成绑定码领 3 条，兑换后批次归设备；
- 同一天再次生成绑定码复用同一批，不会多领；
- 跨天后旧批释放，重新领下一批 3 条；
- 桌面指纹领到的是另外 3 条，不与安卓重复。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="android_daily_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'android.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.farm_service import claim_device_jobs, redeem_enrollment_code  # noqa: E402
from app.routers import collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _seed(db, n=10):
    brand = m.Brand(id="brand-android-daily", brand_name="安卓每日批次测试")
    prompts = [
        m.Prompt(id=f"p-and-{i}", brand_id=brand.id, query_str=f"安卓问题 {i}",
                 platforms=["deepseek"])
        for i in range(n)
    ]
    db.add_all([
        brand,
        m.Platform(code="deepseek", name="DeepSeek", enabled=True),
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="deepseek",
                              enabled=True, execution_config={}),
        *prompts,
    ])
    db.commit()
    return brand, prompts


def _create_share(db, brand, prompts):
    payload = collect_share.ShareCreateBody(
        prompt_ids=[p.id for p in prompts], note="安卓每日 3 条测试")
    with patch.object(collect_share, "get_current_admin", return_value=None):
        created = collect_share.create_share(payload, db)
    share = db.get(m.CollectShare, created["id"])
    locked = db.get(m.CollectShareBatch, created["batch_id"])
    return share, locked


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand, prompts = _seed(db)
    share, locked = _create_share(db, brand, prompts)

    batch_size = collect_share.BATCH_SIZE
    assert len(locked.prompt_ids) == batch_size, locked.prompt_ids
    assert locked.fingerprint == "__unbound__"

    # 第一次生成绑定码：安卓领到 3 条
    _, batch1, exhausted = collect_share._android_claim_batch(db, share.token)
    assert not exhausted and batch1 is not None
    assert batch1.id == locked.id, "应复用分享创建的首批 3 条"
    assert len(batch1.prompt_ids) == batch_size

    # 兑换绑定码：批次归设备，任务数 = 3 条 × 1 平台
    from app.farm_service import create_enrollment_code
    code, row = create_enrollment_code(db, share, batch1, created_by="test")
    result, reason = redeem_enrollment_code(
        db, code, {"device_name": "HONOR", "android_version": "16"})
    assert reason == "ok", reason
    device = result["device"]
    db.refresh(batch1)
    assert batch1.fingerprint == f"abdev:{device.id}", batch1.fingerprint
    jobs = claim_device_jobs(db, device)
    assert len(jobs) == batch_size, len(jobs)
    assert all(j.batch_id == batch1.id for j in jobs)

    # 同一天再次生成绑定码：复用同一批，不新增批次
    _, batch_same, _ = collect_share._android_claim_batch(db, share.token)
    assert batch_same.id == batch1.id, (batch_same.id, batch1.id)
    assert db.query(m.CollectShareBatch).filter_by(share_id=share.id).count() == 1

    # 桌面指纹另领 3 条，不与安卓重复
    _, desk, _ = collect_share._claim_batch(db, share.token, "fp-desktop")
    assert desk.id != batch1.id
    assert len(desk.prompt_ids) == batch_size
    assert set(desk.prompt_ids) & set(batch1.prompt_ids) == set()

    # 第二天：旧批改为昨天并标记成功，释放后领新一批
    batch1.prompt_results = {pid: "success" for pid in batch1.prompt_ids}
    batch1.created_at = now_cn() - timedelta(days=1)
    db.commit()
    _, batch2, _ = collect_share._android_claim_batch(db, share.token)
    assert batch2.id not in (batch1.id, desk.id), (batch2.id, batch1.id, desk.id)
    assert len(batch2.prompt_ids) == batch_size
    assert set(batch2.prompt_ids) & set(batch1.prompt_ids) == set()
    db.refresh(device)
    assert device.batch_id == batch2.id, (device.batch_id, batch2.id)

    print("OK: 安卓每天 3 条、同日复用、跨天换批、桌面不重复")
    db.close()


if __name__ == "__main__":
    main()
