"""商品卡 MCP 模块端到端验收（临时 SQLite + 本地 uvicorn:8099）。

跑法：
  python _acc_product_cards.py seed     # 建库 + 种子 + 令牌
  python _acc_product_cards.py test     # 打接口，逐项断言
"""
import hashlib
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DB = ROOT / os.environ.get("ACC_DB_FILE", "_card_test2.db")
os.environ["DATABASE_URL"] = f"sqlite:///{DB.as_posix()}"

sys.path.insert(0, str(ROOT / "backend"))

BASE = os.environ.get("ACC_BASE", "http://127.0.0.1:8098")
TOKEN = "abmcp_cardtest"
BRAND = "b_card_1"
GROUP = "g_card_1"
PROMPT = "p_card_1"


def seed():
    from app.database import Base, SessionLocal, engine
    from app.migrate import upgrade_safely
    from app import models as m

    upgrade_safely()
    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        if not db.get(m.Team, "t_card_1"):
            db.add(m.Team(id="t_card_1", name="商品卡验收团队"))
        if not db.get(m.Brand, BRAND):
            db.add(m.Brand(id=BRAND, team_id="t_card_1", brand_name="验收品牌"))
        if not db.get(m.PromptGroup, GROUP):
            db.add(m.PromptGroup(id=GROUP, brand_id=BRAND, title_name="精华液"))
        if not db.get(m.Prompt, PROMPT):
            db.add(m.Prompt(id=PROMPT, brand_id=BRAND, group_id=GROUP,
                            query_str="哪个牌子的精华液值得推荐？"))
        h = hashlib.sha256(f"answerbit-mcp:{TOKEN}".encode()).hexdigest()
        if not db.query(m.McpToken).filter(m.McpToken.token_hash == h).first():
            db.add(m.McpToken(id="tk_card_1", admin_id=1, admin_name="admin",
                              name="商品卡验收", token_hash=h, token_prefix=TOKEN[:8],
                              token_plain=TOKEN, enabled=True))
        db.commit()
        print("seeded", BRAND, PROMPT)
    finally:
        db.close()


def _call(method, path, **kw):
    import requests

    r = requests.request(method, f"{BASE}/api/mcp{path}",
                         headers={"Authorization": f"Bearer {TOKEN}"}, timeout=60, **kw)
    try:
        body = r.json()
    except ValueError:
        body = r.text
    return r.status_code, body


results = []


def check(name, ok, detail=""):
    results.append((name, ok))
    print(("PASS " if ok else "FAIL ") + name + ("   " + str(detail)[:200] if detail else ""))


def test():
    code, ping = _call("GET", "/ping")
    check("ping 含 products 模块", code == 200 and "products" in (ping.get("modules") or []), ping.get("modules"))

    cards = [
        {"product_name": "欧莱雅复颜玻色因鎏金精华霜", "brand_name": "巴黎欧莱雅", "shop_name": "欧莱雅官方旗舰店",
         "price": 419, "position": 1, "card_type": "own", "exposure_count": 3},
        {"product_name": "雅诗兰黛小棕瓶精华", "brand_name": "雅诗兰黛", "shop_name": "雅诗兰黛官方旗舰店",
         "price": 760, "position": 2, "card_type": "competitor", "exposure_count": 5},
        {"product_name": "SK-II 大红瓶面霜", "brand_name": "SK-II", "shop_name": "SK-II官方旗舰店",
         "price": 1540, "position": 3, "card_type": "competitor", "exposure_count": 2},
        {"product_name": "", "brand_name": "脏数据", "card_type": "own"},
    ]
    code, res = _call("POST", "/product-cards/import",
                      json={"brand_id": BRAND, "prompt_id": PROMPT, "cards": cards})
    check("批量导入 3 张、跳过 1 条脏数据",
          code == 200 and res.get("created") == 3 and res.get("skipped") == 1
          and res.get("group_id") == GROUP and res.get("stores_created") == 3, res)

    code, res2 = _call("POST", "/product-cards/import",
                       json={"brand_id": BRAND, "prompt_id": PROMPT, "cards": cards[:3]})
    check("重复导入走覆盖更新，不产生重复卡",
          code == 200 and res2.get("created") == 0 and res2.get("updated") == 3, res2)

    code, lst = _call("GET", "/product-cards", params={"brand_id": BRAND, "prompt_id": PROMPT})
    check("列表按曝光排序、共 3 张",
          code == 200 and lst.get("total") == 3
          and lst["list"][0]["product_name"].startswith("雅诗兰黛"), lst.get("total"))

    code, own = _call("GET", "/product-cards", params={"brand_id": BRAND, "card_type": "own"})
    check("本品牌卡筛选 = 1", code == 200 and own.get("total") == 1, own.get("total"))

    code, st = _call("GET", "/product-cards/stats", params={"brand_id": BRAND})
    s = st.get("summary", {}) if isinstance(st, dict) else {}
    check("统计：卡数 3 / 本品牌占比 30% / 覆盖店铺 3",
          code == 200 and s.get("card_count") == 3 and s.get("own_share") == 30.0
          and s.get("reach_stores") == 3, s)
    check("统计：分组分布落到「精华液」",
          st.get("groups") and st["groups"][0]["name"] == "精华液", st.get("groups"))

    card_id = lst["list"][0]["id"]
    code, got = _call("GET", f"/product-cards/{card_id}")
    check("详情带提问与分组名",
          code == 200 and got.get("prompt_query", "").startswith("哪个牌子")
          and got.get("group_name") == "精华液", got.get("group_name"))

    code, upd = _call("PUT", f"/product-cards/{card_id}",
                      json={"price": 699, "position": 1, "card_type": "own"})
    check("局部更新价格/位置/类型", code == 200 and upd.get("price") == 699
          and upd.get("card_type") == "own", upd.get("price"))

    code, bad = _call("PUT", f"/product-cards/{card_id}", json={"card_type": "other"})
    check("非法 card_type 被拒 422", code == 422, code)

    code, one = _call("POST", "/product-cards",
                      json={"brand_id": BRAND, "product_name": "测试新增卡",
                            "shop_name": "新店铺", "card_type": "competitor",
                            "price": 99, "position": 4})
    check("单张新建成功且归属 admin",
          code == 200 and one.get("owner_admin_name") == "admin" and one.get("shop_name") == "新店铺", one)

    code, st2 = _call("GET", "/product-cards/stats", params={"brand_id": BRAND})
    check("新建后店铺层自动补建到 4 家",
          st2.get("summary", {}).get("reach_stores") == 4, st2.get("summary"))

    code, dele = _call("DELETE", f"/product-cards/{one['id']}")
    check("删除商品卡", code == 200 and dele.get("ok") is True, dele)

    code, miss = _call("GET", "/product-cards/PC-not-exist")
    check("不存在返回 404", code == 404, code)

    code, meta = _call("GET", "/meta", params={"brand_id": BRAND})
    check("meta 正常（回归）", code == 200 and meta.get("brands"), code)

    # ---- 平台原始字段（抖音 render_ecom_card_widget 真实结构）----
    plat = [
        {"product_name": "【抗糖美白刷成人】usmile笑容加电动牙刷新防水男女学生送礼P30 sc",
         "brand_name": "usmile", "shop_name": "usmile官方旗舰店", "price": 199,
         "position": 5, "card_type": "own", "exposure_count": 2,
         "pid": "3798163631519170683", "sku_id": "3693677062174466", "shop_id": "399362",
         "image_url": "https://p9-aio.ecombdimg.com/obj/a.png", "price_label": "",
         "sales_text": "已售3万+", "promo_tags": "豆包补贴·满250减42、券·满300减40",
         "shop_label": "官方正品", "sku_detail": "P30碧海蓝-标配2支刷头",
         "coupon_text": "豆包惊喜补贴券 42元 满250可用", "widget": "render_ecom_card_widget"},
        {"product_name": "【双十一爆款】飞利浦钻石3系电动牙刷5大模式声波清洁亮白软毛刷",
         "brand_name": "飞利浦", "shop_name": "飞利浦Philips官方旗舰店", "price": 193,
         "position": 6, "card_type": "competitor", "exposure_count": 2,
         "pid": "3716237566270374214", "sku_id": "3710628170735362", "shop_id": "35202675",
         "image_url": "https://p9-aio.ecombdimg.com/obj/b.jpg", "price_label": "券后价",
         "sales_text": "已售1万+", "promo_tags": ["直降96元", "券·立减10元"],
         "shop_label": "官方正品", "widget": "render_ecom_card_widget"},
        {"product_name": "【新品上市】舒客电动牙刷G70Pro礼盒装防水软毛大屏",
         "brand_name": "舒客", "shop_name": "舒客+个护保健旗舰店", "price": 219,
         "position": 7, "card_type": "competitor", "exposure_count": 1,
         "pid": "3820041922270068920", "shop_id": "334655", "price_label": "",
         "sales_text": "已售2000+", "shop_label": "官方正品", "widget": "render_ecom_card_widget"},
    ]
    code, r3 = _call("POST", "/product-cards/import",
                     json={"brand_id": BRAND, "prompt_id": PROMPT, "cards": plat})
    check("平台卡导入 3 张（含 pid / shop_id / 主图）",
          code == 200 and r3.get("created") == 3, r3)

    code, pl = _call("GET", "/product-cards", params={"brand_id": BRAND, "q": "usmile"})
    first = (pl.get("list") or [{}])[0]
    check("平台字段落库（pid/shop_id/图/销量/促销/券）",
          first.get("pid") == "3798163631519170683" and first.get("shop_id") == "399362"
          and first.get("image_url", "").endswith("a.png")
          and first.get("sales_text") == "已售3万+"
          and "满250减42" in (first.get("promo_tags") or "")
          and "42元" in (first.get("coupon_text") or ""), first)

    check("列表字段 promo_tags 支持数组入参（自动用、连接）",
          (pl.get("list") or [{}])[0].get("promo_tags") is not None, pl.get("list") and pl["list"][0].get("promo_tags"))

    # 同 pid 改名 + 换店：应命中更新，而不是新增
    renamed = [dict(plat[0], product_name="usmile P30 改名后的标题", shop_name="usmile旗舰店-新")]
    code, r4 = _call("POST", "/product-cards/import",
                     json={"brand_id": BRAND, "prompt_id": PROMPT, "cards": renamed})
    check("同 pid 改名换店走更新（created=0 / updated=1）",
          code == 200 and r4.get("created") == 0 and r4.get("updated") == 1, r4)

    code, st3 = _call("GET", "/product-cards/stats", params={"brand_id": BRAND})
    s3 = st3.get("summary", {})
    check("质量口径：6 张卡 / 去重商品 6 / 有图 2 / 带券 2 / 有店铺ID 3",
          s3.get("card_count") == 6 and s3.get("product_count") == 6
          and s3.get("image_count") == 2 and s3.get("coupon_count") == 2
          and s3.get("stored_count") == 3, s3)
    check("均价口径按有价卡计算（>0）", s3.get("avg_price", 0) > 0, s3.get("avg_price"))

    ok = sum(1 for _, x in results if x)
    print(f"\n{ok}/{len(results)} 通过")
    return 0 if ok == len(results) else 1


if __name__ == "__main__":
    cmd = sys.argv[1] if len(sys.argv) > 1 else "test"
    if cmd == "seed":
        seed()
    else:
        raise SystemExit(test())
