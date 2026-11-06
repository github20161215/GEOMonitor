"""网络层生成状态捕获。

为什么需要（2026-11-06 DeepSeek 截断事故）
----------------------------------------
DOM 轮询只能看到「渲染结果」：思考区、虚拟列表、流式停顿都会让「正文 2.5 秒不变」
不等于「生成结束」。平台自己的完成接口（SSE）结束时，才是真正的完成信号。

设计约束（Playwright 1.64.1 / patchright 1.64.3 实测校验）
--------------------------------------------------------
- **事件回调里绝不调用 `response.finished()` / `response.body()`**：
  `requestfinished` 事件在 `response._finished_future` 置位之前派发，回调里等它会死锁。
  回调只记录对象/置标志，读取放在主轮询循环（`poll()`）里。
- **SSE body 不保证可读**：Chromium 可能不保留 `text/event-stream` 的响应体，
  `Network.getResponseBody` 可能返回空或报错。因此「完成判定」以请求生命周期为准，
  body 解析只是增强，失败不影响采集。
- 回调异常会被 Playwright 暂存并在下一次 API 调用时抛出，所以每个回调都必须自己
  捕获全部异常。
- 监听器在 `ask()` 结束时通过 `stop()` 移除，避免跨提问累积。
"""

from __future__ import annotations

import re
import time

MAX_BODY_BYTES = 5 * 1024 * 1024   # 单条流最多保留 5MB
MAX_STREAMS = 3                    # 只保留最近 3 条命中流


def _short(text: str, limit: int = 160) -> str:
    text = (text or "").replace("\n", " ")
    return text[:limit]


# cp1252 在 0x80–0x9F 区间的特殊字符：双重编码时最容易出现的特征
_CP1252_HINTS = set(
    "€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ"
) | {chr(c) for c in range(0xC0, 0x100)}


def _reverse_windows_1252(text: str) -> bytes | None:
    """把 Chromium 按 windows-1252 解码后的字符串还原成原始字节。

    Python 的 cp1252 编解码器会拒绝 0x81/0x8D/0x8F/0x90/0x9D 这几个未定义字节，
    但 Chromium 会把它们解码成对应的 C1 控制字符。这里对未定义字节回退到
    ord(ch)（<=0xFF），否则视为真正的 Unicode 文本（不是双重编码）。
    """
    out = bytearray()
    for ch in text:
        try:
            out.extend(ch.encode("cp1252"))
        except UnicodeEncodeError:
            code = ord(ch)
            if code <= 0xFF:
                out.append(code)
            else:
                return None
    return bytes(out)


def _repair_encoding(data: bytes, content_type: str) -> bytes:
    """修复「CDP 按 windows-1252/latin-1 解码后再编码成 UTF-8」的双重编码。

    Chromium 的 Network.getResponseBody 在响应头没写 charset 时会按
    windows-1252 解码文本，Playwright 再把该字符串编码成 UTF-8 返回；
    中文 SSE 就会变成 `ç¬¬ä¸€æ®µ` 这种双重编码。只在没有 charset 且能安全回环时修复：
    真正的中文无法编码到 cp1252，所以回环失败会原样返回。

    2026-11-06 扩展：豆包/元宝的 SSE 里会出现 `•`（0x95）和未定义的
    C1 字节（0x81 等），旧实现用 `text.encode("cp1252")` 会整体失败、放弃修复，
    导致正文整段乱码。改为逐字符回环，未定义字节按 ord 还原。
    """
    low = (content_type or "").lower()
    # Connect/gRPC 流是「5 字节帧头 + JSON」的二进制格式，不能按文本做编码回环。
    if "connect+json" in low or "grpc" in low:
        return data
    if not data or "charset=" in low:
        return data
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if not any(ch in _CP1252_HINTS for ch in text):
        return data
    raw = _reverse_windows_1252(text)
    if raw is None:
        return data
    try:
        fixed = raw.decode("utf-8")
    except UnicodeDecodeError:
        return data
    if not fixed or fixed == text:
        return data
    return fixed.encode("utf-8")


class StreamCapture:
    """监听页面网络请求，判断某个平台的完成接口是否结束。

    patterns 支持两种写法：
      - 普通字符串：URL 子串匹配（忽略大小写），如 "/api/v0/chat/completion"
      - "re:..."：Python 正则，如 "re:/api/v0/chat/(completion|resume_stream)"
    """

    def __init__(self, page, patterns):
        self.page = page
        raw = patterns if isinstance(patterns, (list, tuple)) else [patterns]
        self.patterns = [p.strip() for p in raw if isinstance(p, str) and p.strip()]
        self._subs: list[str] = []
        self._regexes: list[re.Pattern] = []
        for p in self.patterns:
            if p.startswith("re:"):
                try:
                    self._regexes.append(re.compile(p[3:]))
                except re.error:
                    continue
            else:
                self._subs.append(p.lower())
        self._matches: list[dict] = []
        self._seq = 0
        self._attached = False
        self._on_response = self._handle_response
        self._on_finished = self._handle_request_finished
        self._on_failed = self._handle_request_failed

    # ---- 生命周期 ----
    def start(self) -> bool:
        if self._attached or not self.patterns:
            return False
        self.page.on("response", self._on_response)
        self.page.on("requestfinished", self._on_finished)
        self.page.on("requestfailed", self._on_failed)
        self._attached = True
        return True

    def stop(self) -> None:
        if not self._attached:
            return
        for event, handler in (
            ("response", self._on_response),
            ("requestfinished", self._on_finished),
            ("requestfailed", self._on_failed),
        ):
            try:
                self.page.remove_listener(event, handler)
            except Exception:  # noqa: BLE001
                pass
        self._attached = False

    def matches(self, url: str) -> bool:
        low = (url or "").lower()
        if any(s in low for s in self._subs):
            return True
        return any(r.search(url or "") for r in self._regexes)

    # ---- 事件回调：只记录，不做阻塞 IO ----
    def _handle_response(self, response) -> None:
        try:
            url = response.url or ""
            if not self.matches(url):
                return
            headers = response.headers or {}
            ctype = (headers.get("content-type") or "").lower()
            try:
                method = (response.request.method or "").upper()
            except Exception:  # noqa: BLE001
                method = ""
            self._matches.append({
                "seq": self._seq,
                "url": url,
                "response": response,
                "request": None,
                "method": method,
                "status": int(response.status or 0),
                "content_type": ctype,
                "started_at": time.time(),
                "finished_at": None,
                "failed": False,
                "failure": "",
                "body": None,
                "body_read": False,
                "body_error": "",
            })
            self._seq += 1
            self._trim()
        except Exception:  # noqa: BLE001
            pass

    def _handle_request_finished(self, request) -> None:
        try:
            url = request.url or ""
            if not self.matches(url):
                return
            item = self._find(url, unfinished_only=True)
            if item is None:
                item = self._append_request(request)
            item["request"] = request
            item["finished_at"] = time.time()
        except Exception:  # noqa: BLE001
            pass

    def _handle_request_failed(self, request) -> None:
        try:
            url = request.url or ""
            if not self.matches(url):
                return
            item = self._find(url, unfinished_only=True) or self._append_request(request)
            item["request"] = request
            item["finished_at"] = time.time()
            item["failed"] = True
            try:
                failure = request.failure
                item["failure"] = _short(str(failure or "requestfailed"))
            except Exception:  # noqa: BLE001
                item["failure"] = "requestfailed"
        except Exception:  # noqa: BLE001
            pass

    def _append_request(self, request) -> dict:
        try:
            method = (request.method or "").upper()
        except Exception:  # noqa: BLE001
            method = ""
        item = {
            "seq": self._seq,
            "url": request.url or "",
            "response": None,
            "request": request,
            "method": method,
            "status": 0,
            "content_type": "",
            "started_at": time.time(),
            "finished_at": None,
            "failed": False,
            "failure": "",
            "body": None,
            "body_read": False,
            "body_error": "",
        }
        self._matches.append(item)
        self._seq += 1
        self._trim()
        return item

    def _find(self, url: str, unfinished_only: bool = False) -> dict | None:
        for item in reversed(self._matches):
            if item["url"] != url:
                continue
            if unfinished_only and item["finished_at"] is not None:
                continue
            return item
        return None

    def _trim(self) -> None:
        while len(self._matches) > MAX_STREAMS:
            self._matches.pop(0)

    # ---- 主轮询（在采集线程调用）----
    def poll(self) -> dict:
        """返回当前捕获状态；不阻塞、不做 IO。"""
        latest = self._matches[-1] if self._matches else None
        terminal = None
        for item in reversed(self._matches):
            if self._is_terminal(item):
                terminal = item
                break
        in_flight = False
        for item in self._matches:
            if item["finished_at"] is not None or item["failed"]:
                continue
            method = (item.get("method") or "").upper()
            if method and method != "POST":
                continue  # 排除 OPTIONS 预检等非生成请求
            ctype = item.get("content_type") or ""
            if ctype and not any(k in ctype for k in
                                 ("event-stream", "json", "connect", "grpc")):
                continue
            in_flight = True
            break
        return {
            "matched": len(self._matches),
            "started": bool(self._matches),
            "in_flight": in_flight,
            "finished": any(m["finished_at"] is not None for m in self._matches),
            "failed": bool(self._matches) and all(m["failed"] for m in self._matches),
            "terminal": bool(terminal),
            "latest": self._summary(latest) if latest else None,
            "terminal_item": terminal,
        }

    @staticmethod
    def _is_terminal(item: dict) -> bool:
        if not item or item["finished_at"] is None or item["failed"]:
            return False
        method = (item.get("method") or "").upper()
        if method and method != "POST":
            return False  # 排除 CORS 预检等非生成请求
        status = int(item.get("status") or 0)
        ctype = item.get("content_type") or ""
        if status:
            if not (200 <= status < 300) or status == 204:
                return False
            return ("event-stream" in ctype) or ("json" in ctype) or bool(item.get("body"))
        # 状态未知（只收到 requestfinished）：必须有明确的流式/JSON 头
        return ("event-stream" in ctype) or ("json" in ctype)

    def read_bodies(self) -> None:
        """读取已完成流的正文（尽力而为）。只在主轮询循环调用。"""
        for item in self._matches:
            if item["body_read"] or item["finished_at"] is None or item["failed"]:
                continue
            item["body_read"] = True
            try:
                resp = item.get("response")
                if resp is None and item.get("request") is not None:
                    resp = item["request"].response
                if resp is None:
                    continue
                data = resp.body()
                if not item["content_type"]:
                    try:
                        item["content_type"] = (resp.headers.get("content-type") or "").lower()
                    except Exception:  # noqa: BLE001
                        pass
                data = _repair_encoding(data or b"", item["content_type"])
                item["body"] = data[:MAX_BODY_BYTES]
                if not item["status"]:
                    try:
                        item["status"] = int(resp.status or 0)
                    except Exception:  # noqa: BLE001
                        pass
            except Exception as exc:  # noqa: BLE001
                item["body_error"] = _short(str(exc), 200)

    def latest_body(self) -> tuple[bytes, dict]:
        """取最近一条已完成流的 (body, summary)，没有则返回 (b"", {})。"""
        for item in reversed(self._matches):
            if item["body"]:
                return item["body"], self._summary(item)
        return b"", {}

    @staticmethod
    def _summary(item: dict) -> dict:
        if not item:
            return {}
        return {
            "seq": item.get("seq"),
            "url": item.get("url"),
            "method": item.get("method"),
            "status": item.get("status"),
            "content_type": item.get("content_type"),
            "failed": item.get("failed"),
            "failure": item.get("failure"),
            "body_bytes": len(item.get("body") or b""),
            "body_error": item.get("body_error"),
            "started_at": item.get("started_at"),
            "finished_at": item.get("finished_at"),
        }

    def summaries(self) -> list[dict]:
        return [self._summary(m) for m in self._matches]
