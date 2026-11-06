"""回归：网络流解析器（DeepSeek SSE 协议子集 + 通用兜底）。

样本按 2026-11-06 从 DeepSeek 前端 bundle 确认的协议构造：
- 首帧快照 {"v": {"response": {...}}}
- 补丁 {"p", "o", "v"}，o = SET / APPEND / BATCH
- 裸 token {"v": "SEARCHING"} 不能进正文
- [DONE] / finish_reason 表示完成
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.stream_parsers import parse_deepseek, parse_generic, parse_stream  # noqa: E402


def sse(events) -> bytes:
    lines = []
    for ev in events:
        if isinstance(ev, str):
            lines.append(f"data: {ev}\n\n")
        else:
            lines.append(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n")
    return "".join(lines).encode("utf-8")


def main() -> None:
    events = [
        {"v": {"response": {"message_id": 1, "fragments": []}}},
        {"p": "response/fragments", "o": "APPEND",
         "v": [{"type": "THINK", "content": "先分析问题。"}]},
        {"p": "response/fragments/0/content", "o": "APPEND", "v": "再补充一句。"},
        {"v": "SEARCHING"},
        {"p": "response/fragments", "o": "APPEND",
         "v": [{"type": "RESPONSE", "content": "数据中心交换机主流厂商包括华为、"}]},
        {"p": "response/fragments/1/content", "o": "APPEND", "v": "新华三、锐捷。"},
        {"p": "response/search_results", "o": "BATCH",
         "v": [{"p": "0/url", "o": "SET", "v": "https://example.com/a"},
               {"p": "1/url", "o": "SET", "v": "https://example.com/b"}]},
        {"p": "response/finish_reason", "o": "SET", "v": "stop"},
        "[DONE]",
    ]
    body = sse(events)
    parsed = parse_deepseek(body)
    assert parsed.text == "数据中心交换机主流厂商包括华为、新华三、锐捷。", repr(parsed.text)
    assert parsed.thinking == "先分析问题。再补充一句。", repr(parsed.thinking)
    assert parsed.complete is True
    assert parsed.finish_reason in ("stop", "FINISHED"), parsed.finish_reason
    assert "https://example.com/a" in parsed.citations
    assert "https://example.com/b" in parsed.citations
    assert not parsed.errors, parsed.errors

    # 空 body / 坏 JSON 不能抛异常
    empty = parse_stream("deepseek", b"")
    assert empty.text == "" and empty.errors
    broken = parse_stream("deepseek", b"data: {not json}\n\n")
    assert broken.text == "" and broken.errors

    # 通用兜底：常见 content/delta 字段
    generic = parse_generic(sse([
        {"content": "第一段"},
        {"delta": {"content": "，第二段"}},
        {"finish_reason": "stop"},
    ]))
    assert generic.text == "第一段，第二段", repr(generic.text)
    assert generic.complete is True

    # 未知解析器名回退 generic，不抛异常
    fallback = parse_stream("nope", sse([{"content": "ok"}]))
    assert fallback.text == "ok"
    print("stream parsers: OK")


if __name__ == "__main__":
    main()
