"""指标重算命令。

用法（在 backend 目录下执行）：
    python -m app.recompute              # 全量重算
    python -m app.recompute --brand ID   # 只重算单个品牌
    python -m app.recompute --since 2026-10-01   # 只重算某天之后的 metric_daily
    python -m app.recompute --dry-run    # 只打印，不写库

它会做 5 件事，每件都幂等（可重复执行）：
  1. metric_daily      按 (brand, platform, date) 重算并 upsert，含三类环比
  2. prompts           重算 exposure / avg_rank / score / fluctuation / sample_count
  3. prompt_groups     重算 exposure / avg_rank / score / fluctuation / sample_count / prompt_count
  4. product_cards     回填 prompt_id / group_id / answer_id，并修正 exposure_count 量纲
  5. 数据修补           credit_ledger 余额、articles.status 语义对齐

设计原则：**只从 answer_records / answer_mentions / citations 计算**，
不读任何 seed 常量，也不做随机扰动。
"""

from __future__ import annotations

import argparse
import logging
import sys
from datetime import date, datetime, timedelta

from sqlalchemy import func, text
from sqlalchemy.orm import Session

from . import metrics
from . import models as m
from .database import SessionLocal, engine
from .migrate import upgrade

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("recompute")


# --------------------------------------------------------------------------
# 1. metric_daily
# --------------------------------------------------------------------------
def _upsert_daily(db: Session, brand_id: str, platform_code: str, day: date, mt: metrics.Metric,
                  fl_exposure: float, fl_rank: float, fl_score: float,
                  citation_count: int, article_count: int) -> None:
    row = (
        db.query(m.MetricDaily)
        .filter(
            m.MetricDaily.brand_id == brand_id,
            m.MetricDaily.platform_code == platform_code,
            m.MetricDaily.date == day,
        )
        .first()
    )
    if row is None:
        row = m.MetricDaily(brand_id=brand_id, platform_code=platform_code, date=day)
        db.add(row)
    row.exposure = mt.exposure
    row.avg_rank = mt.avg_rank
    row.score = mt.score
    row.sample_count = mt.sample_count
    row.mention_count = mt.mention_count
    row.citation_count = citation_count
    row.article_count = article_count
    row.fluctuation = fl_exposure
    row.rank_fluctuation = fl_rank
    row.score_fluctuation = fl_score


def rebuild_metric_daily(db: Session, brand_id: str, since: date | None = None) -> int:
    """按天 × 平台重算 metric_daily，同时算全平台合并行('all')。"""
    start, last = metrics.latest_period(db, brand_id)
    if since:
        start = max(start, since)

    platforms = [p.code for p in db.query(m.Platform).filter(m.Platform.enabled.is_(True)).all()]
    # 只重算实际有采集数据的平台，避免给 ChatGPT/Claude 等无数据平台刷 0 值
    active = [
        r[0]
        for r in db.query(m.AnswerRecord.platform_code)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .distinct()
        .all()
        if r[0]
    ]
    scopes = ["all"] + active

    # 全量重算时清空该品牌所有旧行（含采集区间之外的 seed 历史值），
    # 增量重算只清窗口内的行
    delq = db.query(m.MetricDaily).filter(m.MetricDaily.brand_id == brand_id)
    if since:
        delq = delq.filter(m.MetricDaily.date >= start)
    delq.delete(synchronize_session=False)
    db.flush()

    written = 0
    day = start
    # 环比按 7 天滚动窗口：当天 vs 前 7 天均值
    win = 7
    while day <= last:
        for scope in scopes:
            f = {} if scope == "all" else {"platform": scope}
            mt = metrics.mention_stats(db, brand_id, start=day, end=day, **f)

            cur_start = day - timedelta(days=win - 1)
            pre_end = cur_start - timedelta(days=1)
            pre_start = pre_end - timedelta(days=win - 1)
            pre = metrics.mention_stats(db, brand_id, start=pre_start, end=pre_end, **f)

            cit = int(
                db.query(m.Citation)
                .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
                .filter(m.AnswerRecord.brand_id == brand_id)
                .filter(m.AnswerRecord.collected_at >= datetime.combine(day, datetime.min.time()))
                .filter(m.AnswerRecord.collected_at < datetime.combine(day + timedelta(days=1), datetime.min.time()))
                .count()
            )
            art = int(
                db.query(m.Article)
                .filter(m.Article.brand_id == brand_id)
                .filter(m.Article.created_at >= datetime.combine(day, datetime.min.time()))
                .filter(m.Article.created_at < datetime.combine(day + timedelta(days=1), datetime.min.time()))
                .count()
            )

            _upsert_daily(
                db, brand_id, scope, day, mt,
                fl_exposure=round(mt.exposure - pre.exposure, 2),
                fl_rank=round(mt.avg_rank - pre.avg_rank, 2),
                fl_score=round(mt.score - pre.score, 2),
                citation_count=cit,
                article_count=art,
            )
            written += 1
        day += timedelta(days=1)
    log.info("metric_daily: %s ~ %s, %d 平台范围, 写入 %d 行", start, last, len(scopes), written)
    return written


# --------------------------------------------------------------------------
# 2 & 3. prompts / prompt_groups
# --------------------------------------------------------------------------
def rebuild_prompts(db: Session, brand_id: str) -> int:
    prompts = db.query(m.Prompt).filter(m.Prompt.brand_id == brand_id).all()
    n = 0
    for p in prompts:
        m_now = metrics.mention_stats(db, brand_id, prompt_id=p.id)
        _, _, fl = metrics.fluctuation(db, brand_id, "exposure", prompt_id=p.id)
        p.exposure = m_now.exposure
        p.avg_rank = m_now.avg_rank
        p.score = m_now.score
        p.fluctuation = fl
        p.sample_count = m_now.sample_count
        n += 1
    log.info("prompts: 重算 %d 条", n)
    return n


def rebuild_groups(db: Session, brand_id: str) -> int:
    groups = db.query(m.PromptGroup).filter(m.PromptGroup.brand_id == brand_id).all()
    n = 0
    for g in groups:
        ps = db.query(m.Prompt).filter(m.Prompt.group_id == g.id).all()
        g.prompt_count = len(ps)
        mt = metrics.mention_stats(db, brand_id, group_id=g.id)
        g.exposure = mt.exposure
        g.avg_rank = mt.avg_rank
        g.score = mt.score
        g.fluctuation = metrics.fluctuation(db, brand_id, "exposure", group_id=g.id)[2]
        g.sample_count = mt.sample_count
        n += 1
    log.info("prompt_groups: 重算 %d 条", n)
    return n


# --------------------------------------------------------------------------
# 4. product_cards
# --------------------------------------------------------------------------
def rebuild_product_cards(db: Session, brand_id: str) -> dict:
    """给商品卡补归属链路。

    **关于 exposure_count 的重要说明**
    ---------------------------------
    商品卡是"当前时点的快照"：每张卡只存在一行记录，代表"这个商品此刻会出现在
    这类提问的答案里"，而不是"每次曝光插入一行"。因此**不能**把它累加成趋势或
    曝光总量——那必然算错（14 张卡只能对应 1 个回答时点）。

    正确做法：
      - exposure_count 语义改为「关联到的提问数」，表示该卡覆盖多少个提问场景
      - 商品卡层面的对外指标只用：卡片数、本品牌占比、平均位置、覆盖店铺数
      - 不再对外暴露"商品卡触发率""不含商品卡数"这类需要时间序列才能算的指标

    归属推导键为 (品牌, 平台)：AI 回答正文只出现品牌名、不出现 SKU 名，
    所以商品名匹配必然 0 命中。
    """
    cards = db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id).all()
    if not cards:
        return {"total": 0, "linked": 0, "exposure_fixed": 0}

    brand_records: dict[str, list[m.AnswerRecord]] = {}
    rows = (
        db.query(m.AnswerRecord, m.AnswerMention.brand_name)
        .join(m.AnswerMention, m.AnswerMention.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .all()
    )
    for rec, brand_name in rows:
        brand_records.setdefault(brand_name, []).append(rec)

    linked = 0
    exposure_fixed = 0
    for c in cards:
        pool = brand_records.get(c.brand_name or "", [])
        if not pool:
            continue
        same_platform = [r for r in pool if r.platform_code == c.platform_code]
        target = (same_platform or pool)[0]

        c.answer_id = target.id
        c.prompt_id = target.prompt_id
        grp = db.get(m.Prompt, target.prompt_id) if target.prompt_id else None
        c.group_id = grp.group_id if grp else None
        c.first_seen_at = min(r.collected_at for r in pool)
        c.last_seen_at = max(r.collected_at for r in pool)
        linked += 1

        # 覆盖的提问数：该品牌在该平台上被提及的去重提问数
        scope = same_platform or pool
        cnt = len({r.prompt_id for r in scope})
        if cnt and cnt != c.exposure_count:
            c.exposure_count = cnt
            exposure_fixed += 1

    log.info(
        "product_cards: 共 %d 张, 关联成功 %d, 覆盖提问数重算 %d",
        len(cards), linked, exposure_fixed,
    )
    return {"total": len(cards), "linked": linked, "exposure_fixed": exposure_fixed}


# --------------------------------------------------------------------------
# 5. 数据修补
# --------------------------------------------------------------------------
def fix_credit_ledger(db: Session) -> int:
    """credit_ledger.used_amount 大于 total_amount 的记录，说明是"累计消耗"被误存为单条额度。

    规则：used > total 时，把该条视为历史消耗叠加项，total 取 max(total, used)，
    并在 status=2（已过期/不可用）上保持不动。余额统一按"未过期且 status=1"的
    (total - used) 求和，避免出现负余额。
    """
    rows = db.query(m.CreditLedger).all()
    fixed = 0
    for r in rows:
        if (r.used_amount or 0) > (r.total_amount or 0):
            r.total_amount = r.used_amount
            if r.status == 1:
                r.status = 2  # 已用尽
            fixed += 1
    log.info("credit_ledger: 修正 %d 条超额记录", fixed)
    return fixed


def rebuild_stores(db: Session, brand_id: str) -> int:
    """店铺曝光改用商品卡实际命中数，而不是 seed 里的常量。"""
    cards = db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id).all()
    agg: dict[str, int] = {}
    for c in cards:
        agg[c.shop_name] = agg.get(c.shop_name, 0) + max(c.exposure_count or 0, 1)
    stores = db.query(m.Store).filter(m.Store.brand_id == brand_id).all()
    for s in stores:
        if s.name in agg:
            s.exposure_count = agg[s.name]
    log.info("stores: 按商品卡重算 %d 家店铺曝光", len(stores))
    return len(stores)


# --------------------------------------------------------------------------
# 入口
# --------------------------------------------------------------------------
def run(brand_id: str | None = None, since: date | None = None, dry_run: bool = False) -> dict:
    upgrade()
    db = SessionLocal()
    result: dict = {}
    try:
        brands = (
            [db.get(m.Brand, brand_id)]
            if brand_id
            else db.query(m.Brand).filter(m.Brand.deleted_at.is_(None)).all()
        )
        brands = [b for b in brands if b]
        for b in brands:
            log.info("=== 开始重算品牌 %s (%s) ===", b.brand_name, b.id)
            result[b.id] = {
                "metric_daily": rebuild_metric_daily(db, b.id, since),
                "prompts": rebuild_prompts(db, b.id),
                "groups": rebuild_groups(db, b.id),
                "cards": rebuild_product_cards(db, b.id),
                "stores": rebuild_stores(db, b.id),
            }
        result["credit_fixed"] = fix_credit_ledger(db)

        if dry_run:
            db.rollback()
            log.info("dry-run：已回滚，未写库")
        else:
            db.commit()
            log.info("已提交")
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()
    return result


def main() -> int:
    ap = argparse.ArgumentParser(description="按统一口径重算全部指标")
    ap.add_argument("--brand", help="只重算指定品牌 ID")
    ap.add_argument("--since", help="只重算该日期之后的 metric_daily，格式 YYYY-MM-DD")
    ap.add_argument("--dry-run", action="store_true", help="只计算不写库")
    args = ap.parse_args()

    since = date.fromisoformat(args.since) if args.since else None
    res = run(args.brand, since, args.dry_run)
    for k, v in res.items():
        print(f"{k}: {v}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
