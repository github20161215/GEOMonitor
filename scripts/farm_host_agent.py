#!/usr/bin/env python3
"""AnswerBit Farm Host Agent（Windows / ADB / Appium 2 / UiAutomator2）。

职责：
- 轮询 /api/farm/devices/{id}/host-commands；
- 检查 Host/ADB/Appium/UiAutomator2/Appium Settings/AI App 并上报环境；
- Helper 点击“开始采集”后，创建 UiAutomator2 Session，自动输入/发送/等待/分享；
- 有分享链接时由 Helper App 回传；无分享入口时 Host 直接回传当前可见正文、
  信源 URL 和手机截图。

依赖（Host 机器）：
  pip install requests Appium-Python-Client
  Appium 2 + uiautomator2 driver + adb

注意：不同 AI App 的控件选择器需要按真机/版本校准；本脚本提供通用流程与
平台包名，默认 `--check-only`，只有显式 `--execute` 才操作手机。
"""
from __future__ import annotations

import argparse
import base64
import hashlib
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
from urllib.parse import urlparse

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
# 无可见键盘的自动化输入法：避免百度/搜狗键盘弹出导致页面位移、
# 输入框重建（stale）和发送按钮坐标失效。
AUTOMATION_IMES = (
    "io.appium.settings/.UnicodeIME",
    "com.android.adbkeyboard/.AdbIME",
)
# 直接回传时不能当回答的界面/登录/封禁文案。
UI_NOISE_TEXTS = {
    "null", "对话列表", "创建新对话", "豆包", "搜索", "开启语音播报",
    "导航按钮", "快速", "进阶", "更多输入方式", "切换至语音输入",
    "发送讯息", "发送消息", "模型回答自动朗读开关-开",
    "语音通话模式入口", "抽屉页入口", "临时对话模式开关-关", "元宝",
    "活动小窗", "AI创作", "拍题答疑", "AI录音笔", "快速和千问Go!模式切换",
    "千问Go!", "打开侧边栏", "开启自动语音朗读", "我是千问",
    "为你答疑", "办事", "创作，随时找我聊天", "思考研究", "工作助理",
    "AI生视频",
    "你好，我能帮什么忙吗？", "你好，我能帮什么忙", "发送消息",
    # Kimi 免费额度用尽后的页面文案（不是回答）
    "开启新会话", "额度已用尽", "去升级", "尽管问，带图也行",
    "内容由 AI 生成", "内容由AI生成", "升级会员", "购买会员",
}
LOGIN_MARKERS = (
    "账号已被禁言", "违反用户使用规范", "请登录", "扫码登录",
    "手机号登录", "验证码", "登录后", "立即登录", "未登录",
    "账号异常", "账号存在风险", "登录/注册",
)
# 额度/会员限制提示：出现即视为没有生成回答，不能当正文入库。
QUOTA_MARKERS = (
    "额度已用尽", "额度不足", "余额不足", "免费额度已用完",
    "免费额度已用尽", "今日免费额度", "对话数已达上限",
)
# 不是回答的界面：千问 AI 生图模板库 / 手机桌面应用抽屉。
UI_JUNK_MARKERS = (
    "积分特惠", "人用过", "会员5折起", "图片超清", "爆款复刻",
    "描述你想要的画面", "一键同款", "测一测",
    "第 1 屏，共 2 屏", "双指上滑即可展示服务卡片",
    "远程协助", "我的荣耀", "荣耀亲选", "未成年人模式", "条通知",
)
# ---- 新会话保证 ----
# 各 App 的「新建会话」入口（text / content-desc）。豆包冷启动会恢复上次
# 对话，不显式新建就会把问题写进上一轮，答案被上文污染。
NEW_CHAT_MARKERS = {
    "com.larus.nova": ("创建新对话",),
    "com.aliyun.tongyi": ("新建对话",),
    "com.deepseek.chat": ("开启新对话", "新对话"),
    "com.tencent.hunyuan.app.chat": ("新建对话",),
    "com.moonshot.kimichat": (),  # Kimi 首页即新会话，无独立按钮
}
NEW_CHAT_DIRECT = {"com.larus.nova", "com.aliyun.tongyi"}
NEW_CHAT_GENERIC = ("新建对话", "新对话", "创建新对话",
                    "开启新对话", "新建会话", "新聊天")
CONVERSATION_MARKERS = ("重新生成", "继续生成", "停止生成", "停止回答")
DRAWER_MARKERS = ("抽屉页入口", "打开侧边栏", "对话列表", "导航按钮")
# 各 App 首页/新会话页的特征文案。只有看到这些才算「新会话」，
# 不能只凭「没看到分享/重新生成」——旧对话的操作栏可能在屏幕外。
NEW_SESSION_MARKERS = {
    "com.larus.nova": ("有什么我能帮你的吗", "为你推荐"),
    "com.aliyun.tongyi": ("我是千问", "为你答疑"),
    "com.moonshot.kimichat": ("尽管问", "新建项目"),
    "com.tencent.hunyuan.app.chat": ("Hi，", "使用AI功能"),
    "com.deepseek.chat": ("你好，我能帮什么忙", "你好，让我们开始聊天吧",
                          "欢迎回来"),
}
HOME_MARKERS = tuple(dict.fromkeys(
    marker for markers in NEW_SESSION_MARKERS.values() for marker in markers))

# 判断回答是否离题时忽略的通用疑问词。
RELEVANCE_STOPGRAMS = {
    "什么", "怎么", "怎样", "如何", "哪些", "哪个", "是否", "有没",
    "没有", "可以", "会不会", "是不是", "这个", "那个", "请问",
}


def ports_for_serial(serial: str) -> dict[str, int]:
    """多设备端口隔离：与桌面端 desktop/android_host.py 使用同一算法。"""
    digest = hashlib.sha1(str(serial or "").encode("utf-8")).hexdigest()
    index = int(digest[:6], 16) % 500
    return {"system_port": 8200 + index,
            "mjpeg_port": 9200 + index,
            "webkit_port": 10200 + index}


CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class NoShareLink(RuntimeError):
    """回答已完成但页面没有分享入口（例如千问购物/Agent 回答）。"""

    def __init__(self, message, direct_payload=None):
        super().__init__(message)
        self.direct_payload = dict(direct_payload or {})


def run(cmd, timeout=30):
    try:
        p = subprocess.run(cmd, capture_output=True, text=True,
                           encoding="utf-8", errors="replace", timeout=timeout,
                           # 桌面助手是无窗口 EXE；不加这个 adb 子进程会不断闪 cmd 框。
                           creationflags=CREATE_NO_WINDOW)
        return p.returncode, (p.stdout or "") + (p.stderr or "")
    except Exception as exc:  # noqa: BLE001
        return 1, f"{type(exc).__name__}: {exc}"


def run_bytes(cmd, timeout=30):
    try:
        p = subprocess.run(
            cmd, capture_output=True, timeout=timeout,
            creationflags=CREATE_NO_WINDOW,
        )
        return p.returncode, p.stdout or b"", p.stderr or b""
    except Exception as exc:  # noqa: BLE001
        return 1, b"", str(exc).encode("utf-8", "replace")


class HostAgent:
    def __init__(self, args):
        self.server = args.server.rstrip("/")
        self.device_id = args.device_id
        self.token = args.token
        self.host_token = (getattr(args, "host_token", "") or "").strip()
        self.share_token = (getattr(args, "share_token", "") or "").strip()
        self.serial = args.serial
        default_ports = ports_for_serial(self.serial)
        self.system_port = int(getattr(args, "system_port", 0)
                               or default_ports["system_port"])
        self.mjpeg_port = int(getattr(args, "mjpeg_port", 0)
                              or default_ports["mjpeg_port"])
        self.webkit_port = int(getattr(args, "webkit_port", 0)
                               or default_ports["webkit_port"])
        self.appium_url = args.appium.rstrip("/")
        self.execute = args.execute
        self.apk_dir = args.apk_dir
        self.interval = max(2, args.interval)
        # 桌面助手托管时：日志回调 + 可停止事件；CLI 运行保持原行为。
        self.log_fn = getattr(args, "log_fn", None)
        self.stop_event = (getattr(args, "stop_event", None)
                           or threading.Event())
        self._ime_before = ""
        # 忽略 Windows 系统代理：采集主机常开 127.0.0.1:1080 等本地代理，
        # 但服务端 geo.zs-sy.com 必须直连，否则会间歇性超时/连接重置。
        self.http = requests.Session()
        self.http.trust_env = False

    def log(self, message):
        if self.log_fn is not None:
            try:
                self.log_fn(str(message))
                return
            except Exception:  # noqa: BLE001
                pass
        print(message, flush=True)

    def stop(self):
        self.stop_event.set()

    # ---- 输入法管理 ----
    def _current_ime(self) -> str:
        code, out = run([
            "adb", "-s", self.serial, "shell", "settings", "get", "secure",
            "default_input_method",
        ], timeout=10)
        return (out or "").strip()

    def _ime_list(self) -> list[str]:
        code, out = run([
            "adb", "-s", self.serial, "shell", "ime", "list", "-s",
        ], timeout=10)
        return [line.strip() for line in (out or "").splitlines()
                if line.strip()]

    def _ensure_automation_ime(self) -> bool:
        """切到无可见键盘的输入法，避免键盘弹出改布局/重建输入框。"""
        current = self._current_ime()
        if current in AUTOMATION_IMES:
            if not self._ime_before:
                self._ime_before = current
            return True
        if not self._ime_before:
            self._ime_before = current
        available = self._ime_list()
        for ime in AUTOMATION_IMES:
            if ime not in available:
                continue
            code, out = run([
                "adb", "-s", self.serial, "shell", "ime", "set", ime,
            ], timeout=10)
            if self._current_ime() == ime:
                self.log(f"[ime] 自动化输入法：{ime}")
                return True
            self.log(f"[ime] 切换输入法失败：{(out or '').strip()[:160]}")
        self.log("[ime] 未找到自动化输入法（Appium UnicodeIME/ADBKeyboard），"
                 "继续使用当前输入法")
        return False

    def _restore_ime(self) -> None:
        previous = (self._ime_before or "").strip()
        if not previous or self._current_ime() == previous:
            return
        code, _out = run([
            "adb", "-s", self.serial, "shell", "ime", "set", previous,
        ], timeout=10)
        if code == 0:
            self.log(f"[ime] 已恢复输入法：{previous}")

    def headers(self):
        headers = {"Accept": "application/json"}
        # 一键采集：直接带分享 token（与桌面小组件同一凭据）
        if self.share_token:
            headers["X-Share-Token"] = self.share_token
        token = self.host_token or self.token
        if token:
            headers["Authorization"] = f"Bearer {token}"
        return headers

    def api(self, method, path, body=None, timeout=20):
        url = self.server + "/api/farm" + path
        r = self.http.request(method, url, headers=self.headers(),
                              json=body, timeout=timeout)
        if r.status_code >= 400:
            raise RuntimeError(f"HTTP {r.status_code}: {r.text[:300]}")
        return r.json() if r.text.strip() else {}

    def capture_screen_b64(self) -> str:
        """直接通过 adb 抓当前屏幕，不依赖 Appium screenshot 接口。"""
        code, out, err = run_bytes(
            ["adb", "-s", self.serial, "exec-out", "screencap", "-p"],
            timeout=20,
        )
        if code == 0 and out.startswith(b"\x89PNG\r\n\x1a\n"):
            return base64.b64encode(out).decode("ascii")
        self.log(
            "[direct] 屏幕截图失败："
            + (err or out)[:160].decode("utf-8", "replace")
        )
        return ""

    @staticmethod
    def _direct_payload_from_texts(texts, query: str) -> dict:
        norm = lambda s: re.sub(
            r"[\s？?！!。.，,、；;：:/／]+", "", str(s or "")
        ).lower()
        qn = norm(query)
        urls: list[str] = []
        lines: list[str] = []
        seen = set()
        noise = {
            "分享", "分享回答", "分享与模型的对话", "复制", "复制链接",
            "复制文本", "生成图片", "保存图片", "分享至", "更多",
            "停止", "发送", "重新生成", "继续生成", "新对话", "新建对话",
            "下载APP", "打开APP", "登录", "设置", "我的", "返回",
            *UI_NOISE_TEXTS,
        }
        for value in texts:
            text = re.sub(r"\s+", " ", str(value or "")).strip()
            if not text:
                continue
            urls.extend(re.findall(
                r'https?://[^\s，。；、）)\]"\']+', text))
            n = norm(text)
            if not n or (qn and (n == qn or (qn in n and len(n) <= len(qn) + 20))):
                continue
            if text in noise or re.fullmatch(r"\d{1,2}:\d{2}", text):
                continue
            if text in seen:
                continue
            seen.add(text)
            lines.append(text)
        urls = list(dict.fromkeys(urls))[:200]
        answer_text = "\n".join(lines)[:100_000]
        if any(marker in answer_text for marker in LOGIN_MARKERS):
            # 登录/封禁/验证码页面不是回答；清空正文，由调用方标记失败。
            answer_text = ""
        if any(marker in answer_text for marker in QUOTA_MARKERS):
            # 额度用尽/会员限制页面不是回答；清空正文，由调用方标记失败。
            answer_text = ""
        if any(marker in answer_text for marker in UI_JUNK_MARKERS):
            # 千问生图模板库/手机桌面不是回答；清空正文，由调用方标记失败。
            answer_text = ""
        return {
            "answer_text": answer_text,
            "citations": urls,
            "screenshot_b64": "",
            "complete": True,
            "source": "android_screen",
        }

    @staticmethod
    def _query_relevant(text: str, query: str) -> bool:
        """正文是否和问题相关：用问题里的 2-4 字片段做覆盖检查。

        纯 UI 文案（相册模板、桌面应用名）通常不含问题关键词；真实回答
        至少会重复品牌/产品/机构等实体。问题太短时不做限制。
        """
        def norm(s: str) -> str:
            return re.sub(
                r"[\s？?！!。.，,、；;：:/／\-_（）()\[\]【】\"']+",
                "", str(s or "")).lower()

        q, t = norm(query), norm(text)
        if len(q) < 4 or not t:
            return True
        grams = set()
        for n in (2, 3, 4):
            for i in range(len(q) - n + 1):
                gram = q[i:i + n]
                if gram.isdigit() or gram in RELEVANCE_STOPGRAMS:
                    continue
                grams.add(gram)
        if not grams:
            return True
        hits = [gram for gram in grams if gram in t]
        if any(len(gram) >= 4 for gram in hits):
            return True
        return len(hits) >= 2

    @staticmethod
    def _direct_payload_is_valid(payload: dict, query: str = "") -> bool:
        text = (payload.get("answer_text") or "").strip()
        if len(text) < 10:
            return False
        if any(marker in text for marker in LOGIN_MARKERS):
            return False
        if any(marker in text for marker in QUOTA_MARKERS):
            return False
        if any(marker in text for marker in UI_JUNK_MARKERS):
            return False
        if query and not HostAgent._query_relevant(text, query):
            return False
        return True

    def _direct_payload_from_driver(self, driver, query: str) -> dict:
        """从当前可见控件提取正文和 URL；失败时仍返回截图。"""
        texts: list[str] = []
        try:
            from appium.webdriver.common.appiumby import AppiumBy
            elements = driver.find_elements(
                AppiumBy.XPATH, "//*[@text or @content-desc]")
            rows = []
            for el in elements:
                try:
                    if not el.is_displayed():
                        continue
                    text = (el.get_attribute("text") or
                            el.get_attribute("content-desc") or
                            el.text or "").strip()
                    if not text:
                        continue
                    rect = getattr(el, "rect", {}) or {}
                    rows.append((
                        int(rect.get("y") or 0),
                        int(rect.get("x") or 0),
                        text,
                    ))
                except Exception:  # noqa: BLE001
                    continue
            rows.sort(key=lambda row: (row[0], row[1]))
            texts = [row[2] for row in rows]
        except Exception as exc:  # noqa: BLE001
            self.log(f"[direct] 读取页面文本失败：{exc}")
        payload = self._direct_payload_from_texts(texts, query)
        payload["screenshot_b64"] = self.capture_screen_b64()
        return payload

    def _direct_payload_from_adb(self, query: str) -> dict:
        """DeepSeek 等 Compose 页面用 uiautomator dump 兜底提取可见文本。"""
        texts: list[str] = []
        code, out = run([
            "adb", "-s", self.serial, "shell", "uiautomator", "dump",
            "--compressed", "/sdcard/answerbit-direct.xml",
        ], timeout=20)
        if code == 0:
            code, xml = run([
                "adb", "-s", self.serial, "shell", "cat",
                "/sdcard/answerbit-direct.xml",
            ], timeout=20)
            if code == 0 and xml.strip():
                try:
                    root = ET.fromstring(xml)
                    rows = []
                    for node in root.iter("node"):
                        text = (node.attrib.get("text") or
                                node.attrib.get("content-desc") or "").strip()
                        if not text:
                            continue
                        m = re.search(
                            r"\[(\d+),(\d+)\]\[(\d+),(\d+)\]",
                            node.attrib.get("bounds") or "",
                        )
                        y = int(m.group(2)) if m else 0
                        x = int(m.group(1)) if m else 0
                        rows.append((y, x, text))
                    rows.sort(key=lambda row: (row[0], row[1]))
                    texts = [row[2] for row in rows]
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[direct] 解析 uiautomator dump 失败：{exc}")
        payload = self._direct_payload_from_texts(texts, query)
        payload["screenshot_b64"] = self.capture_screen_b64()
        payload["source"] = "android_adb_screen"
        return payload

    def _no_share(self, message: str, *, driver=None, query: str = "",
                  package: str = "") -> NoShareLink:
        current = self.current_package(driver)
        if package and current and current != package:
            self.log(
                f"[direct] 当前前台不是 {package}（{current}），"
                "不用其它应用/桌面文字冒充回答"
            )
            return NoShareLink(message + "（当前不在目标应用）", None)
        payload = (
            self._direct_payload_from_driver(driver, query)
            if driver is not None else self._direct_payload_from_adb(query)
        )
        if not self._direct_payload_is_valid(payload, query):
            self.log(
                "[direct] 未取得有效回答（疑似登录页/界面文案/封禁提示/与问题无关），"
                "标记跳过而不是写入假回答"
            )
            return NoShareLink(message, None)
        self.log(
            "[direct] 无分享入口，准备直接回传："
            f"正文 {len(payload.get('answer_text') or '')} 字 · "
            f"信源 {len(payload.get('citations') or [])} 条 · "
            f"截图 {'有' if payload.get('screenshot_b64') else '无'}"
        )
        return NoShareLink(message, payload)

    def send_direct_result(self, job_id: str, payload: dict) -> dict:
        if not payload:
            raise RuntimeError("无内容可回传")
        body = {"device_id": self.device_id, **payload}
        try:
            return self.api(
                "POST", f"/jobs/{job_id}/direct-result", body, timeout=90)
        except RuntimeError as exc:
            # 截图本身有问题（过大/非法）时，正文和信源仍然有价值：
            # 去掉截图重传一次，避免整条结果被当成“无内容”跳过。
            reason = str(exc)
            if body.get("screenshot_b64") and (
                    "screenshot_too_large" in reason
                    or "invalid_screenshot" in reason):
                self.log("[direct] 截图被服务端拒绝，改为只回传正文/信源")
                retry = dict(body)
                retry["screenshot_b64"] = ""
                return self.api(
                    "POST", f"/jobs/{job_id}/direct-result", retry,
                    timeout=90)
            raise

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
            r = self.http.get(self.appium_url + "/status", timeout=3)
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
            "adb_serial": self.serial,
            "log": f"Host 检查：adb={'ok' if online else 'down'} / "
                   f"packages={len(packages)}",
        }
        try:
            return self.api("POST",
                            f"/devices/{self.device_id}/environment/check", env)
        except Exception as exc:  # noqa: BLE001
            self.log(f"[env] 上报失败：{exc}")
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
                    self.log(f"[repair] 安装 {name}: {path}")
                    run(["adb", "-s", self.serial, "install", "-r", "-g", path],
                        timeout=120)
        if not self.appium_ready():
            self.log("[repair] Appium 未运行；请先启动 appium 或使用 --start-appium")
        return self.check_environment()

    # ---- Appium 执行 ----
    def _driver(self, app_package):
        try:
            from appium import webdriver
            from appium.options.android import UiAutomator2Options
            from appium.webdriver.client_config import AppiumClientConfig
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
        # 多手机共用 127.0.0.1:4723 的 Appium Server，每台手机必须使用
        # 独立的 UiAutomator2/Chromedriver 端口，避免 Session 互相踩踏。
        options.set_capability("appium:systemPort", self.system_port)
        options.set_capability("appium:mjpegServerPort", self.mjpeg_port)
        options.set_capability("appium:webkitDebugProxyPort", self.webkit_port)
        # 豆包等 App 会先进入启动页/上次会话，launcher alias 不会保持前台；
        # 不限制等待具体 Activity，否则 Session 会报 never started。
        options.set_capability("appium:appWaitActivity", "*")
        options.set_capability("appium:androidInstallTimeout", 300000)
        # 单条 Appium HTTP 命令最多等 60 秒：Ui2 卡死/页面无响应时快速失败，
        # 不允许分享面板、找按钮这类调用无限挂住整批任务。
        client_config = AppiumClientConfig(self.appium_url, timeout=60)
        return webdriver.Remote(
            self.appium_url, options=options, client_config=client_config)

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

    def current_package(self, driver=None) -> str:
        """当前前台包名：优先 Appium，失败再用 dumpsys window 兜底。"""
        if driver is not None:
            try:
                pkg = getattr(driver, "current_package", "")
                if callable(pkg):
                    pkg = pkg()
                pkg = str(pkg or "").strip()
                if pkg:
                    return pkg
            except Exception:  # noqa: BLE001
                pass
        code, out = self.adb("shell", "dumpsys", "window", "windows")
        text = out or ""
        for pattern in (r"mCurrentFocus=.*?\s([A-Za-z0-9_.]+)/",
                        r"mFocusedApp=.*?\s([A-Za-z0-9_.]+)/"):
            m = re.search(pattern, text)
            if m:
                return m.group(1)
        return ""

    def wait_foreground(self, driver, package: str, timeout: float = 6) -> bool:
        deadline = time.time() + timeout
        while time.time() < deadline:
            current = self.current_package(driver)
            if not current or current == package:
                # 读不到前台包名时不阻塞，避免兼容性问题误杀任务。
                return True
            try:
                driver.activate_app(package)
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1)
        current = self.current_package(driver)
        return not current or current == package

    def ensure_foreground(self, driver, package: str) -> None:
        """回答期间前台被桌面/其他应用抢走时，拉回目标 App 一次。"""
        current = self.current_package(driver)
        if not current or current == package:
            return
        self.log(f"[job] 前台已离开 {package}：{current}，尝试拉回")
        try:
            driver.activate_app(package)
        except Exception:  # noqa: BLE001
            pass
        time.sleep(2)
        current = self.current_package(driver)
        if current and current != package:
            raise RuntimeError(
                f"前台应用已离开 {package}（当前 {current}），停止采集避免写入界面文案")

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
            if "http" in decoded:
                value = decoded
        except Exception:  # noqa: BLE001
            pass
        # Kimi 等平台复制的是“点击查看 Kimi 的对话 https://…”整段文本，
        # 不能要求剪贴板以 http 开头，直接从文本里提取第一个 URL。
        m2 = re.search(r'https?://[^\s，。；、）)"\']+', value or "")
        return m2.group(0) if m2 else ""

    @staticmethod
    def _link_matches_platform(platform: str, url: str) -> bool:
        try:
            host = (urlparse(url).hostname or "").lower()
        except Exception:  # noqa: BLE001
            return False
        domains = {
            "deepseek": ("deepseek.com",),
            "doubao": ("doubao.com",),
            "kimi": ("kimi.com", "moonshot.cn"),
            "qwen": ("qianwen.com", "qianwen.my.cn", "tongyi.aliyun.com"),
            "yuanbao": ("yuanbao.tencent.com", "yb.tencent.com"),
        }.get(platform, ())
        return any(host == d or host.endswith("." + d) for d in domains)

    @staticmethod
    def _link_is_public_share(platform: str, url: str) -> bool:
        """与 Helper 的 ShareUrl.isPublicShareUrl 保持一致：
        必须是公开分享路径（/share/、/thread/、/s/），私有 /chat/ 链接不算。
        """
        try:
            path = urlparse(url).path or "/"
        except Exception:  # noqa: BLE001
            return False
        rules = {
            "deepseek": re.compile(r"^/share/", re.I),
            "doubao": re.compile(r"^/thread/", re.I),
            "qwen": re.compile(r"^/share/", re.I),
            "kimi": re.compile(r"^/share/", re.I),
            "yuanbao": re.compile(r"^/s/", re.I),
        }
        rule = rules.get(platform)
        if rule is not None and not rule.search(path):
            return False
        private = re.compile(r"^/(?:chat|conversation|a/chat|c)/", re.I)
        if private.search(path) and "/share/" not in path.lower():
            return False
        return True

    def grab_share_link(self, platform: str, attempts: int = 4) -> str:
        """从剪贴板取公开分享链接，校验平台域名和公开路径。

        只校验域名不够：DeepSeek 的私有 /chat/ 链接也会命中 deepseek.com，
        发给 Helper 后会被 ShareUrl.isPublicShareUrl 拒绝（E_PLATFORM_MISMATCH），
        服务端 job 会一直停在 running。
        """
        for _ in range(max(1, attempts)):
            time.sleep(1.0)
            url = (self.read_clipboard() or "").strip()
            if not url.startswith("http"):
                continue
            try:
                parsed = urlparse(url)
                host = parsed.hostname or ""
                path = parsed.path or "/"
            except Exception:  # noqa: BLE001
                host, path = "", "/"
            if (self._link_matches_platform(platform, url)
                    and self._link_is_public_share(platform, url)):
                return url
            if not self._link_matches_platform(platform, url):
                self.log(f"[job] 剪贴板链接平台不匹配：{host}")
            else:
                self.log(f"[job] 剪贴板链接不是公开分享页：{host}{path}")
        return ""

    def _force_stop_other_apps(self, package):
        """清掉其他 AI App 的悬浮窗/教程页，避免盖住当前 App 的发送键。"""
        for pkg in set(PLATFORM_PACKAGES.values()):
            if pkg and pkg != package:
                self.adb("shell", "am", "force-stop", pkg)

    def type_query(self, query, package):
        """adb 启动/点击 + Appium 只做 mobile:type。"""
        w, h = self.screen_size()
        # 扫码后自动执行：先把屏幕唤醒并收起锁屏，避免息屏导致输入失败。
        self.adb("shell", "input", "keyevent", "KEYCODE_WAKEUP")
        self.adb("shell", "wm", "dismiss-keyguard")
        self._force_stop_other_apps(package)
        self.adb("shell", "am", "force-stop",
                 "io.appium.uiautomator2.server")
        self.adb("shell", "am", "force-stop",
                 "io.appium.uiautomator2.server.test")
        self.adb("shell", "am", "force-stop", package)
        time.sleep(1)
        self.adb("shell", "monkey", "-p", package,
                 "-c", "android.intent.category.LAUNCHER", "1")
        time.sleep(3)
        self._ensure_new_chat_adb(package)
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
            self.adb("shell", "am", "force-stop",
                     "io.appium.uiautomator2.server")
            self.adb("shell", "am", "force-stop",
                     "io.appium.uiautomator2.server.test")

    def send_to_helper(self, job_id, platform, url):
        safe_url = (url or "").replace("'", "%27")
        remote = (
            "am start -W -n com.answerbit.helper/.HelperActivity "
            "-a android.intent.action.SEND -t text/plain "
            f"--es android.intent.extra.TEXT '{safe_url}' "
            f"--es job_id '{job_id}' --es platform_code '{platform}'"
        )
        code, out = self.adb("shell", remote, timeout=30)
        if code != 0:
            raise RuntimeError(f"Helper ACTION_SEND 失败: {out[-300:]}")

    def capture_clipboard(self, job_id, platform):
        """让 Helper 读取剪贴板并回传当前分享链接。"""
        run(["adb", "-s", self.serial, "shell", "am", "start", "-W",
             "-n", "com.answerbit.helper/.HelperActivity",
             "-a", "com.answerbit.helper.action.CAPTURE",
             "--es", "job_id", job_id,
             "--es", "platform_code", platform,
             "--es", "source", "clipboard"], timeout=30)

    def share_status(self):
        """读取当前分享的批次汇总，用于判断 Helper 是否已回传。"""
        if not self.share_token:
            return {}, {}
        try:
            url = (f"{self.server}/api/collect-share/"
                   f"{self.share_token}/android/status")
            r = self.http.get(url, timeout=10)
            data = r.json() if r.text.strip() else {}
            summary = (data.get("batch") or {}).get("summary") or {}
            current = data.get("current_job") or {}
            return summary, current
        except Exception:  # noqa: BLE001
            return {}, {}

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
            before_count = 0
            if self.share_token:
                summary, _ = self.share_status()
                before_count = (int(summary.get("success", 0))
                                + int(summary.get("failed", 0)))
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
                url = self.grab_share_link(platform, attempts=1)
                if url:
                    break
            if not url:
                raise self._no_share(
                    "DeepSeek 分享链接复制失败（剪贴板无公开分享 URL）",
                    query=query, package=package,
                )
            self.send_to_helper(job_id, platform, url)
            self.log(f"[job] {job_id} 已回传分享链接")
            if self.share_token:
                deadline = time.time() + 90
                while time.time() < deadline:
                    time.sleep(3)
                    summary, current = self.share_status()
                    count = (int(summary.get("success", 0))
                             + int(summary.get("failed", 0)))
                    if count > before_count:
                        break
                    if (current.get("job_id") == job_id
                            and current.get("state") in ("done", "failed")):
                        break
                else:
                    raise RuntimeError(
                        "分享已触发但 Helper 90 秒未回传（链接可能不是公开分享页）")
        except NoShareLink:
            raise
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
                pass  # 继续尝试 content-desc，不能 continue 跳过下面的分支
            try:
                el = driver.find_element(
                    AppiumBy.ANDROID_UIAUTOMATOR,
                    f'new UiSelector().descriptionContains("{text}")')
                if el.is_displayed():
                    return el
            except Exception:  # noqa: BLE001
                continue
        return None

    @staticmethod
    def _share_markers(package):
        """各平台回答操作栏的分享入口文案，避免点中顶部工具栏的“分享”。"""
        if package == "com.aliyun.tongyi":
            return ("分享回答",)
        if package == "com.tencent.hunyuan.app.chat":
            return ("分享与模型的对话",)
        return ("分享", "Share")

    def _find_share(self, driver, package):
        from appium.webdriver.common.appiumby import AppiumBy
        for text in self._share_markers(package):
            for selector in (
                f'new UiSelector().descriptionContains("{text}")',
                f'new UiSelector().textContains("{text}")',
            ):
                try:
                    els = driver.find_elements(
                        AppiumBy.ANDROID_UIAUTOMATOR, selector)
                except Exception:  # noqa: BLE001
                    continue
                visible = [e for e in els if e.is_displayed()]
                if visible:
                    # 回答操作栏在页面靠下：取 y 最大（最靠下）的匹配，
                    # 避免点到顶部工具栏或正文里的“分享”文字。
                    def _y(el):
                        try:
                            return el.rect.get("y", 0)
                        except Exception:  # noqa: BLE001
                            return 0
                    try:
                        height = driver.get_window_size()["height"]
                    except Exception:  # noqa: BLE001
                        height = 0
                    if height:
                        visible = [e for e in visible if _y(e) > height * 0.15]
                    if visible:
                        return max(visible, key=_y)
        return None

    @staticmethod
    def _qwen_gallery_visible(driver) -> bool:
        """千问是否停在「AI 生图」模板库页面。"""
        from appium.webdriver.common.appiumby import AppiumBy
        try:
            return bool(driver.find_elements(
                AppiumBy.XPATH,
                "//*[contains(@text,'积分特惠') or "
                "contains(@text,'描述你想要的画面') or "
                "contains(@text,'爆款复刻')]"))
        except Exception:  # noqa: BLE001
            return False

    def _qwen_ensure_chat(self, driver, package: str) -> None:
        """千问从生图模板库返回聊天页；最多 3 次，仍失败则报错。"""
        for _ in range(3):
            if not self._qwen_gallery_visible(driver):
                return
            try:
                driver.back()
            except Exception:  # noqa: BLE001
                self.adb("shell", "input", "keyevent", "4")
            time.sleep(1.5)
            if self.current_package(driver) != package:
                try:
                    driver.activate_app(package)
                except Exception:  # noqa: BLE001
                    pass
                time.sleep(2)
        if self._qwen_gallery_visible(driver):
            raise RuntimeError("千问仍停留在 AI 生图模板库，停止以避免写入界面文案")

    def _dismiss_blockers(self, driver, package):
        """关闭启动后的更新/功能弹窗，避免挡住输入框。"""
        from appium.webdriver.common.appiumby import AppiumBy
        if package == "com.aliyun.tongyi" and self._qwen_gallery_visible(driver):
            # 千问有时停在上次的「AI 生图」模板库；先返回聊天页，
            # 否则问题会被当成生图提示词，抓到的只是模板列表。
            try:
                driver.back()
                time.sleep(1.2)
                return
            except Exception:  # noqa: BLE001
                pass
        # 元宝更新弹窗：右上/底部的 skip ImageView 没有文字。
        if package == "com.tencent.hunyuan.app.chat":
            try:
                el = driver.find_element(
                    AppiumBy.ANDROID_UIAUTOMATOR,
                    'new UiSelector().resourceIdMatches(".*skip.*")')
                if el.is_displayed():
                    self._tap(driver, el)
                    time.sleep(1)
                    return
            except Exception:  # noqa: BLE001
                pass
        # Kimi 等功能引导弹窗：文字按钮“知道了/跳过/稍后再说”。
        for text in ("知道了", "跳过", "稍后再说", "以后再说", "暂不更新"):
            el = self._find_clickable(driver, [text])
            if el:
                self._tap(driver, el)
                time.sleep(1)
                return

    # ---- 新会话保证 ----
    def _conversation_marker(self, driver, package: str) -> str:
        """当前页是否停在一轮已有对话上（回答操作栏/分享入口）。

        只用控件探测，不读 page_source（Compose 页面会卡死）。
        """
        if self._find_clickable(driver, list(CONVERSATION_MARKERS)) is not None:
            return "回答操作栏（重新生成/停止等）"
        if self._find_share(driver, package) is not None:
            return "回答分享入口"
        return ""

    def _tap_new_chat(self, driver, package: str) -> bool:
        """点当前 App 的「新建会话」；顶栏没有就去抽屉里找。"""
        labels = list(NEW_CHAT_MARKERS.get(package, ()))
        labels += [t for t in NEW_CHAT_GENERIC if t not in labels]
        el = self._find_clickable(driver, labels)
        if el is not None:
            self._tap(driver, el)
            time.sleep(1.5)
            return True
        # 元宝等把「新建对话」收在抽屉里
        drawer = self._find_clickable(driver, list(DRAWER_MARKERS))
        if drawer is not None:
            self._tap(driver, drawer)
            time.sleep(1.2)
            el = self._find_clickable(driver, labels)
            if el is not None:
                self._tap(driver, el)
                time.sleep(1.5)
                return True
            try:
                driver.back()
                time.sleep(0.8)
            except Exception:  # noqa: BLE001
                pass
        return False

    @staticmethod
    def _input_is_empty(box) -> bool:
        """输入框为空：无文本，或文本就是 hint 占位符（豆包会把 hint 回填到 text）。"""
        text = HostAgent._input_text_value(box)
        if not text:
            return True
        try:
            hint = (box.get_attribute("hint") or "").strip()
        except Exception:  # noqa: BLE001
            hint = ""
        return bool(hint and text == hint)

    def _new_chat_ready(self, driver, package: str) -> tuple[bool, str]:
        """新会话判定：无旧对话控件 + 输入框为空 + 能看到首页特征。

        首页特征是必要条件：旧对话滚到中段时分享/重新生成在屏幕外，
        只靠“没有旧控件”会把旧对话误判成新会话。
        """
        marker = self._conversation_marker(driver, package)
        if marker:
            return False, f"仍能看到{marker}"
        box = self._find_edit_text(driver)
        if box is not None and not self._input_is_empty(box):
            return False, "输入框里还留着上一轮文本"
        labels = list(NEW_SESSION_MARKERS.get(package, ())) + list(HOME_MARKERS)
        if self._find_clickable(driver, labels) is None:
            return False, "看不到首页/新会话特征"
        return True, ""

    def _ensure_new_chat(self, driver, package: str) -> None:
        """每条问题发送前确认处于全新会话；确认不了就中止本条。

        不能只依赖冷启动：豆包冷启动会直接回到上次对话，问题会被上一轮
        回答污染。这里把「新建会话」做成强制步骤，失败宁可标记本条失败。
        """
        if package in NEW_CHAT_DIRECT:
            # 顶栏新建按钮在首页和对话页都在，先点一下最稳。
            self._tap_new_chat(driver, package)
        ok, why = self._new_chat_ready(driver, package)
        if ok:
            self.log("[chat] 已确认新会话")
            return
        self.log(f"[chat] 新会话校验未通过：{why}；尝试新建会话/重启 App")
        for attempt in range(2):
            self._tap_new_chat(driver, package)
            ok, why = self._new_chat_ready(driver, package)
            if ok:
                self.log("[chat] 已新建会话并确认")
                return
            if attempt == 0:
                self.adb("shell", "am", "force-stop", package)
                time.sleep(1)
                self.adb("shell", "monkey", "-p", package,
                         "-c", "android.intent.category.LAUNCHER", "1")
                time.sleep(4)
                try:
                    driver.activate_app(package)
                except Exception:  # noqa: BLE001
                    pass
                self._dismiss_blockers(driver, package)
        raise RuntimeError(
            f"无法确认已进入新会话（{why}）；为避免答案被上一轮污染，本条中止")

    def _conversation_in_nodes(self, nodes) -> bool:
        for text in CONVERSATION_MARKERS + ("分享与模型的对话", "分享回答"):
            if self._find_node(nodes, text=text) is not None:
                return True
        return False

    def _adb_new_chat_ready(self, nodes, package: str) -> bool:
        """dump 节点判定新会话：无旧对话控件 + 能看到首页特征。"""
        if self._conversation_in_nodes(nodes):
            return False
        labels = list(NEW_SESSION_MARKERS.get(package, ())) + list(HOME_MARKERS)
        for label in labels:
            # ElementTree 节点没有子元素时布尔为 False，不能写 A or B
            if (self._find_node(nodes, text=label) is not None
                    or self._find_node(nodes, desc=label) is not None):
                return True
        return False

    def _adb_find_new_chat_btn(self, nodes, package: str):
        for label in NEW_CHAT_MARKERS.get(package, ()) + NEW_CHAT_GENERIC:
            btn = self._find_node(nodes, desc=label)
            if btn is None:
                btn = self._find_node(nodes, text=label)
            if btn is not None:
                return btn
        return None

    def _adb_dump_until(self, package: str, tries: int = 5):
        """冷启动首屏可能还没渲染出顶栏，轮询 dump 直到能看到新会话/新建入口。"""
        nodes = None
        for i in range(max(1, tries)):
            nodes = self.dump_nodes()
            if nodes and (self._adb_find_new_chat_btn(nodes, package) is not None
                          or self._adb_new_chat_ready(nodes, package)):
                return nodes
            if i < tries - 1:
                time.sleep(1.5)
        return nodes

    def _ensure_new_chat_adb(self, package: str) -> None:
        """ADB 流程（DeepSeek）的新会话保证：uiautomator dump + 坐标点击。

        调用前必须已停掉 Ui2 Server（type_query 启动 App 前会停），
        否则 dump 会和 Appium 抢 UiAutomator。
        """
        for attempt in range(2):
            nodes = self._adb_dump_until(package)
            if nodes:
                btn = self._adb_find_new_chat_btn(nodes, package)
                if btn is not None:
                    xy = self._center(btn)
                    if xy:
                        self.adb("shell", "input", "tap",
                                 str(xy[0]), str(xy[1]))
                        time.sleep(1.5)
                        after = self._adb_dump_until(package, tries=4)
                        if after is None or self._adb_new_chat_ready(after, package):
                            self.log("[chat] ADB 已点击新建会话并确认")
                            return
                        self.log("[chat] 点击新建后仍不是新会话")
                elif self._adb_new_chat_ready(nodes, package):
                    self.log("[chat] ADB 当前即新会话")
                    return
                else:
                    self.log("[chat] 不是新会话，也找不到新建入口")
            else:
                self.log("[chat] uiautomator dump 失败，无法确认新会话")
            if attempt == 0:
                self.adb("shell", "am", "force-stop", package)
                time.sleep(1)
                self.adb("shell", "monkey", "-p", package,
                         "-c", "android.intent.category.LAUNCHER", "1")
                time.sleep(4)
        raise RuntimeError(
            "无法确认已进入新会话（ADB 校验失败）；为避免答案被上一轮污染，本条中止")

    def _scroll_to_answer_bottom(self, driver, package):
        """把最新回答滚到底，让底部操作栏里的分享按钮进入视口。"""
        if package == "com.tencent.hunyuan.app.chat":
            jump = self._find_clickable(driver, ["滚动到底部", "回到底部"])
            if jump:
                self._tap(driver, jump)
                time.sleep(0.8)
                return
        w, h = self.screen_size()
        driver.swipe(w // 2, int(h * 0.75), w // 2, int(h * 0.25), 300)
        time.sleep(0.4)

    @staticmethod
    def _find_edit_text(driver):
        try:
            from appium.webdriver.common.appiumby import AppiumBy
            inputs = driver.find_elements(AppiumBy.CLASS_NAME,
                                          "android.widget.EditText")
            return inputs[-1] if inputs else None
        except Exception:  # noqa: BLE001
            return None

    @staticmethod
    def _input_text_value(box) -> str:
        try:
            return (box.text or box.get_attribute("text") or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _type_query(self, driver, query: str):
        """写入问题并确认输入框内容；stale 时重新取元素重试。"""
        last = ""
        for _attempt in range(3):
            try:
                box = self._find_edit_text(driver)
                if box is None:
                    raise RuntimeError("找不到输入框")
                self._tap(driver, box)
                time.sleep(0.5)
                box = self._find_edit_text(driver) or box
                try:
                    box.clear()
                except Exception:  # noqa: BLE001
                    pass
                box = self._find_edit_text(driver) or box
                box.send_keys(query)
                time.sleep(0.6)
                box = self._find_edit_text(driver) or box
                text = self._input_text_value(box)
                if query.strip() and query.strip() in text:
                    return box
                last = f"输入框内容不匹配：{text[:80]!r}"
            except Exception as exc:  # noqa: BLE001
                last = f"{type(exc).__name__}: {exc}"[:200]
                time.sleep(0.8)
        raise RuntimeError(f"问题未写入输入框（已重试 3 次）：{last}")

    def _click_send_button(self, driver, box, package: str) -> None:
        """优先找发送控件；找不到再收键盘点右下角，不再盲点 94% 坐标。"""
        from appium.webdriver.common.appiumby import AppiumBy
        if package == "com.aliyun.tongyi":
            # 千问发送键是 content-desc="发送消息" 的 FrameLayout；
            # 用 WebDriver 元素点击比坐标点击稳定，坐标在键盘收起后会偏移。
            for selector in ('new UiSelector().descriptionContains("发送")',
                             'new UiSelector().textContains("发送")'):
                try:
                    elements = driver.find_elements(
                        AppiumBy.ANDROID_UIAUTOMATOR, selector)
                except Exception:  # noqa: BLE001
                    continue
                for element in reversed(elements):
                    try:
                        if element.is_displayed():
                            element.click()
                            return
                    except Exception:  # noqa: BLE001
                        continue
        send = self._find_clickable(driver, ["发送", "Send"])
        if send:
            self._tap(driver, send)
            return
        try:
            candidates = driver.find_elements(
                AppiumBy.XPATH,
                "//*[contains(@resource-id,'send') or contains(@resource-id,'Send')]")
            for el in reversed(candidates):
                if el.is_displayed():
                    self._tap(driver, el)
                    return
        except Exception:  # noqa: BLE001
            pass
        try:
            rect = getattr(box, "rect", {}) or {}
            size = driver.get_window_size()
            width, height = size["width"], size["height"]
            min_y = max(0, int(rect.get("y") or 0) - 120)
            max_y = min(int(height * 0.85),
                        int(rect.get("y") or 0) + int(rect.get("height") or 0) + 260)
            found = []
            for el in driver.find_elements(
                    AppiumBy.XPATH,
                    "//android.widget.ImageButton | //android.widget.ImageView "
                    "| //android.widget.Button"):
                try:
                    if not el.is_displayed():
                        continue
                    pkg = (el.get_attribute("package") or "").strip()
                    if pkg and package and pkg != package:
                        continue
                    r = el.rect
                    cx = r["x"] + r["width"] / 2
                    cy = r["y"] + r["height"] / 2
                    if (cx > width * 0.60 and min_y <= cy <= max_y
                            and r["width"] >= 24 and r["height"] >= 24):
                        found.append((cx, cy, el))
                except Exception:  # noqa: BLE001
                    continue
            if found:
                found.sort(key=lambda item: (item[0], item[1]))
                self._tap(driver, found[-1][2])
                return
        except Exception:  # noqa: BLE001
            pass
        # 兜底：收起键盘后输入栏回到屏幕底部，再点右下角。
        try:
            driver.hide_keyboard()
            time.sleep(0.8)
        except Exception:  # noqa: BLE001
            pass
        size = driver.get_window_size()
        driver.tap([(int(size["width"] * 0.89),
                     int(size["height"] * 0.94))])

    def _wait_question_sent(self, driver, query: str,
                            timeout: float = 8.0) -> bool:
        """输入框清空/消失 = 已发送；仍保留问题文本 = 没发出去。"""
        deadline = time.time() + timeout
        while time.time() < deadline:
            box = self._find_edit_text(driver)
            if box is None:
                return True
            text = self._input_text_value(box)
            if not text or query.strip() not in text:
                return True
            time.sleep(0.5)
        return False

    def execute_command(self, cmd):
        """通用流程；平台控件差异需按真机校准。"""
        job_id = cmd["job_id"]
        platform = cmd["platform_code"]
        query = cmd["query_str"]
        package = cmd.get("app_package") or PLATFORM_PACKAGES.get(platform, "")
        # 长回答（尤其元宝/千问）180 秒可能还没生成完，至少留 300 秒。
        timeout = max(int(cmd.get("timeout") or 180), 300)
        if not package:
            raise RuntimeError(f"未配置平台 App 包名：{platform}")
        if platform == "deepseek":
            return self.execute_deepseek_adb(cmd)
        self.api("POST", f"/jobs/{job_id}/state",
                 {"device_id": self.device_id, "state": "running"})
        # 从干净首页开始，避免上次会话/弹窗影响输入框和分享入口。
        self.adb("shell", "am", "force-stop", package)
        # 上一个平台的 App 可能停在悬浮窗/教程页，会盖住当前 App 的发送键。
        self._force_stop_other_apps(package)
        # UiAutomator2 instrumentation 长时间运行会偶发崩溃；每轮先停掉，
        # 让 Appium 重新拉起一个干净的 instrumentation。
        self.adb("shell", "am", "force-stop", "io.appium.uiautomator2.server")
        self.adb("shell", "am", "force-stop", "io.appium.uiautomator2.server.test")
        time.sleep(1)
        driver = self._driver(package)
        try:
            driver.activate_app(package)
            time.sleep(3)
            if not self.wait_foreground(driver, package, 5):
                self._dismiss_blockers(driver, package)
                if not self.wait_foreground(driver, package, 3):
                    raise RuntimeError(
                        f"前台应用不是 {package}（当前 {self.current_package(driver)}）")
            from appium.webdriver.common.appiumby import AppiumBy
            self._dismiss_blockers(driver, package)
            time.sleep(1)
            self._dismiss_blockers(driver, package)
            if package == "com.aliyun.tongyi":
                # 页面可能在首次 dismiss 之后才加载出生图模板库，
                # 输入前再确认一次，避免把问题输入到生图提示词框。
                self._qwen_ensure_chat(driver, package)
            # 每条问题强制新会话：豆包冷启动会回到上次对话，必须显式新建。
            self._ensure_new_chat(driver, package)
            inputs = driver.find_elements(AppiumBy.CLASS_NAME,
                                          "android.widget.EditText")
            if not inputs:
                # 千问首页是自定义输入区，在底部约 92% 高度；88% 会点到工具条。
                # DeepSeek 首页是 Compose 输入区，聚焦后才出现 EditText。
                size = driver.get_window_size()
                tap_ratio = 0.92 if package == "com.aliyun.tongyi" else 0.88
                driver.tap([(size["width"] // 2,
                             int(size["height"] * tap_ratio))])
                time.sleep(1.2)
                inputs = driver.find_elements(AppiumBy.CLASS_NAME,
                                              "android.widget.EditText")
            if not inputs:
                hint = self._find_clickable(
                    driver, ["发消息或按住说话", "尽管问", "发消息"])
                if hint:
                    self._tap(driver, hint)
                    time.sleep(1.2)
                    inputs = driver.find_elements(
                        AppiumBy.CLASS_NAME, "android.widget.EditText")
            if not inputs:
                raise RuntimeError("找不到输入框")
            if package == "com.aliyun.tongyi":
                candidate = self._find_edit_text(driver)
                if (candidate is not None
                        and "描述你想要的画面" in self._input_text_value(candidate)):
                    self._qwen_ensure_chat(driver, package)
            box = self._type_query(driver, query)
            self._click_send_button(driver, box, package)
            if not self._wait_question_sent(driver, query):
                # 第一次点击可能落在键盘/空白处；收键盘后再点一次。
                if package == "com.aliyun.tongyi":
                    # 千问底部其它入口（AI 生图等）会抢点击，重试发送键本身。
                    self._click_send_button(driver, box, package)
                else:
                    try:
                        driver.hide_keyboard()
                        time.sleep(0.8)
                    except Exception:  # noqa: BLE001
                        pass
                    size = driver.get_window_size()
                    driver.tap([(int(size["width"] * 0.89),
                                 int(size["height"] * 0.94))])
                if not self._wait_question_sent(driver, query):
                    raise RuntimeError("问题未发送：输入框仍保留问题文本")
            stop_markers = ("停止生成", "停止回答", "停止输出", "停止",
                            "Stop generating", "Stop")

            def _share_elements():
                return driver.find_elements(
                    AppiumBy.ANDROID_UIAUTOMATOR,
                    'new UiSelector().descriptionContains("分享")')

            deadline = time.time() + timeout
            stable = 0
            share = None
            if package == "com.larus.nova":
                w, h = self.screen_size()
                scrolls = 0
                while time.time() < deadline:
                    time.sleep(4)
                    self.ensure_foreground(driver, package)
                    stop = self._find_clickable(driver, list(stop_markers))
                    shares = _share_elements()
                    if shares and not stop:
                        share = shares[-1]
                        stable += 1
                        if stable >= 2:
                            break
                        continue
                    stable = 0
                    if stop:
                        # 回答还在生成：不滚动，避免生成过程中屏幕上下抖。
                        continue
                    # 回答结束后最多滚 3 轮找操作栏；仍没有分享入口就跳过，
                    # 不再无限滚动把屏幕抖到超时。
                    if scrolls >= 3:
                        raise self._no_share(
                            "豆包回答已完成但找不到分享入口",
                            driver=driver, query=query, package=package,
                        )
                    scrolls += 1
                    for _ in range(4):
                        self.adb("shell", "input", "swipe",
                                 str(w // 2), str(int(h * 0.75)),
                                 str(w // 2), str(int(h * 0.25)), "250")
                        time.sleep(0.3)
                if share is None:
                    raise self._no_share(
                        "豆包回答已完成但找不到分享入口",
                        driver=driver, query=query, package=package,
                    )
            else:
                # Compose 页面 driver.page_source 会卡死；改用控件探测：
                # “停止”消失且“分享”出现，连续两次即认为回答结束。
                saw_stop = False
                wait_started = time.time()
                last_scroll = 0.0
                scrolls = 0
                while time.time() < deadline:
                    time.sleep(2)
                    self.ensure_foreground(driver, package)
                    stop = self._find_clickable(driver, list(stop_markers))
                    if stop:
                        saw_stop = True
                    share_now = self._find_share(driver, package)
                    if share_now and not stop:
                        stable += 1
                        if stable >= 2:
                            break
                    elif (not stop
                          and (saw_stop or time.time() - wait_started > 90)
                          and time.time() - last_scroll > 6):
                        # 只有回答结束（或长时间没有“停止”）后才滚动找分享，
                        # 最多 3 次；仍没有分享入口就标记跳过，绝不无限空滚。
                        if scrolls >= 3:
                            raise self._no_share(
                                f"{package} 回答已完成但找不到分享入口",
                                driver=driver, query=query, package=package,
                            )
                        scrolls += 1
                        self._scroll_to_answer_bottom(driver, package)
                        last_scroll = time.time()
                        share_now = self._find_share(driver, package)
                        if share_now:
                            stable += 1
                            if stable >= 2:
                                break
                        else:
                            stable = 0
                    else:
                        stable = 0
                share = self._find_share(driver, package)
                if not share:
                    menu = self._find_clickable(driver, ["更多", "More"])
                    if menu:
                        self._tap(driver, menu)
                        time.sleep(1)
                        share = self._find_share(driver, package)
                if not share:
                    raise self._no_share(
                        f"{package} 回答已完成但找不到分享入口",
                        driver=driver, query=query, package=package,
                    )
            before_summary = self.share_status()[0] if self.share_token else {}
            before_count = (int(before_summary.get("success", 0)) +
                            int(before_summary.get("failed", 0)))
            self._tap(driver, share)
            time.sleep(1.0)
            # 只认「复制链接」，不能用裸「复制」，否则会点到回答正文的复制。
            # 分享面板有动画/二次渲染，轮询等待而不是只看一次。
            copy = None
            for _ in range(6):
                copy = self._find_clickable(driver, ["复制链接", "Copy link"])
                if copy:
                    break
                time.sleep(0.8)
            if not copy:
                # 分享面板的选项是横向滚动的：Kimi 的「复制链接」在右侧，
                # 不左滑时不可见，旧的固定坐标会误点「复制文本」。
                size = driver.get_window_size()
                sheet = self._find_clickable(
                    driver, ["分享至", "生成图片", "导出Word", "复制文本",
                             "保存图片", "分享到"])
                if sheet:
                    for _ in range(3):
                        driver.swipe(
                            int(size["width"] * 0.9), int(size["height"] * 0.93),
                            int(size["width"] * 0.25), int(size["height"] * 0.93),
                            300)
                        time.sleep(1.0)
                        copy = self._find_clickable(
                            driver, ["复制链接", "Copy link"])
                        if copy:
                            break
            helper = self._find_clickable(driver, ["AnswerBit Helper"])
            ratios = {
                "com.moonshot.kimichat": (0.968, 0.959),
                "com.aliyun.tongyi": (0.313, 0.862),
                "com.tencent.hunyuan.app.chat": (0.306, 0.948),
            }
            if helper:
                self._tap(driver, helper)
            else:
                size = driver.get_window_size()
                if copy:
                    self._tap(driver, copy)
                elif package in ratios:
                    ratio = ratios[package]
                    driver.tap([(int(size["width"] * ratio[0]),
                                 int(size["height"] * ratio[1]))])
                else:
                    raise RuntimeError("分享面板没有复制链接")
                # Agent 自己读剪贴板并校验平台，再 ACTION_SEND 给 Helper；
                # 不再让 Helper 读一个可能是上一条分享的剪贴板。
                url = self.grab_share_link(platform)
                if not url and package in ratios:
                    ratio = ratios[package]
                    driver.tap([(int(size["width"] * ratio[0]),
                                 int(size["height"] * ratio[1]))])
                    url = self.grab_share_link(platform)
                if not url:
                    # 分享面板没有复制出链接：按“无分享入口”快速跳过，
                    # 不把整批拖成失败。
                    try:
                        driver.back()
                        time.sleep(0.5)
                    except Exception:  # noqa: BLE001
                        pass
                    raise self._no_share(
                        "分享面板未复制出匹配的分享链接",
                        driver=driver, query=query, package=package,
                    )
                self.send_to_helper(job_id, platform, url)
            self.log(f"[job] {job_id} 已触发分享，等待 Helper 回传")
            if self.share_token:
                # Helper 可能因为剪贴板还是上一条链接而不回传；最多等 120 秒，
                # 超时就把它标记失败，避免任务永远停在 running、整批卡住。
                deadline = time.time() + 120
                while time.time() < deadline:
                    time.sleep(3)
                    summary, current = self.share_status()
                    count = (int(summary.get("success", 0)) +
                             int(summary.get("failed", 0)))
                    if count > before_count:
                        break
                    if current.get("job_id") == job_id and current.get(
                            "state") in ("done", "failed"):
                        break
                else:
                    raise RuntimeError(
                        "分享已触发但 Helper 120 秒未回传（剪贴板可能不匹配）")
        except NoShareLink:
            # 交给主循环统一上报 skipped_no_share，避免被 host_appium_error 覆盖。
            raise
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
        self.log(f"[host] server={self.server} device={self.device_id} "
                 f"serial={self.serial} execute={self.execute}")
        self._ensure_automation_ime()
        try:
            self._run_loop()
        finally:
            self._restore_ime()

    def _run_loop(self):
        while not self.stop_event.is_set():
            try:
                env = self.check_environment()
                self.log(f"[env] {env.get('status')} {env.get('reason', '')}")
                data = self.api(
                    "GET", f"/devices/{self.device_id}/host-commands")
                for cmd in data.get("commands") or []:
                    self.log(f"[job] 收到启动指令 {cmd['job_id']} "
                             f"{cmd['platform_code']} {cmd['query_str'][:40]}")
                    if not self.execute:
                        self.log("[job] check-only：未操作手机；加 --execute 执行")
                        continue
                    try:
                        self.execute_command(cmd)
                    except NoShareLink as exc:
                        # 回答完成但没有分享入口：先把当前可见正文、信源和
                        # 截图直接入库；只有确实什么都取不到时才标记 skipped。
                        self.log(f"[job] 无分享入口：{exc}")
                        if exc.direct_payload:
                            try:
                                direct = self.send_direct_result(
                                    cmd["job_id"], exc.direct_payload)
                                self.log(
                                    "[job] 已直接回传："
                                    f"answer={direct.get('answer_id')} · "
                                    f"正文 {direct.get('text_length', 0)} 字 · "
                                    f"信源 {direct.get('citation_count', 0)} 条 · "
                                    f"截图={'有' if direct.get('has_screenshot') else '无'}"
                                )
                                continue
                            except Exception as api_exc:  # noqa: BLE001
                                self.log(f"[job] 直接回传失败，转为跳过：{api_exc}")
                        try:
                            self.api("POST", f"/jobs/{cmd['job_id']}/state", {
                                "device_id": self.device_id,
                                "state": "failed",
                                "error_code": "skipped_no_share",
                                "error_message": str(exc)[:400],
                            })
                        except Exception as api_exc:  # noqa: BLE001
                            self.log(f"[job] 状态上报失败：{api_exc}")
                    except Exception as exc:  # noqa: BLE001
                        self.log(f"[job] 执行失败：{exc}")
                        # 通用平台失败必须回写 failed，否则 job 会一直停在
                        # running，阻塞后续自动开始。
                        try:
                            self.api("POST", f"/jobs/{cmd['job_id']}/state", {
                                "device_id": self.device_id,
                                "state": "failed",
                                "error_code": "host_error",
                                "error_message": str(exc)[:400],
                            })
                        except Exception as api_exc:  # noqa: BLE001
                            self.log(f"[job] 状态上报失败：{api_exc}")
            except KeyboardInterrupt:
                return
            except Exception as exc:  # noqa: BLE001
                self.log(f"[host] 循环异常：{exc}")
            self.stop_event.wait(self.interval)


def main() -> int:
    ap = argparse.ArgumentParser(description="AnswerBit Farm Host Agent")
    ap.add_argument("--server", default=os.getenv("ANSWERBIT_SERVER", ""),
                    help="例如 https://geo.zs-sy.com/geomonitor")
    ap.add_argument("--device-id", default=os.getenv("ANSWERBIT_DEVICE_ID", ""))
    ap.add_argument("--token", default=os.getenv("ANSWERBIT_DEVICE_TOKEN", ""))
    ap.add_argument("--host-token", default=os.getenv("ANSWERBIT_HOST_TOKEN", ""),
                    help="Host 专用令牌（abht_）；优先于 --token")
    ap.add_argument("--share-token", default=os.getenv("ANSWERBIT_SHARE_TOKEN", ""),
                    help="采集分享 token（一键采集，与桌面小组件同一凭据）")
    ap.add_argument("--serial", default=os.getenv("ANSWERBIT_ADB_SERIAL", ""))
    ap.add_argument("--system-port", type=int,
                    default=int(os.getenv("ANSWERBIT_SYSTEM_PORT", "0") or 0))
    ap.add_argument("--mjpeg-port", type=int,
                    default=int(os.getenv("ANSWERBIT_MJPEG_PORT", "0") or 0))
    ap.add_argument("--webkit-port", type=int,
                    default=int(os.getenv("ANSWERBIT_WEBKIT_PORT", "0") or 0))
    ap.add_argument("--appium", default="http://127.0.0.1:4723")
    ap.add_argument("--apk-dir", default="", help="Appium Settings/Ui2 APK 目录")
    ap.add_argument("--execute", action="store_true",
                    help="允许操作手机；默认只检查环境")
    ap.add_argument("--interval", type=int, default=3)
    args = ap.parse_args()
    if not (args.server and args.device_id and args.serial
            and (args.host_token or args.token or args.share_token)):
        ap.error("必须提供 --server / --device-id / --serial，"
                 "以及 --share-token、--host-token 或 --token")
    HostAgent(args).run_forever()
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except KeyboardInterrupt:
        raise SystemExit(130)
