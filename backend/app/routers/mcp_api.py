"""MCP / Skill 接入接口。

设计要点
--------
1. **令牌鉴权**：外部（WorkBuddy MCP / Skill）只能用管理员在后台生成的 token 访问，
   不支持用后台登录态调用。token 与管理员一对一绑定，权限直接继承该管理员的栏目权限，
   因此「能操作什么」始终等于「这个管理员本来能看什么」，不会出现越权。
2. **归属落库**：通过 token 新建的风格画像 / 知识库素材 / 内容文章 / 回答记录 / 商品卡，
   都会写入 owner_admin_id / owner_admin_name，落在令牌所属管理员名下。
3. **全量留痕**：每次工具调用都写一条 mcp_operation_logs（工具、模块、动作、参数摘要、
   状态、耗时、影响条数），后台「MCP 接入」页可按管理员 / 模块 / 状态分页查看。
4. **分页统一**：所有 list 接口返回 {list,total,page,page_size,has_more}，page_size 上限 200。

路由分组
--------
- /api/mcp/*            —— 令牌鉴权，给 MCP Server / Skill 用
- /api/admin/mcp/*      —— 后台登录态鉴权，给「MCP 接入」管理页用
"""

from __future__ import annotations

import contextvars
import hashlib
import json
import logging
import re
import secrets
import shutil
import time
import uuid
from contextlib import contextmanager
from datetime import timedelta
from typing import Any, Optional
from urllib.parse import urlparse

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import func, or_, select
from sqlalchemy.orm import Session

from .. import collector
from .. import models as m
from .. import product_card_service
from ..collect_batch import should_replace_citations
from ..database import get_db
from .. import vs_standard as vs
from ..timeutil import now_cn
from ..article_utils import normalize_image_urls
from ..platforms import LINK_PLATFORMS, platform_label
from .auth_admin import (
    admin_brand_ids, admin_can_access_brand, get_current_admin, guard,
)
from ..share_shot import capture as share_shot_capture, SHOT_DIR, SHOT_URL_PREFIX, lock_for
from fastapi.responses import FileResponse

log = logging.getLogger(__name__)

# 允许通过 MCP 操作的模块（与后台栏目 key 一致）。
# 核验标准 / 参考格式的权限已并入 styleProfiles；brand 仅保留为操作日志的模块标签。
MCP_MODULES = (
    "prompts", "styleProfiles", "knowledge", "articles", "records", "products",
    "metricDefs",
)
MODULE_LABELS = {
    "prompts": "用户提问",
    "styleProfiles": "风格画像",
    "knowledge": "知识库",
    "articles": "内容管理",
    "records": "回答记录",
    "products": "商品卡 / 商品GEO",
    "brand": "核验标准",
    "metricDefs": "AI判定指标（只读）",
    "meta": "身份/元数据",
}

_ARTICLE_STATES = {"draft", "pending_review", "generating", "publishing", "reviewing", "tracked", "published", "deprecated"}
_ARTICLE_STATUS = {1: "草稿", 2: "发布中", 3: "已发布", 4: "已下线"}
_PARSE_STATUS = {0: "未解析", 1: "解析中", 2: "已解析", 3: "解析失败"}


# --------------------------------------------------------------------------
# 通用工具
# --------------------------------------------------------------------------
def _hash_token(raw: str) -> str:
    return hashlib.sha256(f"answerbit-mcp:{raw}".encode("utf-8")).hexdigest()


def _new_id() -> str:
    """与后台一致的 19 位数字 ID 风格。"""
    return str(int(now_cn().timestamp() * 1_000_000)) + f"{uuid.uuid4().int % 1000:03d}"


def _row(obj) -> dict:
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


def _record_row(obj) -> dict:
    """回答记录输出：提及、排名和 AI 判定均返回；其余旧打标字段隐藏。"""
    d = _row(obj)
    for key in ("sentiment", "sentiment_judged", "sentiment_score", "score", "sample_count"):
        d.pop(key, None)
    return d


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("X-Forwarded-For", "")
    if fwd:
        return fwd.split(",")[0].strip()[:100]
    return (request.client.host if request.client else "")[:100] or "unknown"


def _safe_params(data: dict) -> dict:
    """操作日志参数脱敏：字符串截断、超长正文只留长度，避免日志表被正文撑爆。"""
    out: dict = {}
    for k, v in (data or {}).items():
        if k in ("content", "answer_text", "prompt_template", "sample_excerpt", "body"):
            out[k] = f"<{len(str(v or ''))} chars>"
        elif isinstance(v, (str, int, float, bool)) or v is None:
            out[k] = (str(v)[:200] if isinstance(v, str) else v)
        elif isinstance(v, (list, dict)):
            s = json.dumps(v, ensure_ascii=False)
            out[k] = s[:200] + ("…" if len(s) > 200 else "")
        else:
            out[k] = str(v)[:200]
    return out


def _page_args(page: int, page_size: int) -> tuple[int, int]:
    page = max(1, int(page or 1))
    page_size = max(1, min(int(page_size or 20), 200))
    return page, page_size


def _paginate(query, page: int, page_size: int):
    page, page_size = _page_args(page, page_size)
    total = query.count()
    items = query.offset((page - 1) * page_size).limit(page_size).all()
    return items, total, page, page_size


def _paged(rows: list, total: int, page: int, page_size: int) -> dict:
    return {
        "list": rows,
        "total": total,
        "page": page,
        "page_size": page_size,
        "has_more": page * page_size < total,
    }


_CURRENT_MCP_ADMIN: contextvars.ContextVar = contextvars.ContextVar(
    "current_mcp_admin", default=None)


def _brand_check(db: Session, brand_id: str) -> m.Brand:
    brand = db.get(m.Brand, brand_id) if brand_id else None
    if not brand or brand.deleted_at is not None:
        raise HTTPException(404, f"品牌不存在或已删除：{brand_id}")
    admin = _CURRENT_MCP_ADMIN.get()
    if admin and not admin_can_access_brand(admin, brand_id):
        raise HTTPException(403, "当前令牌所属管理员无权访问该品牌")
    return brand


# --------------------------------------------------------------------------
# 令牌鉴权
# --------------------------------------------------------------------------
class McpContext:
    def __init__(self, db: Session, token: m.McpToken, admin: m.AdminUser, request: Request):
        self.db = db
        self.token = token
        self.admin = admin
        self.request = request
        self.ip = _client_ip(request)

    @property
    def is_super(self) -> bool:
        return bool(self.admin.is_super)

    def ensure(self, module: str) -> None:
        if module not in MCP_MODULES:
            raise HTTPException(403, f"模块不可通过 MCP 访问：{module}")
        if self.is_super:
            return
        if module not in (self.admin.perms or []):
            raise HTTPException(403, f"当前令牌所属管理员无「{MODULE_LABELS.get(module, module)}」权限")

    def can_write(self, obj) -> bool:
        if self.is_super:
            return True
        owner = getattr(obj, "owner_admin_id", 0) or 0
        return owner in (0, self.admin.id)

    def ensure_write(self, obj) -> None:
        if not self.can_write(obj):
            raise HTTPException(403, "该数据归属其他管理员，当前令牌无权修改或删除")

    def ensure_brand(self, brand_id: str) -> None:
        _brand_check(self.db, brand_id)

    def scope_brand_query(self, query, column):
        """按令牌所属管理员的品牌范围过滤查询；超管/未限制返回原查询。"""
        ids = admin_brand_ids(self.admin)
        if ids is None:
            return query
        if not ids:
            return query.filter(False)
        return query.filter(column.in_(ids))


def _extract_token(request: Request) -> str:
    auth = request.headers.get("Authorization", "")
    if auth.lower().startswith("bearer "):
        return auth[7:].strip()
    return (request.headers.get("X-MCP-Token") or "").strip()


async def mcp_auth(request: Request, db: Session = Depends(get_db)) -> McpContext:
    raw = _extract_token(request)
    if not raw:
        raise HTTPException(401, "缺少 MCP 令牌：请在 Authorization: Bearer <token> 或 X-MCP-Token 中提供")
    token = db.query(m.McpToken).filter(m.McpToken.token_hash == _hash_token(raw)).first()
    if not token:
        raise HTTPException(401, "MCP 令牌无效")
    if not token.enabled:
        raise HTTPException(401, "MCP 令牌已停用")
    if token.expires_at and token.expires_at < now_cn():
        raise HTTPException(401, "MCP 令牌已过期")
    admin = db.get(m.AdminUser, token.admin_id)
    if not admin or not admin.enabled:
        raise HTTPException(401, "令牌所属管理员不存在或已停用")

    # 刷新使用信息（失败不影响业务）
    try:
        token.last_used_at = now_cn()
        token.last_used_ip = _client_ip(request)
        token.call_count = (token.call_count or 0) + 1
        db.commit()
    except Exception:  # noqa: BLE001
        db.rollback()

    _CURRENT_MCP_ADMIN.set(admin)
    return McpContext(db, token, admin, request)


@contextmanager
def _traced(ctx: McpContext, tool: str, module: str, action: str, params: dict):
    """统一记录一次工具调用；业务异常回滚后仍写日志。"""
    t0 = time.time()
    box = {"status": "ok", "count": 0, "error": ""}
    try:
        yield box
    except HTTPException as exc:
        box["status"] = "error"
        box["error"] = str(exc.detail)[:500]
        ctx.db.rollback()
        raise
    except Exception as exc:  # noqa: BLE001
        box["status"] = "error"
        box["error"] = f"{type(exc).__name__}: {exc}"[:500]
        ctx.db.rollback()
        raise
    finally:
        try:
            ctx.db.add(m.McpOperationLog(
                token_id=ctx.token.id,
                admin_id=ctx.admin.id,
                admin_name=ctx.admin.username,
                tool=tool,
                module=module,
                action=action,
                params=_safe_params(params),
                status=box["status"],
                result_count=int(box["count"] or 0),
                error=box["error"],
                duration_ms=int((time.time() - t0) * 1000),
                ip=ctx.ip,
                created_at=now_cn(),
            ))
            ctx.db.commit()
        except Exception:  # noqa: BLE001
            ctx.db.rollback()


# --------------------------------------------------------------------------
# MCP 业务路由
# --------------------------------------------------------------------------
mcp_router = APIRouter(prefix="/api/mcp", tags=["mcp"])


@mcp_router.get("/ping")
def ping(ctx: McpContext = Depends(mcp_auth)):
    """连通性 + 当前令牌身份 + 可用模块。MCP Server 启动时可先调一次做自检。"""
    with _traced(ctx, "answerbit_ping", "meta", "ping", {}):
        modules = [x for x in MCP_MODULES if ctx.is_super or x in (ctx.admin.perms or [])]
        return {
            "ok": True,
            "admin": {"id": ctx.admin.id, "username": ctx.admin.username, "is_super": ctx.is_super},
            "token": {
                "id": ctx.token.id,
                "name": ctx.token.name,
                "expires_at": ctx.token.expires_at.isoformat() if ctx.token.expires_at else None,
            },
            "modules": modules,
            "module_labels": {k: MODULE_LABELS[k] for k in modules},
            "server_time": now_cn().isoformat(),
        }


@mcp_router.get("/auth-check")
def auth_check(ctx: McpContext = Depends(mcp_auth)):
    """Remote MCP gateway token check; intentionally does not write an operation log."""
    return {"ok": True, "admin_id": ctx.admin.id, "admin_name": ctx.admin.username}


@mcp_router.get("/meta")
def meta(brand_id: str = "", ctx: McpContext = Depends(mcp_auth)):
    """给 Agent 选品牌 / 提问 / 平台用：品牌列表、平台、指定品牌的提问分组、提问与提问分类。"""
    with _traced(ctx, "answerbit_meta", "meta", "get", {"brand_id": brand_id}):
        brands = (
            ctx.db.query(m.Brand)
            .filter(m.Brand.deleted_at.is_(None))
            .order_by(m.Brand.created_at.asc())
            .all()
        )
        _scope = admin_brand_ids(ctx.admin)
        if _scope is not None:
            brands = [b for b in brands if b.id in _scope]
        brand_rows = [{"id": b.id, "name": b.brand_name, "alias": b.alias or ""} for b in brands]
        platforms = [
            {"code": p.code, "name": p.name, "enabled": bool(p.enabled)}
            for p in ctx.db.query(m.Platform).order_by(m.Platform.code).all()
        ]
        groups, prompts, categories = [], [], []
        if brand_id:
            _brand_check(ctx.db, brand_id)
            groups = [
                {"id": g.id, "name": g.title_name, "desc": g.title_desc or ""}
                for g in ctx.db.query(m.PromptGroup)
                .filter(m.PromptGroup.brand_id == brand_id)
                .order_by(m.PromptGroup.created_at.asc())
                .all()
            ]
            prompts = [
                {"id": p.id, "query": p.query_str, "group_id": p.group_id or "",
                 "status": p.status,
                 "classification_id": int(p.classification_id or 0)}
                for p in ctx.db.query(m.Prompt)
                .filter(m.Prompt.brand_id == brand_id)
                .order_by(m.Prompt.created_at.asc())
                .all()
            ]
            categories = [
                {"id": int(c.id), "name": c.name}
                for c in ctx.db.query(m.BrandCategory)
                .filter(m.BrandCategory.brand_id == brand_id)
                .order_by(m.BrandCategory.name.asc(), m.BrandCategory.id.asc())
                .all()
            ]
        return {
            "brands": brand_rows, "platforms": platforms,
            "groups": groups, "prompts": prompts, "categories": categories,
        }


# --------------------------- 用户提问 / 分组 / 分类 ---------------------------
class QueryGroupIn(BaseModel):
    brand_id: str
    title_name: str
    title_desc: str = ""


class QueryCategoryIn(BaseModel):
    brand_id: str
    name: str


class QueryIn(BaseModel):
    brand_id: str
    group_id: str
    query_str: str
    status: int = 1
    tags: list[str] = []
    platforms: list[str] = []
    classification_id: int = 0


class QueryCategoryUpdateIn(BaseModel):
    """提问更新：MCP 只开放分类（classification_id）修改，其它字段一律不可改。"""

    classification_id: int = 0


def _query_tags(db: Session, prompt_id: str) -> list[dict]:
    rows = (
        db.query(m.PromptTag)
        .join(m.PromptTagRel, m.PromptTag.id == m.PromptTagRel.tag_id)
        .filter(m.PromptTagRel.prompt_id == prompt_id)
        .order_by(m.PromptTag.name.asc())
        .all()
    )
    return [{"id": t.id, "name": t.name} for t in rows]


def _set_query_tags(db: Session, prompt_id: str, names: list[str]) -> None:
    db.query(m.PromptTagRel).filter(
        m.PromptTagRel.prompt_id == prompt_id,
    ).delete(synchronize_session=False)
    seen: set[str] = set()
    for raw in names or []:
        name = str(raw or "").strip()
        if not name or name in seen:
            continue
        if len(name) > 100:
            raise HTTPException(422, f"标签过长（最多 100 字）：{name[:20]}…")
        seen.add(name)
        tag = db.query(m.PromptTag).filter(m.PromptTag.name == name).first()
        if not tag:
            tag = m.PromptTag(id=_new_id(), name=name, tag_type=3)
            db.add(tag)
            db.flush()
        db.add(m.PromptTagRel(prompt_id=prompt_id, tag_id=tag.id))


def _query_category_id(db: Session, brand_id: str, value: int | None) -> int:
    cid = int(value or 0)
    if not cid:
        return 0
    category = db.get(m.BrandCategory, cid)
    if not category or category.brand_id != brand_id:
        raise HTTPException(422, "提问分类不存在或不属于该品牌")
    return cid


def _query_out(
    db: Session,
    p: m.Prompt,
    group_names: dict[str, str] | None = None,
    category_names: dict[int, str] | None = None,
    tags: list[dict] | None = None,
) -> dict:
    cid = int(p.classification_id or 0)
    group_name = (group_names or {}).get(p.group_id or "")
    if not group_name and p.group_id:
        group = db.get(m.PromptGroup, p.group_id)
        group_name = group.title_name if group else ""
    category_name = (category_names or {}).get(cid, "")
    if not category_name and cid:
        category = db.get(m.BrandCategory, cid)
        category_name = category.name if category else ""
    return {
        "id": p.id,
        "brand_id": p.brand_id,
        "group_id": p.group_id or "",
        "group_name": group_name,
        "query_str": p.query_str,
        "status": p.status,
        "platforms": list(p.platforms or []),
        "classification_id": cid,
        "classification_name": category_name,
        "creator_id": p.creator_id or "",
        "creator_name": p.creator_name or "",
        "tags": tags if tags is not None else _query_tags(db, p.id),
        "created_at": p.created_at,
        "updated_at": p.updated_at,
    }


@mcp_router.get("/prompt-groups")
def list_query_groups(brand_id: str, ctx: McpContext = Depends(mcp_auth)):
    """列出指定品牌下的提问分组（新建提问前先拿到 group_id；分组为空时先建分组）。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_group_list", "prompts", "list",
                 {"brand_id": brand_id}) as box:
        _brand_check(ctx.db, brand_id)
        groups = (
            ctx.db.query(m.PromptGroup)
            .filter(m.PromptGroup.brand_id == brand_id)
            .order_by(m.PromptGroup.created_at.asc())
            .all()
        )
        counts = {
            gid: int(n)
            for gid, n in (
                ctx.db.query(m.Prompt.group_id, func.count(m.Prompt.id))
                .filter(m.Prompt.brand_id == brand_id)
                .group_by(m.Prompt.group_id)
                .all()
            )
        }
        rows = [
            {
                **_row(g),
                "prompt_count": counts.get(g.id, 0),
            }
            for g in groups
        ]
        box["count"] = len(rows)
        return {"list": rows, "total": len(rows)}


@mcp_router.post("/prompt-groups")
def create_query_group(payload: QueryGroupIn, ctx: McpContext = Depends(mcp_auth)):
    """新建提问分组（归属当前令牌管理员）；分组是新增提问的必填归属。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_group_create", "prompts", "create",
                 payload.model_dump()) as box:
        _brand_check(ctx.db, payload.brand_id)
        title_name = (payload.title_name or "").strip()
        if not title_name:
            raise HTTPException(422, "分组名称不能为空")
        if len(title_name) > 200:
            raise HTTPException(422, "分组名称最多 200 字")
        g = m.PromptGroup(
            id=_new_id(),
            brand_id=payload.brand_id,
            title_name=title_name,
            title_desc=(payload.title_desc or "").strip(),
            creator_id=str(ctx.admin.id),
            creator_name=ctx.admin.username,
            created_at=now_cn(),
        )
        ctx.db.add(g)
        ctx.db.commit()
        box["count"] = 1
        return {**_row(g), "prompt_count": 0}


@mcp_router.get("/query-categories")
def list_query_categories(brand_id: str, ctx: McpContext = Depends(mcp_auth)):
    """列出指定品牌下的提问分类（新建提问时可选用 classification_id）。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_category_list", "prompts", "list",
                 {"brand_id": brand_id}) as box:
        _brand_check(ctx.db, brand_id)
        categories = (
            ctx.db.query(m.BrandCategory)
            .filter(m.BrandCategory.brand_id == brand_id)
            .order_by(m.BrandCategory.name.asc(), m.BrandCategory.id.asc())
            .all()
        )
        usage = {
            int(cid or 0): int(n)
            for cid, n in (
                ctx.db.query(m.Prompt.classification_id, func.count(m.Prompt.id))
                .filter(m.Prompt.brand_id == brand_id)
                .group_by(m.Prompt.classification_id)
                .all()
            )
        }
        rows = [
            {**_row(c), "used_count": usage.get(int(c.id), 0)}
            for c in categories
        ]
        box["count"] = len(rows)
        return {"list": rows, "total": len(rows)}


@mcp_router.post("/query-categories")
def create_query_category(payload: QueryCategoryIn, ctx: McpContext = Depends(mcp_auth)):
    """新建提问分类（项目级；普通管理员可新增，删除权限仍在后台）。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_category_create", "prompts", "create",
                 payload.model_dump()) as box:
        brand = _brand_check(ctx.db, payload.brand_id)
        name = (payload.name or "").strip()
        if not name:
            raise HTTPException(422, "分类名称不能为空")
        if len(name) > 100:
            raise HTTPException(422, "分类名称最多 100 字")
        duplicate = (
            ctx.db.query(m.BrandCategory)
            .filter(m.BrandCategory.brand_id == brand.id, m.BrandCategory.name == name)
            .first()
        )
        if duplicate:
            raise HTTPException(409, f"分类「{name}」已存在")
        category = m.BrandCategory(
            team_id=brand.team_id or "",
            brand_id=brand.id,
            name=name,
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        ctx.db.add(category)
        ctx.db.commit()
        box["count"] = 1
        return {**_row(category), "used_count": 0}


@mcp_router.get("/queries")
def list_queries(
    brand_id: str,
    group_id: str = "",
    status: Optional[int] = None,
    classification_id: Optional[int] = None,
    q: str = "",
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    """分页查询提问。group_id / status / classification_id 可选过滤；
    classification_id=0 只看未分类；q 按提问内容模糊搜索。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_list", "prompts", "list",
                 {"brand_id": brand_id, "group_id": group_id, "status": status,
                  "classification_id": classification_id, "q": q}) as box:
        _brand_check(ctx.db, brand_id)
        query = ctx.db.query(m.Prompt).filter(m.Prompt.brand_id == brand_id)
        if group_id:
            query = query.filter(m.Prompt.group_id == group_id)
        if status is not None:
            query = query.filter(m.Prompt.status == int(status))
        if classification_id is not None:
            cid = int(classification_id)
            if cid:
                query = query.filter(m.Prompt.classification_id == cid)
            else:
                # 0 = 未分类；兼容历史 NULL 数据
                query = query.filter(or_(
                    m.Prompt.classification_id == 0,
                    m.Prompt.classification_id.is_(None),
                ))
        if q:
            query = query.filter(m.Prompt.query_str.like(f"%{q}%"))
        query = query.order_by(m.Prompt.created_at.desc(), m.Prompt.id)
        items, total, page, page_size = _paginate(query, page, page_size)
        group_names = {
            g.id: g.title_name
            for g in ctx.db.query(m.PromptGroup)
            .filter(m.PromptGroup.brand_id == brand_id).all()
        }
        category_names = {
            int(c.id): c.name
            for c in ctx.db.query(m.BrandCategory)
            .filter(m.BrandCategory.brand_id == brand_id).all()
        }
        ids = [p.id for p in items]
        tags_map: dict[str, list[dict]] = {}
        if ids:
            for pid, tag in (
                ctx.db.query(m.PromptTagRel.prompt_id, m.PromptTag)
                .join(m.PromptTag, m.PromptTag.id == m.PromptTagRel.tag_id)
                .filter(m.PromptTagRel.prompt_id.in_(ids))
                .all()
            ):
                tags_map.setdefault(pid, []).append(
                    {"id": tag.id, "name": tag.name})
        rows = [
            _query_out(ctx.db, p, group_names, category_names, tags_map.get(p.id, []))
            for p in items
        ]
        box["count"] = len(rows)
        return _paged(rows, total, page, page_size)


@mcp_router.post("/queries")
def create_query(payload: QueryIn, ctx: McpContext = Depends(mcp_auth)):
    """新增提问（query）：必须指定品牌与提问分组；分类可选；归属当前令牌管理员。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_create", "prompts", "create",
                 payload.model_dump()) as box:
        _brand_check(ctx.db, payload.brand_id)
        group = ctx.db.get(m.PromptGroup, payload.group_id)
        if not group or group.brand_id != payload.brand_id:
            raise HTTPException(404, f"提问分组不存在或不属于该品牌：{payload.group_id}")
        query_str = (payload.query_str or "").strip()
        if not query_str:
            raise HTTPException(422, "提问内容不能为空")
        if len(query_str) > 500:
            raise HTTPException(422, "提问内容最多 500 字")
        if int(payload.status or 0) not in (1, 2):
            raise HTTPException(422, "status 仅支持 1(启用)/2(停用)")
        classification_id = _query_category_id(
            ctx.db, payload.brand_id, payload.classification_id)
        platforms: list[str] = []
        for code in payload.platforms or []:
            code = str(code or "").strip()
            if code and code not in platforms:
                platforms.append(code)
        p = m.Prompt(
            id=_new_id(),
            brand_id=payload.brand_id,
            group_id=group.id,
            query_str=query_str,
            status=int(payload.status),
            platforms=platforms,
            classification_id=classification_id,
            creator_id=str(ctx.admin.id),
            creator_name=ctx.admin.username,
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        ctx.db.add(p)
        ctx.db.flush()
        _set_query_tags(ctx.db, p.id, payload.tags)
        ctx.db.commit()
        box["count"] = 1
        return _query_out(ctx.db, p)


@mcp_router.put("/queries/{query_id}")
def update_query_category(query_id: str, payload: QueryCategoryUpdateIn,
                          ctx: McpContext = Depends(mcp_auth)):
    """修改一条提问的分类：仅开放 classification_id，其它字段不可改。"""
    ctx.ensure("prompts")
    with _traced(ctx, "answerbit_query_update", "prompts", "update",
                 {"query_id": query_id, **payload.model_dump()}) as box:
        p = ctx.db.get(m.Prompt, query_id)
        if not p:
            raise HTTPException(404, "提问不存在")
        _brand_check(ctx.db, p.brand_id or "")
        p.classification_id = _query_category_id(
            ctx.db, p.brand_id or "", payload.classification_id)
        p.updated_at = now_cn()
        ctx.db.commit()
        box["count"] = 1
        return _query_out(ctx.db, p)


# ------------------------------- 风格画像 -------------------------------
class StyleProfileIn(BaseModel):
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


class StyleProfilePatch(BaseModel):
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


def _json_field(value):
    """JSON 字段归一：空串/空容器 -> None，字符串尝试解析 JSON。"""
    if value is None:
        return None
    if isinstance(value, str):
        s = value.strip()
        if not s:
            return None
        try:
            return json.loads(s)
        except ValueError:
            return s
    if isinstance(value, (list, dict)) and not value:
        return None
    return value


@mcp_router.get("/style-profiles")
def list_style_profiles(
    brand_id: str = "",
    status: str = "",
    q: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    ctx.ensure("styleProfiles")
    with _traced(ctx, "style_profile_list", "styleProfiles", "list",
                 {"brand_id": brand_id, "status": status, "q": q, "owner": owner, "page": page}) as box:
        if brand_id:
            ctx.ensure_brand(brand_id)
        query = ctx.scope_brand_query(ctx.db.query(m.StyleProfile), m.StyleProfile.brand_id)
        if brand_id:
            query = query.filter(m.StyleProfile.brand_id == brand_id)
        if status:
            query = query.filter(m.StyleProfile.status == status)
        if q:
            query = query.filter(m.StyleProfile.name.like(f"%{q}%"))
        if ctx.is_super:
            if (owner or "").lower() in ("mine", "self"):
                query = query.filter(m.StyleProfile.owner_admin_id == ctx.admin.id)
            elif (owner or "").lower() in ("0", "none", "system"):
                query = query.filter(m.StyleProfile.owner_admin_id == 0)
        else:
            # 普通管理员令牌：只能看到自己名下 + 历史未归属（与后台口径一致）
            query = query.filter(or_(m.StyleProfile.owner_admin_id == ctx.admin.id,
                                     m.StyleProfile.owner_admin_id == 0))
        items, total, page, page_size = _paginate(
            query.order_by(m.StyleProfile.updated_at.desc()), page, page_size)
        rows = [_row(x) for x in items]
        box["count"] = len(rows)
        return _paged(rows, total, page, page_size)


@mcp_router.get("/style-profiles/{profile_id}")
def get_style_profile(profile_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("styleProfiles")
    with _traced(ctx, "style_profile_get", "styleProfiles", "get", {"id": profile_id}) as box:
        x = ctx.db.get(m.StyleProfile, profile_id)
        if not x:
            raise HTTPException(404, "风格画像不存在")
        ctx.ensure_brand(x.brand_id)
        if not ctx.is_super:
            _owner = x.owner_admin_id or 0
            if _owner not in (0, ctx.admin.id):
                raise HTTPException(403, "该风格画像归属其他管理员，当前令牌无权查看")
        box["count"] = 1
        return _row(x)


@mcp_router.post("/style-profiles")
def create_style_profile(payload: StyleProfileIn, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("styleProfiles")
    with _traced(ctx, "style_profile_create", "styleProfiles", "create",
                 payload.model_dump()) as box:
        _brand_check(ctx.db, payload.brand_id)
        name = (payload.name or "").strip()
        if not name:
            raise HTTPException(422, "画像名称不能为空")
        dup = ctx.db.query(m.StyleProfile).filter(
            m.StyleProfile.brand_id == payload.brand_id,
            m.StyleProfile.name == name,
            m.StyleProfile.owner_admin_id == ctx.admin.id,
        ).first()
        if dup:
            raise HTTPException(409, f"你名下已存在同名画像：{name}")
        x = m.StyleProfile(
            id=_new_id(),
            brand_id=payload.brand_id,
            name=name,
            platform=payload.platform or "any",
            content_type=payload.content_type,
            intent=payload.intent,
            structure_skeleton=_json_field(payload.structure_skeleton),
            entity_rules=_json_field(payload.entity_rules),
            evidence_rules=_json_field(payload.evidence_rules),
            tone_boundary=payload.tone_boundary,
            length_spec=_json_field(payload.length_spec),
            rubric=_json_field(payload.rubric),
            prompt_template=payload.prompt_template,
            sample_excerpt=payload.sample_excerpt,
            status=payload.status if payload.status in ("active", "archived") else "active",
            remark=payload.remark,
            owner_admin_id=ctx.admin.id,
            owner_admin_name=ctx.admin.username,
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        ctx.db.add(x)
        ctx.db.commit()
        box["count"] = 1
        return _row(x)


@mcp_router.put("/style-profiles/{profile_id}")
def update_style_profile(profile_id: str, payload: StyleProfilePatch,
                         ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("styleProfiles")
    with _traced(ctx, "style_profile_update", "styleProfiles", "update",
                 {"id": profile_id, **payload.model_dump(exclude_unset=True)}) as box:
        x = ctx.db.get(m.StyleProfile, profile_id)
        if not x:
            raise HTTPException(404, "风格画像不存在")
        ctx.ensure_brand(x.brand_id)
        ctx.ensure_write(x)
        data = payload.model_dump(exclude_unset=True)
        if "name" in data:
            name = (data["name"] or "").strip()
            if not name:
                raise HTTPException(422, "画像名称不能为空")
            dup = ctx.db.query(m.StyleProfile).filter(
                m.StyleProfile.brand_id == x.brand_id,
                m.StyleProfile.name == name,
                m.StyleProfile.owner_admin_id == (x.owner_admin_id or 0),
                m.StyleProfile.id != x.id,
            ).first()
            if dup:
                raise HTTPException(409, f"同一管理员名下已存在同名画像：{name}")
            data["name"] = name
        if "status" in data and data["status"] not in ("active", "archived"):
            data["status"] = "active"
        for key in ("structure_skeleton", "entity_rules", "evidence_rules", "length_spec", "rubric"):
            if key in data:
                data[key] = _json_field(data[key])
        for key, val in data.items():
            setattr(x, key, val)
        x.updated_at = now_cn()
        ctx.db.commit()
        box["count"] = 1
        return _row(x)


@mcp_router.delete("/style-profiles/{profile_id}")
def delete_style_profile(profile_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("styleProfiles")
    if not ctx.is_super:
        raise HTTPException(403, "仅超级管理员可删除风格画像（当前令牌所属管理员非超管）")
    with _traced(ctx, "style_profile_delete", "styleProfiles", "delete", {"id": profile_id}) as box:
        x = ctx.db.get(m.StyleProfile, profile_id)
        if not x:
            raise HTTPException(404, "风格画像不存在")
        ctx.ensure_brand(x.brand_id)
        ctx.ensure_write(x)
        ctx.db.delete(x)
        ctx.db.commit()
        box["count"] = 1
        return {"ok": True, "id": profile_id}


# ------------------------------- 知识库（素材） -------------------------------
class MaterialIn(BaseModel):
    brand_id: str
    title: str
    content: str = ""
    material_type: int = 3
    parent_id: str = "0"
    tags: list = []
    url: str = ""


class MaterialPatch(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    tags: Optional[list] = None
    url: Optional[str] = None
    parent_id: Optional[str] = None


class FolderIn(BaseModel):
    brand_id: str
    name: str
    parent_id: str = "0"


def _validate_folder(db: Session, brand_id: str, folder_id: str) -> str:
    folder_id = folder_id or "0"
    if folder_id == "0":
        return "0"
    f = db.get(m.Material, folder_id)
    if not f or f.brand_id != brand_id or f.is_dir != 1:
        raise HTTPException(404, "目标文件夹不存在")
    return folder_id


def _material_dict(x: m.Material) -> dict:
    d = _row(x)
    d["parse_status_text"] = _PARSE_STATUS.get(x.parse_status, str(x.parse_status))
    d["is_folder"] = x.is_dir == 1
    return d


@mcp_router.get("/materials")
def list_materials(
    brand_id: str = "",
    parent_id: str = "",
    is_dir: Optional[int] = None,
    q: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    ctx.ensure("knowledge")
    with _traced(ctx, "knowledge_list", "knowledge", "list",
                 {"brand_id": brand_id, "parent_id": parent_id, "is_dir": is_dir,
                  "q": q, "owner": owner, "page": page}) as box:
        if brand_id:
            ctx.ensure_brand(brand_id)
        query = ctx.scope_brand_query(ctx.db.query(m.Material), m.Material.brand_id)
        if brand_id:
            query = query.filter(m.Material.brand_id == brand_id)
        if parent_id:
            query = query.filter(m.Material.parent_id == parent_id)
        if is_dir is not None:
            query = query.filter(m.Material.is_dir == int(is_dir))
        if q:
            query = query.filter(m.Material.title.like(f"%{q}%"))
        if (owner or "").lower() in ("mine", "self"):
            query = query.filter(m.Material.owner_admin_id == ctx.admin.id)
        elif (owner or "").lower() in ("0", "none", "system"):
            query = query.filter(m.Material.owner_admin_id == 0)
        items, total, page, page_size = _paginate(
            query.order_by(m.Material.is_dir.desc(), m.Material.updated_at.desc()), page, page_size)
        rows = [_material_dict(x) for x in items]
        box["count"] = len(rows)
        return _paged(rows, total, page, page_size)


@mcp_router.get("/materials/{material_id}")
def get_material(material_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("knowledge")
    with _traced(ctx, "knowledge_get", "knowledge", "get", {"id": material_id}) as box:
        x = ctx.db.get(m.Material, material_id)
        if not x:
            raise HTTPException(404, "素材不存在")
        ctx.ensure_brand(x.brand_id)
        box["count"] = 1
        return _material_dict(x)


@mcp_router.post("/materials")
def create_material(payload: MaterialIn, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("knowledge")
    # 知识库 MCP 只读：增删改请走后台网页（2026-11-05）
    raise HTTPException(403, "知识库通过 MCP 仅支持查看，请在后台网页进行新增/修改/删除")
    with _traced(ctx, "knowledge_create", "knowledge", "create", payload.model_dump()) as box:
        _brand_check(ctx.db, payload.brand_id)
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(422, "素材标题不能为空")
        parent_id = _validate_folder(ctx.db, payload.brand_id, payload.parent_id)
        x = m.Material(
            id=_new_id(),
            brand_id=payload.brand_id,
            parent_id=parent_id,
            title=title[:300],
            content=payload.content or "",
            material_type=payload.material_type,
            tags=payload.tags or [],
            url=payload.url or "",
            is_dir=2,
            parse_status=2 if (payload.content or "").strip() else 0,
            owner_admin_id=ctx.admin.id,
            owner_admin_name=ctx.admin.username,
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        ctx.db.add(x)
        ctx.db.commit()
        box["count"] = 1
        return _material_dict(x)


@mcp_router.post("/materials/folder")
def create_folder(payload: FolderIn, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("knowledge")
    # 知识库 MCP 只读：增删改请走后台网页（2026-11-05）
    raise HTTPException(403, "知识库通过 MCP 仅支持查看，请在后台网页进行新增/修改/删除")
    with _traced(ctx, "knowledge_create_folder", "knowledge", "create", payload.model_dump()) as box:
        _brand_check(ctx.db, payload.brand_id)
        name = (payload.name or "").strip()
        if not name:
            raise HTTPException(422, "文件夹名称不能为空")
        parent_id = _validate_folder(ctx.db, payload.brand_id, payload.parent_id)
        dup = ctx.db.query(m.Material).filter(
            m.Material.brand_id == payload.brand_id,
            m.Material.parent_id == parent_id,
            m.Material.is_dir == 1,
            m.Material.title == name,
        ).first()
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
            owner_admin_id=ctx.admin.id,
            owner_admin_name=ctx.admin.username,
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        ctx.db.add(x)
        ctx.db.commit()
        box["count"] = 1
        return _material_dict(x)


@mcp_router.put("/materials/{material_id}")
def update_material(material_id: str, payload: MaterialPatch,
                    ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("knowledge")
    # 知识库 MCP 只读：增删改请走后台网页（2026-11-05）
    raise HTTPException(403, "知识库通过 MCP 仅支持查看，请在后台网页进行新增/修改/删除")
    with _traced(ctx, "knowledge_update", "knowledge", "update",
                 {"id": material_id, **payload.model_dump(exclude_unset=True)}) as box:
        x = ctx.db.get(m.Material, material_id)
        if not x:
            raise HTTPException(404, "素材不存在")
        ctx.ensure_write(x)
        data = payload.model_dump(exclude_unset=True)
        if "title" in data:
            title = (data["title"] or "").strip()
            if not title:
                raise HTTPException(422, "素材标题不能为空")
            data["title"] = title[:300]
        if "parent_id" in data:
            data["parent_id"] = _validate_folder(ctx.db, x.brand_id, data["parent_id"])
        for key, val in data.items():
            setattr(x, key, val)
        if "content" in data:
            x.parse_status = 2 if (data["content"] or "").strip() else 0
        x.updated_at = now_cn()
        ctx.db.commit()
        box["count"] = 1
        return _material_dict(x)


@mcp_router.delete("/materials/{material_id}")
def delete_material(material_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("knowledge")
    # 知识库 MCP 只读：增删改请走后台网页（2026-11-05）
    raise HTTPException(403, "知识库通过 MCP 仅支持查看，请在后台网页进行新增/修改/删除")
    if not ctx.is_super:
        raise HTTPException(403, "仅超级管理员可删除知识库内容（当前令牌所属管理员非超管）")
    with _traced(ctx, "knowledge_delete", "knowledge", "delete", {"id": material_id}) as box:
        x = ctx.db.get(m.Material, material_id)
        if not x:
            raise HTTPException(404, "素材不存在")
        ctx.ensure_write(x)
        if x.is_dir == 1:
            n_child = ctx.db.query(m.Material).filter(m.Material.parent_id == material_id).count()
            if n_child:
                raise HTTPException(409, f"文件夹「{x.title}」内还有 {n_child} 个项目，请先移走或删除")
        ctx.db.delete(x)
        ctx.db.commit()
        box["count"] = 1
        return {"ok": True, "id": material_id}


# ------------------------------- 采集规则（只读） -------------------------------
@mcp_router.get("/collect-rules")
def mcp_get_collect_rules(admin_id: int = 0, ctx: McpContext = Depends(mcp_auth)):
    """查看采集规则（只读）：问答正文、分享链接、信源、标题、平台。"""
    from ..collect_rules import COLLECT_RULES
    with _traced(ctx, "collect_rules_get", "collect", "get", {"admin_id": admin_id}) as box:
        box["count"] = 1
        return {"rules": COLLECT_RULES}


# ------------------------------- AI判定（指标定义） -------------------------------
class MetricDefIn(BaseModel):
    brand_id: str
    admin_id: int = 0
    name: str
    definition: str = ""
    target: str = ""
    sort_order: int = 0


class MetricDefPatch(BaseModel):
    name: Optional[str] = None
    definition: Optional[str] = None
    target: Optional[str] = None
    sort_order: Optional[int] = None


@mcp_router.get("/metric-defs")
def list_metric_defs(
    brand_id: str,
    admin_id: int = 0,
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    """分页查看后台「AI判定」中的指标定义（按品牌 + 管理员隔离）。"""
    ctx.ensure("metricDefs")
    with _traced(ctx, "metric_def_list", "metricDefs", "list",
                 {"brand_id": brand_id, "admin_id": admin_id, "page": page}) as box:
        _brand_check(ctx.db, brand_id)
        target = int(admin_id or 0) if ctx.is_super else ctx.admin.id
        target = target or ctx.admin.id
        if not ctx.db.get(m.AdminUser, target):
            raise HTTPException(404, f"管理员不存在：{target}")
        query = ctx.db.query(m.MetricDef).filter(
            m.MetricDef.brand_id == brand_id,
            m.MetricDef.owner_admin_id == target,
        ).order_by(m.MetricDef.sort_order.asc(), m.MetricDef.created_at.asc())
        items, total, page, page_size = _paginate(query, page, page_size)
        rows = [_row(x) for x in items]
        box["count"] = len(rows)
        data = _paged(rows, total, page, page_size)
        data["admin_id"] = target
        return data


@mcp_router.get("/metric-defs/{def_id}")
def get_metric_def(def_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("metricDefs")
    with _traced(ctx, "metric_def_get", "metricDefs", "get", {"id": def_id}) as box:
        x = ctx.db.get(m.MetricDef, def_id)
        if not x:
            raise HTTPException(404, "指标定义不存在")
        ctx.ensure_brand(x.brand_id)
        if not ctx.is_super and (x.owner_admin_id or 0) not in (0, ctx.admin.id):
            raise HTTPException(403, "该指标定义归属其他管理员，当前令牌无权查看")
        box["count"] = 1
        return _row(x)


@mcp_router.post("/metric-defs")
def create_metric_def(payload: MetricDefIn, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("metricDefs")
    with _traced(ctx, "metric_def_create", "metricDefs", "create",
                 payload.model_dump()) as box:
        raise HTTPException(403, "AI判定指标通过 MCP 只读；请在后台网页「AI判定」里新增")


@mcp_router.put("/metric-defs/{def_id}")
def update_metric_def(def_id: str, payload: MetricDefPatch,
                      ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("metricDefs")
    with _traced(ctx, "metric_def_update", "metricDefs", "update",
                 {"id": def_id, **payload.model_dump(exclude_unset=True)}) as box:
        raise HTTPException(403, "AI判定指标通过 MCP 只读；请在后台网页「AI判定」里修改")


@mcp_router.delete("/metric-defs/{def_id}")
def delete_metric_def(def_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("metricDefs")
    with _traced(ctx, "metric_def_delete", "metricDefs", "delete", {"id": def_id}) as box:
        raise HTTPException(403, "AI判定指标通过 MCP 只读；请在后台网页「AI判定」里删除")


# ------------------------------- 内容管理（文章） -------------------------------
class ArticleIn(BaseModel):
    brand_id: str
    title: str
    content: str = ""
    video_script: str = ""   # 视频脚本（拍摄/剪辑参考）
    image_urls: list = []    # 缩略图/封面 URL 列表
    tags: list = []
    keywords: list = []
    keyword_tags: list = []
    article_state: str = "draft"
    summary: str = ""
    source_path: str = ""     # 本地原始文件路径（本地目录/路径，供溯源）
    query_id: str = ""
    profile_id: str = ""
    language: str = "zh-CN"


class ArticlePatch(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    video_script: Optional[str] = None
    image_urls: Optional[list] = None
    tags: Optional[list] = None
    keywords: Optional[list] = None
    keyword_tags: Optional[list] = None
    article_state: Optional[str] = None
    summary: Optional[str] = None
    source_path: Optional[str] = None  # 本地原始文件路径（本地目录/路径，供溯源）
    query_id: Optional[str] = None
    profile_id: Optional[str] = None
    quality_score: Optional[int] = None
    quality_reason: Optional[str] = None
    site_synced: Optional[int] = None  # 官网同步状态：0=未同步 / 1=已同步


def _normalize_article_text_list(value, max_items: int = 100,
                                  max_len: int = 200) -> list[str]:
    """文章关键词字段统一为去空、去重、限长的字符串数组。"""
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


@mcp_router.get("/articles")
def list_articles(
    brand_id: str = "",
    state: str = "",
    origin: str = "",
    q: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    ctx.ensure("articles")
    with _traced(ctx, "article_list", "articles", "list",
                 {"brand_id": brand_id, "state": state, "origin": origin,
                  "q": q, "owner": owner, "page": page}) as box:
        if brand_id:
            ctx.ensure_brand(brand_id)
        query = ctx.scope_brand_query(ctx.db.query(m.Article), m.Article.brand_id)
        if brand_id:
            query = query.filter(m.Article.brand_id == brand_id)
        if state:
            query = query.filter(m.Article.article_state == state)
        if origin:
            query = query.filter(m.Article.origin == origin)
        if q:
            query = query.filter(m.Article.title.like(f"%{q}%"))
        if (owner or "").lower() in ("mine", "self"):
            query = query.filter(m.Article.owner_admin_id == ctx.admin.id)
        elif (owner or "").lower() in ("0", "none", "system"):
            query = query.filter(m.Article.owner_admin_id == 0)
        items, total, page, page_size = _paginate(
            query.order_by(m.Article.updated_at.desc()), page, page_size)
        rows = []
        for a in items:
            d = _row(a)
            d["status_text"] = _ARTICLE_STATUS.get(a.status, str(a.status))
            rows.append(d)
        box["count"] = len(rows)
        return _paged(rows, total, page, page_size)


@mcp_router.get("/articles/{article_id}")
def get_article(article_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_get", "articles", "get", {"id": article_id}) as box:
        a = ctx.db.get(m.Article, article_id)
        if not a:
            raise HTTPException(404, "文章不存在")
        ctx.ensure_brand(a.brand_id)
        d = _row(a)
        d["status_text"] = _ARTICLE_STATUS.get(a.status, str(a.status))
        box["count"] = 1
        return d


@mcp_router.post("/articles")
def create_article(payload: ArticleIn, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_create", "articles", "create", payload.model_dump()) as box:
        _brand_check(ctx.db, payload.brand_id)
        title = (payload.title or "").strip()
        if not title:
            raise HTTPException(422, "文章标题不能为空")
        state = payload.article_state if payload.article_state in _ARTICLE_STATES else "draft"
        a = m.Article(
            id=_new_id(),
            brand_id=payload.brand_id,
            title=title[:500],
            content=payload.content or "",
            video_script=payload.video_script or "",
            image_urls=normalize_image_urls(payload.image_urls),
            tags=payload.tags or [],
            keywords=_normalize_article_text_list(payload.keywords),
            keyword_tags=_normalize_article_text_list(payload.keyword_tags),
            status=1 if state == "draft" else 2,
            article_state=state,
            origin="local",
            summary=(payload.summary or "")[:500],
            source_path=(payload.source_path or "").strip()[:1000],
            query_id=payload.query_id or "",
            profile_id=payload.profile_id or "",
            language=payload.language or "zh-CN",
            published_platforms=[],
            ref_trends=[],
            owner_admin_id=ctx.admin.id,
            owner_admin_name=ctx.admin.username,
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        ctx.db.add(a)
        ctx.db.commit()
        box["count"] = 1
        return _row(a)


@mcp_router.put("/articles/{article_id}")
def update_article(article_id: str, payload: ArticlePatch,
                   ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_update", "articles", "update",
                 {"id": article_id, **payload.model_dump(exclude_unset=True)}) as box:
        a = ctx.db.get(m.Article, article_id)
        if not a:
            raise HTTPException(404, "文章不存在")
        ctx.ensure_brand(a.brand_id)
        ctx.ensure_write(a)
        data = payload.model_dump(exclude_unset=True)
        if "title" in data:
            title = (data["title"] or "").strip()
            if not title:
                raise HTTPException(422, "文章标题不能为空")
            data["title"] = title[:500]
        if "article_state" in data:
            if data["article_state"] not in _ARTICLE_STATES:
                data["article_state"] = "draft"
            a.status = 1 if data["article_state"] == "draft" else 2
        if "keywords" in data:
            data["keywords"] = _normalize_article_text_list(data["keywords"])
        if "keyword_tags" in data:
            data["keyword_tags"] = _normalize_article_text_list(data["keyword_tags"])
        if "image_urls" in data:
            data["image_urls"] = normalize_image_urls(data["image_urls"])
        if "site_synced" in data:
            data["site_synced"] = 1 if data["site_synced"] else 0
        for key, val in data.items():
            setattr(a, key, val)
        a.updated_at = now_cn()
        ctx.db.commit()
        box["count"] = 1
        return _row(a)


@mcp_router.delete("/articles/{article_id}")
def delete_article(article_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_delete", "articles", "delete", {"id": article_id}) as box:
        a = ctx.db.get(m.Article, article_id)
        if not a:
            raise HTTPException(404, "文章不存在")
        ctx.ensure_brand(a.brand_id)
        ctx.ensure_write(a)
        ctx.db.query(m.ArticlePrompt).filter(m.ArticlePrompt.article_id == article_id).delete()
        ctx.db.query(m.ArticleTag).filter(m.ArticleTag.article_id == article_id).delete()
        ctx.db.delete(a)
        ctx.db.commit()
        box["count"] = 1
        return {"ok": True, "id": article_id}


# ------------------------- 关联文章链接（发布平台追踪） -------------------------
# 与后台「关联文章链接」弹窗同一套口径：登记 URL → 按域名识别平台 → 同步
# articles.published_platforms。发布链接只存 article_links，不再写文章表。
# MCP 只用自带操作日志（_traced），不写后台 AuditLog（MCP 没有后台登录上下文）。
class ArticleLinkIn(BaseModel):
    url: str
    platform: str = ""         # 平台 code（可选）；空 = 按 URL 自动识别
    platform_name: str = ""    # 自定义平台名（可选）；填写后优先于自动识别


class ArticleLinkPatch(BaseModel):
    url: Optional[str] = None
    platform_name: Optional[str] = None


def _url_host(url: str) -> str:
    mt = re.match(r"^https?://([^/?#]+)", (url or "").strip().lower())
    if not mt:
        return ""
    h = mt.group(1)
    return h[4:] if h.startswith("www.") else h


def _detect_link_platform(url: str, brand: m.Brand | None = None) -> tuple[str, str]:
    host = _url_host(url)
    if brand is not None:
        for w in (brand.website or []):
            if _url_host(str(w)) and _url_host(str(w)) == host:
                return "guanwang", "官网"
    for h, code, name in LINK_PLATFORMS:
        if h in (url or "").lower():
            return code, name
    return "other", "其他平台"


def _link_out(x: m.ArticleLink) -> dict:
    d = _row(x)
    d["brand_mention"] = bool(x.brand_mention)
    d["last_checked_at"] = (
        x.last_checked_at.strftime("%Y-%m-%d %H:%M") if x.last_checked_at else "")
    return d


def _mcp_article_or_404(ctx: "McpContext", article_id: str) -> m.Article:
    a = ctx.db.get(m.Article, article_id)
    if not a:
        raise HTTPException(404, "文章不存在")
    ctx.ensure_brand(a.brand_id)
    return a


@mcp_router.get("/articles/{article_id}/links")
def mcp_article_link_list(article_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_link_list", "articles", "list",
                 {"article_id": article_id}) as box:
        a = _mcp_article_or_404(ctx, article_id)
        rows = (
            ctx.db.query(m.ArticleLink)
            .filter(m.ArticleLink.article_id == a.id)
            .order_by(m.ArticleLink.created_at.desc())
            .all()
        )
        box["count"] = len(rows)
        return {
            "article_id": a.id,
            "article_title": a.title,
            "list": [_link_out(x) for x in rows],
            "total": len(rows),
        }


@mcp_router.post("/articles/{article_id}/links")
def mcp_article_link_add(article_id: str, payload: ArticleLinkIn,
                         ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_link_add", "articles", "create",
                 {"article_id": article_id, **payload.model_dump()}) as box:
        a = _mcp_article_or_404(ctx, article_id)
        url = (payload.url or "").strip()
        if not url.startswith(("http://", "https://")):
            raise HTTPException(400, "请填写 http(s):// 开头的发布链接")
        brand = ctx.db.get(m.Brand, a.brand_id)
        code, name = _detect_link_platform(url, brand)
        # 手动平台名/平台 code 优先于域名自动识别（与后台「添加并追踪」一致）
        manual_code = (payload.platform or "").strip()
        manual_name = (payload.platform_name or "").strip()[:64]
        if manual_name:
            name = manual_name
            code = manual_code if manual_code and manual_code != "other" else "other"
        elif manual_code and manual_code != "other":
            code = manual_code
            name = platform_label(manual_code)
        # 自动识别为「其他平台」时沿用文章已填写的唯一平台名，避免同一链接变成两个平台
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
        ctx.db.add(link)
        # 登记链接不自动改文章状态；发布链接只存关联链接
        platforms = list(a.published_platforms or [])
        if name not in platforms:
            platforms.append(name)
            a.published_platforms = platforms
        a.updated_at = now_cn()
        ctx.db.commit()
        box["count"] = 1
        return {"link": _link_out(link), "article_state": a.article_state,
                "platforms": a.published_platforms}


@mcp_router.put("/article-links/{link_id}")
def mcp_article_link_update(link_id: str, payload: ArticleLinkPatch,
                            ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_link_update", "articles", "update",
                 {"link_id": link_id, **payload.model_dump(exclude_unset=True)}) as box:
        x = ctx.db.get(m.ArticleLink, link_id)
        if not x:
            raise HTTPException(404, "链接不存在")
        ctx.ensure_brand(x.brand_id or "")
        a = ctx.db.get(m.Article, x.article_id)
        if a:
            ctx.ensure_write(a)

        # 1) 修改 URL：旧检测结果作废，主发布链接同步更新
        if payload.url is not None:
            new_url = payload.url.strip()
            if not new_url.startswith(("http://", "https://")):
                raise HTTPException(400, "请填写 http(s):// 开头的发布链接")
            old_url = (x.url or "").strip()
            if new_url != old_url:
                x.url = new_url
                x.status = "pending"
                x.brand_mention = 0
                x.check_count = 0
                x.last_checked_at = None
                x.last_message = "链接已修改，待重新检测"

        # 2) 修改平台名：同步文章 published_platforms（旧名没有其他链接使用时替换）
        if payload.platform_name is not None:
            old = (x.platform_name or "").strip()
            name = (payload.platform_name or "").strip()[:64] or "其他平台"
            if name != old:
                x.platform_name = name
                if a:
                    platforms = [str(p).strip() for p in (a.published_platforms or [])
                                 if str(p).strip()]
                    still_used = ctx.db.query(m.ArticleLink.id).filter(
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

        if payload.url is not None or payload.platform_name is not None:
            ctx.db.commit()
        box["count"] = 1
        return {"link": _link_out(x),
                "article_platforms": (a.published_platforms if a else [])}


@mcp_router.delete("/article-links/{link_id}")
def mcp_article_link_delete(link_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("articles")
    with _traced(ctx, "article_link_delete", "articles", "delete",
                 {"link_id": link_id}) as box:
        x = ctx.db.get(m.ArticleLink, link_id)
        if not x:
            raise HTTPException(404, "链接不存在")
        ctx.ensure_brand(x.brand_id or "")
        a = ctx.db.get(m.Article, x.article_id)
        if a:
            ctx.ensure_write(a)
        # 同一平台可能有多条链接：还有别的链接在用这个平台名时，保留文章平台列表项
        same_platform_left = ctx.db.query(m.ArticleLink.id).filter(
            m.ArticleLink.article_id == x.article_id,
            m.ArticleLink.id != x.id,
            m.ArticleLink.platform_name == x.platform_name,
        ).first() is not None
        ctx.db.delete(x)
        if a:
            if not same_platform_left:
                a.published_platforms = [
                    p for p in (a.published_platforms or []) if p != x.platform_name]
            # 删光后回滚：状态从「已追踪」退回「发布中」
            rest = ctx.db.query(m.ArticleLink).filter(
                m.ArticleLink.article_id == a.id,
                m.ArticleLink.id != x.id,
            ).count()
            if rest == 0 and a.article_state == "tracked":
                a.article_state = "publishing"
        ctx.db.commit()
        box["count"] = 1
        return {"ok": True, "id": link_id,
                "article_platforms": (a.published_platforms if a else [])}


# ------------------------------- 回答记录 -------------------------------
class RecordImportIn(BaseModel):
    prompt_id: str
    answer_text: str
    platform_code: str = "manual"
    citations: list = []          # [{domain,url,title}]
    collected_at: Optional[str] = None


@mcp_router.get("/records")
def list_records(
    brand_id: str = "",
    platform: str = "",
    prompt_id: str = "",
    start: str = "",
    end: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    ctx.ensure("records")
    with _traced(ctx, "record_list", "records", "list",
                 {"brand_id": brand_id, "platform": platform, "prompt_id": prompt_id,
                  "start": start, "end": end, "owner": owner, "page": page}) as box:
        if brand_id:
            ctx.ensure_brand(brand_id)
        query = ctx.scope_brand_query(ctx.db.query(m.AnswerRecord), m.AnswerRecord.brand_id)
        if brand_id:
            query = query.filter(m.AnswerRecord.brand_id == brand_id)
        if platform:
            query = query.filter(m.AnswerRecord.platform_code == platform)
        if prompt_id:
            query = query.filter(m.AnswerRecord.prompt_id == prompt_id)
        if start:
            try:
                from datetime import datetime
                d0 = datetime.strptime(start, "%Y-%m-%d")
                query = query.filter(m.AnswerRecord.collected_at >= d0)
            except ValueError:
                raise HTTPException(422, "start 需为 YYYY-MM-DD")
        if end:
            try:
                from datetime import datetime
                d1 = datetime.strptime(end, "%Y-%m-%d")
                query = query.filter(m.AnswerRecord.collected_at < d1 + timedelta(days=1))
            except ValueError:
                raise HTTPException(422, "end 需为 YYYY-MM-DD")
        if (owner or "").lower() in ("mine", "self"):
            query = query.filter(m.AnswerRecord.owner_admin_id == ctx.admin.id)
        elif (owner or "").lower() in ("0", "none", "system"):
            query = query.filter(m.AnswerRecord.owner_admin_id == 0)
        items, total, page, page_size = _paginate(
            query.order_by(m.AnswerRecord.collected_at.desc()), page, page_size)
        rows = []
        for rec in items:
            d = _record_row(rec)
            rows.append(d)
        box["count"] = len(rows)
        return _paged(rows, total, page, page_size)


@mcp_router.get("/records/{answer_id}")
def get_record(answer_id: str, ctx: McpContext = Depends(mcp_auth)):
    ctx.ensure("records")
    with _traced(ctx, "record_get", "records", "get", {"id": answer_id}) as box:
        rec = ctx.db.get(m.AnswerRecord, answer_id)
        if not rec:
            raise HTTPException(404, "回答记录不存在")
        ctx.ensure_brand(rec.brand_id)
        d = _record_row(rec)
        d["citations"] = [
            _row(x) for x in ctx.db.query(m.Citation)
            .filter(m.Citation.answer_id == answer_id).all()
        ]
        box["count"] = 1
        return d


@mcp_router.post("/records/import")
def import_record(payload: RecordImportIn, ctx: McpContext = Depends(mcp_auth)):
    """把一条外部 AI 回答导入回答记录。

    与采集器一致，只写正文/分享链接/信源/标题/平台，不做打标。
    surface 记为 mcp，归属跟随提问（query）创建人：query 是谁的，回答就归谁。
    """
    ctx.ensure("records")
    with _traced(ctx, "record_import", "records", "import",
                 {"prompt_id": payload.prompt_id, "platform_code": payload.platform_code,
                  "answer_text": payload.answer_text, "citations": len(payload.citations or [])}) as box:
        prompt = ctx.db.get(m.Prompt, payload.prompt_id)
        if not prompt:
            raise HTTPException(404, "提问不存在（prompt_id 无效）")
        ctx.ensure_brand(prompt.brand_id)
        brand = ctx.db.get(m.Brand, prompt.brand_id)
        if not brand or brand.deleted_at is not None:
            raise HTTPException(404, "提问所属品牌不存在")
        text = (payload.answer_text or "").strip()
        if not text:
            raise HTTPException(422, "answer_text 不能为空")
        citations = []
        for c in (payload.citations or []):
            if not isinstance(c, dict):
                continue
            url = str(c.get("url") or "")[:1000]
            domain = str(c.get("domain") or "")
            if not domain and url:
                try:
                    from urllib.parse import urlparse
                    domain = urlparse(url).netloc
                except Exception:  # noqa: BLE001
                    domain = ""
            citations.append(collector.Citation(
                domain=domain[:200], url=url, title=str(c.get("title") or "")[:500]))
        collected_at = None
        if payload.collected_at:
            try:
                from datetime import datetime
                collected_at = datetime.fromisoformat(payload.collected_at.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                raise HTTPException(422, "collected_at 需为 ISO 时间，如 2026-11-03T10:00:00")
        raw = collector.RawAnswer(answer_text=text, citations=citations)
        rec = collector.write_answer(
            ctx.db, brand, prompt, raw,
            payload.platform_code or "manual",
            collected_at=collected_at,
            surface="mcp",
            extra={"run_id": f"mcp-{uuid.uuid4().hex[:12]}"},
        )
        # 归属跟随提问（query）创建人：query 是谁的，回答就归谁（write_answer 内已设置）
        ctx.db.commit()
        box["count"] = 1
        d = _record_row(rec)
        return d


class RecordUpdateIn(BaseModel):
    answer_text: Optional[str] = None
    answer_html: Optional[str] = None
    platform_code: Optional[str] = None
    collected_at: Optional[str] = None
    prompt_id: Optional[str] = None
    citations: Optional[Any] = None  # 传数组 = 整体替换引用信源；不传 = 保持不变
    # ---- 整条记录的其余字段均可直接操作（分享链接/截图/采集通道元数据） ----
    share_url: Optional[str] = None
    share_thumb: Optional[str] = None
    profile_id: Optional[str] = None
    login_state: Optional[str] = None
    region: Optional[str] = None
    proxy_id: Optional[str] = None
    model_version: Optional[str] = None
    surface: Optional[str] = None        # 采集通道：api | browser | demo | mcp | ""（历史数据）
    parser_version: Optional[str] = None  # 解析器版本（如 "1"）
    positive_rate: Optional[float] = None  # 正面情况百分率 0~100
    accuracy_rate: Optional[float] = None   # 准确百分率 0~100


class ShareCollectIn(BaseModel):
    answer_id: str = ""
    prompt_id: str = ""
    share_url: str = ""
    platform_code: str = ""


class RecordJudgementIn(BaseModel):
    judgement: Any


@mcp_router.put("/records/{answer_id}")
def update_record(answer_id: str, payload: RecordUpdateIn, ctx: McpContext = Depends(mcp_auth)):
    """更新一条回答记录（整条数据的所有字段均可操作，不按归属限制）。

    - answer_text：只更新正文，不重新打标；
    - citations：传数组即整体替换（[{domain,url,title}]）；不传保持不变；
    - platform_code / collected_at / prompt_id：可选修改（prompt 只能同品牌内迁移）；
    - share_url / share_thumb / answer_html / profile_id / login_state / region /
      proxy_id / model_version：整条记录的分享链接、截图与采集通道元数据字段，
      均可直接补填或修改。补填 share_url 后如需刷新缩略图，再调 share-shot 接口。
    """
    ctx.ensure("records")
    with _traced(ctx, "record_update", "records", "update", {"id": answer_id}) as box:
        rec = ctx.db.get(m.AnswerRecord, answer_id)
        if not rec:
            raise HTTPException(404, "回答记录不存在")
        ctx.ensure_brand(rec.brand_id)
        # 回答记录整条数据放开操作：有 records 模块权限的令牌即可改/删，不按归属限制
        brand = ctx.db.get(m.Brand, rec.brand_id)
        if not brand:
            raise HTTPException(404, "记录所属品牌不存在")

        # prompt 迁移（限同品牌）
        if payload.prompt_id and payload.prompt_id != rec.prompt_id:
            np = ctx.db.get(m.Prompt, payload.prompt_id)
            if not np or np.brand_id != rec.brand_id:
                raise HTTPException(422, "prompt_id 无效或与该记录不在同一品牌")
            rec.prompt_id = np.id
            rec.query_str = np.query_str
            box["prompt_id"] = np.id

        if payload.platform_code is not None:
            pc = (payload.platform_code or "manual").strip()[:50]
            if not pc:
                raise HTTPException(422, "platform_code 不能为空")
            rec.platform_code = pc

        if payload.collected_at:
            try:
                from datetime import datetime
                rec.collected_at = datetime.fromisoformat(
                    payload.collected_at.replace("Z", "+00:00")).replace(tzinfo=None)
            except ValueError:
                raise HTTPException(422, "collected_at 需为 ISO 时间，如 2026-11-03T10:00:00")

        # 整条记录的其余字段：分享链接 / 截图 / 采集通道元数据，直接按传入值更新
        _STR_FIELD_LIMITS = {"share_url": 1000, "share_thumb": 1000,
                             "profile_id": 64, "login_state": 16, "region": 32,
                             "proxy_id": 64, "model_version": 100,
                             "parser_version": 16}
        _old_share_url = (rec.share_url or "").strip()
        for _k, _lim in _STR_FIELD_LIMITS.items():
            _val = getattr(payload, _k, None)
            if _val is not None:
                setattr(rec, _k, str(_val).strip()[:_lim])
                box[_k] = str(_val).strip()[:50]
        # 分享链接变化后旧缩略图不再对应新回答；未同时传新图时清空。
        if (payload.share_url is not None
                and (rec.share_url or "").strip() != _old_share_url
                and payload.share_thumb is None):
            rec.share_thumb = ""
            _raw = dict(rec.raw) if isinstance(rec.raw, dict) else {}
            _raw.pop("share_thumb_source", None)
            rec.raw = _raw
        if payload.share_thumb is not None:
            _raw = dict(rec.raw) if isinstance(rec.raw, dict) else {}
            if (rec.share_thumb or "").strip():
                _raw["share_thumb_source"] = "manual"
            else:
                _raw.pop("share_thumb_source", None)
            rec.raw = _raw
        if payload.surface is not None:
            # 采集通道参与口径分离/节流/demo 过滤等逻辑，只允许已知取值
            _sf = str(payload.surface).strip().lower()
            if _sf not in ("", "api", "browser", "demo", "mcp"):
                raise HTTPException(422, "surface 仅允许：api / browser / demo / mcp 或空串（历史数据）")
            rec.surface = _sf
            box["surface"] = _sf
        if payload.answer_html is not None:
            rec.answer_html = str(payload.answer_html)
            box["answer_html"] = True

        if payload.answer_text is not None:
            text = (payload.answer_text or "").strip()
            if not text:
                raise HTTPException(422, "answer_text 不能为空（不要这条记录请直接删除）")
            rec.answer_text = text


        if payload.citations is not None:
            ctx.db.query(m.Citation).filter(m.Citation.answer_id == rec.id).delete()
            n_cite = 0
            for c in (payload.citations or []):
                if not isinstance(c, dict):
                    continue
                url = str(c.get("url") or "")[:1000]
                domain = str(c.get("domain") or "")
                if not domain and url:
                    try:
                        from urllib.parse import urlparse
                        domain = urlparse(url).netloc
                    except Exception:  # noqa: BLE001
                        domain = ""
                ctx.db.add(m.Citation(answer_id=rec.id, domain=domain[:200],
                                      url=url, title=str(c.get("title") or "")[:500]))
                n_cite += 1
            box["citations"] = n_cite

        for field in ("positive_rate", "accuracy_rate"):
            value = getattr(payload, field)
            if value is None:
                continue
            try:
                rate = round(float(value), 2)
            except (TypeError, ValueError):
                raise HTTPException(422, f"{field} 必须是 0~100 的数字")
            if rate < 0 or rate > 100:
                raise HTTPException(422, f"{field} 必须在 0~100 之间")
            setattr(rec, field, rate)
            box[field] = rate

        ctx.db.flush()
        box["count"] = 1
        d = _record_row(rec)
        d["citations"] = [
            _row(x) for x in ctx.db.query(m.Citation)
            .filter(m.Citation.answer_id == rec.id).all()
        ]
        return d


@mcp_router.put("/records/{answer_id}/judgement")
def update_record_judgement(answer_id: str, payload: RecordJudgementIn,
                            ctx: McpContext = Depends(mcp_auth)):
    """原子写入一条回答的 AI 判定结果及完整依据。"""
    ctx.ensure("records")
    with _traced(ctx, "record_judgement_update", "records", "judgement",
                 {"id": answer_id}) as box:
        rec = ctx.db.get(m.AnswerRecord, answer_id)
        if not rec:
            raise HTTPException(404, "回答记录不存在")
        ctx.ensure_brand(rec.brand_id)
        data = payload.judgement
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except ValueError:
                raise HTTPException(422, "judgement 必须是 JSON 对象")
        if not isinstance(data, dict):
            raise HTTPException(422, "judgement 必须是 JSON 对象")

        def rate_value(key: str):
            value = data.get(key)
            if value is None:
                return None
            try:
                rate = round(float(value), 2)
            except (TypeError, ValueError):
                raise HTTPException(422, f"{key} 必须是 0~100 的数字")
            if rate < 0 or rate > 100:
                raise HTTPException(422, f"{key} 必须在 0~100 之间")
            return rate

        judgement = dict(rec.ai_judgement or {})
        if "mention_rate" in data or "mentioned" in data:
            raw_mention = data.get("mention_rate", data.get("mentioned"))
            try:
                mention = float(raw_mention)
            except (TypeError, ValueError):
                raise HTTPException(422, "mention_rate 必须是 0 或 1")
            if mention not in (0, 1):
                raise HTTPException(422, "mention_rate 必须是 0 或 1")
            rec.mentioned = bool(int(mention))
            judgement["mention_rate"] = int(mention)

        if "rank" in data:
            try:
                rank = round(float(data.get("rank") or 0), 2)
            except (TypeError, ValueError):
                raise HTTPException(422, "rank 必须是数字")
            if rank < 0 or rank > 100:
                raise HTTPException(422, "rank 必须在 0~100 之间")
            rec.rank = rank
            judgement["rank"] = rank

        if "positive_rate" in data:
            rec.positive_rate = rate_value("positive_rate")
            judgement["positive_rate"] = rec.positive_rate
        if "accuracy_rate" in data:
            rec.accuracy_rate = rate_value("accuracy_rate")
            judgement["accuracy_rate"] = rec.accuracy_rate

        if "positive_reason" in data:
            judgement["positive_reason"] = str(data.get("positive_reason") or "")[:20000]
        if "negative_quotes" in data:
            value = data.get("negative_quotes")
            if value is None:
                value = []
            elif isinstance(value, str):
                value = [value]
            if not isinstance(value, list):
                raise HTTPException(422, "negative_quotes 必须是数组")
            judgement["negative_quotes"] = [
                str(x).strip()[:5000] for x in value if str(x).strip()
            ]
        if "accuracy_reason" in data:
            judgement["accuracy_reason"] = str(data.get("accuracy_reason") or "")[:20000]
        if "inaccurate_items" in data:
            value = data.get("inaccurate_items")
            if value is None:
                value = []
            if not isinstance(value, list):
                raise HTTPException(422, "inaccurate_items 必须是数组")
            items = []
            for item in value:
                if isinstance(item, str):
                    if item.strip():
                        items.append({"quote": item.strip()[:5000], "reason": ""})
                elif isinstance(item, dict):
                    quote = str(item.get("quote") or "").strip()
                    reason = str(item.get("reason") or "").strip()
                    if quote or reason:
                        items.append({"quote": quote[:5000], "reason": reason[:5000]})
            judgement["inaccurate_items"] = items

        judgement["judged_at"] = now_cn().isoformat()
        rec.ai_judgement = judgement
        ctx.db.commit()
        box["count"] = 1
        d = _record_row(rec)
        return {"ok": True, "record": d}


_PLATFORM_URL_TOKENS = (
    ("doubao", "doubao.com"), ("deepseek", "deepseek.com"),
    ("kimi", "kimi.com"), ("kimi", "moonshot.cn"),
    ("qwen", "qianwen.com"), ("qwen", "qianwen.my.cn"),
    ("qwen", "qwen.ai"), ("qwen", "tongyi.com"),
    ("yuanbao", "yuanbao.tencent.com"), ("yuanbao", "yb.tencent.com"),
)


def _platform_from_url(url: str) -> str:
    """按分享链接域名推断平台代码；识别不了返回空串。"""
    host = (urlparse(url).hostname or "").lower()
    for code, token in _PLATFORM_URL_TOKENS:
        if host == token or host.endswith("." + token):
            return code
    return ""


@mcp_router.post("/records/share-collect")
def collect_share_record(payload: ShareCollectIn, ctx: McpContext = Depends(mcp_auth)):
    """从公开分享页采集问答与信源、截整页图，并更新已有记录或新建记录。

    - answer_id 模式：处理后台已创建的占位记录；记录没有分享链接时立即终止。
      可附带 prompt_id，把记录确认归属到正确提问。
    - answer_id + share_url：用传入的新链接采集，成功后原子修正记录的分享链接和平台；
      新链接无效时返回 422，采集失败时数据库保持原状。
    - share_url + prompt_id 模式：新建记录；相同品牌和分享链接已存在时复用原记录。
    - 商品卡：分享页解析出的卡片与 Farm 共用同一落库服务，在事务提交前写入，
      返回值带 product_card_count / created / updated / linked；卡片失败不影响正文入库。
    - 权限边界：本接口只要求 records 模块权限。商品卡是所采集回答的派生产物，
      records 令牌允许间接写商品卡，不额外要求 products 权限（回归测试已固定该边界）。
    """
    ctx.ensure("records")

    with _traced(ctx, "record_share_collect", "records", "share_collect",
                 {"answer_id": payload.answer_id, "prompt_id": payload.prompt_id,
                  "share_url": payload.share_url}) as box:
        rec = None
        prompt = None
        mode = "existing_record" if payload.answer_id else "new_record"
        requested_url = (payload.share_url or "").strip()
        previous_share_url = ""
        share_url_updated = False
        if payload.answer_id:
            rec = ctx.db.get(m.AnswerRecord, payload.answer_id)
            if not rec:
                raise HTTPException(404, "回答记录不存在")
            old_share_url = (rec.share_url or "").strip()
            # 同时传 answer_id + share_url：新链接优先；旧链接只在未传新链接时使用。
            url = requested_url or old_share_url
            if not url:
                raise HTTPException(400, "share_url_missing：该回答记录没有分享链接，已终止")
            share_url_updated = bool(requested_url and requested_url != old_share_url)
            previous_share_url = old_share_url if share_url_updated else ""
            prompt_id = payload.prompt_id or (rec.prompt_id or "")
            if prompt_id:
                prompt = ctx.db.get(m.Prompt, prompt_id)
                if not prompt or prompt.brand_id != rec.brand_id:
                    raise HTTPException(422, "prompt_id 无效或与该记录不在同一品牌")
            brand = ctx.db.get(m.Brand, rec.brand_id)
            if not brand:
                raise HTTPException(404, "记录所属品牌不存在")
        else:
            url = requested_url
            prompt_id = (payload.prompt_id or "").strip()
            if not url:
                raise HTTPException(422, "answer_id 和 share_url 至少提供一个")
            if not prompt_id:
                raise HTTPException(422, "新建分享链接记录时必须提供 prompt_id")
            prompt = ctx.db.get(m.Prompt, prompt_id)
            if not prompt:
                raise HTTPException(404, "提问不存在（prompt_id 无效）")
            brand = ctx.db.get(m.Brand, prompt.brand_id)
            if not brand or brand.deleted_at is not None:
                raise HTTPException(404, "提问所属品牌不存在")
            rec = ctx.db.query(m.AnswerRecord).filter(
                m.AnswerRecord.brand_id == brand.id,
                m.AnswerRecord.share_url == url,
            ).order_by(m.AnswerRecord.collected_at.desc()).first()
            if rec:
                mode = "existing_share_url"

        if rec:
            ctx.ensure_brand(rec.brand_id)
        elif prompt:
            ctx.ensure_brand(prompt.brand_id)

        inferred_platform = _platform_from_url(url)
        explicit_platform = payload.platform_code.strip()
        if explicit_platform in ("manual", "share"):
            explicit_platform = ""
        from ..collector_http import _is_share_url
        if explicit_platform and inferred_platform and explicit_platform != inferred_platform:
            raise HTTPException(422, "platform_code 与传入的 share_url 平台不一致")
        if not _is_share_url(url, explicit_platform or inferred_platform):
            if payload.answer_id and requested_url:
                raise HTTPException(422, "传入的 share_url 不是可采集的公开地址")
            raise HTTPException(422, "分享链接不是可采集的公开地址")
        if explicit_platform:
            platform_code = explicit_platform
        elif payload.answer_id and not requested_url:
            # 只传 answer_id：保持原行为，仅在原平台为空/占位时才按旧链接推断。
            platform_code = rec.platform_code or ""
            if platform_code in ("", "manual", "share"):
                platform_code = inferred_platform or platform_code
        elif payload.answer_id:
            # 传了新链接：能识别就用新平台；识别不了才回退原平台。
            platform_code = inferred_platform or (rec.platform_code or "") or "share"
        else:
            platform_code = inferred_platform or "share"

        lock_key = rec.id if rec else f"share:{brand.id}:{url}"
        lock = lock_for(lock_key)
        if not lock.acquire(timeout=30):
            raise HTTPException(429, "该分享链接已有采集任务在执行，请稍后重试")
        tmp_name = f"share_collect_{uuid.uuid4().hex}.png"
        tmp_shot = SHOT_DIR / tmp_name
        diagnostics_tag = ""
        if (platform_code or "") == "qwen":
            diagnostics_tag = (
                rec.id if rec else (payload.answer_id or f"share-{uuid.uuid4().hex[:8]}")
            )
        try:
            shot = share_shot_capture(
                url, tmp_shot, platform_code=platform_code or "",
                diagnostics_tag=diagnostics_tag,
            )
        except Exception:
            tmp_shot.unlink(missing_ok=True)
            raise
        finally:
            lock.release()

        text = (shot.get("text") or "").strip()
        if len(text) < 50:
            tmp_shot.unlink(missing_ok=True)
            reason = shot.get("reason") or "未提取到有效问答正文"
            raise HTTPException(502, f"分享页采集失败：{reason}")

        stored_citation_count = (
            ctx.db.query(m.Citation).filter(m.Citation.answer_id == rec.id).count()
            if rec else 0
        )
        # 截图服务已做解析/解中转/过滤/去重；这里再做一次与全站一致的归一化兜底。
        citation_items = shot.get("citations") or []
        if not citation_items:
            # 兼容截图服务的异常分支：只有旧 links 时仍按原逻辑处理
            citation_items = [{"url": u, "title": ""} for u in (shot.get("links") or [])]
        citations = []
        seen = set()
        share_host = (urlparse(url).hostname or "").lower()
        for item in citation_items[:200]:
            raw_link = str((item or {}).get("url") or "").strip()
            key, host = collector.normalize_citation_url(
                raw_link, own_host=share_host, platform_code=platform_code)
            # 分享页自身 URL 不进入 citations（own_host 已过滤同域，这里再显式兜底）
            if not key or raw_link == url or key in seen:
                continue
            seen.add(key)
            title = str((item or {}).get("title") or "").strip()
            if not title or title.startswith(("http://", "https://")):
                title = host
            citations.append(collector.Citation(
                domain=host[:200], url=key[:1000], title=title[:500]))
            # 分享页采集保留全部去重信源；全局 MAX_CITATIONS 仅用于普通采集通道。
            if len(citations) >= 200:
                break

        citation_expected_count = shot.get("citation_expected_count")
        citation_extracted_count = len(citations)
        citation_status = shot.get("citation_status") or (
            "complete" if citations else "empty")
        citation_warning = shot.get("citation_warning") or ""
        # 截图服务异常分支只回传 links 时，按实际提取结果修正 empty。
        if citation_status == "empty" and citations:
            citation_status, citation_warning = "complete", ""
        if citation_status not in ("complete", "empty"):
            log.warning(
                "分享页信源提取不完整 url=%s status=%s expected=%s extracted=%s",
                url, citation_status, citation_expected_count,
                citation_extracted_count,
            )

        citations_replaced = False
        share_capture_meta = {
            "status": "success",
            "source": "manual",
            "attempt": 1,
            "adapter": platform_code or "share",
            "share_id": "",
            "errors": [],
            "citation_status": citation_status,
            "citation_expected_count": citation_expected_count,
            "citation_extracted_count": citation_extracted_count,
            "citation_extra_count": int(shot.get("citation_extra_count") or 0),
        }
        if rec is None:
            raw = collector.RawAnswer(
                answer_text=text, citations=citations, share_url=url,
                share_capture=share_capture_meta,
            )
            rec = collector.write_answer(
                ctx.db, brand, prompt, raw, platform_code or "share",
                surface="mcp", extra={"run_id": f"mcp-share-{uuid.uuid4().hex[:12]}"},
                is_complete=True,
            )
            citations_replaced = bool(citations)
        else:
            rec.answer_text = text
            rec.share_url = url
            rec.platform_code = platform_code or rec.platform_code or "share"
            rec.surface = "mcp"
            rec.is_complete = True
            if prompt is not None:
                rec.prompt_id = prompt.id
                rec.query_str = prompt.query_str
            rec.raw = dict(rec.raw or {}) | {
                "fetched_from_share": True,
                "collect_mode": "mcp",
                "share_capture": share_capture_meta,
            }
            # 信源只做增量升级：只有新提取数量更多时才整体替换，避免少量结果覆盖原列表。
            if should_replace_citations(len(citations), stored_citation_count):
                ctx.db.query(m.Citation).filter(m.Citation.answer_id == rec.id).delete()
                for c in citations:
                    ctx.db.add(m.Citation(
                        answer_id=rec.id, domain=c.domain, url=c.url, title=c.title,
                    ))
                citations_replaced = True

        # 商品卡：与 Farm 共用同一落库服务（合并语义 + SAVEPOINT 原子性）。
        # 卡片写失败不影响正文、信源和截图入库；返回值会带出失败原因。
        product_card_stats = {"total": 0, "created": 0, "updated": 0, "linked": 0}
        product_card_error = ""
        try:
            product_card_stats = product_card_service.write_product_cards(
                ctx.db, brand=brand, prompt=prompt, rec=rec,
                platform_code=platform_code or rec.platform_code or "share",
                cards=shot.get("product_cards") or [],
                source="mcp",
                owner_admin_id=ctx.admin.id,
                owner_admin_name=ctx.admin.username,
            )
        except Exception as exc:  # noqa: BLE001 卡片失败绝不影响正文/信源/截图入库
            product_card_error = str(exc)[:500]
            log.warning("MCP 分享链接商品卡写入失败 answer=%s: %s", rec.id, exc)

        screenshot_ok = bool(shot.get("ok"))
        if screenshot_ok:
            final_shot = SHOT_DIR / f"{rec.id}.png"
            final_shot.parent.mkdir(parents=True, exist_ok=True)
            try:
                tmp_shot.replace(final_shot)
            except Exception:
                tmp_shot.unlink(missing_ok=True)
                raise
            rec.share_thumb = f"{SHOT_URL_PREFIX}{rec.id}/share-shot.png"
        else:
            tmp_shot.unlink(missing_ok=True)
        rec.surface = "mcp"
        ctx.db.commit()
        box["count"] = 1
        d = _record_row(rec)
        d["citations"] = [
            _row(x) for x in ctx.db.query(m.Citation)
            .filter(m.Citation.answer_id == rec.id).all()
        ]
        return {
            "ok": True,
            "mode": mode,
            "share_url_updated": share_url_updated,
            "previous_share_url": previous_share_url,
            "record": d,
            "answer_chars": len(text),
            "citation_count": len(citations),
            "stored_citation_count": (
                len(citations) if citations_replaced else stored_citation_count
            ),
            "citations_replaced": citations_replaced,
            "citation_expected_count": citation_expected_count,
            "citation_extracted_count": citation_extracted_count,
            "citation_extra_count": int(shot.get("citation_extra_count") or 0),
            "citation_status": citation_status,
            "citation_warning": citation_warning,
            "citation_diagnostics": shot.get("diagnostics_dir") or "",
            "is_complete": bool(rec.is_complete),
            "screenshot_ok": screenshot_ok,
            "source_toggle_clicked": bool(shot.get("source_toggle_clicked")),
            "screenshot_error": "" if screenshot_ok else (shot.get("reason") or ""),
            # 商品卡落库统计（与 Farm 共用同一服务；失败时 count 为 0）
            "product_card_count": int(product_card_stats.get("total") or 0),
            "product_card_created": int(product_card_stats.get("created") or 0),
            "product_card_updated": int(product_card_stats.get("updated") or 0),
            "product_card_linked": int(product_card_stats.get("linked") or 0),
            "product_card_error": product_card_error,
        }


@mcp_router.delete("/records/{answer_id}")
def delete_record(answer_id: str, ctx: McpContext = Depends(mcp_auth)):
    """删除一条回答记录（有 records 模块权限的令牌即可操作，不按归属限制）。

    会一并删除该回答的引用信源与商品卡出现记录（P0-D）：
    共享商品卡保留并回填到剩余最新出现，独占商品卡才删除实体。
    与后台删除路径共用 ``product_card_service.detach_answers()``。
    """
    ctx.ensure("records")
    with _traced(ctx, "record_delete", "records", "delete", {"id": answer_id}) as box:
        rec = ctx.db.get(m.AnswerRecord, answer_id)
        if not rec:
            raise HTTPException(404, "回答记录不存在")
        ctx.ensure_brand(rec.brand_id)
        brand_id = rec.brand_id
        cite_n = ctx.db.query(m.Citation).filter(
            m.Citation.answer_id == answer_id).delete()
        # P0-D：与后台删除路径共用同一清理函数；只删本回答的出现记录，
        # 共享卡片回填到剩余最新出现，独占卡片才删除实体。
        card_stats = product_card_service.detach_answers(ctx.db, [answer_id])
        card_n = int(card_stats["deleted_cards"])
        ctx.db.delete(rec)
        ctx.db.flush()
        for _bid in card_stats["brand_ids"]:
            product_card_service.sync_stores(ctx.db, _bid)
        # 级联删除本地截图/分享页快照（分享页截图 / 对话长图 / 本地复刻），失败不影响记录删除
        try:
            for _img in (SHOT_DIR / f"{answer_id}.png", SHOT_DIR / f"answer_{answer_id}.png"):
                _img.unlink(missing_ok=True)
            from ..share_snapshot import snapshot_dir
            shutil.rmtree(snapshot_dir(answer_id), ignore_errors=True)
        except Exception as exc:  # noqa: BLE001
            log.warning("级联删除记录截图失败 id=%s: %s", answer_id, exc)
        box["count"] = 1
        return {"ok": True, "id": answer_id,
                "removed": {
                    "citations": cite_n,
                    "product_cards": card_n,
                    "product_cards_relinked": int(card_stats["relinked_cards"]),
                    "product_card_links": int(card_stats["removed_links"]),
                }}


@mcp_router.post("/records/{answer_id}/share-shot")
def mcp_capture_share_shot(answer_id: str, ctx: McpContext = Depends(mcp_auth)):
    """为分享链接回答重新生成整页截图（约 10~25 秒，接口同步阻塞，客户端超时建议 ≥60 秒）。"""
    ctx.ensure("records")
    params = {"id": answer_id}
    with _traced(ctx, "record_share_shot", "records", "share_shot", params) as box:
        rec = ctx.db.get(m.AnswerRecord, answer_id)
        if not rec:
            raise HTTPException(404, "回答记录不存在")
        ctx.ensure_brand(rec.brand_id)
        if not (rec.share_url or "").strip():
            raise HTTPException(400, "该记录没有分享链接")
        lock = lock_for(answer_id)  # 同一记录并发重截：排队等待，避免双开浏览器互相覆盖
        if not lock.acquire(timeout=30):
            raise HTTPException(429, "该记录已有截图任务在执行，请稍后再试")
        t0 = time.time()
        try:
            r = share_shot_capture(rec.share_url.strip(), SHOT_DIR / f"{answer_id}.png",
                                  platform_code=rec.platform_code or "")
        finally:
            lock.release()
        params["bytes"] = r["bytes"]
        params["text_len"] = r["text_len"]
        if not r["ok"]:
            # 失败时公共模块不写目标文件：原图与 share_thumb 保持不变
            raise HTTPException(502, f"截图失败：{r['reason']}（已有截图不受影响）")
        rec.share_thumb = f"{SHOT_URL_PREFIX}{answer_id}/share-shot.png"
        box["count"] = 1
        ctx.db.commit()
        return {"ok": True, "answer_id": answer_id, "share_thumb": rec.share_thumb,
                "image_url": f"/api/mcp/records/{answer_id}/share-shot.png",
                "bytes": r["bytes"], "text_len": r["text_len"],
                "elapsed_ms": int((time.time() - t0) * 1000), "full_page": True}


@mcp_router.get("/records/{answer_id}/share-shot.png")
def mcp_share_shot_image(answer_id: str, ctx: McpContext = Depends(mcp_auth)):
    """按 MCP 令牌下发分享页截图（Agent/脚本用 Bearer 头拉取；前端 <img> 仍走 admin 路由）。"""
    ctx.ensure("records")
    rec = ctx.db.get(m.AnswerRecord, answer_id)
    # share_thumb 必须恰好指向本记录的下发路径，防止借接口越权读任意文件
    if not rec or (rec.share_thumb or "") != f"{SHOT_URL_PREFIX}{answer_id}/share-shot.png":
        raise HTTPException(404, "截图不存在或尚未生成")
    ctx.ensure_brand(rec.brand_id)
    ctx.ensure_write(rec)  # 仅本人或超管可读
    f = (SHOT_DIR / f"{answer_id}.png").resolve()
    if f.parent != SHOT_DIR.resolve() or not f.is_file():
        raise HTTPException(404, "截图文件不存在")
    return FileResponse(f, media_type="image/png", headers={"Cache-Control": "no-store"})


# ------------------------------- 商品卡 / 商品GEO -------------------------------
# 对应后台「商品 GEO」栏目（权限 key = products）：商品卡快照 + 商品 + 店铺三层。
# 口径沿用 api.product_flow 的原则：商品卡是快照，不算"触发率""不含商品卡数"。
_CARD_TYPES = ("own", "competitor")
_CARD_TYPE_LABELS = {"own": "本品牌商品卡", "competitor": "竞品商品卡"}


class ProductCardIn(BaseModel):
    brand_id: str
    product_name: str
    card_type: str = "own"
    brand_name: str = ""
    shop_name: str = ""
    price: float = 0
    position: int = 1
    exposure_count: int = 0
    platform_code: str = "doubao"
    prompt_id: str = ""
    group_id: str = ""
    answer_id: str = ""
    product_id: str = ""
    # 平台商品卡原始字段（抖音 render_ecom_card_widget）
    pid: str = ""
    sku_id: str = ""
    shop_id: str = ""
    image_url: str = ""
    product_url: str = ""
    raw: dict = {}
    price_label: str = ""
    sales_text: str = ""
    promo_tags: str = ""
    shop_label: str = ""
    sku_detail: str = ""
    coupon_text: str = ""
    widget: str = ""


class ProductCardPatch(BaseModel):
    product_name: Optional[str] = None
    card_type: Optional[str] = None
    brand_name: Optional[str] = None
    shop_name: Optional[str] = None
    price: Optional[float] = None
    position: Optional[int] = None
    exposure_count: Optional[int] = None
    platform_code: Optional[str] = None
    prompt_id: Optional[str] = None
    group_id: Optional[str] = None
    answer_id: Optional[str] = None
    product_id: Optional[str] = None
    pid: Optional[str] = None
    sku_id: Optional[str] = None
    shop_id: Optional[str] = None
    image_url: Optional[str] = None
    product_url: Optional[str] = None
    raw: Optional[dict] = None
    price_label: Optional[str] = None
    sales_text: Optional[str] = None
    promo_tags: Optional[str] = None
    shop_label: Optional[str] = None
    sku_detail: Optional[str] = None
    coupon_text: Optional[str] = None
    widget: Optional[str] = None


class ProductCardImportIn(BaseModel):
    brand_id: str
    cards: list[dict] = []
    platform_code: str = "doubao"
    prompt_id: str = ""
    answer_id: str = ""
    replace: bool = False


def _check_card_type(value: str) -> str:
    v = (value or "").strip()
    if v not in _CARD_TYPES:
        raise HTTPException(422, "card_type 仅支持 own（本品牌）/ competitor（竞品）")
    return v


def _resolve_card_scope(
    ctx: McpContext, brand_id: str, prompt_id: str = "", group_id: str = "", answer_id: str = ""
) -> tuple[str, str, str]:
    """把 prompt_id / answer_id 归位到同一条链路上，返回 (prompt_id, group_id, answer_id)。"""
    if answer_id:
        rec = ctx.db.get(m.AnswerRecord, answer_id)
        if not rec:
            raise HTTPException(404, f"回答记录不存在：{answer_id}")
        if rec.brand_id != brand_id:
            raise HTTPException(422, "回答记录不属于该品牌")
        prompt_id = prompt_id or (rec.prompt_id or "")
    if prompt_id:
        prompt = ctx.db.get(m.Prompt, prompt_id)
        if not prompt:
            raise HTTPException(404, f"提问不存在：{prompt_id}")
        if prompt.brand_id != brand_id:
            raise HTTPException(422, "提问不属于该品牌")
        group_id = group_id or (prompt.group_id or "")
    if group_id and not prompt_id:
        group = ctx.db.get(m.PromptGroup, group_id)
        if not group or group.brand_id != brand_id:
            raise HTTPException(404, f"提问分组不存在或不属于该品牌：{group_id}")
    return prompt_id, group_id, answer_id


def _card_rows(ctx: McpContext, cards: list) -> list[dict]:
    """商品卡行 + 提问/分组可读名（批量取，避免逐行查库）。"""
    prompt_ids = {c.prompt_id for c in cards if c.prompt_id}
    group_ids = {c.group_id for c in cards if c.group_id}
    prompts = {}
    if prompt_ids:
        for p in ctx.db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids)).all():
            prompts[p.id] = p
    groups = {}
    if group_ids:
        for g in ctx.db.query(m.PromptGroup).filter(m.PromptGroup.id.in_(group_ids)).all():
            groups[g.id] = g
    rows = []
    for c in cards:
        d = _row(c)
        d["card_type_label"] = _CARD_TYPE_LABELS.get(c.card_type or "", c.card_type or "")
        prompt = prompts.get(c.prompt_id or "")
        d["prompt_query"] = prompt.query_str if prompt else ""
        group = groups.get(c.group_id or "")
        d["group_name"] = group.title_name if group else ""
        rows.append(d)
    return rows


@mcp_router.get("/product-cards/stats")
def product_card_stats(
    brand_id: str,
    start: str = "",
    end: str = "",
    top: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    """商品卡快照统计（商品 GEO 漏斗的商品卡层）：分组分布、本品牌/竞品占比、商品与店铺榜。

    统计口径：商品卡是"当前时点的快照"，exposure_count = 该卡覆盖的提问数。
    回答运行层（runs_*）按时间窗内的 answer_records 逐条判定有没有挂卡，
    因此可以输出「不含商品卡」这类需要逐条回答粒度的指标：
    - runs_total：窗口内采集的回答数（按 collected_at 过滤）
    - runs_with_card / runs_own_card / runs_competitor_only：挂了卡 / 挂了本品牌卡 / 只挂竞品卡
    - runs_without_card + no_card_rate：未出卡的回答数与占比（对齐企点「不含商品卡」）
    注意：卡片与回答的关联以 answer_id 为准且不按时间过滤（卡是快照），
    回答按窗口过滤；两者窗口语义不同，交叉使用时不要混算趋势。
    start/end 为 YYYY-MM-DD。
    """
    ctx.ensure("products")
    with _traced(ctx, "product_card_stats", "products", "stats",
                 {"brand_id": brand_id, "start": start, "end": end}) as box:
        _brand_check(ctx.db, brand_id)
        query = ctx.db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id)
        if start:
            try:
                from datetime import datetime
                query = query.filter(m.ProductCard.created_at >= datetime.strptime(start, "%Y-%m-%d"))
            except ValueError:
                raise HTTPException(422, "start 需为 YYYY-MM-DD")
        if end:
            try:
                from datetime import datetime
                query = query.filter(
                    m.ProductCard.created_at < datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1))
            except ValueError:
                raise HTTPException(422, "end 需为 YYYY-MM-DD")
        cards = query.all()
        top = max(1, min(int(top or 20), 100))

        own = [c for c in cards if c.card_type == "own"]
        other = [c for c in cards if c.card_type != "own"]
        own_exp = sum(c.exposure_count or 0 for c in own)
        other_exp = sum(c.exposure_count or 0 for c in other)
        positions = [c.position for c in cards if c.position]

        # ---- 回答运行层：窗口内每次采集回答是否挂了卡（支撑「不含商品卡」口径）----
        from datetime import datetime as _dt
        try:
            start_dt = _dt.strptime(start, "%Y-%m-%d") if start else None
            end_dt = (_dt.strptime(end, "%Y-%m-%d") + timedelta(days=1)) if end else None
        except ValueError:
            raise HTTPException(422, "start/end 需为 YYYY-MM-DD")
        run_rows = (
            ctx.db.query(m.AnswerRecord.id, m.Prompt.group_id)
            .outerjoin(m.Prompt, m.AnswerRecord.prompt_id == m.Prompt.id)
            .filter(m.AnswerRecord.brand_id == brand_id)
        )
        if start_dt:
            run_rows = run_rows.filter(m.AnswerRecord.collected_at >= start_dt)
        if end_dt:
            run_rows = run_rows.filter(m.AnswerRecord.collected_at < end_dt)
        run_rows = run_rows.all()  # [(answer_id, prompt_group_id), ...]
        # 挂卡判定用全量出现记录（卡是快照，不按窗口），避免"卡晚于窗口"时漏判。
        # product_cards.answer_id 只保留最新一次出现，历史回答的归属在
        # product_card_answers 里；迁移前写入、没有出现记录的卡回退到 answer_id。
        # 与后台 /api/product-cards、/api/products/flow 共用同一口径（P0-A）。
        answers_own = product_card_service.linked_answer_ids(
            ctx.db, brand_id, own_only=True)
        answers_any = product_card_service.linked_answer_ids(ctx.db, brand_id)
        appeared_ids = product_card_service.appeared_card_ids(ctx.db, brand_id)
        appearance_groups: dict[str, set[str]] = {}
        for cid, gid in (
            ctx.db.query(m.ProductCardAnswer.card_id, m.ProductCardAnswer.group_id)
            .join(m.ProductCard, m.ProductCardAnswer.card_id == m.ProductCard.id)
            .filter(m.ProductCard.brand_id == brand_id,
                    m.ProductCardAnswer.group_id.isnot(None))
            .all()
        ):
            if cid and gid:
                appearance_groups.setdefault(gid, set()).add(cid)
        ans_group = {aid: gid for aid, gid in (
            ctx.db.query(m.AnswerRecord.id, m.Prompt.group_id)
            .join(m.Prompt, m.AnswerRecord.prompt_id == m.Prompt.id)
            .filter(m.AnswerRecord.id.in_(answers_any or ["-"]))
            .all()
        )}
        runs_total = len(run_rows)
        runs_with_card = sum(1 for rid, _ in run_rows if rid in answers_any)
        runs_own_card = sum(1 for rid, _ in run_rows if rid in answers_own)
        runs_competitor_only = runs_with_card - runs_own_card
        runs_without_card = max(0, runs_total - runs_with_card)

        groups = ctx.db.query(m.PromptGroup).filter(m.PromptGroup.brand_id == brand_id).all()
        group_rows = []
        for g in groups:
            # 分组卡数按出现记录归组；无出现记录的历史卡才回退到实体 group_id。
            gcard_ids = set(appearance_groups.get(g.id, set())) | {
                c.id for c in cards
                if c.id not in appeared_ids and c.group_id == g.id
            }
            gcards = [c for c in cards if c.id in gcard_ids]
            grows = [rid for rid, gid in run_rows if gid == g.id]
            g_with = sum(1 for rid in grows if ans_group.get(rid) == g.id)
            group_rows.append({
                "id": g.id,
                "name": g.title_name,
                "prompt_count": ctx.db.query(m.Prompt).filter(m.Prompt.group_id == g.id).count(),
                "card_count": len(gcards),
                "own_count": sum(1 for c in gcards if c.card_type == "own"),
                "exposure": sum(c.exposure_count or 0 for c in gcards),
                # 回答运行层（同窗口）：该分组跑了多少次、其中出卡/不出卡
                "runs_total": len(grows),
                "runs_with_card": g_with,
                "runs_without_card": max(0, len(grows) - g_with),
            })
        group_rows.sort(key=lambda x: x["exposure"], reverse=True)

        def _prod(c):
            return {
                "product_name": c.product_name,
                "brand_name": c.brand_name,
                "shop_name": c.shop_name,
                "price": c.price,
                "position": c.position,
                "card_type": c.card_type,
                "exposure": c.exposure_count or 0,
                "pid": c.pid or "",
                "sku_id": c.sku_id or "",
                "shop_id": c.shop_id or "",
                "image_url": c.image_url or "",
                "price_label": c.price_label or "",
                "sales_text": c.sales_text or "",
                "promo_tags": c.promo_tags or "",
                "shop_label": c.shop_label or "",
                "coupon_text": c.coupon_text or "",
            }

        stores = (
            ctx.db.query(m.Store)
            .filter(m.Store.brand_id == brand_id)
            .order_by(m.Store.exposure_count.desc())
            .all()
        )

        # ---- 商品层：卡片按 平台+pid 聚合成商品实体（漏斗"商品"层）----
        def _entities(cards_):
            ent: dict = {}
            for x in cards_:
                key = (
                    f"{x.platform_code or ''}:{x.pid}"
                    if x.pid
                    else f"name:{(x.product_name or '').strip()}|{(x.brand_name or '').strip()}"
                )
                e = ent.get(key)
                if e is None:
                    e = ent[key] = {
                        "name": x.product_name,
                        "brand_name": x.brand_name or "",
                        "pid": x.pid or "",
                        "platform": x.platform_code or "doubao",
                        "image_url": x.image_url or "",
                        "sales_text": x.sales_text or "",
                        "price": 0,
                        "price_label": "",
                        "shops": [],
                        "exposure": 0,
                        "card_count": 0,
                        "card_type": "competitor",
                    }
                e["exposure"] += x.exposure_count or 0
                e["card_count"] += 1
                if x.card_type == "own":
                    e["card_type"] = "own"
                if (x.price or 0) > 0 and (not e["price"] or (x.price or 0) < e["price"]):
                    e["price"] = x.price
                    e["price_label"] = x.price_label or ""
                e["image_url"] = e["image_url"] or (x.image_url or "")
                e["sales_text"] = e["sales_text"] or (x.sales_text or "")
                sn = (x.shop_name or "").strip()
                if sn and sn not in [s["name"] for s in e["shops"]]:
                    e["shops"].append({"name": sn, "label": x.shop_label or ""})
            out = list(ent.values())
            out.sort(key=lambda e: e["exposure"], reverse=True)
            return out

        entities = _entities(cards)
        observations = sorted({c.created_at for c in cards if c.created_at})
        priced = [c for c in cards if (c.price or 0) > 0]
        box["count"] = len(cards)
        return {
            "summary": {
                "card_count": len(cards),
                "own_count": len(own),
                "competitor_count": len(other),
                "own_exposure": own_exp,
                "competitor_exposure": other_exp,
                "own_share": round(own_exp / (own_exp + other_exp) * 100, 2) if (own_exp + other_exp) else 0,
                "avg_position": round(sum(positions) / len(positions), 2) if positions else 0,
                "reach_stores": sum(1 for s in stores if (s.exposure_count or 0) > 0),
                # linked = 卡片实体有关联回答（出现记录或最新 answer_id）
                "linked_count": sum(
                    1 for c in cards if c.answer_id or c.id in appeared_ids),
                "unlinked_count": sum(
                    1 for c in cards if not (c.answer_id or c.id in appeared_ids)),
                "snapshot_at": observations[-1].isoformat() if observations else None,
                # 回答运行层：窗口内逐条回答判定是否出卡（「不含商品卡」对齐企点商品GEO 漏斗）
                "runs_total": runs_total,
                "runs_with_card": runs_with_card,
                "runs_own_card": runs_own_card,
                "runs_competitor_only": runs_competitor_only,
                "runs_without_card": runs_without_card,
                "no_card_rate": round(runs_without_card / runs_total * 100, 2) if runs_total else 0,
                # 卡片质量口径：能不能沉淀成可复用的商品实体
                "avg_price": round(sum(c.price or 0 for c in priced) / len(priced), 2) if priced else 0,
                "priced_count": len(priced),
                "coupon_count": sum(1 for c in cards if (c.promo_tags or "") or (c.coupon_text or "")),
                "image_count": sum(1 for c in cards if c.image_url),
                "product_count": len({(c.platform_code, c.pid) for c in cards if c.pid})
                + sum(1 for c in cards if not c.pid),
                "stored_count": sum(1 for c in cards if c.shop_id),
            },
            "card_types": [
                {"type": "own", "name": "本品牌商品卡", "count": len(own), "exposure": own_exp},
                {"type": "competitor", "name": "竞品商品卡", "count": len(other), "exposure": other_exp},
            ],
            # 回答运行层漏斗：每次采集回答 → 出本品牌卡 / 只出竞品卡 / 不含商品卡
            "answer_runs": {
                "total": runs_total,
                "with_card": runs_with_card,
                "own_card": runs_own_card,
                "competitor_only": runs_competitor_only,
                "without_card": runs_without_card,
                "no_card_rate": round(runs_without_card / runs_total * 100, 2) if runs_total else 0,
            },
            "groups": group_rows,
            # 商品层：商品实体（按商品ID聚合，漏斗 提问→商品卡→商品→店铺 的"商品"）
            "product_entities": entities,
            "products": sorted((_prod(c) for c in cards), key=lambda x: x["exposure"], reverse=True)[:top],
            "competitor_products": sorted(
                (_prod(c) for c in other), key=lambda x: x["exposure"], reverse=True)[:top],
            "stores": [{"name": s.name, "platform": s.platform, "exposure": s.exposure_count or 0}
                       for s in stores[:top]],
        }


@mcp_router.get("/product-cards")
def list_product_cards(
    brand_id: str = "",
    prompt_id: str = "",
    group_id: str = "",
    answer_id: str = "",
    platform: str = "",
    card_type: str = "",
    q: str = "",
    start: str = "",
    end: str = "",
    owner: str = "",
    page: int = 1,
    page_size: int = 20,
    ctx: McpContext = Depends(mcp_auth),
):
    """分页查询商品卡快照。

    可按提问/分组/回答/平台/卡片类型过滤；q 模糊匹配商品名、卡上品牌名、店铺名；
    start/end 为 YYYY-MM-DD，按商品卡 created_at 过滤；owner=mine 只看自己写入的。
    card_type: own（本品牌）/ competitor（竞品）。
    """
    ctx.ensure("products")
    with _traced(ctx, "product_card_list", "products", "list",
                 {"brand_id": brand_id, "prompt_id": prompt_id, "group_id": group_id,
                  "card_type": card_type, "q": q, "page": page}) as box:
        if brand_id:
            _brand_check(ctx.db, brand_id)
        query = ctx.scope_brand_query(ctx.db.query(m.ProductCard), m.ProductCard.brand_id)
        if brand_id:
            query = query.filter(m.ProductCard.brand_id == brand_id)
        if prompt_id:
            query = query.filter(or_(
                m.ProductCard.prompt_id == prompt_id,
                m.ProductCard.id.in_(
                    select(m.ProductCardAnswer.card_id)
                    .where(m.ProductCardAnswer.prompt_id == prompt_id)),
            ))
        if group_id:
            query = query.filter(or_(
                m.ProductCard.group_id == group_id,
                m.ProductCard.id.in_(
                    select(m.ProductCardAnswer.card_id)
                    .where(m.ProductCardAnswer.group_id == group_id)),
            ))
        if answer_id:
            # 卡片实体只存最新回答；按历史回答查询要回落到出现记录表
            query = query.filter(or_(
                m.ProductCard.answer_id == answer_id,
                m.ProductCard.id.in_(
                    select(m.ProductCardAnswer.card_id)
                    .where(m.ProductCardAnswer.answer_id == answer_id)),
            ))
        if platform:
            query = query.filter(m.ProductCard.platform_code == platform)
        if card_type:
            query = query.filter(m.ProductCard.card_type == _check_card_type(card_type))
        if q:
            like = f"%{q.strip()}%"
            query = query.filter(or_(
                m.ProductCard.product_name.like(like),
                m.ProductCard.brand_name.like(like),
                m.ProductCard.shop_name.like(like),
            ))
        if start:
            try:
                from datetime import datetime
                query = query.filter(m.ProductCard.created_at >= datetime.strptime(start, "%Y-%m-%d"))
            except ValueError:
                raise HTTPException(422, "start 需为 YYYY-MM-DD")
        if end:
            try:
                from datetime import datetime
                query = query.filter(
                    m.ProductCard.created_at < datetime.strptime(end, "%Y-%m-%d") + timedelta(days=1))
            except ValueError:
                raise HTTPException(422, "end 需为 YYYY-MM-DD")
        if (owner or "").lower() in ("mine", "self"):
            query = query.filter(m.ProductCard.owner_admin_id == ctx.admin.id)
        elif (owner or "").lower() in ("0", "none", "system"):
            query = query.filter(m.ProductCard.owner_admin_id == 0)
        items, total, page, page_size = _paginate(
            query.order_by(m.ProductCard.exposure_count.desc(), m.ProductCard.position.asc()),
            page, page_size)
        rows = _card_rows(ctx, items)
        if answer_id:
            # 按历史回答查询时，用出现记录还原当时的归属/位置，
            # 不能把卡片实体当前（最新）的 answer_id 返回给调用方。
            seen = {
                card_id: (aid, pid, gid, pos)
                for card_id, aid, pid, gid, pos in (
                    ctx.db.query(
                        m.ProductCardAnswer.card_id,
                        m.ProductCardAnswer.answer_id,
                        m.ProductCardAnswer.prompt_id,
                        m.ProductCardAnswer.group_id,
                        m.ProductCardAnswer.position,
                    ).filter(m.ProductCardAnswer.answer_id == answer_id).all()
                )
            }
            for row in rows:
                if row["id"] in seen:
                    row["answer_id"] = seen[row["id"]][0]
                    row["prompt_id"] = seen[row["id"]][1]
                    row["group_id"] = seen[row["id"]][2]
                    row["position"] = seen[row["id"]][3]
        box["count"] = len(rows)
        return _paged(rows, total, page, page_size)


@mcp_router.get("/product-cards/{card_id}")
def get_product_card(card_id: str, ctx: McpContext = Depends(mcp_auth)):
    """按 ID 读取一张商品卡（含所属提问、分组、回答记录摘要）。"""
    ctx.ensure("products")
    with _traced(ctx, "product_card_get", "products", "get", {"id": card_id}) as box:
        card = ctx.db.get(m.ProductCard, card_id)
        if not card:
            raise HTTPException(404, "商品卡不存在")
        ctx.ensure_brand(card.brand_id)
        d = _card_rows(ctx, [card])[0]
        rec = ctx.db.get(m.AnswerRecord, card.answer_id) if card.answer_id else None
        d["answer"] = (
            {"id": rec.id, "platform_code": rec.platform_code,
             "collected_at": rec.collected_at.isoformat() if rec.collected_at else None,
             "answer_excerpt": (rec.answer_text or "")[:300]}
            if rec else None
        )
        box["count"] = 1
        return d


@mcp_router.post("/product-cards")
def create_product_card(payload: ProductCardIn, ctx: McpContext = Depends(mcp_auth)):
    """新建一张商品卡（归属当前令牌管理员）。

    brand_id 是"谁的商品 GEO 在看这张卡"；card_type=own 表示本品牌卡，competitor 表示竞品卡。
    product_name 必填；shop_name 会用于店铺层聚合（不存在时自动补建店铺）。
    """
    ctx.ensure("products")
    with _traced(ctx, "product_card_create", "products", "create",
                 payload.model_dump(exclude={"answer_id"})) as box:
        _brand_check(ctx.db, payload.brand_id)
        name = (payload.product_name or "").strip()
        if not name:
            raise HTTPException(422, "product_name 不能为空")
        card_type = _check_card_type(payload.card_type)
        prompt_id, group_id, answer_id = _resolve_card_scope(
            ctx, payload.brand_id, payload.prompt_id, payload.group_id, payload.answer_id)
        if payload.product_id:
            prod = ctx.db.get(m.Product, payload.product_id)
            if not prod or prod.brand_id != payload.brand_id:
                raise HTTPException(404, "商品不存在或不属于该品牌")
        now = now_cn()
        card = m.ProductCard(
            id=f"PC-{_new_id()[-12:]}",
            brand_id=payload.brand_id,
            answer_id=answer_id or None,
            platform_code=payload.platform_code or "doubao",
            product_id=payload.product_id or None,
            product_name=name[:300],
            brand_name=(payload.brand_name or "").strip()[:200],
            shop_name=(payload.shop_name or "").strip()[:200],
            price=float(payload.price or 0),
            position=max(1, int(payload.position or 1)),
            card_type=card_type,
            exposure_count=max(0, int(payload.exposure_count or 0)),
            pid=(payload.pid or "").strip()[:64],
            sku_id=(payload.sku_id or "").strip()[:64],
            shop_id=(payload.shop_id or "").strip()[:64],
            image_url=(payload.image_url or "").strip()[:512],
            product_url=(payload.product_url or "").strip()[:1000],
            raw=payload.raw or {},
            price_label=(payload.price_label or "").strip()[:32],
            sales_text=(payload.sales_text or "").strip()[:64],
            promo_tags=(payload.promo_tags or "").strip()[:512],
            shop_label=(payload.shop_label or "").strip()[:64],
            sku_detail=(payload.sku_detail or "").strip()[:255],
            coupon_text=(payload.coupon_text or "").strip()[:255],
            widget=(payload.widget or "").strip()[:64],
            prompt_id=prompt_id or None,
            group_id=group_id or None,
            first_seen_at=now,
            last_seen_at=now,
            created_at=now,
            source="mcp",
            owner_admin_id=ctx.admin.id,
            owner_admin_name=ctx.admin.username,
        )
        ctx.db.add(card)
        ctx.db.flush()
        product_card_service.sync_stores(ctx.db, payload.brand_id)
        ctx.db.commit()
        box["count"] = 1
        return _card_rows(ctx, [card])[0]


@mcp_router.put("/product-cards/{card_id}")
def update_product_card(card_id: str, payload: ProductCardPatch, ctx: McpContext = Depends(mcp_auth)):
    """局部更新商品卡：只改传入字段。card_type 仅 own/competitor；price/position/exposure_count 不能为负。"""
    ctx.ensure("products")
    with _traced(ctx, "product_card_update", "products", "update",
                 {"id": card_id, **payload.model_dump(exclude_none=True)}) as box:
        card = ctx.db.get(m.ProductCard, card_id)
        if not card:
            raise HTTPException(404, "商品卡不存在")
        ctx.ensure_brand(card.brand_id)
        ctx.ensure_write(card)
        changed = payload.model_dump(exclude_none=True)
        if not changed:
            raise HTTPException(422, "没有需要更新的字段")
        if "card_type" in changed:
            changed["card_type"] = _check_card_type(changed["card_type"])
        if "product_name" in changed:
            name = str(changed["product_name"] or "").strip()
            if not name:
                raise HTTPException(422, "product_name 不能为空")
            changed["product_name"] = name[:300]
        for key in ("brand_name", "shop_name"):
            if key in changed:
                changed[key] = str(changed[key] or "").strip()[:200]
        # 平台商品卡原始字段：统一去空白并按列宽截断
        for key, width in (("pid", 64), ("sku_id", 64), ("shop_id", 64), ("image_url", 512),
                           ("product_url", 1000),
                           ("price_label", 32), ("sales_text", 64), ("promo_tags", 512),
                           ("shop_label", 64), ("sku_detail", 255), ("coupon_text", 255),
                           ("widget", 64)):
            if key in changed:
                changed[key] = str(changed[key] or "").strip()[:width]
        if "price" in changed:
            if float(changed["price"]) < 0:
                raise HTTPException(422, "price 不能为负")
            changed["price"] = float(changed["price"])
        if "position" in changed:
            changed["position"] = max(1, int(changed["position"]))
        if "exposure_count" in changed:
            if int(changed["exposure_count"]) < 0:
                raise HTTPException(422, "exposure_count 不能为负")
            changed["exposure_count"] = int(changed["exposure_count"])
        if "product_id" in changed and changed["product_id"]:
            prod = ctx.db.get(m.Product, changed["product_id"])
            if not prod or prod.brand_id != card.brand_id:
                raise HTTPException(404, "商品不存在或不属于该品牌")
        # 改归属链路时同步 prompt_id / group_id
        if any(k in changed for k in ("prompt_id", "group_id", "answer_id")):
            prompt_id, group_id, answer_id = _resolve_card_scope(
                ctx, card.brand_id,
                changed.get("prompt_id") or "", changed.get("group_id") or "",
                changed.get("answer_id") or "")
            changed["prompt_id"] = prompt_id or None
            changed["group_id"] = group_id or None
            changed["answer_id"] = answer_id or None
        for k, v in changed.items():
            setattr(card, k, v)
        card.updated_at = now_cn()
        ctx.db.flush()
        product_card_service.sync_stores(ctx.db, card.brand_id)
        ctx.db.commit()
        box["count"] = 1
        return _card_rows(ctx, [card])[0]


@mcp_router.delete("/product-cards/{card_id}")
def delete_product_card(card_id: str, ctx: McpContext = Depends(mcp_auth)):
    """删除商品卡（仅本人或超级管理员；删除前请与用户确认）。"""
    ctx.ensure("products")
    with _traced(ctx, "product_card_delete", "products", "delete",
                 {"id": card_id}) as box:
        card = ctx.db.get(m.ProductCard, card_id)
        if not card:
            raise HTTPException(404, "商品卡不存在")
        ctx.ensure_brand(card.brand_id)
        ctx.ensure_write(card)
        brand_id, name = card.brand_id, card.product_name
        # P0-D：显式删除出现记录，不依赖 MySQL CASCADE，SQLite 也不留孤立行
        ctx.db.query(m.ProductCardAnswer).filter(
            m.ProductCardAnswer.card_id == card_id
        ).delete(synchronize_session=False)
        ctx.db.delete(card)
        ctx.db.flush()
        product_card_service.sync_stores(ctx.db, brand_id)
        ctx.db.commit()
        box["count"] = 1
        return {"ok": True, "id": card_id, "product_name": name}


@mcp_router.post("/product-cards/import")
def import_product_cards(payload: ProductCardImportIn, ctx: McpContext = Depends(mcp_auth)):
    """批量导入一组商品卡（一次 1~100 张），用于把一条 AI 回答里识别到的商品卡落库。

    cards 每项字段：product_name（必填）、brand_name、shop_name、price、position、
    card_type（own/competitor）、exposure_count；
    平台原始字段（可选但建议全带）：pid、sku_id、shop_id、image_url、price_label、
    sales_text、promo_tags、shop_label、sku_detail、coupon_text、widget。
    去重口径：**有 pid 时按 (平台 + pid)**，否则退回 (平台 + 商品名 + 卡上品牌名 + 店铺名)，
    重复则覆盖更新，不会产生重复卡。
    replace=True 时先清空该回答（或该提问）下的旧卡，再按本次结果整体替换。
    prompt_id / answer_id 会自动归位到提问分组，并刷新店铺层曝光。
    """
    ctx.ensure("products")
    with _traced(ctx, "product_card_import", "products", "import",
                 {"brand_id": payload.brand_id, "prompt_id": payload.prompt_id,
                  "answer_id": payload.answer_id, "cards": len(payload.cards or [])}) as box:
        _brand_check(ctx.db, payload.brand_id)
        cards_in = [c for c in (payload.cards or []) if isinstance(c, dict)]
        if not cards_in:
            raise HTTPException(422, "cards 不能为空")
        if len(cards_in) > 100:
            raise HTTPException(422, "单次最多导入 100 张商品卡")
        platform = (payload.platform_code or "doubao").strip()[:50] or "doubao"
        prompt_id, group_id, answer_id = _resolve_card_scope(
            ctx, payload.brand_id, payload.prompt_id, "", payload.answer_id)

        if payload.replace:
            scope = ctx.db.query(m.ProductCard).filter(
                m.ProductCard.brand_id == payload.brand_id,
                m.ProductCard.platform_code == platform)
            if answer_id:
                scope = scope.filter(m.ProductCard.answer_id == answer_id)
            elif prompt_id:
                scope = scope.filter(m.ProductCard.prompt_id == prompt_id)
            else:
                scope = None
            if scope is not None:
                for old in scope.all():
                    ctx.db.delete(old)
                ctx.db.flush()

        existing = {
            (c.platform_code, (c.product_name or "").strip(), (c.brand_name or "").strip(),
             (c.shop_name or "").strip()): c
            for c in ctx.db.query(m.ProductCard)
            .filter(m.ProductCard.brand_id == payload.brand_id)
            .all()
        }
        existing_by_pid = {
            (c.platform_code, (c.pid or "").strip()): c
            for c in ctx.db.query(m.ProductCard)
            .filter(m.ProductCard.brand_id == payload.brand_id)
            .all()
            if (c.pid or "").strip()
        }
        now = now_cn()
        created = updated = skipped = 0
        ids: list[str] = []
        for idx, item in enumerate(cards_in, start=1):
            name = str(item.get("product_name") or "").strip()
            if not name:
                skipped += 1
                continue
            brand_name = str(item.get("brand_name") or "").strip()[:200]
            shop_name = str(item.get("shop_name") or "").strip()[:200]
            card_type = str(item.get("card_type") or "own").strip()
            if card_type not in _CARD_TYPES:
                skipped += 1
                continue
            try:
                price = float(item.get("price") or 0)
                position = max(1, int(item.get("position") or idx))
                exposure = max(0, int(item.get("exposure_count") or 1))
            except (TypeError, ValueError):
                skipped += 1
                continue
            key = (platform, name, brand_name, shop_name)
            pid = str(item.get("pid") or "").strip()[:64]
            # 有平台商品 ID 时优先按 ID 去重（同一商品改名/换店也认得出），否则退回名下四元组
            card = existing_by_pid.get((platform, pid)) if pid else None
            if card is None:
                card = existing.get(key)

            def _txt(field: str, width: int) -> str:
                v = item.get(field)
                if isinstance(v, (list, tuple)):
                    v = "、".join(str(x) for x in v if str(x).strip())
                return str(v or "").strip()[:width]

            extra = {
                "pid": pid,
                "sku_id": _txt("sku_id", 64),
                "shop_id": _txt("shop_id", 64),
                "image_url": _txt("image_url", 512),
                "product_url": _txt("product_url", 1000),
                "price_label": _txt("price_label", 32),
                "sales_text": _txt("sales_text", 64),
                "promo_tags": _txt("promo_tags", 512),
                "shop_label": _txt("shop_label", 64),
                "sku_detail": _txt("sku_detail", 255),
                "coupon_text": _txt("coupon_text", 255),
                "widget": _txt("widget", 64),
            }
            raw_value = item.get("raw") if isinstance(item.get("raw"), dict) else None
            if card:
                card.price = price
                card.position = position
                card.card_type = card_type
                card.exposure_count = exposure
                card.answer_id = answer_id or card.answer_id
                card.prompt_id = prompt_id or card.prompt_id
                card.group_id = group_id or card.group_id
                for k, v in extra.items():
                    if v:  # 空值不覆盖已有值，避免二次导入把详情冲掉
                        setattr(card, k, v)
                if raw_value:
                    card.raw = raw_value
                card.last_seen_at = now
                card.updated_at = now
                updated += 1
            else:
                card = m.ProductCard(
                    id=f"PC-{_new_id()[-12:]}",
                    brand_id=payload.brand_id,
                    answer_id=answer_id or None,
                    platform_code=platform,
                    product_name=name[:300],
                    brand_name=brand_name,
                    shop_name=shop_name,
                    price=price,
                    position=position,
                    card_type=card_type,
                    exposure_count=exposure,
                    prompt_id=prompt_id or None,
                    group_id=group_id or None,
                    first_seen_at=now,
                    last_seen_at=now,
                    created_at=now,
                    source="mcp",
                    owner_admin_id=ctx.admin.id,
                    owner_admin_name=ctx.admin.username,
                    raw=raw_value or {},
                    **extra,
                )
                ctx.db.add(card)
                existing[key] = card
                if pid:
                    existing_by_pid[(platform, pid)] = card
                created += 1
            ids.append(card.id)
        ctx.db.flush()
        stores_created, stores_updated = product_card_service.sync_stores(ctx.db, payload.brand_id)
        ctx.db.commit()
        box["count"] = created + updated
        return {
            "ok": True,
            "brand_id": payload.brand_id,
            "platform_code": platform,
            "prompt_id": prompt_id,
            "group_id": group_id,
            "answer_id": answer_id,
            "created": created,
            "updated": updated,
            "skipped": skipped,
            "card_ids": ids,
            "stores_created": stores_created,
            "stores_updated": stores_updated,
        }


# --------------------------------------------------------------------------
# 后台「MCP 接入」管理：Token 生成 / 列表 / 启停 / 删除 + 分页操作日志
# --------------------------------------------------------------------------
# --------------------------------------------------------------------------
# AI 抓取规则（每管理员 × 平台；权限按令牌识别）
# --------------------------------------------------------------------------
mcp_admin_router = APIRouter(prefix="/api/admin/mcp", dependencies=[Depends(guard)])


class TokenCreateIn(BaseModel):
    name: str = ""
    expires_days: int = 30        # 0 = 永不过期
    admin_id: Optional[int] = None  # 仅超管可指定；普通管理员固定为自己
    remark: str = ""


class TokenPatchIn(BaseModel):
    name: Optional[str] = None
    enabled: Optional[bool] = None
    extend_days: Optional[int] = None  # 追加有效期（从当前到期时间或现在起算）
    expires_days: Optional[int] = None  # 直接设定有效期（从现在起算，0 = 永久）
    remark: Optional[str] = None


def _token_row(t: m.McpToken) -> dict:
    return {
        "id": t.id,
        "admin_id": t.admin_id,
        "admin_name": t.admin_name,
        "name": t.name or "",
        "token_prefix": t.token_prefix or "",
        "masked": f"{t.token_prefix or 'abmcp_'}••••••••",
        "token_plain": t.token_plain or "",   # 后台点击 Token 直接复制完整令牌（历史令牌为空）
        "expires_at": t.expires_at.isoformat() if t.expires_at else None,
        "enabled": bool(t.enabled),
        "last_used_at": t.last_used_at.isoformat() if t.last_used_at else None,
        "last_used_ip": t.last_used_ip or "",
        "call_count": t.call_count or 0,
        "remark": t.remark or "",
        "created_at": t.created_at.isoformat() if t.created_at else None,
    }


def _require_super(me):
    """Skill 接入仅超级管理员可用（与后台入口一致）。"""
    if not me:
        raise HTTPException(401, "未登录")
    if not me.is_super:
        raise HTTPException(403, "仅超级管理员可管理 Skill 接入")


@mcp_admin_router.get("/tokens")
def list_tokens(admin_id: Optional[int] = None, db: Session = Depends(get_db)):
    me = get_current_admin()
    _require_super(me)
    q = db.query(m.McpToken)
    if not me.is_super:
        q = q.filter(m.McpToken.admin_id == me.id)
    elif admin_id:
        # Skill 接入弹框按管理员查看：接口层就只返回该管理员的令牌
        q = q.filter(m.McpToken.admin_id == admin_id)
    items = q.order_by(m.McpToken.created_at.desc()).all()
    return {"list": [_token_row(t) for t in items], "total": len(items)}


@mcp_admin_router.post("/tokens")
def create_token(payload: TokenCreateIn, db: Session = Depends(get_db)):
    me = get_current_admin()
    _require_super(me)
    target_id = me.id
    if payload.admin_id and payload.admin_id != me.id:
        if not me.is_super:
            raise HTTPException(403, "只有超级管理员可以为其他管理员生成令牌")
        target = db.get(m.AdminUser, payload.admin_id)
        if not target or not target.enabled:
            raise HTTPException(404, "目标管理员不存在或已停用")
        target_id = target.id
    target = db.get(m.AdminUser, target_id)
    name = (payload.name or "").strip()[:128]
    # 同一管理员下令牌名称唯一，避免列表里一堆同名分不清
    if name and db.query(m.McpToken).filter(
            m.McpToken.admin_id == target_id, m.McpToken.name == name).first():
        raise HTTPException(409, f"该管理员下已存在同名令牌「{name}」，请换一个名称")
    raw = "abmcp_" + secrets.token_urlsafe(32)
    days = max(0, int(payload.expires_days or 0))
    t = m.McpToken(
        id=_new_id(),
        admin_id=target.id,
        admin_name=target.username,
        name=name,
        token_hash=_hash_token(raw),
        token_prefix=raw[:12],
        token_plain=raw,  # 库存明文：后台列表点击 Token 可直接复制（2026-11-03）
        expires_at=(now_cn() + timedelta(days=days)) if days > 0 else None,
        enabled=True,
        remark=(payload.remark or "")[:200],
        created_at=now_cn(),
    )
    db.add(t)
    db.add(m.AuditLog(
        team_id="", user_name=me.username,
        action="生成 MCP 令牌", target_type="mcp_token", target_id=t.id,
        target_name=f"{target.username} / {t.name or '未命名'}",
        detail={"admin_id": target.id, "expires_days": days},
        ip="admin-console", created_at=now_cn(),
    ))
    db.commit()
    data = _token_row(t)
    data["token"] = raw  # 明文只在这里返回一次
    return data


@mcp_admin_router.patch("/tokens/{token_id}")
def update_token(token_id: str, payload: TokenPatchIn, db: Session = Depends(get_db)):
    me = get_current_admin()
    _require_super(me)
    t = db.get(m.McpToken, token_id)
    if not t:
        raise HTTPException(404, "令牌不存在")
    if not me.is_super and t.admin_id != me.id:
        raise HTTPException(403, "无权操作其他管理员的令牌")
    if payload.name is not None:
        t.name = payload.name.strip()[:128]
    if payload.enabled is not None:
        t.enabled = payload.enabled
    if payload.remark is not None:
        t.remark = payload.remark[:200]
    if payload.extend_days is not None:
        base = t.expires_at if (t.expires_at and t.expires_at > now_cn()) else now_cn()
        days = int(payload.extend_days)
        t.expires_at = None if days <= 0 else base + timedelta(days=days)
    if payload.expires_days is not None:
        days = max(0, int(payload.expires_days))
        t.expires_at = None if days <= 0 else now_cn() + timedelta(days=days)
    db.add(m.AuditLog(
        team_id="", user_name=me.username if me else "system",
        action="修改 MCP 令牌", target_type="mcp_token", target_id=t.id,
        target_name=t.name or t.id, detail=payload.model_dump(exclude_unset=True),
        ip="admin-console", created_at=now_cn(),
    ))
    db.commit()
    return _token_row(t)


@mcp_admin_router.delete("/tokens/{token_id}")
def delete_token(token_id: str, db: Session = Depends(get_db)):
    me = get_current_admin()
    _require_super(me)
    t = db.get(m.McpToken, token_id)
    if not t:
        raise HTTPException(404, "令牌不存在")
    if not me.is_super and t.admin_id != me.id:
        raise HTTPException(403, "无权删除其他管理员的令牌")
    db.delete(t)
    db.add(m.AuditLog(
        team_id="", user_name=me.username if me else "system",
        action="删除 MCP 令牌", target_type="mcp_token", target_id=token_id,
        target_name=t.name or token_id, detail={}, ip="admin-console", created_at=now_cn(),
    ))
    db.commit()
    return {"ok": True}


def _log_row(x: m.McpOperationLog) -> dict:
    return {
        "id": x.id,
        "token_id": x.token_id,
        "admin_id": x.admin_id,
        "admin_name": x.admin_name,
        "tool": x.tool,
        "module": x.module,
        "module_label": MODULE_LABELS.get(x.module, x.module),
        "action": x.action,
        "params": x.params or {},
        "status": x.status,
        "result_count": x.result_count,
        "error": x.error,
        "duration_ms": x.duration_ms,
        "ip": x.ip,
        "created_at": x.created_at.isoformat() if x.created_at else None,
    }


@mcp_admin_router.get("/logs")
def list_logs(
    page: int = 1,
    page_size: int = 20,
    admin_id: Optional[int] = None,
    token_id: str = "",
    module: str = "",
    action: str = "",
    status: str = "",
    q: str = "",
    db: Session = Depends(get_db),
):
    me = get_current_admin()
    _require_super(me)
    query = db.query(m.McpOperationLog)
    if not me.is_super:
        query = query.filter(m.McpOperationLog.admin_id == me.id)
    elif admin_id:
        query = query.filter(m.McpOperationLog.admin_id == admin_id)
    if token_id:
        query = query.filter(m.McpOperationLog.token_id == token_id)
    if module:
        query = query.filter(m.McpOperationLog.module == module)
    if action:
        query = query.filter(m.McpOperationLog.action == action)
    if status:
        query = query.filter(m.McpOperationLog.status == status)
    if q:
        like = f"%{q}%"
        query = query.filter(or_(
            m.McpOperationLog.tool.like(like),
            m.McpOperationLog.admin_name.like(like),
            m.McpOperationLog.error.like(like),
        ))
    page, page_size = _page_args(page, page_size)
    total = query.count()
    items = (
        query.order_by(m.McpOperationLog.created_at.desc())
        .offset((page - 1) * page_size).limit(page_size).all()
    )
    data = _paged([_log_row(x) for x in items], total, page, page_size)
    data["modules"] = [{"key": k, "label": v} for k, v in MODULE_LABELS.items()]
    return data


# --------------------------------------------------------------------------
# 核验标准 / 参考格式（按「品牌 + 管理员」各一条；MCP = 令牌所属管理员，
# 超管令牌可带 admin_id 查看/代改别人；与后台 admin.py 共用同一套数据）
# --------------------------------------------------------------------------
def _mcp_std_target(ctx: McpContext, admin_id: int):
    """解析读写的目标管理员：默认令牌本人；超管令牌可指定别人（代看 / 代改）。"""
    if not admin_id or int(admin_id) == ctx.admin.id:
        return ctx.admin
    if not ctx.is_super:
        raise HTTPException(403, "只能查看和修改自己的数据")
    a = ctx.db.get(m.AdminUser, int(admin_id))
    if not a:
        raise HTTPException(404, "管理员不存在")
    return a


def _std_owners(ctx: McpContext, brand_id: str, model):
    """超管用：该品牌下每个管理员此类内容的填写情况。"""
    if not ctx.is_super:
        raise HTTPException(403, "只有超级管理员可以查看所有管理员的数据")
    rows = {r.admin_id: r for r in ctx.db.query(model).filter(model.brand_id == brand_id).all()}
    out = []
    for a in ctx.db.query(m.AdminUser).order_by(m.AdminUser.id.asc()).all():
        r = rows.get(a.id)
        out.append({
            "admin_id": a.id, "admin_name": a.username, "is_super": bool(a.is_super),
            "chars": len(r.content or "") if r else 0,
            "updated_at": r.updated_at.strftime("%Y-%m-%d %H:%M") if r and r.updated_at else "",
        })
    return out


@mcp_router.get("/verification/owners")
def mcp_verification_owners(brand_id: str, ctx: McpContext = Depends(mcp_auth)):
    """超管：该品牌下每个管理员的核验标准填写情况。"""
    ctx.ensure("styleProfiles")
    _brand_check(ctx.db, brand_id)
    return {"brand_id": brand_id, "list": _std_owners(ctx, brand_id, m.VerificationStandard)}


@mcp_router.get("/verification")
def mcp_get_verification(brand_id: str, admin_id: int = 0, ctx: McpContext = Depends(mcp_auth)):
    """读取核验标准：默认当前令牌管理员自己那套；超管令牌可带 admin_id 看别人的。"""
    ctx.ensure("styleProfiles")
    _brand_check(ctx.db, brand_id)
    target = _mcp_std_target(ctx, admin_id)
    row = vs.get_row(ctx.db, brand_id, target.id)
    content = (row.content or "") if row else ""
    return {
        "brand_id": brand_id,
        "admin_id": target.id,
        "admin_name": target.username,
        "is_mine": bool(target.id == ctx.admin.id),
        "verification_standard": content,
        "chars": len(content),
        "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row and row.updated_at else "",
    }


class VerificationUpdate(BaseModel):
    content: str


@mcp_router.put("/verification")
def mcp_update_verification(brand_id: str, payload: VerificationUpdate, admin_id: int = 0,
                            ctx: McpContext = Depends(mcp_auth)):
    """保存核验标准：只能写「品牌 + 令牌管理员」自己那条；超管可代看、不可代改。"""
    ctx.ensure("styleProfiles")
    _brand_check(ctx.db, brand_id)
    target = _mcp_std_target(ctx, admin_id)
    if target.id != ctx.admin.id:
        raise HTTPException(403, f"该核验标准归属 {target.username}，超管也只能查看，不能代改")
    row = vs.upsert(ctx.db, brand_id, target.id, target.username, payload.content)
    ctx.db.commit()
    return {
        "ok": True,
        "brand_id": brand_id,
        "admin_id": target.id,
        "admin_name": target.username,
        "chars": len(payload.content or ""),
        "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row.updated_at else "",
    }


@mcp_router.get("/article-format/owners")
def mcp_article_format_owners(brand_id: str, ctx: McpContext = Depends(mcp_auth)):
    """超管：该品牌下每个管理员的参考格式填写情况。"""
    ctx.ensure("styleProfiles")
    _brand_check(ctx.db, brand_id)
    return {"brand_id": brand_id, "list": _std_owners(ctx, brand_id, m.ArticleFormat)}


@mcp_router.get("/article-format")
def mcp_get_article_format(brand_id: str, admin_id: int = 0, ctx: McpContext = Depends(mcp_auth)):
    """读取参考格式（文章交付格式底线）：默认自己那套；超管令牌可带 admin_id 看别人的。"""
    ctx.ensure("styleProfiles")
    _brand_check(ctx.db, brand_id)
    target = _mcp_std_target(ctx, admin_id)
    row = ctx.db.query(m.ArticleFormat).filter(
        m.ArticleFormat.brand_id == brand_id,
        m.ArticleFormat.admin_id == target.id,
    ).first()
    content = (row.content or "") if row else ""
    return {
        "brand_id": brand_id,
        "admin_id": target.id,
        "admin_name": target.username,
        "is_mine": bool(target.id == ctx.admin.id),
        "article_format": content,
        "chars": len(content),
        "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row and row.updated_at else "",
    }


class ArticleFormatUpdate(BaseModel):
    content: str


@mcp_router.put("/article-format")
def mcp_update_article_format(brand_id: str, payload: ArticleFormatUpdate, admin_id: int = 0,
                              ctx: McpContext = Depends(mcp_auth)):
    """保存参考格式：只能写「品牌 + 令牌管理员」自己那条；超管可代看、不可代改。"""
    ctx.ensure("styleProfiles")
    _brand_check(ctx.db, brand_id)
    target = _mcp_std_target(ctx, admin_id)
    if target.id != ctx.admin.id:
        raise HTTPException(403, f"该参考格式归属 {target.username}，超管也只能查看，不能代改")
    row = ctx.db.query(m.ArticleFormat).filter(
        m.ArticleFormat.brand_id == brand_id,
        m.ArticleFormat.admin_id == target.id,
    ).first()
    if row is None:
        row = m.ArticleFormat(brand_id=brand_id, admin_id=target.id,
                              admin_name=target.username, content=payload.content or "")
        ctx.db.add(row)
    else:
        row.admin_name = target.username
        row.content = payload.content or ""
    ctx.db.commit()
    return {
        "ok": True,
        "brand_id": brand_id,
        "admin_id": target.id,
        "admin_name": target.username,
        "chars": len(payload.content or ""),
        "updated_at": row.updated_at.strftime("%Y-%m-%d %H:%M") if row.updated_at else "",
    }
