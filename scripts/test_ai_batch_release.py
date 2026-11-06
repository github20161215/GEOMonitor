"""Regression: release an abandoned AI batch without marking work successful."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

from fastapi import HTTPException

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.routers import admin  # noqa: E402


class Query:
    def __init__(self, batches):
        self.batches = batches

    def filter(self, *_args, **_kwargs):
        return self

    def all(self):
        return self.batches


class DB:
    def __init__(self, batches):
        self.batches = batches
        self.added = []
        self.commits = 0

    def query(self, _model):
        return Query(self.batches)

    def add(self, item):
        self.added.append(item)

    def commit(self):
        self.commits += 1


def main() -> None:
    old_job = dict(admin.PROMPT_RUN_JOB)
    try:
        batch = SimpleNamespace(
            id="batch-test",
            status="incomplete",
            pending_prompt_ids=["p1"],
            incomplete_reason="qwen 未配置",
            finished_at=None,
        )
        db = DB([batch])
        admin.PROMPT_RUN_JOB.update(
            status="incomplete",
            brand_id="brand-test",
            batch_id="batch-test",
            pending_prompt_ids=["p1"],
            incomplete_reason="qwen 未配置",
        )
        with patch.object(admin, "_brand_or_404", return_value=SimpleNamespace(id="brand-test")):
            result = admin.release_prompt_run_batches("brand-test", db=db)
        assert result["released"] == 1
        assert batch.status == "released"
        assert batch.pending_prompt_ids == []
        assert "未采渠道不视为成功" in batch.incomplete_reason
        assert admin.PROMPT_RUN_JOB["status"] == "idle"
        assert admin.PROMPT_RUN_JOB["pending_prompt_ids"] == []
        assert db.added and db.commits == 1

        admin.PROMPT_RUN_JOB.update(status="running", brand_id="brand-test")
        try:
            with patch.object(admin, "_brand_or_404", return_value=SimpleNamespace(id="brand-test")):
                admin.release_prompt_run_batches("brand-test", db=DB([]))
        except HTTPException as exc:
            assert exc.status_code == 409
        else:
            raise AssertionError("运行中的批次不能被释放")
    finally:
        admin.PROMPT_RUN_JOB.clear()
        admin.PROMPT_RUN_JOB.update(old_job)

    html = (ROOT / "admin" / "index.html").read_text(encoding="utf-8")
    assert "释放AI锁" not in html
    assert "releaseAiBatch()" not in html
    print("AI batch release: OK")


if __name__ == "__main__":
    main()
