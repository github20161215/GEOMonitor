"""安全项 + 后台管理接口验收：403 权限、401 停用/过期、归属隔离、分页、日志范围。"""
import hashlib
import secrets
import sys
from datetime import timedelta
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import SessionLocal  # noqa: E402
from app import models as m  # noqa: E402
from app.routers.auth_admin import hash_password  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

BASE = "http://127.0.0.1:8099"
BRAND = "b_acc_1"
results = []


def rec(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"   {detail}" if detail else ""))


def h(raw):
    return hashlib.sha256(f"answerbit-mcp:{raw}".encode()).hexdigest()


def mk_token(db, admin_id, admin_name, name, expires_in_days=30):
    raw = "abmcp_" + secrets.token_urlsafe(32)
    db.add(m.McpToken(
        id=str(secrets.randbelow(9 * 10 ** 17) + 10 ** 17),
        admin_id=admin_id, admin_name=admin_name, name=name, remark="acc",
        token_hash=h(raw), token_prefix=raw[:12],
        expires_at=now_cn() + timedelta(days=expires_in_days) if expires_in_days else None,
        enabled=True,
    ))
    return raw


db = SessionLocal()
try:
    # 普通管理员 op1：只有 articles 权限
    op1 = db.query(m.AdminUser).filter(m.AdminUser.username == "op1").first()
    if not op1:
        op1 = m.AdminUser(username="op1", password_hash=hash_password("op1pass"),
                          is_super=False, perms=["articles"], enabled=True, remark="acc")
        db.add(op1)
        db.commit()
    op1_id = op1.id
    tok_all = mk_token(db, 1, "admin", "acc-super")
    tok_op1 = mk_token(db, op1_id, "op1", "acc-op1")
    tok_expired = mk_token(db, 1, "admin", "acc-expired", expires_in_days=-1)
    db.commit()

    H = lambda t: {"Authorization": f"Bearer {t}"}

    # 1 超管令牌 ping：4 模块
    r = requests.get(f"{BASE}/api/mcp/ping", headers=H(tok_all), timeout=10).json()
    rec("S1 超管 ping 四模块", len(r.get("modules", [])) == 4, r.get("modules"))

    # 2 op1 令牌 ping：只有 articles
    r2 = requests.get(f"{BASE}/api/mcp/ping", headers=H(tok_op1), timeout=10)
    mods = (r2.json() or {}).get("modules", [])
    rec("S2 op1 令牌仅 articles 模块", r2.status_code == 200 and mods == ["articles"], mods)

    # 3 op1 越权读风格画像 → 403
    r3 = requests.get(f"{BASE}/api/mcp/style-profiles", params={"brand_id": BRAND}, headers=H(tok_op1), timeout=10)
    rec("S3 无权限模块返回 403", r3.status_code == 403, f"{r3.status_code} {r3.text[:60]}")

    # 4 op1 有权限的模块 → 200
    r4 = requests.get(f"{BASE}/api/mcp/articles", params={"brand_id": BRAND}, headers=H(tok_op1), timeout=10)
    rec("S4 有权限模块 200", r4.status_code == 200, r4.status_code)

    # 5 停用令牌 → 401
    r5 = requests.get(f"{BASE}/api/mcp/ping", headers=H(tok_expired), timeout=10)
    rec("S5 过期令牌 401", r5.status_code == 401, f"{r5.status_code} {r5.text[:60]}")

    # 6 无令牌 → 401
    r6 = requests.get(f"{BASE}/api/mcp/ping", timeout=10)
    rec("S6 无令牌 401", r6.status_code == 401, r6.status_code)

    # 7 管理台登录 + 日志分页
    login = requests.post(f"{BASE}/api/admin/auth/login", json={"username": "admin", "password": "admin"}, timeout=10)
    ok_login = login.status_code == 200
    rec("S7 管理台登录", ok_login, login.status_code)
    if ok_login:
        at = login.json()["token"]
        AH = {"Authorization": f"Bearer {at}"}

        lg = requests.get(f"{BASE}/api/admin/mcp/logs", params={"page": 1, "page_size": 5}, headers=AH, timeout=10)
        j = lg.json() if lg.status_code == 200 else {}
        rec("S8 日志分页 total/page_size/has_more",
            lg.status_code == 200 and "total" in j and j.get("page_size") == 5, 
            f"total={j.get('total')} has_more={j.get('has_more')}")

        lg2 = requests.get(f"{BASE}/api/admin/mcp/logs", params={"module": "articles", "page_size": 3}, headers=AH, timeout=10)
        j2 = lg2.json() if lg2.status_code == 200 else {}
        rec("S9 日志按模块过滤", lg2.status_code == 200 and all(x.get("module") == "articles" for x in j2.get("list", [])),
            f"n={len(j2.get('list', []))}")

        tk = requests.get(f"{BASE}/api/admin/mcp/tokens", headers=AH, timeout=10)
        j3 = tk.json() if tk.status_code == 200 else {}
        n_tokens = len(j3.get("list", []))
        rec("S10 超管能看全部令牌", tk.status_code == 200 and n_tokens >= 4, f"n={n_tokens}")

        # 登录 op1 看令牌范围
        lg_op = requests.post(f"{BASE}/api/admin/auth/login", json={"username": "op1", "password": "op1pass"}, timeout=10)
        if lg_op.status_code == 200:
            oph = {"Authorization": f"Bearer {lg_op.json()['token']}"}
            tk2 = requests.get(f"{BASE}/api/admin/mcp/tokens", headers=oph, timeout=10)
            j4 = tk2.json() if tk2.status_code == 200 else {}
            only_self = all(x.get("admin_id") == op1_id for x in j4.get("list", []))
            rec("S11 普通管理员只看自己的令牌", tk2.status_code == 200 and only_self and len(j4.get("list", [])) == 1,
                f"n={len(j4.get('list', []))} only_self={only_self}")

            # 生成令牌：普通管理员只能给自己
            nt = requests.post(f"{BASE}/api/admin/mcp/tokens",
                               json={"name": "op1-self", "days": 7, "admin_id": 1}, headers=oph, timeout=10)
            j5 = nt.json() if nt.status_code == 200 else {}
            rec("S12 普通管理员不能指定他人归属", nt.status_code == 200 and j5.get("admin_id") == op1_id,
                f"{nt.status_code} admin_id={j5.get('admin_id')}")
        else:
            rec("S11 普通管理员只看自己的令牌", False, lg_op.status_code)
            rec("S12 普通管理员不能指定他人归属", False, "op1 login failed")

        # 13 归属隔离：op1 无 knowledge 权限 → 403（先给权限再测归属）
        # 直接改 op1 perms 加 knowledge，然后尝试改 admin 名下的素材
        op1.perms = ["articles", "knowledge"]
        db.commit()
        mat = db.query(m.Material).filter(m.Material.brand_id == BRAND).first()
        r13 = requests.put(f"{BASE}/api/mcp/materials/{mat.id}", json={"title": "越权改名"},
                           headers=H(tok_op1), timeout=10)
        rec("S13 他人数据不可改（403）", r13.status_code == 403, f"{r13.status_code} {r13.text[:60]}")

        # 14 超管令牌可改
        r14 = requests.put(f"{BASE}/api/mcp/materials/{mat.id}", json={"title": "超管改名"},
                           headers=H(tok_all), timeout=10)
        rec("S14 超管可改他人数据", r14.status_code == 200, r14.status_code)

        # 15 令牌停用后立即 401
        tok = db.query(m.McpToken).filter(m.McpToken.name == "acc-op1").first()
        tok.enabled = False
        db.commit()
        r15 = requests.get(f"{BASE}/api/mcp/ping", headers=H(tok_op1), timeout=10)
        rec("S15 停用令牌立即 401", r15.status_code == 401, r15.status_code)

finally:
    db.close()

ok_n = sum(1 for _, ok in results if ok)
print(f"\nRESULT: {ok_n}/{len(results)} PASS")
print("SUPER_TOKEN=" + tok_all)
