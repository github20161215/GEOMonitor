"""前台用户管理（仅超级管理员）：portal_users 的增删改查。

账号只能登录前台 /app，只读，并按 brand_ids 隔离数据。
"""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models as m
from ..database import get_db
from ..timeutil import now_cn
from .auth_admin import _log, hash_password, super_guard
from .portal_auth import PORTAL_TOKENS

router = APIRouter(prefix="/api/admin/portal-users", dependencies=[Depends(super_guard)])


class PortalUserCreate(BaseModel):
    username: str
    password: str
    display_name: str = ""
    brand_ids: list[str] = []
    enabled: bool = True
    expires_at: str = ""  # YYYY-MM-DD，空 = 长期有效
    remark: str = ""


class PortalUserUpdate(BaseModel):
    password: Optional[str] = None
    display_name: Optional[str] = None
    brand_ids: Optional[list[str]] = None
    enabled: Optional[bool] = None
    expires_at: Optional[str] = None
    remark: Optional[str] = None


def _parse_expires(value: str) -> Optional[datetime]:
    s = (value or "").strip()
    if not s:
        return None
    try:
        return datetime.strptime(s[:10], "%Y-%m-%d")
    except ValueError:
        raise HTTPException(422, "到期日格式应为 YYYY-MM-DD")


def _clean_brand_ids(db: Session, ids: list[str] | None) -> list[str]:
    """只保留库里真实存在、未删除的品牌，顺序按品牌创建时间。"""
    want = {str(x) for x in (ids or [])}
    if not want:
        return []
    rows = (
        db.query(m.Brand.id)
        .filter(m.Brand.id.in_(want), m.Brand.deleted_at.is_(None))
        .order_by(m.Brand.created_at.asc())
        .all()
    )
    return [r[0] for r in rows]


def _row(db: Session, u: m.PortalUser) -> dict:
    ids = [str(x) for x in (u.brand_ids or [])]
    brands = []
    if ids:
        rows = (
            db.query(m.Brand.id, m.Brand.brand_name)
            .filter(m.Brand.id.in_(ids), m.Brand.deleted_at.is_(None))
            .order_by(m.Brand.created_at.asc())
            .all()
        )
        brands = [{"id": r[0], "brand_name": r[1]} for r in rows]
    return {
        "id": u.id,
        "username": u.username,
        "display_name": u.display_name or "",
        "brand_ids": [b["id"] for b in brands],
        "brands": brands,
        "enabled": bool(u.enabled),
        "expires_at": u.expires_at.strftime("%Y-%m-%d") if u.expires_at else "",
        "expired": bool(u.expires_at and u.expires_at < now_cn()),
        "remark": u.remark or "",
        "last_login_at": u.last_login_at.isoformat() if u.last_login_at else "",
        "created_at": u.created_at.isoformat() if u.created_at else "",
    }


@router.get("")
def list_portal_users(db: Session = Depends(get_db)):
    items = db.query(m.PortalUser).order_by(m.PortalUser.id).all()
    return {"list": [_row(db, u) for u in items]}


@router.post("")
def create_portal_user(payload: PortalUserCreate, db: Session = Depends(get_db)):
    username = (payload.username or "").strip()
    if not username or not (payload.password or ""):
        raise HTTPException(422, "用户名和密码不能为空")
    if db.query(m.PortalUser).filter(m.PortalUser.username == username).first():
        raise HTTPException(409, f"用户名 {username} 已存在")
    u = m.PortalUser(
        username=username,
        password_hash=hash_password(payload.password),
        display_name=(payload.display_name or "").strip(),
        brand_ids=_clean_brand_ids(db, payload.brand_ids),
        enabled=payload.enabled,
        expires_at=_parse_expires(payload.expires_at),
        remark=(payload.remark or "").strip(),
    )
    db.add(u)
    db.flush()
    _log(db, "新建前台用户", "portal_user", str(u.id),
         {"username": u.username, "brand_ids": u.brand_ids, "enabled": u.enabled})
    db.commit()
    return {"ok": True, "id": u.id}


@router.put("/{user_id}")
def update_portal_user(user_id: int, payload: PortalUserUpdate, db: Session = Depends(get_db)):
    u = db.get(m.PortalUser, user_id)
    if not u:
        raise HTTPException(404, "用户不存在")
    changed: dict = {}
    if payload.password:
        u.password_hash = hash_password(payload.password)
        changed["password"] = True
    if payload.display_name is not None:
        u.display_name = payload.display_name.strip()
        changed["display_name"] = u.display_name
    if payload.brand_ids is not None:
        u.brand_ids = _clean_brand_ids(db, payload.brand_ids)
        changed["brand_ids"] = u.brand_ids
    if payload.enabled is not None:
        u.enabled = payload.enabled
        changed["enabled"] = payload.enabled
    if payload.expires_at is not None:
        u.expires_at = _parse_expires(payload.expires_at)
        changed["expires_at"] = u.expires_at.strftime("%Y-%m-%d") if u.expires_at else ""
    if payload.remark is not None:
        u.remark = payload.remark.strip()
        changed["remark"] = u.remark
    # 停用 / 改密 / 改范围后，已登录会话立即失效，避免旧会话继续用老权限
    drop = bool(
        changed.get("password")
        or (payload.enabled is not None and not u.enabled)
        or "brand_ids" in changed
        or "expires_at" in changed
    )
    if drop:
        for token, info in list(PORTAL_TOKENS.items()):
            if info.get("id") == u.id:
                PORTAL_TOKENS.pop(token, None)
    _log(db, "编辑前台用户", "portal_user", str(u.id), {"username": u.username, "changed": changed})
    db.commit()
    return {"ok": True}


@router.delete("/{user_id}")
def delete_portal_user(user_id: int, db: Session = Depends(get_db)):
    u = db.get(m.PortalUser, user_id)
    if not u:
        raise HTTPException(404, "用户不存在")
    for token, info in list(PORTAL_TOKENS.items()):
        if info.get("id") == u.id:
            PORTAL_TOKENS.pop(token, None)
    _log(db, "删除前台用户", "portal_user", str(u.id), {"username": u.username})
    db.delete(u)
    db.commit()
    return {"ok": True}
