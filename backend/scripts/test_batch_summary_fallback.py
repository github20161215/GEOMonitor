"""回归：批次完成但 FarmJob 被清理时，汇总仍要显示已结束。

覆盖：
- done 批次 + 0 FarmJob → 15 success / total 15 / finished true；
- failed/skipped 混合结果 → skipped 从 failed 排除；
- /assignments、桌面 /android/status、管理端 share 汇总口径一致；
- prompt_results 存在但 platform_results 缺失时的回退；
- 未完成批次没有 FarmJob 时显示 pending，不误报 finished。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="batch_summary_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'summary.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.farm_auth import hash_device_token  # noqa: E402
from app.farm_service import (  # noqa: E402
    assignments_payload,
    batch_farm_progress,
    batch_job_summary,
)
from app.routers import collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

PLATFORMS = ["deepseek", "doubao", "qwen", "kimi", "yuanbao"]
PIDS = ["p-sum-1", "p-sum-2", "p-sum-3"]


def _seed(db):
    brand = m.Brand(id="brand-summary", brand_name="汇总回退测试",
                    collect_platforms=PLATFORMS)
    prompts = [
        m.Prompt(id=pid, brand_id=brand.id, query_str=f"汇总问题 {i}",
                 platforms=PLATFORMS)
        for i, pid in enumerate(PIDS, 1)
    ]
    db.add_all([
        brand, *prompts,
        *[m.Platform(code=c, name=c, enabled=True) for c in PLATFORMS],
    ])
    db.commit()
    share = m.CollectShare(id="share-summary", brand_id=brand.id,
                           token="tok-summary", prompt_ids=list(PIDS),
                           note="", created_at=now_cn())
    db.add(share)
    db.commit()
    return brand, share


def _batch(db, share, batch_id, status, platform_results, prompt_results=None):
    batch = m.CollectShareBatch(
        id=batch_id, share_id=share.id, fingerprint="fp-summary",
        prompt_ids=list(PIDS), adapter="browser", status=status,
        prompt_results=prompt_results or {},
        platform_results=platform_results, log=[], created_at=now_cn(),
    )
    db.add(batch)
    db.commit()
    return batch


def _all_success():
    return {pid: {c: {"status": "success"} for c in PLATFORMS} for pid in PIDS}


def main() -> None:
    from app.main import app

    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand, share = _seed(db)

    done = _batch(db, share, "batch-done", "done", _all_success(),
                  {pid: "success" for pid in PIDS})
    device = m.FarmDevice(
        id="dev-summary", name="测试机", token_sha256=hash_device_token("tok-dev"),
        status="active", share_id=share.id, batch_id=done.id,
        last_seen=now_cn(),
    )
    db.add(device)
    db.commit()

    s = batch_job_summary(db, done.id)
    assert s == {"success": 15, "failed": 0, "skipped": 0, "pending": 0,
                 "total": 15, "finished": True}, s
    p = batch_farm_progress(db, done.id)
    assert p == {"completed": 15, "total": 15}, p

    asg = assignments_payload(db, device, base_url="https://geo.zs-sy.com")
    assert asg["summary"]["success"] == 15, asg
    assert asg["summary"]["finished"] is True, asg
    assert asg["batch_progress"] == {"completed": 15, "total": 15}, asg

    fallback = collect_share._farm_summary(db, [done.id], 15)
    assert fallback["success"] == 15 and fallback["finished"] is True, fallback

    with TestClient(app) as client:
        login = client.post("/api/admin/auth/login",
                            json={"username": "admin", "password": "admin"})
        assert login.status_code == 200, login.text
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        admin = client.get(f"/api/admin/collect-assign?brand_id={brand.id}",
                           headers=headers)
        assert admin.status_code == 200, admin.text
        row = next(x for x in admin.json()["list"] if x["id"] == share.id)
        assert row["farm_summary"]["success"] == 15, row["farm_summary"]
        assert row["farm_summary"]["finished"] is True, row["farm_summary"]

        st = client.get(f"/api/collect-share/{share.token}/android/status")
        assert st.status_code == 200, st.text
        body = st.json()
        assert body["batch"]["summary"]["success"] == 15, body["batch"]
        assert body["batch"]["summary"]["finished"] is True, body["batch"]
        assert body["batch"]["progress"] == {"completed": 15, "total": 15}, body["batch"]

    # failed / skipped 混合：skipped 不重复计入 failed
    mixed = _all_success()
    mixed["p-sum-1"]["doubao"] = {"status": "failed", "error": "平台风控"}
    mixed["p-sum-1"]["qwen"] = {"status": "failed", "error_code": "skipped_no_share"}
    mixed["p-sum-1"]["kimi"] = {"status": "skipped"}
    _batch(db, share, "batch-mixed", "done", mixed,
           {pid: "success" for pid in PIDS})
    s2 = batch_job_summary(db, "batch-mixed")
    assert s2["success"] == 12 and s2["failed"] == 1 and s2["skipped"] == 2, s2
    assert s2["total"] == 15 and s2["finished"] is True, s2
    assert batch_farm_progress(db, "batch-mixed")["completed"] == 15

    # prompt_results 有、platform_results 缺失：按当前有效平台补足 15
    _batch(db, share, "batch-noplat", "done", {},
           {pid: "success" for pid in PIDS})
    s3 = batch_job_summary(db, "batch-noplat")
    assert s3["success"] == 15 and s3["total"] == 15 and s3["finished"], s3

    # 未完成批次没有 FarmJob：pending，不能误报 finished
    _batch(db, share, "batch-active", "assigned", {})
    s4 = batch_job_summary(db, "batch-active")
    assert s4["pending"] == 15 and s4["finished"] is False, s4

    print("batch summary fallback: OK")
    db.close()


if __name__ == "__main__":
    main()
