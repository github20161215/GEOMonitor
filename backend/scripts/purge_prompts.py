"""删除指定品牌的全部用户提问（prompts）及其分组。

用法（容器内）:
    python purge_prompts.py 新华三                 # dry-run
    python purge_prompts.py 新华三 --apply         # 真删
    python purge_prompts.py 新华三 --apply --keep-groups   # 保留空分组

事务说明（2026-11-13）:
- 商品卡预清理与主删除使用同一个数据库连接/事务；
- `--apply` 任一 SQL 失败时整体回滚，不会留下「商品卡已调整、提问未删除」的中间态；
- dry-run 在 SAVEPOINT 中模拟商品卡清理并回滚，输出真实会保留/删除的卡片数量。
"""
import os
import sys
from pathlib import Path

from sqlalchemy import create_engine, text
from sqlalchemy.orm import Session

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app import models as mm  # noqa: E402
from app import product_card_service  # noqa: E402

args = sys.argv[1:]
apply = "--apply" in args
keep_groups = "--keep-groups" in args
args = [a for a in args if not a.startswith("--")]
brand_name = args[0]

eng = create_engine(os.environ["DATABASE_URL"], future=True)
plan = []

_CARD_KEYS = ("removed_links", "removed_orphan_links", "kept_cards",
              "relinked_cards", "deleted_cards")


def _cleanup_cards(s: Session, pids: list[str]) -> dict:
    """在调用方事务内清理商品卡（P0-D）。

    - 先按回答删出现记录并回填共享卡；
    - 再兜底处理「出现记录声称来自待删提问、但回答不属于该提问」的脏数据；
    - 最后按提问清理没有出现记录的历史卡，并同步店铺。
    """
    aids = [x for (x,) in s.query(mm.AnswerRecord.id).filter(
        mm.AnswerRecord.prompt_id.in_(pids or ["-"])).all()]
    stats = product_card_service.detach_answers(s, aids)

    extra = {
        aid for (aid,) in s.query(mm.ProductCardAnswer.answer_id)
        .filter(mm.ProductCardAnswer.prompt_id.in_(pids or ["-"])).all()
        if aid
    }
    if extra:
        st = product_card_service.detach_answers(s, sorted(extra))
        for key in _CARD_KEYS:
            stats[key] = int(stats.get(key, 0)) + int(st.get(key, 0))
        stats["brand_ids"] |= st["brand_ids"]

    for pid in pids:
        st = product_card_service.detach_prompt(s, pid)
        for key in _CARD_KEYS:
            stats[key] = int(stats.get(key, 0)) + int(st.get(key, 0))
        stats["brand_ids"] |= st["brand_ids"]
    for bid in stats["brand_ids"]:
        product_card_service.sync_stores(s, bid)
    s.flush()
    return stats


def _card_cleanup(s: Session, pids: list[str], real: bool) -> dict:
    """apply 时真实执行；dry-run 时在 SAVEPOINT 中模拟后回滚。"""
    if real:
        return _cleanup_cards(s, pids)
    savepoint = s.begin_nested()
    try:
        stats = _cleanup_cards(s, pids)
    finally:
        savepoint.rollback()
    return stats


def count(c, label, sql, params):
    n = c.execute(text(sql), params).scalar()
    plan.append((label, n))
    return n


with eng.connect() as c:
    trans = c.begin()
    session = Session(bind=c)
    try:
        bid = c.execute(
            text("SELECT id FROM brands WHERE brand_name=:n"),
            {"n": brand_name}).scalar()
        if not bid:
            raise SystemExit(f"brand not found: {brand_name}")
        p = {"b": bid}
        print(f"brand={brand_name} id={bid} apply={apply} "
              f"keep_groups={keep_groups}\n")
        if apply:
            print("[!] --apply 会写入数据库；执行前请确认已完成备份。\n")

        print("== 将被删除的分组 ==")
        for r in c.execute(text("""SELECT g.id, g.title_name, COUNT(p.id)
                                   FROM prompt_groups g
                                   LEFT JOIN prompts p ON p.group_id=g.id
                                   WHERE g.brand_id=:b
                                   GROUP BY g.id, g.title_name"""), p):
            print(f"  {r[0]}  {r[1]}  ({r[2]} 条提问)")

        pids = [x for (x,) in session.query(mm.Prompt.id).filter(
            mm.Prompt.brand_id == bid).all()]
        card_stats = _card_cleanup(session, pids, apply)
        print(f"[商品卡] 删除出现记录 {card_stats['removed_links']}，"
              f"保留/回填 {card_stats['relinked_cards']}，"
              f"删除卡片 {card_stats['deleted_cards']}")
        print(f"[cards] removed_links={card_stats['removed_links']} "
              f"kept={card_stats['kept_cards']} "
              f"relinked={card_stats['relinked_cards']} "
              f"deleted={card_stats['deleted_cards']}")

        # 1) 有 prompt_id 的子表（商品卡已由上方统一处理）
        subs = [r[0] for r in c.execute(text("""
            SELECT table_name FROM information_schema.columns
            WHERE table_schema=DATABASE() AND column_name='prompt_id'
              AND table_name <> 'prompts'"""))]
        for t in sorted(subs):
            if t in ("product_cards", "product_card_answers"):
                continue
            count(c, t, f"SELECT COUNT(*) FROM `{t}` "
                        "WHERE prompt_id IN (SELECT id FROM prompts "
                        "WHERE brand_id=:b)", p)
            if apply:
                c.execute(text(f"DELETE FROM `{t}` WHERE prompt_id IN "
                               "(SELECT id FROM prompts WHERE brand_id=:b)"), p)

        # 2) 提问主表
        count(c, "prompts",
              "SELECT COUNT(*) FROM prompts WHERE brand_id=:b", p)
        if apply:
            c.execute(text("DELETE FROM prompts WHERE brand_id=:b"), p)

        # 3) 分组
        if not keep_groups:
            count(c, "prompt_groups",
                  "SELECT COUNT(*) FROM prompt_groups WHERE brand_id=:b", p)
            if apply:
                c.execute(text(
                    "DELETE FROM prompt_groups WHERE brand_id=:b"), p)

        # 全部成功才提交；任一异常在 finally 前回滚整个事务
        trans.commit()
    except BaseException:
        trans.rollback()
        raise
    finally:
        session.close()

print("\n== 明细 ==")
total = 0
for label, n in plan:
    if n:
        total += n
        print(f"  {label:24s} {n:>6}")
print(f"  {'合计':24s} {total:>6}")
print("\n" + ("已删除并 COMMIT" if apply else
              "DRY-RUN，未改动（加 --apply 执行）"))
