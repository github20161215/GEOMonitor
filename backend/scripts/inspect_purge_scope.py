"""只读排查：列出品牌，以及指定品牌在各业务表中的数据量（总数 / 今天之前）。

用法（容器内）: python inspect_purge_scope.py 新华三
"""
import os
import sys
from datetime import date

from sqlalchemy import create_engine, text

URL = os.environ.get("DATABASE_URL")
if not URL:
    raise SystemExit("DATABASE_URL missing")

TARGET = sys.argv[1] if len(sys.argv) > 1 else "新华三"
TODAY = date.today()

eng = create_engine(URL, pool_pre_ping=True, future=True)

with eng.connect() as c:
    print("== brands ==")
    for r in c.execute(text("SELECT id, brand_name, status, deleted_at, created_at FROM brands ORDER BY created_at")):
        print(f"  id={r[0]:34s} name={r[1]:10s} status={r[2]} deleted={r[3]} created={r[4]}")

    bid = c.execute(text("SELECT id FROM brands WHERE brand_name=:n"), {"n": TARGET}).scalar()
    print(f"\nTARGET={TARGET} brand_id={bid}  today={TODAY}")
    if not bid:
        raise SystemExit("brand not found")

    tables = [r[0] for r in c.execute(text(
        "SELECT table_name FROM information_schema.tables "
        "WHERE table_schema=DATABASE() ORDER BY table_name"))]

    print("\n== table stats (brand scoped) ==")
    print(f"{'table':30s} {'brand':6s} {'total':>8s} {'before_today':>12s}  time_col")
    for t in tables:
        cols = [r[0] for r in c.execute(text(
            "SELECT column_name FROM information_schema.columns "
            "WHERE table_schema=DATABASE() AND table_name=:t"), {"t": t})]
        if not cols:
            continue
        has_brand = "brand_id" in cols
        time_col = None
        for cand in ("created_at", "started_at", "run_date", "stat_date", "day", "date", "updated_at", "assigned_at"):
            if cand in cols:
                time_col = cand
                break
        where = "WHERE brand_id=:b" if has_brand else ""
        params = {"b": bid} if has_brand else {}
        try:
            total = c.execute(text(f"SELECT COUNT(*) FROM `{t}` {where}"), params).scalar()
            before = None
            if time_col:
                before = c.execute(text(
                    f"SELECT COUNT(*) FROM `{t}` {where + ' AND ' if where else 'WHERE '} "
                    f"`{time_col}` < :d"), {**params, "d": TODAY}).scalar()
        except Exception as e:
            print(f"{t:30s} ERR {e}")
            continue
        if total or before:
            print(f"{t:30s} {str(has_brand):6s} {total:>8} {str(before if before is not None else '-'):>12}  {time_col or 'NO_TIME_COL'}")
