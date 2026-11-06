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

from desktop.stream_capture import _repair_encoding  # noqa: E402
from desktop.stream_parsers import (  # noqa: E402
    parse_deepseek,
    parse_doubao,
    parse_generic,
    parse_kimi,
    parse_qwen,
    parse_stream,
    parse_yuanbao,
)


def sse(events) -> bytes:
    lines = []
    for ev in events:
        if isinstance(ev, str):
            lines.append(f"data: {ev}\n\n")
        else:
            lines.append(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n")
    return "".join(lines).encode("utf-8")


def sse_named(events) -> bytes:
    """events: [(event_name, obj_or_str), ...]"""
    lines = []
    for name, ev in events:
        lines.append(f"event: {name}\n")
        if isinstance(ev, str):
            lines.append(f"data: {ev}\n\n")
        else:
            lines.append(f"data: {json.dumps(ev, ensure_ascii=False)}\n\n")
    return "".join(lines).encode("utf-8")


def connect_frames(events, trailer: bool = True) -> bytes:
    """模拟 Kimi 的 Connect 流：1 字节 flags + 4 字节大端长度 + JSON。"""
    out = bytearray()
    for ev in events:
        payload = json.dumps(ev, ensure_ascii=False).encode("utf-8")
        out += b"\x00" + len(payload).to_bytes(4, "big") + payload
    if trailer:
        out += b"\x02" + (0).to_bytes(4, "big")
    return bytes(out)


def mojibake(text: str) -> bytes:
    """模拟 Chromium 无 charset 时按 windows-1252 解码 UTF-8 字节。"""
    out = []
    for byte in text.encode("utf-8"):
        try:
            out.append(bytes([byte]).decode("cp1252"))
        except UnicodeDecodeError:
            out.append(chr(byte))
    return "".join(out).encode("utf-8")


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

    # ---- 豆包：CHUNK_DELTA + STREAM_CHUNK text_block 互补，brief 裁掉思考前缀 ----
    doubao = parse_doubao(sse_named([
        ("SSE_ACK", {"query_list": []}),
        ("STREAM_CHUNK", {"patch_op": [{
            "patch_object": 1, "patch_type": 1,
            "patch_value": {"content_block": [{
                "block_type": 10000,
                "content": {"text_block": {"text": "我先检索资料"}},
            }]},
        }]}),
        ("CHUNK_DELTA", {"text": "，为你梳理"}),
        ("STREAM_CHUNK", {"patch_op": [{
            "patch_object": 1, "patch_type": 1,
            "patch_value": {"content_block": [{
                "block_type": 10000,
                "content": {"text_block": {"text": "最终答案第一段"}},
            }]},
        }]}),
        ("STREAM_CHUNK", {"patch_op": [{
            "patch_object": 1, "patch_type": 1,
            "patch_value": {"content_block": [{
                "block_type": 10025,
                "content": {"search_query_result_block": {"results": [
                    {"text_card": {"title": "来源A",
                                   "url": "https://example.com/a"}},
                ]}},
            }]},
        }]}),
        ("SSE_REPLY_END", {"end_type": 1,
                           "msg_finish_attr": {"brief": "最终答案第一段"}}),
        ("SSE_REPLY_END", {"end_type": 3}),
    ]))
    assert doubao.text == "最终答案第一段", repr(doubao.text)
    assert doubao.thinking == "我先检索资料，为你梳理", repr(doubao.thinking)
    assert doubao.citations == ["https://example.com/a"], doubao.citations
    assert doubao.complete is True

    # ---- 千问：每帧累计正文，取最长快照；引用在 meta_data ----
    qwen = parse_qwen(sse([
        {"data": {"messages": [{
            "mime_type": "multi_load/iframe", "content": "第一段",
            "status": "processing", "meta_data": {},
        }]}},
        {"data": {"messages": [{
            "mime_type": "multi_load/iframe",
            "content": "第一段，第二段[[source_group_web_1]]",
            "status": "complete",
            "meta_data": {"multi_load": [{
                "type": "source_group_web",
                "content": {"list": [{"content": {"list": [{
                    "url": "https://example.com/q", "title": "来源Q",
                }]}}]},
            }]},
        }]}},
    ]))
    assert qwen.text == "第一段，第二段", repr(qwen.text)
    assert qwen.complete is True
    assert "https://example.com/q" in qwen.citations, qwen.citations

    # ---- 元宝：deepSearchAgent 按 cmpid 分组增量；短组是思考，长组是正文 ----
    yuanbao = parse_yuanbao(sse([
        {"type": "deepSearchAgent", "contents": [
            {"cmpid": "2", "type": "text", "text": "我先检索资料"},
        ]},
        {"type": "deepSearchAgent", "contents": [
            {"cmpid": "4", "type": "text", "text": "## 结论\n\n"},
        ]},
        {"type": "deepSearchAgent", "contents": [
            {"cmpid": "4", "type": "text", "text": "正文第一段[citation:1]"},
        ]},
        {"type": "searchGuid", "docs": [
            {"url": "https://example.com/y", "title": "来源Y"},
        ]},
        {"type": "meta", "stopReason": "stop"},
    ]))
    assert yuanbao.text == "## 结论\n\n正文第一段", repr(yuanbao.text)
    assert yuanbao.thinking == "我先检索资料", repr(yuanbao.thinking)
    assert yuanbao.citations == ["https://example.com/y"], yuanbao.citations
    assert yuanbao.complete is True

    # ---- Kimi：Connect 流帧，正文/思考按 block text/think 增量 ----
    kimi_body = connect_frames([
        {"heartbeat": {}},
        {"op": "set", "mask": "message", "message": {
            "role": "assistant", "status": "MESSAGE_STATUS_GENERATING", "id": "m"}},
        {"op": "set", "mask": "block.text",
         "block": {"id": "4", "text": {"content": ""}}},
        {"op": "append", "mask": "block.text.content",
         "block": {"id": "4", "text": {"content": "第一段"}}},
        {"op": "append", "mask": "block.text.content",
         "block": {"id": "4", "text": {"content": "，第二段"}}},
        {"op": "append", "mask": "block.think.content",
         "block": {"id": "3", "think": {"content": "思考内容"}}},
        {"op": "set", "mask": "message.status",
         "message": {"status": "MESSAGE_STATUS_COMPLETED"}},
    ])
    kimi = parse_kimi(kimi_body)
    assert kimi.text == "第一段，第二段", repr(kimi.text)
    assert kimi.thinking == "思考内容", repr(kimi.thinking)
    assert kimi.complete is True
    # Connect 二进制帧不能被当作文本做编码回环
    assert _repair_encoding(kimi_body, "application/connect+json") == kimi_body

    # ---- 编码修复：含 • 和未定义 C1 字节的双重编码 ----
    original = "第一段 • 结论\u0081"
    assert _repair_encoding(mojibake(original), "text/event-stream") == original.encode("utf-8")
    assert _repair_encoding(original.encode("utf-8"), "text/event-stream; charset=utf-8") == original.encode("utf-8")

    # ---- 通用解析：OpenAI 增量 / DashScope 累计快照 ----
    openai = parse_generic(sse([
        {"choices": [{"delta": {"content": "第一段"}}]},
        {"choices": [{"delta": {"content": "，第二段"}, "finish_reason": "stop"}]},
    ]))
    assert openai.text == "第一段，第二段", repr(openai.text)
    assert openai.complete is True
    cumulative = parse_generic(sse([
        {"choices": [{"message": {"content": "第一段"}}]},
        {"choices": [{"message": {"content": "第一段，第二段"}}]},
    ]))
    assert cumulative.text == "第一段，第二段", repr(cumulative.text)
    print("stream parsers: OK")


if __name__ == "__main__":
    main()
