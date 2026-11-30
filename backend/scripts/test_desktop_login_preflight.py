"""回归：桌面助手「开跑前登录校验」。

2026-11-23 修复的线上问题：
百度AI+ 是搜索结果页（无需登录），但开跑前校验把它当普通对话平台去打开；
本机 Chrome 代理不可达时抛 ERR_PROXY_CONNECTION_FAILED，又被误判成
「请重新登录」，导致点开始采集 → 提示重新登录 → 再点开始采集的死循环。

本测试确保：
- 搜索结果页平台不进入登录校验；
- 网络/代理不可达只跳过本批该平台，不删登录标记、不阻断其它平台；
- 真正的登录失效应清标记并拒绝开跑。
"""
from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from desktop.collector import LoginExpiredError, PlatformUnavailableError  # noqa: E402
from desktop.engine import Engine  # noqa: E402


def _engine() -> Engine:
    return Engine(tempfile.mkdtemp(prefix="ab_login_preflight_"))


def _platforms() -> list[dict]:
    return [
        {"code": "kimi", "name": "Kimi", "chat_url": "https://www.kimi.com"},
        {"code": "baidu_ai", "name": "百度AI+",
         "chat_url": "https://www.baidu.com/s?ie=utf-8&wd=百度AI"},
        {"code": "deepseek", "name": "DeepSeek",
         "chat_url": "https://chat.deepseek.com"},
    ]


def test_network_error_skips_only_that_platform() -> None:
    eng = _engine()
    calls: list[str] = []

    def fake_preflight(cfg: dict, ready_timeout: int = 12) -> None:
        calls.append(cfg["code"])
        if cfg["code"] == "kimi":
            raise PlatformUnavailableError(
                "Kimi 暂时无法访问：浏览器代理连接失败")

    eng._collector.preflight_login = fake_preflight
    skipped = eng._preflight_logins(_platforms())

    assert calls == ["kimi", "deepseek"], calls
    assert "baidu_ai" not in calls, "搜索结果页平台不应进入登录校验"
    assert "kimi" in skipped, skipped
    assert "deepseek" not in skipped, skipped
    assert not eng._collector.is_logged_in("kimi"), "网络失败不能留下/误删登录标记"
    print("  ✓ 网络不可达只跳过本批；百度AI+ 无需登录校验")


def test_login_expired_still_blocks_and_clears_flag() -> None:
    eng = _engine()
    eng._collector.mark_logged_in("kimi")
    assert eng._collector.is_logged_in("kimi")

    def fake_preflight(cfg: dict, ready_timeout: int = 12) -> None:
        raise LoginExpiredError("登录态已失效（页面处于未登录状态）")

    eng._collector.preflight_login = fake_preflight
    try:
        eng._preflight_logins([
            {"code": "kimi", "name": "Kimi", "chat_url": "https://www.kimi.com"},
        ])
    except RuntimeError as exc:
        assert "Kimi" in str(exc), exc
    else:  # pragma: no cover
        raise AssertionError("真正的登录失效应拒绝开跑")
    assert not eng._collector.is_logged_in("kimi"), "登录失效后应清除登录标记"
    print("  ✓ 真正登录失效仍拒绝开跑并清除标记")


def main() -> None:
    test_network_error_skips_only_that_platform()
    test_login_expired_still_blocks_and_clears_flag()
    print("desktop login preflight: OK")


if __name__ == "__main__":
    main()
