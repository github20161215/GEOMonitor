"""Regression: distribution and AI collection rules are documented separately."""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.collect_rules import COLLECT_RULES  # noqa: E402


def main() -> None:
    assert [x["scope"] for x in COLLECT_RULES] == [
        "分配采集", "分配采集", "分配采集",
        "AI采集 / 单条AI抓取", "AI采集 / 单条AI抓取", "AI采集 / 单条AI抓取",
        "MCP分享链接采集", "MCP分享链接采集", "MCP分享链接采集",
        "MCP分享链接采集", "MCP分享链接采集",
        "共同字段",
    ]
    assert [x["title"] for x in COLLECT_RULES] == [
        "问答", "分享链接", "信源",
        "问答", "分享链接", "信源",
        "answer_id 模式", "分享链接模式", "问答与信源", "分享页整页截图", "对话长图",
        "标题与平台",
    ]
    distribution = "".join(
        x["title"] + x["desc"] for x in COLLECT_RULES if x["scope"] == "分配采集"
    )
    ai = "".join(
        x["title"] + x["desc"] for x in COLLECT_RULES
        if x["scope"] == "AI采集 / 单条AI抓取"
    )
    assert "问答" in distribution and "分享链接" in distribution and "信源" in distribution
    assert "问答" in ai and "如果返回" in ai
    shared = "".join(
        x["title"] + x["desc"] for x in COLLECT_RULES
        if x["scope"] == "MCP分享链接采集"
    )
    assert "立即终止" in shared
    assert "prompt_id" in shared
    assert "分享页整页截图" in shared
    assert "对话长图" in shared and "不自动生成" in shared
    print("collection rule scopes: OK")


if __name__ == "__main__":
    main()
