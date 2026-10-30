"""统一时间源（9.62 全局时区改造）：全系统按北京时间（UTC+8）落库与计算。

背景：此前全系统用 datetime.utcnow() 落库，前端直接显示导致慢 8 小时，
且按"天"统计的口径是 UTC 天（北京时间 0-8 点的数据会记到前一天）。
本次改造后：
- 所有新数据统一用 now_cn() 落库（北京时间的 naive datetime，不带时区）；
- 存量数据在 _tz_shift.py 一次性 +8 小时平移，并有 app_meta 标记防重复执行；
- metric_daily 按天聚合表平移后由 recompute 重建。
注意：数据库里存的仍是"不带时区的本地时间"，显示端无需再转换。
"""
from datetime import datetime, timedelta, timezone

TZ_CN = timezone(timedelta(hours=8))


def now_cn() -> datetime:
    """当前北京时间（naive，无时区标记，直接落库/比较）。"""
    return datetime.now(TZ_CN).replace(tzinfo=None)
