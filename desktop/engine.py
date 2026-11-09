"""桌面小组件的本地引擎：连接任务、本机登录、串行采集、回传结果。"""

from __future__ import annotations

import json
import math
import os
import random
import threading
import time
import uuid
from collections import deque

try:  # 支持 python -m desktop.main 与 PyInstaller 单文件两种运行方式
    from .collector import (
        AnswerTimeoutError,
        CaptchaError,
        LocalCollector,
        LoginExpiredError,
        PageInitTimeout,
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
        self._status = "idle"        # idle | connected | exhausted | running | incomplete | done | failed | stopped | error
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
                platforms.append({
                    "code": p.get("code") or "",
                    "name": p.get("name") or p.get("code") or "",
                    "chat_url": p.get("chat_url") or "",
                    "configured": self._collector.is_logged_in(p.get("code") or ""),
                    "verified": self._collector.is_login_verified(p.get("code") or ""),
                    "risk_cooldown": self._collector.risk_cooldown_remaining(
                        p.get("code") or ""
                    ),
                })
            batch = self._batch or {}
            prompts = [
                {"id": pid, "text": (self._prompts.get(pid) or "")}
                for pid in (batch.get("prompt_ids") or [])
            ]
            results = dict(batch.get("prompt_results") or {})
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
                "login_running": self._login_running(),
                "login_platform": self._login_platform,
                "login_error": self._login_error,
                "collecting": self._collecting,
                "current_prompt_id": self._current_prompt_id,
                "phase": self._phase,
                "last_diagnostic": self._last_diagnostic,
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
        """开跑前校验各平台真实登录态；失败清标记并抛错列出平台。"""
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
            if self._stop_event.is_set():
                raise RuntimeError("用户手动停止")
            try:
                self._collector.preflight_login(p, ready_timeout=12)
            except CaptchaError as exc:
                self._collector.clear_login_flag(code)
                raise RuntimeError(f"开跑前校验触发风控（{name}）：{exc}") from exc
            except LoginExpiredError as exc:
                self._collector.clear_login_flag(code)
                failed.append(name or code)
                self.log(f"  ✗ {name} 登录无效：{exc}")
            except Exception as exc:  # noqa: BLE001
                self._collector.clear_login_flag(code)
                failed.append(name or code)
                self.log(f"  ✗ {name} 开跑前校验异常：{exc}")
        with self._lock:
            self._phase = ""
        if failed:
            raise RuntimeError("开跑前校验未通过，请重新登录后再采集：" + "、".join(failed))
        return skipped

    # ---- 采集 ----
    def start_collect(self) -> None:
        with self._lock:
            if not self._batch or not self._remote:
                raise RuntimeError("请先连接任务")
            if self._collecting:
                raise RuntimeError("采集已在进行中")
            if self._login_running():
                raise RuntimeError("登录流程进行中，请先点「取消登录」或完成保存")
            no_url = [p.get("code") for p in self._platforms if not p.get("chat_url")]
            if no_url:
                raise RuntimeError(
                    f"平台未配置对话页地址 chat_url：{', '.join(no_url)}，请联系管理员补齐"
                )
            missing = [
                p.get("code") for p in self._platforms
                if p.get("chat_url") and not self._collector.is_logged_in(p.get("code") or "")
            ]
            if missing:
                raise RuntimeError(f"还有平台未登录：{', '.join(missing)}")
            results = dict(self._batch.get("prompt_results") or {})
            pids = [
                pid for pid in (self._batch.get("prompt_ids") or [])
                if results.get(pid) != "success"
            ]
            if not pids:
                raise RuntimeError("本批提问已全部采集成功")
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
                preflight_skips = self._preflight_logins(platforms)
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
                                contexts[code] = self._collector.launch_context(pw, code, headless=False)
                                ctx = contexts[code]
                                pages[code] = ctx.pages[0] if ctx.pages else ctx.new_page()
                            page = pages[code]
                            text, links = self._collector.ask(
                                page, p, prompt_text, first=first.get(code, False),
                                phase_cb=lambda name, _pid=pid: self._set_phase(_pid, name),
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
                            add_result({"platform": code, "status": "failed",
                                            "error": self._failure_text(exc)})
                            self.log(f"  ⚠ {name} 触发风控：{exc}")
                            cooldown = self._collector.record_risk_hit(code)
                            minutes = max(1, math.ceil(cooldown / 60))
                            skip_batch[code] = f"风控冷却中（约 {minutes} 分钟），请稍后重试或重新登录"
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
                            skip_batch[code] = "账号额度不足：本批跳过该平台"
                            self.log(f"  ⚠ {name} 额度不足：{exc}")
                            self.log(
                                f"  {name} 本批不再重试；请充值、切换账号，"
                                "或在后台使用 AI 抓取兜底"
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
