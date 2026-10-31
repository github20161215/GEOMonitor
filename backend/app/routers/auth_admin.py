"""后台管理员账号体系：登录、栏目级权限、管理员管理、受保护的操作日志。

- id=1 固定为超级管理员，拥有全部权限
- 密码使用 bcrypt。历史静态盐 sha256（`answerbit:` 前缀）仍可校验，登录成功后升级
- DEBUG/dev 空库才种入 admin/admin；生产环境生成随机初始密码并只打印一次，
  且拒绝 admin/admin。已有默认口令会在启动时重置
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

import bcrypt
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from typing import Optional

from .. import models as m
from ..config import is_dev_mode
from ..database import get_db

SUPER_ADMIN_ID = 1
TOKEN_TTL = timedelta(days=7)
DEFAULT_ADMIN_USERNAME = "admin"
DEFAULT_ADMIN_PASSWORD = "admin"
_BCRYPT_ROUNDS = 12
_INITIAL_PASSWORD_MARK = "INITIAL_ADMIN_PASSWORD="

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


def _legacy_password_hash(pw: str) -> str:
    """历史静态盐：sha256("answerbit:" + password)，64 位十六进制。"""
    return hashlib.sha256(f"answerbit:{pw}".encode("utf-8")).hexdigest()


def _is_bcrypt_hash(pw_hash: str) -> bool:
    return pw_hash.startswith(("$2a$", "$2b$", "$2y$"))


def _is_legacy_hash(pw_hash: str) -> bool:
    return len(pw_hash) == 64 and all(c in "0123456789abcdefABCDEF" for c in pw_hash)


def hash_password(pw: str) -> str:
    digest = bcrypt.hashpw(pw.encode("utf-8"), bcrypt.gensalt(rounds=_BCRYPT_ROUNDS))
    return digest.decode("utf-8")


def verify_password(pw: str, pw_hash: str) -> bool:
    """校验 bcrypt；无法识别时回退到历史 sha256，便于旧库迁移。"""
    if not pw or not pw_hash:
        return False
    if _is_bcrypt_hash(pw_hash):
        try:
            return bcrypt.checkpw(pw.encode("utf-8"), pw_hash.encode("utf-8"))
        except (ValueError, TypeError):
            return False
    if _is_legacy_hash(pw_hash):
        return secrets.compare_digest(_legacy_password_hash(pw), pw_hash.lower())
    return False


def _password_needs_rehash(pw_hash: str) -> bool:
    return not _is_bcrypt_hash(pw_hash or "")


def _is_obvious_default(username: str, password: str) -> bool:
    return username.strip() == DEFAULT_ADMIN_USERNAME and password == DEFAULT_ADMIN_PASSWORD


def _reject_obvious_default(username: str, password: str) -> None:
    if is_dev_mode() or not _is_obvious_default(username, password):
        return
    raise HTTPException(
        401,
        "生产环境已禁用默认口令 admin/admin，请使用启动日志中下发的初始密码",
    )


def _announce_initial_password(password: str, *, rotated: bool) -> None:
    action = "检测到默认口令 admin/admin，已重置" if rotated else "已创建超级管理员 admin"
    print(
        f"[auth] {action}。密码仅显示一次，请立即保存: {_INITIAL_PASSWORD_MARK}{password}",
        flush=True,
    )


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


def _add_super_admin(db: Session, password: str) -> None:
    db.add(m.AdminUser(
        id=SUPER_ADMIN_ID,
        username=DEFAULT_ADMIN_USERNAME,
        password_hash=hash_password(password),
        is_super=True,
        perms=list(PERM_ALL),
        enabled=True,
        remark="内置超级管理员",
    ))


def ensure_super_admin(db: Session) -> None:
    """空库种入 id=1 超级管理员。

    DEBUG/dev：口令为 admin/admin，方便本地登录。
    其他环境：随机初始密码，只在本次启动日志打印一次。若已有 admin 仍是
    默认口令（含历史 sha256），则重置并同样只打印一次。
    """
    if db.query(m.AdminUser).count() == 0:
        if is_dev_mode():
            _add_super_admin(db, DEFAULT_ADMIN_PASSWORD)
            try:
                db.commit()
            except IntegrityError:
                db.rollback()
                return
            print(
                "[auth] 已创建超级管理员 admin/admin（仅 DEBUG/dev；生产环境不会使用该默认口令）",
                flush=True,
            )
            return
        password = secrets.token_urlsafe(18)
        _add_super_admin(db, password)
        try:
            db.commit()
        except IntegrityError:
            db.rollback()
            print("[auth] 超级管理员已由其他进程创建，请查看先启动的进程日志", flush=True)
            return
        _announce_initial_password(password, rotated=False)
        return

    if is_dev_mode():
        return
    admin = (
        db.query(m.AdminUser)
        .filter(m.AdminUser.username == DEFAULT_ADMIN_USERNAME)
        .order_by(m.AdminUser.id)
        .first()
    )
    if not admin or not verify_password(DEFAULT_ADMIN_PASSWORD, admin.password_hash or ""):
        return
    old_hash = admin.password_hash
    password = secrets.token_urlsafe(18)
    new_hash = hash_password(password)
    rows = (
        db.query(m.AdminUser)
        .filter(m.AdminUser.id == admin.id, m.AdminUser.password_hash == old_hash)
        .update({m.AdminUser.password_hash: new_hash}, synchronize_session=False)
    )
    db.commit()
    db.expire_all()
    if not rows:
        print("[auth] 默认口令已由其他进程重置，请查看先启动的进程日志", flush=True)
        return
    _announce_initial_password(password, rotated=True)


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
    if not a or not verify_password(body.password, a.password_hash or ""):
        raise HTTPException(401, "用户名或密码错误")
    if not a.enabled:
        raise HTTPException(401, "该账号已被停用")
    _reject_obvious_default(a.username, body.password)
    if _password_needs_rehash(a.password_hash or ""):
        a.password_hash = hash_password(body.password)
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
