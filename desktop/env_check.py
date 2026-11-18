"""桌面助手「安卓 App 采集」环境检测与一键安装。

检测两类环境：
- 电脑：Node.js、JDK 17、adb、Appium 2、UiAutomator2 驱动、Appium Server、
  内置 Appium Python 客户端；
- 手机：ADB 授权、Appium Settings、UiAutomator2 Server/Test、五个 AI App、亮屏解锁。

缺少且可自动处理的项由 `install_missing` 一键安装；AI App 需要人工在手机安装。
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
from pathlib import Path

import requests

AI_APPS = {
    "deepseek": ("DeepSeek", "com.deepseek.chat"),
    "doubao": ("豆包", "com.larus.nova"),
    "qwen": ("千问", "com.aliyun.tongyi"),
    "kimi": ("Kimi", "com.moonshot.kimichat"),
    "yuanbao": ("腾讯元宝", "com.tencent.hunyuan.app.chat"),
}
APPIUM_SETTINGS = "io.appium.settings"
UI2_SERVER = "io.appium.uiautomator2.server"
UI2_TEST = "io.appium.uiautomator2.server.test"
AUTOMATION_IMES = (
    "io.appium.settings/.UnicodeIME",
    "com.android.adbkeyboard/.AdbIME",
)
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)
# 多台手机并行检测时只能拉起一个 Appium Server。
_APPIUM_START_LOCK = threading.Lock()


def run(cmd: list[str], timeout: int = 20) -> tuple[int, str]:
    try:
        p = subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=timeout, creationflags=CREATE_NO_WINDOW)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def _cmd_version(text: str, pattern: str) -> str:
    import re
    m = re.search(pattern, text or "")
    return m.group(1) if m else ""


def find_adb() -> str | None:
    found = shutil.which("adb") or shutil.which("adb.exe")
    if found:
        return found
    candidates = []
    for env in ("ANDROID_HOME", "ANDROID_SDK_ROOT"):
        base = os.environ.get(env)
        if base:
            candidates.append(Path(base) / "platform-tools" / "adb.exe")
    local = os.environ.get("LOCALAPPDATA")
    if local:
        candidates.append(Path(local) / "Android" / "Sdk" / "platform-tools" / "adb.exe")
    for path in candidates:
        if path.is_file():
            return str(path)
    return None


def find_node() -> str | None:
    return shutil.which("node") or shutil.which("node.exe")


def find_appium() -> tuple[str | None, Path | None]:
    """返回 (命令, appium 包目录)。"""
    exe = shutil.which("appium") or shutil.which("appium.cmd")
    candidates = []
    appdata = os.environ.get("APPDATA")
    if appdata:
        candidates += [Path(appdata) / "npm" / "node_modules" / "appium",
                       Path(appdata) / "npm" / "appium.cmd"]
    home = Path.home()
    candidates += [
        home / "npm-global" / "node_modules" / "appium",
        home / "AppData" / "Roaming" / "npm" / "node_modules" / "appium",
    ]
    pkg_dir = None
    for c in candidates:
        if c.is_dir() and (c / "package.json").is_file():
            pkg_dir = c
            break
        if c.is_file() and c.suffix.lower() == ".cmd":
            exe = exe or str(c)
    if exe and pkg_dir is None:
        # appium.cmd 旁边/上级的 node_modules/appium
        p = Path(exe)
        for base in (p.parent / "node_modules" / "appium",
                     p.parent.parent / "node_modules" / "appium"):
            if base.is_dir() and (base / "package.json").is_file():
                pkg_dir = base
                break
    return exe, pkg_dir


def uia2_driver_dir() -> Path:
    return Path.home() / ".appium" / "node_modules" / "appium-uiautomator2-driver"


def package_version(pkg_dir: Path | None) -> str:
    if not pkg_dir:
        return ""
    try:
        return str(json.loads((pkg_dir / "package.json").read_text(encoding="utf-8")).get("version") or "")
    except Exception:  # noqa: BLE001
        return ""


def appium_ready(url: str = "http://127.0.0.1:4723") -> bool:
    try:
        r = requests.get(url.rstrip("/") + "/status", timeout=2,
                         proxies={"http": None, "https": None})
        data = r.json()
        value = data.get("value") or data
        return bool(value.get("ready", True))
    except Exception:  # noqa: BLE001
        return False


def adb_serials(adb: str) -> list[str]:
    code, out = run([adb, "devices"], timeout=10)
    if code != 0:
        return []
    result = []
    for line in out.splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            result.append(parts[0])
    return result


def phone_packages(adb: str, serial: str) -> set[str]:
    code, out = run([adb, "-s", serial, "shell", "pm", "list", "packages"], timeout=20)
    result = set()
    if code == 0:
        for line in out.splitlines():
            line = line.strip()
            if line.startswith("package:"):
                result.add(line.split(":", 1)[1].strip())
    return result


def phone_prop(adb: str, serial: str, name: str) -> str:
    code, out = run([adb, "-s", serial, "shell", "getprop", name], timeout=10)
    return out.strip() if code == 0 else ""


def apk_paths() -> dict[str, str]:
    """在 Appium/Ui2 安装目录里找到三个手机 APK。"""
    roots = [Path.home() / ".appium",
             Path(os.environ.get("APPDATA", "")) / "npm" / "node_modules"]
    found: dict[str, str] = {}
    for root in roots:
        if not root.is_dir():
            continue
        for apk in root.rglob("*.apk"):
            name = apk.name.lower()
            if "settings" in name and "settings" not in found:
                found["settings"] = str(apk)
            elif "androidtest" in name or "server-test" in name:
                found.setdefault("ui2test", str(apk))
            elif "uiautomator2-server" in name:
                found.setdefault("ui2server", str(apk))
    return found


def item(key: str, name: str, ok: bool, detail: str = "",
         fixable: bool = False, required: bool = True) -> dict:
    return {"key": key, "name": name, "ok": bool(ok), "detail": detail,
            "fixable": bool(fixable), "required": bool(required)}


class Preflight:
    def __init__(self, app_dir: str):
        self.app_dir = app_dir
        self._appium_proc: subprocess.Popen | None = None

    # ---- 检测 ----
    def check_all(self, log, serial: str = "") -> list[dict]:
        log("开始检测电脑环境…")
        items: list[dict] = []
        node = find_node()
        node_ver = ""
        if node:
            code, out = run([node, "--version"], timeout=10)
            node_ver = out.strip()
        major = 0
        import re
        m = re.search(r"v?(\d+)", node_ver)
        if m:
            major = int(m.group(1))
        items.append(item("node", "Node.js 18+（Appium 运行环境）",
                          bool(node) and major >= 18,
                          node_ver or "未安装", fixable=True))
        log(f"Node.js：{node_ver or '未安装'}")

        java = shutil.which("java") or shutil.which("java.exe")
        java_ver = ""
        if java:
            code, out = run([java, "-version"], timeout=10)
            java_ver = out.strip().splitlines()[0] if out.strip() else ""
        jm = re.search(r'version "(\d+)', java_ver)
        java_major = int(jm.group(1)) if jm else 0
        items.append(item("jdk", "JDK 17+（Appium/UiAutomator2）",
                          bool(java) and java_major >= 17,
                          java_ver or "未安装", fixable=True))
        log(f"Java：{java_ver or '未安装'}")

        adb = find_adb()
        adb_ver = ""
        if adb:
            code, out = run([adb, "version"], timeout=10)
            adb_ver = out.strip().splitlines()[0] if out.strip() else ""
        items.append(item("adb", "Android Platform Tools（adb）",
                          bool(adb), adb_ver or "未安装", fixable=True))
        log(f"adb：{adb_ver or '未安装'}")

        appium_exe, appium_pkg = find_appium()
        appium_ver = package_version(appium_pkg)
        items.append(item("appium", "Appium 2", bool(appium_exe or appium_pkg),
                          appium_ver or (str(appium_exe) if appium_exe else "未安装"),
                          fixable=True))
        log(f"Appium：{appium_ver or appium_exe or '未安装'}")

        driver_dir = uia2_driver_dir()
        driver_ver = package_version(driver_dir)
        items.append(item("uia2", "UiAutomator2 驱动", driver_dir.is_dir(),
                          driver_ver or ("已安装" if driver_dir.is_dir() else "未安装"),
                          fixable=True))
        log(f"UiAutomator2：{driver_ver or ('已安装' if driver_dir.is_dir() else '未安装')}")

        server_ok = appium_ready()
        items.append(item("appium_server", "Appium Server（127.0.0.1:4723）",
                          server_ok, "已就绪" if server_ok else "未运行",
                          fixable=True))
        log(f"Appium Server：{'就绪' if server_ok else '未运行'}")

        py_ok, py_detail = True, "已就绪"
        try:
            from appium import webdriver  # noqa: F401
            from appium.options.android import UiAutomator2Options  # noqa: F401
            from appium.webdriver.common.appiumby import AppiumBy  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            py_ok = False
            py_detail = f"{type(exc).__name__}: {exc}"
        items.append(item("py_appium", "内置 Appium Python 客户端", py_ok,
                          py_detail if not py_ok else "已就绪",
                          fixable=False))
        log(f"Appium Python 客户端：{py_detail}")

        serials: list[str] = []
        requested = (serial or "").strip()
        if adb:
            log("检测手机 ADB 连接…")
            serials = adb_serials(adb)
            if not serials and not requested:
                # adb daemon 偶发卡死：设备管理器能看到手机，但 adb 不认识。
                # 自动重启一次服务，避免用户以为手机没连上。指定串号时不动
                # 全局 adb server，避免影响其他正在采集的手机。
                log("未检测到手机，尝试重启 ADB 服务…")
                run([adb, "kill-server"], timeout=10)
                run([adb, "start-server"], timeout=10)
                time.sleep(1)
                serials = adb_serials(adb)
        if requested:
            device_ok = requested in serials
            detail = (f"已连接 {requested}" if device_ok else
                      f"目标手机未连接：{requested}"
                      + (f"（当前在线：{', '.join(serials)}）" if serials else
                         "（当前没有手机在线）"))
        else:
            device_ok = bool(serials)
            detail = (f"已连接 {len(serials)} 台：{', '.join(serials)}"
                      if serials else
                      "未检测到手机：请连接 USB 并开启调试授权")
        items.append(item("device", "手机 ADB 连接", device_ok, detail, fixable=False))
        log(f"手机：{detail}")

        target_serial = requested if requested in serials else (
            serials[0] if serials and not requested else "")
        if target_serial:
            serial = target_serial
            model = phone_prop(adb, serial, "ro.product.model")
            android = phone_prop(adb, serial, "ro.build.version.release")
            if model:
                log(f"手机型号：{model} / Android {android}")

            packages = phone_packages(adb, serial)
            code, ime_out = run(
                [adb, "-s", serial, "shell", "ime", "list", "-s"], timeout=10)
            imes = [x.strip() for x in (ime_out or "").splitlines() if x.strip()]
            automation_ime = next(
                (x for x in AUTOMATION_IMES if x in imes), "")
            items.append(item(
                "phone_ime", "手机自动化输入法（Appium UnicodeIME）",
                bool(automation_ime),
                automation_ime or "缺失，需随 Appium Settings 安装",
                fixable=False))
            log(f"自动化输入法：{automation_ime or '缺失'}")
            settings_ok = APPIUM_SETTINGS in packages
            items.append(item("phone_settings", "手机 Appium Settings", settings_ok,
                              "已安装" if settings_ok else "缺失，可一键安装",
                              fixable=True))
            log(f"Appium Settings：{'已安装' if settings_ok else '缺失'}")

            ui2_ok = UI2_SERVER in packages and UI2_TEST in packages
            items.append(item("phone_uia2", "手机 UiAutomator2 Server/Test", ui2_ok,
                              "已安装" if ui2_ok else "缺失，可一键安装",
                              fixable=True))
            log(f"UiAutomator2 Server/Test：{'已安装' if ui2_ok else '缺失'}")

            code, out = run([adb, "-s", serial, "shell", "dumpsys", "power"], timeout=10)
            awake = "mWakefulness=Awake" in (out or "")
            items.append(item("phone_awake", "手机亮屏/已解锁", awake,
                              "已亮屏" if awake else "息屏，可一键唤醒",
                              fixable=True))
            log(f"手机亮屏：{'是' if awake else '否'}")

            # 电量只做提示，不阻塞启动；读不到时按通过处理。
            code, out = run([adb, "-s", serial, "shell", "dumpsys", "battery"],
                            timeout=10)
            level_match = re.search(r"level:\s*(\d+)", out or "")
            level = int(level_match.group(1)) if level_match else None
            battery_ok = level is None or level >= 15
            items.append(item(
                "phone_battery", "手机电量（建议 ≥15%）", battery_ok,
                f"{level}%" if level is not None else "未读取",
                fixable=False, required=False))
            log(f"手机电量：{level if level is not None else '未读取'}")

            for code_name, (label, pkg) in AI_APPS.items():
                installed = pkg in packages
                items.append(item(
                    f"app_{code_name}", f"AI App · {label}", installed,
                    pkg if installed else f"未安装（{pkg}），请在手机应用市场安装并登录",
                    fixable=False))
                if not installed:
                    log(f"AI App {label}：未安装")
        else:
            for code_name, (label, _pkg) in AI_APPS.items():
                items.append(item(f"app_{code_name}", f"AI App · {label}", False,
                                  "手机未连接，无法检测", fixable=False))

        log("环境检测完成。")
        return items

    # ---- 一键安装 ----
    def install_missing(self, items: list[dict], log, serial: str = "") -> None:
        missing = {i["key"] for i in items if not i["ok"] and i["fixable"]}
        if not missing:
            log("没有可一键安装的缺失项。")
            return

        if "node" in missing:
            log("安装 Node.js LTS（winget）…")
            self._winget("OpenJS.NodeJS.LTS", log)
        if "jdk" in missing:
            log("安装 JDK 17（winget）…")
            self._winget("EclipseAdoptium.Temurin.17.JDK", log)
        if "adb" in missing:
            log("安装 Android Platform Tools（winget）…")
            self._winget("Google.PlatformTools", log)
        if "appium" in missing:
            log("安装 Appium 2（npm -g）…")
            self._run_install(["cmd", "/c", "npm", "install", "-g", "appium"], log)
        if "uia2" in missing:
            log("安装 UiAutomator2 驱动…")
            self._run_install(["cmd", "/c", "appium", "driver", "install", "uiautomator2"], log)
        if "appium_server" in missing:
            log("启动 Appium Server…")
            self.start_appium(log)

        adb = find_adb()
        serials = adb_serials(adb) if adb else []
        requested = (serial or "").strip()
        if requested:
            serial = requested if requested in serials else ""
            if not serial:
                log(f"目标手机未连接：{requested}，跳过手机端安装。")
        else:
            serial = serials[0] if len(serials) == 1 else ""
        if serial and ("phone_settings" in missing or "phone_uia2" in missing):
            apks = apk_paths()
            if "phone_settings" in missing and apks.get("settings"):
                log("安装手机 Appium Settings…")
                self._adb_install(adb, serial, apks["settings"], log)
            if "phone_uia2" in missing and apks.get("ui2server"):
                log("安装手机 UiAutomator2 Server…")
                self._adb_install(adb, serial, apks["ui2server"], log)
                if apks.get("ui2test"):
                    self._adb_install(adb, serial, apks["ui2test"], log)
            if not apks:
                log("找不到 Appium 手机 APK；请先安装 Appium + UiAutomator2 驱动。")
        if serial and "phone_awake" in missing:
            log("唤醒手机并收起锁屏…")
            run([adb, "-s", serial, "shell", "input", "keyevent", "KEYCODE_WAKEUP"], timeout=10)
            run([adb, "-s", serial, "shell", "wm", "dismiss-keyguard"], timeout=10)
        log("一键安装流程结束，请重新检测。")

    def _winget(self, package_id: str, log) -> None:
        if not (shutil.which("winget") or shutil.which("winget.exe")):
            log("未找到 winget；请手动安装或用环境安装脚本。")
            return
        self._run_install([
            "winget", "install", "--id", package_id, "--exact", "--silent",
            "--accept-package-agreements", "--accept-source-agreements",
        ], log, timeout=600)

    def _run_install(self, cmd: list[str], log, timeout: int = 600) -> None:
        code, out = run(cmd, timeout=timeout)
        tail = "\n".join((out or "").strip().splitlines()[-8:])
        log(f"$ {' '.join(cmd)} -> exit {code}")
        if tail:
            log(tail)

    def _adb_install(self, adb: str, serial: str, apk: str, log) -> None:
        code, out = run([adb, "-s", serial, "install", "-r", "-g", apk], timeout=180)
        tail = "\n".join((out or "").strip().splitlines()[-6:])
        log(f"adb install {Path(apk).name} -> exit {code}")
        if tail:
            log(tail)

    def start_appium(self, log) -> None:
        with _APPIUM_START_LOCK:
            self._start_appium_locked(log)

    def _start_appium_locked(self, log) -> None:
        if appium_ready():
            log("Appium Server 已在运行。")
            return
        exe, pkg = find_appium()
        node = find_node()
        if not exe and not pkg:
            log("找不到 Appium，无法启动。")
            return
        log_path = Path(self.app_dir) / "appium-android.log"
        env = os.environ.copy()
        env["ADB_LIBUSB"] = "1"
        if exe and exe.lower().endswith((".cmd", ".bat")):
            cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe,
                   "--log-level", "info", "--log", str(log_path)]
        elif pkg and node:
            cmd = [node, str(pkg / "index.js"),
                   "--log-level", "info", "--log", str(log_path)]
        elif exe:
            cmd = [exe, "--log-level", "info", "--log", str(log_path)]
        else:
            log("找不到 Appium 入口。")
            return
        try:
            logf = open(log_path, "a", encoding="utf-8", buffering=1)
            self._appium_proc = subprocess.Popen(
                cmd, stdout=logf, stderr=subprocess.STDOUT, env=env,
                creationflags=CREATE_NO_WINDOW)
        except Exception as exc:  # noqa: BLE001
            log(f"启动 Appium 失败：{exc}")
            return
        deadline = time.time() + 30
        while time.time() < deadline:
            if appium_ready():
                log("Appium Server 已启动。")
                return
            time.sleep(0.5)
        log(f"Appium 30 秒内未就绪，日志：{log_path}")
