"""回归：桌面助手通过 ADB 深链自动触发 Helper 绑定（无需手机扫码）。

覆盖：
- 生成绑定码后自动对目标串号执行 answerbit://enroll 深链；
- Helper 返回绑定成功后，Host 直接进入运行状态；
- Helper 未安装时退回二维码，不会阻塞；
- 深链里带正确的 code 和 server。

运行：python backend/scripts/test_desktop_auto_enroll.py
"""
from __future__ import annotations

import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from desktop import android_host  # noqa: E402

PNG = "data:image/png;base64,AAAA"
LINK = "https://geo.zs-sy.com/geomonitor/app/collect.html?token=abcdefgh"
ENROLL_URL = ("https://geo.zs-sy.com/geomonitor/app/helper-enroll"
              "?code=ABC123")


class FakeCompleted:
    def __init__(self, returncode=0, stdout="", stderr=""):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


def install_fake_run(helper_installed: bool, commands: list[str]):
    def fake_run(cmd, **kwargs):
        text = " ".join(str(x) for x in cmd) if isinstance(cmd, (list, tuple)) else str(cmd)
        commands.append(text)
        if "pm list packages com.answerbit.helper" in text:
            return FakeCompleted(
                0, "package:com.answerbit.helper\n" if helper_installed else "")
        if "android.intent.action.VIEW" in text:
            return FakeCompleted(0, "Status: ok\nActivity: com.answerbit.helper/.MainActivity\n")
        return FakeCompleted(0, "")
    return fake_run


def run_case(helper_installed: bool):
    started = threading.Event()
    agent_args: dict = {}
    commands: list[str] = []

    class FakeAgent:
        def __init__(self, args):
            agent_args.update(vars(args))

        def run_forever(self):
            started.set()
            while not agent_args["stop_event"].wait(0.1):
                pass

        def stop(self):
            agent_args["stop_event"].set()

    calls = {"status": 0}

    def fake_api(method, path, body=None, timeout=30):
        if "enrollment-code" in path:
            return {"qr_png": PNG, "enrollment_url": ENROLL_URL}
        calls["status"] += 1
        if calls["status"] == 1:
            return {"status": "WAITING_ENROLLMENT", "device": None}
        return {
            "status": "ENROLLED",
            "device": {"device_id": "dev-auto", "device_name": "Honor",
                       "adb_serial": "SER-A",
                       "last_seen": time.strftime("%Y-%m-%dT%H:%M:%S")},
            "batch": {"id": "batch-auto",
                      "progress": {"completed": 0, "total": 15},
                      "summary": {"total": 15, "pending": 15,
                                  "finished": False}},
            "slots": [{"slot_id": "serial:SER-A", "device_id": "dev-auto",
                       "qr_active": False}],
        }

    original_run = android_host.subprocess.run
    original_agent = android_host.load_agent_class
    android_host.subprocess.run = install_fake_run(helper_installed, commands)
    android_host.load_agent_class = lambda: FakeAgent
    host = android_host.AndroidHost(
        tempfile.mkdtemp(prefix="ab_auto_enroll_"), serial="SER-A")
    host._preflight_ready = True
    host._server_api = fake_api
    host._ensure_appium = lambda stop_event: None
    try:
        host.start(LINK)
        deadline = time.time() + 10
        while time.time() < deadline and not started.is_set():
            time.sleep(0.05)
        state = host.state()
        host.stop(wait=True)
        return state, agent_args, commands, started.is_set()
    finally:
        android_host.subprocess.run = original_run
        android_host.load_agent_class = original_agent


def main() -> None:
    # Helper 已安装：自动深链绑定，直接启动 Host Agent
    state, agent_args, commands, started = run_case(helper_installed=True)
    assert started, state
    assert state["auto_enroll"] is True, state
    assert state["device_id"] == "dev-auto", state
    assert any("answerbit://enroll?code=ABC123" in c for c in commands), commands
    assert any("server=https%3A%2F%2Fgeo.zs-sy.com%2Fgeomonitor" in c
               for c in commands), commands
    assert any("SER-A" in c for c in commands), commands
    assert agent_args["serial"] == "SER-A", agent_args
    print("auto enroll (helper installed): OK")

    # Helper 未安装：不执行深链，返回 False（调用方回退二维码）
    commands2: list[str] = []
    original_run = android_host.subprocess.run
    android_host.subprocess.run = install_fake_run(False, commands2)
    try:
        host = android_host.AndroidHost(
            tempfile.mkdtemp(prefix="ab_auto_missing_"), serial="SER-B")
        host.base = "https://geo.zs-sy.com/geomonitor"
        ok = host._trigger_helper_enroll(ENROLL_URL)
        assert ok is False
        assert not any("android.intent.action.VIEW" in c for c in commands2), commands2
    finally:
        android_host.subprocess.run = original_run
    print("auto enroll (helper missing): OK")


if __name__ == "__main__":
    main()
