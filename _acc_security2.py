"""复测 S11/S12/S15 + 补充：管理员停用、超管代建令牌、后台生成令牌的归属。"""
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import SessionLocal  # noqa: E402
from app import models as m  # noqa: E402

BASE = "http://127.0.0.1:8099"
results = []


def rec(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"   {detail}" if detail else ""))


def login(u, p):
    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": u, "password": p}, timeout=10)
    return r.json()["token"] if r.status_code == 200 else None


at = login("admin", "admin")
AH = {"Authorization": f"Bearer {at}"}
op_t = login("op1", "op1pass")
OPH = {"Authorization": f"Bearer {op_t}"}

# 1 后台为 op1 生成令牌（超管指定 admin_id）
r = requests.post(f"{BASE}/api/admin/mcp/tokens",
                  json={"name": "acc-op1-v2", "expires_days": 7, "admin_id": 2}, headers=AH, timeout=10)
j = r.json() if r.status_code == 200 else {}
raw = j.get("token") or j.get("token_raw") or ""
new_id = j.get("id")
rec("S11 超管可为他人生成令牌（归属正确）", r.status_code == 200 and j.get("admin_id") == 2 and bool(raw),
    f"{r.status_code} admin_id={j.get('admin_id')} token={bool(raw)}")

# 2 普通管理员指定他人 → 403（设计如此）
r2 = requests.post(f"{BASE}/api/admin/mcp/tokens",
                   json={"name": "op1-hack", "expires_days": 7, "admin_id": 1}, headers=OPH, timeout=10)
rec("S12 普通管理员代他人建令牌被拒 403", r2.status_code == 403, f"{r2.status_code} {r2.text[:50]}")

# 3 普通管理员令牌列表只含自己
r3 = requests.get(f"{BASE}/api/admin/mcp/tokens", headers=OPH, timeout=10)
j3 = r3.json() if r3.status_code == 200 else {}
only_self = all(x.get("admin_id") == 2 for x in j3.get("list", []))
rec("S13 普通管理员只看自己的令牌", r3.status_code == 200 and only_self and len(j3.get("list", [])) >= 1,
    f"n={len(j3.get('list', []))} only_self={only_self}")

# 4 新令牌可用
H = {"Authorization": f"Bearer {raw}"}
r4 = requests.get(f"{BASE}/api/mcp/ping", headers=H, timeout=10)
rec("S14 新令牌可用", r4.status_code == 200, r4.status_code)

# 5 精确停用这条令牌 → 立即 401
db = SessionLocal()
try:
    tk = db.get(m.McpToken, new_id)
    tk.enabled = False
    db.commit()
finally:
    db.close()
r5 = requests.get(f"{BASE}/api/mcp/ping", headers=H, timeout=10)
rec("S15 停用令牌立即 401", r5.status_code == 401, f"{r5.status_code} {r5.text[:50]}")

# 6 管理员停用 → 已启用令牌也 401
r6 = requests.post(f"{BASE}/api/admin/mcp/tokens",
                   json={"name": "acc-op1-v3", "expires_days": 7, "admin_id": 2}, headers=AH, timeout=10)
j6 = r6.json() if r6.status_code == 200 else {}
raw6 = j6.get("token") or ""
H6 = {"Authorization": f"Bearer {raw6}"}
before = requests.get(f"{BASE}/api/mcp/ping", headers=H6, timeout=10).status_code
db = SessionLocal()
try:
    db.get(m.AdminUser, 2).enabled = False
    db.commit()
finally:
    db.close()
after = requests.get(f"{BASE}/api/mcp/ping", headers=H6, timeout=10).status_code
rec("S16 管理员停用后令牌失效", before == 200 and after == 401, f"停用前 {before} → 停用后 {after}")

# 复原 op1
db = SessionLocal()
try:
    db.get(m.AdminUser, 2).enabled = True
    db.commit()
finally:
    db.close()

ok_n = sum(1 for _, ok in results if ok)
print(f"\nRESULT: {ok_n}/{len(results)} PASS")
