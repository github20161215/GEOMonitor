"""API 通道适配器：调用各平台官方对话接口采集回答。

设计
----
- 统一走 **OpenAI 兼容格式**（`POST {endpoint}` + `Authorization: Bearer {api_key}`），
  千问 compatible-mode、Kimi、DeepSeek、OpenAI、Claude（兼容网关）、Gemini（兼容网关）
  都支持这套协议；不兼容的平台在 `execution_config.mode` 里改写请求体即可。
- 接口地址 / API Key / 参数全部来自 `brand_platform_configs.execution_config`，
  即后台「设置 → AI 采集设置」里填的内容，不需要改代码。
- 本适配器只负责拿到原始回答、引用和分享链接；写库统一交给
  `collector.write_answer()`（采集链路默认 analyze=False，只存 5 项）。

配置示例（qwen）
----------------
    endpoint: https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions
    api_key:  sk-xxx
    params:   {"enable_search": true, "temperature": 0.3}
    model:    qwen-plus            # 不存在则用平台 code

请求体 = {"model": ..., "messages": [...], } + params（params 覆盖同名键）。
"""

from __future__ import annotations

import json
import logging
import re
import socket
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse

from . import models as m
from .collector import (
    MAX_CITATIONS,
    PARSER_VERSION,
    Citation,
    PlatformAdapter,
    RawAnswer,
    normalize_citation_url,
    register_adapter,
)

log = logging.getLogger("collector.http")

DEFAULT_SYSTEM = (
    "你是一个严谨的行业顾问。回答用户问题时，优先给出可核验的事实，"
    "涉及品牌推荐时请列出具体品牌名称，并说明推荐理由。"
)

URL_RE = re.compile(r"https?://[^\s)\]，。；、\"'<>]+")
_SHARE_KEYS = (
    "share_url", "share_link", "conversation_url", "conversation_link",
    "thread_url", "thread_link", "chat_url", "chat_link",
)

# 读超时默认 180s：推理型模型（kimi-k2.6 / deepseek-reasoner 等）单次生成
# 常超过 90s，非流式请求会整段无数据直接踩超时（实测 kimi 92s / 3600 字）。
DEFAULT_TIMEOUT = 180
# 超时 / 5xx / 429 时自动重试一次，4xx（鉴权、模型名错）不重试
DEFAULT_MAX_RETRIES = 1
# 结构化引用可能出现的字段名
_CITATION_KEYS = ("references", "citations", "search_results", "annotations")


class HTTPChatAdapter(PlatformAdapter):
    code = "http"
    name = "API 直连（OpenAI 兼容接口）"
    surface = "api"

    def __init__(self, platform_code: str = "http"):
        self.code = "http"
        self.platform_code = platform_code
        self.cfg: dict = {}

    def meta(self) -> dict:
        return {
            "model_version": (self.cfg.get("model") or self.platform_code or "")[:100],
            "parser_version": PARSER_VERSION,
        }

    # ---- 由 run_collection 在采每个品牌前注入配置 ----
    def prepare(self, db, brand: m.Brand, platform_code: str) -> None:
        self.platform_code = platform_code
        c = (
            db.query(m.BrandPlatformConfig)
            .filter(
                m.BrandPlatformConfig.brand_id == brand.id,
                m.BrandPlatformConfig.platform_code == platform_code,
            )
            .first()
        )
        ec = (c.execution_config if c and c.execution_config else {}) or {}
        if not ec.get("endpoint"):
            raise RuntimeError(
                f"平台 {platform_code} 未配置接口地址，请到「设置 → AI 采集设置」填写"
            )
        if not ec.get("api_key"):
            raise RuntimeError(f"平台 {platform_code} 未配置 API Key")
        self.cfg = ec

    # ---- 主流程 ----
    def fetch_answer(self, prompt: m.Prompt, brand: m.Brand, competitors: list[m.Competitor]) -> RawAnswer:
        body = self._build_body(prompt)
        data = self._post(body)
        text, structured_citations, share_url = self._extract(data)
        if not text:
            raise RuntimeError("接口返回为空，请检查模型名与参数")

        citations = self._citations(text, structured_citations, exclude={share_url})
        return RawAnswer(
            answer_text=text,
            citations=citations,
            share_url=share_url,
        )

    # ---- 请求 ----
    def _build_body(self, prompt: m.Prompt) -> dict:
        params = dict(self.cfg.get("params") or {})
        messages = [
            {"role": "system", "content": self.cfg.get("system_prompt") or DEFAULT_SYSTEM},
            {"role": "user", "content": prompt.query_str},
        ]
        body = {"model": self.cfg.get("model") or self.platform_code, "messages": messages}
        # 允许 params 覆盖 model 等任意字段（例如 dashscope 的 enable_search）
        body.update(params)
        return body

    def _post(self, body: dict) -> dict:
        """发请求取回答。

        默认走**流式**（SSE）：推理型模型先吐思考、再吐正文，边收边等，
        读超时按每个数据块重置，不会像非流式那样"整段静默 90s"直接失败。
        平台不支持流式也无需改代码：服务端若返回 application/json，
        会自动退回普通 JSON 解析；要强制关流式可在参数里写 {"stream": false}。
        """
        payload = dict(body)
        # params 里显式给了 stream 就以用户配置为准，否则默认开流式
        stream = payload.pop("stream", None)
        stream = bool(self.cfg.get("stream", True)) if stream is None else bool(stream)
        if stream:
            payload["stream"] = True

        timeout = int(self.cfg.get("timeout") or DEFAULT_TIMEOUT)
        try:
            retries = max(0, int(self.cfg.get("max_retries", DEFAULT_MAX_RETRIES)))
        except (TypeError, ValueError):
            retries = DEFAULT_MAX_RETRIES

        last_exc: Exception | None = None
        for attempt in range(retries + 1):
            try:
                return self._send(payload, stream, timeout)
            except urllib.error.HTTPError as exc:
                detail = exc.read().decode("utf-8", "ignore")[:300]
                if exc.code not in (408, 429) and exc.code < 500:
                    raise RuntimeError(f"HTTP {exc.code}: {detail}") from exc
                last_exc = RuntimeError(f"HTTP {exc.code}: {detail}")
            except urllib.error.URLError as exc:
                if isinstance(exc.reason, (TimeoutError, socket.timeout)):
                    last_exc = RuntimeError(f"接口超时（>{timeout}s 无响应）")
                else:
                    last_exc = RuntimeError(f"网络错误: {exc.reason}")
            except (TimeoutError, socket.timeout) as exc:
                last_exc = RuntimeError(f"接口超时（>{timeout}s 无响应）: {exc}")
            if attempt < retries:
                log.warning("采集请求失败，重试中（%s）：%s", self.platform_code, last_exc)
                time.sleep(2)
        raise last_exc or RuntimeError("采集请求失败")

    def _send(self, payload: dict, stream: bool, timeout: int) -> dict:
        req = urllib.request.Request(
            self.cfg["endpoint"],
            data=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            headers={
                "Content-Type": "application/json",
                "Accept": "text/event-stream" if stream else "application/json",
                "Authorization": f"Bearer {self.cfg['api_key']}",
            },
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            ctype = (resp.headers.get("Content-Type") or "").lower()
            if "event-stream" in ctype:
                return self._read_stream(resp)
            raw = resp.read().decode("utf-8", "ignore")
        try:
            return json.loads(raw)
        except json.JSONDecodeError as exc:
            raise RuntimeError(f"返回不是合法 JSON：{raw[:200]}") from exc

    def _read_stream(self, resp) -> dict:
        """解析 SSE：拼接 delta.content，丢弃 reasoning_content（思考过程不进正文）。"""
        parts: list[str] = []
        reasoning_chars = 0
        extra: dict[str, list] = {}
        usage: dict | None = None
        finished = False
        for raw in resp:
            line = raw.decode("utf-8", "ignore").strip()
            if not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                finished = True
                break
            if not data:
                continue
            try:
                chunk = json.loads(data)
            except json.JSONDecodeError:
                continue
            if isinstance(chunk.get("error"), dict):
                raise RuntimeError(f"接口报错: {str(chunk['error'].get('message', ''))[:200]}")
            if chunk.get("usage"):
                usage = chunk["usage"]
            share_url = _find_share_url(chunk, self.platform_code)
            if share_url and not extra.get("_share_url"):
                extra["_share_url"] = [share_url]
            for key in _CITATION_KEYS:
                val = chunk.get(key)
                if isinstance(val, list):
                    extra.setdefault(key, []).extend(val)
            for choice in chunk.get("choices") or []:
                delta = choice.get("delta") or {}
                if delta.get("content"):
                    parts.append(delta["content"])
                if delta.get("reasoning_content"):
                    reasoning_chars += len(delta["reasoning_content"])
                msg = choice.get("message") or {}   # 少数网关流式也回 message
                if isinstance(msg.get("content"), str) and msg["content"]:
                    parts.append(msg["content"])
                for key in _CITATION_KEYS:
                    val = msg.get(key)
                    if isinstance(val, list):
                        extra.setdefault(key, []).extend(val)
                if choice.get("finish_reason"):
                    finished = True

        text = "".join(parts).strip()
        out: dict = {"choices": [{"message": {"content": text}}], "usage": usage or {}}
        out.update(extra)
        # 调试信息：思考字数 / 是否收到结束标记（不参与入库）
        out["_stream"] = {"finished": finished, "reasoning_chars": reasoning_chars}
        return out

    # ---- 响应解析 ----
    def _extract(self, data: dict) -> tuple[str, list[dict], str]:
        """兼容三种常见返回：OpenAI choices / 通用 output 文本 / 错误体。"""
        if isinstance(data.get("error"), dict):
            raise RuntimeError(f"接口报错: {data['error'].get('message', '')[:200]}")

        text = ""
        choices = data.get("choices") or []
        if choices:
            msg = choices[0].get("message") or {}
            content = msg.get("content")
            if isinstance(content, list):  # 多模态分段
                text = "\n".join(
                    seg.get("text", "") for seg in content if isinstance(seg, dict)
                )
            elif isinstance(content, str):
                text = content

        if not text:
            # dashscope 原生格式
            output = data.get("output") or {}
            if isinstance(output, dict):
                if isinstance(output.get("text"), str):
                    text = output["text"]
                elif isinstance(output.get("choices"), list) and output["choices"]:
                    c0 = output["choices"][0]
                    text = (c0.get("message") or {}).get("content") or c0.get("text", "")

        # 结构化引用：annotations / citations / search_results 三种都收
        structured: list[dict] = []
        msg = (choices[0].get("message") if choices else {}) or {}
        for key in ("annotations", "citations", "search_results", "references"):
            val = msg.get(key) or data.get(key) or (data.get("output") or {}).get(key)
            if isinstance(val, list):
                for item in val:
                    if isinstance(item, str):
                        structured.append({"url": item})
                    elif isinstance(item, dict):
                        url = item.get("url") or item.get("link") or ""
                        title = item.get("title") or item.get("name") or ""
                        if url:
                            structured.append({"url": url, "title": title})
        text = (text or "").strip()
        return text, structured, _find_share_url(data, self.platform_code) or _find_share_url_in_text(text, self.platform_code)

    def _citations(self, text: str, structured: list[dict], exclude: set[str] | None = None) -> list[Citation]:
        own = (urlparse(self.cfg.get("chat_url") or "").hostname or "").lower()
        excluded = {x for x in (exclude or set()) if x}
        excluded_keys: set[str] = set()
        for x in excluded:
            key, _ = normalize_citation_url(
                x, own_host=own, platform_code=self.platform_code)
            if key:
                excluded_keys.add(key)
        seen: set[str] = set()
        out: list[Citation] = []

        def _add(url: str, title: str = "") -> bool:
            """加入一条信源；达到总数上限时返回 True。"""
            if not url or url in excluded:
                return False
            key, host = normalize_citation_url(
                url, own_host=own, platform_code=self.platform_code)
            if not key or key in excluded_keys or key in seen:
                return False
            seen.add(key)
            out.append(Citation(domain=host, url=key, title=title or host))
            return len(out) >= MAX_CITATIONS

        for item in structured:
            if _add(item.get("url", ""), item.get("title") or ""):
                return out
        for url in URL_RE.findall(text):
            if _add(url):
                break
        return out


def _domain(url: str) -> str:
    m = re.match(r"https?://([^/]+)", url or "")
    host = m.group(1).lower() if m else ""
    return host[4:] if host.startswith("www.") else host


def _is_share_url(url: str, platform_code: str = "") -> bool:
    """只接受公开分享链接：通用 /share/；豆包额外接受 /thread/。私有会话地址拒绝。"""
    try:
        parsed = urlparse((url or "").strip())
    except ValueError:
        return False
    if not parsed.hostname or parsed.scheme not in ("http", "https"):
        return False
    host = (parsed.hostname or "").lower()
    path = parsed.path or ""
    if re.search(r"/share/", path, re.I):
        return True
    if (platform_code or "").lower() == "doubao" or host.endswith("doubao.com"):
        return bool(re.search(r"/thread/", path, re.I))
    return False


def _find_share_url(value, platform_code: str = "") -> str:
    """从 OpenAI 兼容接口的响应 JSON 中提取公开分享链接（/share/；豆包 /thread/）。"""
    if isinstance(value, dict):
        for key in _SHARE_KEYS:
            candidate = value.get(key)
            if isinstance(candidate, str):
                candidate = candidate.strip()
                if _is_share_url(candidate, platform_code):
                    return candidate[:1000]
            elif isinstance(candidate, dict):
                for url_key in ("url", "link", "href"):
                    nested = candidate.get(url_key)
                    if isinstance(nested, str) and _is_share_url(nested, platform_code):
                        return nested.strip()[:1000]
        for key, child in value.items():
            low = str(key or "").lower()
            if any(token in low for token in ("share", "conversation", "thread", "chat")):
                found = _find_share_url(child, platform_code)
                if found:
                    return found
        for child in value.values():
            found = _find_share_url(child, platform_code)
            if found:
                return found
    elif isinstance(value, list):
        for child in value:
            found = _find_share_url(child, platform_code)
            if found:
                return found
    return ""


def _find_share_url_in_text(text: str, platform_code: str = "") -> str:
    """正文中只把公开分享链接（/share/；豆包 /thread/）当分享链接。"""
    for url in URL_RE.findall(text or ""):
        if _is_share_url(url, platform_code):
            return url[:1000]
    return ""


register_adapter(HTTPChatAdapter)
