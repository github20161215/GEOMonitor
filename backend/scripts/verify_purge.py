import os
import urllib.request
import json
from datetime import date

from sqlalchemy import create_engine, text

BID = "1792710969272073230"
CUT = "2026-11-02 00:00:00"

eng = create_engine(os.environ["DATABASE_URL"], future=True)
with eng.connect() as c:
    def one(sql, **p):
        return c.execute(text(sql), p).scalar()

    print("== 新华三 应清零 ==")
    checks = {
        "answer_records": "SELECT COUNT(*) FROM answer_records WHERE brand_id=:b",
        "answer_mentions(关联残留)": """SELECT COUNT(*) FROM answer_mentions WHERE answer_id IN
              (SELECT id FROM answer_records WHERE brand_id=:b)""",
        "citations(关联残留)": """SELECT COUNT(*) FROM citations WHERE answer_id IN
              (SELECT id FROM answer_records WHERE brand_id=:b)""",
        "metric_daily": "SELECT COUNT(*) FROM metric_daily WHERE brand_id=:b",
        "collection_runs": "SELECT COUNT(*) FROM collection_runs WHERE brand_id=:b",
        "issues": "SELECT COUNT(*) FROM issues WHERE brand_id=:b",
        "reports": "SELECT COUNT(*) FROM reports WHERE brand_id=:b",
        "articles": "SELECT COUNT(*) FROM articles WHERE brand_id=:b",
        "article_links": "SELECT COUNT(*) FROM article_links WHERE brand_id=:b",
        "materials": "SELECT COUNT(*) FROM materials WHERE brand_id=:b",
        "prompt_collect_batches": "SELECT COUNT(*) FROM prompt_collect_batches WHERE brand_id=:b",
        "collect_shares": "SELECT COUNT(*) FROM collect_shares WHERE brand_id=:b",
    }
    ok = True
    for k, s in checks.items():
        n = one(s, b=BID)
        flag = "PASS" if n == 0 else "FAIL"
        ok = ok and n == 0
        print(f"  [{flag}] {k:26s} {n}")

    print("\n== 设置类 应保留 ==")
    keep = {
        "brands": "SELECT COUNT(*) FROM brands WHERE id=:b",
        "prompts": "SELECT COUNT(*) FROM prompts WHERE brand_id=:b",
        "prompt_groups": "SELECT COUNT(*) FROM prompt_groups WHERE brand_id=:b",
        "metric_defs": "SELECT COUNT(*) FROM metric_defs WHERE brand_id=:b",
        "brand_platform_configs": "SELECT COUNT(*) FROM brand_platform_configs WHERE brand_id=:b",
        "ai_gen_configs": "SELECT COUNT(*) FROM ai_gen_configs WHERE brand_id=:b",
        "sentiment_configs": "SELECT COUNT(*) FROM sentiment_configs WHERE brand_id=:b",
        "competitors": "SELECT COUNT(*) FROM competitors WHERE brand_id=:b",
        "style_profiles": "SELECT COUNT(*) FROM style_profiles WHERE brand_id=:b",
    }
    for k, s in keep.items():
        print(f"  {k:24s} {one(s, b=BID)}")

    print("\n== prompts 指标是否归零 ==")
    r = c.execute(text("""SELECT SUM(exposure), SUM(score), SUM(sample_count), SUM(trace_article_cnt)
                          FROM prompts WHERE brand_id=:b"""), {"b": BID}).fetchone()
    print("  exposure/score/sample/trace 合计 =", r)

    print("\n== 其他品牌未受影响 ==")
    for row in c.execute(text("""SELECT b.brand_name, COUNT(a.id) FROM brands b
                                 LEFT JOIN answer_records a ON a.brand_id=b.id
                                 GROUP BY b.id, b.brand_name""")):
        print(f"  {row[0]:8s} answer_records={row[1]}")

print("\n== 线上接口 ==")
for path in ("/api/meta", "/api/overview?days=30"):
    try:
        req = urllib.request.Request("http://127.0.0.1:8088" + path)
        with urllib.request.urlopen(req, timeout=15) as resp:
            body = resp.read().decode()[:400]
        print(f"  {path} -> {resp.status} {body[:300]}")
    except Exception as e:
        print(f"  {path} ERR {e}")

print("\nRESULT:", "ALL PASS" if ok else "HAS FAIL")
