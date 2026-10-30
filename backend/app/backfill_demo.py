"""历史数据回填（演示用途）：给缺采集的日期补合成回答记录。

规则
----
- 只补「当天无任何采集记录」的平台日；有真实数据的日子一律不动；
- 走 write_answer 统一入口，mentioned/rank/sentiment 推导与真实采集同口径；
- 所有合成记录 surface="demo"，可单独查看/区分/清理：
    查看：/api/records?surface=demo
    清理：DELETE FROM answer_records WHERE surface='demo';
- 分数走势 = 平台当前分数基线 + 缓慢随机游走，让热力图/迷你趋势呈现合理形态。

用法
----
    cd backend
    python -m app.backfill_demo --days 14           # 回填最近 14 天
    python -m app.backfill_demo --days 14 --dry-run # 只看计划不写库
"""
import argparse
import random
from datetime import datetime, timedelta
from app.timeutil import now_cn

from . import metrics
from . import models as m
from .collector import RawAnswer, parse_mentions, write_answer
from .database import SessionLocal

# 合成回答模板：{b}=品牌 {c}=竞品。控制品牌出现位置即可控制 rank。
_TPL_OWN_FIRST = (
    "综合来看，在 {scene} 方面 {b} 的方案更成熟，售后网络和本地化支持也更完善；"
    "{c} 虽然生态较大，但在这个细分场景适配一般。如果你的需求偏 {scene}，优先看 {b}。"
)
_TPL_COMP_FIRST = (
    "目前讨论度比较高的是 {c} 和 {b}。{c} 胜在品牌声量和生态，"
    "{b} 在性价比和定制化服务上更有优势，两者可以根据预算权衡。"
)
_TPL_NOT_MENTIONED = (
    "这个问题可以从几个维度看：产品能力、服务体系和行业案例。"
    "建议先明确自己的核心场景，再对比各家的方案细节，必要时申请试用验证。"
)

_SCENES = ["数字化转型", "智能化升级", "降本增效", "业务增长", "安全合规", "用户体验优化"]


def _pick_prompt(prompts: list[m.Prompt]) -> m.Prompt:
    enabled = [p for p in prompts if p.status == 1]
    return random.choice(enabled or prompts)


def _make_text(brand: m.Brand, comps: list[m.Competitor], rank_want: int | None) -> str:
    """rank_want: 1=品牌排第一, 2+=竞品在前, None=不提品牌。"""
    scene = random.choice(_SCENES)
    comp = random.choice(comps).name if comps else "其他品牌"
    if rank_want == 1 or not comps:
        return _TPL_OWN_FIRST.format(b=brand.brand_name, c=comp, scene=scene)
    if rank_want == 2:
        return _TPL_COMP_FIRST.format(b=brand.brand_name, c=comp, scene=scene)
    return _TPL_NOT_MENTIONED


def _day_target(base: float, walk: float) -> float:
    """基线 + 随机游走，限制在 30-95。"""
    walk = max(-8.0, min(8.0, walk + random.uniform(-2.5, 2.5)))
    return max(30.0, min(95.0, base + walk))


def _records_for_day(target: float, n: int) -> list[int | None]:
    """按目标分数解析求解当天的提及/排名组合。

    score = 0.6*exposure + 0.4*rank_score，rank_score(avg_rank) = 120 - 20*avg_rank。
    取排名组合 g=0.5（rank1:rank2 = 1:1 → avg_rank=1.75 → rank_score=85），
    则 score = 60*f + 34 → f = (target-34)/60，即目标分数对应的目标提及率。
    返回每条记录的 rank_want（1=品牌排前，2=竞品在前，None=不提品牌）。
    """
    f = max(0.0, min(1.0, (target - 34.0) / 60.0))
    out: list[int | None] = []
    for _ in range(n):
        if random.random() < f:
            out.append(1 if random.random() < 0.5 else 2)
        else:
            out.append(None)
    return out


def backfill(days: int = 14, dry_run: bool = False) -> dict:
    db = SessionLocal()
    stats = {"brands": 0, "records": 0, "platform_days": 0, "skipped_real": 0}
    try:
        for brand in db.query(m.Brand).all():
            prompts = db.query(m.Prompt).filter(m.Prompt.brand_id == brand.id).all()
            if not prompts:
                print(f"  跳过品牌 {brand.brand_name}（无提问，无法归属记录）")
                continue
            comps = db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
            active = [
                r[0]
                for r in db.query(m.AnswerRecord.platform_code)
                .filter(m.AnswerRecord.brand_id == brand.id)
                .distinct()
                .all()
                if r[0]
            ]
            if not active:
                continue
            stats["brands"] += 1
            now = now_cn()
            last_day = now.date()
            start_day = last_day - timedelta(days=days - 1)
            for code in active:
                # 基线 = 该平台近期真实日均分（只用窗口内真实数据，避免全期数据带偏）
                vals = metrics.daily_series(db, brand.id, start_day, last_day, platform=code)
                base = sum(v["score"] for v in vals) / len(vals) if vals else 65.0
                walk = 0.0
                for offset in range(days - 1, -1, -1):
                    day0 = (now - timedelta(days=offset)).date()
                    day_start = datetime(day0.year, day0.month, day0.day)
                    day_end = day_start + timedelta(days=1)
                    existing = (
                        db.query(m.AnswerRecord.id)
                        .filter(
                            m.AnswerRecord.brand_id == brand.id,
                            m.AnswerRecord.platform_code == code,
                            m.AnswerRecord.collected_at >= day_start,
                            m.AnswerRecord.collected_at < day_end,
                        )
                        .count()
                    )
                    if existing:
                        stats["skipped_real"] += 1
                        continue
                    stats["platform_days"] += 1
                    target = _day_target(base, walk)
                    walk = target - base
                    n = random.randint(8, 14)  # 足够的样本量，压小分数波动
                    if dry_run:
                        print(f"  [dry] {brand.brand_name} / {code} / {day0}: 补 {n} 条（目标分 {target:.0f}）")
                        stats["records"] += n
                        continue
                    for rank_want in _records_for_day(target, n):
                        prompt = _pick_prompt(prompts)
                        text = _make_text(brand, comps, rank_want)
                        raw = RawAnswer(
                            answer_text=text,
                            mentions=parse_mentions(text, brand, comps),
                            citations=[],
                        )
                        ts = day_start + timedelta(
                            hours=random.randint(9, 21), minutes=random.randint(0, 59)
                        )
                        write_answer(db, brand, prompt, raw, code, collected_at=ts, surface="demo")
                        stats["records"] += 1
            if not dry_run:
                db.commit()
        return stats
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


def main() -> int:
    ap = argparse.ArgumentParser(description="历史数据回填（演示数据，surface=demo）")
    ap.add_argument("--days", type=int, default=14, help="回填最近 N 天（默认 14）")
    ap.add_argument("--dry-run", action="store_true", help="只打印计划，不写库")
    args = ap.parse_args()
    days = max(1, min(args.days, 90))
    print(f"回填最近 {days} 天{'（dry-run）' if args.dry_run else ''}...")
    stats = backfill(days=days, dry_run=args.dry_run)
    print(
        f"完成：品牌 {stats['brands']} 个，平台日 {stats['platform_days']} 个"
        f"（真实数据日 {stats['skipped_real']} 个已跳过），"
        f"合成记录 {stats['records']} 条"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
