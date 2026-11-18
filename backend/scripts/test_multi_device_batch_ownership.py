"""回归：多手机批次归属校验，避免第二台复用第一台的批次。

覆盖：
- 设备 B 的 batch_id 被错误指向设备 A 的批次时，重新生成绑定码不会复用 A 的批次；
- /android/status 不会显示另一台手机的批次；
- 设备没有自己批次时，会新建独立批次而不是抢 A 的 15 个 job；
- 绑定码指向另一台手机已占用的批次时，兑换被拒绝。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="multi_owner_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'owner.db').as_posix()}"
os.environ["FARM_MAX_DEVICES_PER_SHARE"] = "6"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.farm_service import create_enrollment_code  # noqa: E402
from app.routers import collect_share  # noqa: E402

PLATFORMS = ["deepseek", "doubao", "qwen", "kimi", "yuanbao"]


def _seed(db, prefix: str, count: int):
    brand = m.Brand(id=f"brand-{prefix}", brand_name=f"多设备 {prefix}")
    prompts = [
        m.Prompt(id=f"{prefix}-p{i}", brand_id=brand.id,
                 query_str=f"{prefix} 问题 {i}", platforms=list(PLATFORMS))
        for i in range(count)
    ]
    existing = {p.code for p in db.query(m.Platform).all()}
    db.add_all([
        brand,
        *[m.Platform(code=c, name=c, enabled=True)
          for c in PLATFORMS if c not in existing],
        *[m.BrandPlatformConfig(brand_id=brand.id, platform_code=c,
                                enabled=True, execution_config={})
          for c in PLATFORMS],
        *prompts,
    ])
    db.commit()
    return brand, prompts


def _create_share(db, brand, prompts):
    payload = collect_share.ShareCreateBody(
        prompt_ids=[p.id for p in prompts], note="batch ownership")
    with patch.object(collect_share, "get_current_admin", return_value=None):
        created = collect_share.create_share(payload, db)
    return db.get(m.CollectShare, created["id"])


def _qr(client, token: str, serial: str):
    r = client.post(
        f"/api/collect-share/{token}/android/enrollment-code",
        json={"serial": serial},
    )
    assert r.status_code == 200, r.text
    return r.json()["enrollment_url"].split("code=")[-1]


def _enroll(client, code: str, serial: str):
    return client.post("/api/farm/enroll", json={
        "enrollment_code": code,
        "device_name": f"HONOR {serial}",
        "android_version": "16",
        "helper_version": "0.2.8",
        "model": "BSN-AN00",
        "adb_serial": serial,
    })


def _status(client, token: str, serial: str):
    r = client.get(f"/api/collect-share/{token}/android/status",
                   params={"slot_id": f"serial:{serial}"})
    assert r.status_code == 200, r.text
    return r.json()


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand, prompts = _seed(db, "own", 6)
    share = _create_share(db, brand, prompts)

    from app.main import app
    with TestClient(app) as client:
        token = share.token
        code_a = _qr(client, token, "SER-A")
        code_b = _qr(client, token, "SER-B")
        a = _enroll(client, code_a, "SER-A")
        b = _enroll(client, code_b, "SER-B")
        assert a.status_code == 200 and b.status_code == 200, (a.text, b.text)

        with SessionLocal() as s:
            dev_a = s.get(m.FarmDevice, a.json()["device_id"])
            dev_b = s.get(m.FarmDevice, b.json()["device_id"])
            batch_a = s.get(m.CollectShareBatch, dev_a.batch_id)
            batch_b = s.get(m.CollectShareBatch, dev_b.batch_id)
            assert batch_a.id != batch_b.id
            assert batch_a.fingerprint == f"abdev:{dev_a.id}"
            assert batch_b.fingerprint == f"abdev:{dev_b.id}"
            batch_a_id, batch_b_id = batch_a.id, batch_b.id

            # 模拟历史 bug：把 B 指向 A 的批次
            dev_b.batch_id = batch_a_id
            s.commit()

        # 重新生成 B 的绑定码：必须回到 B 自己的批次，不能复用 A 的
        _qr(client, token, "SER-B")
        with SessionLocal() as s:
            dev_b = s.get(m.FarmDevice, b.json()["device_id"])
            assert dev_b.batch_id == batch_b_id, (
                dev_b.batch_id, batch_a_id, batch_b_id)
            latest = (s.query(m.FarmEnrollmentCode)
                      .filter(m.FarmEnrollmentCode.share_id == share.id,
                              m.FarmEnrollmentCode.slot_id == "serial:SER-B",
                              m.FarmEnrollmentCode.status == "active")
                      .order_by(m.FarmEnrollmentCode.created_at.desc())
                      .first())
            assert latest and latest.batch_id == batch_b_id, (
                latest.batch_id if latest else None, batch_b_id)

        st_b = _status(client, token, "SER-B")
        assert st_b["batch"]["id"] == batch_b_id, st_b["batch"]["id"]
        st_a = _status(client, token, "SER-A")
        assert st_a["batch"]["id"] == batch_a_id, st_a["batch"]["id"]

        # 绑定码指向另一台手机已占用的批次：拒绝兑换
        with SessionLocal() as s:
            batch_a = s.get(m.CollectShareBatch, batch_a_id)
            bad_code, _row = create_enrollment_code(
                s, share, batch=batch_a, slot_id="serial:SER-B")
        bad = _enroll(client, bad_code, "SER-B")
        assert bad.status_code == 400, bad.text
        assert bad.json()["detail"] == "batch_owned_by_other_device", bad.text

        # B 没有自己批次时，重新生成绑定码要新建独立批次，而不是抢 A 的
        brand2, prompts2 = _seed(db, "own2", 6)
        share2 = _create_share(db, brand2, prompts2)
        token2 = share2.token
        code_c = _qr(client, token2, "SER-C")
        code_d = _qr(client, token2, "SER-D")
        c = _enroll(client, code_c, "SER-C")
        d = _enroll(client, code_d, "SER-D")
        assert c.status_code == 200 and d.status_code == 200, (c.text, d.text)
        with SessionLocal() as s:
            dev_c = s.get(m.FarmDevice, c.json()["device_id"])
            dev_d = s.get(m.FarmDevice, d.json()["device_id"])
            batch_c = s.get(m.CollectShareBatch, dev_c.batch_id)
            batch_d = s.get(m.CollectShareBatch, dev_d.batch_id)
            batch_c_id, batch_d_id = batch_c.id, batch_d.id
            # 删掉 D 自己的批次，并把 D 指向 C 的批次
            s.query(m.FarmJob).filter(m.FarmJob.batch_id == batch_d_id).delete()
            s.delete(batch_d)
            s.flush()
            dev_d.batch_id = batch_c_id
            s.commit()
            c_prompts = set(batch_c.prompt_ids or [])

        _qr(client, token2, "SER-D")
        with SessionLocal() as s:
            dev_d = s.get(m.FarmDevice, d.json()["device_id"])
            new_batch = s.get(m.CollectShareBatch, dev_d.batch_id)
            assert new_batch and new_batch.id != batch_c_id, (
                dev_d.batch_id, batch_c_id)
            assert len(new_batch.prompt_ids or []) == 3, new_batch.prompt_ids
            assert c_prompts.isdisjoint(new_batch.prompt_ids or []), (
                c_prompts, new_batch.prompt_ids)

    print("multi device batch ownership: OK")


if __name__ == "__main__":
    main()
