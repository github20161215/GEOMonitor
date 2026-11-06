"""平台流式响应解析器。

原则
----
- 纯函数：输入原始 body（bytes/str），输出 `StreamParse`，方便用录制样本做单测。
- 永不抛异常：解析失败返回空正文 + `errors`，由采集器回退 DOM。
- DeepSeek 的 web 协议不是 RFC 6902 JSON Patch，只实现观察到的子集：
  `{p, o, v}`（o = SET / APPEND / BATCH）、首帧快照 `{v: {response: ...}}`、
  以及不带 p/o 的裸 token（状态词，丢弃）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field


@dataclass
class StreamParse:
    text: str = ""
    thinking: str = ""
    citations: list[str] = field(default_factory=list)
    complete: bool = False
    finish_reason: str = ""
    errors: list[str] = field(default_factory=list)
    meta: dict = field(default_factory=dict)

    @property
    def ok(self) -> bool:
        return bool(self.text.strip())


def _decode(body) -> str:
    if isinstance(body, bytes):
        text = body.decode("utf-8", "replace")
    else:
        text = str(body or "")
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _sse_payloads(text: str) -> list[str]:
    """按 SSE 规则取 data 负载；同时兼容无 data: 前缀的 JSON 行。"""
    payloads: list[str] = []
    buf: list[str] = []
    saw_data = False

    def flush() -> None:
        nonlocal buf
        if buf:
            payloads.append("\n".join(buf))
            buf = []

    for raw in text.split("\n"):
        line = raw.rstrip("\n")
        if line.startswith("data:"):
            saw_data = True
            buf.append(line[5:].lstrip())
        elif line.strip() == "":
            flush()
        elif line.startswith(("event:", "id:", "retry:", ":")):
            continue
        elif saw_data:
            # SSE 中的多行 data 续行
            buf.append(line)
        else:
            payloads.append(line)
    flush()
    if not saw_data:
        # 整体 JSON（非 SSE 响应）
        stripped = text.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            return [stripped]
    return payloads


def _get_path(state, parts: list[str]):
    cur = state
    for part in parts:
        if isinstance(cur, list):
            try:
                cur = cur[int(part)]
            except (ValueError, IndexError):
                return None
        elif isinstance(cur, dict):
            cur = cur.get(part)
        else:
            return None
    return cur


def _set_path(state, parts: list[str], value) -> None:
    if not parts:
        state["__root__"] = value
        return
    cur = state
    for i, part in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if isinstance(cur, list):
            idx = int(part)
            while len(cur) <= idx:
                cur.append({} if not nxt.isdigit() else [])
            cur = cur[idx]
        else:
            if part not in cur or not isinstance(cur[part], (dict, list)):
                cur[part] = [] if nxt.isdigit() else {}
            cur = cur[part]
    last = parts[-1]
    if isinstance(cur, list):
        idx = int(last)
        while len(cur) <= idx:
            cur.append(None)
        cur[idx] = value
    else:
        cur[last] = value


def _append_path(state, parts: list[str], value) -> None:
    if not parts:
        return
    cur = state
    for i, part in enumerate(parts[:-1]):
        nxt = parts[i + 1]
        if isinstance(cur, list):
            idx = int(part)
            while len(cur) <= idx:
                cur.append({} if not nxt.isdigit() else [])
            cur = cur[idx]
        else:
            if part not in cur or not isinstance(cur[part], (dict, list)):
                cur[part] = [] if nxt.isdigit() else {}
            cur = cur[part]
    last = parts[-1]
    if isinstance(cur, list):
        idx = int(last)
        while len(cur) <= idx:
            cur.append(None)
        if isinstance(cur[idx], list) and isinstance(value, list):
            cur[idx].extend(value)
        elif isinstance(cur[idx], str) and isinstance(value, str):
            cur[idx] += value
        else:
            cur[idx] = value
    else:
        old = cur.get(last)
        if isinstance(old, str) and isinstance(value, str):
            cur[last] = old + value
        elif isinstance(old, list) and isinstance(value, list):
            cur[last] = old + value
        else:
            cur[last] = value


def _apply_op(state: dict, op: dict, prefix: str = "") -> None:
    p = (op.get("p") or "").strip("/")
    full = "/".join(x for x in (prefix.strip("/"), p) if x)
    parts = [x for x in full.split("/") if x]
    kind = (op.get("o") or "").upper()
    value = op.get("v")
    if not kind:
        # 首帧快照：{"v": {"response": {...}}}
        if isinstance(value, dict) and "response" in value:
            _set_path(state, ["response"], value["response"])
        return
    if kind == "SET":
        _set_path(state, parts, value)
    elif kind == "APPEND":
        _append_path(state, parts, value)
    elif kind == "BATCH":
        for sub in value if isinstance(value, list) else []:
            if isinstance(sub, dict):
                _apply_op(state, sub, prefix=full)
    # SET/APPEND/BATCH 之外的操作忽略


def _dig(data, path: str, default=None):
    cur = data
    for part in path.split("."):
        if isinstance(cur, dict):
            cur = cur.get(part)
        elif isinstance(cur, list) and part.isdigit():
            try:
                cur = cur[int(part)]
            except IndexError:
                return default
        else:
            return default
        if cur is None:
            return default
    return cur


def parse_deepseek(body) -> StreamParse:
    out = StreamParse(meta={"parser": "deepseek"})
    raw = _decode(body)
    if not raw.strip():
        out.errors.append("empty body")
        return out
    state: dict = {}
    seen_payloads = 0
    for payload in _sse_payloads(raw):
        payload = payload.strip()
        if not payload:
            continue
        if payload == "[DONE]":
            out.complete = True
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        seen_payloads += 1
        if isinstance(event, dict):
            if event.get("p") or event.get("o"):
                _apply_op(state, event)
            elif isinstance(event.get("v"), dict):
                _apply_op(state, event)
            # 裸 token（{"v": "SEARCHING"}）不进入正文
            code = event.get("code")
            if code not in (None, 0) or event.get("biz_code") not in (None, 0):
                out.errors.append(str(event.get("msg") or event.get("biz_msg") or code)[:200])
    out.meta["payloads"] = seen_payloads

    resp = state.get("response") or {}
    if not isinstance(resp, dict):
        out.errors.append("response is not an object")
        return out

    fragments = resp.get("fragments")
    answer_parts: list[str] = []
    think_parts: list[str] = []
    if isinstance(fragments, list):
        for frag in fragments:
            if not isinstance(frag, dict):
                continue
            ftype = str(frag.get("type") or "").upper()
            content = frag.get("content")
            if not isinstance(content, str) or not content:
                continue
            if "THINK" in ftype:
                think_parts.append(content)
            elif ftype in ("RESPONSE", "ANSWER"):
                answer_parts.append(content)
    text = "".join(answer_parts).strip()
    if not text and isinstance(resp.get("content"), str):
        text = resp["content"].strip()
    out.text = text
    out.thinking = "".join(think_parts).strip()

    finish = resp.get("finish_reason")
    status = str(resp.get("status") or "").upper()
    out.finish_reason = str(finish or status or "")
    out.complete = bool(finish) or status in ("FINISHED", "COMPLETED", "DONE")

    results = resp.get("search_results")
    if isinstance(results, list):
        for item in results:
            if not isinstance(item, dict):
                continue
            url = item.get("url") or item.get("link") or item.get("source_url")
            if isinstance(url, str) and url.startswith("http") and url not in out.citations:
                out.citations.append(url)

    if not out.text and not out.errors:
        out.errors.append("no answer fragment")
    return out


def parse_generic(body) -> StreamParse:
    """通用 SSE/JSON 兜底：拼接常见的 content/delta/text 字段。"""
    out = StreamParse(meta={"parser": "generic"})
    raw = _decode(body)
    if not raw.strip():
        out.errors.append("empty body")
        return out
    parts: list[str] = []
    for payload in _sse_payloads(raw):
        payload = payload.strip()
        if not payload:
            continue
        if payload == "[DONE]":
            out.complete = True
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        finish = event.get("finish_reason")
        if finish:
            out.finish_reason = str(finish)
            out.complete = True
        delta = event.get("delta")
        if isinstance(delta, dict):
            delta = delta.get("content")
        for val in (delta, event.get("content"), event.get("text"), event.get("answer")):
            if isinstance(val, str) and val:
                parts.append(val)
                break
    # 去重相邻重复（部分平台会重复发送累计内容）
    deduped: list[str] = []
    for part in parts:
        if not deduped or deduped[-1] != part:
            deduped.append(part)
    out.text = "".join(deduped).strip()
    if not out.text and not out.errors:
        out.errors.append("no answer text")
    return out


PARSERS = {
    "deepseek": parse_deepseek,
    "generic": parse_generic,
}


def parse_stream(parser: str, body, content_type: str = "") -> StreamParse:
    """按平台选择解析器；未知平台走 generic。永不抛异常。"""
    fn = PARSERS.get((parser or "").strip().lower(), parse_generic)
    try:
        return fn(body)
    except Exception as exc:  # noqa: BLE001
        return StreamParse(errors=[f"{type(exc).__name__}: {exc}"[:200]], meta={"parser": parser})
