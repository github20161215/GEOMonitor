"""桌面小组件的本地引擎：连接任务、本机登录、串行采集、回传结果。"""

from __future__ import annotations

import json
import math
import os
import random
import subprocess
import threading
import time
import uuid
from collections import deque
from datetime import datetime
from pathlib import Path

try:  # 支持 python -m desktop.main 与 PyInstaller 单文件两种运行方式
    from .collector import (
        AnswerTimeoutError,
        CaptchaError,
        LocalCollector,
        LoginExpiredError,
        PageInitTimeout,
        PlatformUnavailableError,
        QuotaExceededError,
        SendNotDetectedError,
        start_playwright,
    )
    from .remote import RemoteClient, RemoteError, parse_share_link
    from .version import VERSION
except ImportError:  # pragma: no cover
    from collector import (
        AnswerTimeoutError,
        CaptchaError,
        LocalCollector,
        LoginExpiredError,
        PageInitTimeout,
        PlatformUnavailableError,
        QuotaExceededError,
        SendNotDetectedError,
        start_playwright,
    )
    from remote import RemoteClient, RemoteError, parse_share_link
    from version import VERSION


class _PreflightRejected(RuntimeError):
    """开跑前登录校验失败：已记录错误并中止本轮，不再进入采集。"""


class Engine:
    def __init__(self, app_dir: str):
        self.app_dir = app_dir
        os.makedirs(app_dir, exist_ok=True)
        self._cfg_path = os.path.join(app_dir, "config.json")
        self._lock = threading.RLock()

        self._cfg = self._load_cfg()
        if not self._cfg.get("device_id"):
            self._cfg["device_id"] = uuid.uuid4().hex
            self._save_cfg()

        self._logs: deque[str] = deque(maxlen=500)
        # idle | connected | exhausted | running | needs_verification | incomplete | done | failed | stopped | error
        self._status = "idle"
        self._error = ""
        self._remote: RemoteClient | None = None
        self._share: dict = {}
        self._batch: dict | None = None
        self._prompts: dict[str, str] = {}
        self._platforms: list[dict] = []
        self._needed_platforms: dict[str, list[str]] = {}
        self._prompt_platform_statuses: dict[str, list[dict]] = {}
        self._progress = {"done": 0, "total": 0}
        self._countdown = 0

        self._login_platform = ""
        self._login_error = ""
        self._login_thread: threading.Thread | None = None
        self._login_event: threading.Event | None = None
        self._login_stop = threading.Event()

        self._collect_thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._collecting = False
        self._run_id = ""
        self._worker_finishing = False

        # UI 状态：只有 current_prompt_id 显示“采集中”，间隔期不误标其余题
        self._current_prompt_id = ""
        self._phase = ""            # typing | waiting_answer | reporting | gap
        self._last_diagnostic = ""

        # ---- 人工验证接管（NEEDS_VERIFICATION）----
        self._verification: dict = {}
        self._verification_deadline = 0.0
        self._verification_page = None
        self._verification_sel: dict = {}
        self._verification_check_event: threading.Event | None = None
        self._verification_pause_event: threading.Event | None = None
        self._verification_focus_event: threading.Event | None = None
        self._verification_state_path = os.path.join(
            app_dir, "verification_state.json")
        self._verification_attempts_path = os.path.join(
            app_dir, "verification_attempts.json")
        self._verification_attempts: dict[str, int] = self._load_verification_attempts()
        self._verification_notified = False

        # 日志同步：RemoteClient.log_lines() 每 10–15 秒批量上报，失败下轮重试
        self._pending_logs: deque[str] = deque(maxlen=500)
        self._log_lock = threading.Lock()
        self._log_sync_lock = threading.Lock()
        self._sync_stop = threading.Event()
        threading.Thread(target=self._log_sync_loop, daemon=True).start()

        self._collector = LocalCollector(
            os.path.join(app_dir, "profiles"),
            self.log,
            failures_root=os.path.join(app_dir, "failures"),
        )
        # 检测到验证码时阻塞等待真人处理；期间不关闭 page/context/browser。
        self._collector.captcha_wait = self._captcha_wait
        self._restore_verification_state()
        self.log("采集小组件已启动，登录态只保存在本机")

    # ---- 配置 ----
    def _load_cfg(self) -> dict:
        try:
            with open(self._cfg_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def _save_cfg(self) -> None:
        try:
            with open(self._cfg_path, "w", encoding="utf-8") as f:
                json.dump(self._cfg, f, ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass

    def log(self, msg: str) -> None:
        line = f"[{time.strftime('%H:%M:%S')}] {msg}"
        with self._lock:
            self._logs.append(line)
        with self._log_lock:
            self._pending_logs.append(line)
        try:
            print(line, flush=True)
        except Exception:  # noqa: BLE001  PyInstaller --windowed 下 stdout 可能为空
            pass

    def _sync_logs(self, force: bool = False) -> None:
        """把未同步日志批量推给服务端；失败保留，下轮重试。

        force=True 时等待正在进行的同步结束（用于 finish 前确保日志已送达）。
        """
        remote = self._remote
        if remote is None:
            return
        if not self._log_sync_lock.acquire(blocking=force):
            return
        try:
            # 一次最多补发 3 批（60 行），避免积压时每 10 秒只前进 20 行
            for _ in range(3):
                with self._log_lock:
                    if not self._pending_logs:
                        return
                    lines = list(self._pending_logs)[:20]
                try:
                    remote.log_lines(lines)
                except Exception:  # noqa: BLE001
                    return
                with self._log_lock:
                    for _line in lines:
                        if self._pending_logs:
                            self._pending_logs.popleft()
        finally:
            self._log_sync_lock.release()

    def _log_sync_loop(self) -> None:
        while not self._sync_stop.wait(10.0):
            try:
                self._sync_logs()
            except Exception:  # noqa: BLE001
                pass

    # ---- 登录线程状态 ----
    def _login_running(self) -> bool:
        return bool(self._login_thread and self._login_thread.is_alive())

    def _collect_running(self) -> bool:
        return bool(self._collect_thread and self._collect_thread.is_alive())

    # ---- UI 状态 ----
    def state(self) -> dict:
        with self._lock:
            platforms = []
            for p in self._platforms:
                code = p.get("code") or ""
                # 百度AI+ 这类搜索结果页平台不需要登录，不能因为缺少
                # answerbit_login.flag 就把「开始采集」锁死。
                login_free = bool(
                    self._collector.selectors_for(p).get("search_mode")
                )
                platforms.append({
                    "code": code,
                    "name": p.get("name") or code,
                    "chat_url": p.get("chat_url") or "",
                    "configured": login_free or self._collector.is_logged_in(code),
                    "verified": self._collector.is_login_verified(code),
                    "login_free": login_free,
                    "risk_cooldown": self._collector.risk_cooldown_remaining(code),
                })
            batch = self._batch or {}
            prompts = [
                {"id": pid, "text": (self._prompts.get(pid) or "")}
                for pid in (batch.get("prompt_ids") or [])
            ]
            results = dict(batch.get("prompt_results") or {})
            pending_pids = [
                pid for pid in (batch.get("prompt_ids") or [])
                if results.get(pid) != "success"
            ]
            needed_codes = {
                code for pid in pending_pids
                for code in (self._needed_platforms.get(pid) or [])
            }
            if self._needed_platforms and pending_pids and needed_codes:
                required_codes = {
                    p["code"] for p in platforms
                    if p.get("chat_url") and p["code"] in needed_codes
                }
            else:
                required_codes = {
                    p["code"] for p in platforms if p.get("chat_url")
                }
            required_configured = all(
                p["configured"] for p in platforms if p["code"] in required_codes
            ) if required_codes else False
            return {
                "version": VERSION,
                "device_id": self._cfg.get("device_id", ""),
                "link": self._cfg.get("last_link", ""),
                "server": self._cfg.get("server", ""),
                "status": self._status,
                "error": self._error,
                "connected": bool(self._batch),
                "exhausted": self._status == "exhausted",
                "share_note": self._share.get("note") or "",
                "batch_id": batch.get("id") or "",
                "prompts": prompts,
                "prompt_results": results,
                "prompt_platform_statuses": json.loads(json.dumps(
                    self._prompt_platform_statuses, ensure_ascii=False
                )),
                "platforms": platforms,
                "all_configured": all(
                    p["configured"] for p in platforms if p.get("chat_url")
                ) if platforms else False,
                "required_platforms": sorted(required_codes),
                "required_configured": required_configured,
                "login_running": self._login_running(),
                "login_platform": self._login_platform,
                "login_error": self._login_error,
                "collecting": self._collecting,
                "current_prompt_id": self._current_prompt_id,
                "phase": self._phase,
                "last_diagnostic": self._last_diagnostic,
                "verification": dict(self._verification) if self._verification else None,
                "verification_remaining_secs": (
                    max(0, int(self._verification_deadline - time.time()))
                    if self._verification and self._verification_deadline else 0
                ),
                "progress": dict(self._progress),
                "countdown": self._countdown,
                "logs": list(self._logs)[-160:],
            }

    # ---- 连接任务 ----
    def connect(self, link: str) -> None:
        with self._lock:
            if self._collecting:
                raise RuntimeError("采集进行中，暂不能切换任务")
            if self._login_running():
                raise RuntimeError("登录流程进行中，请先点「取消登录」或完成保存")
        base, token = parse_share_link(link)
        remote = RemoteClient(base, token, self._cfg["device_id"])
        self.log(f"连接采集服务器 {base} …")
        data = remote.claim_config()
        if data.get("exhausted") or not data.get("batch"):
            with self._lock:
                self._remote = remote
                self._share = data.get("share") or {}
                self._batch = None
                self._prompts = {}
                self._platforms = []
                self._needed_platforms = {}
                self._prompt_platform_statuses = {}
                self._status = "exhausted"
                self._error = ""
                self._last_diagnostic = ""
                self._cfg["last_link"] = link
                self._cfg["server"] = base
            with self._log_lock:
                self._pending_logs.clear()
            self._save_cfg()
            self.log("本分享的提问已全部分配完毕")
            return
        batch = data["batch"]
        with self._lock:
            self._remote = remote
            self._share = data.get("share") or {}
            self._batch = batch
            self._prompts = {k: (v or "") for k, v in (data.get("prompts") or {}).items()}
            self._platforms = list(data.get("platforms") or [])
            raw_statuses = data.get("prompt_platform_statuses") or {}
            self._prompt_platform_statuses = {
                str(pid): [dict(row) for row in (rows or []) if isinstance(row, dict)]
                for pid, rows in (
                    raw_statuses.items() if isinstance(raw_statuses, dict) else []
                )
            }
            raw_needed = data.get("prompt_needed_platforms") or {}
            self._needed_platforms = {
                str(pid): [str(c) for c in (codes or []) if c]
                for pid, codes in (
                    raw_needed.items() if isinstance(raw_needed, dict) else []
                )
            }
            self._status = "connected"
            self._error = ""
            self._last_diagnostic = ""
            self._progress = {"done": 0, "total": len(batch.get("prompt_ids") or [])}
            self._cfg["last_link"] = link
            self._cfg["server"] = base
        with self._log_lock:
            self._pending_logs.clear()
        self._save_cfg()
        self.log(
            f"已领取 {len(batch.get('prompt_ids') or [])} 条提问 · "
            f"{len(self._platforms)} 个平台：{', '.join(p.get('name') or p.get('code') for p in self._platforms)}"
        )

    # ---- 平台登录 ----
    def get_platform(self, code: str) -> dict:
        for p in self._platforms:
            if p.get("code") == code:
                return p
        raise RuntimeError(f"平台 {code} 不在本任务范围内")

    def start_login(self, code: str) -> None:
        if self._login_running():
            self.cancel_login(wait=True)
        with self._lock:
            if self._collecting:
                raise RuntimeError("采集进行中，不能登录")
            if self._login_running():
                raise RuntimeError("已有登录流程在进行，请先点「取消登录」")
            cfg = self.get_platform(code)
            if not cfg.get("chat_url"):
                raise RuntimeError(f"平台 {code} 未配置对话页地址 chat_url，请联系管理员")
            evt = threading.Event()
            self._login_stop.clear()
            self._login_event = evt
            self._login_platform = code
            self._login_error = ""
            self._status = self._status if self._status != "idle" else "connected"
            thread = threading.Thread(
                target=self._login_worker,
                args=(dict(cfg), evt, self._login_stop),
                daemon=True,
            )
            self._login_thread = thread
            thread.start()
        self.log(f"正在打开 {cfg.get('name') or code} 登录窗口…")

    def _login_worker(self, cfg: dict, evt: threading.Event,
                      stop: threading.Event) -> None:
        try:
            self._collector.login(cfg, evt, stop)
            if stop.is_set():
                self.log("已取消登录")
            else:
                self.log(f"{cfg.get('name') or cfg['code']} 登录完成")
                self._login_error = ""
        except Exception as exc:  # noqa: BLE001
            msg = str(exc)
            if stop.is_set() or "已取消登录" in msg:
                self._login_error = ""
                self.log("已取消登录")
            else:
                self._login_error = msg
                self.log(f"登录失败：{exc}")
        finally:
            with self._lock:
                self._login_platform = ""
                self._login_event = None
            self._sync_logs()

    def save_login(self) -> None:
        evt = self._login_event
        if evt is None or not self._login_running():
            raise RuntimeError("没有进行中的登录流程")
        evt.set()
        self.log("正在保存登录态…")

    def cancel_login(self, wait: bool = False) -> None:
        """取消当前登录流程（用户关掉浏览器后可点此解锁）。"""
        with self._lock:
            running = self._login_running()
            thread = self._login_thread
            if running:
                self._login_stop.set()
        if running:
            self._kill_profile_browsers()
            if wait and thread is not None and thread.is_alive():
                thread.join(timeout=8)
            if not wait:
                self.log("已请求取消登录")

    def reset_platform(self, code: str) -> None:
        with self._lock:
            if self._collecting:
                raise RuntimeError("采集进行中，不能清除登录数据")
            if self._login_running():
                raise RuntimeError("登录流程进行中，请先点「取消登录」或完成保存")
        self._collector.clear_platform(code)
        self.log(f"已清除 {code} 的本机登录数据")

    def _preflight_logins(self, platforms: list[dict]) -> dict[str, str]:
        """开跑前校验各平台真实登录态；登录失效抛错列出平台，其余只跳过本批。"""
        targets = [p for p in platforms if p.get("chat_url")]
        if not targets:
            return {}
        with self._lock:
            self._phase = "preflight"
        self.log("开跑前校验各平台登录态…")
        failed = []
        skipped: dict[str, str] = {}
        for p in targets:
            code = p.get("code") or ""
            name = p.get("name") or code
            cooldown = self._collector.risk_cooldown_remaining(code)
            if cooldown > 0:
                minutes = max(1, math.ceil(cooldown / 60))
                reason = f"风控冷却中（约剩 {minutes} 分钟）"
                skipped[code] = reason
                self.log(f"  ⊘ {name}：{reason}；本批跳过该平台")
                continue
            if self._collector.selectors_for(p).get("search_mode"):
                # 搜索结果页平台不需要登录，没有“登录态”可校验；页面打不开时
                # 不能把整批锁死（实际采集会按平台记录失败，其它平台照常采集）。
                self.log(f"  ⊘ {name}：搜索结果页模式，无需登录，跳过开跑前校验")
                continue
            if self._stop_event.is_set():
                raise RuntimeError("用户手动停止")
            try:
                self._collector.preflight_login(
                    p,
                    ready_timeout=int(
                        p.get("ready_timeout_cold")
                        or p.get("ready_timeout") or 12),
                )
            except CaptchaError as exc:
                self._collector.clear_login_flag(code)
                raise RuntimeError(f"开跑前校验触发风控（{name}）：{exc}") from exc
            except PlatformUnavailableError as exc:
                # 网络/代理/浏览器启动失败不是登录态问题：不摘登录标记，
                # 只跳过本批该平台，避免“重新登录”死循环。
                reason = str(exc)
                skipped[code] = reason
                self.log(f"  ⊘ {name}：{reason}；本批跳过该平台")
            except LoginExpiredError as exc:
                self._collector.clear_login_flag(code)
                failed.append(name or code)
                self.log(f"  ✗ {name} 登录无效：{exc}")
            except Exception as exc:  # noqa: BLE001
                # 校验过程异常（页面初始化/脚本错误等）不足以证明登录失效：
                # 保留登录标记，本批跳过该平台，避免误锁整批。
                reason = f"开跑前校验异常，本批跳过：{exc}"
                skipped[code] = reason
                self.log(f"  ⊘ {name}：{reason}")
        with self._lock:
            self._phase = ""
        if failed:
            raise RuntimeError("开跑前校验未通过，请重新登录后再采集：" + "、".join(failed))
        return skipped

    # ---- 采集 ----
    def _refresh_needed_platforms(self, remote: RemoteClient) -> None:
        """开跑前重新拉取每条提问还缺哪些平台，避免重复采集已成功的渠道。"""
        try:
            data = remote.claim_config()
        except Exception as exc:  # noqa: BLE001
            self.log(f"刷新待补平台失败（沿用上次清单）：{exc}")
            return
        if data.get("exhausted") or not data.get("batch"):
            return
        raw_needed = data.get("prompt_needed_platforms") or {}
        raw_statuses = data.get("prompt_platform_statuses") or {}
        with self._lock:
            self._batch = data["batch"]
            self._prompts = {
                str(k): (v or "") for k, v in (data.get("prompts") or {}).items()
            }
            self._needed_platforms = {
                str(pid): [str(c) for c in (codes or []) if c]
                for pid, codes in (
                    raw_needed.items() if isinstance(raw_needed, dict) else []
                )
            }
            self._prompt_platform_statuses = {
                str(pid): [dict(row) for row in (rows or []) if isinstance(row, dict)]
                for pid, rows in (
                    raw_statuses.items() if isinstance(raw_statuses, dict) else []
                )
            }

    def start_collect(self) -> None:
        if self._remote is not None and not self._collecting:
            # 用户可能刚补采过：重新向服务端确认待补平台，不能沿用连接时的旧清单。
            self._refresh_needed_platforms(self._remote)
        with self._lock:
            if not self._batch or not self._remote:
                raise RuntimeError("请先连接任务")
            if self._verification:
                raise RuntimeError(
                    "还有未完成的人工验证：请先完成验证并点「我已验证完成」，"
                    "或点「暂停该平台」后再开始采集")
            if self._collecting:
                raise RuntimeError("采集已在进行中")
            if self._login_running():
                raise RuntimeError("登录流程进行中，请先点「取消登录」或完成保存")
            results = dict(self._batch.get("prompt_results") or {})
            pids = [
                pid for pid in (self._batch.get("prompt_ids") or [])
                if results.get(pid) != "success"
            ]
            if not pids:
                raise RuntimeError("本批提问已全部采集成功")
            needed_codes = {
                code for pid in pids
                for code in (self._needed_platforms.get(pid) or [])
            }
            require_all = not bool(self._needed_platforms)
            no_url = [
                p.get("code") for p in self._platforms
                if (require_all or (p.get("code") or "") in needed_codes)
                and not p.get("chat_url")
            ]
            if no_url:
                raise RuntimeError(
                    f"平台未配置对话页地址 chat_url：{', '.join(no_url)}，请联系管理员补齐"
                )
            missing = [
                p.get("code") for p in self._platforms
                if p.get("chat_url")
                and (require_all or (p.get("code") or "") in needed_codes)
                and not self._collector.selectors_for(p).get("search_mode")
                and not self._collector.is_logged_in(p.get("code") or "")
            ]
            if missing:
                raise RuntimeError(f"还有平台未登录：{', '.join(missing)}")
            self._stop_event.clear()
            self._collecting = True
            self._status = "running"
            self._error = ""
            self._countdown = 0
            self._current_prompt_id = ""
            self._phase = ""
            self._last_diagnostic = ""
            self._progress = {"done": 0, "total": len(pids)}
            run_id = uuid.uuid4().hex[:16]
            self._run_id = run_id
            self._worker_finishing = False
            thread = threading.Thread(
                target=self._collect_worker,
                args=(run_id, pids, list(self._platforms), dict(self._prompts), self._remote),
                daemon=True,
            )
            self._collect_thread = thread
            thread.start()
        self.log("开始采集：浏览器窗口会自动打开，请不要手动关闭")

    def stop(self) -> None:
        self._stop_event.set()
        self.log("已请求停止：当前这条回答结束后停止")

    def _set_phase(self, prompt_id: str, phase: str) -> None:
        with self._lock:
            if self._current_prompt_id != prompt_id:
                return
            self._phase = phase

    def _set_channel_status(self, prompt_id: str, code: str, status: str,
                            error: str = "") -> None:
        with self._lock:
            rows = [dict(x) for x in (self._prompt_platform_statuses.get(prompt_id) or [])]
            names = {
                p.get("code"): (p.get("name") or p.get("code") or "")
                for p in self._platforms
            }
            found = False
            for row in rows:
                if row.get("code") == code:
                    row["status"] = status
                    row["error"] = (error or "")[:500]
                    found = True
                    break
            if not found:
                rows.append({
                    "code": code, "name": names.get(code) or code,
                    "status": status, "error": (error or "")[:500],
                })
            self._prompt_platform_statuses[prompt_id] = rows

    def _failure_text(self, exc: Exception) -> str:
        diag = (getattr(exc, "diagnostic_dir", "") or "").strip()
        if diag:
            with self._lock:
                self._last_diagnostic = diag
            return f"{type(exc).__name__}: {exc}；诊断包：{diag}"[:800]
        return f"{type(exc).__name__}: {exc}"[:400]

    # ---- 人工验证接管：检测到验证码 → 暂停 → 真人验证 → 从当前阶段继续 ----
    @staticmethod
    def _verification_type(reason: str) -> str:
        text = (reason or "").lower()
        if "滑块" in reason or "拖动" in reason:
            return "slider"
        if "选" in reason or "图片" in reason:
            return "image_select"
        if "captcha" in text or "nocaptcha" in text:
            return "captcha"
        return "verification"

    def _captcha_wait(self, *, platform_code: str, prompt_id: str, query: str,
                      phase: str, reason: str, page, sel: dict | None = None,
                      timeout: float = 300.0) -> str:
        """Collector 的阻塞式接管回调：返回 verified | paused | timeout。

        回调期间不关闭 page/context/browser；所有 Playwright 调用都在采集线程
        （本回调线程）里执行，HTTP 线程只设置 Event，避免 sync API 跨线程。
        """
        name = next(
            (p.get("name") or platform_code for p in self._platforms
             if p.get("code") == platform_code),
            platform_code or "平台",
        )
        now = time.time()
        wait_started = now
        deadline = now + max(2.0, float(timeout or 300))
        shot_path = self._save_verification_shot(page, platform_code)
        started_at = datetime.now().astimezone().isoformat(timespec="seconds")
        batch_id = (self._batch or {}).get("id") or ""
        attempt_key = f"{batch_id}|{platform_code}|{prompt_id}"
        with self._lock:
            attempt = int(self._verification_attempts.get(attempt_key) or 0) + 1
            self._verification_attempts[attempt_key] = attempt
        self._save_verification_attempts()
        prev_status = self._status
        with self._lock:
            self._status = "needs_verification"
            self._verification_deadline = deadline
            self._verification_page = page
            self._verification_sel = dict(sel or {})
            self._verification_check_event = threading.Event()
            self._verification_pause_event = threading.Event()
            self._verification_focus_event = threading.Event()
            self._verification = {
                "status": "needs_verification",
                "verification_platform": platform_code,
                "verification_platform_name": name,
                "verification_prompt_id": prompt_id,
                "verification_query": query,
                "verification_type": self._verification_type(reason),
                "verification_reason": reason,
                "verification_phase": phase,
                "verification_started_at": started_at,
                "verification_deadline_at": datetime.fromtimestamp(deadline).astimezone().isoformat(timespec="seconds"),
                "verification_remaining_secs": int(deadline - now),
                "verification_screenshot": shot_path,
                "verification_attempt": attempt,
                "verification_check_count": 0,
                "verification_browser_open": True,
                "verification_check_failed": False,
                "verification_check_message": "",
            }
        self.log(
            f"检测到 {name} 平台验证码（{reason}）：采集已暂停，请人工完成验证"
            f"（最多 {int(deadline - now)} 秒）"
        )
        self._persist_verification()
        sync_thread = self._sync_verification_remote(dict(self._verification))
        self._upload_verification_shot(
            shot_path, platform_code, prompt_id, wait_for=sync_thread,
            attempt=attempt, started_at=started_at)
        try:
            self._notify_verification(name, query)
        except Exception as exc:  # noqa: BLE001 通知失败不得影响暂停/倒计时/问题锁
            self.log(f"人工验证通知失败（不影响暂停）：{exc}")
        self._safe_bring_front(page)

        # 验证窗口最长 5 分钟；只提醒一次容易被错过，这里每分钟再提醒，
        # 第 1 分钟额外再尝试一次把浏览器置前，之后只出声+右下角提醒，
        # 避免用户在操作其它窗口时被反复抢焦点。
        reminder_stop = threading.Event()

        def _reminder_loop() -> None:
            for idx in range(1, 6):
                if reminder_stop.wait(60.0):
                    return
                if not self._verification:
                    return
                try:
                    remaining = max(0, int(deadline - time.time()))
                    self.log(f"人工验证仍未完成：再次提醒（剩余约 {remaining} 秒）")
                    self._notify_verification(name, query)
                    if idx == 1:
                        self._safe_bring_front(page)
                except Exception:  # noqa: BLE001
                    return

        threading.Thread(target=_reminder_loop, daemon=True).start()

        result = "timeout"
        try:
            while time.time() < deadline:
                if self._stop_event.is_set():
                    result = "stopped"
                    break
                pause_evt = self._verification_pause_event
                if pause_evt is not None and pause_evt.is_set():
                    result = "paused"
                    break
                focus_evt = self._verification_focus_event
                if focus_evt is not None and focus_evt.is_set():
                    focus_evt.clear()
                    self._safe_bring_front(page)
                check_evt = self._verification_check_event
                if check_evt is not None and check_evt.is_set():
                    check_evt.clear()
                    ok, why = self._verification_page_ok(page, sel or {})
                    with self._lock:
                        if self._verification:
                            self._verification["verification_check_count"] = int(
                                self._verification.get("verification_check_count") or 0) + 1
                            self._verification["verification_check_failed"] = not ok
                            self._verification["verification_check_message"] = why
                    if ok:
                        result = "verified"
                        break
                    self.log(f"仍未检测到验证完成：{why}")
                # 用户完成滑块后验证码会自动消失；无需再点按钮也能继续。
                # 页面有可用选择器时同时确认登录态/输入框恢复正常，避免把
                # “验证码消失但页面被拦截”误判为验证通过。
                try:
                    if not self._collector._captcha_hit(page):
                        if sel:
                            ok, _why = self._verification_page_ok(page, sel)
                            if not ok:
                                with self._lock:
                                    if self._verification:
                                        self._verification[
                                            "verification_remaining_secs"] = max(
                                                0, int(deadline - time.time()))
                                self._stop_event.wait(1.0)
                                continue
                        result = "verified"
                        break
                except Exception:  # noqa: BLE001 页面被关闭/上下文暂不可用
                    with self._lock:
                        if self._verification:
                            self._verification["verification_browser_open"] = False
                with self._lock:
                    if self._verification:
                        self._verification["verification_remaining_secs"] = max(
                            0, int(deadline - time.time()))
                self._stop_event.wait(1.0)
        finally:
            reminder_stop.set()
            if result == "verified":
                try:
                    self._collector.last_verification_wait_secs = max(
                        0.0, time.time() - wait_started)
                except Exception:  # noqa: BLE001
                    pass
                self.log("人工验证已完成，继续当前问题（不重复发送）")
            elif result == "paused":
                self.log("已暂停该平台：当前问题保留未完成，批次不解锁")
            elif result == "stopped":
                self.log("已停止采集：人工验证未完成，当前问题保留未完成")
            else:
                self.log("人工验证超时：当前平台进入风控冷却，当前问题保留未完成")
            snapshot = dict(self._verification)
            with self._lock:
                self._verification = {}
                self._verification_deadline = 0
                self._verification_page = None
                self._verification_sel = {}
                self._verification_check_event = None
                self._verification_pause_event = None
                self._verification_focus_event = None
                if self._status == "needs_verification":
                    self._status = "running" if self._collecting else prev_status
            self._persist_verification()
            self._sync_verification_remote(snapshot, outcome=result)
        return result

    def _verification_page_ok(self, page, sel: dict) -> tuple[bool, str]:
        """“我已验证完成”的完整检查：验证码、登录态、输入框、额度。"""
        try:
            if self._collector._captcha_hit(page):
                return False, "验证码/滑块仍然可见，请完成验证后再试"
        except Exception:  # noqa: BLE001
            return False, "验证窗口已关闭或页面不可用"
        if sel:
            try:
                self._collector._check_login(page, sel)
            except LoginExpiredError:
                return False, "登录态已失效，请重新登录后再试"
            except Exception:  # noqa: BLE001
                pass
            try:
                if not self._collector._input_available(page, sel):
                    return False, "当前平台输入框尚未恢复"
            except Exception:  # noqa: BLE001
                pass
        try:
            self._collector._check_quota(page, "验证完成后")
        except QuotaExceededError:
            return False, "账号额度不足，请充值或换号后再试"
        except Exception:  # noqa: BLE001
            pass
        return True, ""

    def _save_verification_shot(self, page, platform_code: str) -> str:
        try:
            folder = os.path.join(self.app_dir, "verification")
            os.makedirs(folder, exist_ok=True)
            name = f"{platform_code or 'platform'}-{time.strftime('%Y%m%d-%H%M%S')}.png"
            path = os.path.join(folder, name)
            page.screenshot(path=path, full_page=False)
            return path
        except Exception:  # noqa: BLE001
            return ""

    def _upload_verification_shot(self, path: str, platform_code: str,
                                  prompt_id: str, wait_for=None,
                                  attempt: int = 0, started_at: str = "") -> None:
        """把验证码截图上传服务端，供远程管理员预览/下载。

        上传失败只记日志，不影响暂停、浏览器保持、倒计时和当前问题锁。
        服务端要求先有 needs_verification 状态，所以上传线程先等状态同步线程；
        若仍遇到 no_active_verification，短暂重试。
        """
        remote = self._remote
        if remote is None or not path:
            return
        try:
            data = Path(path).read_bytes()
        except Exception as exc:  # noqa: BLE001
            self.log(f"读取验证码截图失败（不影响暂停）：{exc}")
            return
        if len(data) > 5 * 1024 * 1024:
            self.log("验证码截图超过 5MB，已跳过上传（本地截图保留）")
            return
        suffix = Path(path).suffix.lower()
        content_type = "image/jpeg" if suffix in (".jpg", ".jpeg") else "image/png"

        def worker() -> None:
            if wait_for is not None:
                try:
                    wait_for.join(timeout=12)
                except Exception:  # noqa: BLE001
                    pass
            for try_no in range(3):
                try:
                    resp = remote.verification_shot(
                        data, platform=platform_code, prompt_id=prompt_id,
                        content_type=content_type,
                        attempt=attempt, started_at=started_at,
                    )
                    self.log(
                        "验证码截图已上传服务端："
                        f"{resp.get('filename') or resp.get('bytes') or 'ok'}")
                    return
                except Exception as exc:  # noqa: BLE001
                    # 状态同步略慢时服务端会先返回 409；重试两次。
                    if try_no < 2 and "no_active_verification" in str(exc):
                        time.sleep(1.0)
                        continue
                    self.log(f"验证码截图上传失败（不影响暂停）：{exc}")
                    return

        threading.Thread(target=worker, daemon=True).start()

    def _safe_bring_front(self, page, *, focus_app: bool = True) -> None:
        """把采集助手窗口（可选）和当前平台的浏览器窗口拉到前台。

        浏览器最后置前，保证验证码/滑块窗口在最上层；助手窗口自动滚动到
        验证卡片，用户即使先看助手也能点「打开验证窗口」。
        """
        try:
            page.bring_to_front()
        except Exception:  # noqa: BLE001
            pass
        if os.name != "nt":
            return
        code = ""
        with self._lock:
            code = str((self._verification or {}).get("verification_platform") or "")
        app_ok = False
        if focus_app:
            try:
                app_ok = self._focus_app_window()
            except Exception:  # noqa: BLE001
                app_ok = False
        browser_ok = False
        if code:
            try:
                browser_ok = self._focus_browser_window(code)
            except Exception:  # noqa: BLE001
                browser_ok = False
            if browser_ok:
                self.log(f"已把 {code} 的采集浏览器窗口置前，请完成验证")
            else:
                self.log(
                    f"未找到 {code} 的采集浏览器窗口（可能已关闭）；"
                    "请查看采集助手的验证提示，或重新打开该平台"
                )
        elif app_ok:
            self.log("已把采集助手窗口置前")

    def _focus_app_window(self) -> bool:
        """把采集助手窗口（--app 窗口）置前；--no-window 模式或失败返回 False。"""
        if os.name != "nt":
            return False
        return self._focus_windows_for_profile(
            os.path.join(self.app_dir, "window_profile"))

    def _focus_browser_window(self, platform_code: str) -> bool:
        """把对应平台档案的 Chrome/Edge 窗口强制拉到前台。"""
        if os.name != "nt":
            return False
        return self._focus_windows_for_profile(
            self._collector.profile_dir(platform_code))

    def _focus_windows_for_profile(self, profile_dir_path: str) -> bool:
        """按 user-data-dir 找到浏览器进程，恢复/置顶并闪烁任务栏。

        page.bring_to_front() 只切浏览器内的标签页；Windows 不允许后台进程
        直接抢焦点时，窗口仍会留在后面。这里按 user-data-dir 找到浏览器进程，
        再用 Win32 枚举顶层窗口并恢复/置顶；同时 FlashWindowEx 闪任务栏，
        即使用户正在别的程序里也能看到提示。
        """
        import ctypes
        from ctypes import wintypes

        profile = os.path.normcase(profile_dir_path)
        pattern = profile.replace("'", "''")
        script = (
            "Get-CimInstance Win32_Process -Filter "
            "\"name='chrome.exe' or name='msedge.exe'\" | "
            f"Where-Object {{ $_.CommandLine -like '*{pattern}*' }} | "
            "Select-Object -ExpandProperty ProcessId"
        )
        out = self._run_hidden_powershell_output(script, timeout=10)
        pids = {int(x) for x in out.split() if x.strip().isdigit()}
        if not pids:
            return False

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.GetForegroundWindow.restype = wintypes.HWND
        user32.GetWindowThreadProcessId.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
        user32.GetWindowThreadProcessId.restype = wintypes.DWORD
        user32.IsWindowVisible.argtypes = [wintypes.HWND]
        user32.IsIconic.argtypes = [wintypes.HWND]
        user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
        user32.BringWindowToTop.argtypes = [wintypes.HWND]
        user32.SetForegroundWindow.argtypes = [wintypes.HWND]
        user32.SwitchToThisWindow.argtypes = [wintypes.HWND, wintypes.BOOL]
        user32.AttachThreadInput.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.BOOL]
        user32.GetWindowRect.argtypes = [
            wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD

        handles: list[int] = []
        enum_proc = ctypes.WINFUNCTYPE(ctypes.c_bool, wintypes.HWND, wintypes.LPARAM)

        def _enum(hwnd, _lparam):
            pid = wintypes.DWORD()
            user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
            if pid.value in pids and user32.IsWindowVisible(hwnd):
                rect = wintypes.RECT()
                if user32.GetWindowRect(hwnd, ctypes.byref(rect)):
                    width = rect.right - rect.left
                    height = rect.bottom - rect.top
                    if width >= 300 and height >= 200:
                        handles.append(int(hwnd))
            return True

        callback = enum_proc(_enum)
        user32.EnumWindows.argtypes = [ctypes.c_void_p, wintypes.LPARAM]
        user32.EnumWindows.restype = wintypes.BOOL
        user32.EnumWindows(ctypes.cast(callback, ctypes.c_void_p), 0)
        if not handles:
            return False
        # EnumWindows 按 Z 序从上到下；取第一个即当前最上层的窗口。
        hwnd = handles[0]

        # 任务栏闪烁：不受前台锁限制，用户在别的程序里也能看到。
        try:
            class FLASHWINFO(ctypes.Structure):
                _fields_ = [
                    ("cbSize", wintypes.UINT),
                    ("hwnd", wintypes.HWND),
                    ("dwFlags", wintypes.DWORD),
                    ("uCount", wintypes.UINT),
                    ("dwTimeout", wintypes.DWORD),
                ]

            user32.FlashWindowEx.argtypes = [ctypes.POINTER(FLASHWINFO)]
            info = FLASHWINFO(
                ctypes.sizeof(FLASHWINFO), hwnd,
                0x00000003 | 0x0000000C,  # FLASHW_ALL | FLASHW_TIMERNOFG
                5, 0,
            )
            user32.FlashWindowEx(ctypes.byref(info))
        except Exception:  # noqa: BLE001
            pass

        if user32.IsIconic(hwnd):
            user32.ShowWindow(hwnd, 9)  # SW_RESTORE
        foreground = user32.GetForegroundWindow()
        fg_thread = user32.GetWindowThreadProcessId(foreground, None) if foreground else 0
        cur_thread = kernel32.GetCurrentThreadId()
        attached = False
        if fg_thread and fg_thread != cur_thread:
            attached = bool(user32.AttachThreadInput(cur_thread, fg_thread, True))
        try:
            user32.BringWindowToTop(hwnd)
            user32.SetForegroundWindow(hwnd)
            user32.SwitchToThisWindow(hwnd, True)
        finally:
            if attached:
                user32.AttachThreadInput(cur_thread, fg_thread, False)
        return True

    @staticmethod
    def _run_hidden_powershell_output(script: str, *, timeout: int = 10) -> str:
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-WindowStyle", "Hidden", "-Command", script],
                capture_output=True, text=True, encoding="utf-8", errors="replace",
                timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.stdout or ""
        except Exception:  # noqa: BLE001
            return ""

    def verification_focus(self) -> dict:
        if not self._verification:
            raise RuntimeError("当前没有等待人工验证的任务")
        evt = self._verification_focus_event
        if evt is not None:
            evt.set()
            return {"ok": True}
        raise RuntimeError("验证窗口已关闭：请重新登录/打开该平台窗口，或点「暂停该平台」")

    def verification_check(self) -> dict:
        if not self._verification:
            raise RuntimeError("当前没有等待人工验证的任务")
        evt = self._verification_check_event
        if evt is not None:
            evt.set()
            return {"ok": True, "checking": True}
        return {"ok": False,
                "detail": "验证窗口已关闭：请重新打开该平台窗口，或点「暂停该平台」"}

    def verification_pause(self) -> dict:
        if not self._verification:
            raise RuntimeError("当前没有等待人工验证的任务")
        evt = self._verification_pause_event
        if evt is not None:
            evt.set()
            with self._lock:
                if self._verification:
                    self._verification["status"] = "manual_paused"
            return {"ok": True}
        # 程序重启后恢复的验证记录：没有采集线程，直接落冷却并清除。
        platform = self._verification.get("verification_platform") or ""
        if platform:
            self._collector.record_risk_hit(platform)
        with self._lock:
            self._verification = {}
            if self._status == "needs_verification":
                self._status = "connected" if self._batch else "idle"
        self._persist_verification()
        self._sync_verification_remote({}, outcome="paused")
        self.log(f"已暂停 {platform or '该平台'} 并进入风控冷却")
        return {"ok": True}

    def verification_screenshot_path(self) -> str:
        path = (self._verification or {}).get("verification_screenshot") or ""
        return path if path and os.path.isfile(path) else ""

    def notification_repeat(self) -> dict:
        if not self._verification:
            raise RuntimeError("当前没有需要通知的人工验证")
        name = (self._verification.get("verification_platform_name")
                or self._verification.get("verification_platform") or "平台")
        self._notify_verification(name, self._verification.get("verification_query") or "")
        return {"ok": True}

    def _notify_verification(self, name: str, query: str) -> None:
        """只在 Windows 右下角弹一次人工操作提示；不调用远程通知渠道。

        用户已确认：只需要桌面右下角弹窗，不做企业微信/飞书/Webhook。
        弹窗失败不影响暂停、倒计时和当前问题锁。
        """
        threading.Thread(
            target=self._windows_notify_worker, args=(name,),
            daemon=True,
        ).start()

    def _windows_notify_worker(self, name: str) -> None:
        if os.name != "nt":
            return
        safe_name = "".join(
            ch for ch in str(name or "平台")
            if ch not in "<>&'\"\n\r\t"
        )[:40] or "平台"
        title = "AnswerBit 需要人工验证"
        body = f"{safe_name}触发了滑块/验证码，采集已暂停。请打开采集浏览器完成验证。"
        # 先出声：Toast/右下角提醒可能被专注助手或通知设置静音，
        # 提示音是最后一道能让人抬头的提醒。
        try:
            self._run_hidden_powershell(
                "try { [System.Media.SystemSounds]::Exclamation.Play(); "
                "Start-Sleep -Milliseconds 250; [console]::Beep(1000,200); "
                "Start-Sleep -Milliseconds 150; [console]::Beep(1200,200) } catch {}",
                timeout=10,
            )
        except Exception:  # noqa: BLE001
            pass
        # 优先用 Windows Toast：实机已验证会出现在屏幕右下角；
        # WinRT XML 类型必须显式加载，否则 New-Object 会失败。
        aumid = "AnswerBit.Collector"
        toast = (
            "$ErrorActionPreference='Stop';"
            "try {"
            f"$k='HKCU:\\SOFTWARE\\Classes\\AppUserModelId\\{aumid}';"
            "if (-not (Test-Path $k)) { New-Item -Path $k -Force | Out-Null };"
            "Set-ItemProperty -Path $k -Name DisplayName "
            "-Value 'AnswerBit 采集小助手' -Force;"
            "[Windows.UI.Notifications.ToastNotificationManager, "
            "Windows.UI.Notifications, ContentType=WindowsRuntime] | Out-Null;"
            "[Windows.Data.Xml.Dom.XmlDocument, Windows.Data.Xml.Dom, "
            "ContentType=WindowsRuntime] | Out-Null;"
            "$xml = New-Object Windows.Data.Xml.Dom.XmlDocument;"
            "$xml.LoadXml('<toast><visual><binding template=\"ToastGeneric\">"
            f"<text>{title}</text><text>{body}</text>"
            "</binding></visual></toast>');"
            "$t = [Windows.UI.Notifications.ToastNotification]::new($xml);"
            "$notifier = [Windows.UI.Notifications.ToastNotificationManager]"
            f"::CreateToastNotifier('{aumid}');"
            "if ($null -eq $notifier) { exit 2 }"
            "$notifier.Show($t);"
            "exit 0"
            "} catch { exit 1 }"
        )
        toast_ok = self._run_hidden_powershell(toast, timeout=15)
        # Toast 不可用时退回系统托盘气泡（右下角）；气泡失败会显式返回非 0。
        balloon = (
            "$ErrorActionPreference='Stop';"
            "try {"
            "Add-Type -AssemblyName System.Windows.Forms;"
            "Add-Type -AssemblyName System.Drawing;"
            "$n = New-Object System.Windows.Forms.NotifyIcon;"
            "if ($null -eq $n) { exit 2 }"
            "$n.Icon = [System.Drawing.SystemIcons]::Warning;"
            f"$n.BalloonTipTitle = '{title}';"
            f"$n.BalloonTipText = '{body}';"
            "$n.Visible = $true;"
            "$n.ShowBalloonTip(10000);"
            "if (-not $n.Visible) { exit 3 }"
            "$end = (Get-Date).AddSeconds(11);"
            "while ((Get-Date) -lt $end) {"
            "  [System.Windows.Forms.Application]::DoEvents();"
            "  Start-Sleep -Milliseconds 100;"
            "}"
            "$n.Dispose();"
            "exit 0"
            "} catch { exit 1 }"
        )
        if not toast_ok and not self._run_hidden_powershell(balloon, timeout=20):
            try:
                self.log("系统通知不可用（Toast 和托盘气泡均失败）；"
                         "改用右下角置顶提醒")
            except Exception:  # noqa: BLE001
                pass
        # 无论系统通知是否成功，都在屏幕右下角显示 15 秒置顶提醒：
        # Windows 通知可能被专注助手/通知设置静音，置顶窗口不受影响。
        self._show_corner_reminder(title, body)

    def _show_corner_reminder(self, title: str, body: str) -> None:
        """Windows 右下角置顶提醒窗口（15 秒，不占任务栏，点击关闭）。"""
        if os.name != "nt":
            return
        safe_title = str(title or "").replace("'", "''")
        safe_body = str(body or "").replace("'", "''")
        script = (
            "$ErrorActionPreference='Stop';"
            "try {"
            "Add-Type -AssemblyName System.Windows.Forms;"
            "Add-Type -AssemblyName System.Drawing;"
            "$f=New-Object System.Windows.Forms.Form;"
            "$f.FormBorderStyle='None';$f.StartPosition='Manual';"
            "$f.TopMost=$true;$f.ShowInTaskbar=$false;"
            "$f.BackColor=[System.Drawing.Color]::FromArgb(30,32,36);"
            "$f.Width=380;$f.Height=96;"
            "$wa=[System.Windows.Forms.Screen]::PrimaryScreen.WorkingArea;"
            "$f.Left=$wa.Right-$f.Width-16;$f.Top=$wa.Bottom-$f.Height-16;"
            "$t=New-Object System.Windows.Forms.Label;"
            f"$t.Text='{safe_title}';"
            "$t.ForeColor=[System.Drawing.Color]::White;"
            "$t.Font=New-Object System.Drawing.Font('Microsoft YaHei UI',11,"
            "[System.Drawing.FontStyle]::Bold);"
            "$t.Left=14;$t.Top=10;$t.Width=352;$t.Height=26;"
            "$b=New-Object System.Windows.Forms.Label;"
            f"$b.Text='{safe_body}';"
            "$b.ForeColor=[System.Drawing.Color]::FromArgb(220,220,220);"
            "$b.Font=New-Object System.Drawing.Font('Microsoft YaHei UI',9);"
            "$b.Left=14;$b.Top=40;$b.Width=352;$b.Height=46;"
            "$f.Controls.Add($t);$f.Controls.Add($b);"
            "$f.Add_Click({$f.Close()});$t.Add_Click({$f.Close()});"
            "$b.Add_Click({$f.Close()});"
            "$f.Show();"
            "$end=(Get-Date).AddSeconds(15);"
            "while ((Get-Date) -lt $end) {"
            "  [System.Windows.Forms.Application]::DoEvents();"
            "  Start-Sleep -Milliseconds 100"
            "};"
            "$f.Close();exit 0"
            "} catch { exit 1 }"
        )
        def worker() -> None:
            try:
                if not self._run_hidden_powershell(script, timeout=25):
                    self.log("右下角置顶提醒显示失败（不影响验证倒计时）")
            except Exception:  # noqa: BLE001
                pass

        threading.Thread(target=worker, daemon=True).start()

    @staticmethod
    def _run_hidden_powershell(script: str, *, timeout: int = 15) -> bool:
        try:
            proc = subprocess.run(
                ["powershell.exe", "-NoProfile", "-NonInteractive",
                 "-WindowStyle", "Hidden", "-Command", script],
                capture_output=True, timeout=timeout,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            )
            return proc.returncode == 0
        except Exception:  # noqa: BLE001
            return False

    def _load_verification_attempts(self) -> dict:
        """读取每个 批次|平台|问题 的验证 attempt 计数（重启后继续递增）。"""
        try:
            with open(self._verification_attempts_path, "r", encoding="utf-8") as f:
                data = json.load(f)
            if not isinstance(data, dict):
                return {}
            out = {}
            for key, value in data.items():
                try:
                    out[str(key)] = int(value)
                except (TypeError, ValueError):
                    continue
            return out
        except FileNotFoundError:
            return {}
        except Exception:  # noqa: BLE001
            return {}

    def _save_verification_attempts(self) -> None:
        try:
            with open(self._verification_attempts_path, "w", encoding="utf-8") as f:
                json.dump(self._verification_attempts, f,
                          ensure_ascii=False, indent=2)
        except Exception:  # noqa: BLE001
            pass

    def _persist_verification(self) -> None:
        """风险/验证状态持久化：重启后仍能看到未完成验证，不自动发下一条。"""
        try:
            if self._verification:
                data = dict(self._verification)
                data["status"] = "waiting_verification_resume"
                with open(self._verification_state_path, "w", encoding="utf-8") as f:
                    json.dump(data, f, ensure_ascii=False, indent=2)
            else:
                try:
                    os.remove(self._verification_state_path)
                except FileNotFoundError:
                    pass
        except Exception:  # noqa: BLE001
            pass

    def _restore_verification_state(self) -> None:
        try:
            with open(self._verification_state_path, "r", encoding="utf-8") as f:
                data = json.load(f)
        except FileNotFoundError:
            return
        except Exception:  # noqa: BLE001
            return
        if not isinstance(data, dict) or not data:
            return
        data["status"] = "waiting_verification_resume"
        data["verification_browser_open"] = False
        data["verification_remaining_secs"] = 0
        self._verification = data
        self._status = "needs_verification"
        self._verification_deadline = 0
        self.log(
            "发现未完成的人工验证记录：验证窗口已关闭；"
            "请重新打开该平台窗口完成验证，或点「暂停该平台」"
        )

    def _sync_verification_remote(self, verification: dict,
                                  outcome: str = ""):
        """把验证状态同步到服务端批次（失败只记日志，不影响暂停/采集）。

        返回同步线程，供截图上传线程等待“状态先落库”。
        """
        remote = self._remote
        if remote is None:
            return None
        payload = dict(verification or {})
        if outcome:
            payload.update({
                "status": "resolved",
                "verification_result": outcome,
                "resolved_at": datetime.now().astimezone().isoformat(timespec="seconds"),
            })
        elif not payload:
            return None

        def worker() -> None:
            try:
                remote.verification(payload)
            except Exception as exc:  # noqa: BLE001
                self.log(f"同步人工验证状态失败：{exc}")

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        return thread

    def _gap_seconds(self, platforms: list[dict]) -> float:
        los, his = [], []
        for p in platforms:
            lo, hi = p.get("interval") or [45, 120]
            try:
                los.append(float(lo))
                his.append(float(hi))
            except (TypeError, ValueError):
                continue
        lo = max(los) if los else 45.0
        hi = max(his) if his else max(lo, 120.0)
        if hi < lo:
            lo, hi = hi, lo
        return random.uniform(lo, hi)

    def _sleep_countdown(self, seconds: float) -> bool:
        """可被停止打断的等待；返回 True 表示被停止。"""
        end = time.time() + max(0.0, seconds)
        while time.time() < end:
            if self._stop_event.is_set():
                with self._lock:
                    self._countdown = 0
                return True
            with self._lock:
                self._countdown = max(0, int(end - time.time()))
            time.sleep(1.0)
        with self._lock:
            self._countdown = 0
        return False

    def _collect_worker(self, run_id: str, pids: list[str], platforms: list[dict],
                        prompts: dict[str, str], remote: RemoteClient) -> None:
        aborted = False
        manual = False
        reason = ""
        started = False
        contexts: dict = {}
        pages: dict = {}
        first: dict[str, bool] = {p["code"]: True for p in platforms if p.get("chat_url")}
        skip_batch: dict[str, str] = {}

        try:
            preflight_skips: dict[str, str] = {}
            try:
                # 补采只校验本次真正要补的平台；非目标平台网络抖动不应卡住整批。
                needed_codes = {
                    code for pid in pids
                    for code in (self._needed_platforms.get(pid) or [])
                }
                targets = platforms
                if needed_codes:
                    targets = [
                        p for p in platforms
                        if (p.get("code") or "") in needed_codes
                    ]
                preflight_skips = self._preflight_logins(targets)
            except Exception as exc:  # noqa: BLE001
                with self._lock:
                    self._error = str(exc)
                    self._status = "failed"
                self.log(f"拒绝开跑：{exc}")
                raise _PreflightRejected(str(exc)) from exc
            skip_batch.update(preflight_skips)
            try:
                remote.start(run_id)
                started = True
            except RemoteError as exc:
                raise RuntimeError(f"服务端启动采集失败：{exc}") from exc

            pw, flavor = start_playwright()
            self.log(f"浏览器驱动：{flavor}")
            try:
                for idx, pid in enumerate(pids):
                    if self._stop_event.is_set():
                        manual = True
                        reason = "用户手动停止"
                        break
                    prompt_text = prompts.get(pid) or ""
                    results: list[dict] = []
                    with self._lock:
                        self._current_prompt_id = pid
                        self._phase = "typing"
                    self.log(f"—— 第 {idx + 1}/{len(pids)} 条：{prompt_text[:40]} ——")

                    needed_set = None
                    with self._lock:
                        if self._needed_platforms and pid in self._needed_platforms:
                            needed_set = set(self._needed_platforms.get(pid) or [])
                    if needed_set is not None and not needed_set:
                        self.log("  全部目标平台已有成功回答，跳过本条")

                    reported_ok: set[str] = set()
                    last_status = ""

                    def add_result(result: dict) -> None:
                        """一个平台完成就立刻回传，避免其它平台卡住时已抓正文丢失。"""
                        nonlocal last_status
                        results.append(result)
                        code = result.get("platform") or ""
                        with self._lock:
                            self._phase = "reporting"
                        self._set_channel_status(
                            pid, code, result.get("status") or "failed",
                            result.get("error") or "",
                        )
                        try:
                            resp = remote.report_prompt(run_id, pid, [result])
                            reported_ok.add(code)
                            last_status = resp.get("prompt_status") or "failed"
                            self.log(
                                f"  已回传 {code}：{last_status} · "
                                f"入库 {resp.get('records', 0)} 条"
                            )
                        except Exception as exc:  # noqa: BLE001
                            self.log(f"  回传 {code} 失败：{exc}")
                            self._error = str(exc)

                    for p in platforms:
                        code = p.get("code") or ""
                        name = p.get("name") or code
                        if needed_set is not None and code not in needed_set:
                            add_result({"platform": code, "status": "skipped",
                                            "error": "已有成功回答，补采略过"})
                            if needed_set:
                                self.log(f"  跳过 {name}：已有成功回答，补采略过")
                            continue
                        if self._stop_event.is_set():
                            manual = True
                            reason = "用户手动停止"
                            break
                        if not p.get("chat_url"):
                            add_result({"platform": code, "status": "skipped",
                                            "error": "平台未配置对话页地址 chat_url"})
                            continue
                        if code in skip_batch:
                            add_result({"platform": code, "status": "failed",
                                            "error": skip_batch[code]})
                            self.log(f"  跳过 {name}：{skip_batch[code]}")
                            continue
                        try:
                            if code not in contexts:
                                contexts[code] = self._collector.launch_context(
                                    pw, code, headless=False,
                                    # 百度AI+ 不需要登录：用内置 Chromium，避开系统
                                    # Chrome 的强制代理策略（代理未启动会整批失败）。
                                    prefer_bundled=bool(
                                        self._collector.selectors_for(p).get("search_mode")),
                                )
                                ctx = contexts[code]
                                pages[code] = ctx.pages[0] if ctx.pages else ctx.new_page()
                            page = pages[code]
                            text, links = self._collector.ask(
                                page, p, prompt_text, first=first.get(code, False),
                                phase_cb=lambda name, _pid=pid: self._set_phase(_pid, name),
                                prompt_id=pid,
                            )
                            first[code] = False
                            add_result({
                                "platform": code, "status": "success",
                                "answer_text": text, "links": links,
                                "share_url": getattr(self._collector, "last_share_url", ""),
                                "share_capture": getattr(
                                    self._collector, "last_share_capture", {}) or {},
                                "error": "",
                                # False = 等到总超时按当前内容返回，服务端标记补采
                                "complete": bool(getattr(self._collector, "last_complete", True)),
                                # stream = 网络层判定生成结束；dom = 正文稳定判稳；timeout = 总超时
                                "completion_source": getattr(
                                    self._collector, "last_completion_source", "dom"),
                            })
                            self.log(
                                f"  ✓ {name}：回答 {len(text)} 字 · 引用 {len(links)} 条"
                                + ("" if getattr(self._collector, "last_complete", True)
                                   else "（未确认生成完成，已要求补采）")
                            )
                        except CaptchaError as exc:
                            outcome = getattr(exc, "verification_outcome", "")
                            if outcome == "paused":
                                reason_text = "人工暂停平台：验证码未处理，本批跳过该平台"
                            elif outcome == "timeout":
                                reason_text = "人工验证超时：本批跳过该平台并进入风控冷却"
                            elif outcome == "stopped":
                                reason_text = "用户停止采集：验证未完成"
                            else:
                                reason_text = self._failure_text(exc)
                            add_result({"platform": code, "status": "failed",
                                            "error": reason_text})
                            self.log(f"  ⚠ {name} 触发风控：{exc}")
                            if outcome == "stopped":
                                # 用户主动停止不算风控命中，不记冷却/连击。
                                cooldown = self._collector.risk_cooldown_remaining(code)
                            else:
                                cooldown = self._collector.record_risk_hit(code)
                            minutes = max(1, math.ceil(cooldown / 60)) if cooldown else 0
                            skip_batch[code] = (
                                f"{reason_text}"
                                + (f"；风控冷却中（约 {minutes} 分钟）" if minutes else "")
                            )
                            if minutes:
                                self.log(
                                    f"  本批踢掉 {name}，继续其它平台；"
                                    f"该平台冷却约 {minutes} 分钟"
                                )
                            if code in contexts:
                                try:
                                    contexts[code].close()
                                except Exception:  # noqa: BLE001
                                    pass
                                contexts.pop(code, None)
                                pages.pop(code, None)
                        except QuotaExceededError as exc:
                            add_result({"platform": code, "status": "failed",
                                            "error": self._failure_text(exc)})
                            skip_batch[code] = (
                                f"{name}账号额度不足，本批已跳过；"
                                "请充值、等待额度恢复或更换账号后重采"
                            )
                            self.log(f"  ⚠ {name} 额度不足：{exc}")
                            self.log(
                                f"  {name} 本批不再重试；请充值、等待额度恢复、"
                                "更换账号后重采，或在后台使用 AI 抓取兜底"
                            )
                            if code in contexts:
                                try:
                                    contexts[code].close()
                                except Exception:  # noqa: BLE001
                                    pass
                                contexts.pop(code, None)
                                pages.pop(code, None)
                        except LoginExpiredError as exc:
                            # flag 只是提示：真实页面校验失败时立即摘掉，UI 会显示“去登录”
                            self._collector.clear_login_flag(code)
                            skip_batch[code] = "登录失效：本批已跳过该平台"
                            add_result({"platform": code, "status": "failed",
                                            "error": self._failure_text(exc)})
                            self.log(f"  ⚠ {name} 登录态失效：{exc}")
                            self.log("  登录失效：已跳过该平台，继续其他平台")
                            if code in contexts:
                                try:
                                    contexts[code].close()
                                except Exception:  # noqa: BLE001
                                    pass
                                contexts.pop(code, None)
                                pages.pop(code, None)
                        except PageInitTimeout as exc:
                            add_result({"platform": code, "status": "failed",
                                            "error": self._failure_text(exc)})
                            self.log(f"  ⚠ {name} 页面初始化超时：{exc}")
                            aborted = True
                            reason = str(exc)
                            break
                        except Exception as exc:  # noqa: BLE001
                            add_result({"platform": code, "status": "failed",
                                            "error": self._failure_text(exc)})
                            self.log(f"  ✗ {name}：{str(exc)[:160]}")
                        if self._stop_event.wait(random.uniform(2.0, 6.0)):
                            manual = True
                            reason = "用户手动停止"
                            break

                    # 逐平台已回传；这里只补传失败的平台，并落最终状态
                    pending = [r for r in results
                               if (r.get("platform") or "") not in reported_ok]
                    if pending:
                        try:
                            resp = remote.report_prompt(run_id, pid, pending)
                            last_status = resp.get("prompt_status") or last_status
                            self.log(
                                f"  补回传 {len(pending)} 个平台：{last_status} · "
                                f"入库 {resp.get('records', 0)} 条"
                            )
                        except Exception as exc:  # noqa: BLE001
                            self.log(f"  回传失败：{exc}")
                            self._error = str(exc)
                            last_status = "failed"
                    if last_status:
                        with self._lock:
                            if self._batch is not None:
                                pr = dict(self._batch.get("prompt_results") or {})
                                pr[pid] = last_status
                                self._batch["prompt_results"] = pr
                    self._sync_logs()

                    with self._lock:
                        self._progress["done"] = idx + 1
                        self._current_prompt_id = ""
                        self._phase = ""
                    if aborted or manual:
                        break
                    if idx < len(pids) - 1:
                        gap = self._gap_seconds(platforms)
                        with self._lock:
                            self._phase = "gap"
                        self.log(f"拟人间隔：等待 {gap:.0f} 秒后采下一条")
                        stopped = self._sleep_countdown(gap)
                        with self._lock:
                            self._phase = ""
                        if stopped:
                            manual = True
                            reason = "用户手动停止"
                            break
            finally:
                for ctx in contexts.values():
                    try:
                        ctx.close()
                    except Exception:  # noqa: BLE001
                        pass
                try:
                    pw.stop()
                except Exception:  # noqa: BLE001
                    pass

        except _PreflightRejected:
            pass
        except Exception as exc:  # noqa: BLE001
            with self._lock:
                self._error = str(exc)
                self._status = "error"
            self.log(f"采集中断：{exc}")
        finally:
            self._worker_finishing = True
            with self._lock:
                self._collecting = False
                self._countdown = 0
                self._current_prompt_id = ""
                self._phase = ""
                current_results = dict((self._batch or {}).get("prompt_results") or {})
                current_ids = list((self._batch or {}).get("prompt_ids") or [])
                has_pending = any(
                    current_results.get(pid) != "success" for pid in current_ids
                )
                if self._status == "running":
                    if aborted:
                        self._status = "failed"
                    elif manual:
                        self._status = "stopped"
                    elif self._error:
                        self._status = "error"
                    elif has_pending:
                        self._status = "incomplete"
                    else:
                        self._status = "done"
                self._login_platform = ""
            if aborted:
                self.log(f"本批已中止：{reason or '平台风控/登录态异常'}；请处理后重试")
            elif manual:
                self.log("已停止；未完成项保留，可再次开始补采")
            elif self._error:
                self.log(f"采集结束但有错误：{self._error}")
            elif self._status == "incomplete":
                self.log("本批执行结束但仍有未完成项；重新开始只补采失败渠道")
            else:
                self.log("采集完成")
            # finish() 前把最终日志（含诊断包路径）推到服务端
            self._sync_logs(force=True)
            if started:
                try:
                    remote.finish(run_id, aborted=aborted, manual_stop=manual, reason=reason)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"结束批次失败：{exc}")
                    self._sync_logs(force=True)

    # ---- 退出 ----
    def _kill_profile_browsers(self) -> None:
        """尽力关掉本组件启动的 Chrome/Edge（命令行里带本机 profiles 目录）。静默，无控制台闪窗。"""
        try:
            self._collector.kill_profile_browsers()
        except Exception:  # noqa: BLE001
            pass

    def shutdown(self) -> None:
        self._stop_event.set()
        self._sync_stop.set()
        if self._login_running():
            self.cancel_login(wait=True)
        # 窗口关闭时主动把批次收尾，避免服务端一直显示 running
        if self._collecting and not self._worker_finishing and self._remote is not None and self._run_id:
            try:
                self._sync_logs(force=True)
                self._remote.finish(self._run_id, manual_stop=True, reason="关闭小组件")
            except Exception:  # noqa: BLE001
                pass
        t = self._collect_thread
        if t is not None and t.is_alive():
            t.join(timeout=8)
        self._sync_logs(force=True)
        self._kill_profile_browsers()
        with self._lock:
            self._collecting = False
