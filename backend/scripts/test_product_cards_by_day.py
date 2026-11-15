"""回归：商品卡按采集日期归日（与回答记录同一套 start/end 口径）。

构造昨天/今天两天的回答和商品卡出现记录，验证：
- 单日只返回当天出现过的商品卡；
- 曝光次数按当天出现次数统计，不使用商品卡实体的累计值；
- 商品实体的首次/最近采集时间落在所选区间；
- 「不含商品卡」的回答口径也按区间统计。

运行：python backend/scripts/test_product_cards_by_day.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

_TMP = tempfile.mkdtemp(prefix="product_cards_day_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'day.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def main() -> None:
    from app.main import app

    today = now_cn().replace(hour=10, minute=0, second=0, microsecond=0)
    yesterday = today - timedelta(days=1)
    d1 = yesterday.strftime("%Y-%m-%d")
    d2 = today.strftime("%Y-%m-%d")

    with TestClient(app) as client:
        login = client.post("/api/admin/auth/login",
                            json={"username": "admin", "password": "admin"})
        assert login.status_code == 200, login.text
        headers = {"Authorization": f"Bearer {login.json()['token']}"}
        db = SessionLocal()
        brand = m.Brand(id="brand-day", brand_name="按天商品卡测试品牌")
        prompt = m.Prompt(id="p-day", brand_id=brand.id, query_str="测试提问",
                          platforms=["doubao"])
        a_y = m.AnswerRecord(id="ans-y", brand_id=brand.id,
                             prompt_id=prompt.id, platform_code="doubao",
                             query_str="测试提问", collected_at=yesterday)
        a_t = m.AnswerRecord(id="ans-t", brand_id=brand.id,
                             prompt_id=prompt.id, platform_code="doubao",
                             query_str="测试提问", collected_at=today)
        a_n = m.AnswerRecord(id="ans-n", brand_id=brand.id,
                             prompt_id=prompt.id, platform_code="doubao",
                             query_str="测试提问", collected_at=today)
        # 商品卡当前实体故意设成“今天最新”的字段（改名/换 pid/变竞品/无图/无促销），
        # 历史日期的列表和汇总都必须用当天快照，不能读这些最新字段。
        c_a = m.ProductCard(id="card-a", brand_id=brand.id,
                            platform_code="doubao", product_name="商品A新版",
                            brand_name="新品牌", pid="pid-a-new",
                            shop_name="今日A店", price=200,
                            card_type="competitor", image_url="",
                            promo_tags="", coupon_text="",
                            exposure_count=2, first_seen_at=yesterday,
                            last_seen_at=today)
        c_b = m.ProductCard(id="card-b", brand_id=brand.id,
                            platform_code="doubao", product_name="商品B",
                            pid="pid-b", shop_name="B店", price=50,
                            card_type="competitor",
                            image_url="https://img/current-b.png",
                            promo_tags="", coupon_text="",
                            exposure_count=1, first_seen_at=yesterday,
                            last_seen_at=yesterday)
        c_c = m.ProductCard(id="card-c", brand_id=brand.id,
                            platform_code="doubao", product_name="商品C",
                            pid="pid-c", shop_name="C店", price=80,
                            card_type="own",
                            image_url="https://img/current-c.png",
                            promo_tags="", coupon_text="",
                            exposure_count=1, first_seen_at=today,
                            last_seen_at=today)
        db.add_all([brand, prompt, a_y, a_t, a_n, c_a, c_b, c_c])
        db.flush()
        def snap(name, pid, price, image, promo):
            return {
                "product_name": name, "pid": pid, "price": price,
                "image_url": image, "promo_tags": promo,
                "shop_name": name + "店", "card_type": "own",
                "brand_name": "旧品牌", "platform": "doubao",
                "price_label": "券后价",
                "sales_text": "已售1万+", "product_url": "https://p/" + pid,
                "shop_label": "", "sku_detail": "", "sku_id": "",
                "shop_id": "", "widget": "", "raw": {},
            }

        db.add_all([
            m.ProductCardAnswer(id="pca1", card_id=c_a.id, answer_id=a_y.id,
                                prompt_id=prompt.id, platform_code="doubao",
                                position=1, created_at=yesterday,
                                snapshot=snap("商品A", "pid-a", 100,
                                              "https://img/y-a.png", "昨日促销")),
            m.ProductCardAnswer(id="pca2", card_id=c_b.id, answer_id=a_y.id,
                                prompt_id=prompt.id, platform_code="doubao",
                                position=2, created_at=yesterday,
                                snapshot=snap("商品B", "pid-b", 50,
                                              "https://img/y-b.png", "昨日促销")),
            m.ProductCardAnswer(id="pca3", card_id=c_a.id, answer_id=a_t.id,
                                prompt_id=prompt.id, platform_code="doubao",
                                position=1, created_at=today,
                                snapshot=snap("商品A", "pid-a", 120,
                                              "https://img/t-a.png", "今日促销")),
            m.ProductCardAnswer(id="pca4", card_id=c_c.id, answer_id=a_t.id,
                                prompt_id=prompt.id, platform_code="doubao",
                                position=2, created_at=today,
                                snapshot=snap("商品C", "pid-c", 80,
                                              "https://img/t-c.png", "今日促销")),
        ])
        db.commit()
        db.close()

        base = "/api/product-cards?brand_id=brand-day"
        y = client.get(f"{base}&start={d1}&end={d1}", headers=headers)
        assert y.status_code == 200, y.text
        yj = y.json()
        assert {x["id"] for x in yj["list"]} == {"card-a", "card-b"}, yj["list"]
        by_id = {x["id"]: x for x in yj["list"]}
        assert by_id["card-a"]["exposure_count"] == 1, by_id["card-a"]
        assert by_id["card-b"]["exposure_count"] == 1, by_id["card-b"]
        assert str(by_id["card-a"]["last_seen_at"]).startswith(d1), by_id["card-a"]
        # 昨天的视图必须用昨天的快照，不能出现今天更新后的价格/图片/促销。
        assert by_id["card-a"]["price"] == 100, by_id["card-a"]
        assert by_id["card-a"]["image_url"] == "https://img/y-a.png", by_id["card-a"]
        assert by_id["card-a"]["promo_tags"] == "昨日促销", by_id["card-a"]
        assert yj["summary"]["runs_total"] == 1, yj["summary"]
        assert yj["summary"]["runs_with_card"] == 1, yj["summary"]
        prod_a = next(p for p in yj["products"] if p["pid"] == "pid-a")
        assert str(prod_a["last_seen_at"]).startswith(d1), prod_a
        assert prod_a["price"] == 100, prod_a
        assert prod_a["image_url"] == "https://img/y-a.png", prod_a
        # 汇总也必须用当天快照：own/竞品、均价、券、图、店铺都不能读最新实体。
        ys = yj["summary"]
        assert ys["own_exposure"] == 2 and ys["competitor_exposure"] == 0, ys
        assert ys["avg_price"] == 75, ys
        assert ys["coupon_count"] == 2, ys
        assert ys["image_count"] == 2, ys
        assert ys["stores_count"] == 2, ys
        # 商品实体 key 用当天快照的 pid/名称/品牌，不能出现今天的 pid-a-new。
        assert prod_a["name"] == "商品A", prod_a
        assert prod_a["brand_name"] == "旧品牌", prod_a
        assert not any(p["pid"] == "pid-a-new" for p in yj["products"]), yj["products"]

        t = client.get(f"{base}&start={d2}&end={d2}", headers=headers)
        assert t.status_code == 200, t.text
        tj = t.json()
        assert {x["id"] for x in tj["list"]} == {"card-a", "card-c"}, tj["list"]
        by_id = {x["id"]: x for x in tj["list"]}
        assert by_id["card-a"]["exposure_count"] == 1, by_id["card-a"]
        assert by_id["card-a"]["price"] == 120, by_id["card-a"]
        assert by_id["card-a"]["image_url"] == "https://img/t-a.png", by_id["card-a"]
        assert by_id["card-a"]["promo_tags"] == "今日促销", by_id["card-a"]
        assert by_id["card-c"]["exposure_count"] == 1, by_id["card-c"]
        assert tj["summary"]["runs_total"] == 2, tj["summary"]
        assert tj["summary"]["runs_with_card"] == 1, tj["summary"]
        assert tj["summary"]["runs_without_card"] == 1, tj["summary"]
        ts = tj["summary"]
        assert ts["own_exposure"] == 2 and ts["competitor_exposure"] == 0, ts
        assert ts["avg_price"] == 100, ts
        assert ts["coupon_count"] == 2 and ts["image_count"] == 2, ts
        assert ts["stores_count"] == 2, ts
        prod_a_t = next(p for p in tj["products"] if p["pid"] == "pid-a")
        assert prod_a_t["price"] == 120, prod_a_t

        allj = client.get(base, headers=headers).json()
        assert {x["id"] for x in allj["list"]} == {"card-a", "card-b", "card-c"}
        all_by_id = {x["id"]: x for x in allj["list"]}
        assert all_by_id["card-a"]["exposure_count"] == 2, all_by_id["card-a"]
        assert allj["summary"]["runs_total"] == 3, allj["summary"]
        assert allj["summary"]["runs_with_card"] == 2, allj["summary"]
        # 全部时间没有快照覆盖，回退商品卡当前实体。
        als = allj["summary"]
        assert als["own_exposure"] == 1 and als["competitor_exposure"] == 3, als
        assert als["avg_price"] == 110, als
        assert als["coupon_count"] == 0 and als["image_count"] == 2, als
        assert als["stores_count"] == 3, als
        all_prod_a = next(p for p in allj["products"] if p["pid"] == "pid-a-new")
        assert all_prod_a["name"] == "商品A新版", all_prod_a
        assert all_prod_a["price"] == 200, all_prod_a

    print("product cards by day: OK")


if __name__ == "__main__":
    main()
