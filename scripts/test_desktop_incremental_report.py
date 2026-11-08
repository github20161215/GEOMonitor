"""Regression: each platform result is uploaded immediately.

Previously the engine accumulated all platform results and only called
``report_prompt`` after the whole platform loop.  If one platform hung, the
answers already collected on earlier platforms (Doubao/Qwen) were never saved.
"""

from __future__ import annotations

import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "desktop"))

import engine as engine_mod  # noqa: E402


class FakePW:
    def stop(self) -> None:
        pass


class FakeCtx:
    def __init__(self) -> None:
        self.pages = [object()]

    def close(self) -> None:
        pass


class FakeCollector:
    def __init__(self, remote: "FakeRemote") -> None:
        self.remote = remote
        self.asked: list[str] = []

    def launch_context(self, pw, code, headless=False):
        return FakeCtx()

    def ask(self, page, cfg, text, first=False, phase_cb=None):
        code = cfg["code"]
        if code == "deepseek":
            # 关键断言：DeepSeek 还没开始采集，豆包/千问就必须已经回传成功。
            assert self.remote.reported == ["doubao", "qwen"], self.remote.reported
            raise RuntimeError("simulated platform failure")
        self.asked.append(code)
        return f"answer from {code}", []


class FakeRemote:
    def __init__(self) -> None:
        self.reported: list[str] = []
        self.calls: list[list[str]] = []
        self.successes: set[str] = set()
        self.finished = False

    def start(self, run_id: str) -> dict:
        return {"ok": True}

    def report_prompt(self, run_id: str, prompt_id: str, results: list[dict]) -> dict:
        codes = [r.get("platform") or "" for r in results]
        self.reported.extend(codes)
        self.calls.append(codes)
        for r in results:
            if r.get("status") == "success":
                self.successes.add(r["platform"])
        return {
            "prompt_status": "success" if len(self.successes) >= 3 else "failed",
            "records": sum(1 for r in results if r.get("status") == "success"),
        }

    def finish(self, *args, **kwargs) -> dict:
        self.finished = True
        return {"ok": True}

    def log_lines(self, lines) -> dict:
        return {"ok": True}


def main() -> None:
    original = engine_mod.start_playwright
    engine_mod.start_playwright = lambda: (FakePW(), "fake")
    try:
        with tempfile.TemporaryDirectory() as app_dir:
            eng = engine_mod.Engine(app_dir)
            eng._preflight_logins = lambda platforms: {}
            eng._sync_logs = lambda force=False: None
            eng._status = "running"
            eng._platforms = [
                {"code": "doubao", "name": "豆包", "chat_url": "https://doubao.test/"},
                {"code": "qwen", "name": "千问", "chat_url": "https://qwen.test/"},
                {"code": "deepseek", "name": "DeepSeek", "chat_url": "https://deepseek.test/"},
            ]
            pid = "prompt-1"
            eng._prompts = {pid: "测试提问"}
            eng._needed_platforms = {}
            eng._batch = {"prompt_ids": [pid], "prompt_results": {}}
            remote = FakeRemote()
            eng._collector = FakeCollector(remote)

            eng._collect_worker(
                "run-1", [pid], list(eng._platforms), dict(eng._prompts), remote
            )

            assert remote.reported == ["doubao", "qwen", "deepseek"], remote.reported
            assert remote.calls == [["doubao"], ["qwen"], ["deepseek"]], remote.calls
            assert remote.finished, "worker did not call finish"
            assert eng._batch["prompt_results"][pid] == "failed"
            print("desktop incremental report: OK")
    finally:
        engine_mod.start_playwright = original


if __name__ == "__main__":
    main()
