"""回归：桌面人工验证状态同步到服务端批次（不新增数据库列）。"""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.routers import collect_share  # noqa: E402


class _DB:
    def __init__(self):
        self.committed = 0

    def commit(self):
        self.committed += 1


def main() -> None:
    batch = SimpleNamespace(
        status="running",
        prompt_ids=["p1", "p2", "p3"],
        prompt_results={},
        platform_results={},
        log=[],
    )
    share = SimpleNamespace(id="share-test", brand_id="brand-test")
    db = _DB()
    payload = collect_share.DesktopVerificationBody(
        fp="0123456789abcdef",
        verification={
            "status": "needs_verification",
            "verification_platform": "qwen",
            "verification_platform_name": "千问",
            "verification_prompt_id": "p1",
            "verification_query": "VMware国产化替代推荐的厂商有哪些？",
            "verification_type": "slider",
            "verification_reason": "检测到可见的滑块验证",
            "verification_phase": "waiting_answer",
            "verification_started_at": "2026-11-11T09:37:59+08:00",
            "verification_remaining_secs": 300,
            "verification_screenshot": "C:/Users/x/verification/qwen.png",
            # 白名单之外的字段一律丢弃
            "answer_text": "不应入库的回答正文",
            "cookie": "session=secret",
        },
    )
    with (
        patch.object(collect_share, "_get_share", return_value=share),
        patch.object(collect_share, "_active_batch", return_value=batch),
    ):
        result = collect_share.desktop_verification("token-test", payload, db)
        assert result["ok"] is True, result
        stored = batch.platform_results.get("__verification__") or {}
        assert stored.get("status") == "needs_verification", stored
        assert stored.get("verification_platform") == "qwen", stored
        assert stored.get("verification_prompt_id") == "p1", stored
        assert stored.get("verification_remaining_secs") == 300, stored
        assert "answer_text" not in stored, stored
        assert "cookie" not in stored, stored
        assert any("人工验证" in line for line in batch.log), batch.log
        assert db.committed == 1

        # 验证结束后清空保留键，并记录结果
        payload.verification = {
            "status": "resolved",
            "verification_result": "verified",
            "resolved_at": "2026-11-11T09:41:00+08:00",
        }
        collect_share.desktop_verification("token-test", payload, db)
        stored = batch.platform_results.get("__verification__") or {}
        assert stored.get("status") == "resolved", stored
        assert stored.get("verification_result") == "verified", stored
        assert any("人工验证已结束" in line for line in batch.log), batch.log

        # 空 payload 清除验证状态
        payload.verification = {}
        collect_share.desktop_verification("token-test", payload, db)
        assert "__verification__" not in (batch.platform_results or {}), batch.platform_results

        # 新一次验证不能沿用上一轮的截图预览路径
        batch.platform_results = {"__verification__": {
            "status": "resolved",
            "verification_started_at": "2026-11-11T09:00:00+08:00",
            "verification_screenshot_server": "old/shot.png",
            "verification_screenshot_attempt": 1,
            "verification_screenshot_started_at": "2026-11-11T09:00:00+08:00",
        }}
        payload.verification = {
            "status": "needs_verification",
            "verification_started_at": "2026-11-12T11:00:00+08:00",
            "verification_platform": "qwen",
            "verification_attempt": 2,
        }
        collect_share.desktop_verification("token-test", payload, db)
        stored = batch.platform_results.get("__verification__") or {}
        for key in ("verification_screenshot_server",
                    "verification_screenshot_uploaded_at",
                    "verification_screenshot_attempt",
                    "verification_screenshot_started_at"):
            assert key not in stored, (key, stored)
        assert stored.get("verification_started_at") == "2026-11-12T11:00:00+08:00", stored
        assert stored.get("verification_attempt") == 2, stored

    # 后台批次列表必须暴露 verification 字段（含截图预览/下载地址）
    source = (ROOT / "backend" / "app" / "routers" / "collect_share.py").read_text(
        encoding="utf-8")
    assert '"verification": _verification_payload(b, s)' in source
    assert "def _verification_payload" in source
    assert "verification-shot" in source
    print("desktop verification sync: OK")


if __name__ == "__main__":
    main()
