"""批次生命周期：跨日自动解除遗留锁，并清理失去业务意义的任务队列。"""

from __future__ import annotations

import logging
from datetime import datetime

from sqlalchemy import exists, or_, update
from sqlalchemy.orm import Session

from . import models as m
from .timeutil import now_cn

log = logging.getLogger("batch_lifecycle")

ASSIGNMENT_ACTIVE_STATUSES = ("assigned", "incomplete", "failed")
AI_ACTIVE_STATUSES = ("running", "incomplete")
STALE_JOB_STATES = ("assigned", "active", "start_requested", "running")


def start_of_today(at: datetime | None = None) -> datetime:
    now = at or now_cn()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


def find_stale_farm_jobs(
    db: Session,
    *,
    brand_id: str | None = None,
    batch_id: str | None = None,
    today_start: datetime | None = None,
    now: datetime | None = None,
) -> list[m.FarmJob]:
    """找出跨日后可以安全物理删除的遗留任务。

    默认只处理旧到跨日、且批次已经 done/released 的任务；指定 batch_id
    时用于人工精确清理，但仍要求批次已经 done/released。任务必须没有回答、
    没有有效租约、没有 job 处理锁，也没有正在处理的事件。
    已完成的任务和失败任务保留，历史回答与失败明细不受影响。
    """
    cutoff = today_start or start_of_today(now)
    current = now or now_cn()
    query = (
        db.query(m.FarmJob)
        .join(m.CollectShareBatch,
              m.CollectShareBatch.id == m.FarmJob.batch_id)
        .join(m.CollectShare,
              m.CollectShare.id == m.CollectShareBatch.share_id)
        .filter(
            m.CollectShareBatch.status.in_(("done", "released")),
            m.FarmJob.state.in_(STALE_JOB_STATES),
            m.FarmJob.answer_id.is_(None),
            m.FarmJob.processing_event_id.is_(None),
            or_(m.FarmJob.lease_until.is_(None),
                m.FarmJob.lease_until < current),
            ~exists().where(
                (m.FarmShareEvent.job_id == m.FarmJob.id)
                & (m.FarmShareEvent.status == "processing")
            ),
        )
    )
    if batch_id:
        query = query.filter(m.CollectShareBatch.id == batch_id)
    else:
        query = query.filter(m.CollectShareBatch.created_at < cutoff)
    if brand_id:
        query = query.filter(m.CollectShare.brand_id == brand_id)
    return query.order_by(m.FarmJob.created_at.asc()).all()


def cleanup_stale_farm_jobs(
    db: Session,
    *,
    brand_id: str | None = None,
    batch_id: str | None = None,
    today_start: datetime | None = None,
    now: datetime | None = None,
    job_ids: list[str] | None = None,
) -> list[str]:
    """物理删除跨日遗留任务；调用方负责最终 commit。

    返回实际删除的 job id。传入 job_ids 时仍会重新检查全部安全条件，
    避免 dry-run 后状态变化导致误删。
    """
    if job_ids is not None and not job_ids:
        return []
    jobs = find_stale_farm_jobs(
        db, brand_id=brand_id, batch_id=batch_id,
        today_start=today_start, now=now,
    )
    if job_ids is not None:
        wanted = set(job_ids)
        jobs = [job for job in jobs if job.id in wanted]
    ids = [job.id for job in jobs]
    if not ids:
        return []
    stamp = now or now_cn()
    # 回传事件是审计数据，必须保留；删除任务前仅解除对 job 的引用。
    db.execute(
        update(m.FarmShareEvent)
        .where(m.FarmShareEvent.job_id.in_(ids))
        .values(job_id=None, updated_at=stamp)
    )
    db.flush()
    deleted = (
        db.query(m.FarmJob)
        .filter(m.FarmJob.id.in_(ids))
        .delete(synchronize_session=False)
    )
    log.info("跨日清理 FarmJob：%s 条 brand=%s", deleted, brand_id or "*")
    return ids


def release_previous_day_assignment_batches(
    db: Session,
    *,
    brand_id: str | None = None,
    active_ids: set[str] | None = None,
    today_start: datetime | None = None,
) -> list[str]:
    """释放昨天及更早、未在运行的分配采集指纹锁。"""
    cutoff = today_start or start_of_today()
    active_ids = active_ids or set()
    query = (
        db.query(m.CollectShareBatch)
        .join(m.CollectShare, m.CollectShare.id == m.CollectShareBatch.share_id)
        .filter(
            m.CollectShareBatch.status.in_(ASSIGNMENT_ACTIVE_STATUSES),
            m.CollectShareBatch.created_at < cutoff,
        )
    )
    if brand_id:
        query = query.filter(m.CollectShare.brand_id == brand_id)
    released = []
    stamp = now_cn()
    for batch in query.all():
        if batch.id in active_ids:
            continue
        batch.status = "released"
        batch.done_at = stamp
        batch.log = (batch.log or [])[-200:] + [
            f"[{stamp.strftime('%Y-%m-%d %H:%M:%S')}] "
            "跨日自动解锁：昨日未完成批次已释放，历史回答和失败明细保留"
        ]
        released.append(batch.id)
    if released:
        # SessionLocal 关闭了 autoflush；先 flush 让清理查询看到 released 状态。
        db.flush()
    cleaned = cleanup_stale_farm_jobs(
        db,
        brand_id=brand_id,
        today_start=cutoff,
    )
    if released or cleaned:
        db.commit()
    return released


def release_previous_day_ai_batches(
    db: Session,
    *,
    brand_id: str,
    active_ids: set[str] | None = None,
    today_start: datetime | None = None,
) -> list[str]:
    """释放昨天及更早、未在运行的 AI 采集批次锁。"""
    cutoff = today_start or start_of_today()
    active_ids = active_ids or set()
    batches = (
        db.query(m.PromptCollectBatch)
        .filter(
            m.PromptCollectBatch.brand_id == brand_id,
            m.PromptCollectBatch.status.in_(AI_ACTIVE_STATUSES),
            m.PromptCollectBatch.created_at < cutoff,
        )
        .all()
    )
    released = []
    stamp = now_cn()
    for batch in batches:
        if batch.id in active_ids:
            continue
        batch.status = "released"
        batch.pending_prompt_ids = []
        batch.incomplete_reason = (
            "跨日自动解锁：昨日未完成批次已释放，历史回答和失败明细保留"
        )
        batch.finished_at = stamp
        released.append(batch.id)
    if released:
        db.commit()
    return released
