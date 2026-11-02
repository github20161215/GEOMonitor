"""清空指定品牌「某日之前」的业务数据，保留设置类配置。

用法（容器内）:
    python purge_brand_data.py 新华三 --before 2026-11-02            # dry-run
    python purge_brand_data.py 新华三 --before 2026-11-02 --apply    # 真删

保留：brands / prompts / prompt_groups / prompt_tags / metric_defs /
      brand_platform_configs / ai_gen_configs / sentiment_configs /
      competitors / platforms / style_profiles / users / audit_logs
清空：answer_records + answer_mentions + citations + domain_ranks、metric_daily、
      collection_runs、issues、reports、articles(+关联)、materials、
      prompt_collect_batches、collect_shares(+batches)
重置：prompts 上的历史指标聚合字段、brands.task_count
"""
import os
import sys
from datetime import date, datetime

from sqlalchemy import create_engine, text

args = [a for a in sys.argv[1:]]
apply = "--apply" in args
args = [a for a in args if a != "--apply"]
brand_name = args[0]
before = args[2] if len(args) > 2 and args[1] == "--before" else date.today().isoformat()
cut_dt = datetime.fromisoformat(before + " 00:00:00")
cut_d = date.fromisoformat(before)

eng = create_engine(os.environ["DATABASE_URL"], future=True)
plan = []


def run(c, label, sql, params=None, count_sql=None):
    if count_sql is None:
        count_sql = sql.replace("DELETE FROM", "SELECT COUNT(*) FROM", 1)
    n = c.execute(text(count_sql), params or {}).scalar()
    plan.append((label, n))
    if apply and n:
        c.execute(text(sql), params or {})
    return n


with eng.begin() as c:
    bid = c.execute(text("SELECT id FROM brands WHERE brand_name=:n"), {"n": brand_name}).scalar()
    if not bid:
        raise SystemExit(f"brand not found: {brand_name}")
    print(f"brand={brand_name} id={bid} before={cut_dt} apply={apply}\n")

    # 1) 标记待删回答
    c.execute(text("DROP TEMPORARY TABLE IF EXISTS _purge_ans"))
    c.execute(text("CREATE TEMPORARY TABLE _purge_ans (id VARCHAR(32) PRIMARY KEY)"))
    c.execute(text("""INSERT IGNORE INTO _purge_ans (id)
                      SELECT id FROM answer_records WHERE brand_id=:b AND collected_at < :c"""),
              {"b": bid, "c": cut_dt})
    n_ans = c.execute(text("SELECT COUNT(*) FROM _purge_ans")).scalar()
    print(f"[标记] 待删 answer_records = {n_ans}")

    # 2) 所有带 answer_id 的子表
    subs = [r[0] for r in c.execute(text("""
        SELECT table_name FROM information_schema.columns
        WHERE table_schema=DATABASE() AND column_name='answer_id'
          AND table_name NOT IN ('answer_records')"""))]
    for t in sorted(subs):
        run(c, f"{t}", f"DELETE FROM `{t}` WHERE answer_id IN (SELECT id FROM _purge_ans)")

    # 3) 回答主表
    run(c, "answer_records", "DELETE FROM answer_records WHERE id IN (SELECT id FROM _purge_ans)")

    # 4) 品牌 + 时间维度的业务表
    run(c, "domain_ranks", "DELETE FROM domain_ranks WHERE brand_id=:b", {"b": bid})
    run(c, "metric_daily", "DELETE FROM metric_daily WHERE brand_id=:b AND `date` < :d",
        {"b": bid, "d": cut_d})
    run(c, "collection_runs", "DELETE FROM collection_runs WHERE brand_id=:b AND started_at < :c",
        {"b": bid, "c": cut_dt})
    run(c, "issues", "DELETE FROM issues WHERE brand_id=:b AND created_at < :c", {"b": bid, "c": cut_dt})
    run(c, "reports", "DELETE FROM reports WHERE brand_id=:b AND created_at < :c", {"b": bid, "c": cut_dt})
    run(c, "prompt_collect_batches",
        "DELETE FROM prompt_collect_batches WHERE brand_id=:b AND created_at < :c", {"b": bid, "c": cut_dt})

    # 5) 分配采集：先子表（无 brand_id）再分享
    c.execute(text("DROP TEMPORARY TABLE IF EXISTS _purge_share"))
    c.execute(text("CREATE TEMPORARY TABLE _purge_share (id VARCHAR(32) PRIMARY KEY)"))
    c.execute(text("""INSERT IGNORE INTO _purge_share (id)
                      SELECT id FROM collect_shares WHERE brand_id=:b AND created_at < :c"""),
              {"b": bid, "c": cut_dt})
    run(c, "collect_share_batches",
        "DELETE FROM collect_share_batches WHERE share_id IN (SELECT id FROM _purge_share)")
    run(c, "collect_shares", "DELETE FROM collect_shares WHERE id IN (SELECT id FROM _purge_share)")

    # 6) 文章与素材
    c.execute(text("DROP TEMPORARY TABLE IF EXISTS _purge_art"))
    c.execute(text("CREATE TEMPORARY TABLE _purge_art (id VARCHAR(32) PRIMARY KEY)"))
    art_cols = [r[0] for r in c.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema=DATABASE() AND table_name='articles'"))]
    art_time = "created_at" if "created_at" in art_cols else "updated_at"
    c.execute(text(f"""INSERT IGNORE INTO _purge_art (id)
                       SELECT id FROM articles WHERE brand_id=:b AND `{art_time}` < :c"""),
              {"b": bid, "c": cut_dt})
    art_subs = [r[0] for r in c.execute(text("""
        SELECT table_name FROM information_schema.columns
        WHERE table_schema=DATABASE() AND column_name='article_id'
          AND table_name <> 'articles'"""))]
    for t in sorted(art_subs):
        run(c, f"{t}", f"DELETE FROM `{t}` WHERE article_id IN (SELECT id FROM _purge_art)")
    run(c, "articles", "DELETE FROM articles WHERE id IN (SELECT id FROM _purge_art)")
    run(c, "materials", "DELETE FROM materials WHERE brand_id=:b AND created_at < :c", {"b": bid, "c": cut_dt})

    # 7) 重置聚合指标（数据已清，旧指标不能留）
    pc = [r[0] for r in c.execute(text(
        "SELECT column_name FROM information_schema.columns "
        "WHERE table_schema=DATABASE() AND table_name='prompts'"))]
    metrics = [x for x in ("exposure", "avg_rank", "score", "sample_count",
                           "daily_avg_score", "fluctuation", "trace_article_cnt") if x in pc]
    if apply and metrics:
        sets = ", ".join(f"`{m}`=0" for m in metrics)
        res = c.execute(text(f"UPDATE prompts SET {sets} WHERE brand_id=:b"), {"b": bid})
        plan.append(("prompts 指标重置", res.rowcount))
    else:
        plan.append(("prompts 指标重置", 0))
    if apply:
        c.execute(text("UPDATE brands SET task_count=0 WHERE id=:b"), {"b": bid})

print("\n== 明细 ==")
total = 0
for label, n in plan:
    total += n or 0
    if n:
        print(f"  {label:26s} {n:>6}")
print(f"  {'合计':26s} {total:>6}")
print("\n" + ("已提交删除，事务已 COMMIT" if apply else "DRY-RUN，未改动任何数据（加 --apply 执行）"))
