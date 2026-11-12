"""回归：验证码截图上传/预览（PNG/JPEG、5MB、服务端文件名、7 天清理）。"""

from __future__ import annotations

import asyncio
import sys
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import HTTPException  # noqa: E402
from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from datetime import timedelta  # noqa: E402
from types import SimpleNamespace  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base  # noqa: E402
from app.routers import auth_admin, collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

PNG = b"\x89PNG\r\n\x1a\n" + b"0" * 200
JPG = b"\xff\xd8\xff\xe0" + b"0" * 200


class FakeRequest:
    def __init__(self, data: bytes, content_length: int | None = None):
        self._data = data
        self.headers = {
            "content-length": str(len(data) if content_length is None else content_length)
        }

    async def body(self) -> bytes:
        return self._data

    async def stream(self):
        yield self._data


def _call_upload(token, fp, platform, prompt_id, data, db,
                 attempt=0, started_at=""):
    return asyncio.run(collect_share.desktop_verification_shot(
        token, FakeRequest(data), fp, platform, prompt_id,
        attempt=attempt, started_at=started_at, db=db))


def main() -> None:
    engine = create_engine("sqlite:///:memory:")
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    brand = m.Brand(id="brand-shot", brand_name="截图测试品牌")
    admin = m.AdminUser(
        id=1, username="admin", password_hash="x",
        is_super=True, perms=[], enabled=True)
    share = m.CollectShare(
        id="share-shot", brand_id=brand.id, token="tok-shot-test",
        prompt_ids=["p1", "p2"], note="")
    batch = m.CollectShareBatch(
        id="batch-shot", share_id=share.id, fingerprint="0123456789abcdef",
        prompt_ids=["p1", "p2"], status="running",
        platform_results={"__verification__": {
            "status": "needs_verification",
            "verification_platform": "qwen",
            "verification_prompt_id": "p1",
            "verification_attempt": 1,
            "verification_started_at": "2026-11-12T11:00:00+08:00",
        }}, log=[])
    db.add_all([brand, admin, share, batch])
    db.commit()

    # 后台 <img> 无法带 Authorization：仅 verification-shot 路径允许 ?t=<token>
    auth_admin.TOKENS["tok-admin-shot"] = {
        "id": 1, "exp": now_cn() + timedelta(days=1)}
    admin_user = auth_admin._resolve_token(SimpleNamespace(
        headers={},
        url=SimpleNamespace(
            path="/api/admin/collect-assign/batches/batch-shot/verification-shot"),
        query_params={"t": "tok-admin-shot"},
    ), db)
    assert admin_user.id == 1, admin_user
    auth_admin.TOKENS.pop("tok-admin-shot", None)

    with tempfile.TemporaryDirectory(prefix="answerbit-vshot-") as tmp:
        root = Path(tmp)
        with patch.object(collect_share, "VERIFICATION_SHOT_ROOT", root):
            def expect_409(platform, prompt_id, detail):
                try:
                    _call_upload(share.token, batch.fingerprint,
                                 platform, prompt_id, PNG, db)
                except HTTPException as exc:
                    assert exc.status_code == 409, exc
                    assert exc.detail == detail, (exc.detail, detail)
                else:
                    raise AssertionError(f"应返回 409 {detail}")

            # 0) 上传必须绑定当前验证状态/平台/问题
            saved = dict(batch.platform_results["__verification__"])
            batch.platform_results = {}
            expect_409("qwen", "p1", "no_active_verification")
            batch.platform_results["__verification__"] = {
                **saved, "status": "resolved"}
            expect_409("qwen", "p1", "no_active_verification")
            batch.platform_results["__verification__"] = dict(saved)
            expect_409("doubao", "p1", "verification_platform_mismatch")
            expect_409("qwen", "p2", "verification_prompt_mismatch")

            # 1) PNG 上传成功，服务端生成文件名并按 share/batch/fp/平台/问题归档
            old_started = "2026-11-12T11:00:00+08:00"
            res = _call_upload(
                share.token, batch.fingerprint, "qwen", "p1", PNG, db,
                attempt=1, started_at=old_started)
            assert res["ok"] is True, res
            path = next(root.rglob("*.png"))
            assert path.name in res["filename"], (path, res)
            assert "-attempt-1-" in path.name, path
            assert "share-shot/batch-shot/0123456789abcdef/qwen/p1" in path.as_posix(), path
            ver = batch.platform_results["__verification__"]
            assert ver["verification_screenshot_server"], ver
            assert ver["verification_screenshot_uploaded_at"], ver
            assert ver["verification_screenshot_attempt"] == 1, ver
            assert ver["verification_screenshot_started_at"] == old_started, ver

            # 2) 公开 GET：token + 指纹可取回当前 attempt 截图
            resp = collect_share.get_desktop_verification_shot(
                share.token, batch.fingerprint, db)
            assert Path(resp.path).exists(), resp.path
            assert Path(resp.path).name == path.name, resp.path

            # 3) 后台预览/下载地址（带品牌隔离和下载文件名）
            payload = collect_share._verification_payload(batch, share)
            assert payload["shot_url"].startswith(
                "/api/admin/collect-assign/batches/batch-shot/verification-shot"), payload
            assert "brand_id=brand-shot" in payload["shot_url"], payload
            admin_resp = collect_share.admin_verification_shot(
                batch.id, brand_id=brand.id, download=1, db=db)
            assert Path(admin_resp.path).exists(), admin_resp.path
            assert admin_resp.filename == path.name, admin_resp.filename

            # 4) attempt 隔离：新 attempt 未上传时，不能显示上一轮旧图
            def set_verification(new_ver: dict) -> None:
                platform_results = dict(batch.platform_results or {})
                platform_results["__verification__"] = new_ver
                batch.platform_results = platform_results
                db.commit()

            new_started = "2026-11-12T12:00:00+08:00"
            ver = dict(batch.platform_results["__verification__"])
            for key in ("verification_screenshot_server",
                        "verification_screenshot_uploaded_at",
                        "verification_screenshot_attempt",
                        "verification_screenshot_started_at"):
                ver.pop(key, None)
            ver["verification_attempt"] = 2
            ver["verification_started_at"] = new_started
            set_verification(ver)
            assert "shot_url" not in collect_share._verification_payload(batch, share), \
                batch.platform_results
            for getter in (
                lambda: collect_share.get_desktop_verification_shot(
                    share.token, batch.fingerprint, db),
                lambda: collect_share.admin_verification_shot(
                    batch.id, brand_id=brand.id, db=db),
            ):
                try:
                    getter()
                except HTTPException as exc:
                    assert exc.status_code == 404, exc
                else:
                    raise AssertionError("新 attempt 无截图必须 404")
            assert path.exists(), "旧 attempt 文件应保留供审计"

            # 4.1) 上传 attempt 2 后，只返回 attempt 2
            res2 = _call_upload(
                share.token, batch.fingerprint, "qwen", "p1", PNG, db,
                attempt=2, started_at=new_started)
            assert res2["attempt"] == 2, res2
            new_path = next(p for p in root.rglob("*.png")
                            if "-attempt-2-" in p.name)
            payload = collect_share._verification_payload(batch, share)
            assert payload["shot_url"], payload
            resp = collect_share.get_desktop_verification_shot(
                share.token, batch.fingerprint, db)
            assert Path(resp.path).name == new_path.name, resp.path
            assert path.exists(), "attempt 1 文件仍应保留"

            # 4.2) 旧 attempt / 过期 started_at 上传必须拒绝，不能串图
            for kwargs, detail in (
                ({"attempt": 1, "started_at": new_started},
                 "verification_attempt_mismatch"),
                ({"attempt": 2, "started_at": old_started},
                 "verification_started_at_mismatch"),
            ):
                try:
                    _call_upload(
                        share.token, batch.fingerprint, "qwen", "p1", PNG, db,
                        **kwargs)
                except HTTPException as exc:
                    assert exc.status_code == 409, exc
                    assert exc.detail == detail, (exc.detail, detail)
                else:
                    raise AssertionError(f"应返回 409 {detail}")
            assert batch.platform_results["__verification__"][
                "verification_screenshot_server"] == new_path.relative_to(root).as_posix()

            # 5) JPEG 也允许；文件名由服务端生成，客户端不能指定路径
            res3 = _call_upload(
                share.token, batch.fingerprint, "qwen", "p1", JPG, db,
                attempt=2, started_at=new_started)
            assert res3["filename"].endswith(".jpg"), res3
            assert "-attempt-2-" in res3["filename"], res3
            assert len(list(root.rglob("*.jpg"))) == 1

            # 5) 超过 5MB 拒绝
            with patch.object(collect_share, "VERIFICATION_SHOT_MAX_BYTES", 8):
                try:
                    _call_upload(share.token, batch.fingerprint, "qwen", "p1", PNG, db)
                except HTTPException as exc:
                    assert exc.status_code == 413, exc
                else:
                    raise AssertionError("超 5MB 必须拒绝")

            # 6) 非 PNG/JPEG 拒绝
            try:
                _call_upload(share.token, batch.fingerprint, "qwen", "p1", b"hello", db)
            except HTTPException as exc:
                assert exc.status_code == 415, exc
            else:
                raise AssertionError("非图片必须拒绝")

            # 7) 验证状态里的 prompt 不在本批任务里 → 400（防止脏状态）
            set_verification({
                **batch.platform_results["__verification__"],
                "verification_prompt_id": "not-in-batch",
            })
            try:
                _call_upload(
                    share.token, batch.fingerprint, "qwen", "not-in-batch", PNG, db)
            except HTTPException as exc:
                assert exc.status_code == 400, exc
            else:
                raise AssertionError("跨批次提问必须拒绝")
            set_verification({
                **batch.platform_results["__verification__"],
                "verification_prompt_id": "p1",
            })

            # 8) 7 天清理：旧文件删除，新文件保留
            old = path.parent / "old.png"
            old.write_bytes(PNG)
            old_time = time.time() - collect_share.VERIFICATION_SHOT_RETENTION_SECS - 3600
            import os
            os.utime(old, (old_time, old_time))
            removed = collect_share._cleanup_verification_shots(share.id)
            assert removed >= 1 and not old.exists(), (removed, old)
            assert path.exists(), "新截图不能被清理"

            # 9) GET 先清理再取最新：旧文件删除，新文件仍返回
            old2 = path.parent / "old2.png"
            old2.write_bytes(PNG)
            os.utime(old2, (old_time, old_time))
            resp = collect_share.get_desktop_verification_shot(
                share.token, batch.fingerprint, db)
            assert Path(resp.path).exists() and Path(resp.path) != old2, resp.path
            assert not old2.exists(), "过期截图应已删除"

            # 10) 唯一截图过期 → GET 404（不是 500），并清理空目录
            for f in root.rglob("*"):
                if f.is_file():
                    os.utime(f, (old_time, old_time))
            try:
                collect_share.get_desktop_verification_shot(
                    share.token, batch.fingerprint, db)
            except HTTPException as exc:
                assert exc.status_code == 404, exc
            else:
                raise AssertionError("过期截图必须 404")
            assert not any(f.is_file() for f in root.rglob("*")), "过期文件未清理"

            # 11) 旧元数据兼容：没有 screenshot_attempt/started_at 视为 attempt 1
            legacy = root / "legacy.png"
            legacy.write_bytes(PNG)
            legacy_rel = legacy.relative_to(root).as_posix()
            assert collect_share._shot_from_meta({
                "verification_attempt": 1,
                "verification_screenshot_server": legacy_rel,
            }) == legacy
            assert collect_share._shot_from_meta({
                "verification_attempt": 2,
                "verification_screenshot_server": legacy_rel,
            }) is None
    db.close()
    print("verification shot upload: OK")


if __name__ == "__main__":
    main()
