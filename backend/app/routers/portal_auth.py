"""前台门户账号体系：登录、会话、品牌范围校验。

设计要点：
- 账号表 portal_users 与后台 admin_users 完全隔离，两套令牌互不通用。
- 会话用 HttpOnly Cookie（ab_portal）而不是 localStorage：前台有 <img src> 之类的
  资源请求（回答截图）没法自己加 Authorization 头，Cookie 才能自动带上。
- 前台账号只读：非 GET 请求一律 403，写操作仍走后台。
- 品牌隔离在 portal_gate 中间件里强制校验：请求里的 brand_id 必须在该账号的
  brand_ids 内；/api/meta、/api/brands、/api/team/overview 这三个聚合接口
  在 handler 里按 portal_brand_ids() 过滤（见 api.py）。

本文件只在 main.py 里注册一次，portal_gate 作为 HTTP 中间件挂在 CORS 之内。
"""

from __future__ import annotations

import contextvars
import re
import secrets
from datetime import timedelta
from types import SimpleNamespace
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models as m
from ..database import get_db
from ..timeutil import now_cn
from .auth_admin import TOKENS as ADMIN_TOKENS, verify_password

PORTAL_COOKIE = "ab_portal"
PORTAL_TTL = timedelta(days=30)
PORTAL_TOKENS: dict[str, dict] = {}  # token -> {"id": int, "exp": datetime}

_PORTAL_USER: contextvars.ContextVar = contextvars.ContextVar("portal_user", default=None)

# 不需要门户登录的 /api 路径
_PUBLIC_EXACT = {
    "/api/health",
    "/api/portal/auth/login",
    "/api/portal/auth/logout",
    "/api/portal/auth/me",
    "/api/records/export",  # 问答 JSON 导出，按需公开
    "/api/articles/export",  # 内容 JSON 导出，按需公开
}
_PUBLIC_PREFIXES = (
    "/api/admin",         # 后台接口，自带 guard 鉴权
    "/api/audit",         # 后台接口，自带 guard 鉴权
    "/api/mcp",           # MCP 令牌鉴权
    "/api/collect-share",  # 分配采集公开分享链接
    "/api/farm",          # Android Helper 设备令牌鉴权
    "/api/share-snapshots",  # 本地分享页快照（公开）
    "/api/uploads",        # 文章图片/缩略图（随机文件名，公开读取）
)

# 不强制携带 brand_id 的接口（内部自行按 portal_brand_ids() 过滤）
_BRAND_FREE = {"/api/meta", "/api/brands", "/api/team/overview"}


def portal_brand_ids() -> Optional[set[str]]:
    """当前请求的门户账号可看品牌集合；None = 不限制（后台管理员或公开接口）。"""
    u = _PORTAL_USER.get()
    if not u:
        return None
    return {str(x) for x in (u.brand_ids or [])}


def current_portal_user():
    return _PORTAL_USER.get()


def _norm_path(request: Request) -> str:
    """剥掉 root_path 前缀（线上以 /geomonitor 部署），与 guard 的处理保持一致。"""
    path = request.url.path
    root = (request.scope.get("root_path") or "").rstrip("/")
    if root and path.startswith(root + "/"):
        path = path[len(root):]
    return path


def _admin_token_ok(request: Request) -> bool:
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not token:
        # <img>/<a> 等标签带不了 Authorization 头，允许 ?t=<后台登录token>（分享页截图下发用）
        token = (request.query_params.get("t") or "").strip()
    info = ADMIN_TOKENS.get(token)
    return bool(info and info["exp"] >= now_cn())


def _token_from_request(request: Request) -> str:
    token = request.cookies.get(PORTAL_COOKIE) or ""
    if token:
        return token
    auth = request.headers.get("Authorization", "")
    if auth.startswith("Bearer "):
        return auth[7:].strip()
    return ""


def _ctx_from_request(request: Request):
    """从内存会话取身份快照（不查库），供中间件做登录与品牌校验。

    快照在登录时写入；停用、改密、改品牌范围、改到期日都会把会话踢掉，
    所以这里用快照不会出现"权限改了但旧会话还在用"的情况。
    """
    token = _token_from_request(request)
    if not token:
        return None
    info = PORTAL_TOKENS.get(token)
    if not info:
        return None
    if info["exp"] < now_cn():
        PORTAL_TOKENS.pop(token, None)
        return None
    exp_at = info.get("expires_at")
    if exp_at and exp_at < now_cn():
        PORTAL_TOKENS.pop(token, None)
        return None
    return SimpleNamespace(
        id=info["id"],
        username=info.get("username", ""),
        display_name=info.get("display_name", ""),
        brand_ids=info.get("brand_ids") or [],
    )


def _resolve_portal(request: Request, db: Session) -> Optional[m.PortalUser]:
    token = _token_from_request(request)
    if not token:
        return None
    info = PORTAL_TOKENS.get(token)
    if not info:
        return None
    if info["exp"] < now_cn():
        PORTAL_TOKENS.pop(token, None)
        return None
    user = db.get(m.PortalUser, info["id"])
    if not user or not user.enabled:
        PORTAL_TOKENS.pop(token, None)
        return None
    if user.expires_at and user.expires_at < now_cn():
        PORTAL_TOKENS.pop(token, None)
        return None
    return user


def portal_me_dict(user: m.PortalUser, db: Session) -> dict:
    ids = [str(x) for x in (user.brand_ids or [])]
    brands = []
    if ids:
        rows = (
            db.query(m.Brand)
            .filter(m.Brand.id.in_(ids), m.Brand.deleted_at.is_(None))
            .order_by(m.Brand.created_at.asc())
            .all()
        )
        brands = [{"id": b.id, "brand_name": b.brand_name} for b in rows]
    return {
        "id": user.id,
        "username": user.username,
        "display_name": user.display_name or user.username,
        "brand_ids": [b["id"] for b in brands],
        "brands": brands,
        "expires_at": user.expires_at.isoformat() if user.expires_at else "",
    }


def _set_cookie(response: Response, request: Request, token: str) -> None:
    proto = (request.headers.get("X-Forwarded-Proto") or "").split(",")[0].strip().lower()
    secure = request.url.scheme == "https" or proto == "https"
    response.set_cookie(
        PORTAL_COOKIE,
        token,
        max_age=int(PORTAL_TTL.total_seconds()),
        httponly=True,
        samesite="lax",
        secure=secure,
        path="/",
    )


# --------------------------------------------------------------------------
# 门户登录接口
# --------------------------------------------------------------------------
portal_router = APIRouter(prefix="/api/portal")


class PortalLogin(BaseModel):
    username: str
    password: str


@portal_router.post("/auth/login")
def portal_login(body: PortalLogin, request: Request, response: Response, db: Session = Depends(get_db)):
    username = (body.username or "").strip()
    user = db.query(m.PortalUser).filter(m.PortalUser.username == username).first()
    if not user or not verify_password(body.password or "", user.password_hash):
        raise HTTPException(401, "用户名或密码错误")
    if not user.enabled:
        raise HTTPException(401, "该账号已被停用")
    if user.expires_at and user.expires_at < now_cn():
        raise HTTPException(401, "该账号已到期，请联系管理员续期")
    token = secrets.token_hex(32)
    PORTAL_TOKENS[token] = {
        "id": user.id,
        "exp": now_cn() + PORTAL_TTL,
        "username": user.username,
        "display_name": user.display_name or user.username,
        "brand_ids": [str(x) for x in (user.brand_ids or [])],
        "expires_at": user.expires_at,
    }
    user.last_login_at = now_cn()
    db.commit()
    _set_cookie(response, request, token)
    return {"ok": True, "user": portal_me_dict(user, db)}


@portal_router.get("/auth/me")
def portal_me(request: Request, db: Session = Depends(get_db)):
    user = _resolve_portal(request, db)
    if not user:
        raise HTTPException(401, "未登录或登录已过期")
    return {"user": portal_me_dict(user, db)}


@portal_router.post("/auth/logout")
def portal_logout(request: Request, response: Response):
    token = _token_from_request(request)
    if token:
        PORTAL_TOKENS.pop(token, None)
    response.delete_cookie(PORTAL_COOKIE, path="/")
    return {"ok": True}


# --------------------------------------------------------------------------
# 中间件：/api/* 的门户登录 + 品牌范围
# --------------------------------------------------------------------------
def _scope_error(request: Request, user, path: str) -> Optional[str]:
    allowed = {str(x) for x in (user.brand_ids or [])}
    if not allowed:
        return "该账号未分配可查看的品牌，请联系管理员"
    # /api/brands/{id}
    mb = re.match(r"^/api/brands/([^/]+)$", path)
    if mb and mb.group(1) not in allowed:
        return "无权查看该品牌的数据"
    bid = (request.query_params.get("brand_id") or "").strip()
    if bid and bid not in allowed:
        return "无权查看该品牌的数据"
    if request.method not in ("GET", "HEAD", "OPTIONS"):
        return "前台账号为只读账号，如需修改请使用后台"
    if not bid and not mb and path not in _BRAND_FREE:
        return "缺少品牌参数 brand_id"
    return None


async def portal_gate(request: Request, call_next):
    path = _norm_path(request)
    if not path.startswith("/api/") or request.method == "OPTIONS":
        return await call_next(request)
    if path in _PUBLIC_EXACT or path.startswith(_PUBLIC_PREFIXES):
        return await call_next(request)
    # 后台管理员：沿用后台自己的 guard 鉴权，这里只放行
    if _admin_token_ok(request):
        return await call_next(request)

    ctx = _ctx_from_request(request)
    if not ctx:
        return JSONResponse({"detail": "未登录或登录已过期"}, status_code=401)
    err = _scope_error(request, ctx, path)
    if err:
        return JSONResponse({"detail": err}, status_code=403)
    _PORTAL_USER.set(ctx)
    return await call_next(request)
