"""回归：MySQL 外键下绑定设备与 FarmJob.device_id 的写入顺序。

SQLite 默认不启用外键，之前的测试无法发现：
  farm_jobs.device_id 在 farm_devices 行落库前被 UPDATE，MySQL 报 1452。
本测试显式开启 SQLite foreign_keys=ON，复现并防止回归。

运行：python backend/scripts/test_farm_enroll_foreign_keys.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="farm_fk_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'fk.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import event  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.farm_service import (  # noqa: E402
    create_enrollment_code,
    redeem_enrollment_code,
)
from app.routers import collect_share  # noqa: E402


@event.listens_for(engine, "connect")
def _fk_on(dbapi_connection, _record):
    cur = dbapi_connection.cursor()
    cur.execute("PRAGMA foreign_keys=ON")
    cur.close()


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand = m.Brand(id="brand-fk", brand_name="FK 测试")
    prompts = [m.Prompt(id=f"p-fk-{i}", brand_id=brand.id,
                        query_str=f"FK 问题 {i}", platforms=["deepseek"])
               for i in range(3)]
    db.add_all([
        brand,
        m.Platform(code="deepseek", name="DeepSeek", enabled=True),
        *prompts,
    ])
    db.flush()
    db.add(m.BrandPlatformConfig(brand_id=brand.id, platform_code="deepseek",
                                 enabled=True, execution_config={}))
    db.commit()
    payload = collect_share.ShareCreateBody(
        prompt_ids=[p.id for p in prompts], note="FK 测试")
    with patch.object(collect_share, "get_current_admin", return_value=None):
        created = collect_share.create_share(payload, db)
    share = db.get(m.CollectShare, created["id"])
    _, batch, exhausted = collect_share._android_claim_batch(
        db, share.token, "serial:SER-FK")
    assert not exhausted and batch, (batch, exhausted)
    code, _row = create_enrollment_code(
        db, share, batch, created_by="test", slot_id="serial:SER-FK")
    result, reason = redeem_enrollment_code(
        db, code,
        {"device_name": "FK Phone", "adb_serial": "SER-FK",
         "model": "BSN-AN00", "android_version": "16"})
    assert reason == "ok", reason
    device = result["device"]
    jobs = db.query(m.FarmJob).filter(m.FarmJob.batch_id == batch.id).all()
    assert jobs and all(j.device_id == device.id for j in jobs), [
        (j.id, j.device_id) for j in jobs]
    print("farm enroll foreign keys: OK")


if __name__ == "__main__":
    main()
