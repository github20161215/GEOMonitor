"""桌面采集小组件 ↔ 服务端 API 客户端。

只使用分享链接里的 token + 本机设备标识，不需要管理员账号。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, urlparse

import requests

try:
    from .version import VERSION
except ImportError:  # pragma: no cover
    from version import VERSION

UA = f"AnswerBitCollector/{VERSION} (+desktop)"


class RemoteError(RuntimeError):
    pass


def parse_share_link(link: str) -> tuple[str, str]:
    """从网页版分享链接解析 (服务器根地址, token)。

    支持：
      https://geo.zs-sy.com/app/collect.html?token=xxx
      https://geo.zs-sy.com/geomonitor/app/collect.html?token=xxx
      http://127.0.0.1:8088/app/collect.html?token=xxx
    """
    raw = (link or "").strip().strip('"').strip("'")
    if not raw:
        raise ValueError("请粘贴分配采集链接")
    if "://" not in raw:
        raw = "https://" + raw
    u = urlparse(raw)
    if not u.scheme or not u.netloc:
        raise ValueError("链接格式不正确，请从网页版工作台复制完整链接")

    token = (parse_qs(u.query).get("token") or [""])[0].strip()
    if not token:
        m = re.search(r"/collect-share/([^/?#]+)", u.path)
        if m:
            token = m.group(1)
    if not token or not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", token):
        raise ValueError("链接里没有有效的 token，请从网页版工作台复制完整链接")

    prefix = ""
    idx = u.path.find("/app/")
    if idx > 0:
        prefix = u.path[:idx]          # 兼容 /geomonitor/app/... 这类子路径部署
    base = f"{u.scheme}://{u.netloc}{prefix}".rstrip("/")
    return base, token


class RemoteClient:
    def __init__(self, base: str, token: str, device_id: str):
        self.base = base.rstrip("/")
        self.token = token
        self.device_id = device_id
        self.session = requests.Session()
        # 服务端直连，忽略 Windows 系统代理。
        self.session.trust_env = False
        self.session.headers.update({"User-Agent": UA, "Accept": "application/json"})
        # 日志同步线程与采集线程并发：日志用独立 Session，避免 requests.Session
        # 被两个线程同时使用（Session 不保证线程安全）。
        self._log_session = requests.Session()
        self._log_session.trust_env = False
        self._log_session.headers.update({"User-Agent": UA, "Accept": "application/json"})

    # ---- 基础请求 ----
    def _url(self, suffix: str) -> str:
        return f"{self.base}/api/collect-share/{self.token}{suffix}"

    def _json(self, resp: requests.Response) -> dict:
        try:
            data = resp.json()
        except ValueError:
            data = {}
        if resp.status_code >= 400:
            detail = data.get("detail") if isinstance(data, dict) else ""
            raise RemoteError(detail or f"服务端返回 HTTP {resp.status_code}")
        return data if isinstance(data, dict) else {}

    def _get(self, suffix: str, **params) -> dict:
        try:
            r = self.session.get(self._url(suffix), params=params, timeout=30)
        except requests.RequestException as exc:
            raise RemoteError(f"连不上采集服务器：{exc}") from exc
        return self._json(r)

    def _post(self, suffix: str, body: dict, timeout: int = 60) -> dict:
        try:
            r = self.session.post(self._url(suffix), json=body, timeout=timeout)
        except requests.RequestException as exc:
            raise RemoteError(f"连不上采集服务器：{exc}") from exc
        return self._json(r)

    # ---- 业务接口 ----
    def claim_config(self) -> dict:
        return self._get("/desktop/config", fp=self.device_id)

    def start(self, run_id: str) -> dict:
        return self._post("/desktop/start", {"fp": self.device_id, "run_id": run_id})

    def report_prompt(self, run_id: str, prompt_id: str, results: list[dict]) -> dict:
        return self._post("/desktop/result", {
            "fp": self.device_id,
            "run_id": run_id,
            "prompt_id": prompt_id,
            "platforms": results,
        })

    def finish(self, run_id: str, aborted: bool = False, manual_stop: bool = False,
               reason: str = "") -> dict:
        return self._post("/desktop/finish", {
            "fp": self.device_id,
            "run_id": run_id,
            "aborted": aborted,
            "manual_stop": manual_stop,
            "reason": reason[:300],
        }, timeout=180)

    def verification(self, verification: dict) -> dict:
        """同步人工验证状态到服务端批次（仅状态，不含正文/Cookie/账号）。"""
        return self._post("/desktop/verification", {
            "fp": self.device_id,
            "verification": verification or {},
        }, timeout=10)

    def verification_shot(self, data: bytes, *, platform: str = "",
                          prompt_id: str = "", content_type: str = "image/png",
                          attempt: int = 0, started_at: str = "") -> dict:
        """上传验证码截图；服务端生成文件名并按 share/batch/fp/平台/问题归档。"""
        try:
            r = self.session.post(
                self._url("/desktop/verification-shot"),
                params={
                    "fp": self.device_id,
                    "platform": platform or "",
                    "prompt_id": prompt_id or "",
                    "attempt": int(attempt or 0),
                    "started_at": started_at or "",
                },
                data=data,
                headers={"Content-Type": content_type},
                timeout=30,
            )
        except requests.RequestException as exc:
            raise RemoteError(f"上传验证码截图失败：{exc}") from exc
        return self._json(r)

    def log_lines(self, lines: list[str]) -> dict:
        try:
            r = self._log_session.post(
                self._url("/desktop/log"),
                json={"fp": self.device_id, "lines": lines[-20:]},
                timeout=15,
            )
        except requests.RequestException as exc:
            raise RemoteError(f"连不上采集服务器：{exc}") from exc
        return self._json(r)
