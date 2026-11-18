"""回归：桌面助手环境检测 / 一键安装清单。

不依赖真实 Node/Appium/手机，用 monkeypatch 模拟两种情况：
- 全部就绪 → ready=True；
- 缺电脑/手机环境 → 对应项标记缺失且可一键安装。
"""
from __future__ import annotations

import sys
import tempfile
import types
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from desktop import env_check  # noqa: E402

AI_PKGS = {pkg for _label, pkg in env_check.AI_APPS.values()}


def patch_ready():
    monkeypatch = types.SimpleNamespace(setattr=setattr)
    monkeypatch.setattr(env_check, "find_node", lambda: "node")
    monkeypatch.setattr(env_check, "find_adb", lambda: "adb")
    monkeypatch.setattr(env_check, "find_appium", lambda: ("appium", None))
    monkeypatch.setattr(env_check, "package_version", lambda pkg: "2.19.0" if pkg else "")
    monkeypatch.setattr(env_check.shutil, "which",
                        lambda name: "java" if name in ("java", "java.exe") else None)

    def fake_run(cmd, timeout=20):
        if "ime" in cmd and "list" in cmd:
            return 0, ("io.appium.settings/.UnicodeIME\n"
                       "com.android.adbkeyboard/.AdbIME\n")
        if cmd[-1] == "--version":
            return 0, "v20.0.0"
        if "-version" in cmd:
            return 0, 'openjdk version "17.0.21"'
        if cmd[-1] == "version":
            return 0, "Android Debug Bridge version 1.0.41"
        if "power" in cmd:
            return 0, "mWakefulness=Awake"
        return 0, ""

    monkeypatch.setattr(env_check, "run", fake_run)
    monkeypatch.setattr(env_check, "appium_ready", lambda: True)
    monkeypatch.setattr(env_check, "adb_serials", lambda adb: ["SER"])
    monkeypatch.setattr(env_check, "phone_prop",
                        lambda adb, serial, name: "BSN-AN00" if "model" in name else "16")
    monkeypatch.setattr(
        env_check, "phone_packages",
        lambda adb, serial: {env_check.APPIUM_SETTINGS, env_check.UI2_SERVER,
                             env_check.UI2_TEST, *AI_PKGS})
    driver = Path(tempfile.mkdtemp(prefix="ab_driver_"))
    (driver / "package.json").write_text('{"version": "4.2.9"}', encoding="utf-8")
    env_check.uia2_driver_dir = lambda: driver
    env_check.apk_paths = lambda: (
        {"settings": "settings.apk", "ui2server": "ui2.apk",
         "ui2test": "ui2test.apk"})
def main() -> None:
    # 全部就绪
    patch_ready()
    p = env_check.Preflight(tempfile.mkdtemp(prefix="ab_preflight_"))
    items = p.check_all(lambda m: None)
    assert all(i["ok"] for i in items), [i for i in items if not i["ok"]]
    assert all(i["ok"] for i in items if i["required"])

    # 缺项路径：Node 缺失 + 手机未连接；缺项要标记为可一键安装/不可自动安装
    env_check.find_node = lambda: None
    env_check.adb_serials = lambda adb: []
    p2 = env_check.Preflight(tempfile.mkdtemp(prefix="ab_preflight_"))
    items2 = p2.check_all(lambda m: None)
    by_key = {i["key"]: i for i in items2}
    assert not by_key["node"]["ok"] and by_key["node"]["fixable"], by_key["node"]
    assert not by_key["device"]["ok"], by_key["device"]
    assert not by_key["app_deepseek"]["ok"], by_key["app_deepseek"]
    assert not all(i["ok"] for i in items2)

    print("desktop preflight: OK")


if __name__ == "__main__":
    main()
