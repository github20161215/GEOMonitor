"""Farm 状态机 P1 回归：captured_at 窗口、retry_later 退避、processing token 竞争。

运行：python backend/scripts/test_farm_state_machine.py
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

_TMP = tempfile.mkdtemp(prefix="farm_state_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'farm_state.db').as_posix()}"

from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, engine  # noqa: E402
from app.farm_auth import hash_device_token  # noqa: E402
from app.timeutil import now_cn  # noqa: E402
import app.farm_service as fs  # noqa: E402

Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _seed(db):
    now = now_cn()
    brand = m.Brand(id="brand-race", brand_name="Race Brand")
    db.add_all([
        brand,
        m.Platform(code="deepseek", name="DeepSeek", enabled=True),
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="deepseek",
                              enabled=True, execution_config={}),
        m.FarmDevice(id="device-race", name="Race", token_sha256=hash_device_token("x")),
    ])
    for i in (1, 2):
        prompt = m.Prompt(id=f"prompt-race-{i}", brand_id=brand.id,
                          query_str=f"race {i}", platforms=["deepseek"])
        share = m.CollectShare(id=f"share-race-{i}", brand_id=brand.id,
                               token=f"share-race-token-{i}", prompt_ids=[prompt.id])
        batch = m.CollectShareBatch(
            id=f"batch-race-{i}", share_id=share.id, fingerprint="__unbound__",
            prompt_ids=[prompt.id], adapter="browser", status="assigned",
            prompt_results={}, platform_results={}, created_at=now - timedelta(hours=1),
        )
        job = m.FarmJob(
            id=f"job-race-{i}", batch_id=batch.id, prompt_id=prompt.id,
            platform_code="deepseek", device_id="device-race", state="active",
            lease_until=now + timedelta(hours=2), created_at=now - timedelta(minutes=30),
        )
        db.add_all([prompt, share, batch, job])
    db.commit()


def _event(db, event_id, job_id, prompt_id, url):
    return m.FarmShareEvent(
        id=event_id, device_id="device-race", job_id=job_id, prompt_id=prompt_id,
        platform_code="deepseek", share_url=url,
        share_url_hash=fs.sha256_text(url), status="received",
        idempotency_key=uuid.uuid4().hex, captured_at=now_cn(),
        created_at=now_cn(), updated_at=now_cn(),
    )


def _fake_shot(out_path, text="这是一个用于并发测试的分享页回答。" * 5):
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nmock")
    return {"ok": True, "bytes": 12, "text_len": len(text), "text": text,
            "links": ["https://example.com/a"], "reason": ""}


def main() -> None:
    Base.metadata.create_all(engine)
    shots = Path(_TMP) / "shots"
    fs.SHOT_DIR = shots
    fs.share_shot_capture = lambda url, out_path, **kwargs: _fake_shot(out_path)

    with Session() as db:
        _seed(db)

    # ---- captured_at 解析与 job 时间窗 ----
    assert fs.retry_backoff_seconds(1) == 15
    assert fs.retry_backoff_seconds(2) == 30
    assert fs.retry_backoff_seconds(3) == 60
    assert fs.retry_backoff_seconds(4) == 120
    assert fs.retry_backoff_seconds(5) == 300
    assert fs.retry_backoff_seconds(99) == 300
    parsed = fs.parse_captured_at("2026-11-11T20:00:00+08:00")
    assert parsed is not None and parsed.hour == 20 and parsed.tzinfo is None
    parsed_z = fs.parse_captured_at("2026-11-11T12:00:00Z")
    assert parsed_z is not None and parsed_z.hour == 20
    assert fs.parse_captured_at("not-a-time") is None
    assert fs.parse_captured_at("") is None

    with Session() as db:
        job = db.get(m.FarmJob, "job-race-1")
        created = job.created_at
        lease = job.lease_until
        assert fs.captured_at_in_job_window(created - timedelta(seconds=30), job)
        assert not fs.captured_at_in_job_window(created - timedelta(seconds=31), job)
        assert fs.captured_at_in_job_window(lease, job)
        assert not fs.captured_at_in_job_window(lease + timedelta(seconds=1), job)
        job.lease_until = None
        assert fs.captured_at_in_job_window(now_cn() + timedelta(seconds=59), job)
        assert not fs.captured_at_in_job_window(now_cn() + timedelta(seconds=61), job)
        db.rollback()

    # ---- token 竞争：B 成功提交，A 旧 token 提交失败且回滚 ----
    with Session() as db:
        ev = _event(db, "fse-race-a", "job-race-1", "prompt-race-1",
                    "https://chat.deepseek.com/share/race111")
        db.add(ev)
        db.commit()
        token_a = fs._claim(db, ev)
        assert token_a
        ev.processing_started_at = now_cn() - timedelta(minutes=11)
        db.commit()

    with Session() as db:
        recovered = fs.recover_stale_processing(db)
        assert recovered == 1
        ev = db.get(m.FarmShareEvent, "fse-race-a")
        assert ev.status == "retryable" and ev.processing_token is None
        token_b = fs._claim(db, ev)
        assert token_b and token_b != token_a

    with Session() as db:
        ev_b = db.get(m.FarmShareEvent, "fse-race-a")
        job_b = db.get(m.FarmJob, "job-race-1")
        assert fs._acquire_job_lock(db, job_b, ev_b.id)
        shot = _fake_shot(shots / "b.tmp.png")
        fs._persist_success(db, ev_b, job_b, token_b, shot["text"], shot,
                            shots / "b.tmp.png")
        assert ev_b.status == "processed"
        answer_b = ev_b.answer_id

    with Session() as db:
        ev_a = db.get(m.FarmShareEvent, "fse-race-a")
        job_a = db.get(m.FarmJob, "job-race-1")
        temp_a = shots / "a.tmp.png"
        shot = _fake_shot(temp_a)
        lost = False
        try:
            fs._persist_success(db, ev_a, job_a, token_a, shot["text"], shot, temp_a)
        except fs.LeaseLost:
            lost = True
        assert lost, "old token must not commit"

    with Session() as db:
        ev = db.get(m.FarmShareEvent, "fse-race-a")
        assert ev.status == "processed" and ev.answer_id == answer_b
        assert db.query(m.AnswerRecord).filter_by(prompt_id="prompt-race-1").count() == 1
        assert db.query(m.Citation).join(
            m.AnswerRecord, m.Citation.answer_id == m.AnswerRecord.id
        ).filter(m.AnswerRecord.prompt_id == "prompt-race-1").count() == 1
        job = db.get(m.FarmJob, "job-race-1")
        assert job.state == "done" and job.answer_id == answer_b
        batch = db.get(m.CollectShareBatch, "batch-race-1")
        assert batch.status == "done"
        assert not (shots / "a.tmp.png").exists()

    # ---- 未超时 processing 不被抢占；旧 token 不能写失败状态 ----
    with Session() as db:
        ev2 = _event(db, "fse-race-b", "job-race-2", "prompt-race-2",
                     "https://chat.deepseek.com/share/race222")
        db.add(ev2)
        db.commit()
        token_a2 = fs._claim(db, ev2)
        assert token_a2
        ev2.processing_started_at = now_cn()
        db.commit()

    with Session() as db:
        assert fs.recover_stale_processing(db) == 0
        ev = db.get(m.FarmShareEvent, "fse-race-b")
        assert ev.status == "processing" and ev.processing_token == token_a2

    with Session() as db:
        ev = db.get(m.FarmShareEvent, "fse-race-b")
        ev.processing_started_at = now_cn() - timedelta(minutes=11)
        db.commit()
    with Session() as db:
        fs.recover_stale_processing(db)
        ev = db.get(m.FarmShareEvent, "fse-race-b")
        token_b2 = fs._claim(db, ev)
        assert token_b2

    with Session() as db:
        ev = db.get(m.FarmShareEvent, "fse-race-b")
        assert fs._mark_processing_failed(db, ev, token_a2, "old handler") is None

    with Session() as db:
        ev = db.get(m.FarmShareEvent, "fse-race-b")
        assert ev.status == "processing" and ev.processing_token == token_b2
        failed = fs._mark_processing_failed(db, ev, token_b2, "new handler")
        assert failed is not None
        assert failed.status == "retryable"
        assert failed.processing_token is None
        assert failed.next_retry_at is not None
        remaining = (failed.next_retry_at - now_cn()).total_seconds()
        # 第二次 processing 尝试失败 → 30 秒退避
        assert 0 < remaining <= 30, remaining

    print("farm state machine: OK")


if __name__ == "__main__":
    main()
