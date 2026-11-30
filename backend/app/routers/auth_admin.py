"""后台管理员账号体系：登录、栏目级权限、管理员管理、受保护的操作日志。

- id=1 固定为超级管理员（初始 admin/admin），拥有全部权限
- 普通管理员按 perms（栏目 key 列表）授权可查看的栏目；「设置」类栏目
  （AI 生文 / 采集设置等）与「操作日志」一样按栏目授权
- 品牌范围由 AdminUser.brand_ids 控制：NULL=全部品牌；[]=无品牌；
  [id...]=指定品牌；超管始终不受限
- 权限在后端强制校验：guard 按 URL 前缀映射栏目，无权限返回 403；
  admin_brand_guard / _brand_or_404 / _brand_check 负责品牌范围；
  前端导航与品牌切换过滤只是展示层
- token 存内存（服务重启后需重新登录），有效期 7 天
"""

from __future__ import annotations

import contextvars
import hashlib
import re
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
    "brand", "prompts", "records", "metricDefs", "collectRuns",
    "styleProfiles", "knowledge", "articles", "products", "issues", "reports", "audit",
    "aigen", "collect", "browser",
]

# URL 前缀 -> 栏目 key（/api/admin 后的部分）
PERM_MAP: list[tuple[str, str]] = [
    ("/prompt-groups", "prompts"),
    ("/prompts", "prompts"),
    ("/prompt-categories", "prompts"),
    ("/query-categories", "prompts"),
    ("/collect-assign", "prompts"),
    ("/brands", "brand"),
    ("/brand-categories", "brand"),
    ("/competitors", "brand"),
    ("/verification-standard", "styleProfiles"),
    ("/article-format", "styleProfiles"),
    ("/metric-defs", "metricDefs"),
    ("/collection-runs", "collectRuns"),
    ("/collect-platforms", "collect"),
    ("/query-options", "articles"),
    ("/articles", "articles"),
    ("/materials", "knowledge"),
    ("/style-profiles", "styleProfiles"),
    ("/product-cards", "products"),
    ("/stores", "products"),
    ("/ai-gen-configs", "aigen"),
    ("/curiosity-questions", "collect"),
    # 分配采集设置专用权限；必须放在宽泛的 /collector -> collect 之前
    ("/farm", "collect"),
    ("/collector/browser", "browser"),
    ("/collector/platforms", "browser"),
    ("/collector/try", "browser"),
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


def admin_brand_ids(admin: m.AdminUser | None) -> set[str] | None:
    """管理员可查看品牌集合；None = 不限制（超管 / 未设置 brand_ids）。

    与前台 PortalUser 不同：后台管理员 brand_ids=NULL 表示全部品牌，
    空列表 [] 表示没有任何品牌。超管始终不限制。
    """
    if admin is None or admin.is_super:
        return None
    raw = getattr(admin, "brand_ids", None)
    if raw is None:
        return None
    return {str(x) for x in raw}


def admin_can_access_brand(admin: m.AdminUser | None, brand_id: str) -> bool:
    ids = admin_brand_ids(admin)
    return ids is None or str(brand_id) in ids


def _path_without_root(request: Request) -> str:
    path = request.url.path
    root = (request.scope.get("root_path") or "").rstrip("/")
    if root and path.startswith(root + "/"):
        path = path[len(root):]
    return path


def _brand_from_request(request: Request) -> str:
    """从查询参数或 /api/brands/{id}、/api/admin/brands/{id} 取 brand_id。"""
    brand_id = (request.query_params.get("brand_id") or "").strip()
    if brand_id:
        return brand_id
    path = _path_without_root(request)
    match = re.match(r"^/api/(?:admin/)?brands/([^/]+)(?:/|$)", path)
    return match.group(1) if match else ""


def _me_dict(a: m.AdminUser) -> dict:
    return {"id": a.id, "username": a.username, "is_super": bool(a.is_super),
            "perms": a.perms or [], "brand_ids": a.brand_ids,
            "enabled": bool(a.enabled)}


def _resolve_token(request: Request, db: Session) -> m.AdminUser:
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not token and (request.url.path.endswith("/share-shot.png")
                      or request.url.path.endswith("/answer-shot.png")
                      or request.url.path.endswith("/share-page")
                      or request.url.path.endswith("/share-page.png")
                      or request.url.path.endswith("/verification-shot")):
        # <img> 标签带不了 Authorization 头：仅截图类路径允许 ?t=<token>
        token = (request.query_params.get("t") or "").strip()
    info = TOKENS.get(token)
    if not info or info["exp"] < now_cn():
        TOKENS.pop(token, None)
        raise HTTPException(401, "未登录或登录已过期")
    admin = db.get(m.AdminUser, info["id"])
    if not admin or not admin.enabled:
        TOKENS.pop(token, None)
        raise HTTPException(401, "账号不存在或已被停用")
    return admin


def resolve_optional_admin(request: Request, db: Session) -> m.AdminUser | None:
    """公开接口用：请求带了有效的管理员 token 就返回该管理员，否则返回 None（不抛错）。

    用途：同一批列表接口既要给前台站点匿名访问（看全部），
    又要给后台按「本人名下」过滤——后台的 fetch 拦截器会自动带 Bearer token。
    """
    auth = request.headers.get("Authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not token:
        return None
    info = TOKENS.get(token)
    if not info or info["exp"] < now_cn():
        TOKENS.pop(token, None)
        return None
    admin = db.get(m.AdminUser, info["id"])
    if not admin or not admin.enabled:
        return None
    return admin


async def resolve_admin_ctx(request: Request, db: Session = Depends(get_db)) -> m.AdminUser | None:
    """公开 /api 接口用：有后台 token 就写入请求上下文，供品牌范围过滤使用。

    必须是 async 依赖：sync 依赖跑在线程池里，contextvar 传不回主上下文。
    """
    admin = resolve_optional_admin(request, db)
    _CURRENT_ADMIN.set(admin)
    return admin


async def admin_brand_guard(request: Request,
                            admin: m.AdminUser | None = Depends(resolve_admin_ctx)) -> None:
    """/api/* 品牌范围守卫：后台管理员只能访问授权品牌。

    覆盖查询参数 brand_id 与 /api/brands/{id} 路径；请求体里的 brand_id
    由各 endpoint 的 _brand_or_404 / _assert_brand_access 兜底。
    """
    if admin is None:
        return
    brand_id = _brand_from_request(request)
    if brand_id and not admin_can_access_brand(admin, brand_id):
        raise HTTPException(403, "当前管理员无权访问该品牌")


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
    # 线上以 root_path（如 /geomonitor）部署，request.url.path 会带上前缀，
    # 直接 startswith("/api/admin…") 永远不匹配 → 权限校验被整体跳过（越权）。
    # 这里先剥掉 root_path 再比对，保证带前缀/不带前缀两种访问方式校验一致。
    root = (request.scope.get("root_path") or "").rstrip("/")
    if root and path.startswith(root + "/"):
        path = path[len(root):]
    # 品牌范围：查询参数或 /api/admin/brands/{id} 路径；请求体由 endpoint 兜底
    brand_id = _brand_from_request(request)
    if brand_id and not admin_can_access_brand(admin, brand_id):
        raise HTTPException(403, "当前管理员无权访问该品牌")
    perms = set(admin.perms or [])
    if path == "/api/audit":
        if "audit" not in perms:
            raise HTTPException(403, "无权查看操作日志")
        return
    # MCP 接入：每个已登录管理员都能管理「自己」的令牌与调用记录；
    # 具体接口内部再按 admin_id 过滤（超管可看全部），因此这里只做登录校验。
    if path == "/api/admin/mcp" or path.startswith("/api/admin/mcp/"):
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
    brand_ids: Optional[list[str]] = None  # None=全部品牌；[]=无品牌
    enabled: bool = True
    remark: str = ""


class ManagerUpdate(BaseModel):
    password: Optional[str] = None
    perms: Optional[list[str]] = None
    brand_ids: Optional[list[str]] = None
    enabled: Optional[bool] = None
    remark: Optional[str] = None


def _clean_perms(perms: list[str] | None) -> list[str]:
    return sorted({p for p in (perms or []) if p in PERM_ALL})


def _clean_brand_ids(db: Session, ids: list[str] | None) -> list[str] | None:
    """校验品牌 ID：None=全部；[]=无品牌；其余去重并校验存在且未删除。"""
    if ids is None:
        return None
    wanted = {str(x).strip() for x in ids if str(x or "").strip()}
    if not wanted:
        return []
    rows = (
        db.query(m.Brand.id)
        .filter(m.Brand.id.in_(wanted), m.Brand.deleted_at.is_(None))
        .all()
    )
    valid = {r[0] for r in rows}
    missing = wanted - valid
    if missing:
        raise HTTPException(422, f"品牌不存在或已删除：{', '.join(sorted(missing))}")
    return sorted(valid)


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
        brand_ids=_clean_brand_ids(db, payload.brand_ids),
        enabled=payload.enabled,
        remark=payload.remark or "",
    )
    db.add(a)
    _log(db, "新建管理员", "admin_user", username,
         {"perms": a.perms, "brand_ids": a.brand_ids, "enabled": a.enabled})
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
    if "brand_ids" in payload.model_fields_set:
        a.brand_ids = _clean_brand_ids(db, payload.brand_ids)
        changed["brand_ids"] = a.brand_ids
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
    # 连带清理该管理员的 MCP 令牌，避免留下无法追溯的孤儿令牌
    db.query(m.McpToken).filter(m.McpToken.admin_id == admin_id).delete()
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
