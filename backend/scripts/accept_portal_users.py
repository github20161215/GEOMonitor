"""前台用户管理 + 品牌隔离验收（本地 8097）"""
import json
import sys

import requests

B = "http://127.0.0.1:8097"
S = requests.Session()
S.trust_env = False
BRAND_A = "1792710969272073230"  # 新华三
BRAND_B = "1793052780210059931"  # 蒙牛
ok = fail = 0


def chk(name, cond, extra=""):
    global ok, fail
    if cond:
        ok += 1
        print(f"PASS {name}")
    else:
        fail += 1
        print(f"FAIL {name} {extra}")


# --- 后台管理员登录 ---
r = S.post(f"{B}/api/admin/auth/login", json={"username": "admin", "password": "admin"})
chk("管理员登录", r.status_code == 200, r.text[:120])
AT = r.json().get("token", "")
AH = {"Authorization": f"Bearer {AT}"}

# --- 未登录访问数据接口 ---
r = requests.get(f"{B}/api/dashboard/overview?brand_id={BRAND_A}", timeout=10)
chk("未登录读数据 401", r.status_code == 401, r.status_code)

# --- 后台不受影响 ---
r = requests.get(f"{B}/api/meta", headers=AH, timeout=10)
chk("管理员带令牌可读 meta", r.status_code == 200 and len(r.json().get("brands", [])) >= 2, r.text[:100])

# --- 新建前台用户（仅授权新华三） ---
r = S.post(f"{B}/api/admin/portal-users", headers=AH, json={
    "username": "acc_client", "password": "Pw123456", "display_name": "验收客户",
    "brand_ids": [BRAND_A], "enabled": True, "expires_at": "", "remark": "验收脚本",
})
uid = r.json().get("id") if r.status_code == 200 else None
chk("超管新建前台用户", r.status_code == 200 and uid, r.text[:150])

r = S.get(f"{B}/api/admin/portal-users", headers=AH)
lst = r.json().get("list", []) if r.status_code == 200 else []
chk("列表返回且品牌回填", any(x["username"] == "acc_client" and x["brands"] and x["brands"][0]["id"] == BRAND_A for x in lst), json.dumps(lst, ensure_ascii=False)[:160])

# --- 普通管理员无权管理 ---
r2 = requests.post(f"{B}/api/admin/auth/login", json={"username": "测试01", "password": "admin"})
if r2.status_code == 200:
    NH = {"Authorization": f"Bearer {r2.json()['token']}"}
    r = requests.get(f"{B}/api/admin/portal-users", headers=NH, timeout=10)
    chk("普通管理员访问用户管理 403", r.status_code == 403, r.status_code)
else:
    chk("普通管理员访问用户管理 403", False, f"登录失败 {r2.status_code}")

# --- 错密码 / 不存在 ---
r = requests.post(f"{B}/api/portal/auth/login", json={"username": "acc_client", "password": "bad"})
chk("密码错误 401", r.status_code == 401, r.text[:80])

# --- 前台登录 ---
P = requests.Session()
P.trust_env = False
r = P.post(f"{B}/api/portal/auth/login", json={"username": "acc_client", "password": "Pw123456"})
chk("前台登录成功", r.status_code == 200 and bool(P.cookies.get("ab_portal")), r.text[:120])
chk("登录响应只含授权品牌", [b["id"] for b in r.json().get("user", {}).get("brands", [])] == [BRAND_A], r.text[:150])

r = P.get(f"{B}/api/portal/auth/me")
chk("会话保持 me", r.status_code == 200 and r.json()["user"]["username"] == "acc_client", r.text[:120])

# --- 品牌隔离 ---
r = P.get(f"{B}/api/meta")
chk("meta 只返回授权品牌", r.status_code == 200 and [b["id"] for b in r.json()["brands"]] == [BRAND_A], r.text[:200])

r = P.get(f"{B}/api/brands")
chk("品牌列表只返回授权品牌", r.status_code == 200 and [b["id"] for b in r.json()["list"]] == [BRAND_A], r.text[:200])

r = P.get(f"{B}/api/team/overview")
chk("团队概览只统计授权品牌", r.status_code == 200 and [x["brand_id"] for x in r.json()["brands"]] == [BRAND_A], r.text[:200])

r = P.get(f"{B}/api/dashboard/overview?brand_id={BRAND_A}")
chk("读授权品牌 200", r.status_code == 200, f"{r.status_code} {r.text[:100]}")

r = P.get(f"{B}/api/dashboard/overview?brand_id={BRAND_B}")
chk("读未授权品牌 403", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

r = P.get(f"{B}/api/brands/{BRAND_B}")
chk("按路径读未授权品牌 403", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

r = P.get(f"{B}/api/prompts")
chk("缺 brand_id 403", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

# --- 只读 ---
r = P.post(f"{B}/api/articles?brand_id={BRAND_A}", json={"brand_id": BRAND_A, "title": "x", "content": "y"})
chk("前台写操作 403", r.status_code == 403, f"{r.status_code} {r.text[:100]}")

# --- 后台接口不能拿前台会话进 ---
r = P.get(f"{B}/api/admin/portal-users")
chk("前台会话访问后台接口 401", r.status_code == 401, r.status_code)

# --- 公开接口不受影响 ---
r = requests.get(f"{B}/api/health", timeout=10)
chk("health 公开", r.status_code == 200, r.status_code)

# --- 停用后立即失效 ---
r = S.put(f"{B}/api/admin/portal-users/{uid}", headers=AH, json={"enabled": False})
chk("停用账号", r.status_code == 200, r.text[:100])
r = P.get(f"{B}/api/meta")
chk("停用后旧会话 401", r.status_code == 401, r.status_code)
r = requests.post(f"{B}/api/portal/auth/login", json={"username": "acc_client", "password": "Pw123456"})
chk("停用后无法登录", r.status_code == 401, r.text[:80])

# --- 到期账号 ---
r = S.put(f"{B}/api/admin/portal-users/{uid}", headers=AH, json={"enabled": True, "expires_at": "2020-01-01"})
chk("设置过期日", r.status_code == 200, r.text[:100])
r = requests.post(f"{B}/api/portal/auth/login", json={"username": "acc_client", "password": "Pw123456"})
chk("过期账号拒绝登录", r.status_code == 401 and "到期" in r.text, r.text[:80])

# --- 改密后旧会话失效 ---
r = S.put(f"{B}/api/admin/portal-users/{uid}", headers=AH, json={"expires_at": "", "password": "Pw654321"})
chk("重置密码", r.status_code == 200, r.text[:100])
r = requests.post(f"{B}/api/portal/auth/login", json={"username": "acc_client", "password": "Pw654321"})
chk("新密码可登录", r.status_code == 200, r.text[:80])

# --- 删除 ---
r = S.delete(f"{B}/api/admin/portal-users/{uid}", headers=AH)
chk("删除用户", r.status_code == 200, r.text[:100])
r = requests.post(f"{B}/api/portal/auth/login", json={"username": "acc_client", "password": "Pw654321"})
chk("删除后无法登录", r.status_code == 401, r.text[:80])

print(f"\nRESULT {ok} PASS / {fail} FAIL")
sys.exit(0 if fail == 0 else 1)
