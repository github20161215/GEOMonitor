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

import copy
import gzip
import json
import re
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


def _sse_events(text: str) -> list[tuple[str, str]]:
    """按 SSE 规则返回 (event 名, data 负载) 列表，保留事件名。

    `_sse_payloads` 只取 data，适合不关心事件名的协议；
    豆包/元宝靠 event 名区分正文、搜索、结束，所以需要这一版。
    """
    events: list[tuple[str, str]] = []
    ev = ""
    buf: list[str] = []
    saw_data = False

    def flush() -> None:
        nonlocal ev
        if buf:
            events.append((ev, "\n".join(buf)))
        buf.clear()
        ev = ""

    for raw in text.split("\n"):
        line = raw.rstrip("\n")
        if line.startswith("data:"):
            saw_data = True
            buf.append(line[5:].lstrip())
        elif line.startswith("event:"):
            ev = line[6:].strip()
        elif line.strip() == "":
            flush()
        elif line.startswith(("id:", "retry:", ":")):
            continue
        elif buf:
            buf.append(line)  # SSE 多行 data 续行
        else:
            events.append(("", line))  # 无 data: 前缀的裸 JSON 行
    flush()
    if not saw_data and not events:
        stripped = text.strip()
        if stripped.startswith("{") or stripped.startswith("["):
            return [("", stripped)]
    return events


# 平台在正文里插入的引用/动作标记；DOM 提取时不会出现这些标记
_STREAM_MARKER_RE = re.compile(
    r"\[\[(?:source_group_web|inline_action_reply|inline_action|reply)[^\]]*\]\]"
    r"|\[citation:\d+\]"
    # 元宝新版正文标记：[](@mark_underline=55) / [](@replace=bypass_xxx)
    r"|\[\]\(@[^)]*\)"
)


def _strip_markers(text: str) -> str:
    return _STREAM_MARKER_RE.sub("", text or "")


def _best_snapshot(parts: list[str]) -> str:
    """取最长快照（千问每帧是累计正文，不是增量）。"""
    clean = [p for p in (parts or []) if isinstance(p, str) and p.strip()]
    return max(clean, key=len) if clean else ""


def _accumulate(parts: list[str]) -> str:
    """拼接增量，同时兼容「每帧都是累计全文」的协议。"""
    out = ""
    for part in parts or []:
        if not isinstance(part, str) or not part:
            continue
        if out and part == out[-len(part):]:
            continue  # 与已有尾部完全重复
        if out and part.startswith(out):
            out = part  # 累计快照
        elif out and out.startswith(part):
            continue  # 重复的前缀
        else:
            out += part
    return out


def _collect_source_urls(node, out: list[str], limit: int = 200) -> None:
    """递归收集来源 URL；跳过图标/封面等装饰性 URL。"""
    if len(out) >= limit:
        return
    if isinstance(node, dict):
        url = node.get("url")
        title = node.get("title")
        if (isinstance(url, str) and url.startswith("http")
                and isinstance(title, str) and title):
            if url not in out:
                out.append(url)
                if len(out) >= limit:
                    return
        for key, value in node.items():
            if key in ("icon", "icon_url", "cover", "image", "image_thumb",
                       "citation_display_icon", "citation_display_icon_dark"):
                continue
            _collect_source_urls(value, out, limit)
    elif isinstance(node, list):
        for item in node:
            _collect_source_urls(item, out, limit)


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
        if isinstance(value, dict) and "response" in value and not parts:
            _set_path(state, ["response"], value["response"])
            return
        # BATCH 内的子操作常省略 o（{"p":"fragments","v":[...]}），按 SET 处理
        if parts:
            _set_path(state, parts, value)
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


_DEEPSEEK_ANSWER_TYPES = ("RESPONSE", "ANSWER")
_DEEPSEEK_THINK_TYPES = ("THINK",)
# 真实 SSE 里穿插的状态裸 token，不是正文
_DEEPSEEK_STATUS_TOKENS = {
    "SEARCHING", "THINKING", "FINISHED", "WIP", "TYPING", "PENDING",
    "DONE", "CONTENT_FILTER",
}


def _deepseek_last_fragment(state: dict) -> tuple[dict, list[str]]:
    """当前正在写入的 fragment（DeepSeek 用 ``-1`` 表示最后一个）。"""
    for path in (["response", "fragments", "-1"], ["fragments", "-1"]):
        frag = _get_path(state, path)
        if isinstance(frag, dict):
            return frag, path
    return {}, []


def _normalize_deepseek_event(state: dict, event: dict):
    """把真实 SSE 的简写事件归一成 ``p/o/v`` 补丁。

    2026-11-09 实测 DeepSeek ``/api/v0/chat/completion``：
    - 正文增量是裸 ``{"v":"字"}``，没有 ``p``/``o``；
    - 片段内状态是 ``{"v":[{"p":"status",...},{"p":"content",...}]}``；
    - 路径事件可能省略 ``o``（默认 SET）。
    旧实现只处理显式 ``p/o``，导致真实流解析为空、只能退回被截断的 DOM。
    """
    p = event.get("p")
    o = event.get("o")
    value = event.get("v")
    if p or o:
        if not o:
            return {**event, "o": "SET"}
        return event
    if isinstance(value, dict):
        return event  # 首帧快照 {"v":{"response":{...}}}
    frag, path = _deepseek_last_fragment(state)
    if isinstance(value, str):
        if not frag or not path:
            return None
        token = value.strip().upper()
        if token in _DEEPSEEK_STATUS_TOKENS:
            return None  # 裸状态 token 不是正文
        ftype = str(frag.get("type") or "").upper()
        if ftype in _DEEPSEEK_ANSWER_TYPES or ftype in _DEEPSEEK_THINK_TYPES:
            return {"p": "/".join(path + ["content"]), "o": "APPEND", "v": value}
        return None
    if isinstance(value, list) and frag and path:
        # 片段内相对补丁：{"v":[{"p":"status"...},{"p":"content"...}]}
        return {"p": "/".join(path), "o": "BATCH", "v": value}
    return event


def _deepseek_merge_text(old: str, new: str) -> str:
    """合并 DeepSeek 片段内容：兼容增量 delta 与累计全文快照。"""
    old = old or ""
    new = new or ""
    if not old:
        return new
    if not new or new == old:
        return old
    if new.startswith(old):
        return new  # 累计快照
    if old.startswith(new) or old.endswith(new):
        return old  # 重复前缀/后缀
    return old + new


class _DeepSeekTracker:
    """在补丁被 SET 覆盖前保留所有 fragment 内容。

    DeepSeek 的内容过滤/撤回会用 ``TEMPLATE_RESPONSE`` 覆盖原 fragments：
    ``{"p":"fragments","v":[{"type":"TEMPLATE_RESPONSE","content":"..."}]}``。
    如果只看最终 state，原回答会丢失，模板文案还会被当成正文。
    这里按 fragment 类型分别记录，``TEMPLATE_RESPONSE`` 只作为过滤信号。
    """

    def __init__(self) -> None:
        self.records: dict[tuple[str, str], dict] = {}
        self.order: list[tuple[str, str]] = []
        self.status = ""
        self.content_filtered = False

    def _record(self, frag: dict, path: list[str], text, mode: str) -> None:
        ftype = str(frag.get("type") or "").upper()
        if not ftype:
            return
        if "TEMPLATE_RESPONSE" in ftype:
            self.content_filtered = True
        if not isinstance(text, str):
            text = ""
        fid = frag.get("id")
        key = f"id:{fid}" if fid is not None else "/".join(path)
        rkey = (key, ftype)
        if rkey not in self.records:
            self.records[rkey] = {"text": "", "order": len(self.order)}
            self.order.append(rkey)
        if text:
            rec = self.records[rkey]
            rec["text"] = _deepseek_merge_text(rec["text"], text)

    def _observe_snapshot(self, node, path: list[str]) -> None:
        if isinstance(node, dict):
            if "type" in node and any("fragment" in p.lower() for p in path):
                self._record(node, path, node.get("content"), "SET")
            status = node.get("status")
            if isinstance(status, str) and path in ([], ["response"]):
                self.status = status.upper()
                if "FILTER" in self.status:
                    self.content_filtered = True
            for key, value in node.items():
                if key in ("content", "status"):
                    continue
                self._observe_snapshot(value, path + [str(key)])
        elif isinstance(node, list):
            for i, item in enumerate(node):
                self._observe_snapshot(item, path + [str(i)])

    def observe(self, state: dict, event: dict, prefix: str = "") -> None:
        if not isinstance(event, dict):
            return
        p = str(event.get("p") or "").strip("/")
        full = "/".join(x for x in (prefix.strip("/"), p) if x)
        parts = [x for x in full.split("/") if x]
        kind = str(event.get("o") or "").upper()
        value = event.get("v")
        if not kind:
            if isinstance(value, dict) and not parts:
                if isinstance(value.get("response"), dict):
                    self._observe_snapshot(value["response"], ["response"])
                else:
                    self._observe_snapshot(value, parts)
                return
            # 省略 o 的子操作按 SET 处理（真实 DeepSeek BATCH 子项）
            kind = "SET"
        if kind == "BATCH":
            # BATCH 内可能先建 fragment 再 APPEND content；用临时 state 让后续
            # 子操作能看到前面子操作的结果，避免漏掉同一批里的正文增量。
            scratch = copy.deepcopy(state)
            for sub in value if isinstance(value, list) else []:
                if isinstance(sub, dict):
                    # 子操作也要深拷贝：_apply_op(scratch) 会修改 fragment dict，
                    # 不能把原事件里的对象提前改掉，否则真实 apply 时增量会翻倍。
                    sub = copy.deepcopy(sub)
                    self.observe(scratch, sub, prefix=full)
                    _apply_op(scratch, sub, prefix=full)
            return
        if parts and parts[-1].lower() == "status" and isinstance(value, str):
            self.status = value.upper()
            if "FILTER" in self.status:
                self.content_filtered = True
            return
        if parts and parts[-1].lower() == "content":
            frag = _get_path(state, parts[:-1])
            if isinstance(frag, dict):
                self._record(frag, parts[:-1], value, kind)
            return
        if any("fragment" in x.lower() for x in parts):
            if isinstance(value, list):
                base = 0
                if kind == "APPEND":
                    existing = _get_path(state, parts)
                    base = len(existing) if isinstance(existing, list) else 0
                for i, item in enumerate(value):
                    if isinstance(item, dict) and item.get("type"):
                        self._record(item, parts + [str(base + i)],
                                     item.get("content"), kind)
            elif isinstance(value, dict) and value.get("type"):
                self._record(value, parts, value.get("content"), kind)
            return
        self._observe_snapshot(value, parts)

    def _joined(self, types: tuple[str, ...]) -> str:
        parts = [
            self.records[key]["text"]
            for key in self.order
            if key[1] in types and self.records[key]["text"]
        ]
        return _accumulate(parts).strip()

    def answer_text(self) -> str:
        return self._joined(_DEEPSEEK_ANSWER_TYPES)

    def thinking_text(self) -> str:
        return self._joined(_DEEPSEEK_THINK_TYPES)


def _deepseek_final_fragments(state: dict) -> tuple[list[str], list[str], bool]:
    """从最终 state 提取正文/思考 fragment；TEMPLATE_RESPONSE 只返回过滤标记。"""
    resp = state.get("response")
    if not isinstance(resp, dict):
        resp = state
    fragments = resp.get("fragments")
    if not isinstance(fragments, list):
        fragments = state.get("fragments")
    answer_parts: list[str] = []
    think_parts: list[str] = []
    template = False
    for frag in fragments if isinstance(fragments, list) else []:
        if not isinstance(frag, dict):
            continue
        ftype = str(frag.get("type") or "").upper()
        content = frag.get("content")
        if not isinstance(content, str) or not content:
            continue
        if "TEMPLATE_RESPONSE" in ftype:
            template = True
            continue
        if "THINK" in ftype:
            think_parts.append(content)
        elif ftype in _DEEPSEEK_ANSWER_TYPES:
            answer_parts.append(content)
    return answer_parts, think_parts, template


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
    tracker = _DeepSeekTracker()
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
            # 把真实 SSE 的裸增量/省略 o 的路径事件归一成标准补丁。
            normalized = _normalize_deepseek_event(state, event)
            if normalized is not None:
                # 先记录 fragment 再应用补丁：TEMPLATE_RESPONSE 覆盖前的正文要留住
                tracker.observe(state, normalized)
                if (normalized.get("p") or normalized.get("o")
                        or isinstance(normalized.get("v"), dict)):
                    _apply_op(state, normalized)
            # 裸 token（{"v": "SEARCHING"}）不进入正文
            code = event.get("code")
            if code not in (None, 0) or event.get("biz_code") not in (None, 0):
                out.errors.append(str(event.get("msg") or event.get("biz_msg") or code)[:200])
    out.meta["payloads"] = seen_payloads

    resp = state.get("response")
    if not isinstance(resp, dict):
        resp = state

    final_answer, final_think, final_template = _deepseek_final_fragments(state)
    final_answer_text = "".join(final_answer).strip()
    final_think_text = "".join(final_think).strip()
    # 过滤前的 tracker 正文与最终 state 正文取更完整的一份
    text = tracker.answer_text()
    if len(final_answer_text) > len(text):
        text = final_answer_text
    if not text and isinstance(resp.get("content"), str):
        text = resp["content"].strip()
    thinking = tracker.thinking_text()
    if len(final_think_text) > len(thinking):
        thinking = final_think_text
    out.text = text
    out.thinking = thinking

    filtered = bool(
        tracker.content_filtered or final_template
        or "FILTER" in str(tracker.status)
    )
    if filtered:
        out.meta["content_filtered"] = True
        if text:
            out.errors.append("content filtered; recovered pre-filter fragments")
        else:
            out.errors.append("content filtered; no answer fragment before filter")

    finish = resp.get("finish_reason")
    status = str(
        resp.get("status") or state.get("status") or tracker.status or ""
    ).upper()
    out.finish_reason = str(finish or status or "")
    out.complete = (
        bool(finish)
        or status in ("FINISHED", "COMPLETED", "DONE", "CONTENT_FILTER")
        or filtered
    )

    # 引用来源：顶层 search_results + 各 fragment 的 results
    # 真实流把搜索结果挂在 SEARCH fragment 下，顶层通常没有 search_results。
    result_groups = [resp.get("search_results"), state.get("search_results")]
    for frag in resp.get("fragments") or state.get("fragments") or []:
        if isinstance(frag, dict):
            result_groups.append(frag.get("results"))
    for results in result_groups:
        if not isinstance(results, list):
            continue
        for item in results:
            if not isinstance(item, dict):
                continue
            url = item.get("url") or item.get("link") or item.get("source_url")
            if isinstance(url, str) and url.startswith("http") and url not in out.citations:
                out.citations.append(url)

    if not out.text and not out.errors:
        out.errors.append("no answer fragment")
    return out


def parse_doubao(body) -> StreamParse:
    """豆包 `/chat/completion` SSE。

    实测协议（2026-11-06）：
    - `CHUNK_DELTA`：`{"text": "..."}` 正文增量；
    - `STREAM_CHUNK`：`patch_op[].patch_value.content_block[]`，block_type 10000
      的 `text_block.text` 也是正文增量（和 CHUNK_DELTA 互补、不重叠）；
    - block_type 10025 / `search_query_result_block.results[].text_card.url` 是引用；
    - `SSE_REPLY_END` 是结束事件，`msg_finish_attr.brief` 可用来裁掉正文前的思考前缀。
    """
    out = StreamParse(meta={"parser": "doubao"})
    raw = _decode(body)
    if not raw.strip():
        out.errors.append("empty body")
        return out
    parts: list[str] = []
    citations: list[str] = []
    brief = ""
    saw_end = False
    saw_done = False
    for ev, payload in _sse_events(raw):
        payload = payload.strip()
        if not payload:
            continue
        if payload == "[DONE]":
            saw_done = True
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = (ev or "").upper()
        if kind == "CHUNK_DELTA":
            text = event.get("text")
            if isinstance(text, str) and text:
                parts.append(text)
        elif kind == "STREAM_CHUNK":
            for op in event.get("patch_op") or []:
                if not isinstance(op, dict):
                    continue
                patch_value = op.get("patch_value") or {}
                if not isinstance(patch_value, dict):
                    continue
                for block in patch_value.get("content_block") or []:
                    if not isinstance(block, dict):
                        continue
                    content = block.get("content") or {}
                    if not isinstance(content, dict):
                        continue
                    block_type = block.get("block_type")
                    if block_type == 10000:
                        text = (content.get("text_block") or {}).get("text")
                        if isinstance(text, str) and text:
                            parts.append(text)
                    elif block_type == 10025:
                        result = content.get("search_query_result_block") or {}
                        for item in result.get("results") or []:
                            card = item.get("text_card") if isinstance(item, dict) else None
                            card = card if isinstance(card, dict) else item
                            url = card.get("url") if isinstance(card, dict) else None
                            if (isinstance(url, str) and url.startswith("http")
                                    and url not in citations):
                                citations.append(url)
        elif kind == "SSE_REPLY_END":
            saw_end = True
            attr = event.get("msg_finish_attr")
            if isinstance(attr, dict):
                value = attr.get("brief")
                if isinstance(value, str) and len(value) > len(brief):
                    brief = value

    text = "".join(parts)
    thinking = ""
    if brief:
        head = brief.strip()[:24]
        pos = text.find(head) if head else -1
        if pos > 0:
            thinking = text[:pos]
            text = text[pos:]
    out.text = _strip_markers(text).strip()
    out.thinking = _strip_markers(thinking).strip()
    out.citations = citations
    out.complete = saw_end or saw_done
    if not out.text and not out.errors:
        out.errors.append("no answer text")
    return out


def parse_qwen(body) -> StreamParse:
    """千问 `chat2.qianwen.com/api/v2/chat` SSE。

    实测协议（2026-11-06）：每个 data 帧是
    `{"data": {"messages": [{"mime_type": "multi_load/iframe",
    "content": "<累计正文>", "status": "processing|complete", "meta_data": ...}]}}`。
    正文是累计快照（不是增量），引用在 `meta_data.multi_load[].content...url/title`。
    """
    out = StreamParse(meta={"parser": "qwen"})
    raw = _decode(body)
    if not raw.strip():
        out.errors.append("empty body")
        return out
    iframe_parts: list[str] = []
    any_parts: list[str] = []
    citations: list[str] = []
    complete = False
    for ev, payload in _sse_events(raw):
        payload = payload.strip()
        if not payload:
            continue
        if payload == "[DONE]":
            complete = True
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        data = event.get("data") if isinstance(event, dict) else None
        messages = data.get("messages") if isinstance(data, dict) else None
        if not isinstance(messages, list):
            continue
        for message in messages:
            if not isinstance(message, dict):
                continue
            content = message.get("content")
            if isinstance(content, str) and content.strip():
                if message.get("mime_type") == "multi_load/iframe":
                    iframe_parts.append(content)
                any_parts.append(content)
                if str(message.get("status") or "").lower() == "complete":
                    complete = True
            _collect_source_urls(message.get("meta_data"), citations)
    out.text = _strip_markers(_best_snapshot(iframe_parts) or _best_snapshot(any_parts)).strip()
    out.citations = citations
    out.complete = complete
    if not out.text and not out.errors:
        out.errors.append("no answer text")
    return out


def parse_yuanbao(body) -> StreamParse:
    """元宝 `/api/chat/<id>` SSE。

    实测协议（2026-11-06）：
    - `{"type":"deepSearchAgent","contents":[{"cmpid":"4","type":"text","text":"..."}]}`
      的 text 是按 cmpid 分组的增量；最后一个 cmpid 是正文，之前的短组是思考/检索计划；
    - `{"type":"searchGuid","docs":[{"url","title"}]}` 是引用；
    - `{"type":"meta",...,"stopReason":"stop"}` 与 `data: [DONE]` 是结束。
    """
    out = StreamParse(meta={"parser": "yuanbao"})
    raw = _decode(body)
    if not raw.strip():
        out.errors.append("empty body")
        return out
    groups: dict[str, list[str]] = {}
    order: list[str] = []
    fallback_parts: list[str] = []
    citations: list[str] = []
    complete = False
    for ev, payload in _sse_events(raw):
        payload = payload.strip()
        if not payload:
            continue
        if payload == "[DONE]":
            complete = True
            continue
        try:
            event = json.loads(payload)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        kind = str(event.get("type") or "")
        if kind == "deepSearchAgent":
            for item in event.get("contents") or []:
                if not isinstance(item, dict) or item.get("type") != "text":
                    continue
                text = item.get("text")
                if not isinstance(text, str) or not text:
                    continue
                cid = str(item.get("cmpid")) if item.get("cmpid") is not None else ""
                if cid not in groups:
                    groups[cid] = []
                    order.append(cid)
                groups[cid].append(text)
        elif kind == "searchGuid":
            for doc in event.get("docs") or []:
                if isinstance(doc, dict):
                    url = doc.get("url")
                    if (isinstance(url, str) and url.startswith("http")
                            and url not in citations):
                        citations.append(url)
            for cite in event.get("citations") or []:
                url = cite.get("url") if isinstance(cite, dict) else cite
                if (isinstance(url, str) and url.startswith("http")
                        and url not in citations):
                    citations.append(url)
        elif kind == "meta":
            complete = True
            out.finish_reason = str(event.get("stopReason") or "")
        elif kind in ("text", "answer", "markdown"):
            # 2026-11-18 实测：元宝改为 {"type":"text","msg":"增量"}；
            # 旧版仍用 content；两者都按增量收集，最后用 _accumulate 兼容累计帧。
            content = event.get("msg")
            if not isinstance(content, str) or not content:
                content = event.get("content")
            if isinstance(content, str) and content:
                fallback_parts.append(content)

    parts = ["".join(groups[cid]) for cid in order if groups.get(cid)]
    answer = ""
    thinking = ""
    if parts:
        # 前面的短组是「我先检索…」这类思考/计划，正文组通常明显更长。
        if (len(parts) >= 2
                and len(parts[0]) < sum(len(x) for x in parts[1:]) * 0.2):
            thinking = parts[0]
            answer = "".join(parts[1:])
        else:
            answer = max(parts, key=len)
            thinking = "".join(x for x in parts if x is not answer)
    elif fallback_parts:
        answer = _accumulate(fallback_parts)
    out.text = _strip_markers(answer).strip()
    out.thinking = _strip_markers(thinking).strip()
    out.citations = citations
    out.complete = complete
    if not out.text and not out.errors:
        out.errors.append("no answer text")
    return out


def _connect_frames(body) -> list[tuple[int, bytes]]:
    """解析 Connect 流：每帧 [1 字节 flags][4 字节大端长度][payload]。

    flags & 0x01 = 压缩（gzip），flags & 0x02 = trailer（流结束）。
    """
    if isinstance(body, str):
        data = body.encode("utf-8", "replace")
    else:
        data = bytes(body or b"")
    frames: list[tuple[int, bytes]] = []
    i = 0
    while i + 5 <= len(data):
        flags = data[i]
        length = int.from_bytes(data[i + 1:i + 5], "big")
        i += 5
        if length < 0 or i + length > len(data):
            break
        payload = data[i:i + length]
        i += length
        if flags & 0x01 and payload:
            try:
                payload = gzip.decompress(payload)
            except Exception:  # noqa: BLE001
                pass
        frames.append((flags, payload))
    return frames


def parse_kimi(body) -> StreamParse:
    """Kimi `ChatService/Chat` 的 Connect 流（application/connect+json）。

    实测协议（2026-11-06）：
    - `{"op":"append","mask":"block.text.content","block":{"id":"4",
      "text":{"content":"..."}}}` 正文增量；
    - `block.think.content` 是思考增量（英文，不能进正文）；
    - `{"op":"set","mask":"message.status","message":{"status":
      "MESSAGE_STATUS_COMPLETED"}}` + `{"done":{}}` + trailer 表示结束。
    连接帧是二进制长度前缀，必须在 bytes 上解析，不能先 `_decode` 成字符串。
    """
    out = StreamParse(meta={"parser": "kimi"})
    frames = _connect_frames(body)
    if not frames:
        out.errors.append("empty body")
        return out
    text_blocks: dict[str, str] = {}
    think_blocks: dict[str, str] = {}
    citations: list[str] = []
    complete = False
    for flags, payload in frames:
        if (flags & 0x02) and not payload:
            complete = True
            continue
        if not payload:
            continue
        try:
            event = json.loads(payload.decode("utf-8", "replace"))
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        if "done" in event:
            complete = True
        if "heartbeat" in event:
            continue
        mask = str(event.get("mask") or "")
        op = str(event.get("op") or "")
        block = event.get("block")
        if isinstance(block, dict):
            bid = str(block.get("id") or "")
            if mask == "block.text.content":
                text = block.get("text")
                value = text.get("content") if isinstance(text, dict) else None
                if isinstance(value, str):
                    if op == "append":
                        text_blocks[bid] = text_blocks.get(bid, "") + value
                    elif op == "set":
                        text_blocks[bid] = value
            elif mask == "block.think.content":
                think = block.get("think")
                value = think.get("content") if isinstance(think, dict) else None
                if isinstance(value, str):
                    if op == "append":
                        think_blocks[bid] = think_blocks.get(bid, "") + value
                    elif op == "set":
                        think_blocks[bid] = value
            _collect_source_urls(block, citations)
        message = event.get("message")
        if isinstance(message, dict):
            if str(message.get("status") or "").upper() == "MESSAGE_STATUS_COMPLETED":
                complete = True
            _collect_source_urls(message, citations)

    text = max(text_blocks.values(), key=len) if text_blocks else ""
    thinking = max(think_blocks.values(), key=len) if think_blocks else ""
    out.text = _strip_markers(text).strip()
    out.thinking = _strip_markers(thinking).strip()
    out.citations = citations
    out.complete = complete
    if not out.text and not out.errors:
        out.errors.append("no answer text")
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
        finish = _generic_finish(event)
        if finish:
            out.finish_reason = finish
            out.complete = True
        text = _generic_text(event)
        if text:
            parts.append(text)
    # 兼容「增量」与「每帧累计全文」两种协议
    out.text = _strip_markers(_accumulate(parts)).strip()
    if not out.text and not out.errors:
        out.errors.append("no answer text")
    return out


def _generic_text(event: dict) -> str:
    """常见流式字段：OpenAI choices / DashScope output / 扁平 content。"""
    candidates = []
    for prefix in ("", "data.", "output."):
        candidates.extend([
            _dig(event, prefix + "choices.0.delta.content"),
            _dig(event, prefix + "choices.0.message.content"),
            _dig(event, prefix + "choices.0.text"),
            _dig(event, prefix + "delta.content"),
            _dig(event, prefix + "text"),
            _dig(event, prefix + "content"),
            _dig(event, prefix + "answer"),
        ])
    for value in candidates:
        if isinstance(value, str) and value:
            return value
    return ""


def _generic_finish(event: dict) -> str:
    for prefix in ("", "data.", "output."):
        for path in ("choices.0.finish_reason", "finish_reason"):
            value = _dig(event, prefix + path)
            if value:
                return str(value)
    status = str(event.get("status") or "").upper()
    if status in ("FINISHED", "COMPLETED", "DONE", "STOP"):
        return status
    return ""


PARSERS = {
    "deepseek": parse_deepseek,
    "doubao": parse_doubao,
    "qwen": parse_qwen,
    "yuanbao": parse_yuanbao,
    "kimi": parse_kimi,
    "generic": parse_generic,
}


def parse_stream(parser: str, body, content_type: str = "") -> StreamParse:
    """按平台选择解析器；未知平台走 generic。永不抛异常。"""
    fn = PARSERS.get((parser or "").strip().lower(), parse_generic)
    try:
        return fn(body)
    except Exception as exc:  # noqa: BLE001
        return StreamParse(errors=[f"{type(exc).__name__}: {exc}"[:200]], meta={"parser": parser})
