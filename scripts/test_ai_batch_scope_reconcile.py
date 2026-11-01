"""Regression test: stale AI batch unlocks after platforms are removed."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.routers import admin  # noqa: E402


class _Query:
    def __init__(self, model, rows):
        self.model = model
        self.rows = rows

    def filter(self, *_args, **_kwargs):
        return self

    def all(self):
        return self.rows


class _DB:
    def __init__(self, brand, prompt):
        self.brand = brand
        self.prompt = prompt

    def get(self, model, _key):
        assert model.__name__ == "Brand"
        return self.brand

    def query(self, model):
        name = getattr(model, "__name__", "")
        if not name and getattr(model, "key", "") == "code":
            name = getattr(getattr(model, "class_", None), "__name__", "")
        if name == "Prompt":
            return _Query(model, [self.prompt])
        if name == "Platform":
            return _Query(model, [("deepseek",), ("kimi",), ("qwen",)])
        if name == "BrandPlatformConfig":
            return _Query(model, [
                SimpleNamespace(platform_code="deepseek"),
                SimpleNamespace(platform_code="kimi"),
                SimpleNamespace(platform_code="qwen"),
            ])
        raise AssertionError(model)


def main() -> None:
    brand = SimpleNamespace(id="brand1")
    prompt = SimpleNamespace(id="p1", brand_id="brand1")
    batch = SimpleNamespace(
        status="incomplete",
        brand_id="brand1",
        prompt_ids=["p1"],
        completed_prompt_ids=[],
        pending_prompt_ids=["p1"],
        incomplete_reason="后台服务重启",
        finished_at=None,
    )
    with (
        patch(
            "app.collector.resolve_prompt_platforms",
            return_value=["deepseek", "kimi", "qwen", "doubao"],
        ),
        patch(
            "app.collector.successful_platforms",
            return_value={"p1": {"deepseek", "kimi", "qwen"}},
        ),
    ):
        changed = admin._reconcile_prompt_batch_scope(
            _DB(brand, prompt), batch
        )

    assert changed is True
    assert batch.completed_prompt_ids == ["p1"]
    assert batch.pending_prompt_ids == []
    assert batch.status == "done"
    assert batch.finished_at is not None
    print("AI batch scope reconcile: OK")


if __name__ == "__main__":
    main()
