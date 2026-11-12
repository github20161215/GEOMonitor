"""回归：验证码截图的 HTTP 路由（上传、公开 GET、后台 ?t= 预览/下载）。"""

from __future__ import annotations

import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="vshot_http_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 't.db').as_posix()}"

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.main import app  # noqa: E402
from app.routers import auth_admin, collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 100
FP = "0123456789abcdef"
TOKEN = "tok-http-shot"


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand = m.Brand(id="bh", brand_name="HTTP截图测试")
    share = m.CollectShare(
        id="sh", brand_id=brand.id, token=TOKEN, prompt_ids=["p1"])
    batch = m.CollectShareBatch(
        id="bk", share_id=share.id, fingerprint=FP,
        prompt_ids=["p1"], status="running",
        platform_results={"__verification__": {
            "status": "needs_verification",
            "verification_platform": "qwen",
            "verification_prompt_id": "p1",
            "verification_attempt": 1,
        }}, log=[])
    db.add_all([brand, share, batch])
    db.commit()
    auth_admin.TOKENS["adm-shot"] = {"id": 1, "exp": now_cn() + timedelta(days=1)}
    collect_share.VERIFICATION_SHOT_ROOT = Path(_TMP) / "shots"
    try:
        with TestClient(app) as client:
            r = client.post(
                f"/api/collect-share/{TOKEN}/desktop/verification-shot",
                params={"fp": FP, "platform": "qwen", "prompt_id": "p1"},
                content=PNG, headers={"Content-Type": "image/png"})
            assert r.status_code == 200, r.text
            body = r.json()
            assert body["ok"] is True and body["filename"].endswith(".png"), body

            r2 = client.get(
                f"/api/collect-share/{TOKEN}/desktop/verification-shot",
                params={"fp": FP})
            assert r2.status_code == 200, r2.text
            assert r2.headers["content-type"].startswith("image/png"), r2.headers
            assert r2.content.startswith(b"\x89PNG\r\n\x1a\n"), r2.content[:8]

            # 后台 <img> 无法带 Authorization：?t= 管理员 token 可预览/下载
            r3 = client.get(
                "/api/admin/collect-assign/batches/bk/verification-shot",
                params={"brand_id": "bh", "download": 1, "t": "adm-shot"})
            assert r3.status_code == 200, r3.text
            assert r3.content.startswith(b"\x89PNG\r\n\x1a\n"), r3.content[:8]
            assert "attachment" in r3.headers.get("content-disposition", ""), r3.headers

            # 未登录的 admin 请求必须 401
            r4 = client.get(
                "/api/admin/collect-assign/batches/bk/verification-shot",
                params={"brand_id": "bh"})
            assert r4.status_code == 401, r4.text

            # 其他品牌的管理员必须 403
            r4b = client.get(
                "/api/admin/collect-assign/batches/bk/verification-shot",
                params={"brand_id": "other-brand", "t": "adm-shot"})
            assert r4b.status_code == 403, r4b.text

            # 新 attempt 尚未上传新图：公开/后台都不能返回上一轮旧图
            old_file = next(collect_share.VERIFICATION_SHOT_ROOT.rglob("*.png"))
            new_started = "2026-11-12T12:00:00+08:00"
            platform_results = dict(batch.platform_results or {})
            ver = dict(platform_results["__verification__"])
            for key in ("verification_screenshot_server",
                        "verification_screenshot_uploaded_at",
                        "verification_screenshot_attempt",
                        "verification_screenshot_started_at"):
                ver.pop(key, None)
            ver["verification_attempt"] = 2
            ver["verification_started_at"] = new_started
            platform_results["__verification__"] = ver
            batch.platform_results = platform_results
            db.commit()
            r_new_empty = client.get(
                f"/api/collect-share/{TOKEN}/desktop/verification-shot",
                params={"fp": FP})
            assert r_new_empty.status_code == 404, r_new_empty.text
            r_admin_empty = client.get(
                "/api/admin/collect-assign/batches/bk/verification-shot",
                params={"brand_id": "bh", "t": "adm-shot"})
            assert r_admin_empty.status_code == 404, r_admin_empty.text

            # 上传 attempt 2 后只返回新图，旧图保留
            r_new = client.post(
                f"/api/collect-share/{TOKEN}/desktop/verification-shot",
                params={"fp": FP, "platform": "qwen", "prompt_id": "p1",
                        "attempt": 2, "started_at": new_started},
                content=PNG, headers={"Content-Type": "image/png"})
            assert r_new.status_code == 200, r_new.text
            new_file = next(
                p for p in collect_share.VERIFICATION_SHOT_ROOT.rglob("*.png")
                if "-attempt-2-" in p.name)
            r_new_get = client.get(
                f"/api/collect-share/{TOKEN}/desktop/verification-shot",
                params={"fp": FP})
            assert r_new_get.status_code == 200, r_new_get.text
            assert r_new_get.content == PNG, "必须返回 attempt 2 截图"
            assert old_file.exists(), "attempt 1 文件应保留审计"

            # 唯一截图过期：GET 先清理再查找 → 404（不是 500）
            import time
            old_time = (time.time()
                        - collect_share.VERIFICATION_SHOT_RETENTION_SECS - 3600)
            for f in collect_share.VERIFICATION_SHOT_ROOT.rglob("*"):
                if f.is_file():
                    os.utime(f, (old_time, old_time))
            r5 = client.get(
                f"/api/collect-share/{TOKEN}/desktop/verification-shot",
                params={"fp": FP})
            assert r5.status_code == 404, (r5.status_code, r5.text)
            r6 = client.get(
                "/api/admin/collect-assign/batches/bk/verification-shot",
                params={"brand_id": "bh", "t": "adm-shot"})
            assert r6.status_code == 404, (r6.status_code, r6.text)
    finally:
        auth_admin.TOKENS.pop("adm-shot", None)
        db.close()
    print("verification shot http: OK")


if __name__ == "__main__":
    main()
