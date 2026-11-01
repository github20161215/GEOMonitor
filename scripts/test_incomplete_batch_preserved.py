"""Regression test: failed/partial batches must remain active for retry."""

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
        self.committed = False

    def commit(self):
        self.committed = True


def main() -> None:
    batch = SimpleNamespace(
        status="assigned",
        done_at=None,
        prompt_ids=["p1", "p2", "p3"],
        prompt_results={"p1": "success", "p2": "failed", "p3": "failed"},
        log=[],
    )
    share = SimpleNamespace(id="share-test", brand_id="brand-test")
    db = _DB()
    payload = collect_share.DesktopFinishBody(
        fp="0123456789abcdef", run_id="run-test"
    )
    with (
        patch.object(collect_share, "_get_share", return_value=share),
        patch.object(collect_share, "_active_batch", return_value=batch),
        patch("app.recompute.run", return_value=None),
    ):
        result = collect_share.desktop_finish("token-test", payload, db)

    assert result["status"] == "incomplete"
    assert result["pending"] == 2
    assert batch.status == "incomplete"
    assert batch.done_at is None
    assert db.committed
    assert any("必须补采成功" in line for line in batch.log)

    source = (ROOT / "desktop" / "engine.py").read_text(encoding="utf-8")
    assert 'elif has_pending:' in source
    assert 'self._status = "incomplete"' in source
    print("incomplete batch preservation: OK")


if __name__ == "__main__":
    main()
