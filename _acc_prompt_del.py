"""用户提问删除权限验收：普通管理员可增改，删除提问/分组 403；超管可删。

另核对前端：提问明细新增「复制标题」列、删除按钮受 ME.is_super 控制。
"""
import re
import sys
from pathlib import Path

import requests

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import SessionLocal  # noqa: E402
from app import models as m  # noqa: E402

BASE = "http://127.0.0.1:8099"
USER = "acc_prompt_del"
PASS = "acc_prompt_del_pw"
TAG = "acc_prompt_del_"
results = []


def rec(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + (f"   {detail}" if detail else ""))


def main():
    db = SessionLocal()
    brand = db.query(m.Brand).filter(m.Brand.deleted_at.is_(None)).first()
    bid = brand.id
    db.query(m.AdminUser).filter(m.AdminUser.username == USER).delete()
    db.query(m.PromptGroup).filter(m.PromptGroup.title_name.like(TAG + "%")).delete(synchronize_session=False)
    db.commit()
    db.close()

    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": "admin", "password": "admin"}, timeout=10)
    SH = {"Authorization": "Bearer " + r.json()["token"]}

    r = requests.post(f"{BASE}/api/admin/managers", headers=SH,
                      json={"username": USER, "password": PASS, "perms": ["prompts"], "enabled": True,
                            "remark": "acc prompt del"}, timeout=10)
    uid = r.json().get("id")
    rec("P0 建临时普通管理员（授权用户提问）", r.status_code == 200, str(r.status_code))

    r = requests.post(f"{BASE}/api/admin/auth/login", json={"username": USER, "password": PASS}, timeout=10)
    UH = {"Authorization": "Bearer " + r.json()["token"]}

    # 普通管理员：可建分组/提问、可改、不可删
    r = requests.post(f"{BASE}/api/admin/prompt-groups", headers=UH,
                      json={"brand_id": bid, "title_name": TAG + "group", "title_desc": "临时"}, timeout=10)
    gid = r.json().get("id") if r.status_code == 200 else None
    rec("P1 普通管理员可建分组", r.status_code == 200, str(r.status_code))

    r = requests.post(f"{BASE}/api/admin/prompts", headers=UH,
                      json={"brand_id": bid, "group_id": gid, "query_str": TAG + "question"}, timeout=10)
    pid = r.json().get("id") if r.status_code == 200 else None
    rec("P2 普通管理员可建提问", r.status_code == 200, str(r.status_code))

    r = requests.patch(f"{BASE}/api/admin/prompts/{pid}", headers=UH, json={"status": 2}, timeout=10)
    rec("P3 普通管理员可改提问（停用）", r.status_code == 200, str(r.status_code))

    r = requests.delete(f"{BASE}/api/admin/prompts/{pid}", headers=UH, timeout=10)
    rec("P4 普通管理员删提问 403", r.status_code == 403, f"{r.status_code} {r.text[:60]}")

    r = requests.delete(f"{BASE}/api/admin/prompt-groups/{gid}", headers=UH, timeout=10)
    rec("P5 普通管理员删分组 403", r.status_code == 403, f"{r.status_code} {r.text[:60]}")

    # 超管可删
    r = requests.delete(f"{BASE}/api/admin/prompts/{pid}", headers=SH, timeout=10)
    rec("P6 超管删提问 200", r.status_code == 200, str(r.status_code))
    r = requests.delete(f"{BASE}/api/admin/prompt-groups/{gid}", headers=SH, timeout=10)
    rec("P7 超管删分组 200", r.status_code == 200, str(r.status_code))

    # 未登录
    r = requests.delete(f"{BASE}/api/admin/prompts/{pid}", timeout=10)
    rec("P8 未登录删提问 401", r.status_code == 401, str(r.status_code))

    # 前端静态检查
    html = (ROOT / "admin" / "index.html").read_text(encoding="utf-8")
    has_col = '"勾选", "提问", "复制标题"' in html
    has_copy = "function copyPromptTitle" in html
    guard_prompt = re.search(r"\(ME\.is_super \? rowBtn\(\"删除\", `delPrompt", html) is not None
    guard_group = re.search(r"\(ME\.is_super \? rowBtn\(\"删除\", `delGroup", html) is not None
    rec("P9 明细表有「复制标题」列", has_col and has_copy, f"col={has_col} fn={has_copy}")
    rec("P10 提问/分组删除按钮仅超管渲染", guard_prompt and guard_group, f"prompt={guard_prompt} group={guard_group}")

    if uid:
        requests.delete(f"{BASE}/api/admin/managers/{uid}", headers=SH, timeout=10)
    db = SessionLocal()
    left = db.query(m.AdminUser).filter(m.AdminUser.username == USER).count()
    tmp = db.query(m.Prompt).filter(m.Prompt.query_str.like(TAG + "%")).count()
    tmpg = db.query(m.PromptGroup).filter(m.PromptGroup.title_name.like(TAG + "%")).count()
    db.query(m.AuditLog).filter(m.AuditLog.user_name == USER).delete()
    db.commit()
    db.close()
    rec("P11 测试数据已清理", left == 0 and tmp == 0 and tmpg == 0, f"管理员 {left} / 提问 {tmp} / 分组 {tmpg}")

    bad = [n for n, ok in results if not ok]
    print(f"\n==== {len(results) - len(bad)}/{len(results)} PASS ====")
    if bad:
        print("FAILED:", bad)


if __name__ == "__main__":
    main()
