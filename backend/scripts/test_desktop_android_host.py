"""回归：桌面助手托管安卓采集（不启动真实 Appium/手机）。

验证 AndroidHost 能从分享链接申请二维码、等新设备扫码、拿设备串号，
并把分享 token 传给 Host Agent。覆盖：
- 全新分享：没有旧设备，扫码后直接开始；
- 重新绑定：分享里已有旧设备，必须等新设备出现，不能拿旧设备提前启动。
"""
from __future__ import annotations

import sys
import tempfile
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from desktop import android_host  # noqa: E402

QR = {
    "qr_png": "data:image/png;base64,AAAA",
    "enrollment_url": "https://geo.zs-sy.com/app/helper-enroll?code=x",
}


def run_case(baseline_id: str, poll_ids: list[str]):
    started = threading.Event()
    agent_args: dict = {}

    class FakeAgent:
        def __init__(self, args):
            agent_args.update(vars(args))

        def run_forever(self):
            started.set()

        def stop(self):
            pass

    host = android_host.AndroidHost(tempfile.mkdtemp(prefix="ab_android_"))
    # 产品 UI 只有在环境预检 READY 后才允许 start；测试直接模拟 READY。
    host._preflight_ready = True
    android_host.load_agent_class = lambda: FakeAgent
    host._ensure_appium = lambda stop_event: None
    calls = {"status": 0, "qr": 0}

    def fake_api(method, path, body=None, timeout=30):
        if "enrollment-code" in path:
            calls["qr"] += 1
            return dict(QR)
        calls["status"] += 1
        if calls["status"] == 1:
            return {
                "status": "WAITING_ENROLLMENT",
                "device": ({"device_id": baseline_id} if baseline_id else None),
            }
        idx = min(calls["status"] - 2, len(poll_ids) - 1)
        return {
            "status": "READY",
            "device": {"device_id": poll_ids[idx], "device_name": "HONOR",
                       "adb_serial": "SER123"},
            "batch": {"progress": {"completed": 0, "total": 1}},
        }

    host._server_api = fake_api
    state = host.start(
        "https://geo.zs-sy.com/geomonitor/app/collect.html?token=abcdefgh")
    assert state["phase"] in ("qr", "waiting_scan", "starting", "running"), state

    deadline = time.time() + 10
    while time.time() < deadline and not started.is_set():
        time.sleep(0.05)
    assert started.is_set(), host.state()
    assert calls["qr"] >= 1, "扫码前应调用 enrollment-code 申请二维码"
    state = host.state()
    host.stop(wait=True)
    return state, agent_args


class FakePreflight:
    """只关心 Appium 安装/Server 两个检测项。"""

    def __init__(self, installed: bool, server_ok: bool):
        self.installed = installed
        self.server_ok = server_ok
        self.starts = 0
        self.checks = 0

    def check_all(self, log):
        self.checks += 1
        return [
            {"key": "appium", "name": "Appium 2", "ok": self.installed,
             "detail": "", "fixable": True, "required": True},
            {"key": "appium_server", "name": "Appium Server", "ok": self.server_ok,
             "detail": "" if self.server_ok else "未运行", "fixable": True,
             "required": True},
        ]

    def start_appium(self, log):
        self.starts += 1
        if self.installed:
            self.server_ok = True


def check_auto_appium() -> None:
    # Appium 已安装、Server 未运行：检测阶段自动拉起，复检后 READY。
    host = android_host.AndroidHost(tempfile.mkdtemp(prefix="ab_android_"))
    host.preflight = FakePreflight(installed=True, server_ok=False)
    host._preflight_worker()
    assert host._preflight_ready, host.state()
    assert host.preflight.starts == 1, host.preflight.starts
    assert host.preflight.checks == 2, host.preflight.checks
    assert all(i["ok"] for i in host._preflight_items), host._preflight_items

    # Appium 未安装：不要盲目启动，仍按缺失项提示一键安装。
    host2 = android_host.AndroidHost(tempfile.mkdtemp(prefix="ab_android_"))
    host2.preflight = FakePreflight(installed=False, server_ok=False)
    host2._preflight_worker()
    assert not host2._preflight_ready, host2.state()
    assert host2.preflight.starts == 0, host2.preflight.starts

    # Server 已就绪：不重复启动，也不额外复检。
    host3 = android_host.AndroidHost(tempfile.mkdtemp(prefix="ab_android_"))
    host3.preflight = FakePreflight(installed=True, server_ok=True)
    host3._preflight_worker()
    assert host3._preflight_ready, host3.state()
    assert host3.preflight.starts == 0, host3.preflight.starts
    assert host3.preflight.checks == 1, host3.preflight.checks


def main() -> None:
    check_auto_appium()

    # 环境未 READY 时必须拒绝启动
    not_ready = android_host.AndroidHost(tempfile.mkdtemp(prefix="ab_android_"))
    try:
        not_ready.start(
            "https://geo.zs-sy.com/geomonitor/app/collect.html?token=abcdefgh")
    except ValueError as exc:
        assert "环境检测" in str(exc), exc
    else:
        raise AssertionError("环境未 READY 时 AndroidHost.start 不应启动")

    # 全新分享
    state, agent_args = run_case("", ["dev-new"])
    assert state["device_id"] == "dev-new", state
    assert state["serial"] == "SER123", state
    # 扫码成功后二维码应清空，避免用户误以为还在等待扫码。
    assert state["qr_png"] == "", state
    assert agent_args["share_token"] == "abcdefgh", agent_args
    assert agent_args["server"] == "https://geo.zs-sy.com/geomonitor", agent_args
    assert agent_args["execute"] is True, agent_args

    # 重新绑定：旧设备先返回，必须忽略；新设备出现后才启动
    state, agent_args = run_case("dev-old", ["dev-old", "dev-new"])
    assert state["device_id"] == "dev-new", state
    assert agent_args["share_token"] == "abcdefgh", agent_args

    print("desktop android host: OK")


if __name__ == "__main__":
    main()
