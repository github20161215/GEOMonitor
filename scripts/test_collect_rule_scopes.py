"""Regression: the collection rule contains only the five allowed items."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.collect_rules import COLLECT_RULES  # noqa: E402


def main() -> None:
    titles = [x["title"] for x in COLLECT_RULES]
    assert titles == ["问答", "分享链接", "信源", "标题", "平台"], titles
    assert len(COLLECT_RULES) == 5
    print("collection rule scopes: OK")


if __name__ == "__main__":
    main()
