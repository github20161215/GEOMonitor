"""批次生命周期：跨日自动解除遗留锁，不删除历史采集数据。"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy.orm import Session

from . import models as m
from .timeutil import now_cn

ASSIGNMENT_ACTIVE_STATUSES = ("assigned", "incomplete", "failed")
AI_ACTIVE_STATUSES = ("running", "incomplete")


def start_of_today(at: datetime | None = None) -> datetime:
    now = at or now_cn()
    return now.replace(hour=0, minute=0, second=0, microsecond=0)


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
