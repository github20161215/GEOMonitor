"""分配采集：把一批提问生成带 token 的分享链接，别人打开链接自动分到 3 条采集。

- 管理端（/api/admin/collect-assign*）：创建分享、查看统计、删除；走 prompts 栏目权限。
- 公开端（/api/collect-share/{token}）：无需登录，凭 token + 浏览器指纹领取批次、
  配置浏览器登录态、启动采集、查询进度。
  采集只走浏览器通道（拟人化）：开始前须按指纹逐平台完成登录配置——服务器弹出有头
  浏览器，登录态写入该指纹专属档案目录 data/browser_profiles/{fp}，实现按指纹保留
  登录信息、互不干扰。配置全部完成后才能开始采集；批次完成后数据从分享页消失。
"""
import hashlib
import logging
import os
import random
import re
import shutil
import threading
import secrets
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Optional

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel
from sqlalchemy import func, or_
from sqlalchemy.orm import Session

from app.timeutil import now_cn

from .. import answer_quality
from .. import collector
from .. import models as m
from ..batch_lifecycle import (
    release_previous_day_ai_batches,
    release_previous_day_assignment_batches,
    start_of_today,
)
from ..collect_batch import (
    ACTIVE_BATCH_STATUSES,
    citations_from_links as _citations_from_links,
    reconcile_batch_completion as _reconcile_core,
    required_platforms,
    sync_prompt_platform_results,
)
from ..browser_runtime import chromium_sandbox_enabled, server_browser_status
from ..database import get_db, SessionLocal
from ..farm_service import (
    ANDROID_BATCH_FP,
    ANDROID_SLOT_FP_PREFIX,
    FARM_PLATFORM_RULES,
    batch_farm_progress as _farm_batch_progress,
    batch_job_summary as _batch_job_summary,
    create_enrollment_code as _farm_create_enrollment_code,
    ensure_farm_jobs_for_batch as _farm_ensure_jobs,
    environment_payload as _farm_environment_payload,
    get_active_job as _farm_get_active_job,
    max_devices_per_share as _farm_max_devices,
    normalize_slot_id as _slot_norm,
    slot_id_from_serial as _slot_from_serial,
)
from .auth_admin import admin_can_access_brand, guard, get_current_admin

router = APIRouter(prefix="/api/collect-share", tags=["collect-share"])
admin_router = APIRouter(prefix="/api/admin", dependencies=[Depends(guard)], tags=["collect-share"])

BATCH_SIZE = 3          # 每人每批分配的提问数
MIN_SHARE = 1           # 创建分享要求的最少勾选数（1 条即可）
COOLDOWN = timedelta(minutes=10)   # 风控中止后的重试冷却时间

# 人工验证码截图：按 share/batch/fingerprint/平台/问题 分目录保存，默认保留 7 天。
VERIFICATION_SHOT_ROOT = Path(__file__).resolve().parents[2] / "data" / "verification_shots"
VERIFICATION_SHOT_MAX_BYTES = 5 * 1024 * 1024
VERIFICATION_SHOT_RETENTION_SECS = 7 * 24 * 60 * 60

# 进行中的采集线程：batch_id -> None（仅用于防止同批重复启动）
_RUNNING: set[str] = set()

# 同一进程内串行化批次领取：SQLite 测试/单机部署没有 SELECT ... FOR UPDATE，
# MySQL 下仍有行锁兜底；两层一起保证并发扫码不会领到同一批。
_CLAIM_LOCKS: dict[str, threading.Lock] = {}
_CLAIM_LOCKS_GUARD = threading.Lock()


def _claim_lock(token: str) -> threading.Lock:
    with _CLAIM_LOCKS_GUARD:
        return _CLAIM_LOCKS.setdefault(token, threading.Lock())

# 停止采集事件：batch_id -> Event（协作式中止，间隔等待期间也能立即响应）
_STOP_EVENTS: dict[str, threading.Event] = {}

# 指纹登录流程状态：fp -> {"status", "platform", "log", "error"}（同一指纹同时只允许一个登录流程）
_LOGIN_JOBS: dict[str, dict] = {}
_LOGIN_EVENTS: dict[str, threading.Event] = {}

log = logging.getLogger("collect_share")


def _profile_dir(fp: str) -> str:
    return os.path.abspath(os.path.join("data", "browser_profiles", fp))


def _login_flag(profile: str, platform: str) -> str:
    return os.path.join(profile, f"login_{platform}.flag")


def _new_id() -> str:
    ts = int(now_cn().timestamp() * 1000)
    return f"cs{ts}{secrets.token_hex(3)}"


def _row(x: m.CollectShare) -> dict:
    return {
        "id": x.id, "brand_id": x.brand_id, "token": x.token, "note": x.note,
        "prompt_ids": x.prompt_ids or [], "created_by": x.created_by,
        "created_at": (x.created_at.isoformat() if x.created_at else None),
    }


def _batch_row(b: m.CollectShareBatch, prompts: dict[str, str] | None = None) -> dict:
    results = dict(b.prompt_results or {})
    prompt_ids = b.prompt_ids or []
    return {
        "id": b.id, "status": b.status, "adapter": b.adapter,
        "fingerprint": b.fingerprint, "prompt_ids": prompt_ids,
        "prompt_results": results,
        "platform_results": dict(b.platform_results or {}),
        "pending_prompt_ids": [pid for pid in prompt_ids if results.get(pid) != "success"],
        "log": (b.log or [])[-60:],
        "created_at": (b.created_at.isoformat() if b.created_at else None),
        "done_at": (b.done_at.isoformat() if b.done_at else None),
        "prompts": prompts or {},
    }


def _reconcile_batch_completion(
    db: Session, share: m.CollectShare, batch: m.CollectShareBatch,
) -> bool:
    """兼容原调用面：可见平台走本模块的 _required_platforms（可被测试/调用方替换）。"""
    return _reconcile_core(
        db, share, batch,
        required_fn=lambda: _required_platforms(db, share, batch.prompt_ids or []),
    )


def _success_ids(batch: m.CollectShareBatch) -> set[str]:
    prompt_ids = set(batch.prompt_ids or [])
    if batch.status == "done":
        return prompt_ids
    results = batch.prompt_results or {}
    return {pid for pid in prompt_ids if results.get(pid) == "success"}


def _prompt_result(stats: dict | None) -> str:
    """一个勾选项只有在全部平台都成功时才完成；任一处失败/跳过都保留到下一轮补采。"""
    if not stats:
        return "failed"
    if stats.get("hard_stop") or int(stats.get("errors") or 0) > 0:
        return "failed"
    if int(stats.get("skipped_platforms") or 0) > 0:
        return "skipped"
    return "success" if int(stats.get("records") or 0) > 0 else "failed"


def _save_prompt_result(batch_id: str, prompt_id: str, status: str) -> None:
    """逐条落盘，服务重启或浏览器中断后也能知道哪些勾选项已经成功。"""
    with SessionLocal() as s:
        b = s.get(m.CollectShareBatch, batch_id)
        if not b:
            return
        results = dict(b.prompt_results or {})
        results[prompt_id] = status
        b.prompt_results = results
        s.commit()


# --------------------------------------------------------------------------
# 管理端：创建 / 统计 / 删除
# --------------------------------------------------------------------------
class ShareCreateBody(BaseModel):
    prompt_ids: list[str]
    note: str = ""


@admin_router.post("/collect-assign")
def create_share(payload: ShareCreateBody, db: Session = Depends(get_db)):
    ids = [i for i in dict.fromkeys(payload.prompt_ids) if i]
    if len(ids) < MIN_SHARE:
        raise HTTPException(400, "最少选择一个query")
    prompts = db.query(m.Prompt).filter(m.Prompt.id.in_(ids)).all()
    if len(prompts) != len(ids):
        raise HTTPException(400, "部分提问不存在，请刷新后重试")
    brand_id = prompts[0].brand_id
    if any(p.brand_id != brand_id for p in prompts):
        raise HTTPException(400, "勾选的提问跨品牌，请按品牌分别分配")
    me = get_current_admin()
    if me and not admin_can_access_brand(me, brand_id):
        raise HTTPException(403, "当前管理员无权访问该品牌")
    release_previous_day_ai_batches(db, brand_id=brand_id)
    release_previous_day_assignment_batches(
        db, brand_id=brand_id, active_ids=set(_RUNNING),
    )
    # 上个分配采集没跑完时不允许创建新分配（防止多份分享同时抢占提问）。
    # 注意：批次是分享页领取时才创建的，新分享可能 0 批次，所以必须按分享级进度判断，
    # 而不是数未完成批次（否则从未被领取的分享会被漏掉，导致可以重复创建）。
    blocked: m.CollectShare | None = None
    replaced_unclaimed: list[str] = []
    for s0 in db.query(m.CollectShare).filter(m.CollectShare.brand_id == brand_id).all():
        batches0 = db.query(m.CollectShareBatch).filter(
            m.CollectShareBatch.share_id == s0.id
        ).all()
        if not batches0:
            # 从未被任何设备领取的分享不会产生任务锁；管理员重新生成时直接作废。
            replaced_unclaimed.append(s0.id)
            db.delete(s0)
            continue
        pids0 = s0.prompt_ids or []
        if not pids0:
            continue
        # 跨日自动解锁：昨日及更早创建的分享不再阻塞新分配（批次锁已在上面释放），
        # 仅当它仍有正在进行中的采集批次时才继续按完成度阻塞，防止同提问被并行抢占。
        if s0.created_at and s0.created_at < start_of_today():
            if not any(b0.id in _RUNNING for b0 in batches0):
                continue
        done0: set[str] = set()
        for b0 in batches0:
            done0.update(_success_ids(b0))
        if len(done0 & set(pids0)) < len(pids0):
            blocked = s0
            break
    if blocked is not None:
        raise HTTPException(
            400, f"上一个分配采集还没完成（{blocked.note or '无说明'}，创建于 "
                 f"{(blocked.created_at.strftime('%m-%d %H:%M') if blocked.created_at else '未知')}），"
                 "等它全部采集完成、或删除该分享后，再创建新的分配")
    x = m.CollectShare(
        id=_new_id(), brand_id=brand_id, token=secrets.token_urlsafe(16),
        prompt_ids=ids, note=(payload.note or "").strip()[:200],
        created_by=(get_current_admin().username if get_current_admin() else ""),
        created_at=now_cn(),
    )
    db.add(x)
    # 只预建首批 3 条，不能把整池都塞进预留批次：
    # 首个微信/桌面/安卓领取方只应拿到 3 条，其余留在分享池里按天分配。
    locked_batch = m.CollectShareBatch(
        id=_new_id(),
        share_id=x.id,
        fingerprint="__unbound__",
        prompt_ids=list(ids)[:BATCH_SIZE],
        adapter="browser",
        status="assigned",
        prompt_results={},
        platform_results={},
        log=[f"[{now_cn().strftime('%Y-%m-%d %H:%M:%S')}] "
             f"分享生成时创建首批 {min(len(ids), BATCH_SIZE)} 条并锁定"],
        created_at=now_cn(),
    )
    db.add(locked_batch)
    db.flush()
    # 一键化：分享创建即生成 每条 query × 有效平台 的 FarmJob（平台不一致不生成）。
    try:
        _farm_ensure_jobs(db, locked_batch, x)
    except Exception as exc:  # noqa: BLE001 任务生成失败不阻断分享创建
        log.warning("创建 FarmJob 失败 share=%s: %s", x.id, exc)
    admin = get_current_admin()
    if replaced_unclaimed:
        db.add(m.AuditLog(
            team_id="",
            user_name=admin.username if admin else "system",
            action="重新生成分享时作废未领取旧分享",
            target_type="collect_share",
            target_id=",".join(replaced_unclaimed)[:64],
            target_name=f"{len(replaced_unclaimed)} 个未领取分享",
            detail={"share_ids": replaced_unclaimed, "brand_id": brand_id},
            ip="admin-console",
            created_at=now_cn(),
        ))
    db.add(m.AuditLog(team_id="", user_name=admin.username if admin else "system",
                      action="创建分配采集分享", target_type="collect_share", target_id=x.id,
                      target_name=x.note or f"{len(ids)} 条提问",
                      detail={"count": len(ids)}, ip="admin-console",
                      created_at=now_cn()))
    db.commit()
    return {
        **_row(x),
        "min_share": MIN_SHARE,
        "batch_size": BATCH_SIZE,
        "replaced_unclaimed": len(replaced_unclaimed),
        "batch_id": locked_batch.id,
    }


@admin_router.get("/collect-assign")
def list_shares(brand_id: str | None = None, db: Session = Depends(get_db)):
    release_previous_day_assignment_batches(
        db, brand_id=brand_id, active_ids=set(_RUNNING),
    )
    # 品牌隔离：必须带 brand_id 才能按品牌过滤；不带 brand_id 的全量查询仅超级管理员可用，
    # 避免普通管理员绕过前端直接拿到跨品牌数据（含分享 token）。
    q = db.query(m.CollectShare)
    if brand_id:
        q = q.filter(m.CollectShare.brand_id == brand_id)
    else:
        admin = get_current_admin()
        if not (admin and admin.is_super):
            raise HTTPException(403, "普通管理员查询分配采集必须指定 brand_id")
    shares = q.order_by(m.CollectShare.created_at.desc()).all()
    out = []
    for s in shares:
        batches = db.query(m.CollectShareBatch).filter(m.CollectShareBatch.share_id == s.id).all()
        reconciled = False
        for b in batches:
            reconciled = _reconcile_batch_completion(db, s, b) or reconciled
        if reconciled:
            db.commit()
        done_pids: set[str] = set()
        active_pids: set[str] = set()
        for b in batches:
            succeeded = _success_ids(b)
            done_pids.update(succeeded)
            if b.status in ACTIVE_BATCH_STATUSES:
                active_pids.update(pid for pid in (b.prompt_ids or []) if pid not in succeeded)
        total = s.prompt_ids or []
        active_devices = (
            db.query(func.count(m.FarmDevice.id))
            .filter(m.FarmDevice.share_id == s.id,
                    m.FarmDevice.status == "active")
            .scalar()
        ) or 0
        out.append({
            **_row(s),
            "device_count": int(active_devices),
            "device_limit": _farm_max_devices(),
            "total": len(total),
            "done": len(done_pids & set(total)),
            "active": len(active_pids & set(total)),
            "remaining": len([p for p in total if p not in done_pids and p not in active_pids]),
            # 只有活动批次中的未完成提问需要锁定；未分配的剩余池不能被误标为锁定。
            "locked_pids": sorted(active_pids & set(total)),
            "batches": len(batches),
            "done_batches": sum(1 for b in batches if b.status == "done"),
            # 未执行过就被释放的整池预留批次不参与安卓汇总，避免旧 41 条批次
            # 的 205 个 assigned job 一直显示为「待执行」；有成功记录的批次保留。
            "farm_summary": _farm_summary(
                db,
                [b.id for b in batches
                 if b.status != "released" or _success_ids(b)],
            ),
            # 已完成提问明细：管理端据此把"上批未完成、待采集"的提问默认勾选
            "done_pids": sorted(done_pids & set(total)),
            # 已领但尚未完成的提问：可用于 AI 兜底采集
            "active_pids": sorted(active_pids & set(total)),
            "batches_detail": [
                {
                    "id": b.id,
                    "fingerprint": b.fingerprint or "",
                    "status": b.status,
                    "prompt_ids": b.prompt_ids or [],
                    "prompt_results": b.prompt_results or {},
                    "verification": _verification_payload(b, s),
                    "success": len(_success_ids(b)),
                    "created_at": b.created_at.isoformat() if b.created_at else None,
                    "done_at": b.done_at.isoformat() if b.done_at else None,
                }
                for b in batches
            ],
        })
    return {"list": out, "min_share": MIN_SHARE, "batch_size": BATCH_SIZE}


def _assert_brand_scope(share: "m.CollectShare | None", brand_id: str | None) -> None:
    """品牌隔离守卫：带 brand_id 时必须与对象所属品牌一致（否则 403）；
    不带 brand_id 时仅超级管理员可跨品牌操作，普通管理员必须显式指定品牌。"""
    if brand_id:
        if share is None or share.brand_id != brand_id:
            raise HTTPException(403, "该对象不属于当前品牌，已拒绝操作")
        return
    admin = get_current_admin()
    if not (admin and admin.is_super):
        raise HTTPException(403, "普通管理员操作分配采集必须指定 brand_id")


@admin_router.post("/collect-assign/batches/{batch_id}/release")
def release_share_batch(batch_id: str, brand_id: str | None = None, db: Session = Depends(get_db)):
    batch = db.get(m.CollectShareBatch, batch_id)
    if not batch:
        raise HTTPException(404, "批次不存在")
    _assert_brand_scope(db.get(m.CollectShare, batch.share_id), brand_id)
    if batch.status == "done":
        raise HTTPException(400, "该批次已全部完成，无需释放")
    if batch.status == "running":
        raise HTTPException(409, "该批次正在采集，请先停止采集再释放指纹锁")
    if batch.status == "released":
        return {"ok": True, "status": "released"}
    pending = [
        pid for pid in (batch.prompt_ids or [])
        if (batch.prompt_results or {}).get(pid) != "success"
    ]
    batch.status = "released"
    batch.done_at = now_cn()
    batch.log = (batch.log or []) + [
        f"[{now_cn().strftime('%H:%M:%S')}] 管理员释放指纹锁；"
        f"{len(pending)} 个未成功项已回到待分配池"
    ]
    admin = get_current_admin()
    db.add(m.AuditLog(
        team_id="", user_name=admin.username if admin else "system",
        action="释放分配采集指纹锁", target_type="collect_share_batch",
        target_id=batch.id, target_name=batch.fingerprint[:12],
        detail={"share_id": batch.share_id, "pending_prompt_ids": pending},
        ip="admin-console", created_at=now_cn(),
    ))
    db.commit()
    return {"ok": True, "status": "released", "released": len(pending)}


@admin_router.delete("/collect-assign/{share_id}")
def delete_share(share_id: str, brand_id: str | None = None, db: Session = Depends(get_db)):
    s = db.get(m.CollectShare, share_id)
    if not s:
        raise HTTPException(404, "share not found")
    _assert_brand_scope(s, brand_id)

    batch_ids = [row[0] for row in (
        db.query(m.CollectShareBatch.id)
        .filter(m.CollectShareBatch.share_id == share_id).all())]
    device_ids = [row[0] for row in (
        db.query(m.FarmDevice.id)
        .filter(m.FarmDevice.share_id == share_id).all())]
    job_ids = [row[0] for row in (
        db.query(m.FarmJob.id)
        .filter(m.FarmJob.batch_id.in_(batch_ids)).all())] if batch_ids else []

    # 安卓采集链路有外键引用，必须按依赖顺序先清理，否则 MySQL 会拒绝删除分享。
    if job_ids or device_ids:
        conds = []
        if job_ids:
            conds.append(m.FarmShareEvent.job_id.in_(job_ids))
        if device_ids:
            conds.append(m.FarmShareEvent.device_id.in_(device_ids))
        db.query(m.FarmShareEvent).filter(or_(*conds)).delete(
            synchronize_session=False)
    if job_ids:
        db.query(m.FarmJob).filter(m.FarmJob.id.in_(job_ids)).delete(
            synchronize_session=False)
    if device_ids:
        # Host Token 没有外键，但设备删除后不应留下可用令牌。
        db.query(m.FarmHostToken).filter(
            m.FarmHostToken.device_id.in_(device_ids)).delete(
                synchronize_session=False)
    if batch_ids:
        db.query(m.FarmEnrollmentCode).filter(
            m.FarmEnrollmentCode.batch_id.in_(batch_ids)).delete(
                synchronize_session=False)
    else:
        db.query(m.FarmEnrollmentCode).filter(
            m.FarmEnrollmentCode.share_id == share_id).delete(
                synchronize_session=False)
    if device_ids:
        db.query(m.FarmDevice).filter(
            m.FarmDevice.id.in_(device_ids)).delete(
                synchronize_session=False)
    db.query(m.CollectShareBatch).filter(
        m.CollectShareBatch.share_id == share_id).delete(
            synchronize_session=False)

    admin = get_current_admin()
    db.add(m.AuditLog(team_id="", user_name=admin.username if admin else "system",
                      action="删除分配采集分享", target_type="collect_share", target_id=share_id,
                      target_name=s.note or "", detail={}, ip="admin-console",
                      created_at=now_cn()))
    db.delete(s)
    db.commit()
    return {"ok": True}


# --------------------------------------------------------------------------
# 公开端：领取 / 启动 / 进度（凭 token，无需登录）
# --------------------------------------------------------------------------
def _get_share(db: Session, token: str) -> m.CollectShare:
    s = db.query(m.CollectShare).filter(m.CollectShare.token == token).first()
    if not s:
        raise HTTPException(404, "分享链接无效或已删除")
    return s


def _load_prompt_texts(db: Session, ids: list[str]) -> dict[str, str]:
    if not ids:
        return {}
    rows = db.query(m.Prompt).filter(m.Prompt.id.in_(ids)).all()
    return {p.id: (p.query_str or "") for p in rows}


def _claim_batch(db: Session, token: str, fp: str) -> tuple[m.CollectShare, Optional[m.CollectShareBatch], bool]:
    """按指纹领取/续用批次（同进程内按 token 串行）。

    网页版、桌面小组件、多台安卓手机共用同一套领取规则：同一指纹续用自己的
    未完成批次，不同指纹只能领尚未被占用且未完成的提问，绝不重复分配。
    """
    with _claim_lock(token):
        return _claim_batch_impl(db, token, fp)


def _claim_batch_impl(db: Session, token: str, fp: str) -> tuple[m.CollectShare, Optional[m.CollectShareBatch], bool]:
    # 锁分享主记录，确保两个不同指纹同时打开时也只有一个能创建下一批。
    # MySQL 下 with_for_update 会在整个批次创建/提交期间串行化领取。
    s = (
        db.query(m.CollectShare)
        .filter(m.CollectShare.token == token)
        .with_for_update()
        .first()
    )
    if not s:
        raise HTTPException(404, "分享链接无效或已删除")
    release_previous_day_assignment_batches(
        db, brand_id=s.brand_id, active_ids=set(_RUNNING),
    )
    total = s.prompt_ids or []

    all_batches = (
        db.query(m.CollectShareBatch)
        .filter(m.CollectShareBatch.share_id == s.id)
        .order_by(m.CollectShareBatch.created_at.desc())
        .all()
    )
    reconciled = False
    for b in all_batches:
        reconciled = _reconcile_batch_completion(db, s, b) or reconciled
    if reconciled:
        db.commit()

    # 分享创建时会预建一个 __unbound__ 批次用于安卓扫码/任务预生成。
    # 该批次持有「整池提问」（分享可能一次选几十条），不能整批交给桌面/网页指纹；
    # 只有当它本身不超过 BATCH_SIZE（如上一版 3 条分享）时才直接绑定，
    # 大于 BATCH_SIZE 的池子留给安卓扫码，桌面/网页指纹按下面的规则另领 3 条。
    unbound = next(
        (b for b in all_batches
         if b.fingerprint == "__unbound__" and b.status in ACTIVE_BATCH_STATUSES),
        None,
    )
    if unbound and len(unbound.prompt_ids or []) <= BATCH_SIZE:
        unbound.fingerprint = fp
        unbound.log = (unbound.log or [])[-200:] + [
            f"[{now_cn().strftime('%H:%M:%S')}] 批次绑定到设备 {fp[:8]}…"
        ]
        db.commit()
        return s, unbound, False

    # 已有未完成批次 → 直接返回（指纹绑定，刷新/重开都在）
    batch = next(
        (b for b in all_batches
         if b.fingerprint == fp and b.status in ACTIVE_BATCH_STATUSES),
        None,
    )
    if batch:
        return s, batch, False

    # 分配新批次：取尚未被占用（未完成批次）且未完成的提问。
    # 每个人的未完成批次只锁自己；其他人仍可领取本分享剩下未分配的提问。
    # 已完成批次采过的提问视为已交付，绝不重复分配（否则采完刷新又能领到同样的提问）
    taken: set[str] = set()
    done_pids: set[str] = set()
    for b in all_batches:
        if b.fingerprint == "__unbound__":
            # 整池预留批次只服务安卓扫码，不占用桌面/网页按指纹分配的 3 条名额；
            # 它已经成功的提问仍计入 done_pids，避免重复分配。
            done_pids.update(_success_ids(b))
            continue
        succeeded = _success_ids(b)
        done_pids.update(succeeded)
        if b.status in ACTIVE_BATCH_STATUSES:
            taken.update(pid for pid in (b.prompt_ids or []) if pid not in succeeded)
    remaining = [p for p in total if p not in taken and p not in done_pids]
    if not remaining:
        return s, None, True

    # 业务规则：每次从剩余池里随机抽 3 条，而不是固定取前 3 条。
    assign = random.sample(remaining, min(BATCH_SIZE, len(remaining)))
    batch = m.CollectShareBatch(
        id=_new_id(), share_id=s.id, fingerprint=fp, prompt_ids=assign,
        adapter="browser", status="assigned", prompt_results={}, log=[], created_at=now_cn(),
    )
    db.add(batch)
    db.commit()
    return s, batch, False


def _active_batch(db: Session, share_id: str, fp: str) -> Optional[m.CollectShareBatch]:
    """该指纹在分享下最近的未完成批次。"""
    return (db.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.share_id == share_id,
                    m.CollectShareBatch.fingerprint == fp,
                    m.CollectShareBatch.status.in_(ACTIVE_BATCH_STATUSES))
            .order_by(m.CollectShareBatch.created_at.desc())
            .first())


def _farm_job_states(db: Session, batch_id: str) -> dict:
    """批次内各状态 job 数量，用于判断是否存在卡住的 start_requested/running。"""
    rows = (
        db.query(m.FarmJob.state, func.count(m.FarmJob.id))
        .filter(m.FarmJob.batch_id == batch_id)
        .group_by(m.FarmJob.state)
        .all()
    )
    return {str(state or ""): int(count or 0) for state, count in rows}


def _farm_summary(db: Session, batch_ids: list[str],
                  total: int | None = None) -> dict:
    """安卓任务汇总：成功 / 失败 / 跳过 / 待执行，供业务端展示“已结束+条数”。

    统一走 batch_job_summary：有 FarmJob 按任务统计，任务被清理后从批次结果回退。
    """
    if not batch_ids:
        return {"success": 0, "failed": 0, "skipped": 0, "pending": 0,
                "total": 0, "finished": False}
    single_total = total if len(batch_ids) == 1 else None
    summaries = []
    for bid in batch_ids:
        s = _batch_job_summary(db, bid, single_total)
        if any(int(s.get(k) or 0) for k in
               ("success", "failed", "skipped", "pending", "total")):
            summaries.append(s)
    if not summaries:
        return {"success": 0, "failed": 0, "skipped": 0, "pending": 0,
                "total": 0, "finished": False}
    success = sum(int(s.get("success") or 0) for s in summaries)
    failed = sum(int(s.get("failed") or 0) for s in summaries)
    skipped = sum(int(s.get("skipped") or 0) for s in summaries)
    pending = sum(int(s.get("pending") or 0) for s in summaries)
    total_n = sum(int(s.get("total") or 0) for s in summaries)
    return {"success": success, "failed": failed, "skipped": skipped,
            "pending": pending, "total": total_n,
            "finished": bool(total_n) and pending == 0}


def _slot_fp(slot_id: str) -> str:
    return f"{ANDROID_SLOT_FP_PREFIX}{_slot_norm(slot_id)}"


def _batch_belongs_to(device: m.FarmDevice | None,
                      batch: m.CollectShareBatch | None,
                      slot_id: str = "") -> bool:
    """批次是否属于当前设备/槽位。

    多手机场景下 FarmDevice.batch_id 可能因为历史 bug 指向另一台手机的批次；
    复用前必须校验 fingerprint，否则第二台会一直抢第一台的 job。
    """
    if not batch:
        return False
    fp = (batch.fingerprint or "").strip()
    if not fp or fp in ("__unbound__", ANDROID_BATCH_FP):
        return True
    if device is not None and fp == f"abdev:{device.id}":
        return True
    slot = _slot_norm(slot_id) or (
        _slot_norm(device.slot_id or "") if device is not None else "")
    return bool(slot) and fp == _slot_fp(slot)


def _android_active_device(db: Session, share_id: str, slot_id: str = "",
                           serial: str = "") -> Optional[m.FarmDevice]:
    """按槽位取活动设备；不传槽位时保留旧版“最新一台”语义。"""
    slot = _slot_norm(slot_id)
    q = (db.query(m.FarmDevice)
         .filter(m.FarmDevice.share_id == share_id,
                 m.FarmDevice.status == "active"))
    if slot:
        device = (q.filter(m.FarmDevice.slot_id == slot)
                  .order_by(m.FarmDevice.last_seen.desc()).first())
        if device:
            return device
        serial = str(serial or "").strip()
        if serial:
            # 升级兼容：旧版设备没有 slot_id，按串号认领同一槽位。
            return (q.filter(m.FarmDevice.adb_serial == serial,
                             or_(m.FarmDevice.slot_id == "",
                                 m.FarmDevice.slot_id.is_(None)))
                    .order_by(m.FarmDevice.last_seen.desc()).first())
        return None
    return q.order_by(m.FarmDevice.last_seen.desc()).first()


def _android_status_batch(db: Session, s: m.CollectShare, slot_id: str = "",
                          serial: str = "") -> Optional[m.CollectShareBatch]:
    """状态页展示的批次：设备自己的批次优先，否则展示该槽位/当天未绑定批次。"""
    slot = _slot_norm(slot_id) or _slot_from_serial(serial)
    device = _android_active_device(db, s.id, slot, serial=serial)
    if device and device.batch_id:
        b = db.get(m.CollectShareBatch, device.batch_id)
        if b and _batch_belongs_to(device, b, slot):
            return b
    today = start_of_today()
    fps = [_slot_fp(slot)] if slot else [ANDROID_BATCH_FP, "__unbound__"]
    if device:
        own_fp = f"abdev:{device.id}"
        if own_fp not in fps:
            fps.insert(0, own_fp)
    for fp in fps:
        b = (
            db.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.share_id == s.id,
                    m.CollectShareBatch.fingerprint == fp,
                    m.CollectShareBatch.status.in_(ACTIVE_BATCH_STATUSES),
                    m.CollectShareBatch.created_at >= today)
            .order_by(m.CollectShareBatch.created_at.asc())
            .first()
        )
        if b:
            return b
    return None


def _android_claim_batch(db: Session, token: str, slot_id: str = ""):
    """安卓生成绑定码时领取批次：当天已领过就复用，跨天才再领 3 条。

    多手机模式下每个槽位独立指纹（android-slot:<slot>），先按槽位占住 3 条，
    再扫码兑换；其他手机不会拿到同一批提问。
    """
    s = _get_share(db, token)
    release_previous_day_assignment_batches(
        db, brand_id=s.brand_id, active_ids=set(_RUNNING),
    )
    slot = _slot_norm(slot_id)
    device = _android_active_device(db, s.id, slot)
    today = start_of_today()
    if device and device.batch_id:
        b = db.get(m.CollectShareBatch, device.batch_id)
        if _batch_belongs_to(device, b, slot):
            if (b and b.created_at and b.created_at >= today
                    and b.status in ACTIVE_BATCH_STATUSES + ("done",)):
                return s, b, False
        else:
            # 历史 bug 可能把设备指向另一台手机的批次；先找这台设备自己的
            # 批次（兑换后 fingerprint=abdev:<device>），找不到再摘掉错误绑定。
            own = (
                db.query(m.CollectShareBatch)
                .filter(m.CollectShareBatch.share_id == s.id,
                        m.CollectShareBatch.fingerprint == f"abdev:{device.id}",
                        m.CollectShareBatch.status.in_(
                            ACTIVE_BATCH_STATUSES + ("done",)),
                        m.CollectShareBatch.created_at >= today)
                .order_by(m.CollectShareBatch.created_at.asc())
                .first()
            )
            if own:
                device.batch_id = own.id
                db.commit()
                return s, own, False
            device.batch_id = None
            db.flush()
    if slot:
        # 同一槽位当天已经生成过绑定码/批次：复用，不重复领 3 条。
        fps = [_slot_fp(slot)]
        if device:
            fps.append(f"abdev:{device.id}")
        existing = (
            db.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.share_id == s.id,
                    m.CollectShareBatch.fingerprint.in_(fps),
                    m.CollectShareBatch.status.in_(ACTIVE_BATCH_STATUSES + ("done",)),
                    m.CollectShareBatch.created_at >= today)
            .order_by(m.CollectShareBatch.created_at.asc())
            .first()
        )
        if existing:
            if device and not device.batch_id:
                device.batch_id = existing.id
                db.commit()
            return s, existing, False
        # 槽位旧设备被停用/替换（例如旧版全局替换）但当天批次仍活动：
        # 复用旧设备的批次，避免同一槽位重复领 3 条、把整池越锁越少。
        prior = (
            db.query(m.FarmDevice)
            .filter(m.FarmDevice.share_id == s.id,
                    m.FarmDevice.slot_id == slot,
                    m.FarmDevice.batch_id.isnot(None))
            .order_by(m.FarmDevice.updated_at.desc())
            .first()
        )
        if prior and prior.batch_id:
            b = db.get(m.CollectShareBatch, prior.batch_id)
            if (_batch_belongs_to(prior, b, slot)
                    and b and b.created_at and b.created_at >= today
                    and b.status in ACTIVE_BATCH_STATUSES + ("done",)):
                b.fingerprint = _slot_fp(slot)
                if device:
                    device.batch_id = b.id
                db.commit()
                return s, b, False
    elif not device:
        # 设备被停用/替换但批次还在活动：优先复用这个当天安卓批次，
        # 避免整池被一个孤儿批次锁住，重新扫码却提示“没有可分配的提问”。
        orphan = (
            db.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.share_id == s.id,
                    m.CollectShareBatch.fingerprint.like("abdev:%"),
                    m.CollectShareBatch.status.in_(ACTIVE_BATCH_STATUSES),
                    m.CollectShareBatch.created_at >= today)
            .order_by(m.CollectShareBatch.created_at.asc())
            .first()
        )
        if orphan:
            # 已被某台活动设备占用的批次不能当孤儿复用，否则会把别人的
            # 15 个 job 再次分给新设备。
            owner_id = (orphan.fingerprint or "").split(":", 1)[-1]
            owner = db.get(m.FarmDevice, owner_id) if owner_id else None
            if not (owner and owner.status == "active"
                    and owner.batch_id == orphan.id):
                return s, orphan, False
    fp = _slot_fp(slot) if slot else ANDROID_BATCH_FP
    s2, b, exhausted = _claim_batch(db, token, fp)
    if b and slot:
        # 码生成后、扫码前也要先占住该槽位，否则第二台手机会领到同一批。
        b.fingerprint = fp
        b.log = (b.log or [])[-200:] + [
            f"[{now_cn().strftime('%H:%M:%S')}] 批次预留给设备槽位 {slot}"
        ]
        if device:
            device.batch_id = b.id
        db.commit()
    elif b and device:
        b.fingerprint = f"abdev:{device.id}"
        b.log = (b.log or [])[-200:] + [
            f"[{now_cn().strftime('%H:%M:%S')}] 批次绑定到安卓设备 {device.id[-8:]}…"
        ]
        device.batch_id = b.id
        db.commit()
    return s2, b, exhausted


def _android_current_job(db: Session, device: m.FarmDevice,
                         batch: Optional[m.CollectShareBatch]) -> Optional[dict]:
    job = _farm_get_active_job(db, device.id)
    if not job:
        return None
    prompt = db.get(m.Prompt, job.prompt_id)
    return {
        "job_id": job.id, "prompt_id": job.prompt_id,
        "query_str": prompt.query_str if prompt else "",
        "platform_code": job.platform_code,
        "platform_name": (FARM_PLATFORM_RULES.get(job.platform_code) or {})
        .get("platform_name") or job.platform_code,
        "state": job.state, "started_at": (
            job.started_at.isoformat() if job.started_at else None),
        "error_code": job.error_code or "",
        "error_message": job.error_message or "",
    }


def _android_device_entry(db: Session, s: m.CollectShare,
                          device: m.FarmDevice) -> dict:
    """多设备列表的一项：设备 + 自己的批次/进度/当前任务/绑定码状态。"""
    batch = db.get(m.CollectShareBatch, device.batch_id) if device.batch_id else None
    progress = ({"completed": 0, "total": 0} if not batch
                else _farm_batch_progress(db, batch.id))
    batch_info = None
    if batch:
        batch_info = {
            "id": batch.id, "status": batch.status,
            "progress": progress,
            "job_states": _farm_job_states(db, batch.id),
            "summary": _farm_summary(db, [batch.id], progress["total"]),
        }
    online = bool(device.last_seen and
                  (now_cn() - device.last_seen).total_seconds() < 90)
    code = (
        db.query(m.FarmEnrollmentCode)
        .filter(m.FarmEnrollmentCode.share_id == s.id,
                m.FarmEnrollmentCode.status == "active",
                m.FarmEnrollmentCode.slot_id == (device.slot_id or ""))
        .order_by(m.FarmEnrollmentCode.created_at.desc())
        .first()
    )
    return {
        "device_id": device.id,
        "slot_id": device.slot_id or "",
        "device_name": device.name or "",
        "model": device.model or "",
        "android_version": device.android_version or "",
        "helper_version": device.helper_version or "",
        "adb_serial": device.adb_serial or "",
        "battery": device.battery,
        "screen_on": (bool(device.screen_on)
                      if device.screen_on is not None else None),
        "last_seen": (device.last_seen.isoformat()
                      if device.last_seen else None),
        "online": online,
        "device_batch_id": device.batch_id or "",
        "batch": batch_info,
        "current_job": _android_current_job(db, device, batch),
        "enrollment": {
            "slot_id": device.slot_id or "",
            "active": bool(code),
            "expires_at": (code.expires_at.isoformat()
                           if code and code.expires_at else None),
        },
    }


def _android_slots_payload(db: Session, s: m.CollectShare,
                           devices: list[m.FarmDevice],
                           today: datetime) -> list[dict]:
    """二维码槽位与绑定状态（不返回绑定码明文）。"""
    slots: dict[str, dict] = {}

    def entry(slot_id: str) -> dict:
        slot = slot_id or ""
        return slots.setdefault(slot, {
            "slot_id": slot, "device_id": "", "bound": False, "online": False,
            "batch_id": "", "qr_active": False, "qr_expires_at": None,
            "last_seen": None,
        })

    for device in devices:
        item = entry(device.slot_id or "")
        item.update({
            "device_id": device.id, "bound": True,
            "online": bool(device.last_seen and
                           (now_cn() - device.last_seen).total_seconds() < 90),
            "batch_id": device.batch_id or "",
            "last_seen": (device.last_seen.isoformat()
                          if device.last_seen else None),
        })
    codes = (
        db.query(m.FarmEnrollmentCode)
        .filter(m.FarmEnrollmentCode.share_id == s.id,
                m.FarmEnrollmentCode.status == "active")
        .all()
    )
    for code in codes:
        item = entry(code.slot_id or "")
        item["qr_active"] = True
        item["qr_expires_at"] = (code.expires_at.isoformat()
                                 if code.expires_at else None)
        if code.batch_id and not item["batch_id"]:
            item["batch_id"] = code.batch_id
    slot_batches = (
        db.query(m.CollectShareBatch)
        .filter(m.CollectShareBatch.share_id == s.id,
                m.CollectShareBatch.fingerprint.like(
                    f"{ANDROID_SLOT_FP_PREFIX}%"),
                m.CollectShareBatch.status.in_(ACTIVE_BATCH_STATUSES),
                m.CollectShareBatch.created_at >= today)
        .all()
    )
    for batch in slot_batches:
        slot = (batch.fingerprint or "")[len(ANDROID_SLOT_FP_PREFIX):]
        item = entry(slot)
        if not item["batch_id"]:
            item["batch_id"] = batch.id
    return list(slots.values())


@router.get("/{token}/android/status")
def android_status(token: str, request: Request, slot_id: str = "",
                   serial: str = "", db: Session = Depends(get_db)):
    """collect 页面「安卓 App 采集」Tab：返回本分享的绑定/环境/任务状态。

    - 传 slot_id 或 serial 时只返回该槽位的设备/批次（多手机独立状态）；
    - 不传时保留旧版“最新一台”顶层字段；
    - 任何情况下都附带 `devices`（全部设备）与 `slots`（槽位/绑定码状态）。
    """
    s = _get_share(db, token)
    slot = _slot_norm(slot_id) or _slot_from_serial(serial)
    batch = _android_status_batch(db, s, slot, serial=serial)
    # 已完成/已释放批次不要补建 FarmJob：否则被清理过的任务会被重新生成，
    # 汇总从「15 success / finished」退回「15 pending」。
    if batch and batch.status not in ("done", "released"):
        try:
            _farm_ensure_jobs(db, batch, s)
        except Exception as exc:  # noqa: BLE001 状态页不阻断
            log.warning("android status 补建 FarmJob 失败: %s", exc)
    device = _android_active_device(db, s.id, slot, serial=serial)
    base = str(request.base_url).rstrip("/")
    collect_url = f"{base}/app/collect.html?token={token}"
    today = start_of_today()
    all_devices = (
        db.query(m.FarmDevice)
        .filter(m.FarmDevice.share_id == s.id,
                m.FarmDevice.status == "active")
        .order_by(m.FarmDevice.last_seen.desc())
        .all()
    )
    devices = [_android_device_entry(db, s, d) for d in all_devices]
    slots = _android_slots_payload(db, s, all_devices, today)
    limit = _farm_max_devices()
    common = {
        "share": {"id": s.id, "note": s.note or ""},
        "devices": devices,
        "slots": slots,
        "device_count": len(all_devices),
        "device_limit": limit,
        "multi_device": True,
        "collect_url": collect_url,
    }
    progress = ({"completed": 0, "total": 0} if not batch
                else _farm_batch_progress(db, batch.id))
    batch_info = None
    if batch:
        states = _farm_job_states(db, batch.id)
        batch_info = {"id": batch.id, "progress": progress,
                      "job_states": states,
                      "summary": _farm_summary(db, [batch.id],
                                               progress["total"])}
    if not device:
        return {
            "status": "WAITING_ENROLLMENT", "online": False,
            "batch": batch_info,
            "device": None, "environment": None, "current_job": None,
            "device_batch_id": "", "logs": [],
            **common,
        }
    online = bool(device.last_seen and
                  (now_cn() - device.last_seen).total_seconds() < 90)
    job = _farm_get_active_job(db, device.id)
    platform_code = job.platform_code if job else ""
    if not platform_code and batch:
        first_job = (db.query(m.FarmJob)
                     .filter(m.FarmJob.batch_id == batch.id)
                     .order_by(m.FarmJob.created_at.asc()).first())
        platform_code = first_job.platform_code if first_job else ""
    env = _farm_environment_payload(device, platform_code=platform_code)
    current = _android_current_job(db, device, batch)
    env_status = env.get("status") or ("ENROLLED" if online else "HOST_OFFLINE")
    if not online:
        env_status = "HOST_OFFLINE"
    elif progress["total"] and progress["completed"] >= progress["total"]:
        env_status = "COMPLETED"
    return {
        "status": env_status,
        "online": online,
        "batch": batch_info,
        "device": env,
        "environment": env,
        "current_job": current,
        "device_batch_id": device.batch_id or "",
        "logs": env.get("logs") or [],
        **common,
    }


class AndroidEnrollmentBody(BaseModel):
    serial: str = ""
    slot_id: str = ""


@router.post("/{token}/android/enrollment-code")
def android_enrollment_code(token: str, request: Request,
                            payload: AndroidEnrollmentBody | None = None,
                            db: Session = Depends(get_db)):
    """生成 5 分钟一次性绑定码和二维码（绑定当前 share/batch）。

    多手机模式按请求体里的 `serial`（或 `slot_id`）绑定目标槽位：
    每台手机一个一次性码，刷新某槽位的码不会让其他槽位失效。
    """
    s = _get_share(db, token)
    serial = str((payload.serial if payload else "") or "").strip()
    slot = _slot_from_serial(serial) or _slot_norm(
        payload.slot_id if payload else "")
    if slot:
        # 设备上限：同槽位重绑不占新名额。
        device = _android_active_device(db, s.id, slot, serial=serial)
        if not device:
            active_count = (
                db.query(func.count(m.FarmDevice.id))
                .filter(m.FarmDevice.share_id == s.id,
                        m.FarmDevice.status == "active")
                .scalar()
            ) or 0
            if int(active_count) >= _farm_max_devices():
                raise HTTPException(
                    400,
                    f"本分享已绑定 {active_count} 台手机（上限 "
                    f"{_farm_max_devices()} 台），请先解绑或换分享")
    s, batch, exhausted = _android_claim_batch(db, token, slot)
    if exhausted or not batch:
        raise HTTPException(400, "本分享今天没有可分配的提问了")
    if batch.status == "done":
        raise HTTPException(400, "本分享今天的采集已完成，明天再来")
    try:
        _farm_ensure_jobs(db, batch, s)
    except Exception as exc:  # noqa: BLE001
        log.warning("生成绑定码前补建 FarmJob 失败: %s", exc)
    # 只撤销同一槽位（及旧版无槽位码）的活动绑定码，其他手机不受影响。
    revoke = db.query(m.FarmEnrollmentCode).filter(
        m.FarmEnrollmentCode.share_id == s.id,
        m.FarmEnrollmentCode.status == "active",
    )
    legacy_cond = or_(m.FarmEnrollmentCode.slot_id == "",
                      m.FarmEnrollmentCode.slot_id.is_(None))
    revoke = revoke.filter(
        or_(m.FarmEnrollmentCode.slot_id == slot, legacy_cond)
        if slot else legacy_cond)
    revoke.update({"status": "revoked"}, synchronize_session=False)
    db.commit()
    code, row = _farm_create_enrollment_code(
        db, s, batch, created_by="collect-page", slot_id=slot)
    from urllib.parse import quote
    enroll_url = (
        f"{str(request.base_url).rstrip('/')}/app/helper-enroll"
        f"?code={quote(code)}"
    )
    qr_png = ""
    try:
        import base64
        import io

        import qrcode
        image = qrcode.make(enroll_url)
        buf = io.BytesIO()
        image.save(buf, format="PNG")
        qr_png = "data:image/png;base64," + base64.b64encode(
            buf.getvalue()).decode("ascii")
    except Exception as exc:  # noqa: BLE001 无 qrcode 时仍返回链接
        log.warning("生成绑定二维码失败: %s", exc)
    return {
        "ok": True,
        "enrollment_url": enroll_url,
        "qr_png": qr_png,
        "expires_at": row.expires_at.isoformat() if row.expires_at else None,
        "batch_id": batch.id,
        "slot_id": row.slot_id or "",
        "job_total": _farm_batch_progress(db, batch.id)["total"],
    }


@router.get("/capabilities")
def share_capabilities():
    """公开能力探测：网页版工作台据此决定是否展示「继续用网页版」。

    生产镜像包含 Playwright 与 Chromium；若运行时损坏或被显式关闭，
    server_browser.available=false，分享页只保留桌面组件入口。
    必须定义在 /{token} 之前，否则会被单段动态路由吞掉。
    """
    installer = _installer_path()
    return {
        "server_browser": server_browser_status(),
        "desktop": {"available": installer.is_file()},
    }


@router.get("/{token}")
def open_share(token: str, fp: str, db: Session = Depends(get_db)):
    """打开分享页：按指纹领取一批（3 条）或返回该指纹已有批次。"""
    fp = (fp or "").strip()[:64]
    if not fp:
        raise HTTPException(400, "缺少浏览器指纹")
    s, batch, exhausted = _claim_batch(db, token, fp)
    if exhausted:
        return {"share": {"note": s.note}, "batch": None, "exhausted": True}
    assert batch is not None
    return {"share": {"note": s.note, "created_at": s.created_at.isoformat() if s.created_at else None},
            "batch": _batch_row(batch, _load_prompt_texts(db, batch.prompt_ids or [])),
            "prompt_platform_statuses": _prompt_platform_statuses(db, s, batch),
            "exhausted": False, "batch_size": BATCH_SIZE}


# --------------------------------------------------------------------------
# 桌面采集小组件：本机浏览器采集（用访客自己的 IP / 账号，降低平台风控）
# --------------------------------------------------------------------------
# 平台默认拟人间隔（秒）；execution_config 里的 desktop_interval/interval 优先
_DESKTOP_INTERVALS = {"qwen": [120, 300], "doubao": [90, 240]}
# 单条回答等待时间下限（秒）：DeepSeek/豆包有长思考/联网搜索阶段，且管理端可能存了旧值 120
_DESKTOP_TIMEOUT_FLOOR = {"deepseek": 300, "doubao": 300}
# 安装包位置：backend/data/downloads（本地与 Docker 数据卷一致），可用环境变量覆盖
_DESKTOP_EXE_NAME = "AnswerBitCollector.exe"


def _norm_fp(fp: str) -> str:
    fp = (fp or "").strip()[:64]
    if not re.fullmatch(r"[0-9a-fA-F_-]{8,64}", fp):
        raise HTTPException(400, "设备标识格式不正确")
    return fp


def _desktop_platforms(db: Session, s: m.CollectShare, prompt_ids: list[str]) -> list[dict]:
    """桌面组件可见的平台配置：只下发 chat_url / 选择器 / 间隔，绝不下发登录档案与密钥。"""
    from ..collector_browser import merge_platform_selectors

    plats = _required_platforms(db, s, prompt_ids)
    cfgs = {
        c.platform_code: (c.execution_config or {})
        for c in db.query(m.BrandPlatformConfig)
        .filter(m.BrandPlatformConfig.brand_id == s.brand_id)
        .all()
    }
    out = []
    for p in plats:
        ec = cfgs.get(p["code"]) or {}
        selectors = merge_platform_selectors(p["code"], ec.get("selectors"))
        interval = (
            ec.get("desktop_interval")
            or ec.get("interval")
            or _DESKTOP_INTERVALS.get(p["code"], [45, 120])
        )
        try:
            lo, hi = float(interval[0]), float(interval[1])
        except (TypeError, ValueError, IndexError):
            lo, hi = 45.0, 120.0
        if lo > hi:
            lo, hi = hi, lo
        try:
            timeout = int(ec.get("timeout") or 120)
        except (TypeError, ValueError):
            timeout = 120
        timeout = max(timeout, _DESKTOP_TIMEOUT_FLOOR.get(p["code"], 120))
        try:
            ready_timeout = int(
                selectors.get("ready_timeout") or ec.get("ready_timeout") or 20)
        except (TypeError, ValueError):
            ready_timeout = 20
        try:
            ready_timeout_cold = int(
                selectors.get("ready_timeout_cold")
                or ec.get("ready_timeout_cold") or ready_timeout)
        except (TypeError, ValueError):
            ready_timeout_cold = ready_timeout
        try:
            share_deadline_secs = float(
                selectors.get("share_deadline_secs")
                or ec.get("share_deadline_secs") or 30)
        except (TypeError, ValueError):
            share_deadline_secs = 30.0
        out.append({
            "code": p["code"], "name": p["name"], "chat_url": p.get("chat_url") or "",
            "selectors": selectors,
            "timeout": timeout,
            # 页面就绪预算：Kimi 默认 35 秒，冷启动 45 秒；其他平台 20 秒
            "ready_timeout": max(5, ready_timeout),
            "ready_timeout_cold": max(5, ready_timeout_cold),
            "share_deadline_secs": max(10.0, share_deadline_secs),
            # 本机组件不按服务器节奏跑，给一个更保守的下限
            "interval": [max(15.0, lo), max(15.0, hi)],
        })
    return out


@router.get("/{token}/desktop/config")
def desktop_config(token: str, fp: str, db: Session = Depends(get_db)):
    """桌面小组件领取/续用批次，并取回本机采集所需的平台配置。"""
    fp = _norm_fp(fp)
    s, batch, exhausted = _claim_batch(db, token, fp)
    if exhausted or batch is None:
        return {"exhausted": True, "share": {"note": s.note},
                "batch": None, "prompts": {}, "platforms": [],
                "prompt_needed_platforms": {}}
    prompts = _load_prompt_texts(db, batch.prompt_ids or [])
    pids = batch.prompt_ids or []
    return {
        "share": {"note": s.note, "created_at": s.created_at.isoformat() if s.created_at else None},
        "batch": _batch_row(batch, prompts),
        "prompts": prompts,
        "platforms": _desktop_platforms(db, s, pids),
        "prompt_needed_platforms": _prompt_needed_platforms(db, s, pids),
        "prompt_platform_statuses": _prompt_platform_statuses(db, s, batch),
        "exhausted": False,
    }


class DesktopStartBody(BaseModel):
    fp: str
    run_id: str = ""


@router.post("/{token}/desktop/start")
def desktop_start(token: str, payload: DesktopStartBody, db: Session = Depends(get_db)):
    """桌面组件开始采集：只置状态与日志，真正执行在访客本机。"""
    fp = _norm_fp(payload.fp)
    s = _get_share(db, token)
    release_previous_day_assignment_batches(
        db, brand_id=s.brand_id, active_ids=set(_RUNNING),
    )
    batch = _active_batch(db, s.id, fp)
    if not batch:
        raise HTTPException(404, "没有进行中的批次，请先在小组件里重新连接任务")
    if batch.status == "failed" and batch.done_at:
        left = (batch.done_at + COOLDOWN) - now_cn()
        if left.total_seconds() > 0:
            mm, ss = divmod(int(left.total_seconds()), 60)
            raise HTTPException(
                400, f"上次采集触发平台风控，冷却中：还剩约 {mm} 分 {ss} 秒，"
                     "期间请勿重新采集，避免加重风控")
    batch.adapter = "browser"
    batch.profile_dir = f"desktop:{fp[:32]}"   # 标记为本机采集，不占用服务器档案目录
    batch.status = "running"
    batch.log = (batch.log or [])[-200:] + [
        f"[{now_cn().strftime('%H:%M:%S')}] 桌面小组件开始采集"
        f"（设备 {fp[:8]}… · 本机浏览器）"
    ]
    db.commit()
    return {"ok": True, "status": "running"}


class DesktopPlatformResult(BaseModel):
    platform: str
    status: str = "failed"          # success | failed | skipped
    answer_text: str = ""
    links: list[str] = []
    share_url: str = ""
    # 分享链接抓取元数据：status/source/attempt/adapter/share_id/errors
    share_capture: dict = {}
    error: str = ""
    # 采集器是否确认「生成完成」；False = 等到总超时按当前内容返回，需要补采
    complete: bool = True
    # 完成判据来源：stream（网络层）/ dom（正文稳定）/ timeout
    completion_source: str = ""


class DesktopPromptResult(BaseModel):
    fp: str
    run_id: str = ""
    prompt_id: str
    platforms: list[DesktopPlatformResult] = []


@router.post("/{token}/desktop/result")
def desktop_result(token: str, payload: DesktopPromptResult, db: Session = Depends(get_db)):
    """桌面组件回传一条提问在各平台的采集结果：服务端统一解析品牌提及并入库。"""
    fp = _norm_fp(payload.fp)
    s = _get_share(db, token)
    batch = _active_batch(db, s.id, fp)
    if not batch:
        raise HTTPException(404, "没有进行中的批次，请先在小组件里重新连接任务")
    if payload.prompt_id not in (batch.prompt_ids or []):
        raise HTTPException(400, "提问不在本批任务里")
    prompt = db.get(m.Prompt, payload.prompt_id)
    if not prompt:
        raise HTTPException(404, "提问不存在")
    brand = db.get(m.Brand, prompt.brand_id)
    if not brand:
        raise HTTPException(404, "品牌不存在")

    cfg_by_code = {p["code"]: p for p in _desktop_platforms(db, s, batch.prompt_ids or [])}
    allowed = set(cfg_by_code)

    from ..collector import successful_platforms as _ok_plats
    # 只认本批次创建之后的成功回答：历史成功不算，否则新一天的采集会被当成
    # “补采已有成功”而丢弃回传正文（2026-11-05 修复）
    already = _ok_plats(db, brand.id, [payload.prompt_id],
                        since=batch.created_at).get(payload.prompt_id, set()) & allowed

    new_ids: list[tuple[str, str]] = []
    successes: set[str] = set(already)
    failures: list[tuple[str, str, str]] = []
    not_applicable: set[str] = set()
    reported_statuses: dict[str, dict] = {}
    for pr in payload.platforms:
        code = (pr.platform or "").strip()
        if code not in allowed:
            continue
        # 补采回传「已有成功 / skipped」：计入成功，不再重复入库
        if code in already or (pr.status == "skipped" and "已有成功回答" in (pr.error or "")):
            successes.add(code)
            reported_statuses[code] = {"status": "success", "error": ""}
            continue
        # 百度AI+ 没有 AI 总结是“该 query 无此平台回答”，不是采集失败：
        # 记为 not_applicable，不阻塞批次完成（仍保留平台结果为跳过供后台查看）。
        if (code == "baidu_ai" and pr.status not in ("success", "skipped")
                and any(k in (pr.error or "")
                        for k in ("未取得百度AI+总结", "未出现 AI 总结"))):
            not_applicable.add(code)
            reported_statuses[code] = {
                "status": "skipped",
                "error": "该 query 无百度AI+总结（页面未出现 AI 卡片，不阻塞批次）",
            }
            continue
        text = (pr.answer_text or "").strip()[:100_000]
        if pr.status == "success" and text:
            truncated, reason = answer_quality.looks_truncated(text, code)
            is_complete = bool(pr.complete) and not truncated
            if not pr.complete:
                reason = "采集器未确认生成完成（等到总超时按当前内容返回）"
            # 同一批次内已有「不完整」记录时先清掉（无论本次是否完整），
            # 避免反复补采叠加重复记录，或补采成功后仍残留一条截断红标
            stale = (db.query(m.AnswerRecord)
                     .filter(m.AnswerRecord.brand_id == brand.id,
                             m.AnswerRecord.prompt_id == payload.prompt_id,
                             m.AnswerRecord.platform_code == code,
                             m.AnswerRecord.collected_at >= batch.created_at,
                             func.coalesce(m.AnswerRecord.is_complete, 1) == 0)
                     .all())
            for old in stale:
                db.query(m.AnswerMention).filter(
                    m.AnswerMention.answer_id == old.id).delete()
                db.query(m.Citation).filter(
                    m.Citation.answer_id == old.id).delete()
                db.query(m.ProductCard).filter(
                    m.ProductCard.answer_id == old.id).delete()
                db.delete(old)
            cites = _citations_from_links(
                pr.links, cfg_by_code[code].get("chat_url") or "", code)
            raw = collector.RawAnswer(
                answer_text=text, citations=cites,
                share_url=(pr.share_url or "").strip()[:1000],
                share_capture=(pr.share_capture or {}),
            )
            rec = collector.write_answer(
                db, brand, prompt, raw, code, is_complete=is_complete,
            )
            new_ids.append((brand.id, rec.id))
            if is_complete:
                successes.add(code)
                reported_statuses[code] = {"status": "success", "error": ""}
            else:
                failures.append((code, "failed", f"疑似回答截断：{reason}；已标记补采"))
                reported_statuses[code] = {
                    "status": "failed",
                    "error": f"疑似回答截断：{reason}；已标记补采",
                }
        elif pr.status == "skipped":
            failures.append((code, "skipped", pr.error or "平台未配置对话页地址"))
            reported_statuses[code] = {
                "status": "skipped",
                "error": (pr.error or "平台未配置对话页地址")[:500],
            }
        else:
            failures.append((code, "failed", pr.error or "未抓到回答"))
            reported_statuses[code] = {
                "status": "failed",
                "error": (pr.error or "未抓到回答")[:500],
            }

    prompt_status = sync_prompt_platform_results(
        db, batch, payload.prompt_id,
        reported_statuses=reported_statuses,
        allowed=allowed,
        successes=successes,
        failures=failures,
        not_applicable=not_applicable,
    )
    line = (
        f"[{now_cn().strftime('%H:%M:%S')}] 提问 {payload.prompt_id[-8:]}："
        f"{prompt_status}（成功平台 {len(successes)} 个"
        + (f"，失败 {len(failures)} 个" if failures else "")
        + (f"，无AI总结 {len(not_applicable)} 个" if not_applicable else "")
        + "）"
    )
    batch.log = (batch.log or [])[-200:] + [line]

    db.commit()

    return {"ok": True, "prompt_status": prompt_status,
            "records": len(new_ids), "platforms": sorted(successes)}


class DesktopFinishBody(BaseModel):
    fp: str
    run_id: str = ""
    aborted: bool = False       # 风控/登录失效导致的中止
    manual_stop: bool = False   # 用户主动停止
    reason: str = ""


@router.post("/{token}/desktop/finish")
def desktop_finish(token: str, payload: DesktopFinishBody, db: Session = Depends(get_db)):
    """桌面组件结束本轮：按完成度收尾批次，并触发一次指标重算。"""
    fp = _norm_fp(payload.fp)
    s = _get_share(db, token)
    batch = _active_batch(db, s.id, fp)
    if not batch:
        return {"ok": True, "status": "none"}
    results = dict(batch.prompt_results or {})
    pending = [pid for pid in (batch.prompt_ids or []) if results.get(pid) != "success"]
    if payload.aborted:
        batch.status = "failed"
        batch.done_at = now_cn()
        tail = "风控/登录态异常，本批中止；未完成项保留，请人工处理后重试"
    elif payload.manual_stop:
        batch.status = "incomplete"
        batch.done_at = None
        tail = "已手动停止；未完成项保留，可再次开始补采"
    elif pending:
        batch.status = "incomplete"
        batch.done_at = None
        tail = (
            f"本批执行结束但仍有 {len(pending)} 个未完成项；"
            "指纹锁和原 query 保留，必须补采成功后才能进入下一批"
        )
    else:
        batch.status = "done"
        batch.done_at = now_cn()
        tail = "本批采集完成，分配数据已释放"
    batch.log = (batch.log or [])[-200:] + [
        f"[{now_cn().strftime('%H:%M:%S')}] {tail}"
        + (f"（{payload.reason[:120]}）" if payload.reason else "")
    ]
    db.commit()

    return {"ok": True, "status": batch.status, "pending": len(pending)}


class DesktopLogBody(BaseModel):
    fp: str
    lines: list[str] = []


@router.post("/{token}/desktop/log")
def desktop_log(token: str, payload: DesktopLogBody, db: Session = Depends(get_db)):
    """本机日志同步到管理台批次日志，便于远程排查。"""
    fp = _norm_fp(payload.fp)
    s = _get_share(db, token)
    batch = _active_batch(db, s.id, fp)
    if not batch:
        return {"ok": False}
    lines = [(x or "").strip()[:500] for x in (payload.lines or []) if (x or "").strip()][-30:]
    if lines:
        batch.log = (batch.log or [])[-200:] + lines
        db.commit()
    return {"ok": True, "count": len(lines)}


class DesktopVerificationBody(BaseModel):
    fp: str
    verification: dict = {}


_VERIFICATION_FIELDS = {
    "status", "verification_platform", "verification_platform_name",
    "verification_prompt_id", "verification_query", "verification_type",
    "verification_reason", "verification_phase", "verification_started_at",
    "verification_deadline_at", "verification_remaining_secs",
    "verification_screenshot", "verification_attempt",
    "verification_browser_open", "verification_check_failed",
    "verification_check_message", "verification_result", "resolved_at",
}


@router.post("/{token}/desktop/verification")
def desktop_verification(token: str, payload: DesktopVerificationBody,
                         db: Session = Depends(get_db)):
    """桌面端同步人工验证状态；只接收白名单字段，不接收正文/Cookie/账号。

    状态存进批次 platform_results 的保留键 __verification__，不新增数据库列；
    后台「分配采集 · 统计」据此展示「等待人工验证」。
    """
    fp = _norm_fp(payload.fp)
    s = _get_share(db, token)
    batch = _active_batch(db, s.id, fp)
    if not batch:
        return {"ok": False}
    verification = dict(payload.verification or {})
    platform_results = dict(batch.platform_results or {})
    clean: dict = {}
    for key in _VERIFICATION_FIELDS:
        if key in verification and verification[key] is not None:
            value = verification[key]
            if isinstance(value, (int, float, bool)):
                clean[key] = value
            else:
                clean[key] = str(value)[:500]
    if clean:
        # 合并而不是整体替换：保留服务端上传的截图路径/上传时间。
        merged = dict(platform_results.get("__verification__") or {})
        if (clean.get("status") == "needs_verification"
                and merged.get("verification_started_at")
                != clean.get("verification_started_at")):
            # 新的一次验证：旧截图仍在磁盘供审计，但不再作为本次验证的预览图。
            for _key in ("verification_screenshot_server",
                         "verification_screenshot_uploaded_at",
                         "verification_screenshot_attempt",
                         "verification_screenshot_started_at"):
                merged.pop(_key, None)
        merged.update(clean)
        platform_results["__verification__"] = merged
        status = clean.get("status") or "needs_verification"
        if status == "resolved":
            line = (f"[{now_cn().strftime('%H:%M:%S')}] 人工验证已结束："
                    f"{clean.get('verification_result') or 'unknown'}")
        else:
            line = (
                f"[{now_cn().strftime('%H:%M:%S')}] 检测到人工验证"
                f"（{clean.get('verification_platform_name') or clean.get('verification_platform') or '平台'} · "
                f"{clean.get('verification_type') or 'verification'}）：采集已暂停，等待真人处理"
            )
        batch.log = (batch.log or [])[-200:] + [line]
    else:
        platform_results.pop("__verification__", None)
    batch.platform_results = platform_results
    db.commit()
    return {"ok": True}


# ---- 验证码截图上传/预览：服务端生成文件名，桌面端只传二进制 ----
def _safe_segment(value, default: str = "na", limit: int = 80) -> str:
    text = re.sub(r"[^0-9A-Za-z_.-]+", "_", str(value or "")).strip("._-")
    return (text or default)[:limit]


def _verification_shot_dir(share_id: str, batch_id: str, fp: str,
                           platform: str, prompt_id: str) -> Path:
    return (VERIFICATION_SHOT_ROOT
            / _safe_segment(share_id)
            / _safe_segment(batch_id)
            / _safe_segment(fp, limit=32)
            / _safe_segment(platform, default="platform")
            / _safe_segment(prompt_id, default="prompt"))


def _image_suffix(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return ".png"
    if data.startswith(b"\xff\xd8\xff"):
        return ".jpg"
    return ""


def _media_type_for(path: Path) -> str:
    return "image/png" if path.suffix.lower() == ".png" else "image/jpeg"


def _int_or(value, default: int = 1) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _shot_from_meta(ver: dict) -> Path | None:
    """只返回“当前 attempt”的截图；旧 attempt/无当前元数据一律不展示。"""
    if not ver:
        return None
    rel = str(ver.get("verification_screenshot_server") or "").strip()
    if not rel:
        return None
    current_attempt = _int_or(ver.get("verification_attempt"), 1)
    # 兼容旧数据：没有 screenshot_attempt 视为 attempt 1。
    saved_attempt = _int_or(ver.get("verification_screenshot_attempt"), 1)
    if saved_attempt != current_attempt:
        return None
    current_started = str(ver.get("verification_started_at") or "")
    saved_started = str(ver.get("verification_screenshot_started_at") or "")
    if saved_started and current_started and saved_started != current_started:
        return None
    try:
        root = VERIFICATION_SHOT_ROOT.resolve()
        path = (root / rel).resolve()
        path.relative_to(root)
    except (OSError, ValueError):
        return None
    return path if path.is_file() else None


def _cleanup_verification_shots(share_id: str) -> int:
    """删除超过保留期的截图，避免磁盘无限增长；默认 7 天。"""
    root = VERIFICATION_SHOT_ROOT / _safe_segment(share_id)
    if not root.exists():
        return 0
    cutoff = time.time() - VERIFICATION_SHOT_RETENTION_SECS
    removed = 0
    for path in root.rglob("*"):
        try:
            if path.is_file() and path.stat().st_mtime < cutoff:
                path.unlink(missing_ok=True)
                removed += 1
        except OSError:
            continue
    for folder in sorted((p for p in root.rglob("*") if p.is_dir()),
                         key=lambda p: len(p.parts), reverse=True):
        try:
            folder.rmdir()
        except OSError:
            pass
    return removed


def _verification_payload(batch: m.CollectShareBatch,
                          share: m.CollectShare) -> dict:
    """批次验证状态 + 后台可预览/下载的服务端截图地址。"""
    ver = dict((batch.platform_results or {}).get("__verification__") or {})
    if not ver:
        return {}
    # 只按当前 attempt 的元数据返回；不再回退到 batch 下最新文件。
    path = _shot_from_meta(ver)
    if path is not None:
        base = (f"/api/admin/collect-assign/batches/{batch.id}"
                f"/verification-shot?brand_id={share.brand_id}")
        ver["shot_url"] = base
        ver["shot_download_url"] = base + "&download=1"
    return ver


@router.post("/{token}/desktop/verification-shot")
async def desktop_verification_shot(token: str, request: Request, fp: str,
                                    platform: str = "", prompt_id: str = "",
                                    attempt: int = 0, started_at: str = "",
                                    db: Session = Depends(get_db)):
    """桌面端上传验证码截图（PNG/JPEG，≤5MB）。

    身份沿用分配采集 token + 设备指纹；文件名由服务端生成，客户端不能传路径。
    截图按 share/batch/fingerprint/平台/问题 分目录保存，文件名带 attempt，
    并与 verification_started_at 绑定；旧 attempt 不会作为当前截图展示。
    默认保留 7 天。
    """
    fp_norm = _norm_fp(fp)
    s = _get_share(db, token)
    batch = _active_batch(db, s.id, fp_norm)
    if not batch:
        raise HTTPException(404, "没有进行中的批次")
    # 上传必须绑定当前人工验证状态，防止任意活动批次被替换截图。
    verification = ((batch.platform_results or {}).get("__verification__") or {})
    status = verification.get("status") or ""
    if status not in ("needs_verification", "waiting_verification_resume",
                      "manual_paused"):
        raise HTTPException(409, "no_active_verification")
    if (platform or "") != (verification.get("verification_platform") or ""):
        raise HTTPException(409, "verification_platform_mismatch")
    if (prompt_id or "") != (verification.get("verification_prompt_id") or ""):
        raise HTTPException(409, "verification_prompt_mismatch")
    if prompt_id and prompt_id not in (batch.prompt_ids or []):
        raise HTTPException(400, "提问不在本批任务里")
    current_attempt = _int_or(verification.get("verification_attempt"), 1)
    current_started = str(verification.get("verification_started_at") or "")
    if attempt and int(attempt) != current_attempt:
        raise HTTPException(409, "verification_attempt_mismatch")
    if started_at and current_started and started_at != current_started:
        raise HTTPException(409, "verification_started_at_mismatch")
    try:
        declared_size = int(request.headers.get("content-length") or 0)
    except (TypeError, ValueError):
        declared_size = 0
    if declared_size > VERIFICATION_SHOT_MAX_BYTES:
        raise HTTPException(413, "验证码截图超过 5MB")
    # 流式读取并限制总大小，避免 chunked/无 content-length 的超大请求占满内存。
    chunks: list[bytes] = []
    total = 0
    async for chunk in request.stream():
        total += len(chunk)
        if total > VERIFICATION_SHOT_MAX_BYTES:
            raise HTTPException(413, "验证码截图超过 5MB")
        chunks.append(chunk)
    body = b"".join(chunks)
    if len(body) > VERIFICATION_SHOT_MAX_BYTES:
        raise HTTPException(413, "验证码截图超过 5MB")
    suffix = _image_suffix(body)
    if not suffix:
        raise HTTPException(415, "仅支持 PNG/JPEG 格式的验证码截图")
    folder = _verification_shot_dir(
        s.id, batch.id, fp_norm, platform, prompt_id)
    folder.mkdir(parents=True, exist_ok=True)
    filename = (
        f"{time.strftime('%Y%m%d-%H%M%S')}-attempt-{current_attempt}"
        f"-{secrets.token_hex(4)}{suffix}"
    )
    final_path = folder / filename
    tmp_path = folder / f"{filename}.tmp"
    tmp_path.write_bytes(body)
    os.replace(tmp_path, final_path)
    rel = final_path.relative_to(VERIFICATION_SHOT_ROOT).as_posix()
    platform_results = dict(batch.platform_results or {})
    ver = dict(platform_results.get("__verification__") or {})
    ver["verification_screenshot_server"] = rel
    ver["verification_screenshot_uploaded_at"] = now_cn().isoformat()
    ver["verification_screenshot_attempt"] = current_attempt
    ver["verification_screenshot_started_at"] = current_started
    platform_results["__verification__"] = ver
    batch.platform_results = platform_results
    batch.log = (batch.log or [])[-200:] + [
        f"[{now_cn().strftime('%H:%M:%S')}] 已收到验证码截图："
        f"{platform or '平台'} · {prompt_id[-8:] if prompt_id else '-'}"
    ]
    db.commit()
    _cleanup_verification_shots(s.id)
    return {"ok": True, "bytes": len(body), "filename": filename,
            "attempt": current_attempt,
            "url": f"/api/collect-share/{token}/desktop/verification-shot?fp={fp_norm}"}


@router.get("/{token}/desktop/verification-shot")
def get_desktop_verification_shot(token: str, fp: str,
                                  db: Session = Depends(get_db)):
    """桌面端/远程查看最近一次验证码截图（token + 指纹身份）。"""
    fp_norm = _norm_fp(fp)
    s = _get_share(db, token)
    batch = _active_batch(db, s.id, fp_norm)
    if not batch:
        raise HTTPException(404, "没有进行中的批次")
    # 必须先清理过期文件，再查找当前 attempt 截图；否则唯一截图过期时会把
    # 已删除的文件交给 FileResponse，导致 500。
    _cleanup_verification_shots(s.id)
    ver = (batch.platform_results or {}).get("__verification__") or {}
    path = _shot_from_meta(ver)
    if path is None:
        raise HTTPException(404, "当前验证还没有验证码截图")
    return FileResponse(path, media_type=_media_type_for(path),
                        headers={"Cache-Control": "no-store"})


@admin_router.get("/collect-assign/batches/{batch_id}/verification-shot")
def admin_verification_shot(batch_id: str, brand_id: str | None = None,
                            download: int = 0, db: Session = Depends(get_db)):
    """后台预览/下载人工验证截图；按品牌隔离。"""
    batch = db.get(m.CollectShareBatch, batch_id)
    if not batch:
        raise HTTPException(404, "批次不存在")
    share = db.get(m.CollectShare, batch.share_id)
    if not share:
        raise HTTPException(404, "分享不存在")
    _assert_brand_scope(share, brand_id)
    _cleanup_verification_shots(share.id)
    ver = (batch.platform_results or {}).get("__verification__") or {}
    path = _shot_from_meta(ver)
    if path is None:
        raise HTTPException(404, "当前验证还没有验证码截图")
    if download:
        return FileResponse(path, media_type=_media_type_for(path),
                            filename=path.name)
    return FileResponse(path, media_type=_media_type_for(path),
                        headers={"Cache-Control": "no-store"})


# 安装包下载：网页版工作台「下载桌面组件」入口
def _installer_path() -> Path:
    env = (os.getenv("GEO_DESKTOP_INSTALLER") or "").strip()
    if env:
        return Path(env)
    return Path(__file__).resolve().parents[2] / "data" / "downloads" / _DESKTOP_EXE_NAME


_INSTALLER_HASH_CACHE: dict[str, tuple[int, int, str]] = {}


def _sha256_file(path: Path) -> str:
    """安装包 SHA-256（按 size+mtime 缓存，避免每次开弹窗都重算 90MB）。"""
    try:
        stat = path.stat()
    except OSError:
        return ""
    key = str(path)
    cached = _INSTALLER_HASH_CACHE.get(key)
    if cached and cached[0] == stat.st_size and cached[1] == stat.st_mtime_ns:
        return cached[2]
    try:
        digest = hashlib.sha256()
        with open(path, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                digest.update(chunk)
        value = digest.hexdigest()
    except OSError:
        return ""
    _INSTALLER_HASH_CACHE[key] = (stat.st_size, stat.st_mtime_ns, value)
    return value


@router.get("/download/collector/info")
def desktop_installer_info():
    p = _installer_path()
    ok = p.is_file()
    stat = p.stat() if ok else None
    return {
        "available": ok,
        "size": stat.st_size if stat else 0,
        "sha256": _sha256_file(p) if ok else "",
        "filename": "AnswerBit采集小组件.exe",
        # 下载页版本跟着已发布的安装包走；0.1.62 已打包到 data/downloads。
        "version": "0.1.62",
        "built_at": (
            datetime.fromtimestamp(stat.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
            if stat else ""
        ),
    }


@router.get("/download/collector")
def download_desktop_collector():
    p = _installer_path()
    if not p.is_file():
        raise HTTPException(
            404,
            "桌面组件安装包尚未发布：请管理员运行 desktop/build.ps1 生成，"
            "并放到 backend/data/downloads/AnswerBitCollector.exe",
        )
    return FileResponse(
        str(p),
        filename="AnswerBit采集小组件.exe",
        media_type="application/vnd.microsoft.portable-executable",
    )


class StartBody(BaseModel):
    fp: str
    adapter: str = "browser"   # 仅支持 browser（分配采集不做 AI 接口采集）
    headless: bool = False     # 采集浏览器是否无头运行；工作台默认有头（勾选框透传）


@router.post("/{token}/start")
def start_batch(token: str, payload: StartBody, db: Session = Depends(get_db)):
    fp = (payload.fp or "").strip()[:64]
    s = _get_share(db, token)
    batch = (db.query(m.CollectShareBatch)
             .filter(m.CollectShareBatch.share_id == s.id,
                     m.CollectShareBatch.fingerprint == fp,
                     m.CollectShareBatch.status.in_(ACTIVE_BATCH_STATUSES))
             .order_by(m.CollectShareBatch.created_at.desc())
             .first())
    if not batch:
        raise HTTPException(404, "没有进行中的批次，请刷新页面重新领取")
    if batch.id in _RUNNING or batch.status == "running":
        return {"ok": True, "status": "running"}
    if payload.adapter != "browser":
        raise HTTPException(400, "分配采集仅支持浏览器通道，请先完成登录配置")
    status = server_browser_status()
    if not status["available"]:
        raise HTTPException(
            400,
            f"服务器浏览器采集不可用：{status['reason']}。请改用桌面小组件领取本批任务",
        )
    # 风控冷却：风控中止后 10 分钟内不允许重新启动（防止绕过页面倒计时直接调接口）
    if batch.status == "failed" and batch.done_at:
        left = (batch.done_at + COOLDOWN) - now_cn()
        if left.total_seconds() > 0:
            mm, ss = divmod(int(left.total_seconds()), 60)
            raise HTTPException(
                400, f"上次采集触发平台风控，冷却中：还剩约 {mm} 分 {ss} 秒，"
                     "期间请勿重新采集，避免加重风控")

    # 完成配置才允许采集：批次涉及的平台必须全部按指纹完成登录
    platforms = _required_platforms(db, s, batch.prompt_ids or [])
    missing = [p["code"] for p in _platform_states(platforms, fp) if not p["configured"]]
    if missing:
        raise HTTPException(400, f"还有平台未完成登录配置：{', '.join(missing)}，请先配置再开始采集")

    # 指纹 → 专属浏览器档案目录（保留该访客的浏览器登录信息）
    profile_dir = _profile_dir(fp)
    os.makedirs(profile_dir, exist_ok=True)

    batch.adapter = "browser"
    batch.profile_dir = profile_dir
    batch.status = "running"
    batch.log = (batch.log or []) + [
        f"[{now_cn().strftime('%H:%M:%S')}] 批次启动：{len(batch.prompt_ids or [])} 条提问 · "
        f"浏览器通道（指纹 {fp[:8]}… · {'无头' if payload.headless else '有头'}）"
    ]
    db.commit()

    _RUNNING.add(batch.id)
    stop_evt = threading.Event()
    _STOP_EVENTS[batch.id] = stop_evt
    threading.Thread(target=_run_batch, args=(batch.id, bool(payload.headless), stop_evt), daemon=True).start()
    return {"ok": True, "status": "running"}


def _run_batch(batch_id: str, headless: bool = False, stop_evt: threading.Event | None = None) -> None:
    logs: list[str] = []

    def log(msg: str) -> None:
        logs.append(f"[{now_cn().strftime('%H:%M:%S')}] {msg}")
        try:
            with SessionLocal() as s:
                b = s.get(m.CollectShareBatch, batch_id)
                if b:
                    b.log = (b.log or []) + logs[-1:]
                    s.commit()
        except Exception:  # noqa: BLE001
            pass

    aborted = False
    stopped = False   # 手动停止（区别于风控中止：不触发 10 分钟冷却）
    incomplete_reason = ""
    try:
        import random
        import time as _t

        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            pids = list(b.prompt_ids or []) if b else []
            profile_dir = (b.profile_dir if b else "") or ""
            results = dict(b.prompt_results or {}) if b else {}
        log(f"共 {len(pids)} 条，逐条采集中…")
        attempted = 0
        for i, pid in enumerate(pids, 1):
            if stop_evt is not None and stop_evt.is_set():
                stopped = True
                break
            with SessionLocal() as s:
                b = s.get(m.CollectShareBatch, batch_id)
                results = dict(b.prompt_results or {}) if b else {}
            if results.get(pid) == "success":
                log(f"—— 第 {i}/{len(pids)} 条 ——")
                log("完成：此前的成功结果已保留，本次不重复采集")
                continue
            incomplete_reason = ""
            # 拟人间隔：连续提问触发平台频率风控（如千问滑块），条与条之间随机停一会
            if attempted > 0:
                gap = random.uniform(15, 30)
                log(f"等待 {gap:.0f} 秒（拟人间隔，降低触发风控概率）…")
                # 等待期间也响应停止：Event.wait 等价于可打断的 sleep
                if stop_evt is not None and stop_evt.wait(gap):
                    stopped = True
                    break
                _t.sleep(0)
            attempted += 1
            log(f"—— 第 {i}/{len(pids)} 条 ——")
            hard = ""
            try:
                st = collector.run_single_prompt(pid, "browser", log_fn=log, profile_dir=profile_dir,
                                                 headless=headless)
                hard = (st or {}).get("hard_stop") or ""
                result_status = _prompt_result(st)
                _save_prompt_result(batch_id, pid, result_status)
                if result_status == "success":
                    log(f"完成：新增 {st.get('records', 0)} 条回答，引用 {st.get('citations', 0)} 条")
                else:
                    incomplete_reason = (
                        st.get("last_error")
                        or f"成功 {st.get('records', 0)}、失败 {st.get('errors', 0)}、"
                           f"跳过 {st.get('skipped_platforms', 0)}"
                    )
                    log(f"{'跳过' if result_status == 'skipped' else '失败'}：{incomplete_reason}")
            except SystemExit as e:
                incomplete_reason = str(e)
                _save_prompt_result(batch_id, pid, "failed")
                log(f"失败：{e}")
            except Exception as exc:  # noqa: BLE001
                incomplete_reason = str(exc)
                _save_prompt_result(batch_id, pid, "failed")
                log(f"失败：{exc}")
            if hard:
                # 触发风控/登录失效：立即中止本批，绝不接着采下一条（只会加重风控）
                from ..failures import LABELS as _FL
                log(f"⚠ 触发{_FL.get(hard, hard)}，本批剩余提问已中止；"
                    "未采集的提问保留在批次中，建议等 10 分钟以上再在本页重试")
                aborted = True
                break
            if incomplete_reason:
                log("本条未完成，继续处理本批剩余提问；结束后失败项会重新进入待分配池")
        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            if b:
                results = dict(b.prompt_results or {})
                pending = [pid for pid in (b.prompt_ids or []) if results.get(pid) != "success"]
                if stopped:
                    b.status = "incomplete"
                    b.done_at = None
                    b.log = (b.log or []) + [
                        "已手动停止采集；未完成项保留，全部成功前不能进入下一批"
                    ]
                elif aborted:
                    b.status = "failed"
                    b.done_at = now_cn()   # 风控冷却起点：前端/后端据此锁定 10 分钟
                    b.log = (b.log or []) + [
                        "本批因平台风控中止；未完成项保留，全部成功前不能进入下一批"
                    ]
                elif pending:
                    b.status = "incomplete"
                    b.done_at = None
                    b.log = (b.log or []) + [
                        f"本批执行结束但仍有 {len(pending)} 个未完成项；"
                        "指纹锁和原 query 保留，补采成功前不能进入下一批"
                    ]
                else:
                    b.status = "done"
                    b.done_at = now_cn()
                    b.log = (b.log or []) + ["本批采集完成，分配数据已释放"]
                s.commit()
    except Exception as exc:  # noqa: BLE001
        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            if b:
                b.status = "incomplete"
                b.done_at = None
                b.log = (b.log or []) + [f"批次异常终止：{exc}"]
                s.commit()
    finally:
        _RUNNING.discard(batch_id)
        _STOP_EVENTS.pop(batch_id, None)


def _batch_adapter(batch_id: str) -> str:
    try:
        with SessionLocal() as s:
            b = s.get(m.CollectShareBatch, batch_id)
            return (b.adapter if b else "http") or "http"
    except Exception:  # noqa: BLE001
        return "http"


@router.get("/{token}/status")
def batch_status(token: str, fp: str, db: Session = Depends(get_db)):
    s = _get_share(db, token)
    b = (db.query(m.CollectShareBatch)
         .filter(m.CollectShareBatch.share_id == s.id, m.CollectShareBatch.fingerprint == fp)
         .order_by(m.CollectShareBatch.created_at.desc())
         .first())
    if not b:
        raise HTTPException(404, "没有领取记录，请刷新页面")
    prompts = _load_prompt_texts(db, b.prompt_ids or [])
    # 新批次按逐 query 结果计进度；旧批次回退到日志解析。
    results = dict(b.prompt_results or {})
    if results:
        done_count = sum(1 for pid in (b.prompt_ids or []) if results.get(pid) == "success")
    else:
        done_count = sum(
            1 for line in (b.log or [])
            if line.split("] ", 1)[-1].startswith(("完成：", "跳过：", "失败："))
        )
    return {**_batch_row(b, prompts), "done_count": min(done_count, len(b.prompt_ids or [])),
            "released": b.status == "done"}


class StopBody(BaseModel):
    fp: str
    force: bool = False   # 强制停止：杀掉该指纹档案的浏览器进程（当前提问卡住时用）


def _kill_profile_browsers(fp: str) -> int:
    """强制停止：杀掉命令行里带有该指纹档案目录的浏览器进程树。
    卡在验证码/页面无响应时协作式停止等不到当前条结束，直接杀浏览器让 Playwright 立即报错退出。"""
    profile = _profile_dir(fp)
    marker = os.path.normpath(profile).lower()
    killed = 0
    try:
        if os.name == "nt":
            import subprocess
            script = (
                "Get-CimInstance Win32_Process | "
                f"Where-Object {{ $_.CommandLine -like '*{marker}*' }} | "
                "Select-Object -ExpandProperty ProcessId"
            )
            r = subprocess.run(["powershell", "-NoProfile", "-Command", script],
                               capture_output=True, text=True, timeout=20)
            for line in (r.stdout or "").split():
                pid = line.strip()
                if pid.isdigit() and int(pid) != os.getpid():
                    subprocess.run(["taskkill", "/PID", pid, "/T", "/F"],
                                   capture_output=True, timeout=15)
                    killed += 1
        else:
            import subprocess
            r = subprocess.run(["pgrep", "-f", marker], capture_output=True, text=True, timeout=15)
            for pid in (r.stdout or "").split():
                if pid.strip().isdigit() and int(pid) != os.getpid():
                    subprocess.run(["pkill", "-f", marker], capture_output=True, timeout=15)
                    killed = 1
                    break
    except Exception:  # noqa: BLE001
        pass
    return killed


@router.post("/{token}/stop")
def stop_batch(token: str, payload: StopBody, db: Session = Depends(get_db)):
    """手动停止本指纹正在进行的采集批次。
    普通：协作式中止，当前这条采完即停；force：直接杀浏览器进程立即中断。"""
    fp = (payload.fp or "").strip()[:64]
    s = _get_share(db, token)
    b = (db.query(m.CollectShareBatch)
         .filter(m.CollectShareBatch.share_id == s.id, m.CollectShareBatch.fingerprint == fp,
                 m.CollectShareBatch.status == "running")
         .order_by(m.CollectShareBatch.created_at.desc())
         .first())
    if not b:
        raise HTTPException(400, "当前没有正在进行的采集")
    if b.id not in _RUNNING:
        # 孤儿批次：服务重启等导致采集线程丢失，直接复位为可重新开始
        b.status = "assigned"
        b.log = (b.log or []) + ["采集线程已丢失（如服务重启），批次已复位，可重新开始"]
        s.commit()
        return {"ok": True, "status": "reset"}
    evt = _STOP_EVENTS.get(b.id)
    if evt is None:
        raise HTTPException(400, "停止信号未就绪，请稍候 1-2 秒再点一次")
    evt.set()
    if payload.force:
        killed = _kill_profile_browsers(fp)
        if killed:
            b.log = (b.log or []) + ["已执行强制停止：关闭采集浏览器进程"]
            s.commit()
        return {"ok": True, "status": "force_stopping", "killed": killed}
    return {"ok": True, "status": "stopping"}


# --------------------------------------------------------------------------
# 浏览器采集配置：按指纹逐平台登录（登录窗口在采集服务器屏幕上弹出）
# --------------------------------------------------------------------------
def _required_platforms(db: Session, s: m.CollectShare, prompt_ids: list[str]) -> list[dict]:
    """批次实际会采集的平台（规则见 app.collect_batch.required_platforms）。"""
    return required_platforms(db, s.brand_id, prompt_ids)



def _prompt_needed_platforms(db: Session, s: m.CollectShare, prompt_ids: list[str]) -> dict[str, list[str]]:
    """每条提问仍需补采的平台：配置范围内去掉已有成功 answer_records 的平台。"""
    from ..collector import successful_platforms, resolve_prompt_platforms

    brand = db.get(m.Brand, s.brand_id)
    prompts = {p.id: p for p in db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids or ["-"])).all()}
    # 批次可见平台（启用且未停用）
    visible = {p["code"] for p in _required_platforms(db, s, prompt_ids)}
    today_start = now_cn().replace(hour=0, minute=0, second=0, microsecond=0)
    done_map = successful_platforms(
        db, s.brand_id, list(prompt_ids or []), since=today_start,
    )
    out: dict[str, list[str]] = {}
    for pid in (prompt_ids or []):
        p = prompts.get(pid)
        if not p or not brand:
            out[pid] = [c for c in visible]
            continue
        allowed = [c for c in resolve_prompt_platforms(db, brand, p) if c in visible]
        done = done_map.get(pid, set())
        out[pid] = [c for c in allowed if c not in done]
    return out


def _prompt_platform_statuses(
    db: Session, s: m.CollectShare, batch: m.CollectShareBatch,
) -> dict[str, list[dict]]:
    """每条提问的渠道状态：成功以库内回答为准，失败/跳过以本批回传为准。"""
    from ..collector import successful_platforms, resolve_prompt_platforms

    prompt_ids = list(batch.prompt_ids or [])
    brand = db.get(m.Brand, s.brand_id)
    prompts = {
        p.id: p
        for p in db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids or ["-"])).all()
    }
    visible = {p["code"]: p.get("name") or p["code"]
               for p in _required_platforms(db, s, prompt_ids)}
    today_start = now_cn().replace(hour=0, minute=0, second=0, microsecond=0)
    done_map = successful_platforms(
        db, s.brand_id, prompt_ids, since=today_start,
    )
    stored_all = dict(batch.platform_results or {})
    out: dict[str, list[dict]] = {}
    for pid in prompt_ids:
        prompt = prompts.get(pid)
        allowed = (
            [c for c in resolve_prompt_platforms(db, brand, prompt) if c in visible]
            if prompt and brand else list(visible)
        )
        done = done_map.get(pid, set())
        stored = dict(stored_all.get(pid) or {})
        rows = []
        for code in allowed:
            detail = dict(stored.get(code) or {})
            if code in done:
                status = "success"
                error = ""
            else:
                status = detail.get("status") or "pending"
                if status not in {"failed", "skipped"}:
                    status = "pending"
                error = str(detail.get("error") or "")[:500]
            rows.append({
                "code": code,
                "name": visible.get(code) or code,
                "status": status,
                "error": error,
            })
        out[pid] = rows
    return out


def _platform_states(platforms: list[dict], fp: str) -> list[dict]:
    profile = _profile_dir(fp)
    out = []
    for p in platforms:
        configured = os.path.isfile(_login_flag(profile, p["code"]))
        out.append({**p, "configured": configured})
    return out


@router.get("/{token}/platforms")
def share_platforms(token: str, fp: str, db: Session = Depends(get_db)):
    """分享页配置清单：批次涉及的平台 + 每个平台按指纹是否已完成登录。"""
    fp = (fp or "").strip()[:64]
    s = _get_share(db, token)
    # 尚无批次时用整单提问算平台范围（领取后即为本批平台，二者通常一致）
    batch = (db.query(m.CollectShareBatch)
             .filter(m.CollectShareBatch.share_id == s.id,
                     m.CollectShareBatch.fingerprint == fp)
             .order_by(m.CollectShareBatch.created_at.desc())
             .first())
    pids = (batch.prompt_ids if batch and batch.prompt_ids else s.prompt_ids) or []
    platforms = _platform_states(_required_platforms(db, s, pids), fp)
    return {"platforms": platforms, "all_configured": all(p["configured"] for p in platforms) if platforms else False}


class FpPlatformBody(BaseModel):
    fp: str
    platform: str
    headless: bool = False   # 登录窗口是否无头运行；默认有头（工作台默认弹可见窗口）


@router.post("/{token}/login")
def share_login(token: str, payload: FpPlatformBody, db: Session = Depends(get_db)):
    """按指纹启动某平台的登录配置：服务器弹出有头浏览器（用该指纹专属档案目录）。"""
    status = server_browser_status()
    if not status["available"]:
        raise HTTPException(
            400,
            f"服务器浏览器采集不可用：{status['reason']}。请改用桌面小组件完成采集",
        )
    fp = (payload.fp or "").strip()[:64]
    s = _get_share(db, token)
    job = _LOGIN_JOBS.get(fp)
    if job and job.get("status") == "running":
        # 同平台重复点击：幂等返回；不同平台：明确拒绝，防止误把 A 平台的登录流程当成 B 平台的
        if job.get("platform") == payload.platform:
            return {"ok": True, "status": "running"}
        raise HTTPException(
            400, f"平台 {job.get('platform')} 的登录窗口还没关闭（流程进行中）。"
                 "请先在该窗口完成登录并点「我已登录，保存」，再配置其他平台——"
                 "每个平台的登录要分别保存，不能共用一个窗口")
    platforms = _required_platforms(db, s, s.prompt_ids or [])
    target = next((p for p in platforms if p["code"] == payload.platform), None)
    if not target:
        raise HTTPException(404, "平台不在本任务的采集范围内")
    if not target["chat_url"]:
        raise HTTPException(400, f"平台 {payload.platform} 未配置对话页地址 chat_url，请联系管理员在 AI 采集设置里补齐")

    profile = _profile_dir(fp)
    os.makedirs(profile, exist_ok=True)
    evt = threading.Event()
    _LOGIN_EVENTS[fp] = evt
    _LOGIN_JOBS[fp] = {"status": "running", "platform": target["code"], "log":
                       [f"准备打开 {target['chat_url']}，请在弹出的浏览器窗口完成登录"], "error": ""}
    threading.Thread(target=_bg_share_login, args=(fp, target["code"], target["chat_url"], evt, bool(payload.headless)), daemon=True).start()
    return {"ok": True, "status": "running"}


def _bg_share_login(fp: str, platform: str, chat_url: str, evt: threading.Event, headless: bool = False) -> None:
    job = _LOGIN_JOBS[fp]

    def log(msg: str) -> None:
        job["log"] = (job.get("log") or [])[-30:] + [msg]

    profile = _profile_dir(fp)
    try:
        try:
            from patchright.sync_api import sync_playwright
        except ImportError:
            from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            channel = "chrome"
            try:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, channel=channel, headless=headless,
                    no_viewport=True, locale="zh-CN",
                    chromium_sandbox=chromium_sandbox_enabled(),
                )
            except Exception:  # noqa: BLE001
                channel = ""
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, headless=headless, no_viewport=True, locale="zh-CN",
                    chromium_sandbox=chromium_sandbox_enabled(),
                )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            log(f"已打开浏览器（{'系统 Chrome' if channel else '内置 Chromium'}{' · 无头运行' if headless else ''}），请在窗口内登录 {platform}")
            page.goto(chat_url, wait_until="domcontentloaded")
            deadline = datetime.now().timestamp() + 600
            while not evt.is_set() and datetime.now().timestamp() < deadline:
                threading.Event().wait(1.5)
                try:
                    if len(ctx.pages) == 0:
                        raise RuntimeError("浏览器窗口被关闭，登录未保存")
                except RuntimeError:
                    raise
                except Exception:  # noqa: BLE001
                    pass
            if not evt.is_set():
                raise RuntimeError("等待登录超时（10 分钟）：请在弹出的窗口内完成登录后，回到本页点「我已登录，保存」")
            # 用户可能已手动关闭窗口（持久化档案目录里登录态仍在），关闭句柄失败不影响保存
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
        # 留下配置完成标记：start 接口据此判断"该指纹该平台已配置"
        with open(_login_flag(profile, platform), "w", encoding="utf-8") as f:
            f.write(now_cn().isoformat())
        log(f"登录态已保存到指纹档案（{platform}）")
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "failed"
        job["error"] = str(exc)
        log(f"失败：{exc}")
    finally:
        _LOGIN_EVENTS.pop(fp, None)


@router.post("/{token}/login/save")
def share_login_save(token: str, payload: FpPlatformBody):
    """访客在该平台登录完成后点「我已登录，保存」，关闭浏览器窗口并落标记。"""
    fp = (payload.fp or "").strip()[:64]
    evt = _LOGIN_EVENTS.get(fp)
    if not evt:
        raise HTTPException(400, "没有进行中的登录流程，请先点「去登录」")
    evt.set()
    return {"ok": True}


@router.get("/{token}/login/status")
def share_login_status(token: str, fp: str):
    fp = (fp or "").strip()[:64]
    return {"job": _LOGIN_JOBS.get(fp) or {"status": "idle"}}


class FpBody(BaseModel):
    fp: str


def _clear_platform_cookies(profile: str, chat_url: str) -> None:
    """尽力清除该平台域名下的 Cookie（同一指纹档案被多平台共用，只摘该平台域）。"""
    from urllib.parse import urlparse
    host = (urlparse(chat_url or "").hostname or "").lower()
    if not host:
        return
    try:
        try:
            from patchright.sync_api import sync_playwright
        except ImportError:
            from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            try:
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, channel="chrome", headless=True,
                    chromium_sandbox=chromium_sandbox_enabled())
            except Exception:  # noqa: BLE001
                ctx = p.chromium.launch_persistent_context(
                    user_data_dir=profile, headless=True,
                    chromium_sandbox=chromium_sandbox_enabled(),
                )
            try:
                for ck in ctx.cookies():
                    dom = (ck.get("domain") or "").lstrip(".").lower()
                    if not dom:
                        continue
                    # 该平台自身域 或 其父域（.moonshot.cn 这类共享 Cookie）
                    if host == dom or host.endswith("." + dom):
                        try:
                            ctx.clear_cookies(name=ck.get("name"), domain=ck.get("domain"),
                                              path=ck.get("path") or "/")
                        except Exception:  # noqa: BLE001
                            pass
            finally:
                ctx.close()
    except Exception:  # noqa: BLE001
        pass


class FpPlatformBody2(BaseModel):
    fp: str
    platform: str


@router.post("/{token}/reset-platform")
def reset_platform(token: str, payload: FpPlatformBody2, db: Session = Depends(get_db)):
    """清除单个平台的登录数据：删该平台登录标记 + 尽力清掉该平台域 Cookie，需重新登录该平台。"""
    fp = (payload.fp or "").strip()[:64]
    if not re.fullmatch(r"[0-9a-fA-F_-]{8,64}", fp or ""):
        raise HTTPException(400, "浏览器指纹格式不正确")
    s = _get_share(db, token)
    job = _LOGIN_JOBS.get(fp)
    if job and job.get("status") == "running":
        raise HTTPException(400, "登录流程进行中，请先点「我已登录，保存」或等浏览器窗口关闭后再清除")
    running = (db.query(m.CollectShareBatch)
               .filter(m.CollectShareBatch.share_id == s.id,
                       m.CollectShareBatch.fingerprint == fp,
                       m.CollectShareBatch.status == "running")
               .first())
    if running:
        raise HTTPException(400, "本批采集正在进行，无法清除登录数据；请等采集完成或中止后再试")
    platforms = _required_platforms(db, s, s.prompt_ids or [])
    target = next((p for p in platforms if p["code"] == payload.platform), None)
    if not target:
        raise HTTPException(404, "平台不在本任务的采集范围内")
    profile = _profile_dir(fp)
    flag = _login_flag(profile, payload.platform)
    had = os.path.isfile(flag)
    if had:
        try:
            os.remove(flag)
        except OSError:
            pass
    cleared = False
    if os.path.isdir(profile):
        _clear_platform_cookies(profile, target.get("chat_url") or "")
        cleared = True
    return {"ok": True, "had": had, "cookies_cleared": cleared}


@router.post("/{token}/reset")
def reset_fingerprint(token: str, payload: FpBody, db: Session = Depends(get_db)):
    """清除该指纹的全部登录档案：删除浏览器 profile 目录（含各平台登录标记），需重新登录。"""
    fp = (payload.fp or "").strip()[:64]
    # 指纹仅允许十六进制/连字符/下划线，防止拼出越权路径
    if not re.fullmatch(r"[0-9a-fA-F_-]{8,64}", fp or ""):
        raise HTTPException(400, "浏览器指纹格式不正确")
    s = _get_share(db, token)
    job = _LOGIN_JOBS.get(fp)
    if job and job.get("status") == "running":
        raise HTTPException(400, "登录流程进行中，请先点「我已登录，保存」或等浏览器窗口关闭后再清除")
    running = (db.query(m.CollectShareBatch)
               .filter(m.CollectShareBatch.share_id == s.id,
                       m.CollectShareBatch.fingerprint == fp,
                       m.CollectShareBatch.status == "running")
               .first())
    if running:
        raise HTTPException(400, "本批采集正在进行，无法清除登录数据；请等采集完成或中止后再试")
    profile = _profile_dir(fp)
    existed = os.path.isdir(profile)
    if existed:
        shutil.rmtree(profile, ignore_errors=True)
    return {"ok": True, "removed": existed}
