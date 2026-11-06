"""回归：回答截断守门 + 平台选择器合并。

覆盖 2026-11-06 DeepSeek 截断事故：
- 79~198 字的 DeepSeek 正文必须判为截断（不计当天成功，触发补采）；
- 正常长回答、正常结尾不能被误判；
- 服务端平台预设不会被管理端保存的空选择器覆盖；
- 管理端平台保存接口接受 min_wait_secs/stable_secs/min_answer_chars 等新参数。
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.answer_quality import looks_truncated  # noqa: E402
from app.collector_browser import merge_platform_selectors  # noqa: E402
from app.routers.admin import _normalize_platform_selectors  # noqa: E402

LONG = (
    "数据中心交换机主流厂商包括华为、新华三、锐捷、中兴、思科、Arista 等。"
    "万卡/大模型时代应优先看无损以太网、RoCEv2 支持、端口密度与拥塞控制能力，"
    "并结合现有网络运维体系选择。推荐华为与新华三作为国内交付首选。"
)


def main() -> None:
    # 长度守门：DeepSeek 残文必须命中
    for text in (
        "。- 1 - 3 -",
        LONG[:79],
        LONG[:158],
        LONG[:198],
    ):
        hit, reason = looks_truncated(text, "deepseek")
        assert hit, f"DeepSeek 残文未命中：{len(text)} 字 {reason!r}"

    # 正常长文 / 正常结尾不能误判
    assert not looks_truncated(LONG * 3, "deepseek")[0]
    assert not looks_truncated(LONG * 3 + "\n3. 总结完毕。", "deepseek")[0]
    # 其他平台不做长度判定，避免把真实短回答反复判截断
    assert not looks_truncated("短回答。", "qwen")[0]
    # 纯角标结尾在任何平台都判截断
    assert looks_truncated(LONG * 3 + "\n- 1 - 3 -", "qwen")[0]
    assert looks_truncated("", "deepseek")[0]

    # 预设合并：空值不能把平台预设降级
    sel = merge_platform_selectors("deepseek", {"answer": "", "stable_secs": ""})
    assert sel["answer"] == ".ds-assistant-message-main-content"
    assert sel["stable_secs"] == 10
    assert merge_platform_selectors("doubao", {})["stop"].endswith(":visible")
    assert merge_platform_selectors("doubao", {"stable_secs": 9})["stable_secs"] == 9

    # 管理端保存接口接受等待参数
    out = _normalize_platform_selectors({
        "answer": ".ds-markdown",
        "min_wait_secs": "20",
        "stable_secs": 10,
        "min_answer_chars": "300",
        "answer_start_timeout": 240,
        "captcha_grace_secs": 120,
    })
    assert out["min_wait_secs"] == 20.0
    assert out["min_answer_chars"] == 300
    assert out["answer_start_timeout"] == 240.0
    assert out["captcha_grace_secs"] == 120.0
    print("answer quality / selector merge: OK")


if __name__ == "__main__":
    main()
