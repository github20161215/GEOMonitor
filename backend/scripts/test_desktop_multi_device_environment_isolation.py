"""桌面助手多手机环境检测隔离回归（不依赖真实手机/Appium）。

覆盖：
- 指定串号检测时只检查该手机，不再报「请只保留一台在线」；
- 3 台在线时无串号检测也返回正常清单（设备项通过，列出全部串号）；
- A 环境就绪、B 缺 Kimi、C 就绪，检测结果互不覆盖；
- 对 B 一键安装只对 B 执行 adb install，不会操作 A/C。

运行：python backend/scripts/test_desktop_multi_device_environment_isolation.py
"""
from __future__ import annotations

import tempfile
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from desktop import android_host, env_check  # noqa: E402

AI_PKGS = {pkg for _label, pkg in env_check.AI_APPS.values()}
SERIALS = ["SER-A", "SER-B", "SER-C"]
INSTALL_CMDS: list[list[str]] = []


def fake_run(cmd, timeout=20):
    if cmd and cmd[0] == "adb" and "ime" in cmd and "list" in cmd:
        return 0, ("io.appium.settings/.UnicodeIME\n"
                   "com.android.adbkeyboard/.AdbIME\n")
    if cmd and cmd[0] == "adb" and "install" in cmd:
        INSTALL_CMDS.append(list(cmd))
        return 0, "Success"
    if cmd and cmd[0] == "adb" and "devices" in cmd:
        return 0, "List of devices attached\n" + "\n".join(
            f"{s}\tdevice" for s in SERIALS)
    if cmd and cmd[0] == "adb" and "list" in cmd and "packages" in cmd:
        serial = cmd[cmd.index("-s") + 1] if "-s" in cmd else ""
        pkgs = {env_check.APPIUM_SETTINGS, env_check.UI2_SERVER,
                env_check.UI2_TEST, *AI_PKGS}
        if serial == "SER-B":
            pkgs.discard(env_check.AI_APPS["kimi"][1])
        return 0, "\n".join(f"package:{p}" for p in pkgs)
    if cmd and cmd[0] == "adb" and "power" in cmd:
        return 0, "mWakefulness=Awake"
    if cmd and cmd[0] == "adb" and "getprop" in cmd:
        return 0, "BSN-AN00"
    if cmd[-1] == "--version":
        return 0, "v20.0.0"
    if "-version" in cmd:
        return 0, 'openjdk version "17.0.21"'
    if cmd[-1] == "version":
        return 0, "Android Debug Bridge version 1.0.41"
    return 0, ""


def patch_env() -> None:
    env_check.find_node = lambda: "node"
    env_check.find_adb = lambda: "adb"
    env_check.find_appium = lambda: ("appium", None)
    env_check.package_version = lambda pkg: "2.19.0" if pkg else ""
    env_check.shutil.which = lambda name: (
        "java" if name in ("java", "java.exe") else None)
    env_check.run = fake_run
    env_check.appium_ready = lambda: True
    env_check.adb_serials = lambda adb: list(SERIALS)
    env_check.phone_prop = lambda adb, serial, name: (
        "BSN-AN00" if "model" in name else "16")
    env_check.phone_packages = lambda adb, serial: {
        env_check.APPIUM_SETTINGS, env_check.UI2_SERVER, env_check.UI2_TEST,
        *AI_PKGS,
    } if serial != "SER-B" else {
        env_check.UI2_SERVER, env_check.UI2_TEST,
        *(p for _l, p in env_check.AI_APPS.values()
          if p != env_check.AI_APPS["kimi"][1]),
    }
    driver = Path(tempfile.mkdtemp(prefix="ab_driver_"))
    (driver / "package.json").write_text('{"version": "4.2.9"}',
                                          encoding="utf-8")
    env_check.uia2_driver_dir = lambda: driver
    env_check.apk_paths = lambda: {
        "settings": "settings.apk", "ui2server": "ui2.apk",
        "ui2test": "ui2test.apk",
    }


class RecordingPreflight:
    def __init__(self):
        self.checked: list[str] = []

    def check_all(self, log, serial=""):
        self.checked.append(serial)
        return [{"key": "device", "name": "手机 ADB 连接", "ok": True,
                 "detail": f"已连接 {serial}", "fixable": False,
                 "required": True}]


def main() -> None:
    patch_env()
    p = env_check.Preflight(tempfile.mkdtemp(prefix="ab_preflight_multi_"))

    items_a = p.check_all(lambda m: None, serial="SER-A")
    by_key = {i["key"]: i for i in items_a}
    assert all(i["ok"] for i in items_a), [i for i in items_a if not i["ok"]]
    assert by_key["device"]["detail"] == "已连接 SER-A", by_key["device"]
    assert by_key["app_kimi"]["ok"]

    items_b = p.check_all(lambda m: None, serial="SER-B")
    by_key_b = {i["key"]: i for i in items_b}
    assert by_key_b["device"]["ok"], by_key_b["device"]
    assert by_key_b["device"]["detail"] == "已连接 SER-B", by_key_b["device"]
    assert not by_key_b["app_kimi"]["ok"], by_key_b["app_kimi"]
    assert not by_key_b["phone_settings"]["ok"], by_key_b["phone_settings"]
    assert not all(i["ok"] for i in items_b if i.get("required", True))

    items_c = p.check_all(lambda m: None, serial="SER-C")
    by_key_c = {i["key"]: i for i in items_c}
    assert all(i["ok"] for i in items_c), [i for i in items_c if not i["ok"]]
    assert by_key_c["device"]["detail"] == "已连接 SER-C"
    assert by_key_c["app_kimi"]["ok"]

    # 三台同时在线、未指定串号：不再报「请只保留一台在线」
    items_all = p.check_all(lambda m: None)
    device_item = next(i for i in items_all if i["key"] == "device")
    assert device_item["ok"], device_item
    assert "3 台" in device_item["detail"], device_item
    all_details = " ".join(i.get("detail") or "" for i in items_all)
    assert "只保留一台" not in all_details, all_details

    # 一键安装只作用于 B
    INSTALL_CMDS.clear()
    p.install_missing(items_b, lambda m: None, serial="SER-B")
    assert INSTALL_CMDS, "应触发 adb install"
    assert all("-s" in cmd and cmd[cmd.index("-s") + 1] == "SER-B"
               for cmd in INSTALL_CMDS), INSTALL_CMDS
    assert not any("SER-A" in cmd or "SER-C" in cmd
                   for cmd in INSTALL_CMDS), INSTALL_CMDS

    # Manager：对某台检测不会覆盖/连带检测其他手机
    android_host.adb_serials = lambda: list(SERIALS)
    android_host.adb_model = lambda serial: f"Model-{serial}"
    manager = android_host.AndroidHostManager(
        tempfile.mkdtemp(prefix="ab_multi_env_"))
    records = {}
    for serial in SERIALS:
        stub = RecordingPreflight()
        records[serial] = stub
        manager.host(serial).preflight = stub
    manager.check_env("SER-B")
    deadline = time.time() + 5
    while time.time() < deadline and manager.host("SER-B")._preflight_running:
        time.sleep(0.05)
    assert records["SER-B"].checked == ["SER-B"], records["SER-B"].checked
    assert records["SER-A"].checked == [], records["SER-A"].checked
    assert records["SER-C"].checked == [], records["SER-C"].checked
    state = manager.state()
    by_serial = {d["serial"]: d for d in state["devices"]}
    assert by_serial["SER-B"]["preflight"]["ready"] is True
    assert by_serial["SER-A"]["preflight"]["items"] == []
    assert by_serial["SER-C"]["preflight"]["items"] == []
    assert not any(
        "只保留一台在线" in (i.get("detail") or "")
        for d in state["devices"]
        for i in (d.get("preflight") or {}).get("items") or []
    )
    manager.shutdown()
    print("desktop multi device environment isolation: OK")


if __name__ == "__main__":
    main()
