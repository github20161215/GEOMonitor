"""Regression: clipboard reads must never block the desktop collector.

Headful Chrome shows a permission prompt for ``navigator.clipboard.readText()``
when the origin is not pre-authorized; the returned Promise stays pending until
the user answers.  Playwright's ``page.evaluate`` has no timeout, so the old
implementation could hang the collection thread forever at the first share
extraction.  ``_clipboard_text`` now races the read against a JS-side timer and
must return within a bounded time.
"""

from __future__ import annotations

import sys
import tempfile
import time
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "desktop"))

from collector import LocalCollector  # noqa: E402

PENDING = """() => {
    Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: { readText: () => new Promise(() => {}) },
    });
}"""

RESOLVED = """() => {
    Object.defineProperty(navigator, 'clipboard', {
        configurable: true,
        value: { readText: () => Promise.resolve('https://example.com/share/abc') },
    });
}"""


def main() -> None:
    with tempfile.TemporaryDirectory() as profiles:
        collector = LocalCollector(profiles, lambda msg: None)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()
            page.set_content("<html><body>clipboard test</body></html>")

            page.evaluate(PENDING)
            started = time.time()
            value = collector._clipboard_text(page, timeout_ms=800)
            elapsed = time.time() - started
            assert value == "", repr(value)
            assert elapsed < 4.0, f"clipboard read blocked for {elapsed:.2f}s"
            print(f"pending clipboard: OK ({elapsed:.2f}s)")

            page.evaluate(PENDING)
            started = time.time()
            share = collector._extract_share_url(page, {}, "")
            elapsed = time.time() - started
            assert share == "", repr(share)
            assert elapsed < 6.0, f"share extraction blocked for {elapsed:.2f}s"
            print(f"share extraction with pending clipboard: OK ({elapsed:.2f}s)")

            page.evaluate(RESOLVED)
            value = collector._clipboard_text(page, timeout_ms=800)
            assert value == "https://example.com/share/abc", repr(value)
            print("resolved clipboard: OK")

            browser.close()


if __name__ == "__main__":
    main()
