"""Regression: completed in-memory jobs keep their real logs and failure reason."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.routers import admin  # noqa: E402


class ForbiddenDB:
    def query(self, *_args, **_kwargs):
        raise AssertionError("本进程已有的完成任务不应再次触发数据库恢复")


def main() -> None:
    old_job = dict(admin.PROMPT_RUN_JOB)
    try:
        admin.PROMPT_RUN_JOB.update(
            status="incomplete",
            brand_id="brand-a",
            batch_id="batch-a",
            log=["启动AI抓取任务（共 3 条提问）", "本条失败：平台 qwen 未配置接口地址"],
            pending_prompt_ids=["p1", "p2", "p3"],
            incomplete_reason="平台 qwen 未配置接口地址",
            single_test=False,
        )
        with patch.object(admin, "release_previous_day_ai_batches", return_value=[]):
            admin._hydrate_prompt_run_from_db(ForbiddenDB(), "brand-a")
        assert admin.PROMPT_RUN_JOB["log"] == [
            "启动AI抓取任务（共 3 条提问）",
            "本条失败：平台 qwen 未配置接口地址",
        ]
        assert admin.PROMPT_RUN_JOB["incomplete_reason"] == "平台 qwen 未配置接口地址"
        assert admin.PROMPT_RUN_JOB["batch_id"] == "batch-a"
    finally:
        admin.PROMPT_RUN_JOB.clear()
        admin.PROMPT_RUN_JOB.update(old_job)

    html = (ROOT / "admin" / "index.html").read_text(encoding="utf-8")
    assert "未完成原因：${reason}" in html
    assert "正在提交批量${label}启动请求" in html
    assert "每 8 秒自动刷新" in html
    assert "renderPrompts({ quiet: true })" in html
    assert "priorChecks" in html
    print("prompt run status/logs: OK")


if __name__ == "__main__":
    main()
