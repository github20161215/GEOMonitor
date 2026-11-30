"""回归：桌面助手人工验证的「窗口置前」与「提醒线程」生命周期。

2026-11-23 用户反馈：千问触发风控后 5 分钟自动超时，没看到验证窗口。
本测试不弹任何真实窗口/通知，用 monkeypatch 验证：
- 检测到验证时，先置前采集助手窗口，再置前该平台的浏览器窗口；
- 浏览器窗口找不到时不影响助手窗口置前；
- 提醒线程在验证结束（超时/通过）后能正常退出，不残留。
"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from desktop.engine import Engine  # noqa: E402


class _FakePage:
    def bring_to_front(self) -> None:
        pass


def _engine() -> Engine:
    eng = Engine(tempfile.mkdtemp(prefix="ab_verify_focus_"))
    eng._notify_verification = lambda *a, **k: None
    eng._save_verification_shot = lambda *a, **k: ""
    eng._sync_verification_remote = lambda *a, **k: None
    eng._upload_verification_shot = lambda *a, **k: None
    eng._persist_verification = lambda: None
    eng._platforms = [{"code": "qwen", "name": "千问"}]
    eng._batch = {"id": "test-batch"}
    return eng


def test_focus_order() -> None:
    eng = _engine()
    calls: list[str] = []

    def fake_focus(profile: str) -> bool:
        calls.append(os.path.normcase(profile))
        return True

    eng._focus_windows_for_profile = fake_focus
    eng._verification = {"verification_platform": "qwen"}
    eng._safe_bring_front(_FakePage())
    expected = [
        os.path.normcase(os.path.join(eng.app_dir, "window_profile")),
        os.path.normcase(eng._collector.profile_dir("qwen")),
    ]
    assert calls == expected, calls
    print("  ✓ 先置前助手窗口，再置前千问浏览器窗口")


def test_browser_missing_still_focuses_app() -> None:
    eng = _engine()
    calls: list[str] = []
    browser = os.path.normcase(eng._collector.profile_dir("qwen"))

    def fake_focus(profile: str) -> bool:
        norm = os.path.normcase(profile)
        calls.append(norm)
        return norm != browser  # 浏览器窗口不存在

    eng._focus_windows_for_profile = fake_focus
    eng._verification = {"verification_platform": "qwen"}
    eng._safe_bring_front(_FakePage())
    assert os.path.normcase(os.path.join(eng.app_dir, "window_profile")) in calls
    print("  ✓ 浏览器窗口缺失时仍置前助手窗口")


def test_reminder_thread_exits_on_timeout() -> None:
    eng = _engine()
    eng._safe_bring_front = lambda *a, **k: None
    eng._collector._captcha_hit = lambda page: "「测试风控」"
    started = time.time()
    outcome = eng._captcha_wait(
        platform_code="qwen", prompt_id="p1", query="q",
        phase="waiting_answer", reason="「测试风控」",
        page=_FakePage(), sel={}, timeout=2,
    )
    assert outcome == "timeout", outcome
    assert eng._verification == {}, "验证结束后必须清空验证状态"
    assert time.time() - started < 6, "提醒线程不能拖住验证流程"
    print("  ✓ 验证超时后清理状态，提醒线程正常退出")


def test_reminder_thread_exits_on_verified() -> None:
    eng = _engine()
    eng._safe_bring_front = lambda *a, **k: None
    eng._collector._captcha_hit = lambda page: ""
    eng._verification_page_ok = lambda page, sel: (True, "")
    outcome = eng._captcha_wait(
        platform_code="qwen", prompt_id="p1", query="q",
        phase="waiting_answer", reason="「测试风控」",
        page=_FakePage(), sel={}, timeout=5,
    )
    assert outcome == "verified", outcome
    assert eng._verification == {}
    print("  ✓ 验证通过后清理状态，提醒线程正常退出")


def main() -> None:
    test_focus_order()
    test_browser_missing_still_focuses_app()
    test_reminder_thread_exits_on_timeout()
    test_reminder_thread_exits_on_verified()
    print("desktop verification focus: OK")


if __name__ == "__main__":
    main()
