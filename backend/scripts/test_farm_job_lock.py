"""Farm P0 回归：同一 FarmJob 不能被两个不同 URL 并发处理。

运行：python backend/scripts/test_farm_job_lock.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

_TMP = tempfile.mkdtemp(prefix="farm_job_lock_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'farm_job_lock.db').as_posix()}"

from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, engine  # noqa: E402
from app.farm_auth import hash_device_token  # noqa: E402
from app.timeutil import now_cn  # noqa: E402
import app.farm_service as fs  # noqa: E402

Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _seed(db, idx: int):
    now = now_cn()
    if db.get(m.Platform, "deepseek") is None:
        db.add(m.Platform(code="deepseek", name="DeepSeek", enabled=True))
    if db.get(m.FarmDevice, "device-lock") is None:
        db.add(m.FarmDevice(id="device-lock", name="Lock",
                            token_sha256=hash_device_token("x")))
    brand = m.Brand(id=f"brand-lock-{idx}", brand_name=f"Lock Brand {idx}")
    prompt = m.Prompt(id=f"prompt-lock-{idx}", brand_id=brand.id,
                      query_str=f"lock {idx}", platforms=["deepseek"])
    share = m.CollectShare(id=f"share-lock-{idx}", brand_id=brand.id,
                           token=f"share-lock-token-{idx}", prompt_ids=[prompt.id])
    batch = m.CollectShareBatch(
        id=f"batch-lock-{idx}", share_id=share.id, fingerprint="__unbound__",
        prompt_ids=[prompt.id], adapter="browser", status="assigned",
        prompt_results={}, platform_results={}, created_at=now - timedelta(hours=1),
    )
    job = m.FarmJob(
        id=f"job-lock-{idx}", batch_id=batch.id, prompt_id=prompt.id,
        platform_code="deepseek", device_id="device-lock", state="active",
        lease_until=now + timedelta(hours=2), created_at=now - timedelta(minutes=30),
    )
    db.add_all([
        brand,
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="deepseek",
                              enabled=True, execution_config={}),
        prompt, share, batch, job,
    ])
    db.commit()


def _event(db, event_id, job_id, prompt_id, url):
    return m.FarmShareEvent(
        id=event_id, device_id="device-lock", job_id=job_id, prompt_id=prompt_id,
        platform_code="deepseek", share_url=url,
        share_url_hash=fs.sha256_text(url), status="received",
        idempotency_key=uuid.uuid4().hex, captured_at=now_cn(),
        created_at=now_cn(), updated_at=now_cn(),
    )


def _shot(path, text="同一个 job 只能有一个处理者，这是测试回答。" * 5):
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    Path(path).write_bytes(b"\x89PNG\r\n\x1a\nmock")
    return {"ok": True, "bytes": 12, "text_len": len(text), "text": text,
            "links": ["https://example.com/a"], "reason": ""}


def _call(db, device, job_id, url, key):
    return fs.handle_share_event(
        db, device, job_id=job_id, share_url=url, source="clipboard",
        captured_at=now_cn().isoformat(), idempotency_key=key,
        helper_version="0.1.0", canary_hash="a" * 64, platform_code="deepseek",
    )


def main() -> None:
    Base.metadata.create_all(engine)
    shots = Path(_TMP) / "shots"
    fs.SHOT_DIR = shots
    fs.share_shot_capture = lambda url, out_path, **kwargs: _shot(out_path)

    for i in (1, 2, 3, 4):
        with Session() as db:
            _seed(db, i)

    url_a1 = "https://chat.deepseek.com/share/lock-1-a"
    url_b1 = "https://chat.deepseek.com/share/lock-1-b"
    url_a2 = "https://chat.deepseek.com/share/lock-2-a"
    url_b2 = "https://chat.deepseek.com/share/lock-2-b"
    url_a3 = "https://chat.deepseek.com/share/lock-3-a"
    url_a4 = "https://chat.deepseek.com/share/lock-4-a"

    # ---- 场景 1：同一 job + 两个不同 URL，A 持锁，B 不得进入数据链路 ----
    with Session() as db:
        device = db.get(m.FarmDevice, "device-lock")
        ev_a = _event(db, "fse-lock-a1", "job-lock-1", "prompt-lock-1", url_a1)
        ev_b = _event(db, "fse-lock-b1", "job-lock-1", "prompt-lock-1", url_b1)
        db.add_all([ev_a, ev_b])
        db.commit()
        token_a, reason = fs._claim_with_job_lock(db, ev_a, db.get(m.FarmJob, "job-lock-1"))
        assert token_a and reason == "", (token_a, reason)
        assert db.get(m.FarmJob, "job-lock-1").processing_event_id == "fse-lock-a1"

    with Session() as db:
        device = db.get(m.FarmDevice, "device-lock")
        result = _call(db, device, "job-lock-1", url_b1, "key-b1")
        assert result["status"] == "in_progress", result
        assert result["reason"] == "job_processing_by_other_event", result
        assert result["_http_status"] == 202, result
        assert db.get(m.FarmShareEvent, "fse-lock-b1").status == "received"
        assert db.get(m.FarmJob, "job-lock-1").processing_event_id == "fse-lock-a1"
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-lock-1").count() == 0

    with Session() as db:
        ev_a = db.get(m.FarmShareEvent, "fse-lock-a1")
        job_a = db.get(m.FarmJob, "job-lock-1")
        shot = _shot(shots / "a1.tmp.png")
        fs._persist_success(db, ev_a, job_a, token_a, shot["text"], shot,
                            shots / "a1.tmp.png")
        answer_a = ev_a.answer_id
        assert answer_a

    with Session() as db:
        job = db.get(m.FarmJob, "job-lock-1")
        assert job.state == "done" and job.processing_event_id is None
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-lock-1").count() == 1
        assert db.query(m.Citation).filter_by(answer_id=answer_a).count() == 1

    # job done 后，第二个事件明确 rejected，不产生第二条 answer
    with Session() as db:
        device = db.get(m.FarmDevice, "device-lock")
        result = _call(db, device, "job-lock-1", url_b1, "key-b1")
        assert result["status"] == "rejected", result
        assert result["reason"] == "job_already_done", result
        assert db.get(m.FarmShareEvent, "fse-lock-b1").status == "rejected"
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-lock-1").count() == 1

    # ---- 场景 2：失败后保留 job 锁；只有原事件可重试，其他事件被挡住 ----
    with Session() as db:
        ev_a = _event(db, "fse-lock-a2", "job-lock-2", "prompt-lock-2", url_a2)
        ev_b = _event(db, "fse-lock-b2", "job-lock-2", "prompt-lock-2", url_b2)
        db.add_all([ev_a, ev_b])
        db.commit()
        token_a, _ = fs._claim_with_job_lock(db, ev_a, db.get(m.FarmJob, "job-lock-2"))
        assert token_a
        failed = fs._mark_processing_failed(db, ev_a, token_a, "boom")
        assert failed is not None and failed.status == "retryable"
        assert failed.processing_token is None
        assert db.get(m.FarmJob, "job-lock-2").processing_event_id == "fse-lock-a2"
        failed.next_retry_at = now_cn() - timedelta(seconds=1)
        db.commit()

    with Session() as db:
        device = db.get(m.FarmDevice, "device-lock")
        result = _call(db, device, "job-lock-2", url_b2, "key-b2")
        assert result["status"] == "in_progress", result
        assert result["reason"] == "job_processing_by_other_event", result
        assert db.get(m.FarmShareEvent, "fse-lock-b2").status == "received"

    with Session() as db:
        ev_a = db.get(m.FarmShareEvent, "fse-lock-a2")
        job_a = db.get(m.FarmJob, "job-lock-2")
        token_a2, reason = fs._claim_with_job_lock(db, ev_a, job_a)
        assert token_a2 and reason == "", (token_a2, reason)
        assert ev_a.status == "processing"
        assert job_a.processing_event_id == "fse-lock-a2"

    with Session() as db:
        ev_a = db.get(m.FarmShareEvent, "fse-lock-a2")
        job_a = db.get(m.FarmJob, "job-lock-2")
        shot = _shot(shots / "a2.tmp.png")
        fs._persist_success(db, ev_a, job_a, token_a2, shot["text"], shot,
                            shots / "a2.tmp.png")
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-lock-2").count() == 1

    # ---- 场景 3：orphan 不能绑定已被其他事件占用的 job ----
    with Session() as db:
        ev_a = _event(db, "fse-lock-a3", "job-lock-3", "prompt-lock-3", url_a3)
        db.add(ev_a)
        db.commit()
        token_a, _ = fs._claim_with_job_lock(db, ev_a, db.get(m.FarmJob, "job-lock-3"))
        assert token_a

    with Session() as db:
        device = db.get(m.FarmDevice, "device-lock")
        orphan_url = "https://chat.deepseek.com/share/lock-orphan"
        first = _call(db, device, "", orphan_url, "key-orphan")
        assert first["status"] == "orphan", first
        second = _call(db, device, "job-lock-3", orphan_url, "key-orphan")
        assert second["status"] == "in_progress", second
        assert second["reason"] == "job_processing_by_other_event", second
        ev = db.query(m.FarmShareEvent).filter_by(idempotency_key="key-orphan").one()
        assert ev.status == "orphan" and ev.job_id is None

    # ---- 场景 4：旧 processing token 不能在新 token 之后提交 ----
    with Session() as db:
        ev_a = _event(db, "fse-lock-a4", "job-lock-4", "prompt-lock-4", url_a4)
        db.add(ev_a)
        db.commit()
        token_old, _ = fs._claim_with_job_lock(db, ev_a, db.get(m.FarmJob, "job-lock-4"))
        assert token_old
        ev_a.processing_started_at = now_cn() - timedelta(minutes=11)
        db.commit()

    with Session() as db:
        fs.recover_stale_processing(db)
        ev_a = db.get(m.FarmShareEvent, "fse-lock-a4")
        job_a = db.get(m.FarmJob, "job-lock-4")
        assert ev_a.status == "retryable" and ev_a.processing_token is None
        assert job_a.processing_event_id == "fse-lock-a4"
        token_new, reason = fs._claim_with_job_lock(db, ev_a, job_a)
        assert token_new and reason == "", (token_new, reason)

    with Session() as db:
        ev_a = db.get(m.FarmShareEvent, "fse-lock-a4")
        job_a = db.get(m.FarmJob, "job-lock-4")
        shot = _shot(shots / "a4-old.tmp.png")
        lost = False
        try:
            fs._persist_success(db, ev_a, job_a, token_old, shot["text"], shot,
                                shots / "a4-old.tmp.png")
        except fs.LeaseLost:
            lost = True
        assert lost
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-lock-4").count() == 0

    with Session() as db:
        ev_a = db.get(m.FarmShareEvent, "fse-lock-a4")
        job_a = db.get(m.FarmJob, "job-lock-4")
        shot = _shot(shots / "a4-new.tmp.png")
        fs._persist_success(db, ev_a, job_a, token_new, shot["text"], shot,
                            shots / "a4-new.tmp.png")
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-lock-4").count() == 1
        job = db.get(m.FarmJob, "job-lock-4")
        assert job.state == "done" and job.processing_event_id is None

    print("farm job lock: OK")


if __name__ == "__main__":
    main()
