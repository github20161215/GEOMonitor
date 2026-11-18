"""回归：Host Agent 只接受公开分享链接，避免 E_PLATFORM_MISMATCH 卡死。

覆盖：
- /share/、/thread/、/s/ 公开路径通过；
- DeepSeek /chat/ 等私有路径被拒绝；
- grab_share_link 对私有链接返回空，对公开链接返回 URL。
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import farm_host_agent as agent_mod  # noqa: E402


def make_agent():
    args = SimpleNamespace(
        server="https://geo.zs-sy.com/geomonitor", device_id="d1",
        token="", host_token="", share_token="t", serial="SER-URL",
        appium="http://127.0.0.1:4723", execute=True, apk_dir="",
        interval=3, system_port=8200, mjpeg_port=9200,
        webkit_port=10200, log_fn=lambda m: None,
        stop_event=threading.Event(),
    )
    return agent_mod.HostAgent(args)


def main() -> None:
    cases = [
        ("deepseek", "https://chat.deepseek.com/share/abc", True),
        ("deepseek", "https://chat.deepseek.com/chat/abc", False),
        ("deepseek", "https://chat.deepseek.com/a/chat/s/abc", False),
        ("doubao", "https://www.doubao.com/thread/abc", True),
        ("doubao", "https://www.doubao.com/chat/abc", False),
        ("qwen", "https://www.qianwen.com/share/abc", True),
        ("qwen", "https://www.qianwen.com/chat/abc", False),
        ("kimi", "https://www.kimi.com/share/abc", True),
        ("kimi", "https://www.kimi.com/chat/abc", False),
        ("yuanbao", "https://yuanbao.tencent.com/s/abc", True),
        ("yuanbao", "https://yuanbao.tencent.com/chat/abc", False),
    ]
    for platform, url, expected in cases:
        got = agent_mod.HostAgent._link_is_public_share(platform, url)
        assert got is expected, (platform, url, got, expected)

    agent = make_agent()
    agent.read_clipboard = lambda: "https://chat.deepseek.com/chat/private"
    assert agent.grab_share_link("deepseek", attempts=1) == ""
    agent.read_clipboard = lambda: "https://chat.deepseek.com/share/public"
    assert agent.grab_share_link("deepseek", attempts=1) == \
        "https://chat.deepseek.com/share/public"
    print("host agent share url: OK")


if __name__ == "__main__":
    main()
