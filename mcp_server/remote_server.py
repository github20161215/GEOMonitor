"""Standalone remote MCP service using Streamable HTTP."""

from __future__ import annotations

import hashlib
import time

import requests
from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

from .answerbit_mcp import BASE_URL, REQUEST_TOKEN, mcp

_TOKEN_CACHE: dict[str, float] = {}
_TOKEN_CACHE_SECS = 30


def _request_token(scope: Scope) -> str:
    headers = Headers(scope=scope)
    auth = headers.get("authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (headers.get("x-mcp-token") or "").strip()


def _check_token(raw: str) -> tuple[bool, int, str]:
    digest = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    now = time.monotonic()
    cached_until = _TOKEN_CACHE.get(digest, 0)
    if cached_until > now:
        return True, 200, ""
    try:
        response = requests.get(
            f"{BASE_URL}/api/mcp/auth-check",
            headers={"Authorization": f"Bearer {raw}", "Accept": "application/json"},
            timeout=10,
        )
    except requests.RequestException:
        return False, 503, "MCP 鉴权服务暂时不可用"
    if response.status_code == 200:
        _TOKEN_CACHE[digest] = now + _TOKEN_CACHE_SECS
        return True, 200, ""
    _TOKEN_CACHE.pop(digest, None)
    if response.status_code == 401:
        return False, 401, "MCP 令牌无效、停用或已过期"
    return False, 503, f"MCP 鉴权服务异常（HTTP {response.status_code}）"


async def _json_response(
    scope: Scope, receive: Receive, send: Send, status: int, body: dict,
) -> None:
    headers = {"WWW-Authenticate": "Bearer"} if status == 401 else None
    await JSONResponse(body, status_code=status, headers=headers)(scope, receive, send)


class RemoteMcpTokenMiddleware:
    """Authenticate MCP requests against the existing AnswerBit MCP tokens."""

    def __init__(self, app: ASGIApp):
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope.get("path", "").rstrip("/") == "/health":
            await _json_response(scope, receive, send, 200, {"ok": True, "service": "answerbit-mcp"})
            return
        raw = _request_token(scope)
        if not raw:
            await _json_response(
                scope, receive, send, 401,
                {"detail": "缺少 MCP 令牌：请使用 Authorization: Bearer <token>"},
            )
            return
        valid, status, detail = _check_token(raw)
        if not valid:
            await _json_response(scope, receive, send, status, {"detail": detail})
            return
        reset = REQUEST_TOKEN.set(raw)
        try:
            await self.app(scope, receive, send)
        finally:
            REQUEST_TOKEN.reset(reset)


app = RemoteMcpTokenMiddleware(mcp.streamable_http_app())
