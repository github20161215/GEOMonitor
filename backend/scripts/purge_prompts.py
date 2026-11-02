"""删除指定品牌的全部用户提问（prompts）及其分组。

用法（容器内）:
    python purge_prompts.py 新华三                 # dry-run
    python purge_prompts.py 新华三 --apply         # 真删
    python purge_prompts.py 新华三 --apply --keep-groups   # 保留空分组
"""
import os
import sys

from sqlalchemy import create_engine, text

args = sys.argv[1:]
apply = "--apply" in args
keep_groups = "--keep-groups" in args
args = [a for a in args if not a.startswith("--")]
brand_name = args[0]

eng = create_engine(os.environ["DATABASE_URL"], future=True)
plan = []


def count(c, label, sql, params):
    n = c.execute(text(sql), params).scalar()
    plan.append((label, n))
    return n


with eng.begin() as c:
    bid = c.execute(text("SELECT id FROM brands WHERE brand_name=:n"), {"n": brand_name}).scalar()
    if not bid:
        raise SystemExit(f"brand not found: {brand_name}")
    p = {"b": bid}
    print(f"brand={brand_name} id={bid} apply={apply} keep_groups={keep_groups}\n")

    print("== 将被删除的分组 ==")
    for r in c.execute(text("""SELECT g.id, g.title_name, COUNT(p.id)
                               FROM prompt_groups g LEFT JOIN prompts p ON p.group_id=g.id
                               WHERE g.brand_id=:b GROUP BY g.id, g.title_name"""), p):
        print(f"  {r[0]}  {r[1]}  ({r[2]} 条提问)")

    # 1) 有 prompt_id 的子表
    subs = [r[0] for r in c.execute(text("""
        SELECT table_name FROM information_schema.columns
        WHERE table_schema=DATABASE() AND column_name='prompt_id'
          AND table_name <> 'prompts'"""))]
    for t in sorted(subs):
        count(c, t, f"SELECT COUNT(*) FROM `{t}` WHERE prompt_id IN (SELECT id FROM prompts WHERE brand_id=:b)", p)
        if apply:
            c.execute(text(f"DELETE FROM `{t}` WHERE prompt_id IN (SELECT id FROM prompts WHERE brand_id=:b)"), p)

    # 2) 提问主表
    count(c, "prompts", "SELECT COUNT(*) FROM prompts WHERE brand_id=:b", p)
    if apply:
        c.execute(text("DELETE FROM prompts WHERE brand_id=:b"), p)

    # 3) 分组
    if not keep_groups:
        count(c, "prompt_groups", "SELECT COUNT(*) FROM prompt_groups WHERE brand_id=:b", p)
        if apply:
            c.execute(text("DELETE FROM prompt_groups WHERE brand_id=:b"), p)

print("\n== 明细 ==")
total = 0
for label, n in plan:
    if n:
        total += n
        print(f"  {label:24s} {n:>6}")
print(f"  {'合计':24s} {total:>6}")
print("\n" + ("已删除并 COMMIT" if apply else "DRY-RUN，未改动（加 --apply 执行）"))
