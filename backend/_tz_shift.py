# 一次性数据迁移（9.62）：存量 DATETIME 列 +8 小时平移（UTC -> 北京时间）
# 带 app_meta 标记，重复执行会自动跳过。必须在服务停止状态下执行！
from sqlalchemy import inspect, text

from app.database import engine, SessionLocal
from app import models as m

MARK_KEY = "tz_shift_cn_2026_10_30"
HOURS = 8

insp = inspect(engine)
with engine.begin() as conn:
    if not insp.has_table("app_meta"):
        conn.execute(text("CREATE TABLE app_meta (k VARCHAR(50) PRIMARY KEY, v VARCHAR(200) NOT NULL)"))
        print("已创建 app_meta 表")
    row = conn.execute(text("SELECT v FROM app_meta WHERE k = :k"), {"k": MARK_KEY}).fetchone()
    if row:
        print("已执行过时区平移，跳过。")
        raise SystemExit(0)

    tables = insp.get_table_names()
    total = 0
    for t in tables:
        cols = [c["name"] for c in insp.get_columns(t)
                if str(c["type"]).upper().startswith(("DATETIME", "TIMESTAMP"))]
        for c in cols:
            r = conn.execute(text(f"UPDATE `{t}` SET `{c}` = DATE_ADD(`{c}`, INTERVAL {HOURS} HOUR) WHERE `{c}` IS NOT NULL"))
            if r.rowcount:
                print(f"  {t}.{c}: +{HOURS}h x {r.rowcount} 行")
                total += r.rowcount
    conn.execute(text("INSERT INTO app_meta (k, v) VALUES (:k, :v)"),
                 {"k": MARK_KEY, "v": "done"})
print(f"平移完成，共 {total} 行")

# 按天预聚合表不能平移（Date 键），清掉让 recompute 重建
db = SessionLocal()
n = db.query(m.MetricDaily).delete()
db.commit()
print("清空 metric_daily:", n, "行（等待 recompute 重建）")
db.close()

# 立即重建按天指标
from app.recompute import run as recompute_all
recompute_all()
print("metric_daily 已按北京时间重建")
