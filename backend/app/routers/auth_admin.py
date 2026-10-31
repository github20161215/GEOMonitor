"""后台管理员账号体系：登录、栏目级权限、管理员管理、受保护的操作日志。

- id=1 固定为超级管理员（初始 admin/admin），拥有全部权限
- 普通管理员按 perms（栏目 key 列表）授权可查看的栏目；「设置」类栏目
  （AI 生文 / 采集设置 / 品牌评价设置等）与「操作日志」一样按栏目授权
- 权限在后端强制校验：guard 按 URL 前缀映射栏目，无权限返回 403；
  前端导航过滤只是展示层
- token 存内存（服务重启后需重新登录），有效期 7 天
"""

from __future__ import annotations

import contextvars
import hashlib
import secrets
from datetime import datetime, timedelta
from app.timeutil import now_cn

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.orm import Session
from typing import Optional

from .. import models as m
from ..database import get_db

SUPER_ADMIN_ID = 1
TOKEN_TTL = timedelta(days=7)

# 可授权的栏目 key（对齐前端导航 data-view）。managers 仅超管，不在此列。
PERM_ALL = [
    "overview", "brand", "prompts", "records", "styleProfiles",
    "knowledge", "articles", "products", "issues", "reports", "audit",
    "aigen", "collect", "sentiment", "browser",
]

# URL 前缀 -> 栏目 key（/api/admin 后的部分）
PERM_MAP: list[tuple[str, str]] = [
    ("/prompt-groups", "prompts"),
    ("/prompts", "prompts"),
    ("/collect-assign", "prompts"),
    ("/brands", "brand"),
    ("/competitors", "brand"),
    ("/verification-standard", "brand"),
    ("/collect-platforms", "collect"),
    ("/query-options", "articles"),
    ("/articles", "articles"),
    ("/materials", "knowledge"),
    ("/style-profiles", "styleProfiles"),
    ("/product-cards", "products"),
    ("/stores", "products"),
    ("/ai-gen-configs", "aigen"),
    ("/sentiment-config", "sentiment"),
    ("/curiosity-questions", "collect"),
    ("/collector", "collect"),
    ("/reports", "reports"),
    ("/issues", "issues"),
    ("/managers", "__super__"),
]

_CURRENT_ADMIN = contextvars.ContextVar("current_admin", default=None)
TOKENS: dict[str, dict] = {}  # token -> {"id": int, "exp": datetime}


def hash_password(pw: str) -> str:
    return hashlib.sha256(f"answerbit:{pw}".encode("utf-8")).hexdigest()


def verify_password(pw: str, pw_hash: str) -> bool:
    return hash_password(pw) == pw_hash


def get_current_admin() -> m.AdminUser | None:
    return _CURRENT_ADMIN.get()


def _me_dict(a: m.AdminUser) -> dict:
    return {"id": a.id, "username": a.username, "is_super": bool(a.is_super),
            "perms": a.perms or [], "enabled": bool(a.enabled)}


def _resolve_token(request: Request, db: Session) -> m.AdminUser:
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    info = TOKENS.get(token)
    if not info or info["exp"] < now_cn():
        TOKENS.pop(token, None)
        raise HTTPException(401, "未登录或登录已过期")
    admin = db.get(m.AdminUser, info["id"])
    if not admin or not admin.enabled:
        TOKENS.pop(token, None)
        raise HTTPException(401, "账号不存在或已被停用")
    return admin


async def guard(request: Request, db: Session = Depends(get_db)) -> None:
    """栏目级权限守卫：挂在 /api/admin 路由与 /api/audit 上。

    注意：必须是 async 依赖。sync 依赖跑在线程池的 context 副本里，
    set 的 contextvar 传不回主 context，后续 sync 端点就取不到当前管理员。
    """
    admin = _resolve_token(request, db)
    _CURRENT_ADMIN.set(admin)
    if admin.is_super:
        return
    path = request.url.path
    perms = set(admin.perms or [])
    if path == "/api/audit":
        if "audit" not in perms:
            raise HTTPException(403, "无权查看操作日志")
        return
    for prefix, perm in PERM_MAP:
        if path.startswith("/api/admin" + prefix):
            if perm == "__super__" or perm not in perms:
                raise HTTPException(403, "无权访问该栏目")
            return
    # 未映射到栏目的通用接口（如 meta）放行


async def super_guard(request: Request, db: Session = Depends(get_db)) -> None:
    await guard(request, db)
    admin = get_current_admin()
    if not admin or not admin.is_super:
        raise HTTPException(403, "仅超级管理员可操作")


def require_perm(perm: str):
    """栏目权限依赖，给不在 /api/admin 前缀下的写接口用。

    guard 的 PERM_MAP 只匹配 /api/admin*，套不到 /api/articles 这类路径。
    这里复用同一套 token（_resolve_token）和 PERM_ALL 栏目 key：
    未登录、过期、停用 → 401；已登录但非超管且没有该栏目 → 403。
    必须是 async，理由同 guard（contextvar 要留在主 context）。
    """
    if perm not in PERM_ALL:
        raise ValueError(f"unknown perm: {perm}")

    async def _dep(request: Request, db: Session = Depends(get_db)) -> None:
        admin = _resolve_token(request, db)
        _CURRENT_ADMIN.set(admin)
        if admin.is_super:
            return
        if perm not in set(admin.perms or []):
            raise HTTPException(403, "无权访问该栏目")

    return _dep


def ensure_super_admin(db: Session) -> None:
    """管理员表为空时种入 id=1 超级管理员 admin/admin。"""
    if db.query(m.AdminUser).count() == 0:
        db.add(m.AdminUser(
            id=SUPER_ADMIN_ID,
            username="admin",
            password_hash=hash_password("admin"),
            is_super=True,
            perms=list(PERM_ALL),
            enabled=True,
            remark="内置超级管理员",
        ))
        db.commit()
        print("[auth] 已创建超级管理员 admin/admin（请尽快修改密码）")


def _log(db: Session, action: str, target_type: str, target_id: str, detail: dict | None = None):
    admin = get_current_admin()
    d = detail or {}
    db.add(m.AuditLog(
        team_id="",
        user_name=admin.username if admin else "system",
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        # 管理员类对象的名称就是用户名，便于日志里直接看懂
        target_name=(d.get("username") or str(target_id))[:300],
        detail=d,
        ip="admin-console",
        created_at=now_cn(),
    ))


# --------------------------------------------------------------------------
# 登录 / 当前用户 / 登出
# --------------------------------------------------------------------------
auth_router = APIRouter(prefix="/api/admin/auth")


class LoginBody(BaseModel):
    username: str
    password: str


@auth_router.post("/login")
def login(body: LoginBody, db: Session = Depends(get_db)):
    a = db.query(m.AdminUser).filter(m.AdminUser.username == body.username.strip()).first()
    if not a or not verify_password(body.password, a.password_hash):
        raise HTTPException(401, "用户名或密码错误")
    if not a.enabled:
        raise HTTPException(401, "该账号已被停用")
    token = secrets.token_hex(32)
    TOKENS[token] = {"id": a.id, "exp": now_cn() + TOKEN_TTL}
    a.last_login_at = now_cn()
    _CURRENT_ADMIN.set(a)  # 登录接口不经过 guard，手动设置以便日志记录真实操作人
    _log(db, "管理员登录", "admin_user", str(a.id), {"username": a.username})
    db.commit()
    return {"token": token, "me": _me_dict(a)}


@auth_router.get("/me")
def me(request: Request, db: Session = Depends(get_db)):
    admin = _resolve_token(request, db)
    return _me_dict(admin)

@auth_router.post("/logout")
def logout(request: Request, db: Session = Depends(get_db)):
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    TOKENS.pop(token, None)
    return {"ok": True}


# --------------------------------------------------------------------------
# 管理员管理（仅超级管理员）
# --------------------------------------------------------------------------
managers_router = APIRouter(prefix="/api/admin/managers", dependencies=[Depends(super_guard)])


class ManagerCreate(BaseModel):
    username: str
    password: str
    perms: list[str] = []
    enabled: bool = True
    remark: str = ""


class ManagerUpdate(BaseModel):
    password: Optional[str] = None
    perms: Optional[list[str]] = None
    enabled: Optional[bool] = None
    remark: Optional[str] = None


def _clean_perms(perms: list[str] | None) -> list[str]:
    return sorted({p for p in (perms or []) if p in PERM_ALL})


@managers_router.get("")
def list_managers(db: Session = Depends(get_db)):
    items = db.query(m.AdminUser).order_by(m.AdminUser.id).all()
    out = []
    for a in items:
        d = _me_dict(a)
        d.update(remark=a.remark or "",
                 last_login_at=a.last_login_at.isoformat() if a.last_login_at else "",
                 created_at=a.created_at.isoformat() if a.created_at else "")
        out.append(d)
    return {"list": out}


@managers_router.post("")
def create_manager(payload: ManagerCreate, db: Session = Depends(get_db)):
    username = payload.username.strip()
    if not username or not payload.password:
        raise HTTPException(422, "用户名和密码不能为空")
    if db.query(m.AdminUser).filter(m.AdminUser.username == username).first():
        raise HTTPException(409, f"用户名 {username} 已存在")
    a = m.AdminUser(
        username=username,
        password_hash=hash_password(payload.password),
        is_super=False,
        perms=_clean_perms(payload.perms),
        enabled=payload.enabled,
        remark=payload.remark or "",
    )
    db.add(a)
    _log(db, "新建管理员", "admin_user", username,
         {"perms": a.perms, "enabled": a.enabled})
    db.commit()
    return {"ok": True, "id": a.id}


@managers_router.put("/{admin_id}")
def update_manager(admin_id: int, payload: ManagerUpdate, db: Session = Depends(get_db)):
    a = db.get(m.AdminUser, admin_id)
    if not a:
        raise HTTPException(404, "管理员不存在")
    if admin_id == SUPER_ADMIN_ID:
        raise HTTPException(403, "超级管理员账号不可修改")
    changed = {}
    if payload.password:
        a.password_hash = hash_password(payload.password)
        changed["password"] = True
    if payload.perms is not None:
        a.perms = _clean_perms(payload.perms)
        changed["perms"] = a.perms
    if payload.enabled is not None:
        admin = get_current_admin()
        if not payload.enabled and admin and admin.id == admin_id:
            raise HTTPException(403, "不能停用自己的账号")
        a.enabled = payload.enabled
        changed["enabled"] = payload.enabled
    if payload.remark is not None:
        a.remark = payload.remark
        changed["remark"] = payload.remark
    _log(db, "编辑管理员", "admin_user", a.username, {"changed": changed})
    db.commit()
    return {"ok": True}


@managers_router.delete("/{admin_id}")
def delete_manager(admin_id: int, db: Session = Depends(get_db)):
    a = db.get(m.AdminUser, admin_id)
    if not a:
        raise HTTPException(404, "管理员不存在")
    if admin_id == SUPER_ADMIN_ID:
        raise HTTPException(403, "超级管理员不可删除")
    admin = get_current_admin()
    if admin and admin.id == admin_id:
        raise HTTPException(403, "不能删除自己的账号")
    db.delete(a)
    _log(db, "删除管理员", "admin_user", a.username, {})
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 操作日志（受 audit 栏目权限保护；先于 api 路由注册以覆盖旧的无鉴权版本）
# --------------------------------------------------------------------------
audit_router = APIRouter(prefix="/api", dependencies=[Depends(guard)])


@audit_router.get("/audit")
def protected_audit(db: Session = Depends(get_db)):
    items = db.query(m.AuditLog).order_by(m.AuditLog.created_at.desc()).limit(50).all()
    return {"list": [
        {c.name: getattr(x, c.name) for c in x.__table__.columns} for x in items
    ]}
