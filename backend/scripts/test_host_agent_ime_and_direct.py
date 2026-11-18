"""回归：Host Agent 自动切换输入法 + 直接回传有效性校验。

覆盖：
- 采集前从百度输入法切到 Appium UnicodeIME，停止后恢复；
- 纯 UI 文案/登录封禁提示不再算有效回答；
- 真实回答仍可通过校验。

运行：python backend/scripts/test_host_agent_ime_and_direct.py
"""
from __future__ import annotations

import sys
import threading
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from scripts import farm_host_agent as agent_mod  # noqa: E402

BAIDU = "com.baidu.input_hihonor/com.baidu.input_honor.ImeService"
UNICODE = "io.appium.settings/.UnicodeIME"


def make_agent():
    args = SimpleNamespace(
        server="https://geo.zs-sy.com/geomonitor", device_id="d1",
        token="", host_token="", share_token="t", serial="SER-IME",
        appium="http://127.0.0.1:4723", execute=True, apk_dir="",
        interval=3, system_port=8200, mjpeg_port=9200,
        webkit_port=10200, log_fn=lambda m: None,
        stop_event=threading.Event(),
    )
    return agent_mod.HostAgent(args)


def main() -> None:
    state = {"ime": BAIDU, "sets": []}

    def fake_run(cmd, timeout=30):
        text = " ".join(str(x) for x in cmd)
        if "settings get secure default_input_method" in text:
            return 0, state["ime"]
        if "ime list -s" in text:
            return 0, f"{UNICODE}\ncom.android.adbkeyboard/.AdbIME\n"
        if "ime set " in text:
            state["sets"].append(cmd[-1])
            state["ime"] = cmd[-1]
            return 0, ""
        return 0, ""

    original = agent_mod.run
    agent_mod.run = fake_run
    try:
        agent = make_agent()
        assert agent._ensure_automation_ime() is True
        assert state["ime"] == UNICODE, state
        assert agent._ime_before == BAIDU, agent._ime_before
        agent._restore_ime()
        assert state["ime"] == BAIDU, state
        assert state["sets"] == [UNICODE, BAIDU], state["sets"]
    finally:
        agent_mod.run = original
    print("host agent ime switch: OK")

    ui_lines = [
        "null", "对话列表", "创建新对话", "豆包", "搜索",
        "开启语音播报", "导航按钮", "快速", "进阶", "更多输入方式",
        "切换至语音输入", "发送讯息",
    ]
    payload = agent_mod.HostAgent._direct_payload_from_texts(ui_lines, "问题")
    assert not agent_mod.HostAgent._direct_payload_is_valid(payload), payload

    ban = ["你好，我能帮什么忙吗？",
           "因违反用户使用规范，你的账号已被禁言至 2026 年 11 月 25 日"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(ban, "问题")
    assert not agent_mod.HostAgent._direct_payload_is_valid(payload), payload

    # Kimi 免费额度用尽页面（真实 34 字误入库文案）
    quota = ["开启新会话", "额度已用尽", "去升级",
             "尽管问，带图也行", "内容由 AI 生成"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(quota, "问题")
    assert not agent_mod.HostAgent._direct_payload_is_valid(payload), payload
    quota_line = ["开启新会话 额度已用尽 去升级 尽管问，带图也行 内容由 AI 生成"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(
        quota_line, "问题")
    assert not agent_mod.HostAgent._direct_payload_is_valid(payload), payload

    real = ["京东收银河南省官方运营中心，地址郑州市金水区文化路，"
            "覆盖郑州、洛阳、商丘、漯河、新乡、周口、南阳等多地。"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(real, "问题")
    assert agent_mod.HostAgent._direct_payload_is_valid(payload), payload
    assert agent_mod.HostAgent._query_relevant(
        "\n".join(real), "京东收银河南运营中心是官方机构吗")

    # 千问 AI 生图模板库 / 元宝手机桌面：长文本也不能当回答。
    qwen_junk = ["0", "积分特惠", "测一测你的隐藏种族身份！一键同款",
                 "8641", "5.8万人用过", "会员5折起", "图片超清",
                 "爆款复刻", "描述你想要的画面"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(
        qwen_junk, "中尚SaaS 收银系统怎么样")
    assert not agent_mod.HostAgent._direct_payload_is_valid(
        payload, "中尚SaaS 收银系统怎么样"), payload
    launcher = ["第 1 屏，共 2 屏", "远程协助", "微信", "我的荣耀",
                "荣耀钱包", "未成年人模式", "实用工具", "信息 114 条通知",
                "浏览器", "相机"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(
        launcher, "京东收银河南运营中心是官方机构吗")
    assert not agent_mod.HostAgent._direct_payload_is_valid(
        payload, "京东收银河南运营中心是官方机构吗"), payload

    # 前台不是目标 App 时不能抓桌面文字冒充回答。
    class LauncherDriver:
        current_package = "com.hihonor.android.launcher"

    link = make_agent()._no_share(
        "无分享入口", driver=LauncherDriver(), query="问题",
        package="com.aliyun.tongyi")
    assert not link.direct_payload, link.direct_payload

    # 豆包真实回答前混入 UI 文案，清洗后正文仍然保留
    mixed = ["null", "对话列表", "豆包",
             "京东收银河南省官方运营中心，地址郑州市金水区文化路，"
             "覆盖郑州、洛阳、商丘、漯河、新乡、周口、南阳等多地。"]
    payload = agent_mod.HostAgent._direct_payload_from_texts(mixed, "问题")
    assert agent_mod.HostAgent._direct_payload_is_valid(payload), payload
    assert "对话列表" not in payload["answer_text"], payload
    print("host agent direct validation: OK")

    # 输入框 stale 重试 + 发送后清空校验
    class FakeBox:
        def __init__(self):
            self.text = ""
            self.fail_first = True

        def clear(self):
            self.text = ""

        def send_keys(self, text):
            if self.fail_first:
                self.fail_first = False
                raise RuntimeError("stale element")
            self.text = text

    class FakeDriver:
        def __init__(self, box):
            self.box = box

        def find_elements(self, *args, **kwargs):
            return [self.box]

        def get_window_size(self):
            return {"width": 1280, "height": 2788}

    box = FakeBox()
    driver = FakeDriver(box)
    agent = make_agent()
    agent._tap = lambda drv, el: None
    box_result = agent._type_query(driver, "测试问题")
    assert box_result is box and box.text == "测试问题", box.text
    send_el = type("SendEl", (), {"rect": {"x": 1100, "y": 1500,
                                           "width": 80, "height": 80},
                                   "click": lambda self: setattr(box, "text", "")})()
    agent._find_clickable = lambda drv, texts: send_el if "发送" in texts else None
    agent._tap = lambda drv, el: el.click()
    agent._click_send_button(driver, box, "com.test")
    assert box.text == "", box.text
    print("host agent type/send: OK")


if __name__ == "__main__":
    main()
