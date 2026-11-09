"""Regression: DemoAdapter must not crash after MAX_CITATIONS became 200.

The demo pool only has 5 domains; random.sample(k) requires k <= 5.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.collector import DemoAdapter, MAX_DEMO_CITATIONS  # noqa: E402


def main() -> None:
    adapter = DemoAdapter(seed=1)
    for _ in range(100):
        cites = adapter._fake_citations()
        assert 1 <= len(cites) <= MAX_DEMO_CITATIONS, len(cites)
    print("demo citations: OK")


if __name__ == "__main__":
    main()
