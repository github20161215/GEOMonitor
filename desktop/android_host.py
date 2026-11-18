"""桌面小组件的「安卓 App 采集」托管。

职责：
- 从采集分享链接解析服务器地址和分享 token；
- 向服务端申请绑定二维码，等手机扫码；
- 自动启动 Appium（如果本机没运行）；
- 启动 Host Agent（scripts/farm_host_agent.py）线程，直接操作手机。

电脑端只需要在小组件里粘贴一次分享链接、点一次「一键启动安卓采集」；
手机端扫码后，剩下的全部自动完成。
"""
from __future__ import annotations

import hashlib
import importlib.util
import os
import shutil
import subprocess
import sys
import threading
import time
from collections import deque
from datetime import datetime
from types import SimpleNamespace
from urllib.parse import parse_qs, urlencode, urlsplit

import requests

try:
    from .env_check import Preflight
    from .remote import parse_share_link
    from .version import VERSION
except ImportError:  # PyInstaller / 直接脚本运行
    from env_check import Preflight
    from remote import parse_share_link
    from version import VERSION

DEFAULT_APPIUM = "http://127.0.0.1:4723"
UA = f"AnswerBitCollector/{VERSION} (+android-host)"
# 系统代理（127.0.0.1:1080 等）不能用于服务端直连，否则会间歇性超时/重置。
_HTTP = requests.Session()
_HTTP.trust_env = False
# 多手机共用一个 Appium Server：全局锁避免多个设备同时各拉一个进程。
_APPIUM_LOCK = threading.Lock()
_APPIUM_PROC: subprocess.Popen | None = None


def slot_id_from_serial(serial: str) -> str:
    """与服务端 farm_service.slot_id_from_serial 保持一致。"""
    raw = str(serial or "").strip()
    return f"serial:{raw}"[:200] if raw else ""


def device_ports(serial: str) -> dict[str, int]:
    """按串号派生稳定、互不冲突的 Appium 端口（重连/重启保持不变）。"""
    digest = hashlib.sha1(str(serial or "").encode("utf-8")).hexdigest()
    index = int(digest[:6], 16) % 500
    return {
        "system_port": 8200 + index,
        "mjpeg_port": 9200 + index,
        "webkit_port": 10200 + index,
    }


def resource_dir() -> str:
    base = getattr(sys, "_MEIPASS", None)
    if base:
        return base
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def load_agent_class():
    """优先按包导入；PyInstaller 单文件里从 scripts/ 数据文件加载。"""
    try:
        from scripts.farm_host_agent import HostAgent  # type: ignore
        return HostAgent
    except ImportError:
        pass
    path = os.path.join(resource_dir(), "scripts", "farm_host_agent.py")
    spec = importlib.util.spec_from_file_location("answerbit_farm_host_agent", path)
    if not spec or not spec.loader:
        raise RuntimeError("找不到 Host Agent：scripts/farm_host_agent.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module.HostAgent


def appium_ready(url: str) -> bool:
    try:
        r = _HTTP.get(url.rstrip("/") + "/status", timeout=2)
        data = r.json()
        value = data.get("value") or data
        return bool(value.get("ready", True))
    except Exception:  # noqa: BLE001
        return False


def adb_serials() -> list[str]:
    try:
        p = subprocess.run(["adb", "devices"], capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=10,
                           creationflags=getattr(subprocess,
                                                 "CREATE_NO_WINDOW", 0))
    except Exception:  # noqa: BLE001
        return []
    if p.returncode != 0:
        return []
    out = []
    for line in (p.stdout or "").splitlines()[1:]:
        parts = line.split()
        if len(parts) >= 2 and parts[1] == "device":
            out.append(parts[0])
    return out


class AndroidHost:
    def __init__(self, app_dir: str, serial: str = "",
                 appium_url: str = DEFAULT_APPIUM):
        # 荣耀等机型需要 libusb 才能让 adb/Appium 看到设备。
        os.environ.setdefault("ADB_LIBUSB", "1")
        self.app_dir = app_dir
        self.serial = str(serial or "").strip()
        self.slot_id = slot_id_from_serial(self.serial)
        self.appium_url = appium_url or DEFAULT_APPIUM
        self.ports = device_ports(self.serial) if self.serial else {
            "system_port": 0, "mjpeg_port": 0, "webkit_port": 0}
        self.online = True
        self.auto_enroll = False
        self.http = requests.Session()
        self.http.trust_env = False
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._agent = None
        self._appium_proc: subprocess.Popen | None = None
        self._logs: deque[str] = deque(maxlen=300)
        self.preflight = Preflight(app_dir)
        self._preflight_items: list[dict] = []
        self._preflight_ready = False
        self._preflight_running = False
        self._preflight_thread: threading.Thread | None = None
        self._reset()

    # ---- 状态 ----
    def _reset(self) -> None:
        self.phase = "idle"
        self.error = ""
        self.qr_png = ""
        self.enrollment_url = ""
        self.auto_enroll = False
        self.device_id = ""
        self.server_status: dict = {}
        self.base = ""
        self.token = ""
        self._agent = None

    def _log(self, message: str) -> None:
        text = str(message).rstrip()
        if not text:
            return
        stamp = time.strftime("%H:%M:%S")
        with self._lock:
            self._logs.append(f"[{stamp}] {text}")

    def state(self) -> dict:
        with self._lock:
            status = dict(self.server_status or {})
            batch = status.get("batch") or {}
            device = status.get("device") or {}
            return {
                "running": bool(self._thread and self._thread.is_alive()),
                "phase": self.phase,
                "error": self.error,
                "qr_png": self.qr_png,
                "enrollment_url": self.enrollment_url,
                "auto_enroll": bool(self.auto_enroll),
                "device_id": self.device_id,
                "serial": self.serial,
                "slot_id": self.slot_id,
                "online": self.online,
                "device_name": device.get("device_name") or device.get("model") or "",
                "device_model": device.get("model") or "",
                "server_status": status,
                "batch_id": batch.get("id") or "",
                "progress": batch.get("progress") or {},
                "summary": batch.get("summary") or {},
                "current_job": status.get("current_job") or None,
                "last_seen": device.get("last_seen") or "",
                "ports": dict(self.ports),
                "logs": list(self._logs),
                "preflight": {
                    "running": self._preflight_running,
                    "ready": self._preflight_ready,
                    "items": list(self._preflight_items),
                    "logs": list(self._logs),
                },
            }

    # ---- 环境检测 / 一键安装 ----
    def check_env(self) -> dict:
        if self._preflight_running:
            return self.state()
        self._preflight_running = True
        self._preflight_ready = False
        self._preflight_items = []
        self._preflight_thread = threading.Thread(
            target=self._preflight_worker, daemon=True, name="android-preflight")
        self._preflight_thread.start()
        return self.state()

    def install_env(self) -> dict:
        if self._preflight_running:
            return self.state()
        self._preflight_running = True
        threading.Thread(target=self._install_worker, daemon=True,
                         name="android-install-env").start()
        return self.state()

    def _auto_start_appium(self, items: list[dict]) -> list[dict]:
        """Appium 已安装但 Server 未运行时自动拉起，再复检一次。

        文档约定「桌面助手会自动启动 Appium」；检测时先处理这个可恢复项，
        避免用户看到「缺少 1 项」还要再点一次「一键安装缺失环境」。
        Appium 未安装时不做任何事，仍按缺失项提示一键安装。
        """
        by_key = {i.get("key"): i for i in items}
        server = by_key.get("appium_server") or {}
        if server.get("ok") or not (by_key.get("appium") or {}).get("ok"):
            return items
        self._log("Appium 已安装但 Server 未运行，自动启动…")
        try:
            self.preflight.start_appium(self._log)
        except Exception as exc:  # noqa: BLE001
            self._log(f"自动启动 Appium 失败：{exc}")
            return items
        return self._preflight_check()

    def _preflight_check(self) -> list[dict]:
        """有串号时只检测该手机；无串号保持旧版单设备检测。"""
        if self.serial:
            return self.preflight.check_all(self._log, serial=self.serial)
        return self.preflight.check_all(self._log)

    def _preflight_install(self, items: list[dict]) -> None:
        if self.serial:
            self.preflight.install_missing(items, self._log, serial=self.serial)
        else:
            self.preflight.install_missing(items, self._log)

    def _preflight_worker(self) -> None:
        try:
            self._log("开始环境检测…")
            items = self._preflight_check()
            items = self._auto_start_appium(items)
            self._preflight_items = items
            self._preflight_ready = all(
                i["ok"] for i in items if i.get("required", True))
            self._log("环境检测完成：" +
                      ("全部就绪" if self._preflight_ready else "仍有缺失项"))
        except Exception as exc:  # noqa: BLE001
            self._log(f"环境检测失败：{exc}")
        finally:
            self._preflight_running = False

    def _install_worker(self) -> None:
        try:
            items = self._preflight_items
            if not items:
                items = self._preflight_check()
                self._preflight_items = items
            self._preflight_install(items)
            items = self._preflight_check()
            self._preflight_items = items
            self._preflight_ready = all(
                i["ok"] for i in items if i.get("required", True))
            self._log("安装后复检完成：" +
                      ("全部就绪" if self._preflight_ready else "仍有缺失项"))
        except Exception as exc:  # noqa: BLE001
            self._log(f"一键安装失败：{exc}")
        finally:
            self._preflight_running = False

    # ---- 外部操作 ----
    def start(self, link: str) -> dict:
        if not self._preflight_ready:
            raise ValueError("请先完成环境检测：缺少的环境安装完成后再启动")
        self.stop(wait=True)
        try:
            base, token = parse_share_link(link)
        except ValueError as exc:
            raise RuntimeError(str(exc)) from exc
        self._reset()
        self.base, self.token = base, token
        stop_event = threading.Event()
        self._stop = stop_event
        self._thread = threading.Thread(target=self._worker, args=(stop_event,),
                                        daemon=True, name="android-host")
        self._thread.start()
        return self.state()

    def stop(self, wait: bool = False) -> dict:
        self._stop.set()
        if self.phase not in ("idle", "error"):
            self.phase = "stopped"
        # 停止后不再展示旧二维码，避免用户误以为还在等待扫码。
        with self._lock:
            self.qr_png = ""
            self.enrollment_url = ""
        agent = self._agent
        if agent is not None:
            try:
                agent.stop()
            except Exception:  # noqa: BLE001
                pass
        if wait and self._thread is not None:
            self._thread.join(timeout=8)
        return self.state()

    # ---- 工作线程 ----
    def _status_path(self) -> str:
        suffix = ""
        if self.slot_id:
            suffix = "?" + urlencode({"slot_id": self.slot_id,
                                      "serial": self.serial})
        return f"/api/collect-share/{self.token}/android/status{suffix}"

    def _enroll_body(self) -> dict:
        body: dict = {}
        if self.serial:
            body["serial"] = self.serial
        if self.slot_id:
            body["slot_id"] = self.slot_id
        return body

    def _adb_shell(self, args: list[str], timeout: int = 15) -> tuple[int, str]:
        try:
            p = subprocess.run(
                ["adb", "-s", self.serial, "shell", *args],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return p.returncode, (p.stdout or "") + (p.stderr or "")
        except Exception as exc:  # noqa: BLE001
            return 1, str(exc)

    def _helper_installed(self) -> bool:
        code, out = self._adb_shell(
            ["pm", "list", "packages", "com.answerbit.helper"], timeout=10)
        return code == 0 and "com.answerbit.helper" in out

    def _trigger_helper_enroll(self, enrollment_url: str) -> bool:
        """桌面端通过 ADB 深链直接唤起 Helper 绑定，省去手机扫码。

        Helper 的 MainActivity 收到 answerbit://enroll 后会立即调用
        /api/farm/enroll，不需要用户在手机上操作；失败时仍保留二维码兜底。
        """
        if not self.serial or not enrollment_url:
            return False
        try:
            code = (parse_qs(urlsplit(enrollment_url).query).get("code")
                    or [""])[0].strip()
            if not code:
                return False
            if not self._helper_installed():
                self._log("未检测到 AnswerBit Helper，保留二维码扫码绑定")
                return False
            deep_link = "answerbit://enroll?" + urlencode(
                {"code": code, "server": self.base})
            # 亮屏/解锁失败不阻断，Helper 的 enroll 在 Activity 创建时就会执行。
            self._adb_shell(["input", "keyevent", "KEYCODE_WAKEUP"])
            self._adb_shell(["wm", "dismiss-keyguard"])
            p = subprocess.run(
                ["adb", "-s", self.serial, "shell",
                 f"am start -W -a android.intent.action.VIEW -d '{deep_link}'"],
                capture_output=True, text=True, encoding="utf-8",
                errors="replace", timeout=20,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            out = (p.stdout or "") + (p.stderr or "")
            if p.returncode == 0 and "Status: ok" in out:
                self._log("已通过桌面自动触发手机 Helper 绑定（无需扫码）")
                return True
            self._log(f"自动触发绑定失败，保留二维码：{out.strip()[:160]}")
        except Exception as exc:  # noqa: BLE001
            self._log(f"自动触发绑定异常，保留二维码：{exc}")
        return False

    def _slot_status(self, status: dict) -> dict:
        for item in status.get("slots") or []:
            if item.get("slot_id") == self.slot_id:
                return item
        return {}

    def _server_api(self, method: str, path: str, body: dict | None = None,
                    timeout: int = 30) -> dict:
        url = self.base.rstrip("/") + path
        r = self.http.request(method, url, json=body, timeout=timeout,
                             headers={"User-Agent": UA,
                                      "Accept": "application/json"})
        try:
            data = r.json()
        except ValueError:
            data = {}
        if r.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else ""
            raise RuntimeError(detail or f"服务端返回 HTTP {r.status_code}")
        return data if isinstance(data, dict) else {}

    def _worker(self, stop_event: threading.Event) -> None:
        try:
            self._run(stop_event)
        except Exception as exc:  # noqa: BLE001
            self.phase = "error"
            self.error = str(exc)[:400]
            self._log(f"失败：{self.error}")
        finally:
            if stop_event.is_set() and self.phase not in ("error", "finished"):
                self.phase = "stopped"
            self._log("安卓采集线程结束")

    def _run(self, stop_event: threading.Event) -> None:
        token = self.token
        # 绑定码生成前已存在的设备不算“这次扫码”；否则重新绑定时会提前
        # 拿到旧设备并启动 Agent。同一槽位重绑会复用 device_id，所以还要
        # 看 last_seen/绑定码状态是否在本轮二维码生成之后更新。
        baseline_device_id = ""
        baseline_seen = ""
        try:
            current = self._server_api("GET", self._status_path())
            device0 = current.get("device") or {}
            baseline_device_id = str(device0.get("device_id") or "")
            baseline_seen = str(device0.get("last_seen") or "")
        except Exception:  # noqa: BLE001
            pass
        qr_requested_at = time.time()
        self.phase = "qr"
        self._log(f"申请绑定二维码：{self.base}")
        qr = self._server_api(
            "POST", f"/api/collect-share/{token}/android/enrollment-code",
            self._enroll_body())
        qr_active_seen = False
        with self._lock:
            self.qr_png = str(qr.get("qr_png") or "")
            self.enrollment_url = str(qr.get("enrollment_url") or "")
        self.auto_enroll = self._trigger_helper_enroll(
            str(qr.get("enrollment_url") or ""))
        self.phase = "waiting_scan"
        target = f"（{self.serial}）" if self.serial else ""
        if self.auto_enroll:
            self._log(f"等待手机自动绑定完成{target}（无需扫码）")
        else:
            self._log(f"请用手机 AnswerBit Helper 扫描小组件里的二维码{target}")

        device: dict = {}
        deadline = time.time() + 15 * 60
        qr_refresh_at = time.time() + 4 * 60   # 绑定码 5 分钟有效，提前刷新
        while not stop_event.is_set() and time.time() < deadline:
            try:
                if time.time() >= qr_refresh_at:
                    qr = self._server_api(
                        "POST",
                        f"/api/collect-share/{token}/android/enrollment-code",
                        self._enroll_body())
                    with self._lock:
                        self.qr_png = str(qr.get("qr_png") or "")
                        self.enrollment_url = str(
                            qr.get("enrollment_url") or "")
                    self.auto_enroll = self._trigger_helper_enroll(
                        str(qr.get("enrollment_url") or ""))
                    qr_refresh_at = time.time() + 4 * 60
                    self._log("二维码已刷新（其他手机的码不受影响）")
                status = self._server_api("GET", self._status_path())
                with self._lock:
                    self.server_status = status
                device = status.get("device") or {}
                new_device_id = str(device.get("device_id") or "")
                last_seen = str(device.get("last_seen") or "")
                slot = self._slot_status(status)
                qr_active = bool(slot.get("qr_active"))
                if qr_active:
                    qr_active_seen = True
                scan_done = bool(new_device_id) and (
                    new_device_id != baseline_device_id
                    or (last_seen and last_seen != baseline_seen)
                    or (qr_active_seen and not qr_active)
                )
                if scan_done:
                    break
            except Exception as exc:  # noqa: BLE001
                self._log(f"等待扫码：{exc}")
            stop_event.wait(2)
        if stop_event.is_set():
            return
        if not device.get("device_id"):
            raise RuntimeError("等待手机扫码超时（15 分钟）")

        self.device_id = str(device["device_id"])
        self._log(
            f"{'自动绑定成功' if self.auto_enroll else '扫码成功'}："
            f"{device.get('device_name') or self.device_id}")
        # 扫码成功后二维码即失效，不再展示，避免误以为还在等待扫码。
        with self._lock:
            self.qr_png = ""
            self.enrollment_url = ""

        serial = str(device.get("adb_serial") or "").strip() or self.serial
        if not serial:
            serials = adb_serials()
            if len(serials) == 1:
                serial = serials[0]
            elif not serials:
                raise RuntimeError("电脑没有检测到 ADB 手机，请检查 USB 线和调试授权")
            else:
                raise RuntimeError(
                    "二维码未绑定串号且检测到多台手机，请从设备列表单独启动")
        if self.serial and serial and serial != self.serial:
            raise RuntimeError(
                f"扫码手机串号 {serial} 与目标手机 {self.serial} 不一致，请检查是否扫错码")
        self.serial = serial
        self.slot_id = self.slot_id or slot_id_from_serial(serial)
        self.ports = device_ports(serial)
        self._log(f"ADB 串号：{serial} · systemPort={self.ports['system_port']}")

        if stop_event.is_set():
            return
        self.phase = "starting"
        self._ensure_appium(stop_event)
        if stop_event.is_set():
            return
        self._log("Appium 已就绪，启动 Host Agent")
        HostAgent = load_agent_class()
        args = SimpleNamespace(
            server=self.base, device_id=self.device_id, token="",
            host_token="", share_token=token, serial=serial,
            appium=self.appium_url, execute=True, apk_dir="", interval=3,
            system_port=self.ports["system_port"],
            mjpeg_port=self.ports["mjpeg_port"],
            webkit_port=self.ports["webkit_port"],
            log_fn=self._log, stop_event=stop_event,
        )
        agent = HostAgent(args)
        self._agent = agent
        self.phase = "running"
        threading.Thread(target=agent.run_forever, daemon=True,
                         name="android-agent").start()

        while not stop_event.is_set():
            try:
                status = self._server_api("GET", self._status_path())
                with self._lock:
                    self.server_status = status
                summary = (status.get("batch") or {}).get("summary") or {}
                if summary.get("finished"):
                    # 没有待执行任务：明确结束，不再刷 [env] READY。
                    self._log(
                        "本批次已结束：成功 %s · 失败 %s · 跳过 %s" % (
                            summary.get("success", 0),
                            summary.get("failed", 0),
                            summary.get("skipped", 0)))
                    self.phase = "finished"
                    stop_event.set()
                    break
            except Exception as exc:  # noqa: BLE001
                self._log(f"状态刷新失败：{exc}")
            stop_event.wait(3)

    def _ensure_appium(self, stop_event: threading.Event) -> None:
        """多台手机共用一个 Appium Server：全局锁保证只拉起一个进程。"""
        global _APPIUM_PROC
        with _APPIUM_LOCK:
            if appium_ready(self.appium_url):
                return
            if _APPIUM_PROC is not None and _APPIUM_PROC.poll() is None:
                deadline = time.time() + 30
                while time.time() < deadline:
                    if stop_event.is_set():
                        return
                    if appium_ready(self.appium_url):
                        return
                    time.sleep(0.5)
                raise RuntimeError("Appium 进程已启动但 30 秒内未就绪")
            exe = shutil.which("appium") or shutil.which("appium.cmd")
            if not exe:
                raise RuntimeError("找不到 appium 命令，请先安装 Appium 2")
            log_path = os.path.join(self.app_dir, "appium-android.log")
            logf = open(log_path, "a", encoding="utf-8", buffering=1)
            env = os.environ.copy()
            env["ADB_LIBUSB"] = "1"
            args = ["--log-level", "info", "--log", log_path]
            if exe.lower().endswith((".cmd", ".bat")):
                cmd = [os.environ.get("COMSPEC", "cmd.exe"), "/c", exe] + args
            else:
                cmd = [exe] + args
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            _APPIUM_PROC = subprocess.Popen(
                cmd, stdout=logf, stderr=subprocess.STDOUT, env=env,
                creationflags=flags,
            )
            self._appium_proc = _APPIUM_PROC
            self._log(f"正在启动 Appium：{exe}")
            deadline = time.time() + 30
            while time.time() < deadline:
                if stop_event.is_set():
                    return
                if _APPIUM_PROC.poll() is not None:
                    raise RuntimeError(f"Appium 启动失败，日志：{log_path}")
                if appium_ready(self.appium_url):
                    return
                time.sleep(0.5)
            raise RuntimeError(f"Appium 30 秒内未就绪，日志：{log_path}")


def adb_model(serial: str) -> str:
    """读取手机型号；失败不影响设备卡片，只显示串号。"""
    try:
        p = subprocess.run(
            ["adb", "-s", serial, "shell", "getprop", "ro.product.model"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=8,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
        return (p.stdout or "").strip()[:120] if p.returncode == 0 else ""
    except Exception:  # noqa: BLE001
        return ""


class AndroidHostManager:
    """多手机托管：每台手机一个稳定槽位、独立 AndroidHost/线程/日志/停止开关。"""

    def __init__(self, app_dir: str):
        # 荣耀等机型需要 libusb；必须在第一次 adb devices 前设置。
        os.environ.setdefault("ADB_LIBUSB", "1")
        self.app_dir = app_dir
        self.appium_url = DEFAULT_APPIUM
        self._lock = threading.RLock()
        self._hosts: dict[str, AndroidHost] = {}
        self._models: dict[str, str] = {}
        self._online: set[str] = set()
        self._discovery_stop = threading.Event()
        self._discovery_thread: threading.Thread | None = None
        self.scan()

    # ---- 发现 ----
    def _model_for(self, serial: str) -> str:
        if serial not in self._models:
            self._models[serial] = adb_model(serial)
        return self._models[serial]

    def scan(self) -> dict:
        serials = adb_serials()
        with self._lock:
            for serial in serials:
                if serial not in self._hosts:
                    self._hosts[serial] = AndroidHost(
                        self.app_dir, serial=serial, appium_url=self.appium_url)
                self._hosts[serial].online = True
            for serial, host in self._hosts.items():
                host.online = serial in serials
            self._online = set(serials)
        return self.state()

    def start_discovery(self, interval: float = 5.0) -> None:
        if self._discovery_thread and self._discovery_thread.is_alive():
            return
        self._discovery_stop.clear()

        def loop() -> None:
            while not self._discovery_stop.wait(interval):
                try:
                    self.scan()
                except Exception:  # noqa: BLE001
                    pass

        self._discovery_thread = threading.Thread(
            target=loop, daemon=True, name="android-discovery")
        self._discovery_thread.start()

    # ---- 设备选择 ----
    def hosts(self) -> list[AndroidHost]:
        with self._lock:
            return list(self._hosts.values())

    def host(self, serial: str) -> AndroidHost | None:
        with self._lock:
            return self._hosts.get(str(serial or "").strip())

    def _one(self, serial: str = "") -> AndroidHost:
        serial = str(serial or "").strip()
        if serial:
            host = self.host(serial)
            if not host:
                raise ValueError(f"未找到手机：{serial}")
            return host
        hosts = self.hosts()
        if len(hosts) == 1:
            return hosts[0]
        if not hosts:
            raise ValueError("未检测到 ADB 手机，请连接 USB 并开启调试授权")
        raise ValueError("检测到多台手机，请指定串号后操作")

    def _device_state(self, host: AndroidHost) -> dict:
        data = host.state()
        data["name"] = self._model_for(host.serial) or host.serial or "手机"
        data["online"] = host.online
        data["slot_id"] = host.slot_id
        return data

    def state(self) -> dict:
        with self._lock:
            hosts = list(self._hosts.values())
        devices = [self._device_state(h) for h in hosts]
        running = [d for d in devices if d.get("running")]
        online = [d for d in devices if d.get("online")]
        primary = (running[0] if running else
                   (online[0] if online else (devices[0] if devices else None)))
        base = dict(primary) if primary else {
            "running": False, "phase": "idle", "error": "", "qr_png": "",
            "enrollment_url": "", "device_id": "", "serial": "",
            "slot_id": "", "online": False, "server_status": {},
            "logs": [], "ports": {},
            "preflight": {"running": False, "ready": False,
                          "items": [], "logs": []},
        }
        base["devices"] = devices
        base["device_count"] = len(devices)
        base["online_count"] = len(online)
        base["multi_device"] = True
        return base

    # ---- 外部操作 ----
    def check_env(self, serial: str = "") -> dict:
        serial = str(serial or "").strip()
        if not serial:
            for host in self.hosts():
                if host.online:
                    host.check_env()
            return self.state()
        host = self._one(serial)
        host.check_env()
        return self.state()

    def install_env(self, serial: str = "") -> dict:
        serial = str(serial or "").strip()
        if not serial:
            for host in self.hosts():
                if host.online:
                    host.install_env()
            return self.state()
        host = self._one(serial)
        host.install_env()
        return self.state()

    def start(self, link: str, serial: str = "") -> dict:
        host = self._one(serial)
        host.start(link)
        return self.state()

    def stop(self, serial: str = "", wait: bool = False) -> dict:
        serial = str(serial or "").strip()
        if serial:
            self._one(serial).stop(wait=wait)
            return self.state()
        for host in self.hosts():
            host.stop(wait=wait)
        return self.state()

    def start_all(self, link: str) -> dict:
        errors = []
        for host in self.hosts():
            if not host.online:
                continue
            try:
                host.start(link)
            except Exception as exc:  # noqa: BLE001 单台失败不影响其他手机
                errors.append(f"{host.serial}: {exc}")
        state = self.state()
        state["errors"] = errors
        return state

    def stop_all(self, wait: bool = False) -> dict:
        for host in self.hosts():
            try:
                host.stop(wait=wait)
            except Exception:  # noqa: BLE001
                pass
        return self.state()

    def shutdown(self) -> None:
        self._discovery_stop.set()
        self.stop_all(wait=False)


__all__ = ["AndroidHost", "AndroidHostManager", "appium_ready", "adb_serials",
           "adb_model", "device_ports", "resource_dir",
           "slot_id_from_serial"]
