"""Regression tests for quota detection and answer-activity classification."""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path
from unittest.mock import patch

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import (  # noqa: E402
    LocalCollector,
    LoginExpiredError,
    QuotaExceededError,
    SendNotDetectedError,
    AnswerTimeoutError,
)


def main() -> None:
    assert not issubclass(SendNotDetectedError, LoginExpiredError)
    with tempfile.TemporaryDirectory(prefix="answerbit-quota-test-") as tmp:
        collector = LocalCollector(tmp, lambda _msg: None, failures_root=tmp)
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True)
            page = browser.new_page()

            page.set_content(
                """
                <div>额度紧张，晚点我要休息一下了</div>
                <div style="display:none">余额不足（隐藏文本不应命中）</div>
                """
            )
            try:
                collector._check_quota(page, "测试")
            except QuotaExceededError:
                pass
            else:
                raise AssertionError("visible quota hint was not detected")

            page.set_content(
                """
                <div style="display:none">额度紧张（隐藏文本不应命中）</div>
                """
            )
            collector._check_quota(page, "测试")

            page.set_content('<div id="list"></div>')
            snap = {
                "answers": {},
                "activity": {(0, '[class*="user-message"]'): 0},
                "stop": 0,
            }
            page.locator("#list").evaluate(
                "el => el.insertAdjacentHTML('beforeend', "
                "'<div class=\"user-message\">这是用户刚发出的提问</div>')"
            )
            assert collector._activity_seen(page, {}, snap) is False

            page.set_content('<div id="answers"></div>')
            snap = {
                "answers": {},
                "activity": {(0, '[data-testid*="message"]'): 0},
                "stop": 0,
            }
            page.locator("#answers").evaluate(
                "el => el.insertAdjacentHTML('beforeend', "
                "'<div data-testid=\"message\"><article>这是新回答正文</article></div>')"
            )
            assert collector._activity_seen(page, {}, snap) is True
            browser.close()

        collector._check_captcha = lambda *_args: None
        collector._check_quota = lambda *_args: None
        collector._check_login = lambda *_args: None
        collector._stop_generating = lambda *_args: False
        collector._activity_seen = lambda *_args: False
        collector._new_answer_len = lambda *_args: 0
        clock = [0.0]
        with (
            patch("desktop.collector.time.time", side_effect=lambda: clock[0]),
            patch(
                "desktop.collector.time.sleep",
                side_effect=lambda seconds: clock.__setitem__(0, clock[0] + seconds),
            ),
        ):
            try:
                collector._wait_answer(
                    object(),
                    {"answer_start_timeout": 30},
                    120,
                    {"answers": {}, "activity": {}, "stop": 0},
                    "测试问题",
                )
            except AnswerTimeoutError:
                pass
            else:
                raise AssertionError("stalled answer did not time out")

    print("quota and stuck-answer handling: OK")


if __name__ == "__main__":
    main()
