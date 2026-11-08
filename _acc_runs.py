"""「不含商品卡」回答运行层口径验收：在 _acc_product_cards 种子上补回答记录。"""
import os
import sys
from datetime import datetime

ROOT = os.path.dirname(os.path.abspath(__file__))
os.environ.setdefault("ACC_DB_FILE", "_card_runs.db")
DB = os.path.join(ROOT, os.environ["ACC_DB_FILE"])
os.environ["DATABASE_URL"] = f"sqlite:///{DB}"

sys.path.insert(0, os.path.join(ROOT, "backend"))

BASE = os.environ.get("ACC_BASE", "http://127.0.0.1:8094")
TOKEN = "abmcp_cardtest"
BRAND = "b_card_1"
GROUP = "g_card_1"
PROMPT = "p_card_1"


def seed_answers():
    from app.database import SessionLocal
    from app import models as m
    from app.routers.auth_admin import hash_password
    db = SessionLocal()
    try:
        if not db.query(m.PortalUser).filter(m.PortalUser.username == "acc").first() and hasattr(m, "PortalUser"):
            db.add(m.PortalUser(username="acc", password_hash=hash_password("acc123"),
                                display_name="验收", brand_ids=[BRAND], enabled=True))
        # 6 次回答运行：3 次挂卡（2 本品牌 + 1 竞品）、2 次不挂卡、1 次无提问归属
        rows = [
            ("ar_own_1", PROMPT), ("ar_own_2", PROMPT),
            ("ar_comp_1", PROMPT),
            ("ar_none_1", PROMPT), ("ar_none_2", PROMPT),
            ("ar_orphan", None),
        ]
        for rid, pid in rows:
            if not db.get(m.AnswerRecord, rid):
                db.add(m.AnswerRecord(id=rid, brand_id=BRAND, prompt_id=pid,
                                      platform_code="doubao", query_str="测试",
                                      collected_at=datetime(2026, 11, 3, 10, 0, 0)))
        db.commit()
        print("answers seeded")
    finally:
        db.close()


def main():
    import requests
    H = {"Authorization": f"Bearer {TOKEN}"}

    # 导入商品卡并挂到回答上（answer_id / prompt_id 是调用级参数：一次导入 = 一条回答的卡）
    def _imp(answer_id, cards):
        r = requests.post(f"{BASE}/api/mcp/product-cards/import", headers=H, json={
            "brand_id": BRAND, "platform_code": "doubao",
            "answer_id": answer_id, "prompt_id": PROMPT, "cards": cards})
        assert r.status_code == 200, r.text
        return r.json()

    _imp("ar_own_1", [{"product_name": "自有精华液A", "brand_name": "验收品牌", "shop_name": "自营店",
                       "price": 199, "position": 1, "card_type": "own", "exposure_count": 1}])
    _imp("ar_own_2", [{"product_name": "自有精华液B", "brand_name": "验收品牌", "shop_name": "自营店",
                       "price": 249, "position": 1, "card_type": "own", "exposure_count": 1}])
    _imp("ar_comp_1", [{"product_name": "竞品精华液C", "brand_name": "友商", "shop_name": "友商店",
                        "price": 299, "position": 2, "card_type": "competitor", "exposure_count": 1}])

    s = requests.get(f"{BASE}/api/mcp/product-cards/stats",
                     params={"brand_id": BRAND}, headers=H).json()
    runs = s["answer_runs"]
    checks = [
        ("runs_total = 6", runs["total"] == 6, runs),
        ("runs_with_card = 3", runs["with_card"] == 3, runs),
        ("runs_own_card = 2", runs["own_card"] == 2, runs),
        ("runs_competitor_only = 1", runs["competitor_only"] == 1, runs),
        ("runs_without_card = 3", runs["without_card"] == 3, runs),
        ("no_card_rate = 50.0", runs["no_card_rate"] == 50.0, runs),
    ]
    g = [x for x in s["groups"] if x["id"] == GROUP][0]
    checks += [
        ("group runs_total = 5", g["runs_total"] == 5, g),
        ("group runs_with_card = 3", g["runs_with_card"] == 3, g),
        ("group runs_without_card = 2", g["runs_without_card"] == 2, g),
    ]
    # 时间窗过滤：只取 11-03 当天 → 全部命中；窗口外 → 0
    s2 = requests.get(f"{BASE}/api/mcp/product-cards/stats",
                      params={"brand_id": BRAND, "start": "2026-11-03", "end": "2026-11-03"},
                      headers=H).json()
    checks.append(("窗口内 runs_total = 6", s2["answer_runs"]["total"] == 6, s2["answer_runs"]))
    s3 = requests.get(f"{BASE}/api/mcp/product-cards/stats",
                      params={"brand_id": BRAND, "start": "2026-01-01", "end": "2026-01-31"},
                      headers=H).json()
    checks.append(("窗口外 runs_total = 0", s3["answer_runs"]["total"] == 0, s3["answer_runs"]))
    checks.append(("窗口外 runs_without_card = 0",
                   s3["answer_runs"]["without_card"] == 0, s3["answer_runs"]))

    ok = True
    for name, passed, detail in checks:
        print(("PASS " if passed else "FAIL "), name, "" if passed else detail)
        ok = ok and passed
    print("RESULT:", "ALL PASS" if ok else "FAILED")
    sys.exit(0 if ok else 1)


if __name__ == "__main__":
    seed_answers()
    main()
