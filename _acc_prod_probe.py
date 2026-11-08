"""线上验收：普通管理员（prompts+metricDefs）删除类接口 403；接口存在性回归。

只做只读 + 必失败的删除请求（拿不存在的 ID，权限校验先于 404），不产生数据。
"""
import requests

BASE = "https://geo.zs-sy.com"
U, P = "acc_probe", "acc_probe_pw"
res = []


def rec(name, ok, detail=""):
    res.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"   {detail}" if detail else ""))


r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": U, "password": P}, timeout=20)
rec("L1 临时账号登录", r.status_code == 200, str(r.status_code))
H = {"Authorization": "Bearer " + r.json().get("token", "")}

# 已授权栏目可读
for path, params in [("/api/admin/metric-defs", {"brand_id": "x"}),
                     ("/api/admin/collection-runs", {"brand_id": "x", "page": 1})]:
    r = requests.get(BASE + path, params=params, headers=H, timeout=20)
    ok = r.status_code in (200, 404)  # brand_id 不存在应 404，但绝不能是 401/403
    rec(f"L2 已授权可访问 {path}", ok, str(r.status_code))

# 未授权栏目被拦
r = requests.get(f"{BASE}/api/admin/style-profiles", params={"brand_id": "x"}, headers=H, timeout=20)
rec("L3 未授权栏目 风格画像 403", r.status_code == 403, str(r.status_code))

# 删除类：权限校验先于对象校验 → 403
cases = [
    ("/api/admin/prompts/not-exist", "删除提问"),
    ("/api/admin/prompt-groups/not-exist", "删除提问分组"),
    ("/api/admin/metric-defs/not-exist", "删除统计指标定义"),
]
for path, label in cases:
    r = requests.delete(BASE + path, headers=H, timeout=20)
    rec(f"L4 普通管理员{label} 403", r.status_code == 403, f"{r.status_code} {r.text[:70]}")

# 未登录
r = requests.delete(f"{BASE}/api/admin/prompts/not-exist", timeout=20)
rec("L5 未登录删除 401", r.status_code == 401, str(r.status_code))

bad = [n for n, ok in res if not ok]
print(f"\n==== {len(res) - len(bad)}/{len(res)} PASS ====")
if bad:
    print("FAILED:", bad)
