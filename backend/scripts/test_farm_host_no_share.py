"""回归：Host Agent 找不到分享入口时停止滚动并标记 skipped_no_share。

覆盖两个问题：
1. 回答结束后最多滚动 3 次，不能无限上下滚把屏幕抖到超时；
2. 没有分享入口的任务上报 `skipped_no_share`，汇总里算跳过而不是失败。
"""
from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import farm_host_agent as fha  # noqa: E402


class FakeTime:
    def __init__(self) -> None:
        self.t = 1000.0

    def time(self) -> float:
        self.t += 0.1
        return self.t

    def sleep(self, secs: float) -> None:
        self.t += secs


class FakeElement:
    rect = {"x": 100, "y": 2400, "width": 1000, "height": 80}
    text = ""

    def clear(self) -> None:
        self.text = ""

    def send_keys(self, text: str) -> None:
        self.text = text

    def is_displayed(self) -> bool:
        return True


class FakeDriver:
    def __init__(self) -> None:
        self.swipes = 0
        self.edit = FakeElement()

    def update_settings(self, *args, **kwargs) -> None:
        pass

    def swipe(self, *args, **kwargs) -> None:
        self.swipes += 1

    def execute_script(self, *args, **kwargs) -> None:
        pass

    def find_elements(self, by, selector):
        if selector == "android.widget.EditText":
            return [self.edit]
        return []

    def get_window_size(self):
        return {"width": 1280, "height": 2788}

    def tap(self, coords):
        pass

    def activate_app(self, package):
        pass


class StopAfterWait:
    def __init__(self) -> None:
        self.waited = 0

    def is_set(self) -> bool:
        return self.waited > 0

    def wait(self, timeout: float) -> None:
        self.waited += 1


def make_agent():
    args = SimpleNamespace(
        server="https://example.test", device_id="dev1", token="",
        host_token="", share_token="share", serial="SER123",
        appium="http://127.0.0.1:4723", execute=True, apk_dir="",
        interval=3, log_fn=lambda m: None, stop_event=None,
    )
    return fha.HostAgent(args)


def test_scroll_budget() -> None:
    agent = make_agent()
    scrolls: list[int] = []
    posts: list[tuple[str, dict]] = []
    agent.adb = lambda *a, **k: (0, "")
    agent.api = lambda method, path, body=None, timeout=20: (
        posts.append((path, body or {})) or {})
    agent._driver = lambda package: FakeDriver()
    agent._dismiss_blockers = lambda driver, package: None
    agent._find_clickable = lambda driver, texts: None
    agent._wait_question_sent = lambda driver, query: True
    agent._find_share = lambda driver, package: None
    agent._scroll_to_answer_bottom = lambda driver, package: scrolls.append(1)
    agent.screen_size = lambda: (1280, 2788)
    agent._quit = lambda driver, timeout=8: None

    real_time = fha.time
    fake = FakeTime()
    fha.time = SimpleNamespace(time=fake.time, sleep=fake.sleep)
    try:
        cmd = {
            "job_id": "job-noshare", "platform_code": "qwen",
            "app_package": "com.aliyun.tongyi", "query_str": "测试无分享入口",
            "timeout": 300,
        }
        try:
            agent.execute_command(cmd)
        except fha.NoShareLink as exc:
            assert "找不到分享入口" in str(exc), exc
        else:
            raise AssertionError("没有分享入口时应抛 NoShareLink")
    finally:
        fha.time = real_time

    assert len(scrolls) == 3, f"最多只允许滚动 3 次，实际 {len(scrolls)}"
    # NoShareLink 由主循环统一上报，execute_command 内不应先写 host_appium_error。
    assert not [p for p in posts if p[1].get("error_code")], posts


def test_run_forever_marks_skipped() -> None:
    agent = make_agent()
    posts: list[dict] = []

    class FakeApi:
        def __init__(self) -> None:
            self.served = False

        def __call__(self, method, path, body=None, timeout=20):
            if method == "GET" and path.endswith("/host-commands"):
                if self.served:
                    return {"commands": []}
                self.served = True
                return {"commands": [{
                    "job_id": "job-noshare", "platform_code": "qwen",
                    "query_str": "测试无分享入口",
                }]}
            if method == "POST" and "/state" in path:
                posts.append(body or {})
            return {}

    agent.api = FakeApi()
    agent.check_environment = lambda: {}
    agent.execute_command = lambda cmd: (_ for _ in ()).throw(
        fha.NoShareLink("qwen 回答已完成但找不到分享入口"))
    agent.stop_event = StopAfterWait()
    agent.run_forever()

    skipped = [p for p in posts if p.get("error_code") == "skipped_no_share"]
    assert len(skipped) == 1, posts
    assert skipped[0]["state"] == "failed", skipped


def test_run_forever_sends_direct_result() -> None:
    agent = make_agent()
    posts: list[tuple[str, dict]] = []

    class FakeApi:
        def __init__(self) -> None:
            self.served = False

        def __call__(self, method, path, body=None, timeout=20):
            if method == "GET" and path.endswith("/host-commands"):
                if self.served:
                    return {"commands": []}
                self.served = True
                return {"commands": [{
                    "job_id": "job-direct", "platform_code": "qwen",
                    "query_str": "测试直传",
                }]}
            if method == "POST":
                posts.append((path, body or {}))
                if path.endswith("/direct-result"):
                    return {
                        "answer_id": "answer-direct",
                        "text_length": 8,
                        "citation_count": 1,
                        "has_screenshot": True,
                    }
            return {}

    payload = {
        "answer_text": "这是直接回传的回答正文",
        "citations": ["https://example.com/source"],
        "screenshot_b64": "iVBORw0KGgo=",
        "complete": True,
        "source": "android_screen",
    }
    agent.api = FakeApi()
    agent.check_environment = lambda: {}
    agent.execute_command = lambda cmd: (_ for _ in ()).throw(
        fha.NoShareLink("没有分享入口", payload))
    agent.stop_event = StopAfterWait()
    agent.run_forever()

    direct = [x for x in posts if x[0].endswith("/direct-result")]
    assert len(direct) == 1, posts
    assert direct[0][1]["answer_text"] == "这是直接回传的回答正文", direct
    assert direct[0][1]["citations"] == ["https://example.com/source"], direct
    assert not [x for x in posts if x[1].get("error_code") == "skipped_no_share"]


def test_direct_result_retries_without_bad_screenshot() -> None:
    agent = make_agent()
    bodies: list[dict] = []

    class FakeApi:
        def __call__(self, method, path, body=None, timeout=20):
            bodies.append(dict(body or {}))
            if len(bodies) == 1:
                raise RuntimeError(
                    'HTTP 400: {"detail":"screenshot_too_large"}')
            return {"answer_id": "answer-retry", "has_screenshot": False}

    agent.api = FakeApi()
    result = agent.send_direct_result("job-retry", {
        "answer_text": "正文仍然要保留",
        "citations": ["https://example.com/a"],
        "screenshot_b64": "iVBORw0KGgo=",
    })
    assert result["answer_id"] == "answer-retry", result
    assert len(bodies) == 2, bodies
    assert bodies[0]["screenshot_b64"], bodies
    assert bodies[1]["screenshot_b64"] == "", bodies
    assert bodies[1]["answer_text"] == "正文仍然要保留", bodies


def test_extract_visible_content() -> None:
    payload = fha.HostAgent._direct_payload_from_texts([
        "测试问题",
        "这是回答正文第一段。",
        "参考来源 https://example.com/a",
        "分享",
        "复制链接",
        "这是回答正文第一段。",
    ], "测试问题")
    assert payload["answer_text"].splitlines() == [
        "这是回答正文第一段。",
        "参考来源 https://example.com/a",
    ], payload
    assert payload["citations"] == ["https://example.com/a"], payload


def test_read_clipboard_extracts_url() -> None:
    agent = make_agent()
    import base64

    text = "点击查看 Kimi 的对话 https://www.kimi.com/share/1a2b3c"
    payload = base64.b64encode(text.encode("utf-8")).decode("ascii")
    agent.adb = lambda *a, **k: (
        0, f'Broadcast completed: result=-1, data="{payload}"')
    assert agent.read_clipboard() == "https://www.kimi.com/share/1a2b3c"

    # 非 base64 的原始剪贴板同样能提取 URL。
    agent.adb = lambda *a, **k: (
        0, 'Broadcast completed: result=-1, data="https://www.kimi.com/share/xyz"')
    assert agent.read_clipboard() == "https://www.kimi.com/share/xyz"


def test_swipe_to_reveal_copy_link() -> None:
    agent = make_agent()
    agent.share_token = ""
    sent: list[str] = []
    agent.adb = lambda *a, **k: (0, "")
    agent.api = lambda *a, **k: {}
    driver = FakeDriver()
    agent._driver = lambda package: driver
    agent._dismiss_blockers = lambda driver, package: None
    agent._wait_question_sent = lambda driver, query: True
    agent._find_share = lambda driver, package: FakeElement()
    agent._quit = lambda driver, timeout=8: None
    agent.grab_share_link = lambda platform: "https://www.kimi.com/share/abc"
    agent.send_to_helper = lambda job_id, platform, url: sent.append(url)

    sheet_el = FakeElement()
    copy_el = FakeElement()

    def find_clickable(driver, texts):
        if "复制链接" in texts:
            # 横向选项行未左滑时「复制链接」不可见，滑动后才出现。
            return copy_el if driver.swipes >= 1 else None
        if "分享至" in texts:
            return sheet_el
        return None

    agent._find_clickable = find_clickable

    real_time = fha.time
    fake = FakeTime()
    fha.time = SimpleNamespace(time=fake.time, sleep=fake.sleep)
    try:
        cmd = {
            "job_id": "job-kimi", "platform_code": "kimi",
            "app_package": "com.moonshot.kimichat", "query_str": "测试分享",
            "timeout": 300,
        }
        agent.execute_command(cmd)
    finally:
        fha.time = real_time

    assert driver.swipes >= 1, "未左滑分享面板选项行"
    assert sent == ["https://www.kimi.com/share/abc"], sent


def main() -> None:
    test_scroll_budget()
    test_run_forever_marks_skipped()
    test_run_forever_sends_direct_result()
    test_direct_result_retries_without_bad_screenshot()
    test_extract_visible_content()
    test_read_clipboard_extracts_url()
    test_swipe_to_reveal_copy_link()
    print("farm host no-share skip: OK")


if __name__ == "__main__":
    main()
