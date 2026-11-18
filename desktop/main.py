"""AnswerBit 采集小组件（本机采集）入口。

启动后会在 127.0.0.1 起一个只对本机开放的迷你服务，并用 Chrome/Edge 的
--app 模式打开一个无地址栏的悬浮窗口。关闭窗口即退出。

开发运行：
    python -m desktop.main --no-window     # 只起本地服务，浏览器里打开调试
    python desktop/main.py                 # 直接弹小组件窗口
"""

from __future__ import annotations

import argparse
import json
import logging
import mimetypes
import os
import shutil
import subprocess
import sys
import threading
import time
import webbrowser
from functools import partial
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse

try:
    from .android_host import AndroidHostManager
    from .engine import Engine
    from .version import VERSION
except ImportError:  # PyInstaller / 直接脚本运行
    from android_host import AndroidHostManager
    from engine import Engine
    from version import VERSION


def app_data_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    path = os.path.join(base, "AnswerBitCollector")
    os.makedirs(path, exist_ok=True)
    return path


def resource_dir() -> str:
    return getattr(sys, "_MEIPASS", os.path.dirname(os.path.abspath(__file__)))


def console(msg: str) -> None:
    """--windowed 下 stdout 可能为 None，只做尽力输出。"""
    try:
        print(msg, flush=True)
    except Exception:  # noqa: BLE001
        pass


UI_DIR = os.path.join(resource_dir(), "ui")


class AppHandler(BaseHTTPRequestHandler):
    server_version = f"AnswerBitCollector/{VERSION}"

    def __init__(self, *args, engine: Engine, android: AndroidHostManager,
                 ui_dir: str, quit_event: threading.Event, **kwargs):
        self.engine = engine
        self.android = android
        self.ui_dir = os.path.abspath(ui_dir)
        self.quit_event = quit_event
        super().__init__(*args, **kwargs)

    def log_message(self, fmt, *args):  # noqa: A003
        pass

    # ---- 响应工具 ----
    def _send_json(self, obj, status: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _read_json(self) -> dict:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = 0
        raw = self.rfile.read(length) if length else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
        except (ValueError, UnicodeDecodeError):
            data = {}
        return data if isinstance(data, dict) else {}

    def _send_file(self, path: str) -> bool:
        target = os.path.abspath(os.path.join(self.ui_dir, path))
        if not (target == self.ui_dir or target.startswith(self.ui_dir + os.sep)):
            return False
        if not os.path.isfile(target):
            return False
        ctype = mimetypes.guess_type(target)[0] or "application/octet-stream"
        with open(target, "rb") as f:
            data = f.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype + ("; charset=utf-8" if ctype.startswith("text/") else ""))
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)
        return True

    # ---- 路由 ----
    def do_GET(self):  # noqa: N802
        path = urlparse(self.path).path
        if path == "/api/state":
            data = self.engine.state()
            data["android"] = self.android.state()
            self._send_json(data)
            return
        if path == "/api/verification/screenshot":
            shot = self.engine.verification_screenshot_path()
            if shot:
                ctype = mimetypes.guess_type(shot)[0] or "image/png"
                with open(shot, "rb") as f:
                    data = f.read()
                self.send_response(200)
                self.send_header("Content-Type", ctype)
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)
            else:
                self._send_json({"detail": "没有验证码截图"}, 404)
            return
        name = "index.html" if path in ("", "/") else path.lstrip("/")
        if self._send_file(name):
            return
        self._send_json({"detail": "not found"}, 404)

    def do_POST(self):  # noqa: N802
        path = urlparse(self.path).path
        body = self._read_json()
        result = {"ok": True}
        try:
            if path == "/api/connect":
                self.engine.connect(str(body.get("link") or ""))
            elif path == "/api/login":
                self.engine.start_login(str(body.get("platform") or ""))
            elif path == "/api/login_save":
                self.engine.save_login()
            elif path == "/api/login_cancel":
                self.engine.cancel_login()
            elif path == "/api/reset_platform":
                self.engine.reset_platform(str(body.get("platform") or ""))
            elif path == "/api/start":
                if self.android.state().get("running"):
                    raise RuntimeError("安卓采集正在运行，请先停止")
                self.engine.start_collect()
            elif path == "/api/stop":
                self.engine.stop()
            elif path == "/api/android/check":
                result = self.android.check_env(str(body.get("serial") or ""))
            elif path == "/api/android/install":
                result = self.android.install_env(str(body.get("serial") or ""))
            elif path == "/api/android/scan":
                result = self.android.scan()
            elif path == "/api/android/start":
                if self.engine.state().get("collecting"):
                    raise RuntimeError("网页采集正在进行，请先停止")
                result = self.android.start(str(body.get("link") or ""),
                                            str(body.get("serial") or ""))
            elif path == "/api/android/stop":
                result = self.android.stop(str(body.get("serial") or ""))
            elif path == "/api/android/start_all":
                if self.engine.state().get("collecting"):
                    raise RuntimeError("网页采集正在进行，请先停止")
                result = self.android.start_all(str(body.get("link") or ""))
            elif path == "/api/android/stop_all":
                result = self.android.stop_all()
            elif path == "/api/verification/focus":
                result = self.engine.verification_focus()
            elif path == "/api/verification/check":
                result = self.engine.verification_check()
            elif path == "/api/verification/pause":
                result = self.engine.verification_pause()
            elif path == "/api/notification/repeat":
                result = self.engine.notification_repeat()
            elif path == "/api/quit":
                self.quit_event.set()
            else:
                self._send_json({"detail": "not found"}, 404)
                return
        except Exception as exc:  # noqa: BLE001
            self._send_json({"detail": str(exc)}, 400)
            return
        self._send_json(result if isinstance(result, dict) else {"ok": True})


def find_browser() -> str | None:
    candidates: list[str] = []
    for env in ("PROGRAMFILES", "PROGRAMFILES(X86)", "LOCALAPPDATA"):
        base = os.environ.get(env)
        if not base:
            continue
        candidates += [
            os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"),
            os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"),
        ]
    for name in ("chrome", "chrome.exe", "msedge", "msedge.exe"):
        found = shutil.which(name)
        if found:
            candidates.append(found)
    for path in candidates:
        if path and os.path.isfile(path):
            return path
    return None


def launch_window(url: str, app_dir: str) -> subprocess.Popen | None:
    exe = find_browser()
    if not exe:
        return None
    profile = os.path.join(app_dir, "window_profile")
    os.makedirs(profile, exist_ok=True)
    args = [
        exe,
        f"--app={url}",
        f"--user-data-dir={profile}",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-features=Translate,MediaRouter",
        "--window-size=420,780",
    ]
    try:
        return subprocess.Popen(args, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    ap = argparse.ArgumentParser(description="AnswerBit 采集小组件")
    ap.add_argument("--no-window", action="store_true", help="只启动本地服务，不弹窗口")
    ap.add_argument("--port", type=int, default=0, help="本地端口（默认随机）")
    ap.add_argument("--selftest", action="store_true", help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.selftest:
        # 打包回归：确认 Host Agent 与 Appium 客户端已进 EXE。
        # 结果写到 APPDATA，窗口版 EXE 没有 stdout。
        import traceback
        log_path = os.path.join(app_data_dir(), "selftest.log")
        try:
            from .android_host import load_agent_class
        except ImportError:
            from android_host import load_agent_class
        try:
            load_agent_class()
            from appium import webdriver  # noqa: F401
            from appium.options.android import UiAutomator2Options  # noqa: F401
            from appium.webdriver.common.appiumby import AppiumBy  # noqa: F401
            with open(log_path, "w", encoding="utf-8") as f:
                f.write("OK")
            return 0
        except Exception:  # noqa: BLE001
            with open(log_path, "w", encoding="utf-8") as f:
                f.write(traceback.format_exc())
            return 1

    app_dir = app_data_dir()
    logging.basicConfig(
        filename=os.path.join(app_dir, "app.log"),
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
        encoding="utf-8",
    )
    engine = Engine(app_dir)
    android = AndroidHostManager(app_dir)
    android.start_discovery()
    quit_event = threading.Event()

    handler = partial(AppHandler, engine=engine, android=android,
                      ui_dir=UI_DIR, quit_event=quit_event)
    server = ThreadingHTTPServer(("127.0.0.1", args.port), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    console(f"采集小组件已启动：{url}")

    try:
        if args.no_window:
            while not quit_event.is_set():
                time.sleep(0.4)
        else:
            proc = launch_window(url, app_dir)
            if proc is None:
                console("未找到 Chrome/Edge，改用默认浏览器打开")
                webbrowser.open(url)
                while not quit_event.is_set():
                    time.sleep(0.4)
            else:
                while proc.poll() is None and not quit_event.is_set():
                    time.sleep(0.4)
                if quit_event.is_set() and proc.poll() is None:
                    try:
                        proc.terminate()
                    except Exception:  # noqa: BLE001
                        pass
    except KeyboardInterrupt:
        pass
    finally:
        try:
            android.shutdown()
        except Exception:  # noqa: BLE001
            pass
        engine.shutdown()
        try:
            server.shutdown()
        except Exception:  # noqa: BLE001
            pass
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except SystemExit:
        raise
    except Exception:  # noqa: BLE001
        logging.exception("采集小组件异常退出")
        raise
