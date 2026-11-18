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


class CollectorHTTPServer(ThreadingHTTPServer):
    """带页面活跃时间戳的本地服务。

    Chrome/Edge 用 --app + 独立 --user-data-dir 启动时，启动进程可能只负责
    把窗口转交给真正的浏览器进程后立刻退出（Chrome 常见）。不能再用启动
    进程是否存活判断窗口是否关闭，否则会误关本地服务、让页面上的 fetch
    全部变成 "Failed to fetch"。改由页面轮询 /api/state 作为心跳。
    """

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self.last_activity = time.time()
        self.closing_since = None

    def touch(self) -> None:
        self.last_activity = time.time()

    def mark_closing(self) -> None:
        """pagehide 信标：窗口可能正在关闭，给 5 秒宽限期再退出。"""
        if self.closing_since is None:
            self.closing_since = time.time()

    def resume(self) -> None:
        """页面刷新/bfcache 恢复：取消待退出状态。

        不能在普通请求里自动取消：关闭瞬间可能还有一个在途的 /api/state，
        会把 pagehide 的退出信号冲掉。
        """
        self.closing_since = None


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
        self.server.touch()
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
        self.server.touch()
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
            elif path == "/api/window_closed":
                # 浏览器 pagehide 信标：窗口关闭时及时退出；刷新页面会发
                # /api/resume 取消。
                self.server.mark_closing()
            elif path == "/api/resume":
                self.server.resume()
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
        # 窗口最小化/被遮挡时浏览器会节流定时器，页面心跳会断；
        # 关掉节流，保证 /api/state 轮询持续，助手能判断页面还在。
        "--disable-background-timer-throttling",
        "--disable-backgrounding-occluded-windows",
        "--disable-renderer-backgrounding",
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
    server = CollectorHTTPServer(("127.0.0.1", args.port), handler)
    port = server.server_address[1]
    threading.Thread(target=server.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{port}/"
    console(f"采集小组件已启动：{url}")

    # 页面每 1 秒轮询 /api/state；超过这个时间没有任何请求，认为窗口已关闭。
    # 窗口最小化时浏览器默认会节流定时器，launch_window 已关闭节流参数。
    IDLE_EXIT_SECS = 180

    try:
        if args.no_window:
            while not quit_event.is_set():
                time.sleep(0.4)
        else:
            proc = launch_window(url, app_dir)
            if proc is None:
                console("未找到 Chrome/Edge，改用默认浏览器打开")
                webbrowser.open(url)
            last_tick = time.time()
            while not quit_event.is_set():
                time.sleep(0.4)
                now = time.time()
                if now - last_tick > 30:
                    # 系统休眠/时钟跳变：重置心跳，避免唤醒后误判窗口已关闭。
                    server.last_activity = now
                last_tick = now
                # 注意：Chrome 用独立 --user-data-dir 启动时，启动进程经常在把
                # 窗口转交给真正的浏览器进程后立即退出，所以 proc.poll() 不能
                # 作为“窗口已关闭”的依据；只以页面心跳为准。
                if server.closing_since is not None and now - server.closing_since > 5:
                    break
                if now - server.last_activity > IDLE_EXIT_SECS:
                    break
            if quit_event.is_set() and proc is not None and proc.poll() is None:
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
