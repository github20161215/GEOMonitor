"""统计指标定义删除权限验收：普通管理员（已授权栏目）可增改、删除 403；超管可删。"""
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import SessionLocal  # noqa: E402
from app import models as m  # noqa: E402

BASE = "http://127.0.0.1:8099"
USER = "acc_metric_del"
PASS = "acc_metric_del_pw"
results = []


def rec(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"   {detail}" if detail else ""))


def main():
    db = SessionLocal()
    brand = db.query(m.Brand).filter(m.Brand.deleted_at.is_(None)).first()
    bid = brand.id
    db.query(m.AdminUser).filter(m.AdminUser.username == USER).delete()
    db.query(m.MetricDef).filter(m.MetricDef.name.like("acc_metric_del_%")).delete(synchronize_session=False)
    db.commit()
    db.close()

    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": "admin", "password": "admin"}, timeout=10)
    SH = {"Authorization": "Bearer " + r.json()["token"]}

    r = requests.post(f"{BASE}/api/admin/managers", headers=SH,
                      json={"username": USER, "password": PASS, "perms": ["metricDefs"], "enabled": True,
                            "remark": "acc metric del"}, timeout=10)
    uid = r.json().get("id")
    rec("P0 建临时普通管理员（仅授权统计指标定义）", r.status_code == 200, str(r.status_code))

    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": USER, "password": PASS}, timeout=10)
    UH = {"Authorization": "Bearer " + r.json()["token"]}

    r = requests.get(f"{BASE}/api/admin/metric-defs", params={"brand_id": bid}, headers=UH, timeout=10)
    rec("P1 普通管理员可查看指标列表", r.status_code == 200, str(r.status_code))

    r = requests.post(f"{BASE}/api/admin/metric-defs", headers=UH,
                      json={"brand_id": bid, "name": "acc_metric_del_1", "definition": "临时", "target": "1%"}, timeout=10)
    ok = r.status_code == 200
    did = r.json().get("id") if ok else None
    rec("P2 普通管理员可新增指标", ok, str(r.status_code))

    r = requests.put(f"{BASE}/api/admin/metric-defs/{did}", headers=UH, json={"definition": "改过"}, timeout=10)
    rec("P3 普通管理员可编辑指标", r.status_code == 200, str(r.status_code))

    r = requests.delete(f"{BASE}/api/admin/metric-defs/{did}", headers=UH, timeout=10)
    rec("P4 普通管理员删除 403", r.status_code == 403, f"{r.status_code} {r.text[:80]}")

    r = requests.delete(f"{BASE}/api/admin/metric-defs/{did}", headers=SH, timeout=10)
    rec("P5 超管删除 200", r.status_code == 200, str(r.status_code))

    # 未登录
    r = requests.delete(f"{BASE}/api/admin/metric-defs/{did}", timeout=10)
    rec("P6 未登录删除 401", r.status_code == 401, str(r.status_code))

    if uid:
        requests.delete(f"{BASE}/api/admin/managers/{uid}", headers=SH, timeout=10)
    db = SessionLocal()
    left = db.query(m.AdminUser).filter(m.AdminUser.username == USER).count()
    tmp = db.query(m.MetricDef).filter(m.MetricDef.name.like("acc_metric_del_%")).count()
    db.query(m.AuditLog).filter(m.AuditLog.user_name == USER).delete()
    db.commit()
    db.close()
    rec("P7 测试账号/临时指标已清理", left == 0 and tmp == 0, f"管理员 {left} / 指标 {tmp}")

    bad = [n for n, ok in results if not ok]
    print(f"\n==== {len(results) - len(bad)}/{len(results)} PASS ====")
    if bad:
        print("FAILED:", bad)


if __name__ == "__main__":
    main()
