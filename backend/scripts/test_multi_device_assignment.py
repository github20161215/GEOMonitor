"""多手机服务端回归：3 台设备独立领 3 条 query、槽位二维码隔离、并发不重复。

覆盖：
- 同一分享下 3 个槽位同时存在活动绑定码；
- 刷新 A 槽位的码不影响 B/C；
- 每台手机独立批次（3 条 × 5 平台 = 15 个 FarmJob）；
- 3 台手机共 9 条 query 互不重复；
- 绑定码只能兑换一次、串号不匹配拒绝；
- 设备上限（FARM_MAX_DEVICES_PER_SHARE=3）；
- 剩余 4 条 query 分给两台手机为 3 + 1；
- 没有剩余 query 时返回明确 400，不生成空批次；
- /android/status 返回 devices/slots 和单槽位状态。

运行：python backend/scripts/test_multi_device_assignment.py
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="multi_device_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'multi.db').as_posix()}"
os.environ["FARM_MAX_DEVICES_PER_SHARE"] = "3"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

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


def _create_share(db, brand, prompts, note: str):
    payload = collect_share.ShareCreateBody(
        prompt_ids=[p.id for p in prompts], note=note)
    with patch.object(collect_share, "get_current_admin", return_value=None):
        created = collect_share.create_share(payload, db)
    return db.get(m.CollectShare, created["id"])


def _enroll(client, code: str, serial: str):
    return client.post("/api/farm/enroll", json={
        "enrollment_code": code,
        "device_name": f"HONOR {serial}",
        "android_version": "16",
        "helper_version": "0.2.8",
        "model": "BSN-AN00",
        "adb_serial": serial,
    })


def _qr(client, token: str, serial: str):
    return client.post(
        f"/api/collect-share/{token}/android/enrollment-code",
        json={"serial": serial},
    )


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand, prompts = _seed(db, "multi", 9)
    share = _create_share(db, brand, prompts, "三台手机 9 条")

    from app.main import app
    with TestClient(app) as client:
        token = share.token
        # ---- 3 个槽位各自生成一次性码 ----
        qr_a = _qr(client, token, "SER-A")
        qr_b = _qr(client, token, "SER-B")
        qr_c = _qr(client, token, "SER-C")
        with SessionLocal() as s:
            for r in (qr_a, qr_b, qr_c):
                assert r.status_code == 200, r.text
            codes = s.query(m.FarmEnrollmentCode).filter(
                m.FarmEnrollmentCode.share_id == share.id,
                m.FarmEnrollmentCode.status == "active").all()
            assert len(codes) == 3, [c.slot_id for c in codes]
            assert {c.slot_id for c in codes} == {
                "serial:SER-A", "serial:SER-B", "serial:SER-C"}
            batches = s.query(m.CollectShareBatch).filter(
                m.CollectShareBatch.share_id == share.id,
                m.CollectShareBatch.status.in_(("assigned", "running")),
            ).all()
            assert len(batches) == 3, [b.id for b in batches]
            pids = [set(b.prompt_ids or []) for b in batches]
            assert all(len(x) == 3 for x in pids), pids
            assert set().union(*pids) == {p.id for p in prompts}, pids
            assert sum(len(x) for x in pids) == 9

        # ---- 刷新 A 的码不影响 B/C ----
        qr_a2 = _qr(client, token, "SER-A")
        assert qr_a2.status_code == 200, qr_a2.text
        # 取原始 code 不方便，直接用数据库里 active 状态判断槽位隔离
        with SessionLocal() as s:
            active = s.query(m.FarmEnrollmentCode).filter(
                m.FarmEnrollmentCode.share_id == share.id,
                m.FarmEnrollmentCode.status == "active").all()
            assert {c.slot_id for c in active} == {
                "serial:SER-A", "serial:SER-B", "serial:SER-C"}, [
                c.slot_id for c in active]
            assert len(active) == 3  # A 旧码被撤销，A 新码补上

        # 二维码 URL 里的 code 可用于兑换（A 用刷新后的新码）。
        code_a = qr_a2.json()["enrollment_url"].split("code=")[-1]
        code_b = qr_b.json()["enrollment_url"].split("code=")[-1]
        code_c = qr_c.json()["enrollment_url"].split("code=")[-1]

        # ---- 槽位不匹配：B 的码拿到错误串号上兑换 ----
        bad = _enroll(client, code_b, "SER-X")
        assert bad.status_code == 400, bad.text
        assert bad.json()["detail"] == "slot_mismatch", bad.text

        # ---- 三次兑换成功，各自 3 条 × 5 平台 = 15 job ----
        # A 先兑换；B/C 并发兑换，验证设备创建/上限判断串行化。
        results = {}
        ra = _enroll(client, code_a, "SER-A")
        assert ra.status_code == 200, ra.text
        results["SER-A"] = ra.json()
        with ThreadPoolExecutor(max_workers=2) as pool:
            rb, rc = list(pool.map(
                lambda pair: _enroll(client, pair[0], pair[1]),
                ((code_b, "SER-B"), (code_c, "SER-C"))))
        assert rb.status_code == 200 and rc.status_code == 200, \
            (rb.text, rc.text)
        results["SER-B"] = rb.json()
        results["SER-C"] = rc.json()
        evidence = {
            "generated_at": now_cn().isoformat(),
            "mode": "simulated_3_devices",
            "share_id": share.id,
            "device_limit": 3,
            "simultaneous_enroll": "SER-B/SER-C 两个线程并发兑换，均 200",
            "devices": [],
        }
        with SessionLocal() as s:
            devices = s.query(m.FarmDevice).filter(
                m.FarmDevice.share_id == share.id,
                m.FarmDevice.status == "active").all()
            assert len(devices) == 3, [d.id for d in devices]
            assert {d.slot_id for d in devices} == {
                "serial:SER-A", "serial:SER-B", "serial:SER-C"}
            jobs_by_device = {}
            for d in devices:
                jobs = s.query(m.FarmJob).filter(
                    m.FarmJob.batch_id == d.batch_id).all()
                assert len(jobs) == 15, (d.slot_id, len(jobs))
                assert all(j.device_id == d.id for j in jobs), d.slot_id
                assert len({j.prompt_id for j in jobs}) == 3
                jobs_by_device[d.slot_id] = jobs
            device_batches = [s.get(m.CollectShareBatch, d.batch_id)
                              for d in devices]
            all_pids = [set(b.prompt_ids or []) for b in device_batches]
            assert sum(len(x) for x in all_pids) == 9
            assert set().union(*all_pids) == {p.id for p in prompts}
            assert len({b.id for b in device_batches}) == 3
            prompt_texts = {p.id: p.query_str for p in prompts}
            for d in sorted(devices, key=lambda x: x.slot_id):
                batch = s.get(m.CollectShareBatch, d.batch_id)
                counts = Counter(j.platform_code
                                 for j in jobs_by_device[d.slot_id])
                evidence["devices"].append({
                    "slot_id": d.slot_id,
                    "device_id": d.id,
                    "adb_serial": d.adb_serial,
                    "batch_id": d.batch_id,
                    "batch_status": batch.status,
                    "query_ids": list(batch.prompt_ids or []),
                    "queries": [prompt_texts.get(pid, "")
                                for pid in (batch.prompt_ids or [])],
                    "job_total": len(jobs_by_device[d.slot_id]),
                    "jobs_by_platform": dict(sorted(counts.items())),
                    "progress": {"completed": 0, "total": 15},
                })

        # ---- 状态接口返回全部设备与槽位 ----
        st = client.get(f"/api/collect-share/{token}/android/status")
        body = st.json()
        assert st.status_code == 200, st.text
        assert len(body["devices"]) == 3, body
        assert {d["slot_id"] for d in body["devices"]} == {
            "serial:SER-A", "serial:SER-B", "serial:SER-C"}
        assert len(body["slots"]) == 3, body["slots"]
        assert body["device_limit"] == 3 and body["device_count"] == 3
        st_a = client.get(f"/api/collect-share/{token}/android/status",
                          params={"slot_id": "serial:SER-A"})
        assert st_a.status_code == 200, st_a.text
        assert st_a.json()["device"]["device_id"] == results["SER-A"]["device_id"]
        assert st_a.json()["batch"]["progress"]["total"] == 15

        # ---- 绑定码一次性 ----
        again = _enroll(client, code_a, "SER-A")
        assert again.status_code == 410, again.text
        assert again.json()["detail"] == "code_already_used"

        # ---- 第四台手机超过上限 ----
        qr_d = _qr(client, token, "SER-D")
        assert qr_d.status_code == 400, qr_d.text
        assert "上限" in qr_d.json()["detail"], qr_d.text

        # ---- 并发：两个新槽位同时扫码，不会领到重复 query ----
        # 上限临时放宽到 6 以便新建分享也能并发；每台仍是独立 3 条。
        os.environ["FARM_MAX_DEVICES_PER_SHARE"] = "6"
        brand2, prompts2 = _seed(db, "multi2", 6)
        share2 = _create_share(db, brand2, prompts2, "并发两台")
        token2 = share2.token

        def make_qr(serial: str):
            return _qr(client, token2, serial)

        with ThreadPoolExecutor(max_workers=2) as pool:
            r1, r2 = list(pool.map(make_qr, ["SER-X1", "SER-X2"]))
        assert r1.status_code == 200 and r2.status_code == 200, (r1.text, r2.text)
        with SessionLocal() as s:
            bs = s.query(m.CollectShareBatch).filter(
                m.CollectShareBatch.share_id == share2.id,
                m.CollectShareBatch.status.in_(("assigned", "running")),
            ).all()
            pids = [set(b.prompt_ids or []) for b in bs]
            assert len(bs) == 2, [b.id for b in bs]
            assert sum(len(x) for x in pids) == 6, pids
            assert len(set().union(*pids)) == 6, pids
            assert all(len(x) == 3 for x in pids), pids
            evidence["concurrency"] = {
                "two_requests_parallel": True,
                "batch_sizes": sorted(len(x) for x in pids),
                "unique_queries": len(set().union(*pids)),
                "duplicates": len([p for p, n in Counter(
                    pid for x in pids for pid in x).items() if n > 1]),
            }

        # ---- 4 条剩余：3 + 1 ----
        brand3, prompts3 = _seed(db, "multi3", 4)
        share3 = _create_share(db, brand3, prompts3, "4 条分两台")
        q1 = _qr(client, share3.token, "SER-Y1")
        q2 = _qr(client, share3.token, "SER-Y2")
        assert q1.status_code == 200 and q2.status_code == 200, (q1.text, q2.text)
        with SessionLocal() as s:
            bs = s.query(m.CollectShareBatch).filter(
                m.CollectShareBatch.share_id == share3.id,
                m.CollectShareBatch.status.in_(("assigned", "running")),
            ).all()
            sizes = sorted(len(b.prompt_ids or []) for b in bs)
            assert sizes == [1, 3], sizes
            assert len({pid for b in bs for pid in (b.prompt_ids or [])}) == 4
            evidence["remainder_4"] = {"batch_sizes": sizes,
                                       "unique_queries": 4}

        # ---- 没有剩余：明确 400，不建空批次 ----
        brand4, prompts4 = _seed(db, "multi4", 1)
        share4 = _create_share(db, brand4, prompts4, "1 条分两台")
        first = _qr(client, share4.token, "SER-Z1")
        assert first.status_code == 200, first.text
        second = _qr(client, share4.token, "SER-Z2")
        assert second.status_code == 400, second.text
        assert "没有可分配" in second.json()["detail"], second.text
        with SessionLocal() as s:
            batches = s.query(m.CollectShareBatch).filter(
                m.CollectShareBatch.share_id == share4.id).all()
            assert all(b.prompt_ids for b in batches), [
                (b.id, b.prompt_ids) for b in batches]
            evidence["no_remaining"] = {
                "second_device_status": second.status_code,
                "detail": second.json().get("detail"),
                "empty_batches": 0,
            }

    out = ROOT / "docs" / "multi_device_evidence.json"
    out.write_text(json.dumps(evidence, ensure_ascii=False, indent=2),
                   encoding="utf-8")
    print(f"multi device assignment: OK · evidence={out}")


if __name__ == "__main__":
    main()
