"""回归：滑动/验证码人工接管（NEEDS_VERIFICATION）与风控冷却阶梯。

运行：python scripts/test_desktop_verification.py

覆盖 docs/backlog/claude_滑动风控验收.md 的关键自动测试：
- 可见验证码 → NEEDS_VERIFICATION；验证期间采集线程/浏览器保持存活；
- “我已验证完成”在验证码仍在时不能恢复；
- 验证码消失后从当前阶段继续（回调返回 verified）；
- “暂停该平台” → manual_paused；超时 → timeout；
- 用户停止不算风控命中；
- 冷却阶梯 10 分钟 / 2 小时 / 当天停止，且程序重启后仍有效；
- 通知失败不影响暂停状态；
- 程序重启后保留 waiting_verification_resume 记录。
"""

from __future__ import annotations

import json
import os
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import (  # noqa: E402
    CaptchaError,
    LocalCollector,
    start_playwright,
)
from desktop.engine import Engine  # noqa: E402

CAPTCHA_HTML = """<!doctype html><html><body style="margin:0">
  <div style="height:200px;background:#f8fafc">采集页面</div>
  <iframe src="/captcha/v2" style="width:320px;height:180px;border:0"></iframe>
  <div style="font-size:13px">请按住滑块，拖动到最右边</div>
</body></html>"""

AUTO_CLEAR_HTML = """<!doctype html><html><body style="margin:0">
  <div style="height:200px;background:#f8fafc">采集页面</div>
  <div id="capbox">
    <iframe src="/captcha/v2" style="width:320px;height:180px;border:0"></iframe>
    <div>请拖动下方滑块完成验证</div>
  </div>
  <script>setTimeout(() => { const el = document.querySelector('#capbox'); if (el) el.remove(); }, 10000);</script>
</body></html>"""


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/captcha":
            body, ctype = CAPTCHA_HTML, "text/html; charset=utf-8"
        elif path == "/captcha-auto":
            body, ctype = AUTO_CLEAR_HTML, "text/html; charset=utf-8"
        elif path == "/captcha/v2":
            body, ctype = "<html><body>请拖动下方滑块</body></html>", "text/html; charset=utf-8"
        else:
            self.send_response(404)
            self.end_headers()
            return
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def _run_in_page_thread(engine: Engine, url: str, timeout: float,
                        holder: dict, ready: threading.Event) -> None:
    """页面必须在自己的工作线程里创建和使用（Playwright sync API 线程绑定）。"""
    pw, _flavor = start_playwright(prefer_patchright=False)
    browser = None
    try:
        browser = pw.chromium.launch(headless=True, args=["--no-sandbox"])
        page = browser.new_page(viewport={"width": 800, "height": 600})
        page.goto(url, wait_until="domcontentloaded")
        ready.set()
        holder["result"] = engine._captcha_wait(
            platform_code="qwen", prompt_id="prompt-1",
            query="VMware国产化替代推荐的厂商有哪些？",
            phase="waiting_answer", reason="「请按住滑块，拖动到最右边」",
            page=page, sel={}, timeout=timeout,
        )
    except Exception as exc:  # noqa: BLE001
        holder["error"] = f"{type(exc).__name__}: {exc}"
    finally:
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass


def _wait_for(cond, timeout: float = 8.0, interval: float = 0.1) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(interval)
    return False


def _new_engine(app_dir: str) -> Engine:
    engine = Engine(app_dir)
    engine._platforms = [
        {"code": "qwen", "name": "千问", "chat_url": "https://chat.qwen.ai/"},
    ]
    # 测试环境不弹系统通知/不联网，但记录自动通知次数（必须只通知一次）。
    engine._notify_calls = []
    engine._notify_verification = lambda *a, **k: engine._notify_calls.append(a)
    engine._sync_verification_remote = lambda *a, **k: None
    return engine


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"

    tmp = tempfile.mkdtemp(prefix="answerbit-verify-")
    engine = _new_engine(os.path.join(tmp, "app1"))
    try:
        # ---- 1) 可见验证码 → NEEDS_VERIFICATION；验证完成前不能恢复 ----
        class _FakeRemote:
            def __init__(self):
                self.shots = []

            def verification_shot(self, data, **kwargs):
                self.shots.append((data, kwargs))
                return {"ok": True, "filename": "server.png"}

        fake_remote = _FakeRemote()
        engine._remote = fake_remote
        holder: dict = {}
        ready = threading.Event()
        worker = threading.Thread(
            target=_run_in_page_thread,
            args=(engine, base + "/captcha-auto", 30, holder, ready),
            daemon=True,
        )
        worker.start()
        assert _wait_for(ready.is_set), "页面未就绪"
        assert _wait_for(lambda: bool(engine._verification)), "未进入 NEEDS_VERIFICATION"
        state = engine.state()
        assert state["status"] == "needs_verification", state["status"]
        assert state["verification"]["verification_platform"] == "qwen"
        assert state["verification"]["verification_prompt_id"] == "prompt-1"
        assert state["verification"]["verification_phase"] == "waiting_answer"
        assert state["verification_remaining_secs"] > 0
        assert engine.verification_screenshot_path(), "验证码截图未保存"
        assert len(engine._notify_calls) == 1, engine._notify_calls

        # “我已验证完成”：验证码仍在时必须保持 NEEDS_VERIFICATION
        engine.verification_check()
        assert _wait_for(
            lambda: bool((engine._verification or {}).get("verification_check_failed")),
            timeout=5.0,
        ), "验证码仍在时不应判定通过"
        assert worker.is_alive(), "验证期间采集线程不能退出"
        assert engine.state()["status"] == "needs_verification"
        assert (engine._verification or {}).get("verification_check_message"), engine._verification

        # 页面 4.2 秒后自动移除验证码 → 回调自动检测并恢复
        assert _wait_for(lambda: "result" in holder or "error" in holder, timeout=15.0), holder
        assert holder.get("result") == "verified", holder
        assert not engine._verification, engine._verification
        assert engine.state()["status"] != "needs_verification"
        assert not os.path.exists(engine._verification_state_path)
        # 桌面端已把截图上传服务端（fake remote 记录 PNG + 平台/问题）
        assert _wait_for(lambda: bool(fake_remote.shots), timeout=5), fake_remote.shots
        shot_data, shot_kwargs = fake_remote.shots[0]
        assert shot_data.startswith(b"\x89PNG\r\n\x1a\n"), shot_data[:8]
        assert shot_kwargs.get("platform") == "qwen", shot_kwargs
        assert shot_kwargs.get("prompt_id") == "prompt-1", shot_kwargs
        assert shot_kwargs.get("attempt") == 1, shot_kwargs
        assert shot_kwargs.get("started_at"), shot_kwargs
        engine._remote = None

        # ---- 2) 暂停该平台 → paused，回调退出 ----
        holder = {}
        ready = threading.Event()
        worker = threading.Thread(
            target=_run_in_page_thread,
            args=(engine, base + "/captcha", 30, holder, ready),
            daemon=True,
        )
        worker.start()
        assert _wait_for(ready.is_set)
        assert _wait_for(lambda: bool(engine._verification))
        engine.verification_pause()
        assert _wait_for(lambda: "result" in holder or "error" in holder, timeout=8.0), holder
        assert holder.get("result") == "paused", holder
        assert not engine._verification
        assert not os.path.exists(engine._verification_state_path)

        # ---- 3) 超时 → timeout ----
        holder = {}
        ready = threading.Event()
        worker = threading.Thread(
            target=_run_in_page_thread,
            args=(engine, base + "/captcha", 2, holder, ready),
            daemon=True,
        )
        worker.start()
        assert _wait_for(ready.is_set)
        assert _wait_for(lambda: "result" in holder or "error" in holder, timeout=10.0), holder
        assert holder.get("result") == "timeout", holder

        # ---- 4) 用户停止采集不算风控命中 ----
        engine._stop_event.clear()
        holder = {}
        ready = threading.Event()
        worker = threading.Thread(
            target=_run_in_page_thread,
            args=(engine, base + "/captcha", 30, holder, ready),
            daemon=True,
        )
        worker.start()
        assert _wait_for(ready.is_set)
        assert _wait_for(lambda: bool(engine._verification))
        engine._stop_event.set()
        assert _wait_for(lambda: "result" in holder or "error" in holder, timeout=8.0), holder
        assert holder.get("result") == "stopped", holder
        engine._stop_event.clear()

        # ---- 5) 通知失败不影响暂停 ----
        def _boom(*_a, **_k):
            raise RuntimeError("notification unavailable")
        engine._notify_verification = _boom
        holder = {}
        ready = threading.Event()
        worker = threading.Thread(
            target=_run_in_page_thread,
            args=(engine, base + "/captcha", 30, holder, ready),
            daemon=True,
        )
        worker.start()
        assert _wait_for(ready.is_set)
        assert _wait_for(lambda: bool(engine._verification), timeout=8.0), "通知失败不应影响暂停"
        engine.verification_pause()
        assert _wait_for(lambda: "result" in holder or "error" in holder, timeout=8.0), holder
        assert holder.get("result") == "paused", holder

        # ---- 6) Collector 回调：phase 透传 + paused/timeout 异常标记 ----
        collector = LocalCollector(os.path.join(tmp, "profiles"), lambda _m: None)
        collector._captcha_hit = lambda _page: "「请拖动下方滑块」"
        calls: list[dict] = []
        collector.captcha_wait = lambda **kw: (calls.append(kw) or "verified")
        collector._current_platform = "qwen"
        collector._current_prompt_id = "p1"
        collector._current_query = "q"
        collector._check_captcha(object(), "分享时", {}, phase="sharing")
        assert calls and calls[0]["phase"] == "sharing", calls
        assert calls[0]["prompt_id"] == "p1", calls

        collector.captcha_wait = lambda **kw: "paused"
        try:
            collector._check_captcha(object(), "测试", {})
        except CaptchaError as exc:
            assert getattr(exc, "verification_outcome", "") == "paused", exc
        else:
            raise AssertionError("paused 必须抛 CaptchaError")

        collector.captcha_wait = lambda **kw: "timeout"
        try:
            collector._check_captcha(object(), "测试", {})
        except CaptchaError as exc:
            assert getattr(exc, "verification_outcome", "") == "timeout", exc
        else:
            raise AssertionError("timeout 必须抛 CaptchaError")

        # ---- 7) 冷却阶梯 10 分钟 / 2 小时 / 当天停止，重启后仍有效 ----
        profiles = os.path.join(tmp, "risk-profiles")
        collector = LocalCollector(profiles, lambda _m: None)
        collector.clear_risk_state("qwen")
        assert collector.record_risk_hit("qwen") == 10 * 60
        assert collector.record_risk_hit("qwen") == 2 * 60 * 60
        third = collector.record_risk_hit("qwen")
        assert third >= 60, third
        assert collector.risk_cooldown_remaining("qwen") > 0
        # 模拟程序重启：新的采集器读取同一 profile 目录，冷却仍然有效。
        restarted = LocalCollector(profiles, lambda _m: None)
        assert restarted.risk_cooldown_remaining("qwen") > 0

        # ---- 8) 程序重启后保留 waiting_verification_resume ----
        app2 = os.path.join(tmp, "app2")
        os.makedirs(app2, exist_ok=True)
        with open(os.path.join(app2, "verification_state.json"), "w",
                  encoding="utf-8") as f:
            json.dump({
                "status": "needs_verification",
                "verification_platform": "qwen",
                "verification_platform_name": "千问",
                "verification_prompt_id": "prompt-1",
                "verification_query": "VMware国产化替代推荐的厂商有哪些？",
                "verification_phase": "waiting_answer",
                "verification_started_at": "2026-11-11T09:37:59+08:00",
            }, f, ensure_ascii=False)
        engine2 = _new_engine(app2)
        assert engine2.state()["status"] == "needs_verification"
        assert engine2.state()["verification"]["status"] == "waiting_verification_resume"
        assert engine2.verification_check()["ok"] is False
        engine2.verification_pause()
        assert engine2.state()["verification"] is None
        assert engine2._collector.risk_cooldown_remaining("qwen") > 0
        assert not os.path.exists(engine2._verification_state_path)

        # ---- 9) 右下角弹窗：显式失败检测 + Toast fallback ----
        if os.name == "nt":
            assert Engine._run_hidden_powershell("exit 0", timeout=10) is True
            assert Engine._run_hidden_powershell("exit 7", timeout=10) is False

            bare = Engine.__new__(Engine)
            scripts: list[str] = []
            logs: list[str] = []
            bare.log = logs.append

            def fake_balloon_fail_toast_ok(script, timeout=15):
                scripts.append(script)
                return len(scripts) == 2  # 气泡失败，Toast 成功

            bare._run_hidden_powershell = fake_balloon_fail_toast_ok
            bare._windows_notify_worker("千问")
            # Toast -> 托盘气泡 -> 右下角置顶提醒（无论系统通知是否成功都显示）
            assert len(scripts) == 3, scripts
            assert "ToastNotification" in scripts[0] and "exit 1" in scripts[0], scripts[0]
            assert "Windows.Data.Xml.Dom.XmlDocument" in scripts[0], scripts[0]
            assert "ShowBalloonTip" in scripts[1] and "exit 1" in scripts[1], scripts[1]
            assert "FormBorderStyle='None'" in scripts[2], scripts[2]
            assert "PrimaryScreen" in scripts[2], scripts[2]
            assert not logs, logs

            bare2 = Engine.__new__(Engine)
            scripts2: list[str] = []
            logs2: list[str] = []
            bare2.log = logs2.append
            bare2._run_hidden_powershell = lambda script, timeout=15: (
                scripts2.append(script) or False)
            bare2._windows_notify_worker("千问")
            assert len(scripts2) == 3, scripts2
            assert logs2 and "系统通知不可用" in logs2[-1], logs2
    finally:
        try:
            engine._stop_event.set()
        except Exception:  # noqa: BLE001
            pass
        server.shutdown()
    print("desktop verification: OK")


if __name__ == "__main__":
    main()
