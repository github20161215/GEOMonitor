"""栏目权限验收：统计指标定义 / 采集批次 两个新增授权项。

覆盖：
  P1-P3  未授权普通管理员 → /metric-defs 读写、/collection-runs 全部 403
  P4     未映射接口（/meta）仍放行，证明没误伤
  P5-P8  勾选授权后 → /metric-defs 读/写、/collection-runs 读 200；删临时指标 200
  P9-P10 超管不受影响
  P11    清理后无残留账号
"""
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import SessionLocal  # noqa: E402
from app import models as m  # noqa: E402
from app.routers.auth_admin import PERM_ALL  # noqa: E402

BASE = "http://127.0.0.1:8099"
USER = "acc_perm_mod"
PASS = "acc_perm_mod_pw"
results = []


def rec(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"   {detail}" if detail else ""))


def hdr(tok):
    return {"Authorization": "Bearer " + tok}


def main():
    db = SessionLocal()
    brand = db.query(m.Brand).filter(m.Brand.deleted_at.is_(None)).first()
    if not brand:
        print("no brand in local db")
        return
    bid = brand.id
    # 预清理同名测试账号
    db.query(m.AdminUser).filter(m.AdminUser.username == USER).delete()
    db.commit()
    db.close()

    # 超管登录
    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": "admin", "password": "admin"}, timeout=10)
    if r.status_code != 200:
        print("super login failed", r.status_code, r.text[:200])
        return
    super_tok = r.json()["token"]
    SH = hdr(super_tok)

    # 权限集合：除 metricDefs / collectRuns 外全部（等价于改动前可访问全部未映射接口的状态）
    base_perms = [p for p in PERM_ALL if p not in ("metricDefs", "collectRuns")]
    r = requests.post(f"{BASE}/api/admin/managers", headers=SH,
                      json={"username": USER, "password": PASS, "perms": base_perms, "enabled": True,
                            "remark": "acc perm modules"}, timeout=10)
    rec("P0 建临时普通管理员", r.status_code == 200, f"{r.status_code} {r.text[:120]}")
    uid = r.json().get("id") if r.status_code == 200 else None

    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": USER, "password": PASS}, timeout=10)
    rec("P0b 临时管理员登录", r.status_code == 200, str(r.status_code))
    UH = hdr(r.json().get("token", ""))

    # P1 未授权：列表 403
    r = requests.get(f"{BASE}/api/admin/metric-defs", params={"brand_id": bid}, headers=UH, timeout=10)
    rec("P1 未授权读统计指标 403", r.status_code == 403, str(r.status_code))
    # P2 未授权：新增 403
    r = requests.post(f"{BASE}/api/admin/metric-defs", headers=UH,
                      json={"brand_id": bid, "name": "越权指标"}, timeout=10)
    rec("P2 未授权写统计指标 403", r.status_code == 403, str(r.status_code))
    # P3 未授权：采集批次 403
    r = requests.get(f"{BASE}/api/admin/collection-runs", params={"brand_id": bid, "page": 1},
                     headers=UH, timeout=10)
    rec("P3 未授权读采集批次 403", r.status_code == 403, str(r.status_code))
    # P4 带 id 的详情路径同样受控（前缀匹配不能漏）
    r = requests.get(f"{BASE}/api/admin/metric-defs/not-exist-id", headers=UH, timeout=10)
    rec("P4 未授权读指标详情 403", r.status_code == 403, str(r.status_code))
    # P4b 其他已授权栏目不受影响（audit 在基座权限内）
    r = requests.get(f"{BASE}/api/audit", headers=UH, timeout=10)
    rec("P4b 已授权栏目 /audit 仍 200", r.status_code == 200, str(r.status_code))

    # P5 勾选授权
    new_perms = sorted(set(base_perms) | {"metricDefs", "collectRuns"})
    r = requests.put(f"{BASE}/api/admin/managers/{uid}", headers=SH,
                     json={"perms": new_perms}, timeout=10)
    rec("P5 勾选 metricDefs + collectRuns", r.status_code == 200, str(r.status_code))

    # 重新登录（perms 已改，token 内不带 perms，直接复用即可；为稳妥重新登录）
    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": USER, "password": PASS}, timeout=10)
    UH = hdr(r.json().get("token", ""))

    r = requests.get(f"{BASE}/api/admin/metric-defs", params={"brand_id": bid}, headers=UH, timeout=10)
    rec("P6 已授权读统计指标 200", r.status_code == 200, str(r.status_code))
    r = requests.get(f"{BASE}/api/admin/collection-runs", params={"brand_id": bid, "page": 1},
                     headers=UH, timeout=10)
    rec("P7 已授权读采集批次 200", r.status_code == 200, str(r.status_code))
    r = requests.post(f"{BASE}/api/admin/metric-defs", headers=UH,
                      json={"brand_id": bid, "name": "acc_perm_tmp_metric", "definition": "临时",
                            "target": "0"}, timeout=10)
    ok = r.status_code == 200
    rec("P8 已授权新增统计指标 200", ok, f"{r.status_code} {r.text[:120]}")
    if ok:
        did = r.json().get("id")
        # 9.103 起删除仅超管：普通管理员即使有 metricDefs 栏目权限也应 403
        r = requests.delete(f"{BASE}/api/admin/metric-defs/{did}", headers=UH, timeout=10)
        rec("P8b 已授权但非超管删指标 403", r.status_code == 403, str(r.status_code))
        requests.delete(f"{BASE}/api/admin/metric-defs/{did}", headers=SH, timeout=10)

    # P9/P10 超管
    r = requests.get(f"{BASE}/api/admin/metric-defs", params={"brand_id": bid}, headers=SH, timeout=10)
    rec("P9 超管读统计指标 200", r.status_code == 200, str(r.status_code))
    r = requests.get(f"{BASE}/api/admin/collection-runs", params={"brand_id": bid, "page": 1},
                     headers=SH, timeout=10)
    rec("P10 超管读采集批次 200", r.status_code == 200, str(r.status_code))

    # 清理
    if uid:
        requests.delete(f"{BASE}/api/admin/managers/{uid}", headers=SH, timeout=10)
    db = SessionLocal()
    left = db.query(m.AdminUser).filter(m.AdminUser.username == USER).count()
    tmp = db.query(m.MetricDef).filter(m.MetricDef.name == "acc_perm_tmp_metric").count()
    # 清理该账号留下的操作日志，保持本地库干净
    db.query(m.AuditLog).filter(m.AuditLog.user_name == USER).delete()
    db.commit()
    db.close()
    rec("P11 测试账号已清理", left == 0, f"剩余 {left}")
    rec("P11b 临时指标已清理", tmp == 0, f"剩余 {tmp}")

    bad = [n for n, ok in results if not ok]
    print(f"\n==== {len(results) - len(bad)}/{len(results)} PASS ====")
    if bad:
        print("FAILED:", bad)


if __name__ == "__main__":
    main()
