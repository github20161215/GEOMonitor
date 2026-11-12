"""Farm / Helper 服务端回归测试。

覆盖：
- 设备令牌 401、active-job 200/204；
- 分享事件 received → processing → processed；
- duplicate / in_progress / orphan 绑定 / rejected 跨 job；
- 首次处理失败后同 idempotency_key 重试成功，且只有一条 answer；
- 10 分钟僵死 processing 恢复；
- 原子领取只有一次成功；
- 批次 platform_results / prompt_results / status 同步；
- provisioning 幂等。

运行：python backend/scripts/test_farm_api.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

_TMP = tempfile.mkdtemp(prefix="farm_api_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'farm_test.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.farm_auth import hash_device_token  # noqa: E402
from app.farm_service import _claim  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

TOKEN = "abfh_test_token_0123456789"
OTHER_TOKEN = "abfh_other_token_0123456789"


def _seed(db):
    brand = m.Brand(id="brand-farm", brand_name="Farm 测试品牌")
    platform = m.Platform(code="deepseek", name="DeepSeek", enabled=True)
    prompts = []
    batches = []
    shares = []
    jobs = []
    for i in range(1, 6):
        prompt = m.Prompt(id=f"prompt-farm-{i}", brand_id=brand.id,
                          query_str=f"测试提问 {i}", platforms=["deepseek"])
        share = m.CollectShare(id=f"share-farm-{i}", brand_id=brand.id,
                               token=f"share-token-{i}", prompt_ids=[prompt.id])
        batch = m.CollectShareBatch(
            id=f"batch-farm-{i}", share_id=share.id, fingerprint="__unbound__",
            prompt_ids=[prompt.id], adapter="browser", status="assigned",
            prompt_results={}, platform_results={}, created_at=now_cn(),
        )
        prompts.append(prompt)
        shares.append(share)
        batches.append(batch)
        jobs.append(m.FarmJob(
            id=f"job-farm-{i}", batch_id=batch.id, prompt_id=prompt.id,
            platform_code="deepseek", device_id="device-farm", state="active",
            lease_until=now_cn() + timedelta(hours=2), created_at=now_cn(),
        ))
    # provisioning 使用独立 tuple（UNIQUE(batch_id,prompt_id,platform_code)）
    prov_prompt = m.Prompt(id="prompt-farm-prov", brand_id=brand.id,
                           query_str="provision 测试", platforms=["deepseek"])
    prov_share = m.CollectShare(id="share-farm-prov", brand_id=brand.id,
                                token="share-token-prov", prompt_ids=[prov_prompt.id])
    prov_batch = m.CollectShareBatch(
        id="batch-farm-prov", share_id=prov_share.id, fingerprint="__unbound__",
        prompt_ids=[prov_prompt.id], adapter="browser", status="assigned",
        prompt_results={}, platform_results={}, created_at=now_cn(),
    )
    db.add_all([
        brand, platform,
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="deepseek",
                              enabled=True,
                              execution_config={"chat_url": "https://chat.deepseek.com/"}),
        *prompts, *shares, *batches, *jobs,
        prov_prompt, prov_share, prov_batch,
        m.FarmDevice(id="device-farm", name="Honor Test", token_sha256=hash_device_token(TOKEN)),
        m.FarmDevice(id="device-empty", name="Empty", token_sha256=hash_device_token(OTHER_TOKEN)),
    ])
    db.commit()
    return {"brand": brand, "jobs": jobs, "batches": batches, "prompts": prompts}


def _auth(token=TOKEN):
    return {"Authorization": f"Bearer {token}"}


def _payload(job_id: str, url: str, key: str | None = None):
    return {
        "device_id": "device-farm",
        "job_id": job_id,
        "share_url": url,
        "source": "clipboard",
        "captured_at": now_cn().isoformat(),
        "idempotency_key": key or uuid.uuid4().hex,
        "helper_version": "0.1.0",
        "canary_hash": "a" * 64,
    }


def main() -> None:
    from app.main import app
    import app.farm_service as fs

    shots_dir = Path(_TMP) / "shots"
    fs.SHOT_DIR = shots_dir
    state = {"fail": False, "text": "这是分享页解析出的回答正文。" * 10}

    def fake_capture(url, out_path, **kwargs):
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        if state["fail"]:
            return {"ok": False, "bytes": 0, "text_len": 0,
                    "reason": "mock_capture_failure", "text": "", "links": []}
        Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nmock")
        return {"ok": True, "bytes": 12, "text_len": len(state["text"]),
                "text": state["text"], "links": [
                    "https://example.com/article/1",
                    "https://example.com/article/1?utm_source=x",
                    "https://chat.deepseek.com/share/self",
                ], "reason": ""}

    fs.share_shot_capture = fake_capture

    with TestClient(app) as client:
        with SessionLocal() as db:
            seed = _seed(db)
            assert db.query(m.FarmDevice).count() == 2

        # ---- 鉴权 ----
        r = client.get("/api/farm/devices/device-farm/active-job")
        assert r.status_code == 401, r.text
        r = client.get("/api/farm/devices/device-farm/active-job",
                       headers=_auth("wrong"))
        assert r.status_code == 401, r.text

        # ---- active-job 200 / 204 ----
        r = client.get("/api/farm/devices/device-farm/active-job", headers=_auth())
        assert r.status_code == 200, r.text
        assert r.json()["job_id"] == "job-farm-1", r.text
        r = client.get("/api/farm/devices/device-empty/active-job",
                       headers=_auth(OTHER_TOKEN))
        assert r.status_code == 204, r.text

        # ---- 成功闭环 ----
        url1 = "https://chat.deepseek.com/share/abc111"
        body1 = _payload("job-farm-1", url1)
        r = client.post("/api/farm/share-events", json=body1, headers=_auth())
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "accepted" and data["processed"] is True, data
        answer1 = data["answer_id"]
        assert answer1, data

        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body1["idempotency_key"]).one()
            assert event.status == "processed" and event.answer_id == answer1
            assert event.captured_at == datetime.fromisoformat(body1["captured_at"]), event.captured_at
            rec = db.get(m.AnswerRecord, answer1)
            assert rec and rec.prompt_id == "prompt-farm-1"
            cites = db.query(m.Citation).filter(m.Citation.answer_id == answer1).all()
            assert len(cites) == 1 and cites[0].url == "https://example.com/article/1", cites
            job = db.get(m.FarmJob, "job-farm-1")
            assert job.state == "done" and job.answer_id == answer1
            batch = db.get(m.CollectShareBatch, "batch-farm-1")
            assert batch.prompt_results["prompt-farm-1"] == "success", batch.prompt_results
            assert batch.platform_results["prompt-farm-1"]["deepseek"]["status"] == "success"
            assert batch.status == "done", batch.status
            assert (Path(_TMP) / "shots" / f"{answer1}.png").is_file()

        # ---- duplicate：同 key / 换 key 都只返回既有 answer ----
        r = client.post("/api/farm/share-events", json=body1, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "duplicate", r.text
        assert r.json()["answer_id"] == answer1
        body_dup = _payload("job-farm-1", url1)
        r = client.post("/api/farm/share-events", json=body_dup, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "duplicate", r.text
        with SessionLocal() as db:
            assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-farm-1").count() == 1

        # ---- 同一 URL 换 job：rejected，不产生第二条 answer ----
        r = client.post("/api/farm/share-events",
                        json=_payload("job-farm-2", url1), headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "rejected", r.text
        assert r.json()["reason"] == "share_url_already_bound_to_other_job", r.json()
        with SessionLocal() as db:
            assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-farm-2").count() == 0

        # ---- 首次处理失败 → retryable → retry_later → 到期后同 key 重试成功 ----
        url2 = "https://chat.deepseek.com/share/fail222"
        body2 = _payload("job-farm-2", url2)
        state["fail"] = True
        r = client.post("/api/farm/share-events", json=body2, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "retryable", r.text
        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body2["idempotency_key"]).one()
            assert event.status == "retryable", event.status
            assert event.attempt_count == 1
            assert event.captured_at is not None
            assert event.next_retry_at is not None
            original_captured = event.captured_at
            assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-farm-2").count() == 0

        # 未到 next_retry_at：202 retry_later，不增加 attempt_count，不处理
        r = client.post("/api/farm/share-events", json=body2, headers=_auth())
        assert r.status_code == 202, r.text
        assert r.json()["status"] == "retry_later", r.json()
        assert r.json()["retry_after_seconds"] >= 1, r.json()
        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body2["idempotency_key"]).one()
            assert event.status == "retryable" and event.attempt_count == 1

        # 模拟时间到期：允许领取并处理，captured_at 保持首次值
        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body2["idempotency_key"]).one()
            event.next_retry_at = now_cn() - timedelta(seconds=1)
            db.commit()
        state["fail"] = False
        r = client.post("/api/farm/share-events", json=body2, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body2["idempotency_key"]).one()
            assert event.status == "processed" and event.attempt_count == 2
            assert event.captured_at == original_captured
            assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-farm-2").count() == 1

        # ---- orphan → 绑定 job 后处理 ----
        url3 = "https://chat.deepseek.com/share/orphan333"
        body3 = _payload("", url3)
        r = client.post("/api/farm/share-events", json=body3, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "orphan", r.text
        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body3["idempotency_key"]).one()
            assert event.job_id is None and event.status == "orphan"

        body3["job_id"] = "job-farm-3"
        r = client.post("/api/farm/share-events", json=body3, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
        with SessionLocal() as db:
            event = db.query(m.FarmShareEvent).filter_by(idempotency_key=body3["idempotency_key"]).one()
            assert event.status == "processed" and event.job_id == "job-farm-3"
            assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-farm-3").count() == 1

        # ---- in_progress + 10 分钟僵死恢复 ----
        url4 = "https://chat.deepseek.com/share/stale444"
        key4 = uuid.uuid4().hex
        with SessionLocal() as db:
            ev = m.FarmShareEvent(
                id="fse_stale_test", device_id="device-farm", job_id="job-farm-4",
                prompt_id="prompt-farm-4", platform_code="deepseek",
                share_url=url4, share_url_hash=__import__("hashlib").sha256(url4.encode()).hexdigest(),
                status="processing", idempotency_key=key4,
                processing_token="old-token-444",
                processing_started_at=now_cn(), created_at=now_cn(), updated_at=now_cn(),
            )
            db.add(ev)
            db.commit()
        r = client.post("/api/farm/share-events",
                        json=_payload("job-farm-4", url4, key4), headers=_auth())
        assert r.status_code == 202 and r.json()["status"] == "in_progress", r.text
        with SessionLocal() as db:
            ev = db.get(m.FarmShareEvent, "fse_stale_test")
            ev.processing_started_at = now_cn() - timedelta(minutes=11)
            db.commit()
        r = client.post("/api/farm/share-events",
                        json=_payload("job-farm-4", url4, key4), headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
        with SessionLocal() as db:
            ev = db.get(m.FarmShareEvent, "fse_stale_test")
            assert ev.status == "processed"
            assert ev.processing_token is None

        # ---- 非法 URL / idempotency key 冲突 ----
        r = client.post("/api/farm/share-events",
                        json=_payload("job-farm-5", "https://chat.deepseek.com/chat/private"),
                        headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "rejected", r.text
        assert r.json()["reason"] == "invalid_share_url", r.json()
        r = client.post("/api/farm/share-events",
                        json=_payload("job-farm-5", "https://chat.deepseek.com/share/other555",
                                      body1["idempotency_key"]), headers=_auth())
        assert r.json()["status"] == "rejected", r.text
        assert r.json()["reason"] == "idempotency_key_conflict", r.json()

        # ---- captured_at：格式错误 / 早于 job / 晚于 lease ----
        body_bad_time = _payload("job-farm-5", "https://chat.deepseek.com/share/badtime")
        body_bad_time["captured_at"] = "not-a-time"
        r = client.post("/api/farm/share-events", json=body_bad_time, headers=_auth())
        assert r.json()["status"] == "rejected", r.json()
        assert r.json()["reason"] == "invalid_captured_at", r.json()

        with SessionLocal() as db:
            job5 = db.get(m.FarmJob, "job-farm-5")
            job_window = {"created": job5.created_at, "lease": job5.lease_until}

        body_early = _payload("job-farm-5", "https://chat.deepseek.com/share/early")
        body_early["captured_at"] = (job_window["created"] - timedelta(seconds=60)).isoformat()
        r = client.post("/api/farm/share-events", json=body_early, headers=_auth())
        assert r.json()["status"] == "rejected", r.json()
        assert r.json()["reason"] == "captured_at_out_of_window", r.json()

        body_late = _payload("job-farm-5", "https://chat.deepseek.com/share/late")
        body_late["captured_at"] = (job_window["lease"] + timedelta(seconds=60)).isoformat()
        r = client.post("/api/farm/share-events", json=body_late, headers=_auth())
        assert r.json()["status"] == "rejected", r.json()
        assert r.json()["reason"] == "captured_at_out_of_window", r.json()

        # ---- orphan 绑定 job 时重新校验 captured_at ----
        url_orphan_old = "https://chat.deepseek.com/share/orphan-old"
        body_orphan_old = _payload("", url_orphan_old)
        body_orphan_old["captured_at"] = (
            job_window["created"] - timedelta(seconds=60)).isoformat()
        r = client.post("/api/farm/share-events", json=body_orphan_old, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "orphan", r.text
        body_orphan_old["job_id"] = "job-farm-5"
        r = client.post("/api/farm/share-events", json=body_orphan_old, headers=_auth())
        assert r.json()["status"] == "rejected", r.json()
        assert r.json()["reason"] == "captured_at_out_of_window", r.json()
        with SessionLocal() as db:
            orphan = db.query(m.FarmShareEvent).filter_by(
                idempotency_key=body_orphan_old["idempotency_key"]).one()
            assert orphan.status == "rejected"

        # ---- 原子领取：两次只有一次成功 ----
        with SessionLocal() as db:
            ev = m.FarmShareEvent(
                id="fse_claim_test", device_id="device-farm", job_id="job-farm-5",
                prompt_id="prompt-farm-5", platform_code="deepseek",
                share_url="https://chat.deepseek.com/share/claim555",
                share_url_hash="c" * 64, status="received",
                idempotency_key=uuid.uuid4().hex,
                created_at=now_cn(), updated_at=now_cn(),
            )
            db.add(ev)
            db.commit()
        with SessionLocal() as db1, SessionLocal() as db2:
            e1 = db1.get(m.FarmShareEvent, "fse_claim_test")
            e2 = db2.get(m.FarmShareEvent, "fse_claim_test")
            token1 = _claim(db1, e1)
            assert token1, "first claim should win"
            assert len(token1) <= 64
            assert _claim(db2, e2) is None
        with SessionLocal() as db:
            claimed = db.get(m.FarmShareEvent, "fse_claim_test")
            assert claimed.status == "processing"
            assert claimed.processing_token == token1

        # ---- 心跳 ----
        r = client.post("/api/farm/devices/device-farm/helper-heartbeat",
                        json={"helper_version": "0.1.0", "battery": 47,
                              "screen_on": True, "trigger": "capture"},
                        headers=_auth())
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            dev = db.get(m.FarmDevice, "device-farm")
            assert dev.helper_version == "0.1.0" and dev.last_seen is not None

        # ---- provisioning 幂等 ----
        from scripts.farm_provision_device import provision
        token_file = Path(_TMP) / "device_token.txt"
        with SessionLocal() as db:
            first = provision(
                db, name="Provision Test", device_id="device-prov",
                platform="deepseek", batch_id="batch-farm-prov",
                prompt_id="prompt-farm-prov", token_out=token_file,
            )
            assert first["device_created"] is True and first["job_id"]
            assert token_file.read_text().strip() == first["generated_token"]
        with SessionLocal() as db:
            second = provision(
                db, name="Provision Test", device_id="device-prov",
                platform="deepseek", batch_id="batch-farm-prov",
                prompt_id="prompt-farm-prov", token_out=token_file,
            )
            assert second["device_created"] is False
            assert second["job_id"] == first["job_id"]
            assert second["generated_token"] == ""
            assert db.query(m.FarmJob).filter_by(device_id="device-prov").count() == 1

        # ---- 迁移可重复执行 ----
        from app.migrate import upgrade
        upgrade()
        assert upgrade() == []

    print("farm api: OK")


if __name__ == "__main__":
    main()
