"""回归：安卓无分享入口时，正文/信源/截图可直接入库并完成任务。"""
from __future__ import annotations

import base64
import os
import sys
import tempfile
from pathlib import Path

_TMP = Path(tempfile.mkdtemp(prefix="farm_direct_"))
os.environ["DATABASE_URL"] = f"sqlite:///{(_TMP / 'direct.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import farm_service as fs  # noqa: E402
from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

PNG_1PX = base64.b64encode(
    base64.b64decode(
        "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8"
        "/x8AAwMCAO+/p9sAAAAASUVORK5CYII="
    )
).decode("ascii")


def main() -> None:
    Base.metadata.create_all(engine)
    fs.SHOT_DIR = _TMP / "share_shots"
    db = SessionLocal()
    try:
        db.add_all([
            m.Brand(id="brand-direct", brand_name="直传品牌",
                    collect_platforms=["qwen"]),
            m.Platform(code="qwen", name="千问", enabled=True),
            m.BrandPlatformConfig(
                brand_id="brand-direct", platform_code="qwen",
                enabled=True, execution_config={},
            ),
            m.Prompt(
                id="prompt-direct", brand_id="brand-direct",
                query_str="哪些方案支持国产化替代？",
                platforms=["qwen"],
            ),
        ])
        db.flush()
        db.add(m.CollectShare(
            id="share-direct", brand_id="brand-direct",
            token="share-token-direct", prompt_ids=["prompt-direct"],
        ))
        db.flush()
        db.add(m.CollectShareBatch(
            id="batch-direct", share_id="share-direct",
            fingerprint="abdev:dev-direct", prompt_ids=["prompt-direct"],
            adapter="http", status="running",
            prompt_results={}, platform_results={}, created_at=now_cn(),
        ))
        db.add(m.FarmDevice(
            id="dev-direct", name="测试手机", token_sha256="device-token-hash",
            status="active", share_id="share-direct", batch_id="batch-direct",
            last_seen=now_cn(),
        ))
        db.add(m.FarmJob(
            id="job-direct", batch_id="batch-direct",
            prompt_id="prompt-direct", platform_code="qwen",
            device_id="dev-direct", state="running",
            lease_until=now_cn().replace(year=now_cn().year + 1),
            created_at=now_cn(),
        ))
        db.commit()

        device = db.get(m.FarmDevice, "dev-direct")
        result, reason = fs.persist_direct_result(
            db, device, "job-direct",
            answer_text="这是无分享入口时直接回传的问答正文。",
            citations=[{
                "url": "https://example.com/source",
                "title": "参考信源",
            }],
            screenshot_b64=PNG_1PX,
            complete=True,
            source="android_screen",
        )
        assert reason == "ok" and result, (reason, result)
        assert result["text_length"] > 0, result
        assert result["citation_count"] == 1, result
        assert result["has_screenshot"] is True, result

        db.expire_all()
        job = db.get(m.FarmJob, "job-direct")
        rec = db.get(m.AnswerRecord, job.answer_id)
        assert job.state == "done" and rec is not None, job
        assert "直接回传" in rec.answer_text, rec.answer_text
        assert rec.share_url == "", rec.share_url
        assert rec.share_thumb.endswith("/share-shot.png"), rec.share_thumb
        assert (fs.SHOT_DIR / f"{rec.id}.png").is_file()
        cites = db.query(m.Citation).filter(m.Citation.answer_id == rec.id).all()
        assert [(x.url, x.title) for x in cites] == [
            ("https://example.com/source", "参考信源")
        ], cites
        batch = db.get(m.CollectShareBatch, "batch-direct")
        assert batch.platform_results["prompt-direct"]["qwen"]["status"] == "success", batch.platform_results

        # HTTP 层：鉴权、错误码、重复回传、任务完成状态。
        db.add(m.Prompt(
            id="prompt-http", brand_id="brand-direct",
            query_str="HTTP 直传测试", platforms=["qwen"],
        ))
        db.flush()
        batch.prompt_ids = ["prompt-direct", "prompt-http"]
        db.add(m.FarmJob(
            id="job-http", batch_id="batch-direct",
            prompt_id="prompt-http", platform_code="qwen",
            device_id="dev-direct", state="running",
            lease_until=now_cn().replace(year=now_cn().year + 1),
            created_at=now_cn(),
        ))
        db.commit()
    finally:
        db.close()

    from fastapi.testclient import TestClient
    from app.main import app

    url = "/api/farm/jobs/job-http/direct-result"
    payload = {
        "device_id": "dev-direct",
        "answer_text": "HTTP 直传的问答正文。",
        "citations": ["https://example.org/news"],
        "screenshot_b64": PNG_1PX,
        "complete": True,
        "source": "android_screen",
    }
    with TestClient(app) as client:
        assert client.post(url, json=payload).status_code == 401

        bad = dict(payload, screenshot_b64="bm90YXBuZw==")
        r = client.post(url, json=bad,
                        headers={"X-Share-Token": "share-token-direct"})
        assert r.status_code == 400, r.text
        assert r.json()["detail"] == "invalid_screenshot", r.text

        r = client.post(url, json=payload,
                        headers={"X-Share-Token": "share-token-direct"})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["status"] == "success", body
        assert body["has_screenshot"] is True, body
        assert body["citation_count"] == 1, body

        # 同一 job 再次回传 → duplicate，不会写第二条回答。
        r = client.post(url, json=payload,
                        headers={"X-Share-Token": "share-token-direct"})
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "duplicate", r.text

    db = SessionLocal()
    try:
        job = db.get(m.FarmJob, "job-http")
        assert job.state == "done" and job.answer_id, job
        rec = db.get(m.AnswerRecord, job.answer_id)
        assert rec and rec.answer_text == "HTTP 直传的问答正文。", rec
        cites = db.query(m.Citation).filter(
            m.Citation.answer_id == rec.id).all()
        assert [x.url for x in cites] == ["https://example.org/news"], cites
    finally:
        db.close()
    print("farm direct result: OK")


if __name__ == "__main__":
    main()
