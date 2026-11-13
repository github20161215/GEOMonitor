"""统一指标计算层。

所有对外展示的指标（提及率 / 平均排名 / 曝光效果分数 / 环比 / 样本数）
都必须经过本模块，禁止在 router 或前端二次拼装。

口径定义（与抓包快照 crawl/api/*.json 对齐）
-------------------------------------------
sample_count   统计周期内"回答记录"条数（answer_records 行数），一条记录 = 一次 AI 回答
mention_count  目标品牌被提及的回答记录条数（mentioned = 1）
exposure       品牌提及率 = mention_count / sample_count * 100，单位 %
avg_rank       平均排名 = 排名的总和 ÷ 总样本数（2026-11-06 按管理员「统计指标定义」口径；
               未提及样本没有排名、不计入分子，但计入分母。历史口径为"仅被提及样本求均"）
score          曝光效果分数（0-100），由提及率与排名共同决定：
               0.6 * exposure + 0.4 * rank_score
               rank_score 用 5 名分制：rank=1 -> 100, rank=2 -> 80, rank=3 -> 60, rank≈2.4 -> 72
fluctuation    环比差值，单位与指标本体一致（**百分点 / 绝对差，不是变化率**）
               等于 metric_daily.fluctuation，重算时写库

为什么 avg_rank 改为"排名总和 ÷ 总样本数"（2026-11-06）
----------------------------
历史口径为"仅被提及样本求均"，理由是未提及样本没有位次。
现按管理员在「统计指标定义」中定义的公式（平均排名 = 排名的总和 / 总样本数）统一调整：
未提及样本计入分母、不计入分子，同一口径在回答记录表头 / 用户提问 / 达标情况全局一致。

所有函数都接受 (db, brand_id, **filters)，filters 支持：
    platform     平台 code（None / "all" 表示全平台合并）
    platforms    平台 code 列表（概览页「全部大模型」多选）
    group_id     提问分组
    group_ids    提问分组列表（概览页「全部分组」多选）
    prompt_id    具体提问
    start/end    日期区间（date 对象，含端点）
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Iterable, Optional

from sqlalchemy import and_, case, func
from sqlalchemy.orm import Query, Session

from . import models as m

# 排名分制：1 名满分，超出 MAX_RANK 记 0
MAX_RANK = 5.0
# 计算分数时提及率与排名的权重
W_EXPOSURE = 0.6
W_RANK = 0.4
# 环比对比的默认周期长度（天）
DEFAULT_PERIOD_DAYS = 14


# --------------------------------------------------------------------------
# 基础查询构造
# --------------------------------------------------------------------------
def _apply_filters(q: Query, brand_id: str, **f) -> Query:
    q = q.filter(m.AnswerRecord.brand_id == brand_id)
    # 疑似截断的回答不计入指标（2026-11-06 DeepSeek 半截回答事故）
    q = q.filter(func.coalesce(m.AnswerRecord.is_complete, 1) != 0)
    platform = f.get("platform")
    if platform and platform != "all":
        q = q.filter(m.AnswerRecord.platform_code == platform)
    # 通道维度（9.28）：api/browser 分开口径，校准通过前不混算；"all"/缺省 = 不区分（历史数据 surface 为空）
    surface = f.get("surface")
    if surface and surface != "all":
        q = q.filter(m.AnswerRecord.surface == surface)
    # 多选平台（概览页「全部大模型」筛选）；与单选 platform 二选一，列表优先
    platforms = f.get("platforms")
    if platforms:
        q = q.filter(m.AnswerRecord.platform_code.in_(list(platforms)))
    if f.get("prompt_id"):
        q = q.filter(m.AnswerRecord.prompt_id == f["prompt_id"])
    # 多选分组（概览页「全部分组」筛选）
    group_ids = f.get("group_ids")
    if group_ids:
        q = q.join(m.Prompt, m.Prompt.id == m.AnswerRecord.prompt_id).filter(
            m.Prompt.group_id.in_(list(group_ids))
        )
    elif f.get("group_id"):
        q = q.join(m.Prompt, m.Prompt.id == m.AnswerRecord.prompt_id).filter(
            m.Prompt.group_id == f["group_id"]
        )
    # 竞品维度：只保留"提及了该竞品"的回答记录
    if f.get("competitor_name"):
        q = q.join(m.AnswerMention, m.AnswerMention.answer_id == m.AnswerRecord.id).filter(
            m.AnswerMention.brand_name == f["competitor_name"]
        )
    if f.get("start"):
        q = q.filter(m.AnswerRecord.collected_at >= datetime.combine(f["start"], datetime.min.time()))
    if f.get("end"):
        # end 含端点：< end + 1 天
        q = q.filter(
            m.AnswerRecord.collected_at
            < datetime.combine(f["end"] + timedelta(days=1), datetime.min.time())
        )
    return q


def _scalar(db: Session, q: Query) -> float:
    v = q.scalar()
    return float(v) if v is not None else 0.0


# --------------------------------------------------------------------------
# 指标原子计算
# --------------------------------------------------------------------------
@dataclass
class Metric:
    sample_count: int = 0
    mention_count: int = 0
    exposure: float = 0.0
    avg_rank: float = 0.0
    score: float = 0.0

    def as_dict(self) -> dict:
        return {
            "sample_count": self.sample_count,
            "mention_count": self.mention_count,
            "exposure": self.exposure,
            "avg_rank": self.avg_rank,
            "score": self.score,
        }


def rank_score(avg_rank: float) -> float:
    """把平均排名映射到 0-100。rank<=1 -> 100，rank>=MAX_RANK -> 0，中间线性。"""
    if not avg_rank or avg_rank <= 0:
        # 无被提及样本时排名分记 0（不臆造"排名很好"）
        return 0.0
    if avg_rank <= 1:
        return 100.0
    if avg_rank >= MAX_RANK:
        return 0.0
    return round((MAX_RANK - avg_rank) / (MAX_RANK - 1) * 100, 2)


def compute_score(exposure: float, avg_rank: float) -> float:
    return round(W_EXPOSURE * exposure + W_RANK * rank_score(avg_rank), 2)


def _brand_name_metric(db: Session, brand_id: str, name: str, **f) -> Metric:
    """按 answer_mentions.brand_name 计算"任意品牌"（含竞品）的指标。

    与自家指标的差异只在分子：
      - 分母 sample_count 仍是同一批回答记录，保证多条曲线可比
      - 分子取该品牌名出现在明细里的**去重记录数**（同一条回答多次提到只算 1）
      - 排名取明细里的 answer_mentions.rank 均值（仅被提及样本）

    为什么不能复用 answer_records.mentioned：那是"目标品牌是否被提及"的字段，
    拿它当竞品分子会让竞品曲线等于自家曲线（历史 bug：三条线重合）。
    """
    scope = {k: v for k, v in f.items() if k != "competitor_name"}
    sample_count = int(_apply_filters(db.query(m.AnswerRecord), brand_id, **scope).count())
    if sample_count == 0:
        return Metric()

    mention_count = int(
        _apply_filters(db.query(m.AnswerRecord.id), brand_id, **scope)
        .join(m.AnswerMention, m.AnswerMention.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerMention.brand_name == name)
        .distinct()
        .count()
    )
    rank_sum = _scalar(
        db,
        _apply_filters(db.query(m.AnswerRecord), brand_id, **scope)
        .join(m.AnswerMention, m.AnswerMention.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerMention.brand_name == name)
        .filter(m.AnswerMention.rank > 0)
        .with_entities(func.sum(m.AnswerMention.rank)),
    )
    # 平均排名 = 排名总和 ÷ 总样本数（统计指标定义口径）
    avg_rank = round(rank_sum / sample_count, 2) if rank_sum > 0 else 0.0

    exposure = round(mention_count / sample_count * 100, 2) if sample_count else 0.0
    return Metric(
        sample_count=sample_count,
        mention_count=mention_count,
        exposure=exposure,
        avg_rank=avg_rank,
        score=compute_score(exposure, avg_rank),
    )


def mention_stats(db: Session, brand_id: str, brand_name: Optional[str] = None, **f) -> Metric:
    """按回答记录 + 提及明细计算四项指标。

    优先级：
      1. answer_records.mentioned / rank —— 采集链路直接落库的结论
      2. 若 records 层没有可用数据，回退到 answer_mentions 按 brand_name 聚合

    特例：带 competitor_name 过滤时，改为按 answer_mentions.brand_name 统计
    （records.mentioned 只描述目标品牌，套到竞品上会得到错误曲线）。
    """
    if f.get("competitor_name"):
        return _brand_name_metric(db, brand_id, f["competitor_name"], **f)

    if brand_name is None:
        brand = db.get(m.Brand, brand_id)
        brand_name = brand.brand_name if brand else ""

    base = _apply_filters(db.query(m.AnswerRecord), brand_id, **f)
    sample_count = int(base.count())
    if sample_count == 0:
        return Metric()

    mentioned_q = _apply_filters(
        db.query(m.AnswerRecord), brand_id, **f
    ).filter(m.AnswerRecord.mentioned.is_(True))
    mention_count = int(mentioned_q.count())

    # 平均排名 = 排名总和 ÷ 总样本数（统计指标定义口径，2026-11-06）
    rank_sum = _scalar(
        db,
        _apply_filters(db.query(m.AnswerRecord), brand_id, **f)
        .filter(m.AnswerRecord.mentioned.is_(True))
        .filter(m.AnswerRecord.rank > 0)
        .with_entities(func.sum(m.AnswerRecord.rank)),
    )
    if rank_sum == 0:
        # 回退：从 mentions 明细取排名总和
        mq = (
            db.query(func.sum(m.AnswerMention.rank))
            .join(m.AnswerRecord, m.AnswerRecord.id == m.AnswerMention.answer_id)
            .filter(m.AnswerRecord.brand_id == brand_id)
            .filter(m.AnswerMention.brand_name == brand_name)
            .filter(m.AnswerMention.rank > 0)
        )
        rank_sum = _scalar(db, mq)
    avg_rank = round(rank_sum / sample_count, 2) if rank_sum > 0 else 0.0

    exposure = round(mention_count / sample_count * 100, 2) if sample_count else 0.0
    return Metric(
        sample_count=sample_count,
        mention_count=mention_count,
        exposure=exposure,
        avg_rank=avg_rank,
        score=compute_score(exposure, avg_rank),
    )


def brand_metrics(db: Session, brand_id: str, **f) -> Metric:
    return mention_stats(db, brand_id, **f)


def record_filter_averages(q: Query, sample_count: int | None = None) -> dict:
    """回答记录列表表头平均值：所有分母均为当前筛选后的总样本数。"""
    total = int(sample_count if sample_count is not None else q.count())
    if total <= 0:
        return {
            "sample_count": 0,
            "mention_rate": 0.0,
            "avg_rank": 0.0,
            "positive_rate": 0.0,
            "accuracy_rate": 0.0,
        }

    mention_sum, rank_sum, positive_sum, accuracy_sum = q.with_entities(
        func.coalesce(func.sum(case((m.AnswerRecord.mentioned.is_(True), 1), else_=0)), 0),
        func.coalesce(func.sum(func.coalesce(m.AnswerRecord.rank, 0)), 0),
        func.coalesce(func.sum(func.coalesce(m.AnswerRecord.positive_rate, 0)), 0),
        func.coalesce(func.sum(func.coalesce(m.AnswerRecord.accuracy_rate, 0)), 0),
    ).one()

    return {
        "sample_count": total,
        "mention_rate": round(float(mention_sum or 0) / total * 100, 2),
        "avg_rank": round(float(rank_sum or 0) / total, 2),
        "positive_rate": round(float(positive_sum or 0) / total, 2),
        "accuracy_rate": round(float(accuracy_sum or 0) / total, 2),
    }


def consistency_audit(db: Session, brand_id: str) -> dict:
    """核对两个数据源是否自洽，并对不一致给出结论。

    本系统同时存在两套「品牌是否被提及」的事实：
      A. answer_records.mentioned / rank  —— 采集器对目标品牌的判定（KPI 用这个）
      B. answer_mentions 明细行            —— 回答里出现的所有品牌（含竞品）

    理想情况下 A 与 B 对目标品牌应完全一致。不一致时说明上游采集或解析有问题，
    这里如实报出来，**不做静默修正**——静默改数会让报表好看但失去可追溯性。
    """
    total = int(db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id).count())
    if total == 0:
        return {"ok": True, "total": 0}

    brand = db.get(m.Brand, brand_id)
    name = brand.brand_name if brand else ""

    mentioned_ids = {
        r[0]
        for r in db.query(m.AnswerRecord.id)
        .filter(m.AnswerRecord.brand_id == brand_id, m.AnswerRecord.mentioned.is_(True))
        .all()
    }
    # A 说未提及、但 B 里出现过目标品牌
    conflict_1 = (
        db.query(m.AnswerRecord.id)
        .join(m.AnswerMention, m.AnswerMention.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .filter(m.AnswerRecord.mentioned.is_(False))
        .filter(m.AnswerMention.brand_name == name)
        .distinct()
        .count()
    )
    # A 说提及、但 B 里找不到目标品牌
    conflict_2 = (
        db.query(m.AnswerRecord.id)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .filter(m.AnswerRecord.mentioned.is_(True))
        .filter(
            ~m.AnswerRecord.id.in_(
                db.query(m.AnswerMention.answer_id).filter(m.AnswerMention.brand_name == name)
            )
        )
        .count()
    )
    return {
        "ok": conflict_1 == 0 and conflict_2 == 0,
        "total": total,
        "mentioned_by_record": len(mentioned_ids),
        # 源 A 判未提及、源 B 有明细：多为采集端解析漏判
        "record_says_unmentioned_but_detail_exists": conflict_1,
        # 源 A 判提及、源 B 无明细：多为明细表回填不全
        "record_says_mentioned_but_no_detail": conflict_2,
        "note": "不一致时以 answer_records 为准（KPI 口径），并应修复上游采集",
    }


# --------------------------------------------------------------------------
# 竞品对比
# --------------------------------------------------------------------------
def competitor_metrics(db: Session, brand_id: str, **f) -> list[dict]:
    """返回 [自身, 竞品...]，全部走同一口径。

    自身用 competitor_id='0'，竞品用 competitors.id。
    竞品数据来源：answer_mentions 中该竞品品牌的提及情况。
    """
    brand = db.get(m.Brand, brand_id)
    if not brand:
        return []

    own = mention_stats(db, brand_id, brand.brand_name, **f)
    rows = [
        {
            "competitor_id": "0",
            "competitor_name": brand.brand_name,
            "is_own": True,
            **own.as_dict(),
        }
    ]

    for c in db.query(m.Competitor).filter(m.Competitor.brand_id == brand_id).all():
        # 竞品口径：与自身完全同源——同一批回答记录作为分母，分子取明细里去重的提及记录数。
        mt = _brand_name_metric(db, brand_id, c.name, **f)
        # 竞品的“样本数”对外只暴露它自己出现的记录数，避免和自身样本混淆
        rows.append(
            {
                "competitor_id": c.id,
                "competitor_name": c.name,
                "is_own": False,
                "sample_count": mt.mention_count,
                "mention_count": mt.mention_count,
                "exposure": mt.exposure,
                "avg_rank": mt.avg_rank,
                "score": mt.score,
            }
        )
    return rows


# --------------------------------------------------------------------------
# 趋势
# --------------------------------------------------------------------------
def daily_series(db: Session, brand_id: str, start: date, end: date, **f) -> list[dict]:
    """按天聚合，返回 [{date, exposure, avg_rank, score, sample_count, mention_count}]。

    这是趋势图的唯一数据源，前端不得自行加减扰动。

    **没有采集数据的日期直接跳过**，不返回 0 值。
    理由：0 值在折线图上表现为"暴跌到底"，会被误读成业务下滑，
    而事实只是当天没跑采集任务。缺数据应该断线，不该画成 0。
    """
    out = []
    day = start
    while day <= end:
        mt = mention_stats(db, brand_id, start=day, end=day, **f)
        if mt.sample_count > 0:
            out.append({"date": day.isoformat(), **mt.as_dict()})
        day += timedelta(days=1)
    return out


def latest_period(db: Session, brand_id: str, **f) -> tuple[date, date]:
    """返回该品牌有采集数据的区间（首末日期）。"""
    row = (
        _apply_filters(db.query(m.AnswerRecord.collected_at), brand_id, **f)
        .order_by(m.AnswerRecord.collected_at.asc())
        .first()
    )
    if not row:
        today = date.today()
        return today, today
    start = row[0].date()
    last = (
        _apply_filters(db.query(m.AnswerRecord.collected_at), brand_id, **f)
        .order_by(m.AnswerRecord.collected_at.desc())
        .first()
    )
    return start, last[0].date()


def prompt_batch_stats(db: Session, brand_id: str, prompt_ids: list[str]) -> dict[str, Metric]:
    """批量算多条提问的全周期指标，口径与 mention_stats 单条完全一致。

    把「每条提问 2~4 次查询」的 N+1 收成 1 次分组查询；
    avg_rank 回退（answer_records 无排名时查 answer_mentions）也按批处理。
    """
    if not prompt_ids:
        return {}
    rows = (
        db.query(
            m.AnswerRecord.prompt_id,
            func.count(m.AnswerRecord.id),
            func.sum(case((m.AnswerRecord.mentioned.is_(True), 1), else_=0)),
            func.sum(
                case(
                    (and_(m.AnswerRecord.mentioned.is_(True), m.AnswerRecord.rank > 0),
                     m.AnswerRecord.rank),
                    else_=0,
                )
            ),
        )
        .filter(m.AnswerRecord.brand_id == brand_id, m.AnswerRecord.prompt_id.in_(prompt_ids))
        .group_by(m.AnswerRecord.prompt_id)
        .all()
    )
    out: dict[str, Metric] = {}
    need_fallback: list[str] = []
    for pid, samples, mentions, rank_sum in rows:
        samples = int(samples or 0)
        if samples == 0:
            out[pid] = Metric()
            continue
        mention_count = int(mentions or 0)
        rs = float(rank_sum or 0)
        if rs == 0 and mention_count > 0:
            need_fallback.append(pid)
        # 平均排名 = 排名总和 ÷ 总样本数（统计指标定义口径）
        ar = round(rs / samples, 2) if rs > 0 else 0.0
        exposure = round(mention_count / samples * 100, 2)
        out[pid] = Metric(
            sample_count=samples,
            mention_count=mention_count,
            exposure=exposure,
            avg_rank=ar,
            score=compute_score(exposure, ar),
        )
    if need_fallback:
        brand = db.get(m.Brand, brand_id)
        name = brand.brand_name if brand else ""
        fb = (
            db.query(m.AnswerRecord.prompt_id, func.sum(m.AnswerMention.rank))
            .join(m.AnswerRecord, m.AnswerRecord.id == m.AnswerMention.answer_id)
            .filter(
                m.AnswerRecord.brand_id == brand_id,
                m.AnswerRecord.prompt_id.in_(need_fallback),
                m.AnswerMention.brand_name == name,
                m.AnswerMention.rank > 0,
            )
            .group_by(m.AnswerRecord.prompt_id)
            .all()
        )
        for pid, rs in fb:
            mt = out.get(pid)
            if mt and mt.sample_count:
                ar = round(float(rs or 0) / mt.sample_count, 2)
                mt.avg_rank = ar
                mt.score = compute_score(mt.exposure, ar)
    return {pid: out.get(pid, Metric()) for pid in prompt_ids}


def prompt_batch_trend(db: Session, brand_id: str, prompt_ids: list[str], days: int = 7) -> dict[str, list[dict]]:
    """批量算每条提问近 days 天的每日提及率（口径与 latest_period + daily_series 一致）。

    每条提问以自己的最后采集日期为终点往回取窗口；无采集数据的日期跳过。
    两次分组查询替代「每条提问 2 + 7×N 次」的 N+1。
    """
    if not prompt_ids:
        return {}
    last_rows = (
        db.query(m.AnswerRecord.prompt_id, func.max(m.AnswerRecord.collected_at))
        .filter(m.AnswerRecord.brand_id == brand_id, m.AnswerRecord.prompt_id.in_(prompt_ids))
        .group_by(m.AnswerRecord.prompt_id)
        .all()
    )
    last_map = {pid: ts.date() for pid, ts in last_rows if ts}
    agg = (
        db.query(
            m.AnswerRecord.prompt_id,
            func.date(m.AnswerRecord.collected_at),
            func.count(m.AnswerRecord.id),
            func.sum(case((m.AnswerRecord.mentioned.is_(True), 1), else_=0)),
        )
        .filter(m.AnswerRecord.brand_id == brand_id, m.AnswerRecord.prompt_id.in_(prompt_ids))
        .group_by(m.AnswerRecord.prompt_id, func.date(m.AnswerRecord.collected_at))
        .all()
    )
    daily: dict[str, dict[date, tuple[int, int]]] = {}
    for pid, day, samples, mentions in agg:
        daily.setdefault(pid, {})[day] = (int(samples or 0), int(mentions or 0))
    out: dict[str, list[dict]] = {}
    for pid in prompt_ids:
        last = last_map.get(pid)
        per = daily.get(pid, {})
        series = []
        if last:
            start = last - timedelta(days=days - 1)
            day = start
            while day <= last:
                samples, mentions = per.get(day, (0, 0))
                if samples > 0:
                    series.append({"date": day.isoformat(), "exposure": round(mentions / samples * 100, 2)})
                day += timedelta(days=1)
        out[pid] = series
    return out


def fluctuation(db: Session, brand_id: str, field: str = "exposure",
                none_if_empty: bool = False, **f) -> tuple[float, float, float]:
    """计算环比：最近 N 天 vs 前 N 天。

    返回 (current, previous, fluctuation)。fluctuation 为绝对差，非变化率。
    `none_if_empty=True` 时，若前一窗口没有任何样本，第三项返回 None（无对比基数），
    避免把「上期没采到数据」算成 +100pp 的暴涨；落库场景（recompute）保持原行为。
    """
    _, last = latest_period(db, brand_id, **f)
    n = f.pop("days", DEFAULT_PERIOD_DAYS)
    cur_start = last - timedelta(days=n - 1)
    pre_end = cur_start - timedelta(days=1)
    pre_start = pre_end - timedelta(days=n - 1)

    cur = mention_stats(db, brand_id, start=cur_start, end=last, **_strip_window(f))
    pre = mention_stats(db, brand_id, start=pre_start, end=pre_end, **_strip_window(f))
    cv = getattr(cur, field)
    if none_if_empty and pre.sample_count == 0:
        return round(cv, 2), 0.0, None
    pv = getattr(pre, field)
    return round(cv, 2), round(pv, 2), round(cv - pv, 2)


def range_fluctuation(
    db: Session, brand_id: str, field: str = "exposure",
    start: Optional[date] = None, end: Optional[date] = None, **f,
) -> tuple[float, float, float]:
    """按用户自选区间算环比：区间本身 vs 紧邻的等长前一区间。

    与 `fluctuation()` 的区别：那边锚在「库内最后一天」，这边锚在用户选的 end，
    所以前端选了历史区间时，环比也跟着区间走，不会出现「趋势是 8 月、环比是 10 月」。
    区间参数缺失时退化成 `fluctuation()` 的默认窗口。
    """
    if not start or not end:
        return fluctuation(db, brand_id, field, **f)
    n = (end - start).days + 1
    pre_end = start - timedelta(days=1)
    pre_start = pre_end - timedelta(days=n - 1)

    cur = mention_stats(db, brand_id, start=start, end=end, **_strip_window(f))
    pre = mention_stats(db, brand_id, start=pre_start, end=pre_end, **_strip_window(f))
    cv = getattr(cur, field)
    # 前一区间没有样本 → 没有可比基数，返回 None（前端显示「无对比数据」），
    # 不能拿 0 当基数，否则 75.0 这种「全额上涨」会被误读成暴涨。
    if pre.sample_count == 0:
        return round(cv, 2), 0.0, None
    pv = getattr(pre, field)
    return round(cv, 2), round(pv, 2), round(cv - pv, 2)


def _strip_window(f: dict) -> dict:
    return {k: v for k, v in f.items() if k not in ("start", "end", "days")}


# --------------------------------------------------------------------------
# 数据质量
# --------------------------------------------------------------------------
def quality(db: Session, brand_id: str) -> dict:
    """数据完整率：四个必填结论字段的填充比例。

    判定每个字段的"有效填充数"，四项取最弱项作为整体完整率——
    只要有一列缺失，该记录就不可用于计算，比按行"全有才算"更严格也更可解释。
    """
    total = int(db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id).count())
    if total == 0:
        return {"total": 0, "complete": 0, "rate": 0.0, "missing": {}}

    base = db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id)
    checks = {
        "提及判定": base.filter(m.AnswerRecord.mentioned.isnot(None)).count(),
        "排名": base.filter(m.AnswerRecord.rank.isnot(None), m.AnswerRecord.rank > 0).count(),
        "情感": base.filter(m.AnswerRecord.sentiment.isnot(None), m.AnswerRecord.sentiment != "").count(),
        "提问关联": base.filter(m.AnswerRecord.prompt_id.isnot(None), m.AnswerRecord.prompt_id != "").count(),
        "引用明细": int(
            db.query(func.count(func.distinct(m.Citation.answer_id)))
            .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
            .filter(m.AnswerRecord.brand_id == brand_id)
            .scalar()
            or 0
        ),
    }
    weakest = min(checks.values())
    return {
        "total": total,
        "complete": int(weakest),
        "rate": round(weakest / total * 100, 2),
        "missing": {k: total - int(v) for k, v in checks.items() if int(v) < total},
    }


def unlinked_card_count(db: Session, brand_id: str) -> int:
    """未关联到回答记录的商品卡数量（漏斗不可计算的部分）。

    关联判定以 product_card_answers 出现记录为准（P0-A）；迁移前/手工写入、
    没有出现记录的历史卡回退到 product_cards.answer_id。
    """
    linked_ids = {
        cid for (cid,) in (
            db.query(m.ProductCardAnswer.card_id)
            .join(m.ProductCard, m.ProductCardAnswer.card_id == m.ProductCard.id)
            .filter(m.ProductCard.brand_id == brand_id)
            .all()
        ) if cid
    }
    linked_ids |= {
        cid for (cid,) in (
            db.query(m.ProductCard.id)
            .filter(m.ProductCard.brand_id == brand_id,
                    m.ProductCard.answer_id.isnot(None))
            .all()
        ) if cid
    }
    query = db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id)
    if linked_ids:
        query = query.filter(~m.ProductCard.id.in_(linked_ids))
    return int(query.count())
