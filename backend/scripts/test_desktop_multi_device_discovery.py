"""桌面助手多手机发现 / 独立执行回归（不依赖真实手机/Appium）。

覆盖：
- adb devices 返回 3 台手机 → 3 张设备卡片；
- 同串号重复扫描复用原 AndroidHost，不重复创建；
- 某台离线后保留卡片，其他手机在线状态不受影响；
- 每台手机独立 preflight/线程/停止开关；
- 三台同时启动时端口（systemPort/mjpeg/webkit）互不冲突；
- 停止 A 不影响 B/C 继续运行。

运行：python backend/scripts/test_desktop_multi_device_discovery.py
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

SERIALS = ["SER-A", "SER-B", "SER-C"]


class FakeAgent:
    def __init__(self, args):
        self.args = args
        self.started = threading.Event()
        self.stopped = False

    def run_forever(self):
        self.started.set()
        while not self.args.stop_event.wait(0.1):
            pass

    def stop(self):
        self.stopped = True
        self.args.stop_event.set()


def fake_host_api(serial: str, state: dict):
    """每台手机独立的状态接口：首轮没有设备，申请二维码后出现本机设备。"""
    def call(method, path, body=None, timeout=30):
        state["calls"] += 1
        if "enrollment-code" in path:
            return {"qr_png": f"data:image/png;base64,{serial}",
                    "enrollment_url": f"https://x/app/helper-enroll?code={serial}"}
        if state["calls"] == 1:
            return {"status": "WAITING_ENROLLMENT", "device": None}
        now = time.strftime("%Y-%m-%dT%H:%M:%S")
        return {
            "status": "ENROLLED",
            "device": {"device_id": f"dev-{serial}", "device_name": f"手机 {serial}",
                       "adb_serial": serial, "last_seen": now},
            "batch": {"id": f"batch-{serial}",
                      "progress": {"completed": 0, "total": 15},
                      "summary": {"total": 15, "pending": 15,
                                  "finished": False}},
            "slots": [{"slot_id": f"serial:{serial}", "device_id": f"dev-{serial}",
                       "qr_active": False}],
        }
    return call


def main() -> None:
    online = list(SERIALS)
    android_host.adb_serials = lambda: list(online)
    android_host.adb_model = lambda serial: f"Model-{serial}"

    manager = android_host.AndroidHostManager(tempfile.mkdtemp(prefix="ab_multi_"))
    state = manager.state()
    assert state["device_count"] == 3, state
    assert [d["serial"] for d in state["devices"]] == SERIALS, state["devices"]
    assert all(d["online"] for d in state["devices"]), state["devices"]
    assert [d["name"] for d in state["devices"]] == [
        "Model-SER-A", "Model-SER-B", "Model-SER-C"]

    # 同串号重复扫描：复用原对象
    hosts = {s: manager.host(s) for s in SERIALS}
    manager.scan()
    assert all(manager.host(s) is hosts[s] for s in SERIALS)

    # 断线保留卡片，其他手机不受影响
    online.remove("SER-B")
    state = manager.scan()
    by_serial = {d["serial"]: d for d in state["devices"]}
    assert set(by_serial) == set(SERIALS), by_serial
    assert by_serial["SER-A"]["online"] and by_serial["SER-C"]["online"]
    assert not by_serial["SER-B"]["online"], by_serial["SER-B"]
    online.append("SER-B")
    state = manager.scan()
    assert all(d["online"] for d in state["devices"]), state["devices"]

    # 环境检测结果按设备保存，不是全局 ready
    for serial, ready in (("SER-A", True), ("SER-B", False), ("SER-C", True)):
        host = manager.host(serial)
        host._preflight_items = [{
            "key": "device", "name": "手机 ADB 连接", "ok": ready,
            "detail": f"已连接 {serial}" if ready else "缺少 Appium Settings",
            "fixable": True, "required": True,
        }]
        host._preflight_ready = ready
    state = manager.state()
    by_serial = {d["serial"]: d for d in state["devices"]}
    assert by_serial["SER-A"]["preflight"]["ready"] is True
    assert by_serial["SER-B"]["preflight"]["ready"] is False
    assert by_serial["SER-C"]["preflight"]["ready"] is True
    for serial in SERIALS:
        manager.host(serial)._preflight_ready = True

    # 三台同时启动：各自 HostAgent、独立端口
    android_host.load_agent_class = lambda: FakeAgent
    started: dict[str, FakeAgent] = {}
    locks = threading.Lock()

    class RecordingAgent(FakeAgent):
        def __init__(self, args):
            super().__init__(args)
            with locks:
                started[args.serial] = self

    android_host.load_agent_class = lambda: RecordingAgent
    api_states = {s: {"calls": 0} for s in SERIALS}
    for serial in SERIALS:
        host = manager.host(serial)
        host._server_api = fake_host_api(serial, api_states[serial])
        host._ensure_appium = lambda stop_event: None
    for serial in SERIALS:
        manager.start(
            "https://geo.zs-sy.com/app/collect.html?token=abcdefgh",
            serial=serial)
    deadline = time.time() + 8
    while time.time() < deadline and len(started) < 3:
        time.sleep(0.05)
    assert len(started) == 3, list(started)
    ports = [(a.args.system_port, a.args.mjpeg_port, a.args.webkit_port)
             for a in started.values()]
    assert len({p[0] for p in ports}) == 3, ports
    assert len({p[1] for p in ports}) == 3, ports
    assert len({p[2] for p in ports}) == 3, ports
    assert all(a.args.share_token == "abcdefgh" for a in started.values())
    assert all(a.args.serial == s for s, a in started.items())

    # 停止 A：A 线程停止，B/C 保持运行
    manager.stop("SER-A", wait=True)
    assert manager.host("SER-A")._stop.is_set()
    assert manager.host("SER-B")._thread.is_alive()
    assert manager.host("SER-C")._thread.is_alive()
    state = manager.state()
    assert state["devices"][0]["running"] is False
    assert state["devices"][1]["running"] is True
    assert state["devices"][2]["running"] is True

    manager.shutdown()
    texts = [
        d.get("detail", "")
        for item in state["devices"]
        for d in (item.get("preflight") or {}).get("items") or []
    ]
    assert not any("只保留一台在线" in t for t in texts), texts

    # 关闭助手再重新打开：同一批串号重新建卡片，槽位 ID 保持稳定
    manager2 = android_host.AndroidHostManager(
        tempfile.mkdtemp(prefix="ab_multi_reopen_"))
    state2 = manager2.state()
    assert state2["device_count"] == 3, state2
    assert {d["slot_id"] for d in state2["devices"]} == {
        f"serial:{s}" for s in SERIALS}
    manager2.shutdown()
    print("desktop multi device discovery: OK")


if __name__ == "__main__":
    main()
