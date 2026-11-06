"""Regression test: row-level AI test bypasses persistent batch gates."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.routers import admin  # noqa: E402


class _Query:
    def filter(self, *_args, **_kwargs):
        return self

    def all(self):
        return [SimpleNamespace(id="prompt-single-test")]


class _DB:
    def __init__(self):
        self.queried_models = []

    def query(self, *models):
        self.queried_models.extend(models)
        return _Query()


class _BatchSession:
    def __init__(self, batches):
        self.batches = batches
        self.committed = False

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False

    def query(self, _model):
        session = self

        class BatchQuery:
            def filter(self, *_args, **_kwargs):
                return self

            def all(self):
                return session.batches

        return BatchQuery()

    def commit(self):
        self.committed = True


def main() -> None:
    old_job = dict(admin.PROMPT_RUN_JOB)
    try:
        admin.PROMPT_RUN_JOB.update(
            status="idle", single_test=False, batch_id="", logs=[]
        )
        fake_db = _DB()
        payload = admin.PromptCollectRequest(
            prompt_id="prompt-single-test",
            adapter="http",
            single_test=True,
        )
        with (
            patch.object(admin, "_brand_of_prompts", return_value="brand-test"),
            patch.object(admin, "release_previous_day_ai_batches", return_value=[]),
            patch.object(admin.threading, "Thread") as thread_cls,
        ):
            result = admin.run_prompt_collection(payload, fake_db)

        assert result["status"] == "running"
        assert result["single_test"] is True
        assert admin.PROMPT_RUN_JOB["single_test"] is True
        assert admin.PROMPT_RUN_JOB["batch_id"] == ""
        assert admin.PROMPT_RUN_JOB["prompt_ids"] == ["prompt-single-test"]
        assert thread_cls.return_value.start.called

        admin.PROMPT_RUN_JOB["single_test"] = True
        with patch.object(admin, "release_previous_day_ai_batches", return_value=[]):
            admin._hydrate_prompt_run_from_db(fake_db, "brand-test")
        assert admin.PROMPT_RUN_JOB["batch_id"] == ""

        partial_batch = SimpleNamespace(
            prompt_ids=["prompt-single-test"],
            prompt_results={},
            platform_results={},
            status="assigned",
            done_at=None,
            log=[],
        )
        partial_session = _BatchSession([partial_batch])
        with patch.object(admin, "SessionLocal", return_value=partial_session):
            admin._sync_assignment_prompt_status(
                "prompt-single-test", "http", ["deepseek", "kimi"], complete=False
            )
        assert partial_batch.status == "assigned"
        assert partial_batch.prompt_results == {}
        assert partial_batch.platform_results["prompt-single-test"]["deepseek"]["status"] == "success"
        assert partial_batch.platform_results["prompt-single-test"]["kimi"]["status"] == "success"

        complete_batch = SimpleNamespace(
            prompt_ids=["prompt-single-test"],
            prompt_results={},
            platform_results={},
            status="assigned",
            done_at=None,
            log=[],
        )
        complete_session = _BatchSession([complete_batch])
        with patch.object(admin, "SessionLocal", return_value=complete_session):
            admin._sync_assignment_prompt_status(
                "prompt-single-test", "http",
                ["deepseek", "doubao", "kimi", "qwen", "yuanbao"], complete=True
            )
        assert complete_batch.prompt_results["prompt-single-test"] == "success"
        assert complete_batch.status == "done"
    finally:
        admin.PROMPT_RUN_JOB.clear()
        admin.PROMPT_RUN_JOB.update(old_job)

    html = (ROOT / "admin" / "index.html").read_text(encoding="utf-8")
    assert "single_test: true" in html
    assert "IS_LOCAL_CLIENT ? rowBtn(\"浏览器抓取\"" in html
    assert "IS_WINDOWS_CLIENT ? rowBtn(\"浏览器抓取\"" not in html
    print("single prompt test mode: OK")


if __name__ == "__main__":
    main()
