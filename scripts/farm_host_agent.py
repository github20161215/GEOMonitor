#!/usr/bin/env python3
"""AnswerBit Farm Host Agent（Windows / ADB / Appium 2 / UiAutomator2）。

职责：
- 轮询 /api/farm/devices/{id}/host-commands；
- 检查 Host/ADB/Appium/UiAutomator2/Appium Settings/AI App 并上报环境；
- Helper 点击“开始采集”后，创建 UiAutomator2 Session，自动输入/发送/等待/分享；
- 分享链接由 Helper App 回传，本 Agent 不上传正文。

依赖（Host 机器）：
  pip install requests Appium-Python-Client
  Appium 2 + uiautomator2 driver + adb

注意：不同 AI App 的控件选择器需要按真机/版本校准；本脚本提供通用流程与
平台包名，默认 `--check-only`，只有显式 `--execute` 才操作手机。
"""
from __future__ import annotations

import argparse
import base64
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import xml.etree.ElementTree as ET

import requests

PLATFORM_PACKAGES = {
    "deepseek": "com.deepseek.chat",
    "doubao": "com.larus.nova",
    "qwen": "com.aliyun.tongyi",
    "kimi": "com.moonshot.kimichat",
    "yuanbao": "com.tencent.hunyuan.app.chat",
}
APPIUM_SETTINGS = "io.appium.settings"
UI2_SERVER = "io.appium.uiautomator2.server"
UI2_TEST = "io.appium.uiautomator2.server.test"


def run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


class HostAgent:
    def __init__(self, args):
        self.server = args.server.rstrip("/")
        self.device_id = args.device_id
        self.token = args.token
        self.host_token = (getattr(args, "host_token", "") or "").strip()
        self.serial = args.serial
        self.appium_url = args.appium.rstrip("/")
        self.execute = args.execute
        self.apk_dir = args.apk_dir
        self.interval = max(2, args.interval)

    def headers(self):
        # Host Token 优先；未配置时回退 device_token（本地调试兼容期）
        token = self.host_token or self.token
        return {"Authorization": f"Bearer {token}",
                "Accept": "application/json"}

    def api(self, method, path, body=None, timeout=20):
        url = self.server + "/api/farm" + path
        r = requests.request(method, url, headers=self.headers(),
                             json=body, timeout=timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json() if r.text.strip() else {}

    # ---- 环境检查 ----
    def adb_packages(self):
        code, out = run(["adb", "-s", self.serial, "shell", "pm", "list", "packages"])
        packages = set()
        if code == 0:
            for line in out.splitlines():
                line = line.strip()
                if line.startswith("package:"):
                    packages.add(line.split(":", 1)[1].strip())
        return packages

    def appium_installed(self):
        # Appium Server 运行时 `appium driver list` 可能卡 30s+；直接看驱动
        # 安装目录，避免环境检查被 CLI 拖死。
        driver_dir = os.path.join(
            os.path.expanduser("~"), ".appium", "node_modules",
            "appium-uiautomator2-driver")
        if os.path.isdir(driver_dir):
            return True
        exe = shutil.which("appium") or shutil.which("appium.cmd")
        if not exe:
            return False
        code, out = run([exe, "driver", "list", "--installed"], timeout=20)
        return code == 0 and "uiautomator2" in out.lower()

    def appium_ready(self):
        try:
            r = requests.get(self.appium_url + "/status", timeout=3)
            data = r.json()
            value = data.get("value") or data
            return bool(value.get("ready", True))
        except Exception:  # noqa: BLE001
            return False

    def check_environment(self):
        code, out = run(["adb", "devices", "-l"], timeout=10)
        online = code == 0 and re.search(
            rf"{re.escape(self.serial)}\s+device\b", out) is not None
        if online:
            packages = self.adb_packages()
        else:
            packages = set()
        apps = {}
        for code_name, pkg in PLATFORM_PACKAGES.items():
            apps[code_name] = {"package": pkg, "installed": pkg in packages,
                               "version_ok": pkg in packages}
        env = {
            "host_online": True,
            "adb_online": online,
            "appium_running": self.appium_ready(),
            "ui2_driver": self.appium_installed(),
            "appium_settings": APPIUM_SETTINGS in packages,
            "ui2_server": UI2_SERVER in packages and UI2_TEST in packages,
            "apps": apps,
            "ime": "AppiumIME",
            "log": f"Host 检查：adb={'ok' if online else 'down'} / "
                   f"packages={len(packages)}",
        }
        try:
            return self.api("POST",
                            f"/devices/{self.device_id}/environment/check", env)
        except Exception as exc:  # noqa: BLE001
            print(f"[env] 上报失败：{exc}", flush=True)
            return env

    def repair(self):
        """自动修复到系统确认前：ADB 重连、补装 Appium Settings/Ui2、重启 Appium。"""
        code, _ = run(["adb", "devices"])
        if code != 0 or self.serial not in run(["adb", "devices"])[1]:
            run(["adb", "reconnect"])
            time.sleep(1)
        packages = self.adb_packages()
        if self.apk_dir:
            for name, pkg, apk in (
                ("settings", APPIUM_SETTINGS, "appium-settings.apk"),
                ("ui2", UI2_SERVER, "uiautomator2-server.apk"),
                ("ui2test", UI2_TEST, "uiautomator2-server-test.apk"),
            ):
                path = os.path.join(self.apk_dir, apk)
                if pkg not in packages and os.path.isfile(path):
                    print(f"[repair] 安装 {name}: {path}", flush=True)
                    run(["adb", "-s", self.serial, "install", "-r", "-g", path],
                        timeout=120)
        if not self.appium_ready():
            print("[repair] Appium 未运行；请先启动 appium 或使用 --start-appium",
                  flush=True)
        return self.check_environment()

    # ---- Appium 执行 ----
    def _driver(self, app_package):
        try:
            from appium import webdriver
            from appium.options.android import UiAutomator2Options
            from appium.webdriver.common.appiumby import AppiumBy  # noqa: F401
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(
                "缺少 Appium-Python-Client：pip install Appium-Python-Client") from exc
        options = UiAutomator2Options()
        options.platform_name = "Android"
        options.device_name = self.serial
        options.udid = self.serial
        options.app_package = app_package
        options.no_reset = True
        options.new_command_timeout = 240
        # 荣耀安装器会拦截 Appium 自动补装 Settings/Ui2；测试机已手工装好，
        # 只跳过安装，保留设备初始化以便 Appium 启动 UiAutomator2 Server。
        options.set_capability("appium:skipServerInstallation", True)
        options.set_capability("appium:androidInstallTimeout", 300000)
        return webdriver.Remote(self.appium_url, options=options)

    @staticmethod
    def _tap(driver, element):
        """Compose/无障碍节点的 clickable 常在父节点，按坐标点更稳。"""
        rect = element.rect
        driver.tap([(rect["x"] + rect["width"] // 2,
                     rect["y"] + rect["height"] // 2)])

    @staticmethod
    def _quit(driver, timeout=8):
        """Honor 上 stop Ui2 可能卡住；quit 放后台线程，超时就继续。"""
        def _do():
            try:
                driver.quit()
            except Exception:  # noqa: BLE001
                pass
        t = threading.Thread(target=_do, daemon=True)
        t.start()
        t.join(timeout)

    # ---- ADB 兜底流程（Compose 页面 Ui2 dump 会卡死时使用） ----
    def adb(self, *args, timeout=30):
        return run(["adb", "-s", self.serial, *args], timeout=timeout)

    def screen_size(self):
        code, out = self.adb("shell", "wm", "size")
        m = re.search(r"(\d+)x(\d+)", out or "")
        return (int(m.group(1)), int(m.group(2))) if m else (1280, 2788)

    def dump_nodes(self):
        """shell uiautomator dump；调用前必须先停掉 Ui2 Server。"""
        remote = "/sdcard/ab_host_dump.xml"
        code, _ = self.adb("shell", "uiautomator", "dump", remote,
                           timeout=15)
        if code != 0:
            return None
        local = os.path.join(tempfile.gettempdir(), "ab_host_dump.xml")
        code, _ = run(["adb", "-s", self.serial, "pull", remote, local],
                      timeout=15)
        if code != 0:
            return None
        try:
            return list(ET.parse(local).getroot().iter("node"))
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _center(node):
        m = re.match(r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                     node.get("bounds") or "")
        if not m:
            return None
        x1, y1, x2, y2 = map(int, m.groups())
        return ((x1 + x2) // 2, (y1 + y2) // 2)

    @staticmethod
    def _find_node(nodes, text="", desc=""):
        for n in nodes or []:
            if text and text in (n.get("text") or ""):
                return n
            if desc and desc in (n.get("content-desc") or ""):
                return n
        return None

    def read_clipboard(self):
        code, out = self.adb(
            "shell", "am", "broadcast", "-a",
            "io.appium.settings.clipboard.get", timeout=15)
        m = re.search(r'data="([^"]*)"', out or "")
        if not m:
            return ""
        value = m.group(1)
        try:
            decoded = base64.b64decode(value).decode("utf-8")
            if decoded.startswith("http"):
                return decoded
        except Exception:  # noqa: BLE001
            pass
        return value

    def type_query(self, query, package):
        """adb 启动/点击 + Appium 只做 mobile:type。"""
        w, h = self.screen_size()
        self.adb("shell", "am", "force-stop",
                 "io.appium.uiautomator2.server")
        self.adb("shell", "am", "force-stop",
                 "io.appium.uiautomator2.server.test")
        self.adb("shell", "am", "force-stop", package)
        time.sleep(1)
        self.adb("shell", "monkey", "-p", package,
                 "-c", "android.intent.category.LAUNCHER", "1")
        time.sleep(3)
        driver = self._driver(package)
        try:
            driver.update_settings({"waitForIdleTimeout": 0})
            self.adb("shell", "input", "tap", str(w // 2),
                     str(int(h * 0.88)))
            time.sleep(1)
            driver.execute_script("mobile: type", {"text": query})
            time.sleep(1)
            if package == "com.larus.nova":
                # 豆包发送键是无文字蓝色上箭头；实测坐标比例（1280x2788）。
                self.adb("shell", "input", "tap", str(int(w * 0.861)),
                         str(int(h * 0.947)))
            else:
                self.adb("shell", "input", "tap", str(int(w * 0.89)),
                         str(int(h * 0.94)))
        finally:
            self._quit(driver)
            self.adb("shell", "am", "force-stop",
                     "io.appium.uiautomator2.server")
            self.adb("shell", "am", "force-stop",
                     "io.appium.uiautomator2.server.test")

    def send_to_helper(self, job_id, platform, url):
        remote = (
            "am start -W -n com.answerbit.helper/.HelperActivity "
            "-a android.intent.action.SEND -t text/plain "
            f"--es android.intent.extra.TEXT '{url}' "
            f"--es job_id '{job_id}' --es platform_code '{platform}'"
        )
        code, out = self.adb("shell", remote, timeout=30)
        if code != 0:
            raise RuntimeError(f"Helper ACTION_SEND 失败: {out[-300:]}")

    def execute_deepseek_adb(self, cmd):
        """DeepSeek 真机流程：避免 Ui2 在 Compose 页面 dump 挂死。"""
        job_id = cmd["job_id"]
        platform = cmd["platform_code"]
        query = cmd["query_str"]
        package = cmd.get("app_package") or PLATFORM_PACKAGES.get(
            platform, "com.deepseek.chat")
        timeout = int(cmd.get("timeout") or 240)
        self.api("POST", f"/jobs/{job_id}/state",
                 {"device_id": self.device_id, "state": "running"})
        try:
            self.type_query(query, package)
            w, h = self.screen_size()
            # 本机 DeepSeek 长回答底部操作栏/分享面板的实测坐标比例。
            share_xy = (int(w * 0.501), int(h * 0.793))
            copy_xy = (int(w * 0.383), int(h * 0.925))
            url = ""
            for attempt in range(3):
                # 首次等回答生成；失败则再等一轮（长回答可能 >60s）。
                time.sleep(60 if attempt == 0 else 25)
                # 若上次把分享面板留在前台，先点顶部空白关闭。
                self.adb("shell", "input", "tap", str(w // 2),
                         str(int(h * 0.1)))
                time.sleep(0.5)
                # 滚到回答底部，让操作栏进入可见区域。
                for _ in range(6):
                    self.adb("shell", "input", "swipe",
                             str(w // 2), str(int(h * 0.75)),
                             str(w // 2), str(int(h * 0.25)), "250")
                    time.sleep(0.35)
                self.adb("shell", "input", "tap", str(share_xy[0]),
                         str(share_xy[1]))
                time.sleep(1.5)
                self.adb("shell", "input", "tap", str(copy_xy[0]),
                         str(copy_xy[1]))
                time.sleep(1.2)
                url = self.read_clipboard()
                if url.startswith("http"):
                    break
            if not url.startswith("http"):
                raise RuntimeError("分享链接复制失败（剪贴板无 URL）")
            self.send_to_helper(job_id, platform, url)
            print(f"[job] {job_id} 已回传分享链接", flush=True)
        except Exception as exc:  # noqa: BLE001
            try:
                self.api("POST", f"/jobs/{job_id}/state", {
                    "device_id": self.device_id, "state": "failed",
                    "error_code": "host_adb_error",
                    "error_message": str(exc)[:400],
                })
            except Exception:  # noqa: BLE001
                pass
            raise

    def _find_by_resource_id(self, driver, resource_id: str):
        from appium.webdriver.common.appiumby import AppiumBy
        try:
            el = driver.find_element(
                AppiumBy.ANDROID_UIAUTOMATOR,
                f'new UiSelector().resourceId("{resource_id}")')
            if el.is_displayed():
                return el
        except Exception:  # noqa: BLE001
            pass
        return None

    def _find_clickable(self, driver, texts):
        from appium.webdriver.common.appiumby import AppiumBy
        for text in texts:
            try:
                el = driver.find_element(
                    AppiumBy.ANDROID_UIAUTOMATOR,
                    f'new UiSelector().textContains("{text}")')
                if el.is_displayed():
                    return el
            except Exception:  # noqa: BLE001
                continue
            try:
                el = driver.find_element(
                    AppiumBy.ANDROID_UIAUTOMATOR,
                    f'new UiSelector().descriptionContains("{text}")')
                if el.is_displayed():
                    return el
            except Exception:  # noqa: BLE001
                continue
        return None

    def execute_command(self, cmd):
        """通用流程；平台控件差异需按真机校准。"""
        job_id = cmd["job_id"]
        platform = cmd["platform_code"]
        query = cmd["query_str"]
        package = cmd.get("app_package") or PLATFORM_PACKAGES.get(platform, "")
        timeout = int(cmd.get("timeout") or 180)
        if not package:
            raise RuntimeError(f"未配置平台 App 包名：{platform}")
        if platform == "deepseek":
            return self.execute_deepseek_adb(cmd)
        self.api("POST", f"/jobs/{job_id}/state",
                 {"device_id": self.device_id, "state": "running"})
        driver = self._driver(package)
        try:
            driver.activate_app(package)
            time.sleep(2)
            from appium.webdriver.common.appiumby import AppiumBy
            inputs = driver.find_elements(AppiumBy.CLASS_NAME,
                                          "android.widget.EditText")
            if not inputs:
                # DeepSeek 首页是 Compose 输入区，聚焦后才出现 EditText。
                size = driver.get_window_size()
                driver.tap([(size["width"] // 2,
                             int(size["height"] * 0.88))])
                time.sleep(1)
                inputs = driver.find_elements(AppiumBy.CLASS_NAME,
                                              "android.widget.EditText")
            if not inputs:
                raise RuntimeError("找不到输入框")
            box = inputs[-1]
            self._tap(driver, box)
            try:
                box.clear()
            except Exception:  # noqa: BLE001
                pass
            stop_markers = ("停止生成", "停止回答", "停止输出",
                            "Stop generating", "Stop")

            def _share_elements():
                return driver.find_elements(
                    AppiumBy.ANDROID_UIAUTOMATOR,
                    'new UiSelector().descriptionContains("分享")')

            # 豆包：旧回答的分享按钮也在控件树里，滚到最新回答底部后取最后一个，
            # 否则会分享到上一轮回答。
            box.send_keys(query)
            if package == "com.larus.nova":
                # 豆包输入框右侧是 ImageView 发送键；回车不会发送。
                send = self._find_by_resource_id(
                    driver, "com.larus.nova:id/action_send")
                if send:
                    self._tap(driver, send)
                else:
                    driver.press_keycode(66)
            else:
                send = self._find_clickable(driver, ["发送", "Send"])
                if send:
                    self._tap(driver, send)
                else:
                    driver.press_keycode(66)  # 兜底：回车发送

            deadline = time.time() + timeout
            stable = 0
            share = None
            if package == "com.larus.nova":
                w, h = self.screen_size()
                while time.time() < deadline:
                    time.sleep(4)
                    # 豆包回答操作栏不在当前视口时不会出现在控件树里；
                    # 反复滚到最新回答底部，让「分享」进入可见区域。
                    for _ in range(4):
                        self.adb("shell", "input", "swipe",
                                 str(w // 2), str(int(h * 0.75)),
                                 str(w // 2), str(int(h * 0.25)), "250")
                        time.sleep(0.3)
                    shares = _share_elements()
                    if shares:
                        share = shares[-1]
                        stop = self._find_clickable(driver, list(stop_markers))
                        if not stop:
                            stable += 1
                            if stable >= 2:
                                break
                        else:
                            stable = 0
                    else:
                        stable = 0
                if share is None:
                    raise RuntimeError("回答结束但找不到分享按钮")
            else:
                # Compose 页面 driver.page_source 会卡死；改用控件探测：
                # “停止”消失且“分享”出现，连续两次即认为回答结束。
                while time.time() < deadline:
                    time.sleep(2)
                    stop = self._find_clickable(driver, list(stop_markers))
                    share_now = self._find_clickable(driver, ["分享", "Share"])
                    if share_now and not stop:
                        stable += 1
                        if stable >= 2:
                            break
                    else:
                        stable = 0
                share = self._find_clickable(driver, ["分享", "Share"])
                if not share:
                    raise RuntimeError("回答结束但找不到分享按钮")
            self._tap(driver, share)
            time.sleep(1.5)
            copy = self._find_clickable(driver, ["复制链接", "Copy link", "复制"])
            helper = self._find_clickable(driver, ["AnswerBit Helper"])
            if helper:
                self._tap(driver, helper)
            elif copy:
                self._tap(driver, copy)
                # 剪贴板已有链接：让 Helper 读取并回传
                run(["adb", "-s", self.serial, "shell", "am", "start", "-W",
                     "-n", "com.answerbit.helper/.HelperActivity",
                     "-a", "com.answerbit.helper.action.CAPTURE",
                     "--es", "job_id", job_id,
                     "--es", "platform_code", platform,
                     "--es", "source", "clipboard"], timeout=30)
            else:
                raise RuntimeError("分享面板没有 Helper/复制链接")
            print(f"[job] {job_id} 已触发分享，等待 Helper 回传", flush=True)
        except Exception as exc:  # noqa: BLE001
            try:
                self.api("POST", f"/jobs/{job_id}/state", {
                    "device_id": self.device_id, "state": "failed",
                    "error_code": "host_appium_error",
                    "error_message": str(exc)[:400],
                })
            except Exception:  # noqa: BLE001
                pass
            raise
        finally:
            self._quit(driver)

    # ---- 主循环 ----
    def run_forever(self):
        print(f"[host] server={self.server} device={self.device_id} "
              f"serial={self.serial} execute={self.execute}", flush=True)
        while True:
            try:
                env = self.check_environment()
                print(f"[env] {env.get('status')} {env.get('reason', '')}",
                      flush=True)
                data = self.api(
                    "GET", f"/devices/{self.device_id}/host-commands")
                for cmd in data.get("commands") or []:
                    print(f"[job] 收到启动指令 {cmd['job_id']} "
                          f"{cmd['platform_code']} {cmd['query_str'][:40]}",
                          flush=True)
                    if not self.execute:
                        print("[job] check-only：未操作手机；加 --execute 执行",
                              flush=True)
                        continue
                    try:
                        self.execute_command(cmd)
                    except Exception as exc:  # noqa: BLE001
                        print(f"[job] 执行失败：{exc}", flush=True)
            except KeyboardInterrupt:
                return
            except Exception as exc:  # noqa: BLE001
                print(f"[host] 循环异常：{exc}", flush=True)
            time.sleep(self.interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="AnswerBit Farm Host Agent")
    ap.add_argument("--server", default=os.getenv("ANSWERBIT_SERVER", ""),
                    help="例如 https://geo.zs-sy.com/geomonitor")
    ap.add_argument("--device-id", default=os.getenv("ANSWERBIT_DEVICE_ID", ""))
    ap.add_argument("--token", default=os.getenv("ANSWERBIT_DEVICE_TOKEN", ""))
    ap.add_argument("--host-token", default=os.getenv("ANSWERBIT_HOST_TOKEN", ""),
                    help="Host 专用令牌（abht_）；优先于 --token")
    ap.add_argument("--serial", default=os.getenv("ANSWERBIT_ADB_SERIAL", ""))
    ap.add_argument("--appium", default="http://127.0.0.1:4723")
    ap.add_argument("--apk-dir", default="", help="Appium Settings/Ui2 APK 目录")
    ap.add_argument("--execute", action="store_true",
                    help="允许操作手机；默认只检查环境")
    ap.add_argument("--interval", type=int, default=3)
    args = ap.parse_args()
    if not (args.server and args.device_id and args.serial
            and (args.host_token or args.token)):
        ap.error("必须提供 --server / --device-id / --serial，"
                 "以及 --host-token 或 --token")
    HostAgent(args).run_forever()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
