"""Regression test: removing a platform can complete an existing batch."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.routers import collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


class _Query:
    def __init__(self, rows):
        self.rows = rows

    def filter(self, *_args, **_kwargs):
        return self

    def all(self):
        return self.rows


class _DB:
    def __init__(self, brand, prompts):
        self.brand = brand
        self.prompts = prompts

    def get(self, model, _key):
        if model.__name__ == "Brand":
            return self.brand
        raise AssertionError(model)

    def query(self, model):
        if model.__name__ == "Prompt":
            return _Query(self.prompts)
        raise AssertionError(model)


def main() -> None:
    prompt = SimpleNamespace(id="p1", brand_id="brand1")
    brand = SimpleNamespace(id="brand1")
    batch = SimpleNamespace(
        status="incomplete",
        prompt_ids=["p1"],
        prompt_results={"p1": "failed"},
        platform_results={
            "p1": {"doubao": {"status": "failed", "error": "额度不足"}}
        },
        log=[],
        done_at=None,
    )
    share = SimpleNamespace(brand_id="brand1")
    db = _DB(brand, [prompt])
    with (
        patch.object(
            collect_share, "_required_platforms",
            return_value=[{"code": "deepseek"}, {"code": "kimi"}],
        ),
        patch(
            "app.collector.resolve_prompt_platforms",
            return_value=["deepseek", "kimi", "doubao"],
        ),
        patch(
            "app.collector.successful_platforms",
            return_value={"p1": {"deepseek", "kimi"}},
        ),
    ):
        changed = collect_share._reconcile_batch_completion(db, share, batch)

    assert changed is True
    assert batch.prompt_results["p1"] == "success"
    assert batch.status == "done"
    assert batch.done_at is not None
    assert isinstance(batch.done_at, type(now_cn()))
    print("platform scope reconcile: OK")


if __name__ == "__main__":
    main()
