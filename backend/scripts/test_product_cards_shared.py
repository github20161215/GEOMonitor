"""商品卡共享落库服务回归测试（MCP 分享链接采集 + 合并语义 + 原子性）。

覆盖验收返工项：
- P0-1：MCP `records/share-collect` 在回答创建/复用后写入商品卡与出现记录；
  返回值带 product_card_count / created / updated / linked；
  卡片失败不影响正文入库，且不留半批数据；
  records 权限令牌可间接写商品卡（边界由本测试固定）。
- P0-2：重复出现只补充字段，不用空值覆盖已有品牌/店铺/SKU/图片/商品链接/raw，
  价格 0 不覆盖已有正价。
- P0-3：写库前完整校验；写库中途失败时 SAVEPOINT 整批回滚。
- 同一批里重复 pid 只保留一张卡，出现记录位置取首次出现。

运行：python backend/scripts/test_product_cards_shared.py
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

_TMP = tempfile.mkdtemp(prefix="product_cards_shared_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'shared.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

SUPER_TOKEN = "abmcp_shared_super_token"
RECORDS_TOKEN = "abmcp_shared_records_token"


def _hash(raw: str) -> str:
    return hashlib.sha256(f"answerbit-mcp:{raw}".encode("utf-8")).hexdigest()


def _mcp(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _seed(db) -> dict:
    brand = m.Brand(id="brand-shared", brand_name="共享商品卡测试品牌",
                    collect_platforms=["doubao"])
    platform = m.Platform(code="doubao", name="豆包", enabled=True)
    group = m.PromptGroup(id="group-shared", brand_id=brand.id, title_name="轮滑鞋")
    prompt = m.Prompt(id="prompt-shared", brand_id=brand.id, group_id=group.id,
                      query_str="在抖音推荐直接可以下单的轮滑鞋",
                      platforms=["doubao"])
    super_admin = m.AdminUser(id=9101, username="mcp-super", password_hash="x",
                              is_super=True, enabled=True)
    records_admin = m.AdminUser(id=9102, username="mcp-records", password_hash="x",
                                is_super=False, perms=["records"], enabled=True)
    db.add_all([
        brand, platform, group, prompt, super_admin, records_admin,
        m.McpToken(id="tok-shared-super", admin_id=9101, token_hash=_hash(SUPER_TOKEN),
                   enabled=True),
        m.McpToken(id="tok-shared-records", admin_id=9102,
                   token_hash=_hash(RECORDS_TOKEN), enabled=True),
    ])
    db.commit()
    return {"brand": brand, "prompt": prompt}


def _card(pid: str, name: str, *, position: int = 1, price: float = 100.0,
          shop: str = "测试旗舰店", full: bool = True) -> dict:
    card = {
        "product_name": name,
        "pid": pid,
        "price": price,
        "position": position,
        "card_type": "own",
        "shop_name": shop,
    }
    if full:
        card.update({
            "brand_name": "测试品牌",
            "sku_id": "SKU-" + pid[-4:],
            "shop_id": "SHOP-1",
            "image_url": f"https://img.example.com/{pid}.png",
            "product_url": f"sslocal://ec_goods_pdp?pid={pid}",
            "price_label": "券后价",
            "sales_text": "已售1万+",
            "promo_tags": "满减、运费险",
            "sku_detail": "颜色:黑色",
            "raw": {"pid": pid, "widget": "render_ecom_card_widget"},
        })
    return card


def _collect(client, token: str, *, prompt_id: str, url: str) -> dict:
    r = client.post("/api/mcp/records/share-collect", json={
        "prompt_id": prompt_id, "share_url": url,
    }, headers=_mcp(token))
    assert r.status_code == 200, r.text
    return r.json()


def main() -> None:
    from app.main import app
    from app.routers import mcp_api
    import app.product_card_service as pcs

    mcp_api.SHOT_DIR = Path(_TMP) / "shots"
    mcp_api.SHOT_DIR.mkdir(parents=True, exist_ok=True)
    state = {"cards": [], "text": "这是分享页解析出的回答正文，用于商品卡回归测试。" * 3}

    def fake_capture(url, out_path, **kwargs):
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nmock")
        cards = [dict(c) if isinstance(c, dict) else c for c in state["cards"]]
        return {
            "ok": True, "bytes": 12, "text_len": len(state["text"]),
            "text": state["text"], "links": [],
            "citations": [],
            "citation_status": "empty",
            "citation_expected_count": 0,
            "citation_extracted_count": 0,
            "product_cards": cards,
        }

    mcp_api.share_shot_capture = fake_capture

    with TestClient(app) as client:
        with SessionLocal() as db:
            seed = _seed(db)
            brand_id = seed["brand"].id
            prompt_id = seed["prompt"].id

        # ---------------------------------------------------------------
        # 1) 新分享链接：创建回答 + 卡片 + 出现记录
        # ---------------------------------------------------------------
        pid_a, pid_b = "pid-shared-A", "pid-shared-B"
        state["cards"] = [
            _card(pid_a, "飞鹰FBS成人轮滑鞋", position=1, price=363.8),
            _card(pid_b, "Cannup儿童轮滑鞋", position=2, price=73.0),
        ]
        url1 = "https://www.doubao.com/thread/shared-case-1"
        data = _collect(client, SUPER_TOKEN, prompt_id=prompt_id, url=url1)
        answer1 = data["record"]["id"]
        assert data["mode"] == "new_record", data
        assert data["product_card_count"] == 2, data
        assert data["product_card_created"] == 2, data
        assert data["product_card_updated"] == 0, data
        assert data["product_card_linked"] == 2, data
        assert data["product_card_error"] == "", data

        with SessionLocal() as db:
            cards = db.query(m.ProductCard).filter_by(answer_id=answer1).all()
            assert len(cards) == 2
            row_a = db.query(m.ProductCard).filter_by(pid=pid_a).one()
            assert row_a.brand_name == "测试品牌"
            assert row_a.shop_name == "测试旗舰店"
            assert row_a.product_url.startswith("sslocal://")
            assert isinstance(row_a.raw, dict) and row_a.raw["pid"] == pid_a
            assert row_a.prompt_id == prompt_id
            assert row_a.group_id == "group-shared"
            links = db.query(m.ProductCardAnswer).filter_by(answer_id=answer1).all()
            assert len(links) == 2
            assert {x.position for x in links} == {1, 2}
            snap_a = next(x.snapshot for x in links if x.card_id == row_a.id)
            assert isinstance(snap_a, dict), snap_a
            assert abs(snap_a["price"] - 363.8) < 1e-6, snap_a
            assert snap_a["product_name"] == "飞鹰FBS成人轮滑鞋", snap_a
            assert snap_a["image_url"].endswith(f"{pid_a}.png"), snap_a

        # ---------------------------------------------------------------
        # 2) 复用同一分享链接：不重复建卡；只补字段，不清空既有非空字段
        # ---------------------------------------------------------------
        state["cards"] = [
            # 同 pid 只给标题 + 价格 0：品牌/店铺/SKU/图片/链接/raw 必须保留，价格不被 0 覆盖
            {"product_name": "飞鹰FBS成人轮滑鞋（改名）", "pid": pid_a,
             "position": 1, "price": 0},
            # 同 pid 给新价格：价格正常更新
            {"product_name": "Cannup儿童轮滑鞋", "pid": pid_b,
             "position": 2, "price": 999.0},
        ]
        data = _collect(client, SUPER_TOKEN, prompt_id=prompt_id, url=url1)
        assert data["mode"] == "existing_share_url", data
        assert data["record"]["id"] == answer1, data
        assert data["product_card_count"] == 2, data
        assert data["product_card_created"] == 0, data
        assert data["product_card_updated"] == 2, data
        assert data["product_card_linked"] == 0, data

        with SessionLocal() as db:
            assert db.query(m.ProductCard).filter_by(brand_id=brand_id).count() == 2
            assert db.query(m.ProductCardAnswer).filter_by(answer_id=answer1).count() == 2
            row_a = db.query(m.ProductCard).filter_by(pid=pid_a).one()
            assert row_a.product_name == "飞鹰FBS成人轮滑鞋（改名）"
            assert row_a.brand_name == "测试品牌"
            assert row_a.shop_name == "测试旗舰店"
            assert row_a.sku_id == "SKU-" + pid_a[-4:], row_a.sku_id
            assert row_a.image_url.endswith(f"{pid_a}.png")
            assert row_a.product_url.startswith("sslocal://")
            assert row_a.price_label == "券后价", row_a.price_label
            assert row_a.promo_tags == "满减、运费险", row_a.promo_tags
            assert row_a.sales_text == "已售1万+", row_a.sales_text
            assert isinstance(row_a.raw, dict) and row_a.raw
            assert abs((row_a.price or 0) - 363.8) < 1e-6, row_a.price
            row_b = db.query(m.ProductCard).filter_by(pid=pid_b).one()
            assert abs((row_b.price or 0) - 999.0) < 1e-6, row_b.price
            # 同一回答重复回传：商品实体更新了价格，但该次出现的快照保留首次采集值。
            links2 = db.query(m.ProductCardAnswer).filter_by(answer_id=answer1).all()
            snap_a2 = next(x.snapshot for x in links2 if x.card_id == row_a.id)
            assert abs(snap_a2["price"] - 363.8) < 1e-6, snap_a2

        # ---------------------------------------------------------------
        # 3) 格式异常（第 2 张不是对象）：回答正文照常入库，整批不写卡
        # ---------------------------------------------------------------
        pid_c = "pid-shared-C"
        state["cards"] = [_card(pid_c, "格式测试卡", position=1), "not-a-card"]
        url3 = "https://www.doubao.com/thread/shared-case-3"
        before = None
        with SessionLocal() as db:
            before = db.query(m.ProductCard).filter_by(brand_id=brand_id).count()
        data = _collect(client, SUPER_TOKEN, prompt_id=prompt_id, url=url3)
        answer3 = data["record"]["id"]
        assert data["product_card_count"] == 0, data
        assert data["product_card_error"], data
        with SessionLocal() as db:
            assert db.get(m.AnswerRecord, answer3) is not None
            assert db.query(m.ProductCard).filter_by(brand_id=brand_id).count() == before
            assert db.query(m.ProductCard).filter_by(pid=pid_c).count() == 0

        # ---------------------------------------------------------------
        # 4) 写库中途失败（第 1 张已加入 Session、第 2 张抛异常）：SAVEPOINT 整批回滚
        # ---------------------------------------------------------------
        pid_d, pid_e = "pid-shared-D", "pid-shared-E"
        state["cards"] = [_card(pid_d, "好卡", position=1),
                          _card(pid_e, "坏卡", position=2)]
        orig_apply = pcs._apply_snapshot

        def broken_apply(row, card, **kwargs):
            if card.get("product_name") == "坏卡":
                raise RuntimeError("mock failure on second card")
            return orig_apply(row, card, **kwargs)

        pcs._apply_snapshot = broken_apply
        try:
            url4 = "https://www.doubao.com/thread/shared-case-4"
            data = _collect(client, SUPER_TOKEN, prompt_id=prompt_id, url=url4)
        finally:
            pcs._apply_snapshot = orig_apply
        answer4 = data["record"]["id"]
        assert data["product_card_count"] == 0, data
        assert "rolled back" in (data["product_card_error"] or ""), data
        with SessionLocal() as db:
            assert db.get(m.AnswerRecord, answer4) is not None
            assert db.query(m.ProductCard).filter_by(pid=pid_d).count() == 0
            assert db.query(m.ProductCard).filter_by(pid=pid_e).count() == 0

        # ---------------------------------------------------------------
        # 5) 同一批重复 pid：只保留一张卡，出现记录位置取首次出现
        # ---------------------------------------------------------------
        pid_f, pid_g = "pid-shared-F", "pid-shared-G"
        state["cards"] = [
            _card(pid_f, "重复卡", position=1),
            _card(pid_g, "普通卡", position=2),
            _card(pid_f, "重复卡", position=3),
        ]
        url5 = "https://www.doubao.com/thread/shared-case-5"
        data = _collect(client, SUPER_TOKEN, prompt_id=prompt_id, url=url5)
        answer5 = data["record"]["id"]
        assert data["product_card_count"] == 2, data
        assert data["product_card_created"] == 2, data
        assert data["product_card_linked"] == 2, data
        with SessionLocal() as db:
            assert db.query(m.ProductCard).filter_by(pid=pid_f).count() == 1
            row_f = db.query(m.ProductCard).filter_by(pid=pid_f).one()
            assert row_f.position == 1, row_f.position
            links = db.query(m.ProductCardAnswer).filter_by(answer_id=answer5).all()
            assert len(links) == 2
            pos = {row_f.id: None}
            for link in links:
                pos[link.card_id] = link.position
            assert pos[row_f.id] == 1, pos

        # ---------------------------------------------------------------
        # 6) records 权限令牌：允许间接写商品卡；不能直接调商品卡模块
        # ---------------------------------------------------------------
        pid_h = "pid-shared-H"
        state["cards"] = [_card(pid_h, "记录权限卡", position=1)]
        url6 = "https://www.doubao.com/thread/shared-case-6"
        data = _collect(client, RECORDS_TOKEN, prompt_id=prompt_id, url=url6)
        assert data["product_card_created"] == 1, data
        with SessionLocal() as db:
            row_h = db.query(m.ProductCard).filter_by(pid=pid_h).one()
            assert row_h.owner_admin_id == 9102, row_h.owner_admin_id
        r = client.get("/api/mcp/product-cards", params={"brand_id": brand_id},
                       headers=_mcp(RECORDS_TOKEN))
        assert r.status_code == 403, r.text

        # ---------------------------------------------------------------
        # 7) 合并规则单元：字段截断、空列表、非法价格
        # ---------------------------------------------------------------
        unit = pcs.normalize_card({
            "product_name": "长" * 400,
            "brand_name": "品" * 300,
            "promo_tags": [],
            "price": 0,
            "raw": None,
            "position": 0,
        }, 1)
        assert len(unit["product_name"]) == 300, len(unit["product_name"])
        assert len(unit["brand_name"]) == 200, len(unit["brand_name"])
        assert unit["promo_tags"] == ""
        assert unit["price"] == 0
        assert unit["position"] == 1
        for bad in ({"product_name": "坏价", "price": "abc"},
                    {"product_name": 123},
                    {"product_name": "坏 raw", "raw": "not-a-dict"}):
            try:
                pcs.normalize_card(bad)
            except pcs.ProductCardFormatError:
                pass
            else:
                raise AssertionError(f"应拒绝非法卡片：{bad}")

        # ---------------------------------------------------------------
        # 8) 按历史 answer 查询仍能还原出现位置（MCP 列表）
        # ---------------------------------------------------------------
        r = client.get("/api/mcp/product-cards", params={
            "brand_id": brand_id, "answer_id": answer1, "page_size": 20,
        }, headers=_mcp(SUPER_TOKEN))
        assert r.status_code == 200, r.text
        items = r.json()["list"]
        assert len(items) == 2
        assert {x["answer_id"] for x in items} == {answer1}
        assert {x["position"] for x in items} == {1, 2}

    print("product cards shared service: OK")


if __name__ == "__main__":
    main()
