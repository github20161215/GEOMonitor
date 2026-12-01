"""后台管理接口（/api/admin/*）。

职责：给 /admin 管理台提供前端展示数据的**增删改**能力。
所有写操作：
  1. 记 audit_log（操作人暂取当前唯一用户，接入登录后替换）
  2. 涉及指标的（prompts / groups / competitors 变动）自动触发重算，
     保证前台页面数字立即可见
只读接口在 routers/api.py，这里不重复。
"""

from __future__ import annotations

import base64
import csv
import hashlib
import http.client
import io
import json
import re
import shutil
import struct
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from urllib.parse import urljoin, urlparse
from app.timeutil import now_cn
from html.parser import HTMLParser
from typing import Optional

from fastapi import (
    APIRouter, Depends, File, Form, HTTPException, Query, Request, Response, UploadFile,
)
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from .. import collector
from .. import models as m
from .. import product_card_service
from ..farm_auth import generate_host_token, hash_host_token
from ..collect_rules import COLLECT_RULES
from .. import vs_standard as vs
from ..batch_lifecycle import release_previous_day_ai_batches
from ..browser_runtime import chromium_sandbox_enabled, server_browser_status
from ..platforms import (
    BUILTIN_AI_PLATFORM_CODES, BUILTIN_AI_PLATFORM_SET, default_chat_url,
)
from ..article_utils import normalize_image_urls
from ..database import get_db, SessionLocal
from ..recompute import run as recompute_run
from .auth_admin import (
    TOKENS, admin_can_access_brand, guard, get_current_admin, super_guard,
)
from fastapi.responses import FileResponse, HTMLResponse
from pathlib import Path

router = APIRouter(prefix="/api/admin", dependencies=[Depends(guard)])


def row(obj):
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


_PROMPT_TAG_FIELDS = ("exposure", "avg_rank", "score", "fluctuation",
                      "sample_count", "daily_avg_score", "category")


def _prompt_out(obj):
    data = row(obj)
    for key in _PROMPT_TAG_FIELDS:
        data.pop(key, None)
    return data


def _assert_brand_access(brand_id: str) -> None:
    """后台管理员品牌范围校验（无登录上下文 / 超管 / 未限制则放行）。"""
    admin = get_current_admin()
    if admin and not admin_can_access_brand(admin, brand_id):
        raise HTTPException(403, "当前管理员无权访问该品牌")


def _require_brand_scope(brand_id: str | None) -> None:
    """受限管理员调用“不带品牌 = 全品牌”的接口时必须显式指定品牌。"""
    admin = get_current_admin()
    if admin and not admin.is_super and not (brand_id or "").strip():
        raise HTTPException(403, "当前管理员必须指定品牌")


def _brand_or_404(db: Session, brand_id: str) -> m.Brand:
    _assert_brand_access(brand_id)
    brand = db.get(m.Brand, brand_id)
    if not brand or brand.deleted_at is not None:
        raise HTTPException(404, "brand not found")
    return brand


def _current_user(db: Session) -> m.AdminUser | None:
    """当前登录的后台管理员（由 guard 写入请求上下文）。

    旧实现是 db.query(m.User).first()——固定返回 users 表第一行，
    导致「创建人 / 修改人 / 规则维护人」永远显示同一个人，与真实操作人无关。
    改为取当前登录管理员；无请求上下文（后台线程）或未登录时返回 None，
    调用方一律按空值处理，不再回退到任何默认账号。
    """
    try:
        return get_current_admin()
    except Exception:  # noqa: BLE001 - 后台线程/请求上下文已销毁
        return None


def _audit(db: Session, action: str, target_type: str, target_id: str,
           detail: dict | None = None, target_name: str = "",
           user_name: str | None = None):
    """记一条操作日志。操作人取当前登录的管理员；对象名称优先用显式传入，
    否则从 detail 里的 title/name/query 等字段自动提取，避免日志只显示 ID。

    user_name 用于后台线程：请求线程的 AdminUser 在请求结束后会 detach，
    不能在线程里再访问属性；启动线程前把用户名以字符串传进来。
    """
    admin = get_current_admin()
    if user_name is None:
        try:
            user_name = admin.username if admin else "system"
        except Exception:  # noqa: BLE001 - detached/admin session closed
            user_name = "system"
    d = detail or {}
    if not target_name:
        for k in ("title", "name", "product", "query", "file", "url", "username"):
            v = d.get(k)
            if isinstance(v, str) and v.strip():
                target_name = v.strip()
                break
    db.add(m.AuditLog(
        team_id="",
        user_name=user_name or "system",
        action=action,
        target_type=target_type,
        target_id=str(target_id),
        target_name=target_name[:300],
        detail=d,
        ip="admin-console",
        created_at=now_cn(),
    ))


def _new_id() -> str:
    """对齐库内 19 位风格：时间戳*1e6 + 随机尾数。"""
    return str(int(now_cn().timestamp() * 1_000_000)) + f"{uuid.uuid4().int % 1000:03d}"


# --------------------------------------------------------------------------
# 提问分组
# --------------------------------------------------------------------------
class GroupCreate(BaseModel):
    brand_id: str
    title_name: str
    title_desc: str = ""


class GroupUpdate(BaseModel):
    title_name: Optional[str] = None
    title_desc: Optional[str] = None


@router.post("/prompt-groups")
def create_group(payload: GroupCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    user = _current_user(db)
    g = m.PromptGroup(
        id=_new_id(),
        brand_id=payload.brand_id,
        title_name=payload.title_name,
        title_desc=payload.title_desc,
        creator_id=str(user.id) if user else "",
        creator_name=user.username if user else "",
        created_at=now_cn(),
    )
    db.add(g)
    _audit(db, "新建提问分组", "prompt_group", g.id, {"name": g.title_name})
    db.commit()
    return row(g)


@router.patch("/prompt-groups/{group_id}")
def update_group(group_id: str, payload: GroupUpdate, db: Session = Depends(get_db)):
    g = db.get(m.PromptGroup, group_id)
    if not g:
        raise HTTPException(404, "group not found")
    if payload.title_name is not None:
        g.title_name = payload.title_name
    if payload.title_desc is not None:
        g.title_desc = payload.title_desc
    _audit(db, "编辑提问分组", "prompt_group", g.id, payload.model_dump(exclude_none=True))
    db.commit()
    return row(g)


@router.delete("/prompt-groups/{group_id}")
def delete_group(group_id: str, db: Session = Depends(get_db)):
    _require_super_only("删除提问分组")
    g = db.get(m.PromptGroup, group_id)
    if not g:
        raise HTTPException(404, "group not found")
    n = db.query(m.Prompt).filter(m.Prompt.group_id == group_id).count()
    if n:
        raise HTTPException(400, f"分组下还有 {n} 条提问，请先移动或删除提问")
    _audit(db, "删除提问分组", "prompt_group", group_id, {"name": g.title_name})
    db.delete(g)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 提问
# --------------------------------------------------------------------------
class PromptCreate(BaseModel):
    brand_id: str
    group_id: str
    query_str: str
    status: int = 1
    tags: list[str] = []
    platforms: list[str] = []  # 空 = 跟随品牌启用的全部平台
    classification_id: int = 0  # 项目级分类；0 = 未分类


class PromptUpdate(BaseModel):
    query_str: Optional[str] = None
    group_id: Optional[str] = None
    status: Optional[int] = None
    tags: Optional[list[str]] = None
    platforms: Optional[list[str]] = None
    classification_id: Optional[int] = None
    owner_admin_id: Optional[int] = None  # 变更提问归属管理员（超管）：其名下回答记录跟随变更


@router.get("/prompt-categories")
def prompt_categories(brand_id: str, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    cats = (
        db.query(m.BrandCategory)
        .filter(m.BrandCategory.brand_id == brand.id)
        .order_by(m.BrandCategory.name.asc(), m.BrandCategory.id.asc())
        .all()
    )
    return {"list": [{"id": int(c.id), "name": c.name} for c in cats]}


def _validate_prompt_classification(db: Session, brand_id: str, value: int | None) -> int | None:
    if value is None:
        return None
    cid = int(value or 0)
    if not cid:
        return 0
    brand = _brand_or_404(db, brand_id)
    category = db.get(m.BrandCategory, cid)
    if not category or category.brand_id != brand.id:
        raise HTTPException(400, "提问分类不存在或不属于当前品牌")
    return cid


@router.post("/prompts")
def create_prompt(payload: PromptCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    if not db.get(m.PromptGroup, payload.group_id):
        raise HTTPException(404, "group not found")
    if not payload.query_str.strip():
        raise HTTPException(400, "提问内容不能为空")
    user = _current_user(db)
    p = m.Prompt(
        id=_new_id(),
        brand_id=payload.brand_id,
        group_id=payload.group_id,
        query_str=payload.query_str.strip(),
        status=payload.status,
        platforms=list(payload.platforms or []),
        classification_id=_validate_prompt_classification(
            db, payload.brand_id, payload.classification_id,
        ) or 0,
        creator_id=str(user.id) if user else "",
        creator_name=user.username if user else "",
        created_at=now_cn(),
    )
    db.add(p)
    db.flush()
    _apply_tags(db, p.id, payload.tags)
    _audit(db, "新增提问", "prompt", p.id, {"query": p.query_str})
    db.commit()
    out = _prompt_out(p)
    out["tags"] = _tag_rows(db, p.id)
    return out


@router.patch("/prompts/{prompt_id}")
def update_prompt(prompt_id: str, payload: PromptUpdate, db: Session = Depends(get_db)):
    p = db.get(m.Prompt, prompt_id)
    if not p:
        raise HTTPException(404, "prompt not found")
    _assert_brand_access(p.brand_id or "")
    changed = {}
    if payload.query_str is not None and payload.query_str.strip():
        p.query_str = payload.query_str.strip()
        changed["query"] = p.query_str
    if payload.group_id is not None:
        if not db.get(m.PromptGroup, payload.group_id):
            raise HTTPException(404, f"group not found（收到的 group_id={payload.group_id}，当前品牌分组请刷新页面后重试）")
        p.group_id = payload.group_id
        changed["group"] = payload.group_id
    if payload.status is not None:
        if payload.status not in (1, 2):
            raise HTTPException(400, "status 仅支持 1(启用)/2(停用)")
        p.status = payload.status
        changed["status"] = payload.status
    if payload.tags is not None:
        _apply_tags(db, p.id, payload.tags)
        changed["tags"] = payload.tags
    if payload.platforms is not None:
        p.platforms = list(payload.platforms)
        changed["platforms"] = p.platforms
    classification_id = _validate_prompt_classification(
        db, p.brand_id, payload.classification_id,
    )
    if classification_id is not None:
        p.classification_id = classification_id
        changed["classification_id"] = classification_id
    if payload.owner_admin_id is not None:
        # query 变更管理员：提问创建人改为新管理员，其名下所有回答记录跟随变更
        _require_super_for_owner()
        a = db.get(m.AdminUser, payload.owner_admin_id)
        if not a:
            raise HTTPException(404, f"管理员不存在：{payload.owner_admin_id}")
        p.creator_id = str(a.id)
        p.creator_name = a.username
        n = (db.query(m.AnswerRecord)
             .filter(m.AnswerRecord.prompt_id == p.id)
             .update({m.AnswerRecord.owner_admin_id: int(a.id),
                      m.AnswerRecord.owner_admin_name: a.username},
                     synchronize_session=False))
        changed["owner_admin_id"] = int(a.id)
        changed["owner_admin_name"] = a.username
        changed["answers_followed"] = int(n)
    p.updated_at = now_cn()
    _audit(db, "编辑提问", "prompt", p.id, changed)
    db.commit()
    out = _prompt_out(p)
    out["tags"] = _tag_rows(db, p.id)
    return out


@router.get("/prompts/{prompt_id}/deletion-impact")
def prompt_deletion_impact(prompt_id: str, db: Session = Depends(get_db)):
    """删除前预检：返回该提问关联的采集记录 / 引用明细，供前端二次确认。"""
    p = db.get(m.Prompt, prompt_id)
    if not p:
        raise HTTPException(404, "prompt not found")
    _assert_brand_access(p.brand_id or "")
    answers = db.query(m.AnswerRecord).filter(m.AnswerRecord.prompt_id == prompt_id).all()
    aids = [a.id for a in answers]
    cites: list[str] = []
    if aids:
        for c in db.query(m.Citation).filter(m.Citation.answer_id.in_(aids)).all():
            cites.append(c.domain or (c.url or "")[:40])
    return {
        "prompt_id": prompt_id,
        "query_str": p.query_str,
        "answers": len(aids),
        "citations": len(cites),
        "cite_domains": cites,
    }


@router.delete("/prompts/{prompt_id}")
def delete_prompt(prompt_id: str, db: Session = Depends(get_db)):
    _require_super_only("删除提问（含采集数据）")
    p = db.get(m.Prompt, prompt_id)
    if not p:
        raise HTTPException(404, "prompt not found")
    _assert_brand_access(p.brand_id or "")
    # 物理删除：连带清理采集记录 / 提及 / 引用 / 标签关联，避免指标被残留数据稀释
    aids = [a.id for a in db.query(m.AnswerRecord).filter(m.AnswerRecord.prompt_id == prompt_id).all()]
    n_t = db.query(m.PromptTagRel).filter(m.PromptTagRel.prompt_id == prompt_id).delete(synchronize_session=False)
    # P0-D：先按回答清理出现记录（共享卡回填、独占卡删除），再兜底清理
    # 仍指向该提问、但没有出现记录的历史卡，避免 MySQL 外键阻塞。
    card_stats = product_card_service.detach_answers(db, aids)
    prompt_card_stats = product_card_service.detach_prompt(db, prompt_id)
    for _key in ("removed_links", "removed_orphan_links",
                 "kept_cards", "relinked_cards", "deleted_cards"):
        card_stats[_key] = int(card_stats.get(_key, 0)) + int(
            prompt_card_stats.get(_key, 0))
    n_c = n_m = n_a = 0
    if aids:
        n_c = db.query(m.Citation).filter(m.Citation.answer_id.in_(aids)).delete(synchronize_session=False)
        n_m = db.query(m.AnswerMention).filter(m.AnswerMention.answer_id.in_(aids)).delete(synchronize_session=False)
        n_a = db.query(m.AnswerRecord).filter(m.AnswerRecord.prompt_id == prompt_id).delete(synchronize_session=False)
    for _bid in card_stats["brand_ids"] | prompt_card_stats["brand_ids"]:
        product_card_service.sync_stores(db, _bid)
    _audit(db, "删除提问（含采集数据）", "prompt", prompt_id, {
        "query": p.query_str, "answers": n_a, "mentions": n_m,
        "citations": n_c, "tag_rels": n_t,
        "product_cards_deleted": int(card_stats["deleted_cards"]),
        "product_cards_relinked": int(card_stats["relinked_cards"]),
    })
    db.delete(p)
    db.commit()
    return {"ok": True, "deleted_answers": n_a, "deleted_citations": n_c,
            "deleted_product_cards": int(card_stats["deleted_cards"]),
            "relinked_product_cards": int(card_stats["relinked_cards"])}


def _apply_tags(db: Session, prompt_id: str, names: list[str]):
    db.query(m.PromptTagRel).filter(m.PromptTagRel.prompt_id == prompt_id).delete()
    for name in names:
        tag = db.query(m.PromptTag).filter(m.PromptTag.name == name).first()
        if not tag:
            tag = m.PromptTag(id=_new_id(), name=name, tag_type=3)
            db.add(tag)
            db.flush()
        db.add(m.PromptTagRel(prompt_id=prompt_id, tag_id=tag.id))


def _tag_rows(db: Session, prompt_id: str):
    tags = (
        db.query(m.PromptTag)
        .join(m.PromptTagRel, m.PromptTag.id == m.PromptTagRel.tag_id)
        .filter(m.PromptTagRel.prompt_id == prompt_id)
        .all()
    )
    return [row(t) for t in tags]


# --------------------------------------------------------------------------
# 竞品
# --------------------------------------------------------------------------
class CompetitorCreate(BaseModel):
    brand_id: str
    name: str
    alias: str = ""
    website: str = ""
    description: str = ""


@router.post("/competitors")
def create_competitor(payload: CompetitorCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    dup = db.query(m.Competitor).filter(
        m.Competitor.brand_id == payload.brand_id, m.Competitor.name == payload.name.strip()
    ).first()
    if dup:
        raise HTTPException(400, f"竞品「{payload.name}」已存在")
    c = m.Competitor(
        id=_new_id(),
        brand_id=payload.brand_id,
        name=payload.name.strip(),
        alias=payload.alias,
        website=payload.website,
        description=payload.description,
        created_at=now_cn(),
    )
    db.add(c)
    _audit(db, "新增竞品", "competitor", c.id, {"name": c.name})
    db.commit()
    # 竞品影响对比指标，重算
    recompute_run(payload.brand_id)
    return row(c)


@router.delete("/competitors/{competitor_id}")
def delete_competitor(competitor_id: str, db: Session = Depends(get_db)):
    _require_super_only("删除竞品")
    c = db.get(m.Competitor, competitor_id)
    if not c:
        raise HTTPException(404, "competitor not found")
    _assert_brand_access(c.brand_id or "")
    _audit(db, "删除竞品", "competitor", competitor_id, {"name": c.name})
    db.delete(c)
    db.commit()
    recompute_run(c.brand_id)
    return {"ok": True}


# --------------------------------------------------------------------------
# 文章（补 DELETE；POST/PATCH 在 api.py 已有）
# --------------------------------------------------------------------------
@router.delete("/articles/{article_id}")
def delete_article(article_id: str, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    _assert_owner_or_public(a)
    db.query(m.ArticlePrompt).filter(m.ArticlePrompt.article_id == article_id).delete()
    db.query(m.ArticleTag).filter(m.ArticleTag.article_id == article_id).delete()
    _audit(db, "删除文章", "article", article_id, {"title": a.title})
    db.delete(a)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 素材（parent_id="0" 表示根目录；is_dir=1 为文件夹，复用同一张 materials 表）
# --------------------------------------------------------------------------
class MaterialCreate(BaseModel):
    brand_id: str
    title: str
    content: str = ""
    material_type: int = 3
    parent_id: str = "0"


def _validate_folder(db: Session, brand_id: str, folder_id: str) -> str:
    """校验目标文件夹存在且属于该品牌（"0"/空 = 根目录），返回规范化的 folder_id。"""
    folder_id = folder_id or "0"
    if folder_id == "0":
        return "0"
    f = db.get(m.Material, folder_id)
    if not f or f.brand_id != brand_id or f.is_dir != 1:
        raise HTTPException(404, "目标文件夹不存在")
    return folder_id


@router.post("/materials/folder")
def create_material_folder(payload: MaterialFolderCreate, db: Session = Depends(get_db)):
    """在知识库中新建文件夹（存放在 parent_id 指定的上级文件夹下）。"""
    _brand_or_404(db, payload.brand_id)
    name = payload.name.strip()
    if not name:
        raise HTTPException(422, "文件夹名称不能为空")
    parent_id = _validate_folder(db, payload.brand_id, payload.parent_id)
    dup = (db.query(m.Material)
             .filter(m.Material.brand_id == payload.brand_id,
                     m.Material.parent_id == parent_id,
                     m.Material.is_dir == 1,
                     m.Material.title == name)
             .first())
    if dup:
        raise HTTPException(409, f"该位置已存在同名文件夹「{name}」")
    x = m.Material(
        id=_new_id(),
        brand_id=payload.brand_id,
        parent_id=parent_id,
        title=name[:300],
        is_dir=1,
        material_type=3,
        parse_status=0,
        created_at=now_cn(),
        updated_at=now_cn(),
    )
    db.add(x)
    _audit(db, "新建素材文件夹", "material", x.id, {"name": name, "parent_id": parent_id})
    db.commit()
    return row(x)


class MaterialFolderCreate(BaseModel):
    brand_id: str
    name: str
    parent_id: str = "0"


class MaterialMoveBody(BaseModel):
    folder_id: str = "0"


@router.patch("/materials/{material_id}/move")
def move_material(material_id: str, payload: MaterialMoveBody, db: Session = Depends(get_db)):
    """移动素材/文件夹到另一文件夹（folder_id="0" 表示移回根目录）。"""
    x = db.get(m.Material, material_id)
    if not x:
        raise HTTPException(404, "material not found")
    _assert_brand_access(x.brand_id or "")
    if x.is_dir == 1 and payload.folder_id == material_id:
        raise HTTPException(400, "不能移动到自身")
    target = _validate_folder(db, x.brand_id, payload.folder_id)
    # 防环：文件夹不能移到自己的子孙目录里（沿目标向上爬到根）
    cursor, hops = target, 0
    while cursor not in ("", "0") and hops < 32:
        if cursor == material_id:
            raise HTTPException(400, "不能移动到自己的子文件夹内")
        p = db.get(m.Material, cursor)
        cursor = (p.parent_id or "0") if p else "0"
        hops += 1
    x.parent_id = target
    x.updated_at = now_cn()
    _audit(db, "移动素材", "material", x.id, {"title": x.title, "to": target})
    db.commit()
    return row(x)


@router.post("/materials")
def create_material(payload: MaterialCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    parent_id = _validate_folder(db, payload.brand_id, payload.parent_id)
    x = m.Material(
        id=_new_id(),
        brand_id=payload.brand_id,
        parent_id=parent_id,
        title=payload.title.strip(),
        content=payload.content,
        material_type=payload.material_type,
        parse_status=2 if payload.content else 0,
        created_at=now_cn(),
        updated_at=now_cn(),
    )
    _stamp_owner(x)
    db.add(x)
    _audit(db, "新增素材", "material", x.id, {"title": x.title})
    db.commit()
    return row(x)


@router.delete("/materials/{material_id}")
def delete_material(material_id: str, db: Session = Depends(get_db)):
    _require_super_only("删除知识库素材 / 文件夹")
    x = db.get(m.Material, material_id)
    if not x:
        raise HTTPException(404, "material not found")
    _assert_brand_access(x.brand_id or "")
    if x.is_dir == 1:
        n_child = db.query(m.Material).filter(m.Material.parent_id == material_id).count()
        if n_child:
            raise HTTPException(409, f"文件夹「{x.title}」内还有 {n_child} 个项目，请先移走或删除后再删文件夹")
    _audit(db, "删除素材", "material", material_id,
           {"title": x.title, "is_dir": x.is_dir == 1})
    db.delete(x)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 风格画像（style_profile）：一篇稿子「怎么写」的硬结构，按品牌隔离
# 字段口径对齐 AI-goe-cms 的 style_profile；文章引用联动（快照冻结）后续接入
# --------------------------------------------------------------------------
def _sp_json(value):
    """JSON 字段入参归一：空串/空容器 -> None（清空），其余原样。"""
    if value == "" or value is None:
        return None if value is None else None
    if isinstance(value, str):
        import json as _json
        try:
            return _json.loads(value)
        except ValueError:
            return value  # 允许存纯文本
    if isinstance(value, (list, dict)) and not value:
        return None
    return value


class StyleProfileCreate(BaseModel):
    brand_id: str
    name: str
    platform: str = "any"
    content_type: str = ""
    intent: str = ""
    structure_skeleton: Optional[object] = None
    entity_rules: Optional[object] = None
    evidence_rules: Optional[object] = None
    tone_boundary: str = ""
    length_spec: Optional[object] = None
    rubric: Optional[object] = None
    prompt_template: str = ""
    sample_excerpt: str = ""
    status: str = "active"
    remark: str = ""


class StyleProfileUpdate(BaseModel):
    """只改显式传入的字段（exclude_unset）；JSON 字段传空串/空容器表示清空。"""
    name: Optional[str] = None
    platform: Optional[str] = None
    content_type: Optional[str] = None
    intent: Optional[str] = None
    structure_skeleton: Optional[object] = None
    entity_rules: Optional[object] = None
    evidence_rules: Optional[object] = None
    tone_boundary: Optional[str] = None
    length_spec: Optional[object] = None
    rubric: Optional[object] = None
    prompt_template: Optional[str] = None
    sample_excerpt: Optional[str] = None
    status: Optional[str] = None
    remark: Optional[str] = None


@router.get("/style-profiles")
def list_style_profiles(brand_id: str, status: str = "", owner_admin_id: Optional[int] = None,
                        db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    q = db.query(m.StyleProfile).filter(m.StyleProfile.brand_id == brand_id)
    # 归属过滤：普通管理员只看「本人名下 + 未归属（公共池）」；超管可传 owner_admin_id 查看指定管理员的画像
    _me = get_current_admin()
    if _me and not _me.is_super:
        q = q.filter(or_(m.StyleProfile.owner_admin_id == _me.id, m.StyleProfile.owner_admin_id == 0))
    elif _me and owner_admin_id is not None and owner_admin_id >= 0:
        q = q.filter(m.StyleProfile.owner_admin_id == owner_admin_id)
    if status:
        q = q.filter(m.StyleProfile.status == status)
    rows = q.order_by(m.StyleProfile.created_at.asc()).all()
    # 本轮文章引用联动未接入，used_count 恒 0；接入后改为 COUNT(articles.style_profile_id)
    out = []
    for x in rows:
        d = row(x)
        d["used_count"] = 0
        out.append(d)
    return {"list": out, "total": len(out)}


@router.post("/style-profiles")
def create_style_profile(payload: StyleProfileCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    name = payload.name.strip()
    if not name:
        raise HTTPException(400, "画像名称不能为空")
    dup = db.query(m.StyleProfile).filter(
        m.StyleProfile.brand_id == payload.brand_id, m.StyleProfile.name == name).first()
    if dup:
        raise HTTPException(400, f"同品牌下已存在同名画像：{name}")
    x = m.StyleProfile(
        id=_new_id(),
        brand_id=payload.brand_id,
        name=name,
        platform=payload.platform or "any",
        content_type=payload.content_type,
        intent=payload.intent,
        structure_skeleton=_sp_json(payload.structure_skeleton),
        entity_rules=_sp_json(payload.entity_rules),
        evidence_rules=_sp_json(payload.evidence_rules),
        tone_boundary=payload.tone_boundary,
        length_spec=_sp_json(payload.length_spec),
        rubric=_sp_json(payload.rubric),
        prompt_template=payload.prompt_template,
        sample_excerpt=payload.sample_excerpt,
        status=payload.status if payload.status in ("active", "archived") else "active",
        remark=payload.remark,
        created_at=now_cn(),
        updated_at=now_cn(),
    )
    _stamp_owner(x)
    db.add(x)
    _audit(db, "新增风格画像", "style_profile", x.id, {"name": x.name})
    db.commit()
    d = row(x)
    d["used_count"] = 0
    return d


@router.get("/style-profiles/{profile_id}")
def get_style_profile(profile_id: str, db: Session = Depends(get_db)):
    x = db.get(m.StyleProfile, profile_id)
    if not x:
        raise HTTPException(404, "style profile not found")
    _assert_brand_access(x.brand_id or "")
    _assert_sp_viewable(x)
    d = row(x)
    d["used_count"] = 0
    return d


@router.put("/style-profiles/{profile_id}")
def update_style_profile(profile_id: str, payload: StyleProfileUpdate, db: Session = Depends(get_db)):
    x = db.get(m.StyleProfile, profile_id)
    if not x:
        raise HTTPException(404, "style profile not found")
    _assert_brand_access(x.brand_id or "")
    _assert_sp_owner_only(x, "修改")
    data = payload.model_dump(exclude_unset=True)
    if "name" in data:
        name = (data["name"] or "").strip()
        if not name:
            raise HTTPException(400, "画像名称不能为空")
        dup = db.query(m.StyleProfile).filter(
            m.StyleProfile.brand_id == x.brand_id,
            m.StyleProfile.name == name, m.StyleProfile.id != x.id).first()
        if dup:
            raise HTTPException(400, f"同品牌下已存在同名画像：{name}")
        data["name"] = name
    if "status" in data and data["status"] not in ("active", "archived"):
        data["status"] = "active"
    for key in ("structure_skeleton", "entity_rules", "evidence_rules", "length_spec", "rubric"):
        if key in data:
            data[key] = _sp_json(data[key])
    changed = {}
    for key, val in data.items():
        before = getattr(x, key)
        if before != val:
            changed[key] = val
        setattr(x, key, val)
    x.updated_at = now_cn()
    _audit(db, "编辑风格画像", "style_profile", x.id, {"name": x.name, "changed": list(changed.keys())})
    db.commit()
    d = row(x)
    d["used_count"] = 0
    return d


@router.delete("/style-profiles/{profile_id}")
def delete_style_profile(profile_id: str, db: Session = Depends(get_db)):
    _require_super_only("删除风格画像")
    x = db.get(m.StyleProfile, profile_id)
    if not x:
        raise HTTPException(404, "style profile not found")
    _assert_brand_access(x.brand_id or "")
    _assert_sp_owner_only(x, "删除")
    _audit(db, "删除风格画像", "style_profile", profile_id, {"name": x.name})
    db.delete(x)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 内容管理三入口：导入本地 / 导入已发布 / AI 生成（LLM 走 OpenAI 兼容协议）
# --------------------------------------------------------------------------
ARTICLE_STATES = ("draft", "pending_review", "generating", "publishing", "reviewing", "tracked", "published", "deprecated")

# 发布平台识别：按 URL 域名推断（关联链接时自动落到对应平台）；清单共享于 app/platforms.py
from app.platforms import LINK_PLATFORMS, platform_label as _platform_label, platform_sort_key


def _url_host(url: str) -> str:
    mt = re.match(r"^https?://([^/?#]+)", (url or "").strip().lower())
    if not mt:
        return ""
    h = mt.group(1)
    return h[4:] if h.startswith("www.") else h


def _detect_platform(url: str, brand: m.Brand | None = None) -> tuple[str, str]:
    host = _url_host(url)
    # 品牌官网域名优先（brands.website 配置了官网地址）
    if brand is not None:
        for w in (brand.website or []):
            if _url_host(str(w)) and _url_host(str(w)) == host:
                return "guanwang", "官网"
    for h, code, name in LINK_PLATFORMS:
        if h in (url or "").lower():
            return code, name
    return "other", "其他平台"


def _check_link_url(url: str, brand_name: str) -> dict:
    """监控核心：真实抓取发布 URL。

    判定：HTTP 200 → ok；403/412 等反爬拦截 → blocked（需人工核验）；
    其他异常 → unreachable。ok 时再看正文是否包含品牌名（brand_mention）。
    """
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read(400_000)
            code = resp.getcode()
        text = raw.decode("utf-8", errors="ignore")
        if code == 200:
            plain = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<[^>]+>", " ", text)
            mention = 1 if (brand_name and brand_name in plain) else 0
            msg = "页面可达" + ("，命中品牌名" if mention else "，未命中品牌名（可能被平台折叠或正文未提及）")
            return {"status": "ok", "brand_mention": mention, "message": msg}
        return {"status": "blocked", "brand_mention": 0, "message": f"HTTP {code}，需人工核验"}
    except urllib.error.HTTPError as e:
        if e.code in (403, 412, 418, 429):
            return {"status": "blocked", "brand_mention": 0, "message": f"平台反爬拦截（HTTP {e.code}），链接需人工打开核验"}
        return {"status": "unreachable", "brand_mention": 0, "message": f"HTTP {e.code}"}
    except (http.client.RemoteDisconnected, http.client.BadStatusLine,
            ConnectionResetError, BrokenPipeError):
        # 目标站 WAF 对云服务器出口 IP 直接断开（Empty reply），真实浏览器
        # 通常仍能打开；不能判成链接失效，标为反爬拦截待人工核验。
        return {"status": "blocked", "brand_mention": 0,
                "message": "目标站拒绝服务器访问（空响应/连接被重置），"
                           "链接本身可能正常，需人工打开核验"}
    except urllib.error.URLError as e:
        reason = getattr(e, "reason", None)
        if isinstance(reason, (http.client.RemoteDisconnected,
                               http.client.BadStatusLine,
                               ConnectionResetError, BrokenPipeError)):
            return {"status": "blocked", "brand_mention": 0,
                    "message": "目标站拒绝服务器访问（空响应/连接被重置），"
                               "链接本身可能正常，需人工打开核验"}
        return {"status": "unreachable", "brand_mention": 0,
                "message": f"无法访问：{str(e)[:200]}"}
    except Exception as e:
        return {"status": "unreachable", "brand_mention": 0, "message": f"无法访问：{str(e)[:200]}"}


class ArticleLinkCreate(BaseModel):
    url: str
    platform: str = ""       # 平台 code（可选）；"" = 按 URL 自动识别
    platform_name: str = ""  # 自定义平台名（可选）；填写后优先于自动识别


class ArticleLinkUpdate(BaseModel):
    platform_name: Optional[str] = None
    url: Optional[str] = None


def _link_rows(db: Session, article_id: str) -> list[dict]:
    rows = (
        db.query(m.ArticleLink)
        .filter(m.ArticleLink.article_id == article_id)
        .order_by(m.ArticleLink.created_at.desc())
        .all()
    )
    out = []
    for x in rows:
        d = row(x)
        d["brand_mention"] = bool(x.brand_mention)
        d["last_checked_at"] = x.last_checked_at.strftime("%Y-%m-%d %H:%M") if x.last_checked_at else ""
        out.append(d)
    return out


@router.get("/articles/{article_id}/links")
def article_link_list(article_id: str, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    return {"list": _link_rows(db, article_id)}


@router.post("/articles/{article_id}/links")
def article_link_add(article_id: str, payload: ArticleLinkCreate, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    url = (payload.url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "请填写 http(s):// 开头的发布链接")
    brand = db.get(m.Brand, a.brand_id)
    code, name = _detect_platform(url, brand)
    # 用户可在「添加并追踪」里手动选平台/填自定义平台名；手动值优先于自动识别。
    manual_code = (payload.platform or "").strip()
    manual_name = (payload.platform_name or "").strip()[:64]
    if manual_name:
        name = manual_name
        code = manual_code if manual_code and manual_code != "other" else "other"
    elif manual_code and manual_code != "other":
        code = manual_code
        name = _platform_label(manual_code)
    # 自动识别为“其他平台”时，优先沿用文章已手动填写的发布平台名，
    # 避免同一发布链接同时被算成「凤凰科技网」+「其他平台」两个平台。
    generic_names = ("", "其他平台", "其他")
    if not manual_name and not manual_code and code == "other":
        labels = [str(x).strip() for x in (a.published_platforms or [])
                  if str(x).strip() and str(x).strip() not in generic_names]
        if len(set(labels)) == 1:
            name = labels[0]
    link = m.ArticleLink(
        id=_new_id(), brand_id=a.brand_id, article_id=a.id,
        platform=code, platform_name=name, url=url, status="pending",
    )
    db.add(link)
    # 登记链接不自动改文章状态（状态由用户手动设置）
    platforms = list(a.published_platforms or [])
    if name not in platforms:
        platforms.append(name)
        a.published_platforms = platforms
    a.updated_at = now_cn()
    _audit(db, "关联文章链接", "article", a.id, {"title": a.title, "url": url, "platform": name})
    db.commit()
    return {"link": row(link), "article_state": a.article_state, "platforms": a.published_platforms}


@router.patch("/articles/links/{link_id}")
def article_link_update(link_id: str, payload: ArticleLinkUpdate,
                        db: Session = Depends(get_db)):
    """修改追踪链接：平台名和/或 URL。

    平台名留空回退为「其他平台」，并同步文章 published_platforms（旧名没有其他
    链接继续使用时替换为新名）。URL 变更后旧检测结果作废，等待重新检测。
    """
    x = db.get(m.ArticleLink, link_id)
    if not x:
        raise HTTPException(404, "link not found")
    _assert_brand_access(x.brand_id or "")
    a = db.get(m.Article, x.article_id)
    if a:
        _assert_owner_or_public(a)

    # 1) 修改 URL
    if payload.url is not None:
        new_url = payload.url.strip()
        if not new_url.startswith(("http://", "https://")):
            raise HTTPException(400, "请填写 http(s):// 开头的发布链接")
        old_url = (x.url or "").strip()
        if new_url != old_url:
            x.url = new_url
            # URL 变了，旧的检测结果不再可信
            x.status = "pending"
            x.brand_mention = 0
            x.check_count = 0
            x.last_checked_at = None
            x.last_message = "链接已修改，待重新检测"
            _audit(db, "修改追踪链接 URL", "article", x.article_id,
                   {"link_id": x.id, "old": old_url, "new": new_url})

    # 2) 修改平台名
    if payload.platform_name is not None:
        old = (x.platform_name or "").strip()
        name = (payload.platform_name or "").strip()[:64] or "其他平台"
        if name != old:
            x.platform_name = name
            if a:
                platforms = [str(p).strip() for p in (a.published_platforms or [])
                             if str(p).strip()]
                still_used = db.query(m.ArticleLink.id).filter(
                    m.ArticleLink.article_id == a.id,
                    m.ArticleLink.id != x.id,
                    m.ArticleLink.platform_name == old,
                ).first() is not None
                if old and not still_used:
                    platforms = [name if p == old else p for p in platforms]
                if name not in platforms:
                    platforms.append(name)
                a.published_platforms = list(dict.fromkeys(platforms))
                a.updated_at = now_cn()
            _audit(db, "修改追踪链接平台名", "article", x.article_id,
                   {"link_id": x.id, "url": x.url, "old": old, "new": name})

    if payload.url is not None or payload.platform_name is not None:
        db.commit()
    d = row(x)
    d["brand_mention"] = bool(x.brand_mention)
    d["last_checked_at"] = (x.last_checked_at.strftime("%Y-%m-%d %H:%M")
                            if x.last_checked_at else "")
    a = db.get(m.Article, x.article_id)
    return {"link": d, "article_platforms": (a.published_platforms if a else [])}


@router.delete("/articles/links/{link_id}")
def article_link_delete(link_id: str, db: Session = Depends(get_db)):
    x = db.get(m.ArticleLink, link_id)
    if not x:
        raise HTTPException(404, "link not found")
    _assert_brand_access(x.brand_id or "")
    a = db.get(m.Article, x.article_id)
    _audit(db, "删除追踪链接", "article", x.article_id, {"url": x.url})
    # 同一平台可能有多条链接：还有别的链接在用这个平台名时，不能从文章平台列表里删掉
    same_platform_left = db.query(m.ArticleLink.id).filter(
        m.ArticleLink.article_id == x.article_id,
        m.ArticleLink.id != x.id,
        m.ArticleLink.platform_name == x.platform_name,
    ).first() is not None
    db.delete(x)
    if a:
        if not same_platform_left:
            platforms = [p for p in (a.published_platforms or []) if p != x.platform_name]
            a.published_platforms = platforms
        # 删光后回滚：状态从「已追踪」退回「发布中」
        # （排除当前这条，避免 count 未触发 flush 时把已删除的链接又算进去）
        rest = db.query(m.ArticleLink).filter(
            m.ArticleLink.article_id == a.id,
            m.ArticleLink.id != x.id,
        ).count()
        if rest == 0 and a.article_state == "tracked":
            a.article_state = "publishing"
    db.commit()
    return {"ok": True}


@router.post("/articles/links/{link_id}/check")
def article_link_check(link_id: str, db: Session = Depends(get_db)):
    x = db.get(m.ArticleLink, link_id)
    if not x:
        raise HTTPException(404, "link not found")
    _assert_brand_access(x.brand_id or "")
    brand = db.get(m.Brand, x.brand_id)
    result = _check_link_url(x.url, brand.brand_name if brand else "")
    x.status = result["status"]
    x.brand_mention = result["brand_mention"]
    x.last_message = result["message"]
    x.check_count = (x.check_count or 0) + 1
    x.last_checked_at = now_cn()
    db.commit()
    d = row(x)
    d["brand_mention"] = bool(x.brand_mention)
    d["last_checked_at"] = x.last_checked_at.strftime("%Y-%m-%d %H:%M")
    return {"link": d, "result": result}


@router.post("/articles/{article_id}/links/check-all")
def article_links_check_all(article_id: str, db: Session = Depends(get_db)):
    """批量检测一篇文章的全部追踪链接（= 卡片上的「已发布平台」监控刷新）。"""
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    links = db.query(m.ArticleLink).filter(m.ArticleLink.article_id == article_id).all()
    brand = None
    results = []
    for x in links:
        if brand is None:
            b = db.get(m.Brand, x.brand_id)
            brand = b.brand_name if b else ""
        result = _check_link_url(x.url, brand or "")
        x.status = result["status"]
        x.brand_mention = result["brand_mention"]
        x.last_message = result["message"]
        x.check_count = (x.check_count or 0) + 1
        x.last_checked_at = now_cn()
        results.append({"id": x.id, "platform_name": x.platform_name, **result})
    db.commit()
    _audit(db, "检测追踪链接", "article", article_id, {"count": len(results)})
    return {"list": results, "checked": len(results)}


@router.get("/articles/links/{link_id}/citations")
def article_link_citations(link_id: str, limit: int = 200,
                           db: Session = Depends(get_db)):
    """某条发布链接对应的信源（citations）及其所属对话。

    匹配口径：
    - 信源 URL 精确等于登记链接（去尾斜杠），或以该链接开头后接 ?/#（平台
      分享链接常带 query 或尾斜杠）；
    - 信源标题与文章标题完全一致（兜底，覆盖短链/跳转后 URL 不一致的情况）。
    """
    x = db.get(m.ArticleLink, link_id)
    if not x:
        raise HTTPException(404, "link not found")
    _assert_brand_access(x.brand_id or "")
    article = db.get(m.Article, x.article_id)
    if article:
        _assert_owner_or_public(article, "查看")
    title = (article.title or "").strip() if article else ""
    base = (x.url or "").strip().rstrip("/")
    conds = []
    if base:
        esc = (base.replace("\\", "\\\\")
                   .replace("%", "\\%").replace("_", "\\_"))
        conds.extend([
            m.Citation.url == base,
            m.Citation.url == base + "/",
            m.Citation.url.like(f"{esc}?%", escape="\\"),
            m.Citation.url.like(f"{esc}/?%", escape="\\"),
            m.Citation.url.like(f"{esc}#%", escape="\\"),
        ])
    if title:
        conds.append(m.Citation.title == title)
    link_info = {"id": x.id, "url": x.url or "",
                 "platform_name": x.platform_name or "",
                 "article_title": title}
    if not conds:
        return {"link": link_info, "total": 0, "answers": 0,
                "platforms": [], "list": []}

    limit = max(1, min(int(limit or 200), 500))
    query = (db.query(m.Citation, m.AnswerRecord)
             .join(m.AnswerRecord, m.Citation.answer_id == m.AnswerRecord.id)
             .filter(m.AnswerRecord.brand_id == x.brand_id, or_(*conds)))
    total = query.count()
    answers = (
        db.query(func.count(func.distinct(m.Citation.answer_id)))
        .join(m.AnswerRecord, m.Citation.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerRecord.brand_id == x.brand_id, or_(*conds))
        .scalar()
    ) or 0
    platform_rows = (
        db.query(m.AnswerRecord.platform_code, func.count(m.Citation.id))
        .join(m.Citation, m.Citation.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerRecord.brand_id == x.brand_id, or_(*conds))
        .group_by(m.AnswerRecord.platform_code)
        .all()
    )
    rows = (query.order_by(m.AnswerRecord.collected_at.desc())
            .limit(limit).all())
    items = []
    for c, ar in rows:
        cu = (c.url or "").strip()
        url_match = bool(base and (
            cu == base or cu == base + "/"
            or cu.startswith(base + "?") or cu.startswith(base + "/?")
            or cu.startswith(base + "#")))
        code = ar.platform_code or ""
        items.append({
            "citation_id": c.id,
            "url": c.url or "",
            "title": c.title or "",
            "domain": c.domain or "",
            "match": "url" if url_match else "title",
            "answer_id": ar.id,
            "platform_code": code,
            "platform_label": _platform_label(code) if code else "",
            "query_str": ar.query_str or "",
            "collected_at": (ar.collected_at.strftime("%Y-%m-%d %H:%M")
                             if ar.collected_at else ""),
            "answer_excerpt": (ar.answer_text or "")[:300],
        })
    return {
        "link": link_info,
        "total": total,
        "answers": answers,
        "platforms": [
            {"code": code or "",
             "label": _platform_label(code) if code else "",
             "count": count}
            for code, count in sorted(platform_rows, key=lambda kv: -kv[1])
        ],
        "list": items,
    }


class ArticleImportLocal(BaseModel):
    brand_id: str
    title: str
    content: str = ""
    summary: str = ""
    tags: list = []
    keywords: list = []
    keyword_tags: list = []
    query_id: str = ""             # 关联提问（可选）


class ArticleImportPublished(BaseModel):
    brand_id: str
    title: str
    publish_platform: str = ""     # toutiao/baijiahao/sohu/zhihu/guanwang
    publish_url: str = ""
    published_at: Optional[str] = None
    content: str = ""
    summary: str = ""
    tags: list = []
    keywords: list = []
    keyword_tags: list = []
    query_id: str = ""             # 关联提问（可选）


def _normalize_article_text_list(value, max_items: int = 100,
                                  max_len: int = 200) -> list[str]:
    """关键词类字段统一为去空、去重、限长的字符串数组。"""
    if value is None:
        return []
    items = re.split(r"[,，;；\n]+", value) if isinstance(value, str) else value
    if not isinstance(items, (list, tuple, set)):
        items = [items]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item or "").strip()[:max_len]
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_items:
            break
    return out


class ArticleStateUpdate(BaseModel):
    title: Optional[str] = None  # 文章标题（内容管理详情页可改；空串拒绝）
    article_state: Optional[str] = None
    origin: Optional[str] = None  # 来源：ai=AI 生成 / local=本地导入 / published=外部发布
    source_path: Optional[str] = None  # 本地原始文件路径（本地目录/文件路径，人工填写）
    publish_platform: Optional[str] = None  # 发布平台：code（weixin/toutiao/...）或自定义平台名；"" = 清空
    summary: Optional[str] = None
    video_script: Optional[str] = None  # 视频脚本（长文本，MCP 也可读写）
    image_urls: Optional[list] = None   # 缩略图/封面 URL 列表（可多张）
    keywords: Optional[list] = None
    keyword_tags: Optional[list] = None
    query_id: Optional[str] = None  # "" = 取消关联
    site_synced: Optional[int] = None  # 官网同步状态：0=未同步 / 1=已同步（内容管理手动标记）


def _validate_query_id(db: Session, brand_id: str, query_id: str, required: bool = False) -> str:
    """关联提问校验：非空时必须是本品牌下的提问，返回归一化的值；required=True 时不允许为空。"""
    qid = (query_id or "").strip()
    if not qid:
        if required:
            raise HTTPException(400, "请先选择关联 Query")
        return ""
    p = db.get(m.Prompt, qid)
    if not p or p.brand_id != brand_id:
        raise HTTPException(400, "关联的提问不存在或不属于当前品牌")
    return qid


def _assert_sp_viewable(obj) -> None:
    """风格画像查看：超管可查看任何管理员的画像；普通管理员仅本人 + 未归属。"""
    me = get_current_admin()
    if me is None:
        raise HTTPException(401, "未登录")
    owner = getattr(obj, "owner_admin_id", 0) or 0
    if me.is_super or owner in (0, me.id):
        return
    name = getattr(obj, "owner_admin_name", "") or "其他管理员"
    raise HTTPException(403, f"该画像归属 {name}，当前账号无权查看")


def _assert_sp_owner_only(obj, action: str = "修改") -> None:
    """风格画像写操作：归属固定为创建人，超管也只能查看，不得代改（未归属公共池除外）。"""
    me = get_current_admin()
    if me is None:
        raise HTTPException(401, "未登录")
    owner = getattr(obj, "owner_admin_id", 0) or 0
    if owner in (0, me.id):
        return
    name = getattr(obj, "owner_admin_name", "") or "其他管理员"
    raise HTTPException(403, f"该画像归属 {name}，超管也只能查看，不能{action}")


def _assert_owner_or_public(obj, action: str = "修改或删除") -> None:
    """写操作归属校验：超管放行；未归属（0）视为公共；其余仅本人可改。

    前端列表已按归属过滤，这里补后端强校验（前端过滤不能当授权）。
    """
    me = get_current_admin()
    if me is None or me.is_super:
        return
    owner = getattr(obj, "owner_admin_id", 0) or 0
    if owner in (0, me.id):
        return
    name = getattr(obj, "owner_admin_name", "") or "其他管理员"
    raise HTTPException(403, f"该内容归属 {name}，当前账号无权{action}")


def _stamp_owner(obj) -> None:
    """后台创建的内容自动归属当前登录管理员（MCP 写入由 mcp_api 自行打归属）。

    未归属（0）的内容按「公共池」处理：所有管理员可见，超管可后续划归。
    """
    me = get_current_admin()
    if me is not None:
        obj.owner_admin_id = me.id
        obj.owner_admin_name = me.username


def _new_article(db: Session, brand_id: str, title: str, **kw) -> m.Article:
    _brand_or_404(db, brand_id)
    a = m.Article(
        id=_new_id(),
        brand_id=brand_id,
        title=title.strip(),
        created_at=now_cn(),
        updated_at=now_cn(),
        **kw,
    )
    _stamp_owner(a)
    db.add(a)
    return a


@router.get("/query-options")
def query_options(brand_id: str, db: Session = Depends(get_db)):
    """「关联 Query」下拉数据：本品牌全部提问的轻量列表（id + 提问原文 + 分组名）。"""
    _brand_or_404(db, brand_id)
    rows = (
        db.query(m.Prompt, m.PromptGroup.title_name)
        .outerjoin(m.PromptGroup, m.Prompt.group_id == m.PromptGroup.id)
        .filter(m.Prompt.brand_id == brand_id)
        .order_by(m.Prompt.created_at.desc())
        .limit(500)
        .all()
    )
    return {
        "list": [{"id": p.id, "query_str": p.query_str, "group_name": gname or ""} for p, gname in rows],
        "total": len(rows),
    }


@router.post("/articles/import-local")
def import_article_local(payload: ArticleImportLocal, db: Session = Depends(get_db)):
    if not payload.title.strip():
        raise HTTPException(400, "文章标题不能为空")
    _brand_or_404(db, payload.brand_id)
    a = _new_article(
        db, payload.brand_id, payload.title,
        content=payload.content, summary=payload.summary[:500],
        tags=payload.tags or [], keywords=_normalize_article_text_list(payload.keywords),
        keyword_tags=_normalize_article_text_list(payload.keyword_tags),
        article_state="draft", origin="local",
        query_id=_validate_query_id(db, payload.brand_id, payload.query_id, required=True),
    )
    _audit(db, "导入本地文章", "article", a.id, {"title": a.title, "chars": len(payload.content or ""), "query_id": a.query_id})
    db.commit()
    return row(a)


_ARTICLE_SOURCE_EXTS = {".txt", ".md", ".markdown", ".csv", ".pdf", ".docx", ".xlsx", ".mp4"}
_ARTICLE_VIDEO_EXTS = {".mp4"}
# 文档类 20MB；视频类 50MB（低于两台 nginx 单请求上限 128m）
_ARTICLE_SOURCE_MAX_BYTES = 20 * 1024 * 1024
_ARTICLE_VIDEO_MAX_BYTES = 50 * 1024 * 1024


def _source_max_bytes(filename: str) -> int:
    ext = os.path.splitext(filename or "")[1].lower()
    return (_ARTICLE_VIDEO_MAX_BYTES if ext in _ARTICLE_VIDEO_EXTS
            else _ARTICLE_SOURCE_MAX_BYTES)


def _save_article_file(article: m.Article, filename: str, data: bytes) -> str:
    """保存文章原始文件到服务器，返回公开读取地址；不支持或超限返回空串。

    文件存到 data/uploads/article_sources/<品牌>/<YYYYMM>/<随机名><扩展名>，
    由 main.py 的 /api/uploads/{path} 统一对外提供（写入 articles.online_url）。
    """
    if not data or len(data) > _source_max_bytes(filename):
        return ""
    ext = os.path.splitext(filename or "")[1].lower()
    if ext not in _ARTICLE_SOURCE_EXTS:
        return ""
    brand = re.sub(r"[^A-Za-z0-9_-]", "", article.brand_id or "")[:32] or "common"
    sub = now_cn().strftime("%Y%m")
    folder = os.path.join(ARTICLE_SOURCES_DIR, brand, sub)
    # 与图片上传一致用随机文件名：/api/uploads 是公开读，避免按文章 ID 枚举原文
    name = f"{uuid.uuid4().hex}{ext}"
    try:
        os.makedirs(folder, exist_ok=True)
        with open(os.path.join(folder, name), "wb") as f:
            f.write(data)
    except OSError:
        return ""
    return f"/api/uploads/article_sources/{brand}/{sub}/{name}"


def _unlink_quiet(path: str) -> None:
    try:
        os.remove(path)
    except OSError:
        pass


async def _save_article_upload(article: m.Article, upload: UploadFile):
    """分块把上传文件写到临时文件，返回 (相对 URL, 临时路径, 最终路径)。

    只负责校验与落临时盘：格式/大小/空文件不通过时直接抛错，旧副本不受影响；
    调用方校验通过后先删旧副本，再用 os.replace 启用新文件（大视频不占内存）。
    """
    filename = upload.filename or ""
    ext = os.path.splitext(filename)[1].lower()
    if ext not in _ARTICLE_SOURCE_EXTS:
        raise HTTPException(
            400, "不支持的文件格式（支持 txt/md/markdown/csv/pdf/docx/xlsx/mp4）")
    limit = _source_max_bytes(filename)
    brand = re.sub(r"[^A-Za-z0-9_-]", "", article.brand_id or "")[:32] or "common"
    sub = now_cn().strftime("%Y%m")
    folder = os.path.join(ARTICLE_SOURCES_DIR, brand, sub)
    name = f"{uuid.uuid4().hex}{ext}"
    final_path = os.path.join(folder, name)
    tmp_path = os.path.join(folder, f".part-{uuid.uuid4().hex}")
    total = 0
    try:
        os.makedirs(folder, exist_ok=True)
        with open(tmp_path, "wb") as out:
            while True:
                chunk = await upload.read(1024 * 1024)
                if not chunk:
                    break
                total += len(chunk)
                if total > limit:
                    raise HTTPException(
                        400, f"上传文件超过 {limit // (1024 * 1024)}MB 上限")
                out.write(chunk)
    except HTTPException:
        _unlink_quiet(tmp_path)
        raise
    except OSError as exc:
        _unlink_quiet(tmp_path)
        raise HTTPException(
            500, f"保存文件到服务器失败：{str(exc)[:200]}") from exc
    if total == 0:
        _unlink_quiet(tmp_path)
        raise HTTPException(400, "上传文件为空，请重新选择文件")
    return (f"/api/uploads/article_sources/{brand}/{sub}/{name}",
            tmp_path, final_path)


def _public_origin(request: Request) -> str:
    """按 Host + scheme 拼公开地址（不带 root_path，避免 /geomonitor 前缀导致 404）。"""
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    scheme = proto or request.url.scheme
    host = request.headers.get("host") or request.url.netloc
    return f"{scheme}://{host}".rstrip("/")


def _abs_upload_url(request: Request, rel: str) -> str:
    """相对上传地址 → 完整 http(s) 链接（online_url 存完整地址，方便复制/对外用）。"""
    if not rel:
        return ""
    if rel.startswith(("http://", "https://")):
        return rel
    return _public_origin(request) + (rel if rel.startswith("/") else "/" + rel)


def _remove_article_file(url: str) -> tuple[bool, str]:
    """删除文章旧的服务器副本，返回 (是否成功, 错误信息)。

    仅处理 article_sources 目录内的路径；文件本来就不存在视为成功。
    """
    marker = "/api/uploads/article_sources/"
    idx = (url or "").find(marker)
    if idx < 0:
        return True, ""
    rel = url[idx + len(marker):].strip("/")
    if not rel:
        return True, ""
    base = os.path.abspath(ARTICLE_SOURCES_DIR)
    target = os.path.abspath(os.path.join(base, *rel.split("/")))
    if not target.startswith(base + os.sep):
        return True, ""
    try:
        os.remove(target)
    except FileNotFoundError:
        return True, ""
    except OSError as exc:
        return False, str(exc)[:200]
    return True, ""


@router.post("/articles/import-files")
async def import_article_files(
    request: Request,
    brand_id: str = Form(...),
    query_id: str = Form(""),
    files: list[UploadFile] = File(...),
    db: Session = Depends(get_db),
):
    """批量上传本地文章文件：文件名（去扩展名）作标题，正文自动解析入库。

    支持 txt/md/markdown/csv/pdf/docx/xlsx（复用素材解析器）；解析失败的文件单独报出，不挡其他文件。
    """
    _brand_or_404(db, brand_id)
    qid = _validate_query_id(db, brand_id, query_id, required=True)
    created, failed = [], []
    for f in files[:20]:
        data = await f.read()
        name = (f.filename or "").strip() or "未命名文章"
        title = re.sub(r"\.(txt|md|markdown|csv|pdf|docx|xlsx|doc)$", "", name, flags=re.I).strip() or name
        content = _extract_doc_text(name, data)
        if not (content or "").strip():
            failed.append({"title": title, "file": name, "reason": "无法提取正文（不支持的格式或空文件）"})
            continue
        a = _new_article(
            db, brand_id, title[:300],
            content=content[:_MAX_CONTENT_CHARS], summary=content[:120],
            tags=[], article_state="draft", origin="local", query_id=qid,
        )
        # 保存上传的原始文档，内容列表用它显示「服务器文件」（可查看/下载原文件）
        rel = _save_article_file(a, name, data)
        if rel:
            a.online_url = _abs_upload_url(request, rel)
        _audit(db, "上传导入文章", "article", a.id, {"title": title, "chars": len(content), "file": name})
        created.append({"id": a.id, "title": title, "chars": len(content)})
    db.commit()
    return {"created": created, "failed": failed}


@router.post("/articles/{article_id}/upload-file")
async def upload_article_file(article_id: str, request: Request,
                              file: UploadFile = File(...),
                              db: Session = Depends(get_db)):
    """「上传服务器」：把本地原始文件传到服务器，完整 http 地址写入 articles.online_url。

    规则：必须先有本地原始文件路径；每次上传先删除旧服务器副本，再保存新文件。
    """
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    _assert_owner_or_public(a)
    if not (a.source_path or "").strip():
        raise HTTPException(400, "本地原始文件为空，请先填写本地原始文件路径再上传")
    # 先分块写到临时文件并校验（失败不动旧副本），再删旧、启用新文件
    rel, tmp_path, final_path = await _save_article_upload(a, file)
    ok, err = _remove_article_file((a.online_url or "").strip())
    if not ok:
        _unlink_quiet(tmp_path)
        raise HTTPException(500, f"旧服务器文件删除失败：{err}")
    try:
        os.replace(tmp_path, final_path)
    except OSError as exc:
        _unlink_quiet(tmp_path)
        # 旧文件已删除：清掉失效链接，避免指向不存在的文件
        a.online_url = ""
        a.updated_at = now_cn()
        db.commit()
        raise HTTPException(500, f"保存文件到服务器失败：{str(exc)[:200]}") from exc
    url = _abs_upload_url(request, rel)
    a.online_url = url
    a.updated_at = now_cn()
    _audit(db, "上传文章原始文件", "article", a.id,
           {"title": a.title, "file": file.filename or "", "url": url})
    db.commit()
    return {"url": url, "article": row(a)}


class ArticleFetchUrl(BaseModel):
    url: str
    brand_id: str = ""   # 可选：传品牌则以 brands.website 识别「官网」


@router.post("/articles/fetch-url")
def article_fetch_url(payload: ArticleFetchUrl, db: Session = Depends(get_db)):
    """抓取已发布链接：自动取页面标题、正文纯文本，并按域名识别发布平台（导入已发布用）。"""
    url = (payload.url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "请填写 http(s):// 开头的链接")
    if payload.brand_id:
        _brand_or_404(db, payload.brand_id)
    brand = db.get(m.Brand, payload.brand_id) if payload.brand_id else None
    code, name = _detect_platform(url, brand)
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,*/*;q=0.8",
        "Accept-Language": "zh-CN,zh;q=0.9",
    }
    try:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read(1_000_000)
        html_text = _decode_bytes(raw)
    except urllib.error.HTTPError as exc:
        raise HTTPException(400, f"抓取失败：HTTP {exc.code}（平台可能反爬，请手动填写标题）") from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"抓取失败：{str(exc)[:200]}") from exc
    mt = re.search(r"<title[^>]*>([\s\S]*?)</title>", html_text, re.I)
    title = re.sub(r"\s+", " ", mt.group(1)).strip() if mt else ""
    title = re.sub(r"[-_|｜].{0,20}(知乎|今日头条|百家号|搜狐|网易|腾讯新闻|微信公众号|CSDN).*$", "", title).strip()
    plain = re.sub(r"<script[\s\S]*?</script>|<style[\s\S]*?</style>|<!--[\s\S]*?-->", " ", html_text, flags=re.I)
    plain = re.sub(r"<[^>]+>", "\n", plain)
    plain = plain.replace("&nbsp;", " ").replace("&amp;", "&").replace("&lt;", "<").replace("&gt;", ">").replace("&quot;", '"')
    lines = [ln.strip() for ln in plain.splitlines()]
    content = "\n".join(ln for ln in lines if len(ln) >= 8)[:20000]
    if not content.strip():
        raise HTTPException(400, "抓取成功但未能提取到正文（页面可能是纯 JS 渲染或被反爬），请手动填写标题正文")
    return {"title": title[:300], "content": content, "chars": len(content), "platform": code, "platform_name": name}


@router.post("/articles/import-published")
def import_article_published(payload: ArticleImportPublished, db: Session = Depends(get_db)):
    if not payload.title.strip():
        raise HTTPException(400, "文章标题不能为空")
    if not payload.publish_url.strip():
        raise HTTPException(400, "发布链接不能为空")
    published_at = None
    if payload.published_at:
        try:
            published_at = datetime.fromisoformat(payload.published_at)
        except ValueError:
            pass
    _brand_or_404(db, payload.brand_id)
    url = payload.publish_url.strip()
    # 发布链接不再存在文章上：导入即登记为一条「关联文章链接」（发布平台追踪）
    brand = db.get(m.Brand, payload.brand_id)
    if (payload.publish_platform or "").strip():
        code = payload.publish_platform.strip()
        name = _platform_label(code)
    else:
        code, name = _detect_platform(url, brand)
    a = _new_article(
        db, payload.brand_id, payload.title,
        content=payload.content, summary=payload.summary[:500],
        tags=payload.tags or [], keywords=_normalize_article_text_list(payload.keywords),
        keyword_tags=_normalize_article_text_list(payload.keyword_tags),
        article_state="published", origin="published",
        # 存中文名（code 翻译 / 自定义平台名原样），卡片平台标签直接可用
        published_platforms=[name] if name else [],
        query_id=_validate_query_id(db, payload.brand_id, payload.query_id, required=True),
    )
    db.add(m.ArticleLink(
        id=_new_id(), brand_id=payload.brand_id, article_id=a.id,
        platform=code, platform_name=name, url=url, status="pending",
    ))
    if published_at:
        a.created_at = published_at
    _audit(db, "导入已发布文章", "article", a.id, {"title": a.title, "url": url, "query_id": a.query_id})
    db.commit()
    return row(a)


@router.patch("/articles/{article_id}/meta")
def update_article_meta(article_id: str, payload: ArticleStateUpdate, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    _assert_owner_or_public(a)
    changed = {}
    old_title = a.title
    if payload.title is not None:
        # 与新建文章同口径截断 300 字，避免超过 title 列长度写库报错
        t = payload.title.strip()
        if not t:
            raise HTTPException(400, "标题不能为空")
        a.title = t[:300]
        changed["title"] = a.title
    if payload.article_state is not None:
        if payload.article_state not in ARTICLE_STATES:
            raise HTTPException(400, f"article_state 取值不合法：{payload.article_state}")
        a.article_state = payload.article_state
        changed["article_state"] = payload.article_state
    if payload.origin is not None:
        if payload.origin not in ("ai", "local", "published"):
            raise HTTPException(400, f"origin 取值不合法：{payload.origin}")
        a.origin = payload.origin
        changed["origin"] = payload.origin
    if payload.source_path is not None:
        # 本地原始文件路径（本地目录/文件路径）：只做去空格和长度保护
        a.source_path = payload.source_path.strip()[:1000]
        changed["source_path"] = a.source_path
    if payload.publish_platform is not None:
        # 与导入已发布同口径：code 翻译成中文标签存 published_platforms；空串 = 清空
        label = _platform_label(payload.publish_platform.strip())
        existing = [str(p).strip() for p in (a.published_platforms or []) if str(p).strip()]
        if label and label in existing:
            # 该平台已在列表里（多平台通常来自关联链接）：保留其余平台，
            # 避免在详情里保存其他字段时把「抖音」等平台覆盖掉。"" 仍然表示清空。
            pass
        else:
            a.published_platforms = [label] if label else []
        changed["publish_platform"] = label or "（已清空）"
    # 「已追踪」必须有关联链接；没有链接时自动退回「发布中」，
    # 避免文章停在空链接的已追踪状态。
    has_link = db.query(m.ArticleLink.id).filter(
        m.ArticleLink.article_id == a.id).first() is not None
    if a.article_state == "tracked" and not has_link:
        if payload.article_state == "tracked":
            raise HTTPException(400, "请先添加关联链接，再标记为已追踪")
        a.article_state = "publishing"
        changed["article_state"] = "publishing"
    if payload.summary is not None:
        a.summary = payload.summary[:500]
        changed["summary"] = a.summary
    if payload.video_script is not None:
        a.video_script = payload.video_script[:_MAX_CONTENT_CHARS]
        changed["video_script"] = len(a.video_script or "")
    if payload.image_urls is not None:
        a.image_urls = normalize_image_urls(payload.image_urls)
        changed["image_urls"] = len(a.image_urls)
    if payload.keywords is not None:
        a.keywords = _normalize_article_text_list(payload.keywords)
        changed["keywords"] = a.keywords
    if payload.keyword_tags is not None:
        a.keyword_tags = _normalize_article_text_list(payload.keyword_tags)
        changed["keyword_tags"] = a.keyword_tags
    if payload.query_id is not None:
        a.query_id = _validate_query_id(db, a.brand_id, payload.query_id)
        changed["query_id"] = a.query_id or "（已取消关联）"
    if payload.site_synced is not None:
        if payload.site_synced not in (0, 1):
            raise HTTPException(400, "site_synced 取值不合法（0=未同步 / 1=已同步）")
        a.site_synced = payload.site_synced
        changed["site_synced"] = "已同步官网" if payload.site_synced else "未同步官网"
    a.updated_at = now_cn()
    detail = {"title": a.title, "changed": list(changed.keys())}
    if "title" in changed:
        detail["old_title"] = old_title
    _audit(db, "更新文章状态/信息", "article", a.id, detail)
    db.commit()
    return row(a)


@router.get("/articles/domain-ranking")
def article_domain_ranking(brand_id: str, days: int = 30, limit: int = 10,
                           query_id: str = "", db: Session = Depends(get_db)):
    """文章引用域名排行：citations 按 brand + 时间窗实算（对齐内容管理页右侧栏）。

    query_id 非空时只统计该提问的回答（内容管理按提问筛选时跟随）。
    """
    _brand_or_404(db, brand_id)
    cutoff = now_cn() - timedelta(days=days)
    filters = [
        m.AnswerRecord.brand_id == brand_id,
        m.AnswerRecord.collected_at >= cutoff,
        m.Citation.domain != "",
    ]
    if query_id:
        filters.append(m.AnswerRecord.prompt_id == query_id)
    rows = (
        db.query(m.Citation.domain, func.count(m.Citation.id).label("cnt"))
        .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
        .filter(*filters)
        .group_by(m.Citation.domain)
        .order_by(func.count(m.Citation.id).desc())
        .limit(max(1, min(limit, 50)))
        .all()
    )
    return {"list": [{"domain": d, "count": c} for d, c in rows],
            "days": days, "query_id": query_id}


@router.get("/articles/citation-url-ranking")
def article_citation_url_ranking(brand_id: str, days: int = 30, limit: int = 10,
                                 query_id: str = "", db: Session = Depends(get_db)):
    """AI 引用信源 URL 排行：按 citation.url 聚合，带标题与域名。

    与域名排行同一时间窗/筛选口径；query_id 非空时只统计该提问的回答。
    """
    _brand_or_404(db, brand_id)
    cutoff = now_cn() - timedelta(days=days)
    filters = [
        m.AnswerRecord.brand_id == brand_id,
        m.AnswerRecord.collected_at >= cutoff,
        m.Citation.url != "",
    ]
    if query_id:
        filters.append(m.AnswerRecord.prompt_id == query_id)
    cnt = func.count(m.Citation.id)
    rows = (
        db.query(
            m.Citation.url.label("url"),
            func.max(m.Citation.title).label("title"),
            func.max(m.Citation.domain).label("domain"),
            cnt.label("cnt"),
        )
        .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
        .filter(*filters)
        .group_by(m.Citation.url)
        .order_by(cnt.desc())
        .limit(max(1, min(limit, 50)))
        .all()
    )
    return {
        "list": [{"url": u or "", "title": t or "", "domain": d or "",
                  "count": c} for u, t, d, c in rows],
        "days": days,
        "query_id": query_id,
    }


# --------------------------------------------------------------------------
# AI 生文（写作用大模型）配置
# --------------------------------------------------------------------------
# 热门生文平台目录：接口地址 / 模型 / 参数全部预置，用户只需填 API Key。
# 目录只做"默认值来源"，库里 ai_gen_configs 只存用户改过或填过的部分。
GEN_PROVIDERS = [
    {
        "code": "deepseek", "name": "DeepSeek 深度求索", "vendor": "深度求索", "region": "国内",
        "endpoint": "https://api.deepseek.com/v1/chat/completions",
        "model": "deepseek-chat", "models": ["deepseek-chat", "deepseek-reasoner"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://platform.deepseek.com/api_keys",
        "note": "性价比高、中文长文稳定，推荐首选；deepseek-reasoner 出稿更慢但逻辑更强。",
    },
    {
        "code": "qwen", "name": "通义千问（阿里云百炼）", "vendor": "阿里云", "region": "国内",
        "endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
        "model": "qwen-plus", "models": ["qwen-plus", "qwen-max", "qwen-turbo"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://bailian.console.aliyun.com/",
        "note": "百炼平台 Key 通用；qwen-max 质量最好、qwen-turbo 最便宜。",
    },
    {
        "code": "doubao", "name": "豆包（火山方舟）", "vendor": "字节跳动", "region": "国内",
        "endpoint": "https://ark.cn-beijing.volces.com/api/v3/chat/completions",
        "model": "doubao-seed-1-6-flash-250715",
        "models": ["doubao-seed-1-6-flash-250715", "doubao-seed-1-6-250615"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://console.volcengine.com/ark",
        "note": "也可填自己在方舟创建的推理接入点 ep-xxxxxxxx，模型名一栏直接写接入点 ID。",
    },
    {
        "code": "kimi", "name": "Kimi（月之暗面）", "vendor": "月之暗面", "region": "国内",
        "endpoint": "https://api.moonshot.cn/v1/chat/completions",
        "model": "kimi-k2.6", "models": ["kimi-k2.6"],
        "params": {},
        "console": "https://platform.moonshot.cn/console/api-keys",
        "note": "现行模型只允许 temperature=1，故默认不传温度等采样参数（传了会报错）。",
    },
    {
        "code": "glm", "name": "智谱 GLM", "vendor": "智谱 AI", "region": "国内",
        "endpoint": "https://open.bigmodel.cn/api/paas/v4/chat/completions",
        "model": "glm-4.6", "models": ["glm-4.6", "glm-4-plus", "glm-4-air"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://open.bigmodel.cn/usercenter/apikeys",
        "note": "Key 形如 xxx.yyy；glm-4-air 便宜适合量产出稿。",
    },
    {
        "code": "hunyuan", "name": "腾讯混元", "vendor": "腾讯云", "region": "国内",
        "endpoint": "https://api.hunyuan.cloud.tencent.com/v1/chat/completions",
        "model": "hunyuan-turbos-latest",
        "models": ["hunyuan-turbos-latest", "hunyuan-plus-latest"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://console.cloud.tencent.com/hunyuan/api-key",
        "note": "腾讯云混元 API Key 即可，直接 OpenAI 兼容调用。",
    },
    {
        "code": "wenxin", "name": "文心一言（百度千帆）", "vendor": "百度", "region": "国内",
        "endpoint": "https://qianfan.baidubce.com/v2/chat/completions",
        "model": "ernie-4.5-turbo-128k",
        "models": ["ernie-4.5-turbo-128k", "ernie-4.0-turbo-8k"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://console.bce.baidu.com/qianfan/ais/console/apiKey",
        "note": "走千帆 v2 接口，Key 是千帆的 API Key（不是旧版 AK/SK）。",
    },
    {
        "code": "minimax", "name": "MiniMax 海螺", "vendor": "MiniMax", "region": "国内",
        "endpoint": "https://api.minimax.chat/v1/text/chatcompletion_v2",
        "model": "MiniMax-Text-01", "models": ["MiniMax-Text-01", "abab6.5s-chat"],
        "params": {"temperature": 0.7, "max_tokens": 4096},
        "console": "https://platform.minimaxi.com/user-center/basic-information/interface-key",
        "note": "接口为 v2 兼容格式，参数里不需要 top_p。",
    },
    {
        "code": "stepfun", "name": "阶跃星辰 Step", "vendor": "阶跃星辰", "region": "国内",
        "endpoint": "https://api.stepfun.com/v1/chat/completions",
        "model": "step-2-16k", "models": ["step-2-16k", "step-1-flash"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://platform.stepfun.com/interface-key",
        "note": "OpenAI 兼容；step-1-flash 便宜适合批量生成。",
    },
    {
        "code": "openai", "name": "OpenAI", "vendor": "OpenAI", "region": "海外",
        "endpoint": "https://api.openai.com/v1/chat/completions",
        "model": "gpt-4o-mini", "models": ["gpt-4o-mini", "gpt-4o", "gpt-4.1-mini"],
        "params": {"temperature": 0.7, "top_p": 0.9, "max_tokens": 4096},
        "console": "https://platform.openai.com/api-keys",
        "note": "国内直连需代理；可用自建/第三方兼容网关替换接口地址。",
    },
    {
        "code": "gemini", "name": "Google Gemini", "vendor": "Google", "region": "海外",
        "endpoint": "https://generativelanguage.googleapis.com/v1beta/openai/chat/completions",
        "model": "gemini-2.0-flash", "models": ["gemini-2.0-flash", "gemini-1.5-pro"],
        "params": {"temperature": 0.7, "max_tokens": 4096},
        "console": "https://aistudio.google.com/app/apikey",
        "note": "走官方 OpenAI 兼容端点，Key 直接用 AI Studio 生成的。",
    },
    {
        "code": "claude", "name": "Claude（经兼容网关）", "vendor": "Anthropic", "region": "海外",
        "endpoint": "https://openrouter.ai/api/v1/chat/completions",
        "model": "anthropic/claude-sonnet-4",
        "models": ["anthropic/claude-sonnet-4", "anthropic/claude-3.5-haiku"],
        "params": {"temperature": 0.7, "max_tokens": 4096},
        "console": "https://openrouter.ai/keys",
        "note": "Anthropic 官方接口不是 OpenAI 格式，默认走 OpenRouter；自建网关可换接口地址与模型名。",
    },
    {
        "code": "custom", "name": "自定义（OpenAI 兼容）", "vendor": "自建", "region": "自定义",
        "endpoint": "", "model": "", "models": [],
        "params": {"temperature": 0.7, "max_tokens": 4096},
        "console": "",
        "note": "任何 OpenAI 兼容网关都可用：vLLM、Ollama、one-api、FastGPT 等，自己填地址和模型名。",
    },
]


def _gen_provider(code: str) -> dict:
    return next((p for p in GEN_PROVIDERS if p["code"] == code), {}) or {}


def _gen_item(p: dict, cfg) -> dict:
    """目录默认值 + 库里已存值 合并成前端可直接渲染的一条。"""
    params = cfg.params if (cfg and cfg.params) else p.get("params") or {}
    return {
        "provider_code": p.get("code") or (cfg.provider_code if cfg else ""),
        "name": p.get("name") or (cfg.provider_code if cfg else ""),
        "vendor": p.get("vendor", ""),
        "region": p.get("region", ""),
        "endpoint": (cfg.endpoint if cfg and cfg.endpoint else p.get("endpoint", "")),
        "model": (cfg.model if cfg and cfg.model else p.get("model", "")),
        "models": p.get("models", []),
        "params": params,
        "api_key": (cfg.api_key if cfg else "") or "",
        "api_key_set": bool(cfg and (cfg.api_key or "").strip()),
        "enabled": bool(cfg.enabled) if cfg else True,
        "saved": bool(cfg),
        "console": p.get("console", ""),
        "note": p.get("note", ""),
        "updated_at": cfg.updated_at.isoformat() if (cfg and cfg.updated_at) else None,
    }


class AiGenConfigUpdate(BaseModel):
    enabled: bool = True
    endpoint: str = ""
    model: str = ""
    params: Optional[dict] = None
    api_key: str = ""
    clear_key: bool = False  # 显式清除已存 Key（api_key 留空默认表示"不改"）


@router.get("/ai-gen-configs")
def list_ai_gen_configs(brand_id: str, db: Session = Depends(get_db)):
    """返回全部热门生文平台（未保存的用目录默认值预填，前端只需补 API Key）。"""
    _brand_or_404(db, brand_id)
    brand = db.get(m.Brand, brand_id)
    saved = {
        c.provider_code: c
        for c in db.query(m.AiGenConfig).filter(m.AiGenConfig.brand_id == brand_id).all()
    }
    items = []
    for p in GEN_PROVIDERS:
        items.append(_gen_item(p, saved.pop(p["code"], None)))
    for code, c in saved.items():  # 目录外的历史自定义项也回显，避免丢配置
        items.append(_gen_item({"code": code, "name": code}, c))
    return {
        "list": items,
        "total": len(items),
        "configured": sum(1 for i in items if i["api_key_set"]),
        "ready": sum(1 for i in items if i["api_key_set"] and i["enabled"]),
        "default_provider": (brand.default_gen_platform or "") if brand else "",
    }


@router.put("/ai-gen-configs/{provider_code}")
def save_ai_gen_config(
    provider_code: str,
    brand_id: str,
    payload: AiGenConfigUpdate,
    db: Session = Depends(get_db),
):
    _brand_or_404(db, brand_id)
    p = _gen_provider(provider_code)
    c = (
        db.query(m.AiGenConfig)
        .filter(
            m.AiGenConfig.brand_id == brand_id,
            m.AiGenConfig.provider_code == provider_code,
        )
        .first()
    )
    if not c:
        if not p and not payload.endpoint.strip():
            raise HTTPException(404, f"生文平台 {provider_code} 不存在")
        c = m.AiGenConfig(id=_new_id(), brand_id=brand_id, provider_code=provider_code, api_key="")
        db.add(c)
    c.enabled = payload.enabled
    c.endpoint = (payload.endpoint or "").strip() or p.get("endpoint", "") or (c.endpoint or "")
    c.model = (payload.model or "").strip() or p.get("model", "") or (c.model or "")
    if payload.params is not None:
        c.params = payload.params
    elif not c.params:
        c.params = dict(p.get("params") or {})
    if payload.clear_key:
        c.api_key = ""
    elif payload.api_key.strip():  # 留空 = 保留原 Key，避免误清
        c.api_key = payload.api_key.strip()
    c.updated_at = now_cn()
    # 「启用」勾选即设为品牌默认生文渠道（单选语义：后保存的覆盖先前的）；取消勾选则清除默认
    brand = db.get(m.Brand, brand_id)
    if brand:
        if payload.enabled:
            brand.default_gen_platform = provider_code
        elif (brand.default_gen_platform or "") == provider_code:
            brand.default_gen_platform = ""
    _audit(db, f"配置 AI 生文平台 {provider_code}", "ai_gen_config", f"{brand_id}:{provider_code}",
           {"endpoint": c.endpoint, "model": c.model, "params": c.params,
            "enabled": c.enabled, "has_key": bool(c.api_key),
            "is_default_gen": bool(brand and brand.default_gen_platform == provider_code)})
    db.commit()
    return _gen_item(p, c)


@router.delete("/ai-gen-configs/{provider_code}")
def reset_ai_gen_config(provider_code: str, brand_id: str, db: Session = Depends(get_db)):
    """重置为目录预置值（删除品牌下的自定义配置，含 API Key）。"""
    _brand_or_404(db, brand_id)
    c = (
        db.query(m.AiGenConfig)
        .filter(
            m.AiGenConfig.brand_id == brand_id,
            m.AiGenConfig.provider_code == provider_code,
        )
        .first()
    )
    if not c:
        return {"ok": True, "reset": False}
    _audit(db, f"重置 AI 生文平台 {provider_code}", "ai_gen_config",
           f"{brand_id}:{provider_code}", {"model": c.model})
    brand = db.get(m.Brand, brand_id)
    if brand and (brand.default_gen_platform or "") == provider_code:
        brand.default_gen_platform = ""  # 重置的正是默认渠道时，一并清除默认
    db.delete(c)
    db.commit()
    return {"ok": True, "reset": True}


@router.post("/ai-gen-configs/{provider_code}/test")
def test_ai_gen_config(provider_code: str, brand_id: str, db: Session = Depends(get_db)):
    """用已保存的凭据发一次极短请求，验证接口/模型/Key 是否可用。"""
    import time as _time

    _brand_or_404(db, brand_id)
    c = (
        db.query(m.AiGenConfig)
        .filter(
            m.AiGenConfig.brand_id == brand_id,
            m.AiGenConfig.provider_code == provider_code,
        )
        .first()
    )
    if not c or not (c.api_key or "").strip():
        raise HTTPException(400, f"{provider_code} 还没保存 API Key，请先填写并点「保存」")
    t0 = _time.time()
    try:
        reply = _call_llm(db, brand_id, provider_code,
                          "你是接口连通性测试助手，只回复两个字：可用", "ping")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
    latency = int((_time.time() - t0) * 1000)
    _audit(db, f"测试 AI 生文平台 {provider_code}", "ai_gen_config",
           f"{brand_id}:{provider_code}", {"latency_ms": latency, "model": c.model})
    db.commit()
    return {"ok": True, "latency_ms": latency, "model": c.model, "reply": (reply or "").strip()[:80]}


# ---- 核验标准（按「品牌 + 管理员」各一条；所有管理员都能创建自己的） ----
class VerificationStandardUpdate(BaseModel):
    verification_standard: str


def _vs_target_admin(db: Session, me, admin_id: Optional[int]):
    """解析要读写的目标管理员：默认自己；超管可指定别人（代看 / 代改）。"""
    if not me:
        raise HTTPException(401, "请先登录")
    if not admin_id or int(admin_id) == me.id:
        return me
    if not me.is_super:
        raise HTTPException(403, "只能查看和修改自己的核验标准")
    a = db.get(m.AdminUser, int(admin_id))
    if not a:
        raise HTTPException(404, "管理员不存在")
    return a


@router.get("/verification-standard/owners")
def list_verification_owners(brand_id: str, db: Session = Depends(get_db)):
    """超管用：该品牌下每个管理员的填写情况（弹窗顶部「管理员」下拉的数据源）。"""
    me = get_current_admin()
    if not me or not me.is_super:
        raise HTTPException(403, "只有超级管理员可以查看所有管理员的核验标准")
    _brand_or_404(db, brand_id)
    rows = {
        r.admin_id: r
        for r in db.query(m.VerificationStandard).filter(m.VerificationStandard.brand_id == brand_id).all()
    }
    out = []
    for a in db.query(m.AdminUser).order_by(m.AdminUser.id.asc()).all():
        r = rows.get(a.id)
        out.append({
            "admin_id": a.id,
            "admin_name": a.username,
            "is_super": bool(a.is_super),
            "chars": len(r.content or "") if r else 0,
            "updated_at": r.updated_at.strftime("%Y-%m-%d %H:%M") if r and r.updated_at else "",
        })
    return {"brand_id": brand_id, "list": out}


@router.get("/verification-standard")
def get_verification_standard(brand_id: str, admin_id: Optional[int] = None, db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    me = get_current_admin()
    target = _vs_target_admin(db, me, admin_id)
    row = vs.get_row(db, brand_id, target.id)
    content = (row.content or "") if row else ""
    return {
        "brand_id": brand_id,
        "admin_id": target.id,
        "admin_name": target.username,
        "is_mine": bool(me and target.id == me.id),
        "verification_standard": content,
        "chars": len(content),
        "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row and row.updated_at else "",
    }


@router.put("/verification-standard")
def put_verification_standard(brand_id: str, payload: VerificationStandardUpdate,
                              admin_id: Optional[int] = None, db: Session = Depends(get_db)):
    """保存某管理员在该品牌下的核验标准（没有则新建）。只能改自己那套：超管可代看、不可代改。"""
    _brand_or_404(db, brand_id)
    me = get_current_admin()
    target = _vs_target_admin(db, me, admin_id)
    if me and target.id != me.id:
        raise HTTPException(403, f"该核验标准归属 {target.username}，超管也只能查看，不能代改")
    row = vs.upsert(db, brand_id, target.id, target.username, payload.verification_standard)
    chars = len(payload.verification_standard or "")
    _audit(db,
           "编辑核验标准" if (me and target.id == me.id) else f"代改核验标准（{target.username}）",
           "brand", brand_id, {"chars": chars, "admin": target.username})
    db.commit()
    return {"ok": True, "brand_id": brand_id, "admin_id": target.id, "admin_name": target.username,
            "chars": chars,
            "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row.updated_at else ""}


# ---- 参考格式（文章交付格式底线；权限模型同核验标准：品牌 + 管理员各一条） ----
class ArticleFormatUpdate(BaseModel):
    article_format: str


@router.get("/article-format/owners")
def list_article_format_owners(brand_id: str, db: Session = Depends(get_db)):
    """超管用：该品牌下每个管理员的参考格式填写情况。"""
    me = get_current_admin()
    if not me or not me.is_super:
        raise HTTPException(403, "只有超级管理员可以查看所有管理员的参考格式")
    _brand_or_404(db, brand_id)
    rows = {
        r.admin_id: r
        for r in db.query(m.ArticleFormat).filter(m.ArticleFormat.brand_id == brand_id).all()
    }
    out = []
    for a in db.query(m.AdminUser).order_by(m.AdminUser.id.asc()).all():
        r = rows.get(a.id)
        out.append({
            "admin_id": a.id,
            "admin_name": a.username,
            "is_super": bool(a.is_super),
            "chars": len(r.content or "") if r else 0,
            "updated_at": r.updated_at.strftime("%Y-%m-%d %H:%M") if r and r.updated_at else "",
        })
    return {"brand_id": brand_id, "list": out}


@router.get("/article-format")
def get_article_format(brand_id: str, admin_id: Optional[int] = None, db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    me = get_current_admin()
    target = _vs_target_admin(db, me, admin_id)
    row = db.query(m.ArticleFormat).filter(
        m.ArticleFormat.brand_id == brand_id,
        m.ArticleFormat.admin_id == target.id,
    ).first()
    content = (row.content or "") if row else ""
    return {
        "brand_id": brand_id,
        "admin_id": target.id,
        "admin_name": target.username,
        "is_mine": bool(me and target.id == me.id),
        "article_format": content,
        "chars": len(content),
        "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row and row.updated_at else "",
    }


@router.put("/article-format")
def put_article_format(brand_id: str, payload: ArticleFormatUpdate,
                       admin_id: Optional[int] = None, db: Session = Depends(get_db)):
    """保存某管理员在该品牌下的参考格式（没有则新建）。只能改自己那套：超管可代看、不可代改。"""
    _brand_or_404(db, brand_id)
    me = get_current_admin()
    target = _vs_target_admin(db, me, admin_id)
    if me and target.id != me.id:
        raise HTTPException(403, f"该参考格式归属 {target.username}，超管也只能查看，不能代改")
    row = db.query(m.ArticleFormat).filter(
        m.ArticleFormat.brand_id == brand_id,
        m.ArticleFormat.admin_id == target.id,
    ).first()
    if row is None:
        row = m.ArticleFormat(brand_id=brand_id, admin_id=target.id,
                              admin_name=target.username, content=payload.article_format or "")
        db.add(row)
    else:
        row.admin_name = target.username
        row.content = payload.article_format or ""
    chars = len(payload.article_format or "")
    _audit(db,
           "编辑参考格式" if (me and target.id == me.id) else f"代改参考格式（{target.username}）",
           "brand", brand_id, {"chars": chars, "admin": target.username})
    db.commit()
    return {"ok": True, "brand_id": brand_id, "admin_id": target.id, "admin_name": target.username,
            "chars": chars,
            "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row.updated_at else ""}


# ---- 分享链接登记（大模型回答记录：手动补录一条 AI 分享回答，先占位、后续再采集正文） ----
class ShareRecordCreate(BaseModel):
    brand_id: str
    share_url: str
    prompt_id: str = ""
    platform_code: str = ""
    query_str: str = ""
    note: str = ""


_SHARE_THUMB_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                   "(KHTML, like Gecko) Chrome/126.0 Safari/537.36")

# 2026-11-12：千问分享页 og:image 常是 648x648 通用品牌图，不能当回答缩略图。
_QWEN_DEFAULT_IMAGE_HOSTS = ("img.alicdn.com",)
_QWEN_DEFAULT_IMAGE_MARKERS = (
    "o1cn01nowy3l1hdo3aqxww8",  # 现场确认的通用品牌图 ID（小写）
    "tps-648-648",
)
# 已被判定为平台默认图的图片内容 hash；同一平台再次返回同一图片时直接过滤。
_KNOWN_DEFAULT_IMAGE_HASHES: set[str] = set()
_THUMB_IMAGE_MAX_BYTES = 2_000_000


def _image_size(data: bytes) -> tuple[int, int]:
    """从 PNG/JPEG/GIF 文件头解析宽高；未知格式返回 (0, 0)。"""
    try:
        if data[:8] == b"\x89PNG\r\n\x1a\n" and len(data) >= 24:
            width, height = struct.unpack(">II", data[16:24])
            return int(width), int(height)
        if data[:6] in (b"GIF87a", b"GIF89a") and len(data) >= 10:
            width, height = struct.unpack("<HH", data[6:10])
            return int(width), int(height)
        if data[:2] == b"\xff\xd8":
            i = 2
            while i + 9 < len(data):
                if data[i] != 0xFF:
                    i += 1
                    continue
                marker = data[i + 1]
                i += 2
                if marker in (0xD8, 0xD9):
                    continue
                if i + 2 > len(data):
                    break
                seg_len = int.from_bytes(data[i:i + 2], "big")
                if seg_len < 2:
                    break
                if marker in (0xC0, 0xC1, 0xC2, 0xC3, 0xC5, 0xC6,
                              0xC7, 0xC9, 0xCA, 0xCB, 0xCD, 0xCE, 0xCF):
                    height = int.from_bytes(data[i + 3:i + 5], "big")
                    width = int.from_bytes(data[i + 5:i + 7], "big")
                    return int(width), int(height)
                i += seg_len
    except Exception:  # noqa: BLE001 尽力而为
        pass
    return 0, 0


def _is_known_default_image_url(url: str) -> bool:
    """按域名 + 已知文件名/尺寸特征判断千问默认品牌图。"""
    raw = (url or "").strip().lower()
    if not raw:
        return False
    host = _url_host(raw)
    if not any(host == h or host.endswith("." + h)
               for h in _QWEN_DEFAULT_IMAGE_HOSTS):
        return False
    if any(marker in raw for marker in _QWEN_DEFAULT_IMAGE_MARKERS):
        return True
    # 其他尺寸相同/方形 logo：只在千问图片 CDN 上按 tps-W-H 文件名判断。
    m = re.search(r"tps-(\d{2,4})-(\d{2,4})", raw)
    if m:
        w, h = int(m.group(1)), int(m.group(2))
        if w == h and 200 <= w <= 1200:
            return True
    if re.search(r"(default|placeholder|brand[-_]?logo|share[-_]?default)", raw):
        return True
    return False


def _image_bytes(url: str) -> bytes:
    req = urllib.request.Request(url, headers={"User-Agent": _SHARE_THUMB_UA})
    with urllib.request.urlopen(req, timeout=5) as resp:
        return resp.read(_THUMB_IMAGE_MAX_BYTES)


def _fetch_share_thumb_detail(url: str) -> dict:
    """抓分享页缩略图候选并过滤平台默认图。

    返回 {"url": 可用图片地址或空串,
          "status": "ok" | "default_rejected" | "not_found",
          "rejected": [{"url": ..., "reason": ...}]}。
    """
    detail = {"url": "", "status": "not_found", "rejected": []}
    try:
        req = urllib.request.Request(url, headers={"User-Agent": _SHARE_THUMB_UA})
        with urllib.request.urlopen(req, timeout=8) as resp:
            html = resp.read(500_000).decode("utf-8", "ignore")
    except Exception:  # noqa: BLE001 尽力而为
        return detail
    candidates: list[str] = []
    for pat in (
        r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
        r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)["\']',
        r'<img[^>]+src=["\'](https?://[^"\']+\.(?:png|jpe?g|webp|gif))["\']',
    ):
        for mm in re.finditer(pat, html, re.I):
            candidate = urljoin(url, mm.group(1).strip())
            if candidate and candidate not in candidates:
                candidates.append(candidate)
    saw_rejected = False
    for candidate in candidates:
        if _is_known_default_image_url(candidate):
            saw_rejected = True
            detail["rejected"].append({"url": candidate[:500],
                                       "reason": "known_default_url"})
            # 学习内容 hash：同一张默认图换 URL 也能识别。
            try:
                digest = hashlib.sha256(_image_bytes(candidate)).hexdigest()
                _KNOWN_DEFAULT_IMAGE_HASHES.add(digest)
            except Exception:  # noqa: BLE001
                pass
            continue
        digest = ""
        width = height = 0
        try:
            data = _image_bytes(candidate)
            digest = hashlib.sha256(data).hexdigest()
            width, height = _image_size(data)
        except Exception:  # noqa: BLE001 图片下载失败不阻止使用 URL
            data = b""
        if digest and digest in _KNOWN_DEFAULT_IMAGE_HASHES:
            saw_rejected = True
            detail["rejected"].append({"url": candidate[:500],
                                       "reason": "known_default_hash"})
            continue
        host = _url_host(candidate)
        on_qwen_cdn = any(host == h or host.endswith("." + h)
                          for h in _QWEN_DEFAULT_IMAGE_HOSTS)
        if (on_qwen_cdn and width and height
                and (width, height) == (648, 648)):
            saw_rejected = True
            detail["rejected"].append({"url": candidate[:500],
                                       "reason": f"default_size_{width}x{height}"})
            if digest:
                _KNOWN_DEFAULT_IMAGE_HASHES.add(digest)
            continue
        if (on_qwen_cdn and width and height
                and width == height and 400 <= width <= 800
                and re.search(r"(logo|default|placeholder|brand)", candidate, re.I)):
            saw_rejected = True
            detail["rejected"].append({"url": candidate[:500],
                                       "reason": "logo_placeholder"})
            if digest:
                _KNOWN_DEFAULT_IMAGE_HASHES.add(digest)
            continue
        detail["url"] = candidate
        detail["status"] = "ok"
        return detail
    if saw_rejected:
        detail["status"] = "default_rejected"
    return detail


def _fetch_share_thumb(url: str) -> str:
    """兼容旧调用：返回过滤掉平台默认图后的可用缩略图地址。"""
    return _fetch_share_thumb_detail(url)["url"]


def _raw_dict(rec) -> dict:
    return dict(rec.raw) if isinstance(rec.raw, dict) else {}


def _share_thumb_source(rec) -> str:
    return str(_raw_dict(rec).get("share_thumb_source") or "")


def _set_share_thumb(rec, url: str, source: str, status: str | None = None) -> None:
    rec.share_thumb = (url or "")[:1000]
    raw = _raw_dict(rec)
    if rec.share_thumb and source:
        raw["share_thumb_source"] = source
    else:
        raw.pop("share_thumb_source", None)
    # 保留失败原因（default_rejected 等），后台据此显示“仅找到平台默认图”。
    raw["share_thumb_status"] = (status or source or "")
    rec.raw = raw


def _auto_share_thumb(rec) -> tuple[str, str]:
    """自动解析缩略图；平台默认图被拒绝后优先走真实分享页截图。

    返回 (share_thumb, thumb_status)：
      ok / screenshot / default_rejected / empty
    """
    if not (rec.share_url or "").strip():
        return "", "empty"
    info = _fetch_share_thumb_detail(rec.share_url.strip())
    if info["url"]:
        return info["url"], "ok"
    if info["status"] == "default_rejected":
        out = _SHOT_DIR / f"{rec.id}.png"
        try:
            if _capture_share_screenshot(rec.share_url.strip(), out,
                                         platform_code=rec.platform_code or ""):
                return (f"{_SHOT_URL_PREFIX}{rec.id}/share-shot.png", "screenshot")
        except Exception:  # noqa: BLE001 截图失败保持空缩略图
            pass
        return "", "default_rejected"
    return "", "empty"


@router.post("/records/share")
def create_share_record(payload: ShareRecordCreate, db: Session = Depends(get_db)):
    """登记分享链接：立即新增一条空回答记录（无正文/无提及），预览里可见链接与缩略图。"""
    _brand_or_404(db, payload.brand_id)
    url = payload.share_url.strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "分享链接需以 http(s):// 开头")
    prompt = None
    if payload.prompt_id.strip():
        prompt = db.get(m.Prompt, payload.prompt_id.strip())
        if not prompt or prompt.brand_id != payload.brand_id:
            raise HTTPException(400, "所选提问不存在或不属于当前品牌")
    platform_code = (payload.platform_code or "").strip()
    if not platform_code or platform_code == "share":
        host = (_url_host(url) or "").lower()
        for code, token in (
            ("doubao", "doubao.com"), ("deepseek", "deepseek.com"),
            ("kimi", "kimi.com"), ("qwen", "qianwen.com"),
            ("qwen", "qianwen.my.cn"), ("yuanbao", "yuanbao.tencent.com"),
            ("yuanbao", "yb.tencent.com"),
            ("chatgpt", "chatgpt.com"), ("chatgpt", "openai.com"),
            ("gemini", "gemini.google.com"), ("claude", "claude.ai"),
            ("perplexity", "perplexity.ai"),
        ):
            if host == token or host.endswith("." + token):
                platform_code = code
                break
    platform_code = platform_code or "share"
    query_str = prompt.query_str if prompt else (payload.query_str or "").strip()
    me = get_current_admin()
    rec = m.AnswerRecord(
        id=_new_id(), brand_id=payload.brand_id,
        prompt_id=(prompt.id if prompt else None),
        platform_code=platform_code,
        query_str=query_str,
        answer_text="", rank=0, sentiment="neutral", mentioned=False,
        share_url=url, share_thumb="",
        surface="", collected_at=now_cn(),
        owner_admin_id=(me.id if me else 0) or 0,
        owner_admin_name=(me.username if me else "") or "",
        raw={"share_note": (payload.note or "").strip()},
    )
    db.add(rec)
    db.flush()
    thumb, thumb_status = _auto_share_thumb(rec)
    _set_share_thumb(rec, thumb,
                     "screenshot" if thumb_status == "screenshot" else "auto",
                     status=thumb_status)
    _audit(db, "登记分享链接", "record", rec.id,
           {"platform": rec.platform_code, "thumb": bool(rec.share_thumb),
            "thumb_status": thumb_status})
    db.commit()
    return {"ok": True, "record": {
        "id": rec.id, "brand_id": rec.brand_id, "platform_code": rec.platform_code,
        "share_url": rec.share_url, "share_thumb": rec.share_thumb,
        "thumb_status": thumb_status,
        "prompt_id": rec.prompt_id, "query_str": rec.query_str,
        "collected_at": now_cn().strftime("%Y-%m-%d %H:%M"),
    }}


class ShareThumbUpdate(BaseModel):
    url: str = ""


@router.patch("/records/{answer_id}/share-thumb")
def update_share_thumb(answer_id: str, payload: ShareThumbUpdate, db: Session = Depends(get_db)):
    """补抓/手动填分享缩略图。url 为空 = 服务端重新抓分享页（og:image 等，
    平台默认品牌图会被过滤并改走真实分享页截图）；传 url = 手动指定图片地址，
    手动图优先级最高，后续自动抓图不会覆盖。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    url = (payload.url or "").strip()
    if url:
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "图片地址需以 http(s):// 开头")
        # 用户手动填图优先级最高：后续自动抓图不得覆盖。
        _set_share_thumb(rec, url, "manual", status="manual")
        source = "manual"
        thumb_status = "manual"
    else:
        if not rec.share_url:
            raise HTTPException(400, "该记录没有分享链接，无法抓取缩略图")
        if _share_thumb_source(rec) == "manual" and rec.share_thumb:
            # 自动补抓不能覆盖用户显式设置的图片。
            return {"ok": True, "share_thumb": rec.share_thumb,
                    "source": "manual", "thumb_status": "manual"}
        thumb, thumb_status = _auto_share_thumb(rec)
        _set_share_thumb(rec, thumb,
                         "screenshot" if thumb_status == "screenshot" else "auto",
                         status=thumb_status)
        source = "screenshot" if thumb_status == "screenshot" else "fetch"
    _audit(db, "补抓分享缩略图" if source != "manual" else "手动填分享缩略图",
           "record", rec.id, {"ok": bool(rec.share_thumb),
                              "thumb_status": thumb_status})
    db.commit()
    return {"ok": True, "share_thumb": rec.share_thumb, "source": source,
            "thumb_status": thumb_status}


class ShareUrlUpdate(BaseModel):
    share_url: str = ""
    fetch_thumb: bool = True


class RecordPromptUpdate(BaseModel):
    prompt_id: str = ""


@router.patch("/records/{answer_id}/prompt")
def update_record_prompt(answer_id: str, payload: RecordPromptUpdate,
                         db: Session = Depends(get_db)):
    """修改分享记录关联的提问；prompt_id 为空表示取消关联。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    prompt_id = (payload.prompt_id or "").strip()
    prompt = None
    if prompt_id:
        prompt = db.get(m.Prompt, prompt_id)
        if not prompt or prompt.brand_id != rec.brand_id:
            raise HTTPException(400, "所选提问不存在或不属于当前品牌")
    old_prompt_id = rec.prompt_id or ""
    rec.prompt_id = prompt.id if prompt else None
    rec.query_str = prompt.query_str if prompt else ""
    if prompt:
        collector.apply_query_owner(rec, prompt)
    _audit(db, "修改记录关联提问", "record", rec.id,
           {"old_prompt_id": old_prompt_id, "new_prompt_id": rec.prompt_id or ""})
    db.commit()
    return {
        "ok": True, "id": rec.id, "prompt_id": rec.prompt_id or "",
        "query_str": rec.query_str or "",
    }


@router.patch("/records/{answer_id}/share-url")
def update_share_url(answer_id: str, payload: ShareUrlUpdate, db: Session = Depends(get_db)):
    """给已有记录补填 / 修改分享链接（预览弹窗里无链接时直接粘贴，不新增记录）。
    fetch_thumb=True 时顺带抓一张缩略图；抓不到不影响链接保存（可再手动填图）。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    url = (payload.share_url or "").strip()
    if not url.startswith(("http://", "https://")):
        raise HTTPException(400, "分享链接需以 http(s):// 开头")
    old = (rec.share_url or "").strip()
    changed = old != url
    rec.share_url = url[:1000]
    thumb_status = "kept"
    if changed:
        # 链接换过之后旧缩略图（含用户手填图）一律不再对应新回答，先清空。
        _set_share_thumb(rec, "", "", status="cleared")
        thumb_status = "cleared"
    manual_current = _share_thumb_source(rec) == "manual" and bool(rec.share_thumb)
    if payload.fetch_thumb and (changed or not manual_current):
        thumb, thumb_status = _auto_share_thumb(rec)
        _set_share_thumb(rec, thumb,
                         "screenshot" if thumb_status == "screenshot" else "auto",
                         status=thumb_status)
    _audit(db, "修改分享链接" if old else "补充分享链接", "record", rec.id,
           {"old": old[:300], "new": rec.share_url, "thumb": bool(rec.share_thumb),
            "thumb_status": thumb_status})
    db.commit()
    return {"ok": True, "share_url": rec.share_url,
            "share_thumb": rec.share_thumb or "", "thumb_status": thumb_status}


@router.delete("/records/{answer_id}")
def delete_answer_record(answer_id: str, db: Session = Depends(get_db)):
    """删除一条回答记录（仅超级管理员）。

    级联删品牌提及/引用信源/本回答的商品卡出现记录与本地截图；
    共享商品卡保留并回填到剩余最新出现，独占商品卡才删除实体（P0-D）。
    最后重算该品牌指标。"""
    me = get_current_admin()
    if not me or not me.is_super:
        raise HTTPException(403, "只有超级管理员可以删除回答记录")
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    brand_id = rec.brand_id
    mention_n = db.query(m.AnswerMention).filter(
        m.AnswerMention.answer_id == answer_id).delete()
    cite_n = db.query(m.Citation).filter(
        m.Citation.answer_id == answer_id).delete()
    # P0-D：只删该回答的出现记录；共享卡片保留并回填到剩余最新出现，
    # 仅当卡片已无任何出现记录时才删除实体。
    card_stats = product_card_service.detach_answers(db, [answer_id])
    card_n = int(card_stats["deleted_cards"])
    db.delete(rec)
    db.flush()
    for _bid in card_stats["brand_ids"]:
        product_card_service.sync_stores(db, _bid)
    try:  # 级联删本地截图/分享页快照，失败不影响记录删除
        for _img in (_SHOT_DIR / f"{answer_id}.png", _SHOT_DIR / f"answer_{answer_id}.png"):
            _img.unlink(missing_ok=True)
        from ..share_snapshot import snapshot_dir
        shutil.rmtree(snapshot_dir(answer_id), ignore_errors=True)
    except Exception:  # noqa: BLE001
        pass
    _audit(db, "删除回答记录", "record", answer_id,
           {"brand": brand_id, "citations": cite_n, "cards": card_n,
            "cards_relinked": int(card_stats["relinked_cards"])})
    db.commit()
    try:
        recompute_run(brand_id=brand_id)
    except Exception:  # noqa: BLE001 指标重算失败不回滚已删数据
        pass
    return {"ok": True, "id": answer_id,
            "removed": {
                "citations": cite_n,
                "product_cards": card_n,
                "product_cards_relinked": int(card_stats["relinked_cards"]),
                "product_card_links": int(card_stats["removed_links"]),
            }}


# ---- 分享页截图：豆包等 AI 分享页为浏览器渲染，只能用无头 Chromium 截屏当缩略图 ----
from ..share_shot import SHOT_DIR as _SHOT_DIR  # /app/backend/data/share_shots（挂载持久化）
from ..share_shot import SHOT_URL_PREFIX as _SHOT_URL_PREFIX


def _capture_share_screenshot(url: str, out_path: Path,
                              platform_code: str = "") -> bool:
    """委托公共截图服务（backend/app/share_shot.py）：tmp + 原子替换 + 正文有效性判定。
    成功返回 True；失败时目标文件保持原状（不破坏已有好图）。
    platform_code 用于百度AI+ 等平台按卡片区域裁剪。"""
    from ..share_shot import capture as _ss_capture
    return _ss_capture(url, out_path, platform_code=platform_code)["ok"]


@router.post("/records/{answer_id}/share-shot")
def capture_share_shot(answer_id: str, db: Session = Depends(get_db)):
    """给分享页截屏并存盘（约 10~15 秒）；成功后 share_thumb 指向下发接口。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    if not (rec.share_url or "").strip():
        raise HTTPException(400, "该记录没有分享链接")
    out = _SHOT_DIR / f"{answer_id}.png"
    if not _capture_share_screenshot(rec.share_url.strip(), out,
                                     platform_code=rec.platform_code or ""):
        raise HTTPException(502, "截图失败：分享页打开超时、被拦截或已失效（可改用「手动填图」）")
    _set_share_thumb(
        rec, f"{_SHOT_URL_PREFIX}{answer_id}/share-shot.png", "screenshot",
        status="screenshot")
    _audit(db, "分享页截图", "record", rec.id,
           {"bytes": out.stat().st_size, "thumb_status": "screenshot"})
    db.commit()
    return {"ok": True, "share_thumb": rec.share_thumb,
            "thumb_status": "screenshot"}


@router.get("/records/{answer_id}/share-page.png")
def share_snapshot_image(answer_id: str, db: Session = Depends(get_db)):
    """本地复刻分享页的完整截图（?t= 鉴权同 share-page）。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    from ..share_snapshot import snapshot_dir
    png = snapshot_dir(answer_id) / "page.png"
    if not png.is_file():
        raise HTTPException(404, "本地快照尚未生成")
    return FileResponse(png, media_type="image/png",
                        headers={"Cache-Control": "no-store"})


@router.get("/records/{answer_id}/share-shot.png")
def share_shot_image(answer_id: str, request: Request, t: str = "", db: Session = Depends(get_db)):
    """下发分享页截图。<img> 标签带不了 Authorization 头，允许 ?t=<后台登录token>；fetch 复制场景接受 Bearer 头。"""
    _auth = request.headers.get("Authorization", "")
    _bearer = _auth[7:].strip() if _auth.startswith("Bearer ") else ""
    info = TOKENS.get(_bearer or t or "")
    if not info or info["exp"] < now_cn():
        raise HTTPException(401, "未登录或登录已过期")
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec or (rec.share_thumb or "") != f"{_SHOT_URL_PREFIX}{answer_id}/share-shot.png":
        raise HTTPException(404, "screenshot not found")
    _assert_brand_access(rec.brand_id or "")
    f = (_SHOT_DIR / f"{answer_id}.png").resolve()
    if f.parent != _SHOT_DIR.resolve() or not f.is_file():
        raise HTTPException(404, "screenshot file missing")
    return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-store"})


@router.get("/records/{answer_id}/share-page")
def share_snapshot_page(answer_id: str, db: Session = Depends(get_db)):
    """本地复刻的分享页：完整页面截图 + 原始链接。

    分享链接可能过期或被平台限流，这里始终展示采集时存下的本地快照。
    ?t=<后台登录token> 鉴权已在 auth_admin._resolve_token 放行。
    """
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    from ..share_snapshot import page_html
    page = page_html(answer_id, rec.query_str or "分享页")
    if page is None:
        raise HTTPException(404, "本地快照尚未生成")
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@router.get("/records/statistics.xlsx")
def records_statistics_xlsx(
    brand_id: str,
    prompt_id: str = "",
    platform: str = "",
    start: str = "",
    end: str = "",
    range_key: str = Query("", alias="range"),
    db: Session = Depends(get_db),
):
    """回答记录「统计分析」Excel（按回答记录页当前筛选条件）。

    四张表：当前筛选统计（提及率/排名/正面率/准确率/信源引用）、
    前 2 期对比、负面情况要点、负面信源列表。
    """
    _brand_or_404(db, brand_id)
    from ..records_stats import build_records_statistics

    data = build_records_statistics(db, brand_id, prompt_id, platform,
                                    start, end, range_key)
    filename = f"records-statistics-{now_cn():%Y%m%d-%H%M%S}.xlsx"
    return Response(
        content=data,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )


class AnswerShotBody(BaseModel):
    html: str
    query: str = ""
    platform_label: str = ""


def _capture_answer_html(answer_html: str, query: str, platform_label: str = "", out_path: Path = None) -> bool:
    """把后台渲染好的 AI 回答 HTML 排版成一张对话长图（服务端 Playwright 存盘）。"""
    import logging
    out_path.parent.mkdir(parents=True, exist_ok=True)
    _e = lambda t: str(t or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
    doc = (
        '<!DOCTYPE html><html><head><meta charset="utf-8"><style>'
        "body { font-family: -apple-system,'PingFang SC','Microsoft YaHei','Helvetica Neue',sans-serif;"
        " background:#f0f2f5; margin:0; color:#1e293b; }"
        ".wrap { width: 860px; padding: 28px 30px; box-sizing: border-box; }"
        ".qrow { display: flex; justify-content: flex-end; margin-bottom: 22px; }"
        ".q { max-width: 80%; background: linear-gradient(135deg,#4f6ef7,#7c5cf7); color:#fff;"
        " padding: 12px 18px; border-radius: 14px 14px 4px 14px; font-size: 16px;"
        " line-height: 1.6; box-shadow: 0 2px 10px rgba(79,110,247,.3); }"
        ".plat { font-size: 12px; color:#8a94a6; margin: 0 0 6px 4px; }"
        ".card { background:#fff; border-radius: 4px 16px 16px 16px;"
        " box-shadow: 0 1px 8px rgba(15,23,42,.08); padding: 20px 24px; }"
        ".meta { font-size: 11px; color:#b0b9c6; text-align: center; margin-top: 18px; }"
        ".ans { font-size: 14px; line-height: 1.9; }"
        ".ans h2,.ans h3,.ans h4,.ans h5 { margin: 16px 0 8px; line-height: 1.4; color:#0f172a; }"
        ".ans p { margin: 8px 0; } .ans ul,.ans ol { margin: 8px 0; padding-left: 24px; }"
        ".ans li { margin: 5px 0; }"
        ".ans blockquote { margin:10px 0; padding:8px 12px; border-left:3px solid #c7d2fe;"
        " background:#f5f7ff; color:#475569; border-radius:0 8px 8px 0; }"
        ".ans code { background:#eef2f7; padding:1px 5px; border-radius:4px; font-size:13px; }"
        ".ans a { color:#2563eb; text-decoration:none; }"
        ".ans table { border-collapse: collapse; margin: 12px 0; width: 100%; }"
        ".ans td,.ans th { border:1px solid #e2e8f0; padding: 7px 10px; font-size: 12.5px;"
        " line-height: 1.7; text-align: left; vertical-align: top; }"
        ".ans th { background:#f8fafc; font-weight: 700; }"
        "</style></head><body><div class=\'wrap\'>"
        '<div class="qrow"><div class="q">' + _e(query) + "</div></div>"
        '<div class="plat">' + _e(platform_label or "") + "</div>"
        '<div class="card"><div class="ans">' + answer_html + "</div></div>"
        '<div class="meta">AI 问答对话截图 · GEO Monitor 生成 · ' + _e(datetime.now().strftime("%Y-%m-%d %H:%M")) + "</div>"
        "</div></body></html>"
    )
    tmp = out_path.with_suffix(".html")
    tmp.write_text(doc, encoding="utf-8")
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page(viewport={"width": 920, "height": 900},
                                    locale="zh-CN", device_scale_factor=2)
            try:
                page.goto(tmp.as_uri(), wait_until="load")
                page.wait_for_timeout(700)
                page.screenshot(path=str(out_path), full_page=True)
            finally:
                browser.close()
        ok = out_path.exists() and out_path.stat().st_size > 2000
        if not ok:
            logging.getLogger("uvicorn.error").warning("answer screenshot too small: %s", out_path)
        return ok
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("uvicorn.error").warning("answer screenshot failed: %s", exc)
        return False
    finally:
        try:
            tmp.unlink()
        except Exception:
            pass


def _extract_share_answer(url: str) -> str:
    """无头 Chromium 打开分享页，提取正文（去掉平台头部杂项与尾部按钮）。"""
    import logging
    import re
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page(
                viewport={"width": 1280, "height": 900},
                locale="zh-CN",
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
            )
            try:
                page.goto(url, timeout=30000, wait_until="domcontentloaded")
                page.wait_for_timeout(6000)  # 等 SPA 渲染出正文
                # 只从回答容器取正文；取不到才回退 body，避免把侧栏/推荐当正文
                from urllib.parse import urlparse
                from ..collector_browser import PLATFORM_SELECTORS
                host = (urlparse(url).hostname or "").lower()
                code = next((c for c in ("doubao", "deepseek", "qwen", "kimi", "yuanbao")
                             if c in host), "")
                preset = PLATFORM_SELECTORS.get(code) or {}
                candidates = [preset.get("answer") or ""] + list(preset.get("answer_candidates") or [])
                candidates += [".answer-common-card", "[class*='markdown']", "main"]
                text = ""
                for target in candidates:
                    if not target:
                        continue
                    try:
                        loc = page.locator(target)
                        if not loc.count():
                            continue
                        candidate = loc.last.inner_text(timeout=5000)
                        if len(candidate.strip()) >= 50:
                            text = candidate
                            break
                    except Exception:  # noqa: BLE001
                        continue
                if not text:
                    text = page.inner_text("body")
            finally:
                browser.close()
    except Exception as exc:  # noqa: BLE001
        logging.getLogger("uvicorn.error").warning("share fetch failed %s: %s", url, exc)
        return ""
    text = (text or "").replace("\r\n", "\n").strip()
    if not text:
        return ""
    # 平台头部分隔标记：豆包「已完成思考，参考 N 篇资料」/千问「已完成分析，共参考 N 篇资料」/DeepSeek「搜索到 N 个网页」
    pat = re.compile(r"已完成[^\n]{0,30}资料|搜索到\s*\d+\s*个网页")
    mm = pat.search(text)
    if mm:
        end = text.find("\n", mm.end())
        text = text[end + 1:] if end >= 0 else ""
    # 去尾部按钮/装饰行
    junk = {"复制", "分享", "重新生成", "继续问", "换个说法", "点赞", "点踩", "下载APP",
            "登录", "反馈", "举报", "收起", "展开"}
    lines = text.split("\n")
    while lines and (lines[-1].strip() in junk or not lines[-1].strip()):
        lines.pop()
    return "\n".join(lines).strip()[:20000]


@router.get("/collect-rules")
def get_collect_rules():
    """采集规则（只读）：问答正文、分享链接、信源、标题、平台。"""
    return {"rules": COLLECT_RULES}


class ArticleRuleIn(BaseModel):
    remark: str | None = None
    admin_id: int | None = None


@router.get("/article-rules")
def get_article_rules(db: Session = Depends(get_db)):
    """自定义文章规则：每个管理员一条补充要求文本（独立表 article_rule_configs，与采集规则无关）。

    普通管理员只看自己那条；超管可查看全部管理员并可代改。"""
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    q = db.query(m.ArticleRuleConfig)
    if not me.is_super:
        q = q.filter(m.ArticleRuleConfig.owner_admin_id == me.id)  # 非超管只看自己
    rows = {r.owner_admin_id: r for r in q.all()}
    admins = [{"admin_id": a.id, "admin_name": a.username, "is_super": bool(a.is_super)}
              for a in db.query(m.AdminUser).order_by(m.AdminUser.id.asc()).all()]
    if not me.is_super:
        admins = [a for a in admins if a["admin_id"] == me.id]
    rules = []
    for a in admins:
        r = rows.get(a["admin_id"])
        rules.append({
            "admin_id": a["admin_id"], "admin_name": a["admin_name"], "is_super": a["is_super"],
            "remark": (r.remark or "") if r else "",
            "updated_at": str(r.updated_at or "") if r else "",
        })
    return {"is_super": bool(me and me.is_super), "admins": admins, "rules": rules}


@router.put("/article-rules")
def update_article_rule(payload: ArticleRuleIn, db: Session = Depends(get_db)):
    """编辑自定义文章规则（每管理员一条）。普通管理员只能改自己的；超管可带 admin_id 代改。"""
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    target = int(payload.admin_id or 0) or me.id
    if target != me.id and not me.is_super:
        raise HTTPException(403, "只有超级管理员可以修改其他管理员的文章规则")
    target_admin = db.get(m.AdminUser, target)
    if not target_admin:
        raise HTTPException(404, f"管理员不存在：{target}")
    remark = (payload.remark or "").strip()
    if len(remark) > 5000:
        raise HTTPException(400, "文章规则最多 5000 字")
    row = (db.query(m.ArticleRuleConfig)
           .filter(m.ArticleRuleConfig.owner_admin_id == target).first())
    created = row is None
    if created:
        row = m.ArticleRuleConfig(id=_new_id(), owner_admin_id=target,
                                  owner_admin_name=target_admin.username)
        db.add(row)
    row.remark = remark
    row.owner_admin_name = target_admin.username
    db.commit()
    db.refresh(row)
    _audit(db, "修改自定义文章规则", "article_rule", str(target),
           {"admin": target_admin.username, "remark_len": len(remark)})
    db.commit()  # _audit 只 add 不 commit，需再次提交
    return {"created": created, "admin_id": target, "admin_name": target_admin.username,
            "remark": row.remark or "", "updated_at": str(row.updated_at or "")}


class FetchShareBody(BaseModel):
    overwrite: bool = False


def _is_stub_text(t: str) -> bool:
    """疑似抓取不完整：正文只剩搜索引导文案（与前端 stubAnswerInfo 同口径）。"""
    t = (t or "").strip()
    if not t:
        return False
    core = "".join(ln for ln in t.splitlines()
                   if not re.match(r"^\s*(搜索|筛选|检索|思考|已搜索|正在搜索|参考|资料|来源|相关推荐|内容由|继续)", ln))
    core = re.sub(r"\s+", "", core)
    return len(t) < 60 or len(core) < 50


@router.post("/records/{answer_id}/fetch-share")
def fetch_share_content(answer_id: str, payload: FetchShareBody | None = None, db: Session = Depends(get_db)):
    """抓取分享链接的对话正文并填充；只保留正文/分享链接/信源/标题/平台，不做分析。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    url = (rec.share_url or "").strip()
    if not url:
        raise HTTPException(400, "该记录没有分享链接")
    if (rec.answer_text or "").strip() and not _is_stub_text(rec.answer_text) \
            and not (payload and payload.overwrite):
        raise HTTPException(400, "该记录已有完整正文，不再重复抓取（疑似抓取不完整的记录会自动放行）")
    text = _extract_share_answer(url)
    if len(text) < 50:
        raise HTTPException(502, "抓取失败：分享页打开超时、已失效或未渲染出正文")
    rec.answer_text = text
    # 只更新正文；历史打标数据保留，不再生成/清理
    rec.raw = dict(rec.raw or {}) | {"fetched_from_share": True}
    db.commit()
    _audit(db, "分享链接抓取填充", "record", rec.id, {"chars": len(text)})
    db.commit()
    return {"ok": True, "chars": len(text)}


@router.post("/records/{answer_id}/answer-shot")
def capture_answer_shot(answer_id: str, payload: AnswerShotBody, db: Session = Depends(get_db)):
    """一键生成对话截图：接收后台渲染好的回答 HTML，服务端排版截成长图并返回下发地址。"""
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    answer_html = (payload.html or "").strip()
    if not answer_html:
        raise HTTPException(400, "该记录没有回答正文")
    out = _SHOT_DIR / f"answer_{answer_id}.png"
    tmp_out = out.with_suffix(".tmp.png")  # 先写临时文件，成功再原子替换：失败时保留旧图
    if not _capture_answer_html(answer_html[:600_000], payload.query, str(payload.platform_label or ""), tmp_out):
        tmp_out.unlink(missing_ok=True)
        raise HTTPException(502, "截图生成失败，请稍后重试")
    tmp_out.replace(out)
    _audit(db, "对话截图", "record", rec.id, {"bytes": out.stat().st_size})
    db.commit()
    return {"ok": True, "url": f"{_SHOT_URL_PREFIX}{answer_id}/answer-shot.png"}


@router.get("/records/{answer_id}/answer-shot.png")
def answer_shot_image(answer_id: str, request: Request, t: str = ""):
    """下发对话截图。<img>/灯箱带不了 Authorization 头，允许 ?t=；fetch 场景接受 Bearer 头。"""
    _auth = request.headers.get("Authorization", "")
    _bearer = _auth[7:].strip() if _auth.startswith("Bearer ") else ""
    info = TOKENS.get(_bearer or t or "")
    if not info or info["exp"] < now_cn():
        raise HTTPException(401, "未登录或登录已过期")
    f = (_SHOT_DIR / f"answer_{answer_id}.png").resolve()
    if f.parent != _SHOT_DIR.resolve() or not f.is_file():
        raise HTTPException(404, "screenshot not found")
    return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-store"})


# ---- 内容归属划归（仅超管；0 = 取消归属，回到「未归属」公共池） ----
class OwnerAssignBody(BaseModel):
    admin_id: int = 0


def _owner_pair(db: Session, admin_id: int) -> tuple[int, str]:
    if not admin_id:
        return 0, ""
    a = db.get(m.AdminUser, admin_id)
    if not a:
        raise HTTPException(404, "管理员不存在")
    return a.id, a.username


def _require_super_for_owner() -> None:
    me = get_current_admin()
    if not me or not me.is_super:
        raise HTTPException(403, "只有超级管理员可以划归内容归属")


def _require_super_only(action: str, message: str = "") -> None:
    """删除类等不可逆动作只允许超管；普通管理员要清理请找超管。"""
    me = get_current_admin()
    if not me or not me.is_super:
        raise HTTPException(
            403, message or f"只有超级管理员可以{action}，如需清理请联系超级管理员")


@router.patch("/articles/{article_id}/owner")
def assign_article_owner(article_id: str, payload: OwnerAssignBody, db: Session = Depends(get_db)):
    _require_super_for_owner()
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "文章不存在")
    a.owner_admin_id, a.owner_admin_name = _owner_pair(db, payload.admin_id)
    _audit(db, "划归内容归属", "article", article_id,
           {"owner": a.owner_admin_name or "未归属"})
    db.commit()
    return {"ok": True, "owner_admin_id": a.owner_admin_id, "owner_admin_name": a.owner_admin_name}


@router.patch("/materials/{material_id}/owner")
def assign_material_owner(material_id: str, payload: OwnerAssignBody, db: Session = Depends(get_db)):
    _require_super_for_owner()
    x = db.get(m.Material, material_id)
    if not x:
        raise HTTPException(404, "素材不存在")
    x.owner_admin_id, x.owner_admin_name = _owner_pair(db, payload.admin_id)
    _audit(db, "划归素材归属", "material", material_id,
           {"owner": x.owner_admin_name or "未归属"})
    db.commit()
    return {"ok": True, "owner_admin_id": x.owner_admin_id, "owner_admin_name": x.owner_admin_name}


@router.patch("/style-profiles/{profile_id}/owner")
def assign_style_profile_owner(profile_id: str, payload: OwnerAssignBody, db: Session = Depends(get_db)):
    """已禁用：风格画像归属固定为创建人，超管只能代改内容，不能划归归属。

    保留路由只为让旧页面缓存不报 404。
    """
    raise HTTPException(403, "风格画像不支持划归归属：归属固定为创建人，超管可代改内容")


@router.patch("/verification-standard/owner")
def assign_verification_owner(brand_id: str, payload: OwnerAssignBody, db: Session = Depends(get_db)):
    """已废弃：核验标准改为「品牌 + 管理员」各一条，超管直接在弹窗顶部切换管理员代改。

    保留接口只为让旧页面缓存不报 404，直接告知正确做法。
    """
    raise HTTPException(410, "核验标准已改为每个管理员各一条，请在核验标准弹窗顶部选择管理员后直接修改保存")


# ---- 品牌级默认采集平台（提问未单独勾选时的默认渠道；空 = 跟随 AI 采集设置） ----
class CollectPlatformsUpdate(BaseModel):
    platforms: list[str] = []
    # True = 同时清空全部提问各自的平台勾选，让所有提问统一跟随品牌默认
    apply_all: bool = False


@router.get("/collect-platforms")
def get_collect_platforms(brand_id: str, db: Session = Depends(get_db)):
    b = _brand_or_404(db, brand_id)
    return {"brand_id": brand_id, "platforms": [x for x in (b.collect_platforms or []) if x]}


@router.put("/collect-platforms")
def put_collect_platforms(brand_id: str, payload: CollectPlatformsUpdate, db: Session = Depends(get_db)):
    b = _brand_or_404(db, brand_id)
    # 只保留平台表里存在的 code，未知值丢弃
    valid = {p.code for p in db.query(m.Platform).all()}
    plats = [x for x in (payload.platforms or []) if x in valid]
    # 去重保序
    plats = list(dict.fromkeys(plats))
    b.collect_platforms = plats
    cleared = 0
    if payload.apply_all:
        # 清空该品牌所有提问的单独平台勾选 → 全部统一跟随品牌默认
        for p in db.query(m.Prompt).filter(m.Prompt.brand_id == brand_id).all():
            if p.platforms:
                p.platforms = []
                cleared += 1
    _audit(db, "设置采集平台", "brand", brand_id, {"platforms": plats, "apply_all": payload.apply_all, "cleared_prompts": cleared})
    db.commit()
    return {"ok": True, "brand_id": brand_id, "platforms": plats, "cleared_prompts": cleared}


# ---- AI 生成文章：后台任务 + 轮询（模式对齐 PROMPT_RUN_JOB） ----
def _resolve_llm_config(db: Session, brand_id: str, provider_code: str) -> dict:
    """取生文凭据：优先「AI 生文」配置，回退到「AI 采集设置」里的同平台配置。"""
    c = (
        db.query(m.AiGenConfig)
        .filter(
            m.AiGenConfig.brand_id == brand_id,
            m.AiGenConfig.provider_code == provider_code,
        )
        .first()
    )
    if c and ((c.endpoint or "").strip() or (c.api_key or "").strip()):
        p = _gen_provider(provider_code)
        return {
            "endpoint": (c.endpoint or "").strip() or p.get("endpoint", ""),
            "model": (c.model or "").strip() or p.get("model", "") or provider_code,
            "params": dict(c.params or {}),
            "api_key": (c.api_key or "").strip(),
            "enabled": c.enabled,
            "source": "AI 生文设置",
        }
    c2 = (
        db.query(m.BrandPlatformConfig)
        .filter(
            m.BrandPlatformConfig.brand_id == brand_id,
            m.BrandPlatformConfig.platform_code == provider_code,
        )
        .first()
    )
    ec = (c2.execution_config if c2 and c2.execution_config else {}) or {}
    return {
        "endpoint": ec.get("endpoint") or "",
        "model": ec.get("model") or provider_code,
        "params": dict(ec.get("params") or {}),
        "api_key": ec.get("api_key") or "",
        "enabled": True,
        "source": "AI 采集设置",
    }


def _call_llm(db: Session, brand_id: str, platform_code: str, system: str, user: str,
              timeout: int | None = None) -> str:
    """OpenAI 兼容对话调用；凭据优先取 ai_gen_configs，回退 brand_platform_configs。

    timeout 显式传入时优先，否则用平台配置里的 timeout（默认 180 秒）。
    """
    import json as _json

    import urllib.error
    import urllib.request

    cfg = _resolve_llm_config(db, brand_id, platform_code)
    if not cfg["endpoint"] or not cfg["api_key"]:
        raise RuntimeError(f"平台 {platform_code} 未配置接口地址或 API Key，请到「设置 → AI 生文」填写")
    params = {k: v for k, v in (cfg["params"] or {}).items() if k not in ("timeout",)}
    body = {"model": cfg["model"] or platform_code,
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}]}
    body.update(params)
    req = urllib.request.Request(
        cfg["endpoint"],
        data=_json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg['api_key']}"},
        method="POST",
    )
    try:
        wait = int(timeout or (cfg["params"] or {}).get("timeout") or 180)
        with urllib.request.urlopen(req, timeout=wait) as resp:
            data = _json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:300]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"网络错误: {exc.reason}") from exc
    if isinstance(data.get("error"), dict):
        raise RuntimeError(f"接口报错: {data['error'].get('message', '')[:200]}")
    choices = data.get("choices") or []
    text = ""
    if choices:
        content = (choices[0].get("message") or {}).get("content")
        if isinstance(content, list):
            text = "\n".join(seg.get("text", "") for seg in content if isinstance(seg, dict))
        elif isinstance(content, str):
            text = content
    if not text:
        output = data.get("output") or {}
        if isinstance(output, dict):
            text = output.get("text") or ""
    if not (text or "").strip():
        raise RuntimeError("接口返回为空，请检查模型名与参数")
    return text.strip()


def _build_article_prompt(profile, materials: list, brand_name: str, topic: str, query_str: str = "", verify_std: str = "") -> tuple[str, str]:
    """system = 写作硬约束（画像字段 + 核验标准），user = 主题/目标提问 + 素材。"""
    import json as _json

    system_lines = [
        f"你是资深的 GEO（生成式引擎优化）内容写手，现在为品牌「{brand_name}」撰写一篇发布在官方渠道的文章。",
        "综合参考素材、目标提问与风格画像，按下方核验标准写一篇 90 分水平的文章：结构清晰、有可核验的事实与数据口径、自然融入品牌与产品信息，输出正文（Markdown），不要输出额外解释。",
    ]
    if query_str:
        system_lines.append(
            f"【目标提问】{query_str}\n"
            "这篇文章要成为对上述提问的最佳回答：正面回应提问意图，让 AI 引擎在回答该问题时最有可能引用本文。"
        )
    if verify_std.strip():
        system_lines.append(
            f"【核验标准（品牌级，满分 100）】\n{verify_std.strip()}\n"
            "写完逐项按此核验标准自检，目标总分 90 分以上：每个维度的要求都要达标，证据不足的维度回到参考资料补强，宁可少写也不要出现无法核验的表述。"
        )
    if profile:
        system_lines.append(f"本篇按风格画像「{profile.name}」写作：")
        skel = profile.structure_skeleton
        if skel:
            skel_txt = "\n".join(
                (x.get("title", "") if isinstance(x, dict) else str(x)) for x in skel
            ) if isinstance(skel, list) else str(skel)
            system_lines.append(f"【结构骨架】\n{skel_txt}")
        for label, val in (("实体口径", profile.entity_rules), ("证据规则", profile.evidence_rules)):
            if val:
                system_lines.append(f"【{label}】{_json.dumps(val, ensure_ascii=False) if isinstance(val, (dict, list)) else str(val)}")
        if profile.tone_boundary:
            system_lines.append(f"【语言边界】{profile.tone_boundary}")
        if profile.rubric:
            rubric_txt = _json.dumps(profile.rubric, ensure_ascii=False) if isinstance(profile.rubric, (dict, list)) else str(profile.rubric)
            system_lines.append(
                f"【核验标准（评分表，满分 100）】\n{rubric_txt}\n"
                "写完逐项按此评分表自检，目标总分 90 分以上：每个维度的要求都要达标，证据不足的维度回到参考资料补强，宁可少写也不要出现无法核验的表述。"
            )
        if profile.length_spec and isinstance(profile.length_spec, dict):
            t = profile.length_spec.get("target")
            if t:
                system_lines.append(f"【篇幅】目标约 {t} 字")
        if profile.prompt_template:
            tpl = profile.prompt_template
            for k, v in {
                "{{query}}": topic, "{{主题}}": topic,
                "{{品牌}}": brand_name, "{{brand}}": brand_name,
                "{{知识库}}": "见下方参考资料",
            }.items():
                tpl = tpl.replace(k, v)
            system_lines.append(f"【写作提示词模板】\n{tpl}")
    user_parts = [f"文章主题/标题：{topic}"]
    if materials:
        total, chunks = 0, []
        for x in materials:
            if total >= 6000:
                break
            seg = (x.content or "").strip()[:2000]
            if seg:
                chunks.append(f"参考资料《{x.title}》：\n{seg}")
                total += len(seg)
        if chunks:
            user_parts.append("参考资料（写作时取材，可核事实优先引用这些内容）：\n" + "\n\n".join(chunks))
    user_parts.append("请直接输出文章正文。")
    return "\n".join(system_lines), "\n\n".join(user_parts)


ARTICLE_TARGET_SCORE = 90   # 生成文章的评分门槛：不达标自动带扣分点修订（最多 3 稿取最高）

ARTICLE_GEN_JOB: dict = {
    "status": "idle", "log": [], "article_id": "", "topic": "", "profile_id": "",
    "brand_id": "", "platform_code": "", "started_at": None, "finished_at": None, "error": "",
}


def _glog(msg: str) -> None:
    ARTICLE_GEN_JOB["log"].append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


def _pick_gen_platform(db: Session, brand_id: str, explicit: str = "") -> str:
    """选生文平台：显式指定优先；否则取品牌「默认渠道」（须已填 Key）；
    无默认/默认不可用时，先取「AI 生文」里启用且已填 Key 的平台（按 updated_at 倒序），
    再回退「AI 采集设置」里已配 Key 的平台。"""
    if explicit:
        return explicit
    brand = db.get(m.Brand, brand_id)
    pref = (brand.default_gen_platform or "").strip() if brand else ""
    if pref:
        c = (
            db.query(m.AiGenConfig)
            .filter(
                m.AiGenConfig.brand_id == brand_id,
                m.AiGenConfig.provider_code == pref,
            )
            .first()
        )
        if c and (c.api_key or "").strip():
            return pref
    gens = (
        db.query(m.AiGenConfig)
        .filter(
            m.AiGenConfig.brand_id == brand_id,
            m.AiGenConfig.enabled.is_(True),
        )
        .order_by(m.AiGenConfig.updated_at.desc())
        .all()
    )
    for c in gens:
        if (c.api_key or "").strip():
            return c.provider_code
    cfgs = db.query(m.BrandPlatformConfig).filter(
        m.BrandPlatformConfig.brand_id == brand_id).all()
    for c in cfgs:
        ec = c.execution_config or {}
        if ec.get("endpoint") and ec.get("api_key"):
            return c.platform_code
    return ""


class ArticleGenerateRequest(BaseModel):
    brand_id: str
    topic: str
    profile_id: str = ""
    material_ids: list = []
    platform_code: str = ""     # 用哪个平台的凭据生成；空 = 取第一个已配置 API Key 的平台
    query_id: str = ""          # 关联提问（可选）


@router.post("/articles/generate")
def generate_article(payload: ArticleGenerateRequest, db: Session = Depends(get_db)):
    """AI 生成文章：先建 generating 占位文章，后台调 LLM，完成后回写 draft。"""
    if ARTICLE_GEN_JOB.get("status") == "running":
        raise HTTPException(409, "已有文章生成任务在运行，请稍候")
    if not payload.topic.strip():
        raise HTTPException(400, "文章主题不能为空")
    _brand_or_404(db, payload.brand_id)
    if payload.profile_id:
        _sp = db.get(m.StyleProfile, payload.profile_id)
        if not _sp:
            raise HTTPException(404, "风格画像不存在")
        _assert_owner_or_public(_sp, "使用该风格画像")
    # 平台选择：未指定则先用「AI 生文」里启用且已填 Key 的平台，再回退采集配置
    platform_code = _pick_gen_platform(db, payload.brand_id, payload.platform_code)
    if not platform_code:
        raise HTTPException(400, "该品牌下还没有可用的生文模型，请到「设置 → AI 生文」填入任一平台的 API Key")
    a = _new_article(
        db, payload.brand_id, payload.topic,
        article_state="generating", origin="ai",
        profile_id=payload.profile_id or "",
        query_id=_validate_query_id(db, payload.brand_id, payload.query_id, required=True),
    )
    db.commit()
    _gen_me = get_current_admin()
    ARTICLE_GEN_JOB.update(
        status="running", log=[], article_id=a.id, topic=payload.topic,
        profile_id=payload.profile_id or "", brand_id=payload.brand_id,
        platform_code=platform_code,
        material_ids=[x for x in (payload.material_ids or []) if x],
        operator_id=(_gen_me.id if _gen_me else 0),
        operator_name=(_gen_me.username if _gen_me else ""),
        started_at=now_cn().isoformat(), finished_at=None, error="",
    )
    _glog(f"创建生成任务：{payload.topic}（画像 {payload.profile_id or '无'} / 平台 {platform_code} · 凭据来源 {_resolve_llm_config(db, payload.brand_id, platform_code)['source']}）")
    threading.Thread(target=_bg_article_generate, daemon=True).start()
    return {"ok": True, "article_id": a.id, "status": "running"}


@router.get("/articles/generate/status")
def generate_article_status() -> dict:
    _assert_brand_access(ARTICLE_GEN_JOB.get("brand_id") or "")
    return ARTICLE_GEN_JOB


# ---- 文章评分：按品牌核验标准让 AI 打分（0-100） ----
_SCORE_STD_FALLBACK = (
    "E-E-A-T v2.1（未配置品牌核验标准时的兜底）：\n"
    "1. 专业性：有具体技术/方案细节，非空泛套话\n"
    "2. 经验性：有实际场景、案例或数据支撑\n"
    "3. 权威性：品牌与产品信息准确、口径一致\n"
    "4. 可信度：关键结论可核验，无夸大与无法证实的表述\n"
    "5. 结构完整：标题/摘要/小节层次清晰，回应目标提问"
)


def _score_platform_candidates(db: Session, brand_id: str) -> list[str]:
    """评分可用平台候选：AI 生文（启用且有 Key，按最近配置）优先，回退采集配置。"""
    cands = []
    gens = (
        db.query(m.AiGenConfig)
        .filter(m.AiGenConfig.brand_id == brand_id, m.AiGenConfig.enabled.is_(True))
        .order_by(m.AiGenConfig.updated_at.desc())
        .all()
    )
    for c in gens:
        if (c.api_key or "").strip() and c.provider_code not in cands:
            cands.append(c.provider_code)
    for c in db.query(m.BrandPlatformConfig).filter(m.BrandPlatformConfig.brand_id == brand_id).all():
        ec = c.execution_config or {}
        if ec.get("endpoint") and ec.get("api_key") and c.platform_code not in cands:
            cands.append(c.platform_code)
    return cands


def _score_article(db: Session, article: m.Article, platform_code: str = "",
                   std_owner_id: Optional[int] = None) -> dict:
    """按执行人（该管理员）在该品牌下的核验标准给文章打分，返回 {score, reason} 并回写。"""
    if not (article.content or "").strip():
        raise HTTPException(400, "文章正文为空，请先补录正文再评分")
    brand = db.get(m.Brand, article.brand_id)
    brand_name = brand.brand_name if brand else "本品牌"
    std = vs.get_content(db, article.brand_id, std_owner_id or 0).strip()
    if not std:
        std = _SCORE_STD_FALLBACK
    # 平台候选：显式指定优先；否则逐个尝试，坏 Key（401 等）自动换下一个
    if platform_code:
        candidates = [platform_code]
    else:
        candidates = _score_platform_candidates(db, article.brand_id)
    if not candidates:
        raise HTTPException(400, "该品牌下还没有可用的生文模型，请到「设置 → AI 生文」填入 API Key")
    query_str = ""
    if article.query_id:
        p = db.get(m.Prompt, article.query_id)
        if p:
            query_str = p.query_str
    system = (
        f"你是严苛的内容质检官，按核验标准给品牌「{brand_name}」的文章打分（0-100 整数）。\n"
        f"【核验标准（满分 100）】\n{std}\n"
        "只输出一行 JSON：{\"score\": 整数, \"reason\": \"不超过 80 字的扣分/加分依据\"}，不要输出其他内容。"
    )
    user = f"文章标题：{article.title}"
    if query_str:
        user += f"\n目标提问：{query_str}"
    user += f"\n\n文章正文：\n{article.content[:12000]}"
    text, last_err, used = "", "", ""
    for code in candidates:
        try:
            text = _call_llm(db, article.brand_id, code, system, user)
            used = code
            break
        except Exception as exc:  # noqa: BLE001 换下一个平台重试
            last_err = f"{type(exc).__name__}: {exc}"
    if not (text or "").strip():
        raise HTTPException(400, f"评分失败（已尝试 {len(candidates)} 个平台）：{last_err[:300]}")
    score, reason = None, ""
    try:
        mt = re.search(r"\{[\s\S]*\}", text)
        if mt:
            obj = json.loads(mt.group(0))
            score = int(round(float(obj.get("score"))))
            reason = str(obj.get("reason", ""))[:500]
    except Exception:  # noqa: BLE001 解析失败再走正则兜底
        pass
    if score is None:
        m2 = re.search(r"(\d{1,3})", text)
        if not m2:
            raise HTTPException(502, f"AI 评分输出无法解析：{text[:120]}")
        score = int(m2.group(1))
        reason = text[:200]
    score = max(0, min(100, score))
    article.quality_score = score
    article.quality_reason = reason
    article.updated_at = now_cn()
    _audit(db, "AI 评分文章", "article", article.id, {"score": score, "platform": used})
    db.commit()
    return {"score": score, "reason": reason, "platform": used}


SCORE_LOCK_THRESHOLD = 93   # 评分锁定线：高于该值视为已达优，禁止再评分（超管可 ?force=1 强制重评）


@router.post("/articles/{article_id}/score")
def score_article(article_id: str, force: int = 0, db: Session = Depends(get_db)):
    a = db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "article not found")
    _assert_brand_access(a.brand_id or "")
    me = get_current_admin()
    if (a.quality_score or 0) > SCORE_LOCK_THRESHOLD and not (force and me and me.is_super):
        raise HTTPException(
            409,
            f"该文章当前 {a.quality_score} 分，已超过 {SCORE_LOCK_THRESHOLD} 分并自动锁定评分；"
            "如确需重评，请由超级管理员强制评分")
    return _score_article(db, a, std_owner_id=(me.id if me else None))


class TitleSuggestRequest(BaseModel):
    brand_id: str
    topic: str = ""          # 主题方向/提示，可为空（纯靠素材与画像）
    profile_id: str = ""
    material_ids: list = []
    platform_code: str = ""


def _parse_title_candidates(text: str) -> list:
    """从 LLM 输出解析候选标题：去编号/序号/引号/装饰符，去重，过滤过短过长。"""
    out, seen = [], set()
    for line in (text or "").splitlines():
        t = line.strip().strip("`*•-—·").strip()
        t = re.sub(r"^\d+[\.、\)）]\s*", "", t)   # 1. / 1、 / 1)
        t = re.sub(r"^[（(]\d+[)）]\s*", "", t)   # (1)
        t = t.strip().strip("\"“”'「」『』《》").strip()
        if 6 <= len(t) <= 60 and t not in seen:
            seen.add(t)
            out.append(t)
    return out[:8]


@router.post("/articles/title-suggestions")
def article_title_suggestions(payload: TitleSuggestRequest, db: Session = Depends(get_db)):
    """AI 拟标题：按主题方向 + 风格画像 + 勾选素材出 3~5 个候选标题（同步返回，短请求）。"""
    _brand_or_404(db, payload.brand_id)
    platform_code = _pick_gen_platform(db, payload.brand_id, payload.platform_code)
    if not platform_code:
        raise HTTPException(400, "该品牌下还没有可用的生文模型，请到「设置 → AI 生文」填入任一平台的 API Key")
    profile = db.get(m.StyleProfile, payload.profile_id) if payload.profile_id else None
    if payload.profile_id and not profile:
        raise HTTPException(404, "风格画像不存在")
    if profile:
        _assert_owner_or_public(profile, "使用该风格画像")
    mats = []
    if payload.material_ids:
        mats = db.query(m.Material).filter(m.Material.id.in_(payload.material_ids[:10])).all()
    brand = db.get(m.Brand, payload.brand_id)
    brand_name = brand.brand_name if brand else "本品牌"

    system_lines = [
        f"你是资深的 GEO 内容编辑，为品牌「{brand_name}」的草稿文章拟标题。",
        "要求：每个标题 15~32 个字，含核心关键词，具体可信（有数字/口径/场景更佳），吸引点击但不标题党、不夸大；",
        "只输出标题本身：每行一个，共 3~5 个，不要编号、不要引号、不要任何解释。",
    ]
    if profile:
        seg = [f"本批标题面向风格画像「{profile.name}」"]
        if getattr(profile, "platform", ""):
            seg.append(f"适配平台：{profile.platform}")
        if getattr(profile, "content_type", ""):
            seg.append(f"内容类型：{profile.content_type}")
        if getattr(profile, "intent", ""):
            seg.append(f"意图：{profile.intent}")
        system_lines.append("；".join(seg) + "。标题气质需与画像一致。")
    user_parts = []
    if payload.topic.strip():
        user_parts.append(f"主题方向/提示：{payload.topic.strip()}")
    for x in mats[:5]:
        seg = (x.content or "").strip()[:300]
        user_parts.append(f"参考资料《{x.title}》：{seg}" if seg else f"参考资料《{x.title}》（无正文）")
    if not user_parts:
        user_parts.append("没有主题提示与素材，请结合品牌所属行业给出通用但有信息量的候选标题。")
    user_parts.append("请输出候选标题。")

    try:
        text = _call_llm(db, payload.brand_id, platform_code,
                         "\n".join(system_lines), "\n".join(user_parts))
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001 — LLM 报错要变成可读的 400，而不是 500
        raise HTTPException(400, f"{type(exc).__name__}: {exc}") from exc
    titles = _parse_title_candidates(text)
    if not titles:
        raise HTTPException(502, f"AI 没有返回可用标题，原始输出：{text[:120]}")
    _audit(db, "AI拟标题", "article", payload.brand_id,
           {"topic": payload.topic[:100], "count": len(titles),
            "profile": payload.profile_id, "platform": platform_code})
    db.commit()
    return {"titles": titles, "platform": platform_code}


def _bg_article_generate() -> None:
    job = ARTICLE_GEN_JOB
    try:
        with SessionLocal() as s:
            art = s.get(m.Article, job["article_id"])
            profile = s.get(m.StyleProfile, job["profile_id"]) if job["profile_id"] else None
            mats = []
            if job.get("material_ids"):
                mats = s.query(m.Material).filter(m.Material.id.in_(job["material_ids"])).all()
            brand = s.get(m.Brand, job["brand_id"]) if job.get("brand_id") else None
            brand_name = brand.brand_name if brand else "本品牌"
            # 关联提问：文章要正面回应的 query
            query_str = ""
            if art.query_id:
                p = s.get(m.Prompt, art.query_id)
                if p:
                    query_str = p.query_str
            _glog(f"输入确认：目标提问「{query_str or '（无，按主题写）'}」· 风格画像 {'「' + profile.name + '」' if profile else '未选'} · 参考素材 {len(mats)} 篇")
            # 核验标准按「生成执行人」取：谁点的生成用谁名下那套
            vstd = vs.get_content(s, job.get("brand_id") or "", job.get("operator_id") or 0)
            if vstd.strip():
                _glog(f"已注入 {job.get('operator_name') or '执行人'} 的核验标准（{len(vstd)} 字），目标 90 分以上")
            elif profile and profile.rubric:
                _glog("该管理员还没写核验标准，已回退用画像评分表，目标 90 分以上")
            # brand_id 存在 job 里（generate 入口没放，补存）
            system, user = _build_article_prompt(profile, mats, brand_name, job["topic"], query_str, vstd)
            _glog(f"提示词组装完成（system {len(system)} 字 / user {len(user)} 字），开始调用 {job['platform_code']} …")
            # 闭环质检：写 → 评分 → 不达标带扣分点修订，最多 3 稿取最高分
            target = ARTICLE_TARGET_SCORE
            best_text, best_score, best_reason, first_text = "", None, "", ""
            for round_no in (1, 2, 3):
                if round_no == 1:
                    text = _call_llm(s, art.brand_id, job["platform_code"], system, user)
                    first_text = text
                else:
                    _glog(f"未达标（{best_score} < {target}），带扣分点开始第 {round_no} 稿修订…")
                    rev_system = (
                        f"你是资深的 GEO 内容写手，为品牌「{brand_name}」修订文章。上一稿按核验标准只得了 {best_score} 分，扣分依据：{best_reason}\n"
                        f"【核验标准（满分 100）】\n{(vstd or _SCORE_STD_FALLBACK).strip()}\n"
                        "请针对扣分点修订全文（正确的部分保持不动），证据不足的表述改为可核验口径或删除，"
                        "输出修订后的完整正文（Markdown），不要输出解释。修订目标：90 分以上。"
                    )
                    rev_user = f"文章主题/标题：{job['topic']}" + (f"\n目标提问：{query_str}" if query_str else "") + f"\n\n上一稿全文：\n{text}"
                    text = _call_llm(s, art.brand_id, job["platform_code"], rev_system, rev_user)
                art.content = text
                art.summary = text[:120]
                try:
                    r = _score_article(s, art, job["platform_code"], std_owner_id=job.get("operator_id") or 0)
                except Exception as exc:  # noqa: BLE001 评分链路故障时保底入库，不整单失败
                    _glog(f"第 {round_no} 稿评分失败（{str(exc)[:120]}），保底入库该稿")
                    best_text, best_score, best_reason = text, best_score or 0, best_reason
                    break
                _glog(f"第 {round_no} 稿评分：{r['score']} 分 —— {r['reason']}")
                if best_score is None or r["score"] > best_score:
                    best_text, best_score, best_reason = text, r["score"], r["reason"]
                if r["score"] >= target:
                    break
            art.content = best_text or first_text
            art.summary = (best_text or first_text)[:120]
            art.article_state = "draft"
            art.updated_at = now_cn()
            _audit(s, "AI生成文章", "article", art.id,
                   {"topic": job["topic"], "chars": len(art.content), "profile": job["profile_id"],
                    "platform": job["platform_code"], "rounds": round_no, "score": best_score})
            s.commit()
            if best_score is not None and best_score < target:
                _glog(f"已到最大修订轮次（3 稿），取最高分 {best_score} 分稿入库，建议人工润色后重评")
            final_chars = len(art.content)
        job.update(status="done", finished_at=now_cn().isoformat())
        _glog(f"生成完成：正文 {final_chars} 字 · 最终评分 {best_score if best_score is not None else '未评'} 分（目标 {ARTICLE_TARGET_SCORE}+），已入库（状态=草稿）")
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}"
        _glog(f"生成失败：{err}")
        try:
            with SessionLocal() as s:
                art = s.get(m.Article, job["article_id"])
                if art:
                    # 「生成失败」状态已下线：失败的占位稿退回草稿，失败原因保留在 generate_error
                    art.article_state = "draft"
                    art.generate_error = err[:500]
                    s.commit()
        except Exception:  # noqa: BLE001
            pass
        job.update(status="failed", error=str(exc), finished_at=now_cn().isoformat())


def _decode_bytes(data: bytes) -> str:
    for enc in ("utf-8-sig", "utf-8", "gb18030"):
        try:
            return data.decode(enc)
        except (UnicodeDecodeError, LookupError):
            continue
    return data.decode("utf-8", errors="replace")


def _extract_doc_text(filename: str, data: bytes) -> str:
    """从上传文件中提取正文；调用方负责格式和空正文校验。"""
    name = (filename or "").lower()
    try:
        if name.endswith((".txt", ".md", ".markdown", ".csv")):
            if name.endswith(".csv"):
                text = _decode_bytes(data)
                rows = list(csv.reader(io.StringIO(text)))
                return "\n".join(" | ".join(c for c in r if c) for r in rows if r).strip()
            return _decode_bytes(data).strip()
        if name.endswith(".pdf"):
            from pypdf import PdfReader

            reader = PdfReader(io.BytesIO(data))
            return "\n".join((pg.extract_text() or "") for pg in reader.pages).strip()
        if name.endswith(".docx"):
            import docx

            d = docx.Document(io.BytesIO(data))
            return "\n".join(p.text for p in d.paragraphs if p.text.strip()).strip()
        if name.endswith(".xlsx"):
            import openpyxl

            wb = openpyxl.load_workbook(io.BytesIO(data), read_only=True, data_only=True)
            lines = []
            for ws in wb.worksheets:
                for r in ws.iter_rows(values_only=True):
                    vals = [str(v) for v in r if v is not None]
                    if vals:
                        lines.append(" | ".join(vals))
            return "\n".join(lines).strip()
    except Exception:  # noqa: BLE001 解析失败按"仅文件"入库
        return ""
    return ""


SUPPORTED_MATERIAL_SUFFIXES = (
    ".txt", ".md", ".markdown", ".csv", ".pdf", ".docx", ".xlsx",
)
SUPPORTED_MATERIAL_LABEL = "TXT / Markdown / CSV / PDF / Word(docx) / Excel(xlsx)"


def _required_material_text(filename: str, data: bytes) -> str:
    """知识库文件必须属于支持格式，并且能够提取出非空正文。"""
    suffix = Path(filename or "").suffix.lower()
    if suffix not in SUPPORTED_MATERIAL_SUFFIXES:
        shown = suffix or "无扩展名"
        raise HTTPException(
            415,
            f"不支持 {shown} 格式。知识库仅允许：{SUPPORTED_MATERIAL_LABEL}。"
            "请将文件另存为 docx、文字版 PDF、xlsx、txt 或 Markdown 后重新上传。",
        )
    text = _extract_doc_text(filename, data).strip()[:_MAX_CONTENT_CHARS]
    if not text:
        raise HTTPException(
            422,
            "文件属于支持格式，但未能提取到正文。请检查文件是否为空、加密或为扫描图片版；"
            "扫描 PDF 请先做文字识别，或另存为 docx/txt 后重新上传。",
        )
    return text


# 兜底：正文上限 4M 字符（MEDIUMTEXT 16MB 字节，中文按 utf8mb4 最多 3 字节/字，留足余量）
_MAX_CONTENT_CHARS = 4_000_000


@router.post("/materials/upload")
async def upload_material(
    brand_id: str = Form(...),
    file: UploadFile = File(...),
    folder: str = Form("0"),
    db: Session = Depends(get_db),
):
    """上传知识库文档：仅接受可提取正文的受支持格式。"""
    _brand_or_404(db, brand_id)
    data = await file.read()
    if len(data) > 20 * 1024 * 1024:
        raise HTTPException(400, "文件超过 20MB 上限")
    if not data:
        raise HTTPException(400, "文件为空")
    text = _required_material_text(file.filename or "", data)
    stem = (file.filename or "未命名").rsplit(".", 1)[0].strip() or "未命名"
    x = m.Material(
        id=_new_id(),
        brand_id=brand_id,
        parent_id=_validate_folder(db, brand_id, folder),
        title=stem[:300],
        material_type=3,
        parse_status=2,
        content=text,
        created_at=now_cn(),
        updated_at=now_cn(),
    )
    _stamp_owner(x)
    db.add(x)
    _audit(db, "上传素材文件", "material", x.id, {"file": file.filename, "chars": len(text)})
    db.commit()
    return row(x)


class _TextExtractor(HTMLParser):
    _BLOCK = {"p", "div", "br", "li", "tr", "h1", "h2", "h3", "h4", "h5", "section", "article", "table"}

    def __init__(self):
        super().__init__()
        self.parts: list[str] = []
        self.title = ""
        self._skip = 0
        self._in_title = False

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "style"):
            self._skip += 1
        elif tag == "title":
            self._in_title = True
        if tag in self._BLOCK:
            self.parts.append("\n")

    def handle_endtag(self, tag):
        if tag in ("script", "style") and self._skip:
            self._skip -= 1
        elif tag == "title":
            self._in_title = False

    def handle_data(self, data):
        if self._in_title:
            self.title += data.strip()
            return
        if not self._skip and data.strip():
            self.parts.append(data)


class MaterialUrlCreate(BaseModel):
    brand_id: str
    url: str
    title: str = ""
    folder: str = "0"


@router.post("/materials/url")
def create_material_from_url(payload: MaterialUrlCreate, db: Session = Depends(get_db)):
    """添加网站素材：只登记网址，不抓取正文（正文由列表页「网站抓取」按钮触发）。"""
    _brand_or_404(db, payload.brand_id)
    u = payload.url.strip()
    if not re.match(r"^https?://", u):
        raise HTTPException(400, "URL 需以 http:// 或 https:// 开头")
    title = payload.title.strip() or u
    x = m.Material(
        id=_new_id(),
        brand_id=payload.brand_id,
        parent_id=_validate_folder(db, payload.brand_id, payload.folder),
        title=title[:300],
        material_type=3,
        parse_status=0,
        content="",
        url=u,
        source_url=u,
        created_at=now_cn(),
        updated_at=now_cn(),
    )
    _stamp_owner(x)
    db.add(x)
    _audit(db, "添加网站素材（仅登记网址）", "material", x.id, {"url": u})
    db.commit()
    return row(x)


@router.post("/materials/{material_id}/fetch")
def fetch_material_url(material_id: str, db: Session = Depends(get_db)):
    """抓取素材登记的网址正文，覆盖原有 content。"""
    x = db.get(m.Material, material_id)
    if not x:
        raise HTTPException(404, "material not found")
    _assert_brand_access(x.brand_id or "")
    u = (x.url or "").strip()
    if not u:
        raise HTTPException(400, "该素材没有登记网址，无法抓取")
    req = urllib.request.Request(u, headers={"User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36"})
    try:
        with urllib.request.urlopen(req, timeout=20) as resp:
            raw = resp.read(2_000_000)
            ctype = resp.headers.get("content-type", "")
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"抓取网页失败：{exc}")
    charset = "utf-8"
    mm = re.search(r"charset=([\w-]+)", ctype)
    if mm:
        charset = mm.group(1)
    try:
        html = raw.decode(charset, errors="replace")
    except LookupError:
        html = raw.decode("utf-8", errors="replace")
    ex = _TextExtractor()
    ex.feed(html)
    text = re.sub(r"\n{3,}", "\n\n", "".join(ex.parts)).strip()
    old_len = len(x.content or "")
    x.content = text
    x.parse_status = 2 if text else 3
    if not (x.title or "").strip() or x.title.strip() == u:
        x.title = (ex.title or u)[:300]
    x.updated_at = now_cn()
    _audit(db, "网站抓取（覆盖正文）", "material", x.id, {"url": u, "old_chars": old_len, "new_chars": len(text)})
    db.commit()
    return {"ok": True, "chars": len(text), "old_chars": old_len, "title": x.title}


# --------------------------------------------------------------------------
# Farm 设备 / Host Token（Host Agent 专用短时令牌）
# --------------------------------------------------------------------------
class HostTokenCreate(BaseModel):
    ttl_hours: int = 8
    scope: str = "host"


def _host_token_row(t: m.FarmHostToken) -> dict:
    return {
        "id": t.id,
        "device_id": t.device_id,
        "scope": t.scope or "host",
        "created_by": t.created_by or "",
        "created_at": t.created_at.isoformat() if t.created_at else None,
        "expires_at": t.expires_at.isoformat() if t.expires_at else None,
        "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
        "revoked_at": t.revoked_at.isoformat() if t.revoked_at else None,
    }


@router.get("/farm/devices")
def list_farm_devices(share_id: str = "", status: str = "",
                      db: Session = Depends(get_db)):
    """设备列表（Host Token 生成入口用）。"""
    q = db.query(m.FarmDevice)
    if share_id:
        q = q.filter(m.FarmDevice.share_id == share_id)
    if status:
        q = q.filter(m.FarmDevice.status == status)
    rows = q.order_by(m.FarmDevice.last_seen.desc()).limit(200).all()
    return {"list": [{
        "id": d.id,
        "name": d.name or "",
        "model": d.model or "",
        "helper_version": d.helper_version or "",
        "status": d.status or "",
        "share_id": d.share_id or "",
        "batch_id": d.batch_id or "",
        "last_seen": d.last_seen.isoformat() if d.last_seen else None,
    } for d in rows]}


@router.post("/farm/devices/{device_id}/host-tokens")
def create_farm_host_token(device_id: str, payload: HostTokenCreate,
                           db: Session = Depends(get_db)):
    """为设备生成 Host Token；明文只在本响应返回一次，库内只存 SHA-256。"""
    me = get_current_admin()
    device = db.get(m.FarmDevice, device_id)
    if not device:
        raise HTTPException(404, "设备不存在")
    if device.status != "active":
        raise HTTPException(409, "设备未启用，不能生成 Host Token")
    ttl = max(1, min(int(payload.ttl_hours or 8), 24))
    raw = generate_host_token()
    now = now_cn()
    row = m.FarmHostToken(
        id=_new_id(), device_id=device.id,
        token_sha256=hash_host_token(raw), scope="host",
        created_by=(me.username if me else "system")[:100],
        created_at=now, expires_at=now + timedelta(hours=ttl),
    )
    db.add(row)
    _audit(db, "生成 Host Token", "farm_host_token", row.id,
           {"device_id": device.id, "ttl_hours": ttl},
           target_name=device.name or device.id)
    db.commit()
    data = _host_token_row(row)
    data["token"] = raw  # 明文只返回一次
    return data


@router.get("/farm/devices/{device_id}/host-tokens")
def list_farm_host_tokens(device_id: str, db: Session = Depends(get_db)):
    rows = (
        db.query(m.FarmHostToken)
        .filter(m.FarmHostToken.device_id == device_id)
        .order_by(m.FarmHostToken.created_at.desc()).limit(100).all()
    )
    return {"list": [_host_token_row(x) for x in rows]}


@router.delete("/farm/devices/{device_id}/host-tokens/{token_id}")
def revoke_farm_host_token(device_id: str, token_id: str,
                           db: Session = Depends(get_db)):
    row = db.get(m.FarmHostToken, token_id)
    if not row or row.device_id != device_id:
        raise HTTPException(404, "Host Token 不存在")
    if row.revoked_at is None:
        row.revoked_at = now_cn()
        _audit(db, "吊销 Host Token", "farm_host_token", row.id,
               {"device_id": device_id})
    db.commit()
    return {"ok": True, "id": row.id, "revoked_at": row.revoked_at.isoformat()}


# --------------------------------------------------------------------------
# 商品卡 / 店铺
# --------------------------------------------------------------------------
class CardUpdate(BaseModel):
    product_name: Optional[str] = None
    price: Optional[float] = None
    position: Optional[int] = None
    card_type: Optional[str] = None
    shop_name: Optional[str] = None


@router.patch("/product-cards/{card_id}")
def update_card(card_id: str, payload: CardUpdate, db: Session = Depends(get_db)):
    c = db.get(m.ProductCard, card_id)
    if not c:
        raise HTTPException(404, "card not found")
    _assert_brand_access(c.brand_id or "")
    changed = payload.model_dump(exclude_none=True)
    if "card_type" in changed and changed["card_type"] not in ("own", "competitor"):
        raise HTTPException(400, "card_type 仅支持 own/competitor")
    for k, v in changed.items():
        setattr(c, k, v)
    _audit(db, "编辑商品卡", "product_card", card_id, changed)
    # 店铺聚合跟随商品卡（含改店铺名/曝光），与 MCP 手工接口同一服务（P0-B）
    product_card_service.sync_stores(db, c.brand_id)
    db.commit()
    return row(c)


@router.delete("/product-cards/{card_id}")
def delete_card(card_id: str, db: Session = Depends(get_db)):
    c = db.get(m.ProductCard, card_id)
    if not c:
        raise HTTPException(404, "card not found")
    _assert_brand_access(c.brand_id or "")
    brand_id = c.brand_id
    _audit(db, "删除商品卡", "product_card", card_id,
           {"product": c.product_name}, target_name=c.product_name)
    # P0-D：显式删除出现记录，不依赖 MySQL CASCADE，SQLite 也不留孤立行
    db.query(m.ProductCardAnswer).filter(
        m.ProductCardAnswer.card_id == card_id
    ).delete(synchronize_session=False)
    db.delete(c)
    db.flush()
    # 删除后同步店铺曝光：自动店铺无卡命中会被移除（P0-B）
    product_card_service.sync_stores(db, brand_id)
    db.commit()
    return {"ok": True}


class CardCreate(BaseModel):
    brand_id: str
    product_name: str
    brand_name: str = ""
    shop_name: str = ""
    price: float = 0
    position: int = 1
    card_type: str = "own"
    pid: str = ""
    sku_id: str = ""
    shop_id: str = ""
    image_url: str = ""
    price_label: str = ""
    sales_text: str = ""
    promo_tags: str = ""
    shop_label: str = ""
    sku_detail: str = ""
    coupon_text: str = ""
    widget: str = ""


@router.post("/product-cards")
def create_card(payload: CardCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    if payload.card_type not in ("own", "competitor"):
        raise HTTPException(400, "card_type 仅支持 own/competitor")
    c = m.ProductCard(
        id=f"PC-{_new_id()[-12:]}",
        brand_id=payload.brand_id,
        product_name=payload.product_name.strip(),
        brand_name=payload.brand_name.strip(),
        shop_name=payload.shop_name.strip(),
        price=payload.price,
        position=payload.position,
        card_type=payload.card_type,
        pid=(payload.pid or "").strip()[:64],
        sku_id=(payload.sku_id or "").strip()[:64],
        shop_id=(payload.shop_id or "").strip()[:64],
        image_url=(payload.image_url or "").strip()[:512],
        price_label=(payload.price_label or "").strip()[:32],
        sales_text=(payload.sales_text or "").strip()[:64],
        promo_tags=(payload.promo_tags or "").strip()[:512],
        shop_label=(payload.shop_label or "").strip()[:64],
        sku_detail=(payload.sku_detail or "").strip()[:255],
        coupon_text=(payload.coupon_text or "").strip()[:255],
        widget=(payload.widget or "").strip()[:64],
        created_at=now_cn(),
    )
    db.add(c)
    db.flush()
    # 新增卡片后同步店铺聚合（P0-B）
    product_card_service.sync_stores(db, payload.brand_id)
    _audit(db, "新增商品卡", "product_card", c.id, {"product": c.product_name})
    db.commit()
    return row(c)


class StoreUpdate(BaseModel):
    name: Optional[str] = None
    exposure_count: Optional[int] = None


@router.patch("/stores/{store_id}")
def update_store(store_id: str, payload: StoreUpdate, db: Session = Depends(get_db)):
    s = db.get(m.Store, store_id)
    if not s:
        raise HTTPException(404, "store not found")
    for k, v in payload.model_dump(exclude_none=True).items():
        setattr(s, k, v)
    _audit(db, "编辑店铺", "store", store_id, payload.model_dump(exclude_none=True))
    db.commit()
    return row(s)


# --------------------------------------------------------------------------
# AI判定指标定义（按品牌 + 管理员隔离）
# --------------------------------------------------------------------------
class MetricDefCreateIn(BaseModel):
    brand_id: str
    admin_id: Optional[int] = None
    name: str
    definition: str = ""
    target: str = ""
    sort_order: int = 0


class MetricDefUpdateIn(BaseModel):
    name: Optional[str] = None
    definition: Optional[str] = None
    target: Optional[str] = None
    sort_order: Optional[int] = None


@router.get("/metric-defs")
def list_metric_defs(brand_id: str, admin_id: int = 0, db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    target = int(admin_id or 0) if me.is_super else me.id
    target = target or me.id
    rows = (
        db.query(m.MetricDef)
        .filter(m.MetricDef.brand_id == brand_id, m.MetricDef.owner_admin_id == target)
        .order_by(m.MetricDef.sort_order.asc(), m.MetricDef.created_at.asc())
        .all()
    )
    return {"list": [row(x) for x in rows], "total": len(rows), "admin_id": target}


@router.post("/metric-defs")
def create_metric_def(payload: MetricDefCreateIn, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    owner = int(payload.admin_id or 0) if me.is_super else me.id
    owner = owner or me.id
    if owner != me.id and not me.is_super:
        raise HTTPException(403, "只有超级管理员可以给其他管理员新建指标")
    if not db.get(m.AdminUser, owner):
        raise HTTPException(404, f"管理员不存在：{owner}")
    name = (payload.name or "").strip()
    if not name:
        raise HTTPException(422, "指标名称不能为空")
    duplicate = db.query(m.MetricDef).filter(
        m.MetricDef.brand_id == payload.brand_id,
        m.MetricDef.owner_admin_id == owner,
        m.MetricDef.name == name,
    ).first()
    if duplicate:
        raise HTTPException(409, f"同名指标已存在：{name}")
    x = m.MetricDef(
        id=_new_id(), brand_id=payload.brand_id, owner_admin_id=owner,
        name=name, definition=payload.definition, target=payload.target,
        sort_order=payload.sort_order, created_at=now_cn(), updated_at=now_cn(),
    )
    db.add(x)
    _audit(db, "新增 AI 判定指标", "metric_def", x.id, {"name": name, "brand_id": payload.brand_id})
    db.commit()
    return row(x)


@router.get("/metric-defs/{def_id}")
def get_metric_def(def_id: str, db: Session = Depends(get_db)):
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    x = db.get(m.MetricDef, def_id)
    if not x:
        raise HTTPException(404, "指标定义不存在")
    _assert_brand_access(x.brand_id or "")
    if x.owner_admin_id not in (None, me.id) and not me.is_super:
        raise HTTPException(403, "只能查看自己的 AI 判定指标")
    return row(x)


@router.put("/metric-defs/{def_id}")
def update_metric_def(def_id: str, payload: MetricDefUpdateIn, db: Session = Depends(get_db)):
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    x = db.get(m.MetricDef, def_id)
    if not x:
        raise HTTPException(404, "指标定义不存在")
    _assert_brand_access(x.brand_id or "")
    if x.owner_admin_id not in (None, me.id) and not me.is_super:
        raise HTTPException(403, "只能修改自己的 AI 判定指标")
    if x.owner_admin_id is None:
        x.owner_admin_id = me.id
    data = payload.model_dump(exclude_unset=True)
    if "name" in data:
        name = (data["name"] or "").strip()
        if not name:
            raise HTTPException(422, "指标名称不能为空")
        duplicate = db.query(m.MetricDef).filter(
            m.MetricDef.brand_id == x.brand_id,
            m.MetricDef.owner_admin_id == x.owner_admin_id,
            m.MetricDef.name == name,
            m.MetricDef.id != x.id,
        ).first()
        if duplicate:
            raise HTTPException(409, f"同名指标已存在：{name}")
        data["name"] = name
    for key, value in data.items():
        setattr(x, key, value)
    x.updated_at = now_cn()
    _audit(db, "编辑 AI 判定指标", "metric_def", x.id,
           {"name": x.name, "changed": list(data.keys())})
    db.commit()
    return row(x)


@router.delete("/metric-defs/{def_id}")
def delete_metric_def(def_id: str, db: Session = Depends(get_db)):
    me = get_current_admin()
    if not me:
        raise HTTPException(401, "未登录")
    x = db.get(m.MetricDef, def_id)
    if not x:
        raise HTTPException(404, "指标定义不存在")
    _assert_brand_access(x.brand_id or "")
    if x.owner_admin_id not in (None, me.id) and not me.is_super:
        raise HTTPException(403, "只能删除自己的 AI 判定指标")
    _audit(db, "删除 AI 判定指标", "metric_def", x.id, {"name": x.name})
    db.delete(x)
    db.commit()
    return {"ok": True, "id": def_id}


# --------------------------------------------------------------------------
# 品牌 / 平台配置
# --------------------------------------------------------------------------
def _brand_category_name(raw: str) -> str:
    name = (raw or "").strip()
    if not name:
        raise HTTPException(400, "分类名称不能为空")
    if len(name) > 100:
        raise HTTPException(400, "分类名称最多 100 字")
    return name


def _check_brand_category(db: Session, category_id: int | None, brand_id: str | None) -> int:
    cid = int(category_id or 0)
    if not cid:
        return 0
    category = db.get(m.BrandCategory, cid)
    if not category or category.brand_id != (brand_id or ""):
        raise HTTPException(400, "提问分类不存在或不属于当前品牌")
    return cid


class BrandCategoryBody(BaseModel):
    brand_id: str
    name: str


@router.get("/query-categories")
@router.get("/brand-categories", include_in_schema=False)
def list_brand_categories(brand_id: str, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    categories = (
        db.query(m.BrandCategory)
        .filter(m.BrandCategory.brand_id == brand.id)
        .order_by(m.BrandCategory.name.asc(), m.BrandCategory.id.asc())
        .all()
    )
    usage = {
        int(cid or 0): int(count)
        for cid, count in (
            db.query(m.Prompt.classification_id, func.count(m.Prompt.id))
            .filter(m.Prompt.brand_id == brand.id)
            .group_by(m.Prompt.classification_id)
            .all()
        )
    }
    return {
        "list": [
            {**row(c), "used_count": usage.get(int(c.id), 0)}
            for c in categories
        ],
        "total": len(categories),
    }


@router.post("/query-categories")
@router.post("/brand-categories", include_in_schema=False)
def create_brand_category(payload: BrandCategoryBody, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, payload.brand_id)
    name = _brand_category_name(payload.name)
    team_id = brand.team_id or ""
    duplicate = (
        db.query(m.BrandCategory)
        .filter(m.BrandCategory.brand_id == brand.id, m.BrandCategory.name == name)
        .first()
    )
    if duplicate:
        raise HTTPException(400, f"分类「{name}」已存在")
    category = m.BrandCategory(
        team_id=team_id, brand_id=brand.id, name=name,
        created_at=now_cn(), updated_at=now_cn(),
    )
    db.add(category)
    db.flush()
    _audit(db, "新增提问分类", "brand_category", str(category.id), {"name": name})
    db.commit()
    return row(category)


@router.put("/query-categories/{category_id}")
@router.put("/brand-categories/{category_id}", include_in_schema=False)
def update_brand_category(
    category_id: int, payload: BrandCategoryBody, db: Session = Depends(get_db),
):
    brand = _brand_or_404(db, payload.brand_id)
    category = db.get(m.BrandCategory, category_id)
    if not category or category.brand_id != brand.id:
        raise HTTPException(404, "提问分类不存在")
    name = _brand_category_name(payload.name)
    duplicate = (
        db.query(m.BrandCategory)
        .filter(
            m.BrandCategory.brand_id == brand.id,
            m.BrandCategory.name == name,
            m.BrandCategory.id != category.id,
        )
        .first()
    )
    if duplicate:
        raise HTTPException(400, f"分类「{name}」已存在")
    old_name = category.name
    category.name = name
    category.updated_at = now_cn()
    _audit(db, "修改提问分类", "brand_category", str(category.id),
           {"old": old_name, "name": name})
    db.commit()
    return row(category)


@router.delete("/query-categories/{category_id}")
@router.delete("/brand-categories/{category_id}", include_in_schema=False)
def delete_brand_category(
    category_id: int, brand_id: str, db: Session = Depends(get_db),
):
    _require_super_only("删除提问分类")
    brand = _brand_or_404(db, brand_id)
    category = db.get(m.BrandCategory, category_id)
    if not category or category.brand_id != brand.id:
        raise HTTPException(404, "提问分类不存在")
    affected = (
        db.query(m.Brand)
        .filter(m.Brand.category_id == category.id)
        .update({m.Brand.category_id: 0}, synchronize_session=False)
    )
    affected_prompts = (
        db.query(m.Prompt)
        .filter(
            m.Prompt.classification_id == category.id,
            m.Prompt.brand_id == brand.id,
        )
        .update({m.Prompt.classification_id: 0}, synchronize_session=False)
    )
    name = category.name
    db.delete(category)
    _audit(db, "删除提问分类", "brand_category", str(category_id),
           {"name": name, "unassigned_brands": int(affected or 0),
            "unassigned_prompts": int(affected_prompts or 0)})
    db.commit()
    return {"ok": True, "unassigned_brands": int(affected or 0),
            "unassigned_prompts": int(affected_prompts or 0)}


class BrandUpdate(BaseModel):
    brand_name: Optional[str] = None
    alias: Optional[str] = None
    description: Optional[str] = None
    website: Optional[list] = None
    note: Optional[str] = None
    icon_url: Optional[str] = None
    default_language: Optional[str] = None
    category_id: Optional[int] = None
    status: Optional[int] = None


@router.patch("/brands/{brand_id}")
def update_brand(brand_id: str, payload: BrandUpdate, db: Session = Depends(get_db)):
    b = _brand_or_404(db, brand_id)
    data = payload.model_dump(exclude_none=True)
    if "category_id" in data:
        data["category_id"] = _check_brand_category(db, data["category_id"], b.id)
    for k, v in data.items():
        setattr(b, k, v)
    b.updated_at = now_cn()
    _audit(db, "编辑品牌", "brand", brand_id, data)
    db.commit()
    return row(b)


class BrandCreate(BaseModel):
    brand_name: str
    alias: str = ""
    description: str = ""
    website: list = []
    note: str = ""
    icon_url: str = ""
    default_language: str = "zh-CN"
    category_id: int = 0


@router.post("/brands")
def create_brand(payload: BrandCreate, db: Session = Depends(get_db)):
    _require_super_only("新增品牌", "只有超级管理员才能新增品牌，请联系超级管理员")
    name = payload.brand_name.strip()
    if not name:
        raise HTTPException(400, "品牌名称不能为空")
    dup = (
        db.query(m.Brand)
        .filter(m.Brand.brand_name == name, m.Brand.deleted_at.is_(None))
        .first()
    )
    if dup:
        raise HTTPException(400, f"品牌「{name}」已存在")
    team = db.query(m.Team).first()
    b = m.Brand(
        id=_new_id(),
        team_id=team.id if team else "",
        brand_name=name,
        alias=payload.alias.strip(),
        status=1,
        website=payload.website,
        description=payload.description.strip(),
        note=payload.note,
        icon_url=payload.icon_url,
        default_language=payload.default_language,
        category_id=0,
        created_at=now_cn(),
    )
    db.add(b)
    db.flush()
    # 新品牌默认开启全部可用平台的每日采集
    for p in db.query(m.Platform).filter(m.Platform.enabled.is_(True)).all():
        db.add(m.BrandPlatformConfig(
            brand_id=b.id, platform_code=p.code, enabled=True,
            frequency_count=1, frequency_unit="day", execution_config={"model": p.code},
        ))
    _audit(db, "新增品牌", "brand", b.id, {"name": b.brand_name})
    db.commit()
    return row(b)


@router.delete("/brands/{brand_id}")
def delete_brand(brand_id: str, db: Session = Depends(get_db)):
    _require_super_only("删除品牌")
    b = _brand_or_404(db, brand_id)
    alive = db.query(m.Brand).filter(m.Brand.deleted_at.is_(None)).count()
    if alive <= 1:
        raise HTTPException(400, "至少保留一个品牌，无法删除")
    b.deleted_at = now_cn()
    b.status = 2
    b.updated_at = now_cn()
    _audit(db, "删除品牌（软删除，数据保留）", "brand", brand_id, {"name": b.brand_name})
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 品牌监测平台配置（启用/停用、频率）
# --------------------------------------------------------------------------
class PlatformConfigUpdate(BaseModel):
    enabled: Optional[bool] = None
    frequency_count: Optional[int] = None
    frequency_unit: Optional[str] = None
    execution_config: Optional[dict] = None


@router.patch("/brands/{brand_id}/platform-configs/{platform_code}")
def update_platform_config(
    brand_id: str, platform_code: str, payload: PlatformConfigUpdate, db: Session = Depends(get_db)
):
    _brand_or_404(db, brand_id)
    c = (
        db.query(m.BrandPlatformConfig)
        .filter(
            m.BrandPlatformConfig.brand_id == brand_id,
            m.BrandPlatformConfig.platform_code == platform_code,
        )
        .first()
    )
    if not c:
        # 老品牌可能缺某平台配置，切换时自动补建
        if not db.get(m.Platform, platform_code):
            raise HTTPException(404, f"平台 {platform_code} 不存在")
        c = m.BrandPlatformConfig(
            brand_id=brand_id, platform_code=platform_code,
            enabled=True, frequency_count=1, frequency_unit="day",
            execution_config={"model": platform_code},
        )
        db.add(c)
        db.flush()
    changed = payload.model_dump(exclude_none=True)
    new_ec = changed.pop("execution_config", None)
    for k, v in changed.items():
        setattr(c, k, v)
    if new_ec is not None:
        # 合并而非整体替换：空值（""/{}/[]/None）不覆盖已有配置，避免保存时误清 API Key
        merged = dict(c.execution_config or {})
        for k, v in (new_ec or {}).items():
            if v is None or v == "" or v == {} or v == []:
                continue
            merged[k] = v
        c.execution_config = merged
        action = f"配置采集接口 {platform_code}"
    elif "enabled" in changed:
        action = f"{'启用' if c.enabled else '停用'}监测平台 {platform_code}"
    else:
        action = f"调整监测平台 {platform_code}"
    _audit(db, action, "brand_platform_config", f"{brand_id}:{platform_code}", changed)
    db.commit()
    return row(c)


# --------------------------------------------------------------------------
# 采集
# --------------------------------------------------------------------------
@router.get("/collector/adapters")
def list_adapters(db: Session = Depends(get_db)):
    collector._ensure_adapters()
    platforms = (
        db.query(m.Platform).filter(m.Platform.enabled.is_(True)).all()
    )
    platforms.sort(key=lambda p: platform_sort_key(p.code))
    return {
        "list": [{"code": c, "name": cls.name, "kind": "adapter"} for c, cls in collector.ADAPTERS.items()],
        "platforms": [{"code": p.code, "name": p.name, "kind": "platform"} for p in platforms],
    }


class CollectRequest(BaseModel):
    platform: str = "demo"
    brand_id: Optional[str] = None
    limit: Optional[int] = None


@router.post("/collector/run")
def trigger_collection(payload: CollectRequest, db: Session = Depends(get_db)):
    """手动触发一轮采集。同步执行；量大时建议改为后台任务队列。"""
    _require_brand_scope(payload.brand_id)
    if payload.brand_id:
        _assert_brand_access(payload.brand_id)
    try:
        stats = collector.run_collection(payload.platform, payload.brand_id, payload.limit)
    except SystemExit as e:
        raise HTTPException(400, str(e))
    _audit(db, "手动触发采集", "collect", payload.platform, stats)
    db.commit()
    return {"ok": True, "stats": stats}


class PromptCollectRequest(BaseModel):
    prompt_id: str = ""      # 单条采集（兼容旧用法）
    prompt_ids: list[str] = []  # 批量采集：勾选的提问逐条跑
    adapter: str = "http"    # http=AI 接口抓取，browser=浏览器抓取
    force: bool = False      # True=全量重采；默认跳过已有成功回答的平台
    single_test: bool = False # 行内单条测试：不创建/修改 PromptCollectBatch
    share_id: str = ""       # 分配批次内执行 AI 采集时传入同一分享批次


PROMPT_RUN_JOB: dict = {
    "status": "idle", "log": [], "prompt_id": "", "prompt_ids": [], "adapter": "",
    "started_at": None, "finished_at": None, "error": "", "stats": None,
    "brand_id": "", "completed_prompt_ids": [], "pending_prompt_ids": [],
    "incomplete_reason": "", "batch_id": "", "force": False, "single_test": False,
}

# 手动停止信号：协作式中止——当前这条采完后停止，不在采集中途硬断（避免留脏数据）
PROMPT_RUN_STOP = threading.Event()

# 每采完 N 个 query（默认 3 个），插一道随机「十万个为什么」混淆提问；问完即丢，不入业务库
CURIOSITY_PROBE_EVERY = 3


def _brand_of_prompts(ids: list[str]) -> str:
    with SessionLocal() as s:
        row = s.query(m.Prompt.brand_id).filter(m.Prompt.id.in_(ids)).first()
        return row[0] if row and row[0] else ""


def _prompt_batch_outstanding(batch: m.PromptCollectBatch) -> list[str]:
    completed = set(batch.completed_prompt_ids or [])
    return [pid for pid in (batch.prompt_ids or []) if pid not in completed]


def _reconcile_prompt_batch_scope(db: Session, batch: m.PromptCollectBatch) -> bool:
    """按当前启用平台结算 AI 批次，避免被已移除平台的旧失败长期锁住。"""
    if batch.status not in ("running", "incomplete"):
        return False
    from ..collector import resolve_prompt_platforms, successful_platforms

    prompt_ids = list(batch.prompt_ids or [])
    brand = db.get(m.Brand, batch.brand_id)
    if not brand:
        return False
    prompts = {
        p.id: p
        for p in db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids or ["-"])).all()
    }
    enabled_platforms = {
        code for (code,) in db.query(m.Platform.code)
        .filter(m.Platform.enabled.is_(True))
        .all()
    }
    brand_platforms = {
        row.platform_code
        for row in db.query(m.BrandPlatformConfig)
        .filter(
            m.BrandPlatformConfig.brand_id == batch.brand_id,
            m.BrandPlatformConfig.enabled.is_(True),
        )
        .all()
    }
    visible = enabled_platforms & brand_platforms
    # 只认本批次创建之后的成功回答，历史采集不算完成（与 collect_share 结算口径一致）
    done_map = successful_platforms(db, batch.brand_id, prompt_ids,
                                    since=batch.created_at)
    completed = list(batch.completed_prompt_ids or [])
    added = False
    for pid in prompt_ids:
        prompt = prompts.get(pid)
        if not prompt or pid in completed:
            continue
        allowed = [
            code for code in resolve_prompt_platforms(db, brand, prompt)
            if code in visible
        ]
        if allowed and set(allowed) <= done_map.get(pid, set()):
            completed.append(pid)
            added = True
    if not added:
        return False
    pending = [pid for pid in prompt_ids if pid not in completed]
    batch.completed_prompt_ids = completed
    batch.pending_prompt_ids = pending
    batch.incomplete_reason = ""
    if not pending:
        batch.status = "done"
        batch.finished_at = now_cn()
    return True


def _sync_assignment_prompt_status(
    prompt_id: str, adapter: str, successful_platforms: list[str],
    complete: bool,
) -> None:
    """把单条 AI/浏览器采集的成功渠道同步到当前分配批次。"""
    with SessionLocal() as s:
        batches = (
            s.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.status.in_(("assigned", "running", "incomplete", "failed")))
            .all()
        )
        success_codes = [c for c in dict.fromkeys(successful_platforms or []) if c]
        changed = False
        for batch in batches:
            if prompt_id not in (batch.prompt_ids or []):
                continue
            results = dict(batch.prompt_results or {})
            platform_results = dict(batch.platform_results or {})
            prompt_platforms = dict(platform_results.get(prompt_id) or {})
            for code in success_codes:
                prompt_platforms[code] = {
                    "status": "success",
                    "error": "",
                }
            if prompt_platforms:
                platform_results[prompt_id] = prompt_platforms
                batch.platform_results = platform_results
            label = "AI抓取" if adapter == "http" else "本机浏览器"
            log_lines = []
            if success_codes:
                log_lines.append(
                    f"{label}成功渠道：{', '.join(success_codes)}"
                )
            if complete:
                results[prompt_id] = "success"
                batch.prompt_results = results
                log_lines.append(f"{label}完成此提问")
            pending = [pid for pid in (batch.prompt_ids or []) if results.get(pid) != "success"]
            if complete and not pending:
                batch.status = "done"
                batch.done_at = now_cn()
                log_lines.append("本批全部勾选项已完成，分配数据已释放")
            elif not complete and batch.status in ("assigned", "running"):
                batch.status = "incomplete"
                log_lines.append("本次渠道采集未全部成功，批次保留给其他采集方式补采")
            if log_lines:
                batch.log = (batch.log or [])[-200:] + [
                    f"[{now_cn().strftime('%H:%M:%S')}] {line}"
                    for line in log_lines
                ]
            changed = True
        if changed:
            s.commit()


def _save_prompt_batch(
    batch_id: str, status: str, completed: list[str], pending: list[str],
    reason: str = "", finished: bool = False,
) -> None:
    with SessionLocal() as s:
        batch = s.get(m.PromptCollectBatch, batch_id)
        if not batch:
            return
        batch.status = status
        batch.completed_prompt_ids = list(dict.fromkeys(completed))
        batch.pending_prompt_ids = list(dict.fromkeys(pending))
        batch.incomplete_reason = (reason or "")[:500]
        if finished:
            batch.finished_at = now_cn()
        s.commit()


def _mark_ai_batch_prompt_complete(prompt_id: str) -> None:
    """单条测试成功后，从包含该提问的未完成 AI 批次中移除待办。"""
    with SessionLocal() as s:
        batches = (
            s.query(m.PromptCollectBatch)
            .filter(m.PromptCollectBatch.status.in_(("running", "incomplete")))
            .all()
        )
        changed = False
        for batch in batches:
            if prompt_id not in (batch.prompt_ids or []):
                continue
            completed = list(batch.completed_prompt_ids or [])
            if prompt_id not in completed:
                completed.append(prompt_id)
            pending = [
                pid for pid in (batch.prompt_ids or [])
                if pid not in completed
            ]
            batch.completed_prompt_ids = completed
            batch.pending_prompt_ids = pending
            batch.incomplete_reason = ""
            if not pending:
                batch.status = "done"
                batch.finished_at = now_cn()
            changed = True
        if changed:
            s.commit()


def _hydrate_prompt_run_from_db(db: Session, brand_id: str) -> None:
    """服务重启后恢复未完成批次，防止内存任务丢失后绕过批次闸门。"""
    if PROMPT_RUN_JOB.get("status") == "running":
        return
    released = release_previous_day_ai_batches(
        db,
        brand_id=brand_id,
        active_ids={
            PROMPT_RUN_JOB.get("batch_id")
        } if PROMPT_RUN_JOB.get("status") == "running" else set(),
    )
    if PROMPT_RUN_JOB.get("batch_id") in released:
        PROMPT_RUN_JOB.update(
            status="idle",
            pending_prompt_ids=[],
            incomplete_reason="",
            batch_id="",
        )
    if PROMPT_RUN_JOB.get("single_test"):
        return
    # 当前进程已经执行/结束的任务保留原始日志。
    # 只有内存状态为空（例如 API 重启）时，才从数据库恢复并写入“已恢复”日志。
    if (
        PROMPT_RUN_JOB.get("batch_id")
        and PROMPT_RUN_JOB.get("brand_id") == brand_id
        and PROMPT_RUN_JOB.get("status") != "idle"
    ):
        return
    batch = (
        db.query(m.PromptCollectBatch)
        .filter(
            m.PromptCollectBatch.brand_id == brand_id,
            m.PromptCollectBatch.status.in_(("running", "incomplete")),
        )
        .order_by(m.PromptCollectBatch.created_at.desc())
        .first()
    )
    if not batch:
        return
    if _reconcile_prompt_batch_scope(db, batch):
        db.commit()
    if batch.status == "done":
        if PROMPT_RUN_JOB.get("batch_id") == batch.id:
            PROMPT_RUN_JOB.update(
                status="done",
                completed_prompt_ids=list(batch.completed_prompt_ids or []),
                pending_prompt_ids=[],
                incomplete_reason="",
                finished_at=(batch.finished_at.isoformat() if batch.finished_at else now_cn().isoformat()),
            )
        return
    if batch.status == "running":
        batch.status = "incomplete"
        batch.incomplete_reason = "后台服务重启，上一批保留为未完成"
        batch.pending_prompt_ids = _prompt_batch_outstanding(batch)
        db.commit()
    pending = list(batch.pending_prompt_ids or _prompt_batch_outstanding(batch))
    PROMPT_RUN_JOB.update(
        status="incomplete", log=["上一批采集未完成，批次状态已从数据库恢复"],
        prompt_id=(pending[0] if pending else ""), prompt_ids=list(batch.prompt_ids or []),
        adapter=batch.adapter, started_at=(batch.created_at.isoformat() if batch.created_at else None),
        finished_at=None, error="", stats=None, brand_id=batch.brand_id,
        completed_prompt_ids=list(batch.completed_prompt_ids or []),
        pending_prompt_ids=pending, incomplete_reason=batch.incomplete_reason or "存在尚未完成的勾选项",
        batch_id=batch.id,
    )


def _prompt_collection_complete(stats: dict | None) -> bool:
    """勾选项必须所有目标平台都成功；失败或非「已成功略过」的跳过都算未完成。"""
    if not stats or stats.get("hard_stop"):
        return False
    if int(stats.get("errors") or 0) > 0:
        return False
    skipped = int(stats.get("skipped_platforms") or 0)
    skipped_ok = int(stats.get("skipped_success") or 0)
    other_skip = max(0, skipped - skipped_ok)
    if other_skip > 0:
        return False
    # 新采成功，或全部因已有成功回答而略过，都算完成
    return int(stats.get("records") or 0) > 0 or skipped_ok > 0


def _plog(msg: str) -> None:
    PROMPT_RUN_JOB["log"].append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


@router.post("/collector/prompt/run")
def run_prompt_collection(payload: PromptCollectRequest, db: Session = Depends(get_db)):
    """单条/批量提问采集：后台任务执行，过程日志经 /collector/prompt/run/status 轮询。"""
    if PROMPT_RUN_JOB.get("status") == "running":
        raise HTTPException(409, "已有单条采集任务在运行，请稍候")
    if payload.adapter not in ("http", "browser"):
        raise HTTPException(400, "adapter 仅支持 http（AI 抓取）/ browser（浏览器抓取）")
    ids = list(dict.fromkeys(
        i for i in (payload.prompt_ids or ([payload.prompt_id] if payload.prompt_id else [])) if i
    ))
    if not ids:
        raise HTTPException(400, "请先勾选要采集的提问")
    found = {p.id for p in db.query(m.Prompt).filter(m.Prompt.id.in_(ids)).all()}
    missing = [i for i in ids if i not in found]
    if missing:
        raise HTTPException(404, f"提问不存在：{','.join(missing[:3])}")
    brand_id = prompts_brand = _brand_of_prompts(ids)
    if brand_id:
        _assert_brand_access(brand_id)
    if payload.share_id:
        share = db.get(m.CollectShare, payload.share_id)
        if not share:
            raise HTTPException(404, "分配采集批次不存在")
        if set(ids) != set(share.prompt_ids or []):
            raise HTTPException(400, "AI 采集必须使用分配批次锁定的全部提问")
        active_share = (
            db.query(m.CollectShareBatch)
            .filter(
                m.CollectShareBatch.share_id == share.id,
                m.CollectShareBatch.status.in_(("assigned", "running", "incomplete", "failed")),
            )
            .order_by(m.CollectShareBatch.created_at.desc())
            .first()
        )
        if not active_share:
            raise HTTPException(409, "该分配批次已完成或已释放，不能继续 AI 采集")
        if active_share.status == "running":
            raise HTTPException(409, "该批次正在采集中，请勿同时启动小助手和 AI 采集")
        active_share.status = "running"
        active_share.adapter = "http"
        active_share.log = (active_share.log or [])[-200:] + [
            f"[{now_cn().strftime('%H:%M:%S')}] 启动分配批次 AI 采集"
        ]
        brand_id = prompts_brand = share.brand_id
    released = release_previous_day_ai_batches(
        db, brand_id=brand_id, active_ids=set(),
    )
    if PROMPT_RUN_JOB.get("batch_id") in released:
        PROMPT_RUN_JOB.update(
            status="idle",
            pending_prompt_ids=[],
            incomplete_reason="",
            batch_id="",
        )
    if payload.single_test:
        if len(ids) != 1:
            raise HTTPException(400, "单条测试一次只能选择 1 条提问")
        PROMPT_RUN_STOP.clear()
        PROMPT_RUN_JOB.update(
            status="running", log=[], prompt_id=ids[0], prompt_ids=list(ids),
            adapter=payload.adapter, started_at=now_cn().isoformat(),
            finished_at=None, error="", stats=None, brand_id=brand_id,
            completed_prompt_ids=[], pending_prompt_ids=list(ids),
            incomplete_reason="", batch_id="",
            force=bool(payload.force), single_test=True,
        )
        label = "浏览器单条测试" if payload.adapter == "browser" else "AI 单条测试"
        _plog(f"启动{label}：不受 AI/分配批次锁限制，结果仍写入采集记录")
        threading.Thread(target=_bg_prompt_run, daemon=True).start()
        return {"ok": True, "status": "running", "total": 1, "single_test": True}
    # AI 批次只记录本次执行进度，不再锁定提问或阻止下一批。
    # 新一轮开始时把品牌下旧的活动批次归档为 released。
    previous_batches = (
        db.query(m.PromptCollectBatch)
        .filter(
            m.PromptCollectBatch.brand_id == prompts_brand,
            m.PromptCollectBatch.status.in_(("running", "incomplete")),
        )
        .all()
    )
    for previous in previous_batches:
        previous.status = "released"
        previous.pending_prompt_ids = []
        previous.incomplete_reason = "已开始新的 AI 采集批次，旧批次自动归档"
        previous.finished_at = now_cn()
    batch = m.PromptCollectBatch(
        id=f"pc{uuid.uuid4().hex[:14]}", brand_id=prompts_brand, adapter=payload.adapter,
        prompt_ids=ids, completed_prompt_ids=[], pending_prompt_ids=ids,
        status="running", created_at=now_cn(),
    )
    db.add(batch)
    completed = []
    pending = list(ids)
    PROMPT_RUN_STOP.clear()   # 新任务开始前清掉上次的停止信号
    db.commit()
    PROMPT_RUN_JOB.update(
        status="running", log=[], prompt_id=ids[0], prompt_ids=ids, adapter=payload.adapter,
        started_at=now_cn().isoformat(), finished_at=None, error="", stats=None,
        brand_id=brand_id, completed_prompt_ids=completed, pending_prompt_ids=pending,
        incomplete_reason="", batch_id=batch.id, force=bool(getattr(payload, "force", False)),
        single_test=False,
    )
    label = "浏览器抓取" if payload.adapter == "browser" else "AI抓取"
    _plog(f"启动{label}任务（共 {len(ids)} 条提问）")
    if payload.adapter == "browser":
        _plog(f"浏览器采集每 {CURIOSITY_PROBE_EVERY} 条插入一道十万个为什么混淆提问（不入库）")
    else:
        _plog("AI 采集不做十万个为什么混淆提问")
    db.commit()
    threading.Thread(target=_bg_prompt_run, daemon=True).start()
    return {"ok": True, "status": "running", "total": len(ids)}


@router.get("/collector/prompt/run/status")
def prompt_run_status(brand_id: str = "", db: Session = Depends(get_db)) -> dict:
    _assert_brand_access(PROMPT_RUN_JOB.get("brand_id") or "")
    if brand_id:
        _assert_brand_access(brand_id)
        _hydrate_prompt_run_from_db(db, brand_id)
    return PROMPT_RUN_JOB


@router.post("/collector/prompt/run/stop")
def stop_prompt_run() -> dict:
    """手动停止正在运行的批量/单条采集：协作式中止，当前这条采完后停止。"""
    _assert_brand_access(PROMPT_RUN_JOB.get("brand_id") or "")
    if PROMPT_RUN_JOB.get("status") != "running":
        raise HTTPException(409, "当前没有正在运行的采集任务")
    PROMPT_RUN_STOP.set()
    _plog("收到停止指令：当前这条提问采完后停止（已采集的结果保留）")
    return {"ok": True, "status": "stopping"}


@router.post("/collector/prompt/run/release")
def release_prompt_run_batches(brand_id: str, db: Session = Depends(get_db)) -> dict:
    """释放某品牌已结束但未完成的 AI 批次锁。

    仅释放流程锁，不删除回答、不把未采渠道标记为成功。
    """
    _brand_or_404(db, brand_id)
    if (
        PROMPT_RUN_JOB.get("status") == "running"
        and PROMPT_RUN_JOB.get("brand_id") == brand_id
    ):
        raise HTTPException(409, "AI 采集正在运行，请先停止后再释放批次")
    batches = (
        db.query(m.PromptCollectBatch)
        .filter(
            m.PromptCollectBatch.brand_id == brand_id,
            m.PromptCollectBatch.status.in_(("running", "incomplete")),
        )
        .all()
    )
    released_ids = []
    for batch in batches:
        batch.status = "released"
        batch.pending_prompt_ids = []
        batch.incomplete_reason = "管理员主动释放 AI 批次锁（未采渠道不视为成功）"
        batch.finished_at = now_cn()
        released_ids.append(batch.id)
    if released_ids:
        admin = get_current_admin()
        db.add(m.AuditLog(
            team_id="",
            user_name=admin.username if admin else "system",
            action="释放 AI 采集批次锁",
            target_type="prompt_collect_batch",
            target_id=",".join(released_ids)[:64],
            target_name=f"{len(released_ids)} 个批次",
            detail={"batch_ids": released_ids, "brand_id": brand_id},
            ip="admin-console",
            created_at=now_cn(),
        ))
        db.commit()
    if (
        PROMPT_RUN_JOB.get("brand_id") == brand_id
        and PROMPT_RUN_JOB.get("status") != "running"
    ):
        PROMPT_RUN_JOB.update(
            status="idle",
            pending_prompt_ids=[],
            incomplete_reason="",
            batch_id="",
        )
    return {"ok": True, "released": len(released_ids), "batch_ids": released_ids}


# ---- 十万个为什么题库（采集探针用，回答不入库）----
class CuriosityAddRequest(BaseModel):
    question: str
    category: str = "自定义"


@router.get("/curiosity-questions")
def list_curiosity_questions(
    page: int = 1,
    page_size: int = 50,
    q: str = "",
    category: str = "",
    db: Session = Depends(get_db),
):
    from ..why_library import ensure_curiosity_library

    seeded = ensure_curiosity_library(db)
    query = db.query(m.CuriosityQuestion)
    if q:
        query = query.filter(m.CuriosityQuestion.question.like(f"%{q}%"))
    if category:
        query = query.filter(m.CuriosityQuestion.category == category)
    total = query.count()
    rows = (
        query.order_by(m.CuriosityQuestion.category, m.CuriosityQuestion.id)
        .offset((max(page, 1) - 1) * page_size)
        .limit(page_size)
        .all()
    )
    cats = sorted({r[0] for r in db.query(m.CuriosityQuestion.category).distinct().all() if r[0]})
    return {
        "total": total,
        "page": page,
        "page_size": page_size,
        "categories": cats,
        "seeded": seeded,
        "list": [
            {
                "id": r.id,
                "question": r.question,
                "category": r.category or "",
                "enabled": bool(r.enabled),
                "used_count": r.used_count or 0,
                "last_used_at": r.last_used_at or "",
            }
            for r in rows
        ],
    }


@router.post("/curiosity-questions")
def add_curiosity_question(payload: CuriosityAddRequest, db: Session = Depends(get_db)):
    text = (payload.question or "").strip()
    if not text:
        raise HTTPException(400, "题目不能为空")
    if db.query(m.CuriosityQuestion).filter(m.CuriosityQuestion.question == text).first():
        raise HTTPException(400, "该题目已存在")
    row = m.CuriosityQuestion(
        id=_new_id(),
        question=text,
        category=(payload.category or "自定义").strip(),
        enabled=True,
        used_count=0,
        created_at=now_cn().isoformat(),
    )
    db.add(row)
    _audit(db, "新增十万个为什么", "curiosity", row.id, {"question": text})
    db.commit()
    return {"ok": True, "id": row.id, "question": text, "category": row.category}


@router.delete("/curiosity-questions/{qid}")
def delete_curiosity_question(qid: str, db: Session = Depends(get_db)):
    row = db.get(m.CuriosityQuestion, qid)
    if not row:
        raise HTTPException(404, "题目不存在")
    db.delete(row)
    _audit(db, "删除十万个为什么", "curiosity", qid, {"question": row.question})
    db.commit()
    return {"ok": True}


class CuriosityUpdateRequest(BaseModel):
    enabled: Optional[bool] = None
    category: Optional[str] = None
    question: Optional[str] = None


@router.patch("/curiosity-questions/{qid}")
def update_curiosity_question(qid: str, payload: CuriosityUpdateRequest, db: Session = Depends(get_db)):
    row = db.get(m.CuriosityQuestion, qid)
    if not row:
        raise HTTPException(404, "题目不存在")
    if payload.enabled is not None:
        row.enabled = payload.enabled
    if payload.category:
        row.category = payload.category
    if payload.question:
        row.question = payload.question.strip()
    _audit(db, "编辑十万个为什么", "curiosity", qid, {"enabled": bool(row.enabled)})
    db.commit()
    return {"ok": True, "id": qid, "enabled": bool(row.enabled), "category": row.category or ""}


@router.patch("/curiosity-questions")
def bulk_toggle_curiosity(enabled: bool, category: str = "", db: Session = Depends(get_db)):
    """按分类批量启用/停用：想让抽题更「迷惑」，可把正经科普类整类停用。"""
    query = db.query(m.CuriosityQuestion)
    if category:
        query = query.filter(m.CuriosityQuestion.category == category)
    n = query.update({m.CuriosityQuestion.enabled: enabled}, synchronize_session=False)
    _audit(db, "批量启停十万个为什么", "curiosity", category or "all", {"enabled": enabled, "count": n})
    db.commit()
    return {"ok": True, "updated": n, "enabled": enabled, "category": category or "全部"}


@router.post("/collector/curiosity/probe")
def run_curiosity_probe_now(adapter: str = "http", brand_id: str = "", db: Session = Depends(get_db)):
    """手动抽一道随机探针提问试跑（回答不入库），用于验证题库与平台是否正常作答。"""
    if adapter not in ("http", "browser"):
        raise HTTPException(400, "adapter 仅支持 http / browser")
    _require_brand_scope(brand_id)
    bid = brand_id
    if not bid:
        row = db.query(m.Brand.id).order_by(m.Brand.id).first()
        bid = row[0] if row else ""
    if not bid:
        raise HTTPException(400, "请传 brand_id")
    _assert_brand_access(bid)
    logs: list[str] = []
    try:
        stats = collector.run_curiosity_probe(bid, adapter, log_fn=logs.append)
    except SystemExit as exc:
        raise HTTPException(400, str(exc))
    return {"ok": True, "brand_id": bid, "adapter": adapter, "result": stats, "log": logs}


def _bg_prompt_run() -> None:
    job = PROMPT_RUN_JOB
    try:
        ids = job.get("prompt_ids") or ([job["prompt_id"]] if job.get("prompt_id") else [])
        totals = {
            "records": 0, "citations": 0, "failed": 0, "completed": 0,
            "probes": 0, "probe_questions": [],
        }
        brand_id = _brand_of_prompts(ids)
        completed: list[str] = list(job.get("completed_prompt_ids") or [])
        pending: list[str] = list(job.get("pending_prompt_ids") or ids)
        totals["completed"] = len(completed)
        batch_id = job.get("batch_id") or ""
        single_test = bool(job.get("single_test"))
        for idx, pid in enumerate(ids, 1):
            if pid in completed:
                continue
            if PROMPT_RUN_STOP.is_set():
                pending = [x for x in ids[idx - 1:] if x not in completed]
                _plog("已手动停止：本批仍有勾选项未完成，不能进入下一批")
                break
            with SessionLocal() as s:
                p = s.get(m.Prompt, pid)
                _plog(f"—— [{idx}/{len(ids)}] {p.query_str[:40] if p else pid} ——")
            try:
                stats = collector.run_single_prompt(pid, job["adapter"], log_fn=_plog, force=bool(job.get("force")))
                stats = stats or {}
                totals["records"] += stats.get("records", 0)
                totals["citations"] += stats.get("citations", 0)
                with SessionLocal() as s:
                    _audit(s, "单条提问采集", "collector", pid, stats)
                    s.commit()
            except (SystemExit, Exception) as exc:  # noqa: BLE001 当前项失败后继续处理本批
                totals["failed"] += 1
                _plog(f"本条失败：{type(exc).__name__}: {str(exc)[:150]}")
                job["incomplete_reason"] = f"{type(exc).__name__}: {str(exc)[:200]}"
                pending = [x for x in ids if x not in completed]
                if batch_id:
                    _save_prompt_batch(
                        batch_id, "running", completed, pending,
                        job["incomplete_reason"],
                    )
                _plog("本条未完成；继续处理本批剩余提问，结束后失败项重新进入待选择池")
                continue
            run_complete = _prompt_collection_complete(stats)
            _sync_assignment_prompt_status(
                pid, job["adapter"], list(stats.get("platforms") or []),
                complete=run_complete,
            )
            if not run_complete:
                totals["failed"] += 1
                job["incomplete_reason"] = (
                    stats.get("last_error")
                    or f"成功 {stats.get('records', 0)}、失败 {stats.get('errors', 0)}、"
                       f"跳过 {stats.get('skipped_platforms', 0)}"
                )
                pending = [x for x in ids if x not in completed]
                if batch_id:
                    _save_prompt_batch(
                        batch_id, "running", completed, pending,
                        job["incomplete_reason"],
                    )
                _plog(f"本条未完成：{job['incomplete_reason']}；继续处理本批剩余提问")
                continue
            completed.append(pid)
            if job.get("single_test"):
                _mark_ai_batch_prompt_complete(pid)
            totals["completed"] = len(completed)
            pending = [x for x in ids if x not in completed]
            job["completed_prompt_ids"] = list(completed)
            job["pending_prompt_ids"] = list(pending)
            if batch_id:
                _save_prompt_batch(batch_id, "running", completed, pending)
            # 每采完 3 个 query 就插一道随机「十万个为什么」混淆提问（问完即丢，不入库）
            # 仅浏览器采集需要拟人化混淆；AI 接口采集走直连接口，不加探针
            if job["adapter"] == "browser" and idx % CURIOSITY_PROBE_EVERY == 0:
                _plog(f"—— 已采完 {idx} 个 query，插入一道随机十万个为什么 ——")
                try:
                    probe = collector.run_curiosity_probe(brand_id, job["adapter"], log_fn=_plog)
                    totals["probes"] += 1
                    if probe.get("question"):
                        totals["probe_questions"].append(probe["question"])
                except Exception as exc:  # noqa: BLE001 探针失败不影响整批结果
                    _plog(f"探针跳过：{type(exc).__name__}: {str(exc)[:120]}")
        if PROMPT_RUN_STOP.is_set() and single_test:
            reason = job.get("incomplete_reason") or "单条测试被手动停止"
            job.update(
                status="stopped", finished_at=now_cn().isoformat(), stats=totals,
                completed_prompt_ids=completed, pending_prompt_ids=pending,
                incomplete_reason=reason,
            )
            _plog("单条测试已停止；未产生新的 AI 批次锁")
        elif PROMPT_RUN_STOP.is_set():
            reason = job.get("incomplete_reason") or "存在尚未完成的勾选项"
            job.update(
                status="incomplete", finished_at=now_cn().isoformat(), stats=totals,
                completed_prompt_ids=completed, pending_prompt_ids=pending,
                incomplete_reason=reason,
            )
            if batch_id:
                _save_prompt_batch(batch_id, "incomplete", completed, pending, reason, finished=True)
            _plog(f"本批已停止：已完成 {len(completed)}/{len(ids)}；未完成项仍保留在本批")
        elif pending and single_test:
            reason = job.get("incomplete_reason") or "单条测试未通过"
            job.update(
                status="failed", finished_at=now_cn().isoformat(), stats=totals,
                completed_prompt_ids=completed, pending_prompt_ids=pending,
                incomplete_reason=reason, error=reason,
            )
            _plog(f"单条测试失败：{reason}；未产生新的 AI 批次锁")
        elif pending:
            reason = job.get("incomplete_reason") or "存在尚未完成的勾选项"
            job.update(
                status="incomplete", finished_at=now_cn().isoformat(), stats=totals,
                completed_prompt_ids=completed, pending_prompt_ids=pending,
                incomplete_reason=reason,
            )
            if batch_id:
                _save_prompt_batch(batch_id, "incomplete", completed, pending, reason, finished=True)
            _plog(
                f"本批执行完毕：成功 {len(completed)} 条已释放；"
                f"{len(pending)} 条失败或未采项仍锁定在本批，全部成功前不能开始下一批"
            )
        else:
            job.update(
                status="done", finished_at=now_cn().isoformat(), stats=totals,
                completed_prompt_ids=completed, pending_prompt_ids=[], incomplete_reason="",
            )
            if batch_id:
                _save_prompt_batch(batch_id, "done", completed, [], finished=True)
            _plog(f"全部完成：入库 {totals['records']} 条回答 · 引用 {totals['citations']} 条"
                  + (f" · 失败 {totals['failed']} 条" if totals["failed"] else "")
                  + (f" · 混淆提问 {totals['probes']} 道（不入库）" if totals["probes"] else ""))
    except SystemExit as exc:
        _plog(f"任务终止：{exc}")
        pending = list(job.get("pending_prompt_ids") or job.get("prompt_ids") or [])
        if job.get("batch_id"):
            _save_prompt_batch(
                job["batch_id"], "incomplete", list(job.get("completed_prompt_ids") or []),
                pending, str(exc), finished=True,
            )
        single_status = "failed" if job.get("single_test") else "incomplete"
        job.update(status=single_status, error=str(exc), finished_at=now_cn().isoformat(),
                   incomplete_reason=str(exc),
                   pending_prompt_ids=pending)
    except Exception as exc:  # noqa: BLE001
        _plog(f"任务失败：{type(exc).__name__}: {exc}")
        pending = list(job.get("pending_prompt_ids") or job.get("prompt_ids") or [])
        if job.get("batch_id"):
            _save_prompt_batch(
                job["batch_id"], "incomplete", list(job.get("completed_prompt_ids") or []),
                pending, str(exc), finished=True,
            )
        single_status = "failed" if job.get("single_test") else "incomplete"
        job.update(status=single_status, error=str(exc), finished_at=now_cn().isoformat(),
                   incomplete_reason=str(exc),
                   pending_prompt_ids=pending)


# --------------------------------------------------------------------------
# 浏览器采集：环境自检 / 一键安装 / 一键测试
# --------------------------------------------------------------------------
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import threading
import time

BROWSER_JOB: dict = {"status": "idle", "log": [], "started_at": None, "finished_at": None, "error": ""}


def _run_cmd(cmd: list[str]) -> tuple[int, str]:
    p = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="ignore")
    return p.returncode, ((p.stdout or "") + (p.stderr or "")).strip()


def _chromium_path() -> str:
    """返回 chromium 可执行文件路径；不可用时抛异常。"""
    from playwright.sync_api import sync_playwright

    with sync_playwright() as p:
        return p.chromium.executable_path


def _doctor(db: Session, brand_id: str | None, platform: str | None) -> list[dict]:
    items: list[dict] = []

    has_mod = importlib.util.find_spec("playwright") is not None
    items.append({"key": "module", "name": "Playwright Python 包", "ok": has_mod,
                  "hint": "缺失时点「一键部署」自动 pip install"})

    exe, exe_err = "", ""
    if has_mod:
        try:
            exe = _chromium_path()
        except Exception as exc:  # noqa: BLE001
            exe_err = str(exc)[:160]
    ok_browser = bool(exe) and os.path.exists(exe)
    items.append({"key": "chromium", "name": "Chromium 浏览器内核", "ok": ok_browser,
                  "hint": exe if ok_browser else (exe_err or "未安装，点「一键部署」自动 playwright install chromium")})

    # 平台配置检查（chat_url / 登录态）
    if brand_id and platform:
        c = (
            db.query(m.BrandPlatformConfig)
            .filter(m.BrandPlatformConfig.brand_id == brand_id,
                    m.BrandPlatformConfig.platform_code == platform)
            .first()
        )
        ec = (c.execution_config if c and c.execution_config else {}) or {}
        effective_url = (ec.get("chat_url") or "").strip() or default_chat_url(platform)
        has_url = bool(effective_url)
        items.append({"key": "chat_url", "name": f"{platform} 对话页地址", "ok": has_url,
                      "hint": effective_url or "未配置，填写后保存"})
        state = ec.get("storage_state") or ""
        profile = ec.get("profile_dir") or ""
        if state:
            if not os.path.exists(state):
                ok_state, hint = False, f"文件不存在：{state}"
            else:
                try:
                    with open(state, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    if isinstance(data, dict) and "cookies" in data:
                        ok_state, hint = True, f"{state}（{len(data.get('cookies', []))} 条 Cookie）"
                    else:
                        ok_state, hint = False, f"{state} 不是有效的 storage_state（缺少 cookies 字段）"
                except Exception as exc:  # noqa: BLE001
                    ok_state, hint = False, f"{state} 内容不是合法 JSON：{str(exc)[:80]}"
        elif profile:
            ok_state, hint = os.path.isdir(profile), profile
        else:
            ok_state, hint = False, "未配置登录态（storage_state 或 profile_dir）"
        items.append({"key": "login", "name": "登录态", "ok": ok_state, "hint": hint})
    return items


@router.get("/collector/browser/doctor")
def browser_doctor(brand_id: str | None = None, platform: str | None = None, db: Session = Depends(get_db)):
    if brand_id:
        _assert_brand_access(brand_id)
    return {
        "items": _doctor(db, brand_id, platform),
        "job": BROWSER_JOB,
        "login_job": LOGIN_JOB,
        "defaults": {
            "states_dir": STATES_DIR,
            "profiles_dir": PROFILES_DIR,
            "shots_dir": SHOTS_DIR,
            "default_state": os.path.join(STATES_DIR, f"{platform or 'platform'}.json"),
            "default_profile": os.path.join(PROFILES_DIR, platform or "platform"),
        },
    }


def _bg_setup() -> None:
    BROWSER_JOB.update(status="running", log=[], started_at=now_cn().isoformat(),
                       finished_at=None, error="")
    log: list[str] = BROWSER_JOB["log"]
    try:
        # 一次性建好数据目录（登录态 / profile / 截图）
        for d in (STATES_DIR, PROFILES_DIR, SHOTS_DIR):
            os.makedirs(d, exist_ok=True)
        log.append(f"✓ 数据目录已就绪：{DATA_DIR}")
        BROWSER_JOB["log"] = list(log)

        if importlib.util.find_spec("playwright") is None:
            log.append("$ pip install playwright")
            rc, out = _run_cmd([sys.executable, "-m", "pip", "install", "-U", "playwright"])
            log.append(out[-1500:])
            if rc != 0:
                raise RuntimeError("pip install playwright 失败，请检查网络或 pip 源")
        else:
            log.append("✓ Playwright Python 包已安装")

        need = True
        try:
            need = not os.path.exists(_chromium_path())
        except Exception as exc:  # noqa: BLE001
            log.append(f"内核检测：{str(exc)[:160]}（尝试安装）")
        if need:
            log.append("$ playwright install chromium")
            rc, out = _run_cmd([sys.executable, "-m", "playwright", "install", "chromium"])
            log.append(out[-1500:])
            if rc != 0:
                raise RuntimeError("chromium 下载失败，请检查网络后重试")
        else:
            log.append("✓ Chromium 内核已就绪")
        BROWSER_JOB.update(status="done", finished_at=now_cn().isoformat())
    except Exception as exc:  # noqa: BLE001
        BROWSER_JOB.update(status="failed", error=str(exc), finished_at=now_cn().isoformat())
    finally:
        # 一键部署后清掉能力探测缓存，分享页无需重启即可看到网页版入口
        from ..browser_runtime import reset_server_browser_status

        reset_server_browser_status()


@router.post("/collector/browser/setup")
def browser_setup(db: Session = Depends(get_db)):
    if BROWSER_JOB.get("status") == "running":
        return {"ok": True, "status": "running"}
    threading.Thread(target=_bg_setup, daemon=True).start()
    _audit(db, "启动浏览器环境部署", "collector", "browser", {})
    db.commit()
    return {"ok": True, "status": "running"}


class BrowserTestRequest(BaseModel):
    platform: str = "qwen"
    brand_id: Optional[str] = None
    limit: int = 1


# ---- 登录态一键生成：弹出有头浏览器 → 用户手动登录 → 自动保存 storage_state ----
LOGIN_JOB: dict = {"status": "idle", "log": [], "platform": "", "error": ""}
_login_events: dict[str, threading.Event] = {}

DATA_DIR = os.getenv("GEO_DATA_DIR") or os.path.abspath(
    os.path.join(os.path.dirname(__file__), "..", "..", "data")
)
STATES_DIR = os.path.join(DATA_DIR, "states")
PROFILES_DIR = os.path.join(DATA_DIR, "profiles")
SHOTS_DIR = os.path.join(DATA_DIR, "shots")
ARTICLE_UPLOADS_DIR = os.path.join(DATA_DIR, "uploads", "articles")
# 本地导入文章的原始文档（与图片上传同走 /api/uploads 公开读取）
ARTICLE_SOURCES_DIR = os.path.join(DATA_DIR, "uploads", "article_sources")


@router.post("/uploads/image")
async def upload_article_image(
    file: UploadFile = File(...),
    brand_id: str = Form(""),
):
    """上传文章正文/缩略图图片：校验后压缩为 WebP，存到 data/uploads/articles。"""
    if brand_id:
        _assert_brand_access(brand_id)
    raw = await file.read()
    if not raw:
        raise HTTPException(400, "图片为空")
    if len(raw) > 10 * 1024 * 1024:
        raise HTTPException(400, "图片超过 10MB 上限")
    try:
        from PIL import Image, ImageOps

        im = Image.open(io.BytesIO(raw))
        im.load()
        if (im.format or "").upper() not in ("JPEG", "PNG", "WEBP", "GIF", "BMP"):
            raise ValueError("unsupported image format")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "不是有效的图片文件（支持 JPG/PNG/WebP/GIF/BMP）")
    im = ImageOps.exif_transpose(im)
    im.thumbnail((2000, 2000), Image.LANCZOS)
    im = im.convert("RGBA") if im.mode in ("RGBA", "LA", "P") else im.convert("RGB")
    buf = io.BytesIO()
    im.save(buf, "WEBP", quality=85, method=6)
    data = buf.getvalue()
    brand = re.sub(r"[^A-Za-z0-9_-]", "", brand_id or "")[:32] or "common"
    sub = now_cn().strftime("%Y%m")
    folder = os.path.join(ARTICLE_UPLOADS_DIR, brand, sub)
    os.makedirs(folder, exist_ok=True)
    name = f"{uuid.uuid4().hex}.webp"
    with open(os.path.join(folder, name), "wb") as f:
        f.write(data)
    return {
        "url": f"/api/uploads/articles/{brand}/{sub}/{name}",
        "width": im.width,
        "height": im.height,
        "size": len(data),
    }


def _platform_config(db: Session, brand_id: str, platform: str) -> m.BrandPlatformConfig:
    c = (
        db.query(m.BrandPlatformConfig)
        .filter(m.BrandPlatformConfig.brand_id == brand_id,
                m.BrandPlatformConfig.platform_code == platform)
        .first()
    )
    if not c:
        # 自动补建一条配置，避免"先配置才能登录"的死循环
        if not db.get(m.Platform, platform):
            raise HTTPException(404, f"平台 {platform} 不存在")
        c = m.BrandPlatformConfig(
            brand_id=brand_id, platform_code=platform, enabled=True,
            frequency_count=1, frequency_unit="day", execution_config={},
        )
        db.add(c)
        db.flush()
    return c


def _server_browser_paths(code: str, ec: dict) -> tuple[str, str]:
    """Resolve persisted browser assets inside the server data directory.

    Platform settings may be edited from another machine.  A Windows absolute
    path must not break server-side collection when the matching asset was
    uploaded under the server data directory.  Try the configured path and
    basename first, then the conventional per-platform location; fall back to
    a fresh browser context when nothing exists.
    """

    def resolve(value: str, base_dir: str, default_name: str, is_dir: bool) -> str:
        candidates: list[str] = []
        configured = (value or "").strip()
        if configured:
            candidates.append(configured)
            basename = os.path.basename(configured.replace("\\", "/"))
            if basename:
                candidates.append(os.path.join(base_dir, basename))
        candidates.append(os.path.join(base_dir, default_name))
        for candidate in candidates:
            ok = os.path.isdir(candidate) if is_dir else os.path.isfile(candidate)
            if ok:
                return os.path.abspath(candidate)
        return ""

    profile = resolve((ec or {}).get("profile_dir") or "", PROFILES_DIR, code, True)
    state = resolve((ec or {}).get("storage_state") or "", STATES_DIR, f"{code}.json", False)
    return profile, state


@router.post("/collector/browser/login")
def browser_login(payload: BrowserTestRequest, db: Session = Depends(get_db)):
    """一键生成登录态：弹出有头浏览器，用户登录后点「我已登录」保存。"""
    platform = payload.platform
    if LOGIN_JOB.get("status") == "running":
        if LOGIN_JOB.get("platform") == platform:
            return {"ok": True, "status": "running"}
        raise HTTPException(
            409,
            f"平台 {LOGIN_JOB.get('platform')} 的登录窗口还没关闭，"
            "请先完成该平台登录并保存，再登录其他平台",
        )
    browser_status = server_browser_status()
    if not browser_status["available"]:
        raise HTTPException(400, f"服务器浏览器不可用：{browser_status['reason']}")
    brand_id = payload.brand_id or ""
    if not brand_id:
        raise HTTPException(400, "缺少 brand_id")
    _assert_brand_access(brand_id)
    c = _platform_config(db, brand_id, platform)
    ec = c.execution_config or {}
    chat_url = (ec.get("chat_url") or "").strip() or default_chat_url(platform)
    if not chat_url:
        raise HTTPException(400, f"平台 {platform} 未配置对话页地址 chat_url，请先在上方填写并保存")

    _, state_path = _server_browser_paths(platform, ec)
    state_path = state_path or os.path.join(STATES_DIR, f"{platform}.json")
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    os.makedirs(PROFILES_DIR, exist_ok=True)
    os.makedirs(SHOTS_DIR, exist_ok=True)

    LOGIN_JOB.update(status="running", log=[], platform=platform, brand_id=brand_id, error="",
                     started_at=now_cn().isoformat(), finished_at=None)
    evt = threading.Event()
    _login_events[platform] = evt
    threading.Thread(
        target=_bg_login, args=(platform, brand_id, chat_url, state_path, ec.get("headless", True)),
        daemon=True,
    ).start()
    _audit(db, "启动登录态生成", "collector", platform, {"state_path": state_path})
    db.commit()
    return {"ok": True, "status": "running", "state_path": state_path}


def _bg_login(platform: str, brand_id: str, chat_url: str, state_path: str, headless: bool) -> None:
    log = LOGIN_JOB["log"]
    try:
        try:
            from patchright.sync_api import sync_playwright
        except ImportError:
            from playwright.sync_api import sync_playwright

        with sync_playwright() as p:
            try:
                # 与采集适配器一致：优先系统 Chrome（真 TLS 指纹）
                browser = p.chromium.launch(
                    headless=False, channel="chrome",
                    chromium_sandbox=chromium_sandbox_enabled(),
                )  # 登录必须有头
            except Exception:
                browser = p.chromium.launch(
                    headless=False,
                    chromium_sandbox=chromium_sandbox_enabled(),
                )
            ctx = browser.new_context(locale="zh-CN", viewport={"width": 1280, "height": 860})
            page = ctx.new_page()
            log.append(f"打开 {chat_url}，请在弹出的浏览器窗口中完成登录")
            LOGIN_JOB["log"] = list(log)
            page.goto(chat_url, wait_until="domcontentloaded")

            evt = _login_events.get(platform)
            deadline = time.time() + 600  # 最多等 10 分钟
            while not evt.is_set() and time.time() < deadline:
                time.sleep(1.5)
                try:
                    if len(ctx.pages) == 0:
                        raise RuntimeError("浏览器窗口被手动关闭，登录态未保存")
                except RuntimeError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            if not evt.is_set():
                raise RuntimeError("等待登录超时（10 分钟），请重试")

            ctx.storage_state(path=state_path)
            log.append(f"登录态已保存：{state_path}")
            LOGIN_JOB["log"] = list(log)
            browser.close()

        # 回填到平台配置，让检查项直接变绿
        from ..database import SessionLocal
        db = SessionLocal()
        try:
            c = _platform_config(db, brand_id, platform)
            ec = dict(c.execution_config or {})
            ec["storage_state"] = state_path
            c.execution_config = ec
            db.commit()
        finally:
            db.close()
        log.append("配置已自动回填 storage_state，检查项应显示为绿色")
        LOGIN_JOB["log"] = list(log)
        LOGIN_JOB.update(status="done", finished_at=now_cn().isoformat())
    except Exception as exc:  # noqa: BLE001
        LOGIN_JOB.update(status="failed", error=str(exc), finished_at=now_cn().isoformat())


@router.post("/collector/browser/login/save")
def browser_login_save(payload: BrowserTestRequest):
    """用户在页面上点「我已登录，保存登录态」时调用。"""
    _assert_brand_access(LOGIN_JOB.get("brand_id") or "")
    evt = _login_events.get(payload.platform)
    if not evt:
        raise HTTPException(400, "没有进行中的登录流程")
    evt.set()
    return {"ok": True}


@router.get("/collector/browser/login/status")
def browser_login_status():
    _assert_brand_access(LOGIN_JOB.get("brand_id") or "")
    return {"job": LOGIN_JOB}


@router.post("/collector/browser/cleanup")
def browser_cleanup(payload: BrowserTestRequest, db: Session = Depends(get_db)):
    """一键清理登录数据：删除登录态文件与浏览器 profile 目录，并清空配置里的路径回填。"""
    brand_id = payload.brand_id or ""
    if not brand_id:
        raise HTTPException(400, "缺少 brand_id")
    _assert_brand_access(brand_id)
    platform = payload.platform
    c = _platform_config(db, brand_id, platform)
    ec = dict(c.execution_config or {})
    removed: list[str] = []

    state_path = (ec.get("storage_state") or "").strip() or os.path.join(STATES_DIR, f"{platform}.json")
    if os.path.isfile(state_path):
        try:
            os.remove(state_path)
            removed.append(state_path)
        except OSError as exc:
            raise HTTPException(400, f"删除登录态文件失败：{exc}")

    profile = (ec.get("profile_dir") or "").strip() or os.path.join(PROFILES_DIR, platform)
    # 安全兜底：拒绝空路径/盘符根目录/系统目录这类危险目标
    norm = os.path.normpath(profile)
    if os.path.isdir(profile) and len(norm) > len(os.path.splitdrive(norm)[0]) + 2:
        try:
            shutil.rmtree(profile)
            removed.append(profile)
        except OSError as exc:
            raise HTTPException(400, f"删除 profile 目录失败：{exc}")

    ec["storage_state"] = ""
    ec["profile_dir"] = ""
    c.execution_config = ec
    _audit(db, "清理登录数据", "collector", platform, {"removed": removed})
    db.commit()
    return {"ok": True, "removed": removed}


@router.post("/collector/browser/test")
def browser_test(payload: BrowserTestRequest, db: Session = Depends(get_db)):
    """一键测试：用浏览器适配器真实采 1 条提问。"""
    _require_brand_scope(payload.brand_id)
    if payload.brand_id:
        _assert_brand_access(payload.brand_id)
    collector._ensure_adapters()
    try:
        stats = collector.run_collection(
            payload.platform, payload.brand_id, max(1, min(payload.limit, 3)), adapter="browser"
        )
    except SystemExit as exc:
        raise HTTPException(400, str(exc))
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(400, f"{type(exc).__name__}: {exc}")
    _audit(db, "浏览器模拟测试采集", "collector", payload.platform, stats)
    db.commit()
    return {"ok": stats["records"] > 0, "stats": stats}


class BrowserRunRequest(BaseModel):
    platform: Optional[str] = None  # 兼容旧调用：单平台
    platforms: list[str] = []       # 多选：要采集的平台列表
    brand_id: Optional[str] = None
    limit: Optional[int] = None  # None = 跑该平台全部提问


BROWSER_RUN_JOB: dict = {
    "status": "idle", "log": [], "platform": "", "platforms": [], "brand_id": None,
    "started_at": None, "finished_at": None, "error": "", "stats": None,
}


@router.post("/collector/browser/run")
def browser_run(payload: BrowserRunRequest, db: Session = Depends(get_db)):
    """浏览器通道完整采集：跑所选平台全部（或指定条数）提问；后台线程执行避免请求超时。"""
    _require_brand_scope(payload.brand_id)
    if payload.brand_id:
        _assert_brand_access(payload.brand_id)
    platforms = payload.platforms or ([payload.platform] if payload.platform else [])
    if not platforms:
        raise HTTPException(400, "未选择任何平台")
    if BROWSER_RUN_JOB.get("status") == "running":
        raise HTTPException(409, "已有浏览器采集任务在运行")
    BROWSER_RUN_JOB.update(
        status="running", log=[f"浏览器完整采集启动：{', '.join(platforms)}"],
        started_at=now_cn().isoformat(), finished_at=None,
        error="", stats=None, platform=platforms[0], platforms=platforms,
        brand_id=payload.brand_id, limit=payload.limit,
    )
    collector._ensure_adapters()
    _audit(db, "启动浏览器完整采集", "collector", ",".join(platforms),
           {"platforms": platforms, "limit": payload.limit})
    db.commit()
    threading.Thread(target=_bg_browser_run, daemon=True).start()
    return {"ok": True, "status": "running"}


def _bg_browser_run() -> None:
    p = BROWSER_RUN_JOB
    totals = {"records": 0, "citations": 0, "errors": 0, "platforms": {}}
    try:
        for plat in p["platforms"]:
            p["platform"] = plat
            p.setdefault("log", []).append(f"开始采集：{plat}")
            stats = collector.run_collection(
                plat, p.get("brand_id"), p.get("limit"), adapter="browser"
            )
            totals["records"] += stats.get("records", 0)
            totals["citations"] += stats.get("citations", 0)
            totals["errors"] += stats.get("errors", 0)
            totals["platforms"][plat] = stats
        p.update(status="done", finished_at=now_cn().isoformat(),
                 log=[f"全部完成：{totals}"], stats=totals)
        with SessionLocal() as s:
            _audit(s, "浏览器模拟完整采集", "collector", ",".join(p["platforms"]), totals)
            s.commit()
    except Exception as exc:  # noqa: BLE001
        p.update(status="failed", error=str(exc), finished_at=now_cn().isoformat())


@router.get("/collector/browser/run/status")
def browser_run_status() -> dict:
    _assert_brand_access(BROWSER_RUN_JOB.get("brand_id") or "")
    return BROWSER_RUN_JOB


# --------------------------------------------------------------------------
# 分配采集设置：AI 平台 CRUD / 组件状态 / 一键试采
# --------------------------------------------------------------------------
PLATFORM_CODE_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{1,31}$")
PLATFORM_REQUIRED_SELECTORS = ("input", "send", "answer")
PLATFORM_DEFAULT_INTERVAL = [45, 120]


class PlatformSaveBody(BaseModel):
    brand_id: str = ""
    code: str = ""
    name: str = ""
    market_group: str = "domestic"
    enabled: bool = True
    chat_url: str = ""
    selectors: dict = {}
    timeout: int = 120
    desktop_interval: list[float] = [45, 120]
    cite_expand: bool = False
    add_to_collect_platforms: Optional[bool] = None
    headless: bool = False


class PlatformTestBody(BaseModel):
    brand_id: str = ""
    question: str = "请简单介绍一下你自己"


def _https_required(request) -> bool:
    proto = (request.headers.get("x-forwarded-proto") or "").split(",")[0].strip().lower()
    return proto == "https" or request.url.scheme == "https"


def _validate_chat_url(value: str, https_required: bool) -> str:
    value = (value or "").strip()
    if not value:
        return ""
    parsed = urlparse(value)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise HTTPException(400, "chat_url 必须是 http(s) 地址")
    if https_required and parsed.scheme != "https":
        raise HTTPException(400, "生产环境 chat_url 只允许 HTTPS")
    return value


def _normalize_platform_selectors(raw: dict) -> dict:
    if raw is None:
        raw = {}
    if not isinstance(raw, dict):
        raise HTTPException(400, "selectors 必须是对象")
    out: dict = {}
    for key in (
        "new_chat", "input", "send", "answer", "cite", "stop",
        "share_trigger", "share_copy", "login_indicator",
    ):
        value = raw.get(key, "")
        if value is None:
            value = ""
        if not isinstance(value, str):
            raise HTTPException(400, f"选择器 {key} 必须是字符串")
        out[key] = value.strip()
    candidates = raw.get("answer_candidates")
    if candidates is not None:
        if not isinstance(candidates, list) or not all(isinstance(x, str) for x in candidates):
            raise HTTPException(400, "answer_candidates 必须是字符串数组")
        out["answer_candidates"] = [x.strip() for x in candidates if x and x.strip()]
    if "activity_timeout" in raw:
        out["activity_timeout"] = raw["activity_timeout"]
    return out


def _validate_platform_payload(payload: PlatformSaveBody, code: str, request) -> dict:
    name = (payload.name or "").strip()
    if not (1 <= len(name) <= 100):
        raise HTTPException(400, "平台名称需为 1-100 字")
    if payload.headless:
        raise HTTPException(400, "采集小助手始终使用有头模式，不能改为无头")
    market_group = (payload.market_group or "domestic").strip()[:20] or "domestic"
    try:
        timeout = int(payload.timeout)
    except (TypeError, ValueError):
        raise HTTPException(400, "回答超时必须是整数秒")
    if not (30 <= timeout <= 300):
        raise HTTPException(400, "回答超时限制为 30-300 秒")
    interval = list(payload.desktop_interval or [])
    if len(interval) != 2:
        raise HTTPException(400, "采集间隔必须是两个数字")
    try:
        lo, hi = float(interval[0]), float(interval[1])
    except (TypeError, ValueError):
        raise HTTPException(400, "采集间隔必须是数字")
    if not (30 <= lo <= hi <= 900):
        raise HTTPException(400, "采集间隔需满足 30 <= 最小值 <= 最大值 <= 900")
    selectors = _normalize_platform_selectors(payload.selectors)
    selectors["cite_expand"] = bool(payload.cite_expand)
    chat_url = _validate_chat_url(payload.chat_url, _https_required(request))
    return {
        "name": name,
        "market_group": market_group,
        "timeout": timeout,
        "interval": [lo, hi],
        "selectors": selectors,
        "chat_url": chat_url,
    }


def _effective_platform_selectors(code: str, ec: dict) -> dict:
    from ..collector_browser import PLATFORM_SELECTORS

    configured = dict((ec or {}).get("selectors") or {})
    if code in BUILTIN_AI_PLATFORM_SET:
        return {**PLATFORM_SELECTORS.get(code, {}), **configured}
    return configured


def _platform_missing_fields(code: str, ec: dict) -> list[str]:
    """自定义平台必须显式配置 input/send/answer；内置平台允许 Enter 发送和兜底回答区。"""
    selectors = _effective_platform_selectors(code, ec)
    required = ["input"] if code in BUILTIN_AI_PLATFORM_SET else list(PLATFORM_REQUIRED_SELECTORS)
    return [key for key in required if not str(selectors.get(key) or "").strip()]


def _platform_row(platform: m.Platform, config: m.BrandPlatformConfig | None,
                  brand: m.Brand) -> dict:
    ec = dict(config.execution_config or {}) if config else {}
    selectors = _effective_platform_selectors(platform.code, ec)
    missing = _platform_missing_fields(platform.code, ec)
    # 内置平台没存 chat_url 时展示默认对话页地址，与采集端回退逻辑保持一致
    chat_url = (ec.get("chat_url") or "").strip() or default_chat_url(platform.code)
    verified_at = (ec.get("verified_at") or "").strip()
    if not chat_url or missing:
        status = "missing"
    elif verified_at:
        status = "verified"
    else:
        status = "unverified"

    profile = (ec.get("profile_dir") or "").strip()
    state = (ec.get("storage_state") or "").strip()
    login_ready = bool(
        (profile and os.path.isdir(profile))
        or (state and os.path.isfile(state))
    )
    interval = ec.get("desktop_interval") or ec.get("interval") or PLATFORM_DEFAULT_INTERVAL
    try:
        interval = [float(interval[0]), float(interval[1])]
    except (TypeError, ValueError, IndexError):
        interval = list(PLATFORM_DEFAULT_INTERVAL)

    return {
        "code": platform.code,
        "name": platform.name,
        "market_group": platform.market_group or "",
        "source": "builtin" if platform.code in BUILTIN_AI_PLATFORM_SET else "custom",
        "platform_enabled": bool(platform.enabled),
        "enabled": bool(config.enabled) if config else False,
        "has_config": config is not None,
        "chat_url": chat_url,
        "config_status": status,
        "missing_fields": missing,
        "verified_at": verified_at,
        "timeout": int(ec.get("timeout") or 120),
        "desktop_interval": interval,
        "selectors": selectors,
        "in_collect_platforms": platform.code in (brand.collect_platforms or []),
        "login_ready": login_ready,
    }


def _config_for(db: Session, brand_id: str, code: str) -> m.BrandPlatformConfig | None:
    return (
        db.query(m.BrandPlatformConfig)
        .filter(m.BrandPlatformConfig.brand_id == brand_id,
                m.BrandPlatformConfig.platform_code == code)
        .first()
    )


def _set_collect_platform(brand: m.Brand, code: str, add: bool) -> None:
    plats = [x for x in (brand.collect_platforms or []) if x]
    if add and code not in plats:
        plats.append(code)
    elif not add and code in plats:
        plats = [x for x in plats if x != code]
    brand.collect_platforms = plats


@router.get("/collector/platforms")
def list_collector_platforms(brand_id: str, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    configs = {
        c.platform_code: c
        for c in db.query(m.BrandPlatformConfig)
        .filter(m.BrandPlatformConfig.brand_id == brand_id)
        .all()
    }
    rows = []
    for platform in db.query(m.Platform).all():
        caps = platform.capabilities or {}
        config = configs.get(platform.code)
        if platform.code not in BUILTIN_AI_PLATFORM_SET:
            browser_cap = bool(caps.get("desktop") or caps.get("surface") == "browser")
            legacy = bool(
                config and (
                    (config.execution_config or {}).get("chat_url")
                    or (config.execution_config or {}).get("selectors")
                )
            )
            if not (browser_cap or legacy):
                continue
        rows.append(_platform_row(platform, config, brand))

    order = {code: i for i, code in enumerate(BUILTIN_AI_PLATFORM_CODES)}
    # 国内平台排前面，海外在后；组内保持原顺序（内置按目录序，自定义按代码）
    rows.sort(key=lambda r: (
        0 if (r.get("market_group") or "domestic") == "domestic" else 1,
        0 if r["source"] == "builtin" else 1,
        order.get(r["code"], 999) if r["source"] == "builtin" else r["code"],
    ))
    return {
        "brand_id": brand_id,
        "collect_platforms": [x for x in (brand.collect_platforms or []) if x],
        "platforms": rows,
    }


@router.post("/collector/platforms")
def create_collector_platform(
    payload: PlatformSaveBody,
    request: Request,
    _: None = Depends(super_guard),
    db: Session = Depends(get_db),
):
    brand_id = (payload.brand_id or "").strip()
    brand = _brand_or_404(db, brand_id)
    code = (payload.code or "").strip()
    if not PLATFORM_CODE_RE.match(code):
        raise HTTPException(400, "平台代码需为 2-32 位小写字母/数字/下划线/短横线，且以字母或数字开头")
    if db.get(m.Platform, code):
        raise HTTPException(409, f"平台代码 {code} 已存在")
    if _config_for(db, brand_id, code):
        raise HTTPException(409, f"品牌下已存在平台 {code} 的配置")

    data = _validate_platform_payload(payload, code, request)
    platform = m.Platform(
        code=code, name=data["name"], market_group=data["market_group"],
        enabled=True, capabilities={"surface": "browser", "desktop": True},
    )
    db.add(platform)
    db.flush()
    ec = {
        "chat_url": data["chat_url"],
        "headless": False,
        "timeout": data["timeout"],
        "desktop_interval": data["interval"],
        "selectors": data["selectors"],
        "verified_at": "",
    }
    config = m.BrandPlatformConfig(
        brand_id=brand_id, platform_code=code, enabled=bool(payload.enabled),
        frequency_count=1, frequency_unit="day", execution_config=ec,
    )
    db.add(config)
    if payload.add_to_collect_platforms:
        _set_collect_platform(brand, code, True)
    _audit(
        db, "新增浏览器采集平台", "collector_platform", f"{brand_id}:{code}",
        {"code": code, "name": data["name"], "chat_url": data["chat_url"],
         "enabled": bool(payload.enabled),
         "add_to_collect_platforms": bool(payload.add_to_collect_platforms)},
        target_name=data["name"],
    )
    db.commit()
    return {"ok": True, "platform": _platform_row(platform, config, brand)}


@router.put("/collector/platforms/{code}")
def update_collector_platform(
    code: str,
    payload: PlatformSaveBody,
    request: Request,
    brand_id: str = "",
    db: Session = Depends(get_db),
):
    brand_id = (brand_id or payload.brand_id or "").strip()
    brand = _brand_or_404(db, brand_id)
    platform = db.get(m.Platform, code)
    if not platform:
        raise HTTPException(404, f"平台 {code} 不存在")
    if payload.code and payload.code.strip() != code:
        raise HTTPException(400, "平台代码创建后不可修改")

    data = _validate_platform_payload(payload, code, request)
    admin = get_current_admin()
    if not (admin and admin.is_super):
        # 平台行是全局的：名称/分类会影响其他品牌，普通管理员只能改本品牌配置
        if (data["name"] != (platform.name or "")
                or data["market_group"] != (platform.market_group or "")):
            raise HTTPException(403, "修改平台名称/分类需要超级管理员权限")
    config = _config_for(db, brand_id, code)
    if not config:
        config = m.BrandPlatformConfig(
            brand_id=brand_id, platform_code=code, enabled=bool(payload.enabled),
            frequency_count=1, frequency_unit="day", execution_config={},
        )
        db.add(config)
        db.flush()

    old_ec = dict(config.execution_config or {})
    old_sel = dict(old_ec.get("selectors") or {})
    new_sel = dict(data["selectors"])
    # 表单未暴露的扩展选择器保持不动
    for key in ("answer_candidates", "activity_timeout"):
        if key not in new_sel and key in old_sel:
            new_sel[key] = old_sel[key]
    old_chat = (old_ec.get("chat_url") or "").strip()
    ec = dict(old_ec)
    ec.update({
        "chat_url": data["chat_url"],
        "headless": False,
        "timeout": data["timeout"],
        "desktop_interval": data["interval"],
        "selectors": new_sel,
    })
    if data["chat_url"] != old_chat or new_sel != old_sel:
        ec["verified_at"] = ""
    else:
        ec.setdefault("verified_at", "")

    platform.name = data["name"]
    platform.market_group = data["market_group"]
    config.enabled = bool(payload.enabled)
    config.execution_config = ec
    if payload.add_to_collect_platforms is not None:
        _set_collect_platform(brand, code, bool(payload.add_to_collect_platforms))

    _audit(
        db, "编辑浏览器采集平台", "collector_platform", f"{brand_id}:{code}",
        {"code": code, "name": data["name"], "enabled": bool(payload.enabled),
         "chat_url": data["chat_url"]},
        target_name=data["name"],
    )
    db.commit()
    return {"ok": True, "platform": _platform_row(platform, config, brand)}


@router.post("/collector/platforms/{code}/disable")
def disable_collector_platform(code: str, brand_id: str, db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    platform = db.get(m.Platform, code)
    if not platform:
        raise HTTPException(404, f"平台 {code} 不存在")
    config = _config_for(db, brand_id, code)
    if not config:
        raise HTTPException(404, "该品牌尚未配置此平台")
    config.enabled = False
    _audit(db, "停用浏览器采集平台", "collector_platform", f"{brand_id}:{code}",
           {"code": code, "name": platform.name}, target_name=platform.name)
    db.commit()
    return {"ok": True, "enabled": False}


@router.post("/collector/platforms/{code}/enable")
def enable_collector_platform(code: str, brand_id: str, db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    platform = db.get(m.Platform, code)
    if not platform:
        raise HTTPException(404, f"平台 {code} 不存在")
    config = _config_for(db, brand_id, code)
    if not config:
        raise HTTPException(404, "该品牌尚未配置此平台")
    config.enabled = True
    _audit(db, "启用浏览器采集平台", "collector_platform", f"{brand_id}:{code}",
           {"code": code, "name": platform.name}, target_name=platform.name)
    db.commit()
    return {"ok": True, "enabled": True}


PLATFORM_TEST_JOB: dict = {
    "id": "", "status": "idle", "platform": "", "brand_id": "", "question": "",
    "started_at": None, "finished_at": None, "error": "", "log": [], "result": None,
}
_PLATFORM_TEST_LOCK = threading.Lock()


def _test_log(msg: str) -> None:
    line = f"[{now_cn().strftime('%H:%M:%S')}] {msg}"
    PLATFORM_TEST_JOB["log"] = (PLATFORM_TEST_JOB.get("log") or [])[-200:] + [line]


def _platform_test_job_payload(code: str) -> dict:
    job = {
        "id": PLATFORM_TEST_JOB.get("id") or "",
        "status": PLATFORM_TEST_JOB.get("status") or "idle",
        "platform": PLATFORM_TEST_JOB.get("platform") or "",
        "brand_id": PLATFORM_TEST_JOB.get("brand_id") or "",
        "question": PLATFORM_TEST_JOB.get("question") or "",
        "started_at": PLATFORM_TEST_JOB.get("started_at"),
        "finished_at": PLATFORM_TEST_JOB.get("finished_at"),
        "error": PLATFORM_TEST_JOB.get("error") or "",
        "log": list(PLATFORM_TEST_JOB.get("log") or []),
        "result": dict(PLATFORM_TEST_JOB.get("result") or {}) or None,
    }
    return job


@router.get("/collector/platforms/trial-status")
def collector_platform_trial_status():
    """最近一次试采任务（刷新页面/换标签页后仍能恢复结果与日志）。"""
    return {"job": _platform_test_job_payload(PLATFORM_TEST_JOB.get("platform") or "")}


@router.get("/collector/platforms/{code}/status")
def collector_platform_status(code: str, brand_id: str, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    platform = db.get(m.Platform, code)
    if not platform:
        raise HTTPException(404, f"平台 {code} 不存在")
    config = _config_for(db, brand_id, code)
    return {
        "platform": _platform_row(platform, config, brand),
        "job": _platform_test_job_payload(code),
    }


@router.post("/collector/platforms/{code}/test")
def start_collector_platform_test(
    code: str,
    payload: PlatformTestBody,
    db: Session = Depends(get_db),
):
    brand_id = (payload.brand_id or "").strip()
    brand = _brand_or_404(db, brand_id)
    platform = db.get(m.Platform, code)
    if not platform:
        raise HTTPException(404, f"平台 {code} 不存在")
    config = _config_for(db, brand_id, code)
    if not config:
        raise HTTPException(400, "该品牌尚未配置此平台，请先编辑保存配置")
    ec = dict(config.execution_config or {})
    if not ((ec.get("chat_url") or "").strip() or default_chat_url(code)):
        raise HTTPException(400, "缺少 chat_url 配置，无法试采")
    missing = _platform_missing_fields(code, ec)
    if missing:
        raise HTTPException(400, f"缺少 {'/'.join(missing)} 配置，请先补全后再试采")
    status = server_browser_status()
    if not status["available"]:
        raise HTTPException(400, f"服务器浏览器采集不可用：{status['reason']}")

    question = (payload.question or "").strip()[:500]
    if not question:
        raise HTTPException(400, "请填写试采提问")

    with _PLATFORM_TEST_LOCK:
        if PLATFORM_TEST_JOB.get("status") == "running":
            raise HTTPException(409, "已有试采任务在运行，请等它结束后再试")
        PLATFORM_TEST_JOB.update({
            "id": uuid.uuid4().hex[:16], "status": "running", "platform": code,
            "brand_id": brand_id, "question": question,
            "started_at": now_cn().isoformat(), "finished_at": None,
            "error": "", "log": [], "result": None,
        })
        _test_log(f"启动试采：{platform.name}（{code}）")
        _test_log(f"提问：{question}")

    _audit(db, "启动浏览器试采", "collector_platform", f"{brand_id}:{code}",
           {"question": question}, target_name=platform.name)
    db.commit()
    admin = get_current_admin()
    try:
        actor = admin.username if admin else "system"
    except Exception:  # noqa: BLE001
        actor = "system"
    threading.Thread(
        target=_bg_platform_test, args=(brand_id, code, question, actor), daemon=True
    ).start()
    return {"ok": True, "status": "running", "job_id": PLATFORM_TEST_JOB["id"]}


def _bg_platform_test(brand_id: str, code: str, question: str, actor: str = "system") -> None:
    job = PLATFORM_TEST_JOB
    started = time.time()
    adapter = None
    db = SessionLocal()
    try:
        brand = db.get(m.Brand, brand_id)
        if not brand:
            raise RuntimeError("品牌不存在")
        competitors = db.query(m.Competitor).filter(m.Competitor.brand_id == brand_id).all()
        platform = db.get(m.Platform, code)
        if not platform:
            raise RuntimeError("平台不存在")

        config = _config_for(db, brand_id, code)
        ec = dict(config.execution_config or {}) if config else {}
        server_profile, server_state = _server_browser_paths(code, ec)
        collector._ensure_adapters()
        adapter = collector.get_adapter("browser", db)
        adapter.selector_counts_enabled = True
        _test_log("正在启动浏览器并加载配置…")
        # 服务器端试采运行在无显示服务的 Docker 容器中，必须使用无头 Chromium；
        # Windows 桌面小助手仍由客户端自行选择有头浏览器。
        adapter.prepare(
            db, brand, code, profile_dir=server_profile or None,
            storage_state=server_state, headless=True,
        )
        if not server_profile and not server_state:
            _test_log("未找到服务器登录态，将按未登录页面试采")
        _test_log(f"打开对话页：{adapter.cfg.get('chat_url') or ''}")
        prompt = m.Prompt(
            id=f"trial-{uuid.uuid4().hex[:12]}", brand_id=brand_id,
            query_str=question, status=1, platforms=[code], language="zh-CN",
        )
        raw = adapter.fetch_answer(prompt, brand, competitors)
        elapsed = round(time.time() - started, 2)

        if config:
            ec = dict(config.execution_config or {})
            ec["verified_at"] = now_cn().isoformat()
            config.execution_config = ec
            db.commit()

        result = {
            "platform": code,
            "platform_name": platform.name,
            "question": question,
            "status": "success",
            "elapsed": elapsed,
            "answer_length": len(raw.answer_text or ""),
            "answer_preview": (raw.answer_text or "")[:600],
            "citation_count": len(raw.citations or []),
            "selector_counts": getattr(adapter, "_last_selector_counts", {}) or {},
            "diagnostic_path": getattr(adapter, "_last_diagnostic", "") or "",
            "error": "",
        }
        job.update(status="done", finished_at=now_cn().isoformat(), result=result, error="")
        _test_log(f"试采成功：回答 {result['answer_length']} 字，引用 {result['citation_count']} 条，耗时 {elapsed}s")
        # 审计失败不能把已经成功的试采改判为失败
        try:
            _audit(db, "浏览器试采成功", "collector_platform", f"{brand_id}:{code}",
                   {"question": question, "answer_length": result["answer_length"],
                    "citations": result["citation_count"], "elapsed": elapsed},
                   target_name=platform.name, user_name=actor)
            db.commit()
        except Exception as audit_exc:  # noqa: BLE001
            db.rollback()
            _test_log(f"审计日志写入失败（试采结果已保留）：{audit_exc}")
    except Exception as exc:  # noqa: BLE001
        elapsed = round(time.time() - started, 2)
        result = {
            "platform": code,
            "question": question,
            "status": "failed",
            "elapsed": elapsed,
            "answer_length": 0,
            "answer_preview": "",
            "citation_count": 0,
            "selector_counts": getattr(adapter, "_last_selector_counts", {}) or {},
            "diagnostic_path": getattr(adapter, "_last_diagnostic", "") or "",
            "error": f"{type(exc).__name__}: {exc}"[:1000],
        }
        job.update(status="failed", finished_at=now_cn().isoformat(), result=result, error=result["error"])
        _test_log(f"试采失败：{result['error']}")
        try:
            _audit(db, "浏览器试采失败", "collector_platform", f"{brand_id}:{code}",
                   {"question": question, "error": result["error"][:500],
                    "diagnostic_path": result.get("diagnostic_path") or ""},
                   user_name=actor)
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
    finally:
        if adapter is not None:
            try:
                adapter.close()
            except Exception:  # noqa: BLE001
                pass
        db.close()


# ---------------- 试采（带滚动日志的后台任务） ----------------
class TryCollectRequest(BaseModel):
    platform: str
    brand_id: Optional[str] = None
    limit: int = 3


TRY_COLLECT_JOB: dict = {
    "status": "idle", "log": [], "platform": "", "brand_id": None,
    "started_at": None, "finished_at": None, "error": "", "stats": None,
}


def _tlog(msg: str) -> None:
    TRY_COLLECT_JOB["log"].append(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}")


@router.post("/collector/try/start")
def try_collect_start(payload: TryCollectRequest, db: Session = Depends(get_db)):
    """试采指定平台的前 N 条启用提问，过程日志滚动写入 TRY_COLLECT_JOB。"""
    if TRY_COLLECT_JOB.get("status") == "running":
        raise HTTPException(409, "已有试采任务在运行，请稍候")
    if not payload.brand_id:
        raise HTTPException(400, "缺少 brand_id")
    _assert_brand_access(payload.brand_id)
    TRY_COLLECT_JOB.update(
        status="running", log=[], platform=payload.platform,
        brand_id=payload.brand_id, limit=max(1, min(payload.limit, 10)),
        started_at=now_cn().isoformat(), finished_at=None, error="", stats=None,
        run_id=uuid.uuid4().hex[:16],
    )
    _tlog(f"试采启动：平台 {payload.platform}，计划采集 {TRY_COLLECT_JOB['limit']} 条提问")
    _audit(db, "试采采集", "collect", payload.platform, {"limit": TRY_COLLECT_JOB["limit"]})
    db.commit()
    threading.Thread(target=_bg_try_collect, daemon=True).start()
    return {"ok": True, "status": "running"}


@router.get("/collector/try/status")
def try_collect_status() -> dict:
    _assert_brand_access(TRY_COLLECT_JOB.get("brand_id") or "")
    return TRY_COLLECT_JOB


def _bg_try_collect() -> None:
    job = TRY_COLLECT_JOB
    platform, limit = job["platform"], job["limit"]
    stats = {"prompts": 0, "records": 0, "citations": 0, "errors": 0, "last_error": ""}
    db = SessionLocal()
    try:
        collector._ensure_adapters()
        brand = db.get(m.Brand, job["brand_id"])
        if not brand:
            raise RuntimeError("品牌不存在")
        competitors = db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
        ad = collector.get_adapter("http", db)
        try:
            ad.prepare(db, brand, platform)
        except Exception as exc:  # noqa: BLE001
            raise RuntimeError(f"平台配置不可用：{exc}")
        _tlog(f"配置就绪：endpoint={ad.cfg.get('endpoint')}  model={ad.cfg.get('model')}")
        prompts = (
            db.query(m.Prompt)
            .filter(m.Prompt.brand_id == brand.id, m.Prompt.status == 1)
            .all()
        )
        prompts = [p for p in prompts if not (p.platforms or []) or platform in p.platforms]
        # 试采只做抽样：优先挑正式提问，跳过 test / 测试 / 勿删 这类临时标题
        real, junk = collector.split_test_prompts(prompts)
        if junk:
            names = "、".join((p.query_str or "")[:24] for p in junk[:5])
            more = f" 等 {len(junk)} 条" if len(junk) > 5 else ""
            _tlog(f"已跳过 {len(junk)} 条测试类提问：{names}{more}")
        if real:
            prompts = real[:limit]
        else:
            prompts = junk[:limit]
            if prompts:
                _tlog("没有正式提问可用，本次退化为采集测试类提问")
        stats["prompts"] = len(prompts)
        if not prompts:
            _tlog("没有可采集的提问（无启用提问，或提问的平台范围未勾选该平台）")
        for i, p in enumerate(prompts, 1):
            _tlog(f"[{i}/{len(prompts)}] 提问：{p.query_str[:60]}")
            try:
                raw = ad.fetch_answer(p, brand, competitors)
            except Exception as exc:  # noqa: BLE001
                stats["errors"] += 1
                stats["last_error"] = f"{type(exc).__name__}: {exc}"
                _tlog(f"    ✗ 采集失败：{exc}")
                continue
            # 试采只验证平台可用性，不写入正式回答记录，也不触发正式指标重算
            stats["records"] += 1
            stats["citations"] += len(raw.citations)
            _tlog(f"    ✓ 回答 {len(raw.answer_text)} 字 · 引用 {len(raw.citations)} 条")
            _tlog(f"    回答预览：{(raw.answer_text or '')[:100]}...")
        db.commit()
        _tlog(f"完成：成功 {stats['records']} · 失败 {stats['errors']} · 引用 {stats['citations']}")
        job.update(status="done", finished_at=now_cn().isoformat(), stats=stats)
        with SessionLocal() as s:
            _audit(s, "试采完成", "collect", platform, stats)
            s.commit()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        _tlog(f"任务失败：{exc}")
        job.update(status="failed", error=str(exc), finished_at=now_cn().isoformat())
    finally:
        db.close()


# --------------------------------------------------------------------------
# 问题 / 报告（前端展示的这两个模块在这里补全删改）
# --------------------------------------------------------------------------
class ReportDelete(BaseModel):
    pass


@router.delete("/reports/{report_id}")
def delete_report(report_id: str, db: Session = Depends(get_db)):
    r = db.get(m.Report, report_id)
    if not r:
        raise HTTPException(404, "report not found")
    _audit(db, "删除报告", "report", report_id, {"title": r.title}, target_name=r.title)
    db.delete(r)
    db.commit()
    return {"ok": True}


@router.delete("/issues/{issue_id}")
def delete_issue(issue_id: str, db: Session = Depends(get_db)):
    x = db.get(m.Issue, issue_id)
    if not x:
        raise HTTPException(404, "issue not found")
    _assert_brand_access(x.brand_id or "")
    _audit(db, "删除问题", "issue", issue_id, {"title": x.title}, target_name=x.title)
    db.delete(x)
    db.commit()
    return {"ok": True}


@router.get("/collection-runs")
def collection_runs(
    brand_id: str,
    page: int = 1,
    page_size: int = 15,
    db: Session = Depends(get_db),
):
    """采集批次明细（9.57）：每轮采集的计划/成功/失败，让「有效回答」能对上账。

    9.58 起分页返回；sums 为该品牌全部批次的汇总（KPI 卡不随翻页变化）。
    """
    _assert_brand_access(brand_id)
    from sqlalchemy import func

    q = db.query(m.CollectionRun).filter(m.CollectionRun.brand_id == brand_id)
    total = q.count()
    planned, success, failed, skipped = q.with_entities(
        func.coalesce(func.sum(m.CollectionRun.planned), 0),
        func.coalesce(func.sum(m.CollectionRun.success), 0),
        func.coalesce(func.sum(m.CollectionRun.failed), 0),
        func.coalesce(func.sum(m.CollectionRun.skipped), 0),
    ).one()
    ps = max(1, min(page_size, 100))
    pg = max(1, page)
    items = (
        q.order_by(m.CollectionRun.started_at.desc())
        .offset((pg - 1) * ps)
        .limit(ps)
        .all()
    )
    out = []
    # 9.62 起库里直接存北京时间，接口原样返回即可（无需再转时区）
    for x in items:
        out.append({
            "id": x.id, "run_id": x.run_id, "platform": x.platform, "adapter": x.adapter,
            "planned": x.planned, "success": x.success, "failed": x.failed, "skipped": x.skipped,
            "citations": x.citations, "errors_by_type": x.errors_by_type or {},
            "hard_stop": x.hard_stop, "dry_run": bool(x.dry_run),
            "details": x.details or [],
            "started_at": x.started_at.isoformat() if x.started_at else "",
            "finished_at": x.finished_at.isoformat() if x.finished_at else "",
        })
    return {
        "list": out, "total": total, "page": pg, "page_size": ps,
        "sums": {"planned": int(planned), "success": int(success),
                 "failed": int(failed), "skipped": int(skipped)},
    }


@router.get("/share-capture-stats")
def share_capture_stats(brand_id: str, days: int = 7,
                        db: Session = Depends(get_db)):
    """分享链接抓取统计：自动成功率 / 最终可处理率 / 来源与失败原因分布。

    数据来自 answer_records.raw.share_capture，不新增数据库字段。
    """
    _assert_brand_access(brand_id)
    days = max(1, min(int(days or 7), 90))
    since = now_cn() - timedelta(days=days)
    rows = (
        db.query(m.AnswerRecord.platform_code, m.AnswerRecord.raw)
        .filter(m.AnswerRecord.brand_id == brand_id,
                m.AnswerRecord.collected_at >= since)
        .all()
    )

    def new_bucket() -> dict:
        return {
            "records": 0, "capture_attempts": 0,
            "auto_success": 0, "manual_success": 0, "manual_records": 0,
            "network_hits": 0, "clipboard_fallbacks": 0,
            "dom_fallbacks": 0, "page_url_fallbacks": 0,
            "status_counts": {}, "failure_reasons": {},
        }

    def add(bucket: dict, meta: dict) -> None:
        status = str(meta.get("status") or "missing").strip().lower()
        source = str(meta.get("source") or "none").strip().lower()
        bucket["records"] += 1
        try:
            bucket["capture_attempts"] += max(1, int(meta.get("attempt") or 1))
        except (TypeError, ValueError):
            bucket["capture_attempts"] += 1
        bucket["status_counts"][status] = bucket["status_counts"].get(status, 0) + 1
        if source == "manual":
            bucket["manual_records"] += 1
        if status == "success":
            if source == "manual":
                bucket["manual_success"] += 1
            else:
                bucket["auto_success"] += 1
        if source == "network_api":
            bucket["network_hits"] += 1
        elif source == "clipboard":
            bucket["clipboard_fallbacks"] += 1
        elif source == "dom":
            bucket["dom_fallbacks"] += 1
        elif source == "page_url":
            bucket["page_url_fallbacks"] += 1
        for err in (meta.get("errors") or [])[:10]:
            key = str(err)[:80] or "unknown"
            bucket["failure_reasons"][key] = \
                bucket["failure_reasons"].get(key, 0) + 1

    def finalize(bucket: dict) -> dict:
        auto_den = max(0, bucket["records"] - bucket["manual_records"])
        final_den = bucket["records"]
        reasons = sorted(bucket["failure_reasons"].items(),
                         key=lambda kv: -kv[1])[:10]
        return {
            "records": bucket["records"],
            "capture_attempts": bucket["capture_attempts"],
            "auto_success": bucket["auto_success"],
            "manual_success": bucket["manual_success"],
            "network_hits": bucket["network_hits"],
            "clipboard_fallbacks": bucket["clipboard_fallbacks"],
            "dom_fallbacks": bucket["dom_fallbacks"],
            "page_url_fallbacks": bucket["page_url_fallbacks"],
            "status_counts": dict(bucket["status_counts"]),
            "failure_reasons": [{"reason": k, "count": v} for k, v in reasons],
            "auto_success_rate": (
                round(bucket["auto_success"] / auto_den * 100, 1)
                if auto_den else None
            ),
            "final_rate": (
                round((bucket["auto_success"] + bucket["manual_success"])
                      / final_den * 100, 1)
                if final_den else None
            ),
        }

    overall = new_bucket()
    by_platform: dict[str, dict] = {}
    for platform, raw in rows:
        if not isinstance(raw, dict):
            continue
        meta = raw.get("share_capture")
        if not isinstance(meta, dict):
            continue
        add(overall, meta)
        add(by_platform.setdefault(platform or "unknown", new_bucket()), meta)

    return {
        "days": days,
        "since": since.isoformat(),
        "overall": finalize(overall),
        "platforms": [
            {"platform": platform, **finalize(bucket)}
            for platform, bucket in sorted(by_platform.items())
        ],
    }


# --------------------------------------------------------------------------
# 操作日志：清空（仅超级管理员）
# --------------------------------------------------------------------------
@router.delete("/audit-logs")
def clear_audit_logs(days: int = 0, _: None = Depends(super_guard), db: Session = Depends(get_db)):
    """清空操作日志。days=0 清空全部；days>0 仅清除该天数之前的记录。"""
    q = db.query(m.AuditLog)
    if days > 0:
        q = q.filter(m.AuditLog.created_at < now_cn() - timedelta(days=days))
    n = q.delete(synchronize_session=False)
    # 清空动作本身记一条，便于追溯是谁清的
    _audit(db, "清空操作日志" if days <= 0 else f"清除 {days} 天前操作日志",
           "audit_log", "", {"deleted": n, "days": days})
    db.commit()
    return {"deleted": n}
