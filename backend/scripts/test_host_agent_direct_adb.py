"""回归：Host Agent ADB 兜底提取正文（uiautomator dump）。

之前 `_direct_payload_from_adb` 把 `run()` 的 2 个返回值解包成 3 个，
真机执行时抛 `not enough values to unpack (expected 3, got 2)`。
本测试用假 adb 输出覆盖该路径。

运行：python backend/scripts/test_host_agent_direct_adb.py
"""
from __future__ import annotations

import sys
import threading
from types import SimpleNamespace
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import farm_host_agent as agent_mod  # noqa: E402

XML = """<hierarchy>
  <node text="这是 DeepSeek 的回答正文" bounds="[10,100][500,160]" />
  <node text="https://example.com/article/1" bounds="[10,200][500,260]" />
  <node text="发送" bounds="[10,300][100,360]" />
</hierarchy>"""


def main() -> None:
    calls: list[list[str]] = []

    def fake_run(cmd, timeout=30):
        calls.append(list(cmd))
        if "uiautomator" in cmd:
            return 0, ""
        if cmd[-1] == "/sdcard/answerbit-direct.xml":
            return 0, XML
        return 0, ""

    original = agent_mod.run
    agent_mod.run = fake_run
    try:
        args = SimpleNamespace(
            server="https://geo.zs-sy.com/geomonitor", device_id="d1",
            token="", host_token="", share_token="t", serial="SER-X",
            appium="http://127.0.0.1:4723", execute=True, apk_dir="",
            interval=3, system_port=8200, mjpeg_port=9200,
            webkit_port=10200, log_fn=lambda m: None,
            stop_event=threading.Event(),
        )
        agent = agent_mod.HostAgent(args)
        payload = agent._direct_payload_from_adb("问题")
        assert "DeepSeek" in payload["answer_text"], payload
        assert "https://example.com/article/1" in payload["citations"], payload
        assert "发送" not in payload["answer_text"], payload
        assert len(calls) == 2, calls
    finally:
        agent_mod.run = original
    print("host agent direct adb: OK")


if __name__ == "__main__":
    main()
