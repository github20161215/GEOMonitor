"""商品卡统计口径与店铺同步回归测试（P0-A / P0-B）。

覆盖：
- P0-A：后台 `/api/product-cards`、`/api/products/flow` 与 MCP
  `/api/mcp/product-cards/stats` 的 runs_* 完全一致，且以
  `product_card_answers` 出现记录为准，历史卡无出现记录时回退到
  `product_cards.answer_id`；
- P0-A：分组卡数按出现记录归组，不只看卡片实体的最新 group_id；
- P0-B：Farm 写卡、MCP 分享链接写卡、手工新增/编辑/删除商品卡后同步店铺；
- P0-B：同店多卡聚合曝光、空店铺名不建店、写卡失败时店铺随 SAVEPOINT 回滚。

运行：python backend/scripts/test_product_card_stats_stores.py
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

_TMP = tempfile.mkdtemp(prefix="product_cards_stats_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'stats.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

ADMIN_TOKEN = "admin-stats-stores-token"
MCP_TOKEN = "abmcp_stats_stores_token"
MCP_HASH = hashlib.sha256(f"answerbit-mcp:{MCP_TOKEN}".encode("utf-8")).hexdigest()


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _answer(db, rid: str, brand: m.Brand, prompt: m.Prompt) -> m.AnswerRecord:
    rec = m.AnswerRecord(
        id=rid, brand_id=brand.id, prompt_id=prompt.id,
        platform_code="doubao", query_str=prompt.query_str,
        answer_text="统计口径测试回答", answer_html="", rank=0.0,
        sentiment="neutral", mentioned=False, score=0.0, sample_count=1,
        collected_at=now_cn(), raw={}, is_complete=True,
    )
    db.add(rec)
    return rec


def _card(db, cid: str, brand: m.Brand, prompt: m.Prompt, *,
          answer_id: str, group_id: str | None = None, position: int = 1,
          shop: str = "测试店铺", pid: str = "", exposure: int = 1) -> m.ProductCard:
    card = m.ProductCard(
        id=cid, brand_id=brand.id, platform_code="doubao",
        product_name=f"商品-{cid}", shop_name=shop, pid=pid,
        price=100.0, position=position, card_type="own",
        exposure_count=exposure, answer_id=answer_id,
        prompt_id=prompt.id, group_id=group_id or prompt.group_id,
        first_seen_at=now_cn(), last_seen_at=now_cn(), created_at=now_cn(),
    )
    db.add(card)
    return card


def _appearance(db, cid: str, answer_id: str, prompt: m.Prompt,
                *, position: int = 1, group_id: str | None = None):
    db.add(m.ProductCardAnswer(
        id=f"pca-{uuid.uuid4().hex[:12]}", card_id=cid, answer_id=answer_id,
        prompt_id=prompt.id, group_id=group_id or prompt.group_id,
        platform_code="doubao", position=position, created_at=now_cn(),
    ))


def _seed(db) -> dict:
    platform = m.Platform(code="doubao", name="豆包", enabled=True)
    admin = m.AdminUser(id=9201, username="stats-admin", password_hash="x",
                        is_super=True, enabled=True)
    token = m.McpToken(id="tok-stats-store", admin_id=9201,
                       token_hash=MCP_HASH, enabled=True)
    db.add_all([platform, admin, token])
    out: dict = {}
    for key in ("same", "one", "three", "legacy", "move", "store", "rollback"):
        brand = m.Brand(id=f"brand-{key}", brand_name=f"统计品牌-{key}",
                        collect_platforms=["doubao"])
        group = m.PromptGroup(id=f"group-{key}", brand_id=brand.id,
                              title_name=f"分组-{key}")
        prompt = m.Prompt(id=f"prompt-{key}", brand_id=brand.id,
                          group_id=group.id, query_str="轮滑鞋",
                          platforms=["doubao"])
        db.add_all([brand, group, prompt])
        out[key] = {"brand": brand, "group": group, "prompt": prompt}
    db.flush()

    # 1) 同一张卡出现在回答 A、B
    s = out["same"]
    _answer(db, "ans-same-a", s["brand"], s["prompt"])
    _answer(db, "ans-same-b", s["brand"], s["prompt"])
    _card(db, "card-same", s["brand"], s["prompt"], answer_id="ans-same-b",
          pid="pid-same", shop="同款店铺")
    _appearance(db, "card-same", "ans-same-a", s["prompt"], position=1)
    _appearance(db, "card-same", "ans-same-b", s["prompt"], position=2)

    # 2) A 有卡、B 无卡
    o = out["one"]
    _answer(db, "ans-one-a", o["brand"], o["prompt"])
    _answer(db, "ans-one-b", o["brand"], o["prompt"])
    _card(db, "card-one", o["brand"], o["prompt"], answer_id="ans-one-a",
          pid="pid-one", shop="单卡店铺")
    _appearance(db, "card-one", "ans-one-a", o["prompt"])

    # 3) A、B 同一张卡，C 另一张卡
    t = out["three"]
    for aid in ("ans-three-a", "ans-three-b", "ans-three-c"):
        _answer(db, aid, t["brand"], t["prompt"])
    _card(db, "card-three-1", t["brand"], t["prompt"],
          answer_id="ans-three-b", pid="pid-three-1", shop="三卡店铺")
    _card(db, "card-three-2", t["brand"], t["prompt"],
          answer_id="ans-three-c", pid="pid-three-2", shop="三卡店铺")
    for aid, pos in (("ans-three-a", 1), ("ans-three-b", 2)):
        _appearance(db, "card-three-1", aid, t["prompt"], position=pos)
    _appearance(db, "card-three-2", "ans-three-c", t["prompt"], position=1)

    # 4) 历史卡：只有 product_cards.answer_id，没有出现记录
    g = out["legacy"]
    _answer(db, "ans-legacy-a", g["brand"], g["prompt"])
    _card(db, "card-legacy", g["brand"], g["prompt"],
          answer_id="ans-legacy-a", pid="pid-legacy", shop="历史店铺")

    # 5) 同款卡先出现在分组 A 的回答，后出现在分组 B 的回答；
    #    卡片实体只保留最新 group_id，分组统计必须按出现记录归组
    mv = out["move"]
    group_b = m.PromptGroup(id="group-move-b", brand_id=mv["brand"].id,
                            title_name="分组-move-b")
    prompt_b = m.Prompt(id="prompt-move-b", brand_id=mv["brand"].id,
                        group_id=group_b.id, query_str="轮滑鞋 B",
                        platforms=["doubao"])
    db.add_all([group_b, prompt_b])
    db.flush()
    _answer(db, "ans-move-a", mv["brand"], mv["prompt"])
    _answer(db, "ans-move-b", mv["brand"], prompt_b)
    _card(db, "card-move", mv["brand"], prompt_b, answer_id="ans-move-b",
          group_id=group_b.id, pid="pid-move", shop="移动店铺")
    _appearance(db, "card-move", "ans-move-a", mv["prompt"], position=1)
    _appearance(db, "card-move", "ans-move-b", prompt_b, position=2)
    out["move"]["group_b"] = group_b
    out["move"]["prompt_b"] = prompt_b

    # 6) 店铺同步场景
    st = out["store"]
    _answer(db, "ans-store-a", st["brand"], st["prompt"])
    out["store"]["answer"] = db.get(m.AnswerRecord, "ans-store-a")

    # 7) 写卡中途失败：店铺也必须随 SAVEPOINT 回滚
    rb = out["rollback"]
    _answer(db, "ans-rollback-a", rb["brand"], rb["prompt"])
    out["rollback"]["answer"] = db.get(m.AnswerRecord, "ans-rollback-a")

    db.commit()
    return out


def _summary(client, brand_id: str, path: str, headers: dict) -> dict:
    r = client.get(path, params={"brand_id": brand_id}, headers=headers)
    assert r.status_code == 200, r.text
    return r.json()["summary"]


def _assert_runs(client, brand_id: str, total: int, with_card: int,
                 without_card: int) -> None:
    admin = _summary(client, brand_id, "/api/product-cards", _headers(ADMIN_TOKEN))
    flow = _summary(client, brand_id, "/api/products/flow", _headers(ADMIN_TOKEN))
    mcp = _summary(client, brand_id, "/api/mcp/product-cards/stats",
                   _headers(MCP_TOKEN))
    for name, s in (("admin", admin), ("flow", flow), ("mcp", mcp)):
        got = (s["runs_total"], s["runs_with_card"], s["runs_without_card"])
        assert got == (total, with_card, without_card), (name, got, s)
    # 三个接口的完整运行层口径必须一致
    for key in ("runs_total", "runs_with_card", "runs_own_card",
                "runs_competitor_only", "runs_without_card", "no_card_rate"):
        assert flow[key] == mcp[key], (key, flow[key], mcp[key])


def main() -> None:
    from app.main import app
    from app.routers import auth_admin, mcp_api
    import app.product_card_service as pcs

    auth_admin.TOKENS[ADMIN_TOKEN] = {
        "id": 9201, "exp": now_cn() + timedelta(hours=2)}

    mcp_api.SHOT_DIR = Path(_TMP) / "shots"
    mcp_api.SHOT_DIR.mkdir(parents=True, exist_ok=True)
    capture = {"cards": [], "text": "分享页回答正文，用于店铺同步回归测试。" * 3}

    def fake_capture(url, out_path, **kwargs):
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nmock")
        return {
            "ok": True, "bytes": 12, "text_len": len(capture["text"]),
            "text": capture["text"], "links": [], "citations": [],
            "citation_status": "empty", "citation_expected_count": 0,
            "citation_extracted_count": 0,
            "product_cards": [dict(c) for c in capture["cards"]],
        }

    mcp_api.share_shot_capture = fake_capture

    with TestClient(app) as client:
        with SessionLocal() as db:
            seed = _seed(db)

        # ---------------- P0-A：三类统计口径一致 ----------------
        _assert_runs(client, "brand-same", 2, 2, 0)
        _assert_runs(client, "brand-one", 2, 1, 1)
        _assert_runs(client, "brand-three", 3, 3, 0)
        _assert_runs(client, "brand-legacy", 1, 1, 0)

        # 分组卡数/含卡回答按出现记录归组：同一张卡在两个分组都算命中
        r = client.get("/api/products/flow", params={"brand_id": "brand-move"},
                       headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        groups = {g["id"]: g for g in r.json()["groups"]}
        for gid in ("group-move", "group-move-b"):
            g = groups[gid]
            assert g["card_count"] == 1, (gid, g)
            assert g["runs_total"] == 1, (gid, g)
            assert g["runs_with_card"] == 1, (gid, g)
            assert g["runs_without_card"] == 0, (gid, g)
        _assert_runs(client, "brand-move", 2, 2, 0)

        # ---------------- P0-B：MCP 分享链接写卡同步店铺 ----------------
        capture["cards"] = [
            {"product_name": "聚合卡 A", "pid": "pid-store-a", "shop_name": "聚合店铺",
             "price": 10, "position": 1},
            {"product_name": "聚合卡 B", "pid": "pid-store-b", "shop_name": "聚合店铺",
             "price": 20, "position": 2},
        ]
        url = "https://www.doubao.com/thread/store-sync-1"
        r = client.post("/api/mcp/records/share-collect", json={
            "prompt_id": "prompt-store", "share_url": url,
        }, headers=_headers(MCP_TOKEN))
        assert r.status_code == 200, r.text
        assert r.json()["product_card_created"] == 2, r.text
        with SessionLocal() as db:
            stores = db.query(m.Store).filter_by(brand_id="brand-store").all()
            assert len(stores) == 1, [(s.name, s.exposure_count) for s in stores]
            assert stores[0].name == "聚合店铺"
            assert stores[0].exposure_count == 2, stores[0].exposure_count
            card_a = db.query(m.ProductCard).filter_by(pid="pid-store-a").one()

        flow = _summary(client, "brand-store", "/api/products/flow",
                        _headers(ADMIN_TOKEN))
        assert flow["reach_stores"] == 1, flow
        mcp = _summary(client, "brand-store", "/api/mcp/product-cards/stats",
                       _headers(MCP_TOKEN))
        assert mcp["reach_stores"] == 1, mcp

        # ---------------- P0-B：后台手工编辑/删除同步店铺 ----------------
        r = client.patch(f"/api/admin/product-cards/{card_a.id}",
                         json={"shop_name": "改后店铺"},
                         headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            by_name = {s.name: s for s in db.query(m.Store)
                       .filter_by(brand_id="brand-store").all()}
            assert by_name["改后店铺"].exposure_count == 1, by_name
            assert by_name["聚合店铺"].exposure_count == 1, by_name

        r = client.delete(f"/api/admin/product-cards/{card_a.id}",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            by_name = {s.name: s.exposure_count for s in db.query(m.Store)
                       .filter_by(brand_id="brand-store").all()}
            assert "改后店铺" not in by_name, by_name
            assert by_name.get("聚合店铺") == 1, by_name

        # 手工删除最后一张卡：自动店铺移除，reach_stores 归零
        with SessionLocal() as db:
            card_b = db.query(m.ProductCard).filter_by(pid="pid-store-b").one()
        r = client.delete(f"/api/admin/product-cards/{card_b.id}",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            assert db.query(m.Store).filter_by(
                brand_id="brand-store").count() == 0
        flow = _summary(client, "brand-store", "/api/products/flow",
                        _headers(ADMIN_TOKEN))
        assert flow["reach_stores"] == 0, flow

        # ---------------- P0-B：Farm 公共服务写卡同步店铺 ----------------
        with SessionLocal() as db:
            brand = db.get(m.Brand, "brand-store")
            prompt = db.get(m.Prompt, "prompt-store")
            rec = db.get(m.AnswerRecord, "ans-store-a")
            pcs.write_product_cards(
                db, brand=brand, prompt=prompt,
                rec=rec, platform_code="doubao",
                cards=[{"product_name": "农场卡", "pid": "pid-farm-store",
                        "shop_name": "农场店铺", "position": 1}],
                source="farm",
            )
            db.commit()
            store = db.query(m.Store).filter_by(
                brand_id="brand-store", name="农场店铺").one()
            assert store.exposure_count == 1, store.exposure_count

        # 空店铺名不建店
        with SessionLocal() as db:
            brand = db.get(m.Brand, "brand-store")
            prompt = db.get(m.Prompt, "prompt-store")
            second = _answer(db, "ans-store-b", brand, prompt)
            db.commit()
            pcs.write_product_cards(
                db, brand=brand, prompt=prompt, rec=second,
                platform_code="doubao",
                cards=[{"product_name": "无店铺卡", "pid": "pid-no-shop",
                        "shop_name": "", "position": 1}],
                source="farm",
            )
            db.commit()
            assert db.query(m.Store).filter_by(
                brand_id="brand-store", name="").count() == 0

        # ---------------- P0-B：写卡中途失败时店铺随 SAVEPOINT 回滚 ----------------
        with SessionLocal() as db:
            brand = db.get(m.Brand, "brand-rollback")
            prompt = db.get(m.Prompt, "prompt-rollback")
            rec = db.get(m.AnswerRecord, "ans-rollback-a")
            orig_apply = pcs._apply_snapshot

            def broken_apply(row, card, **kwargs):
                if card.get("product_name") == "坏卡-店铺":
                    raise RuntimeError("mock second card failure")
                return orig_apply(row, card, **kwargs)

            pcs._apply_snapshot = broken_apply
            try:
                try:
                    pcs.write_product_cards(
                        db, brand=brand, prompt=prompt,
                        rec=rec, platform_code="doubao",
                        cards=[
                            {"product_name": "好卡-店铺", "pid": "pid-rb-1",
                             "shop_name": "回滚店铺", "position": 1},
                            {"product_name": "坏卡-店铺", "pid": "pid-rb-2",
                             "shop_name": "回滚店铺", "position": 2},
                        ],
                        source="farm",
                    )
                    raise AssertionError("应抛出 ProductCardWriteError")
                except pcs.ProductCardWriteError as exc:
                    assert "rolled back" in str(exc), exc
            finally:
                pcs._apply_snapshot = orig_apply
            db.commit()
            assert db.query(m.ProductCard).filter(
                m.ProductCard.brand_id == "brand-rollback").count() == 0
            assert db.query(m.Store).filter(
                m.Store.brand_id == "brand-rollback").count() == 0
            # 回滚后连接/会话仍可用
            assert db.execute(m.ProductCard.__table__.select()).all() is not None

        # ---------------- P0-B：MCP 手工新建/删除商品卡同步店铺 ----------------
        r = client.post("/api/mcp/product-cards", json={
            "brand_id": "brand-store", "product_name": "手工 MCP 卡",
            "shop_name": "MCP 手工店铺", "pid": "pid-mcp-manual",
        }, headers=_headers(MCP_TOKEN))
        assert r.status_code == 200, r.text
        manual_id = r.json()["id"]
        with SessionLocal() as db:
            store = db.query(m.Store).filter_by(
                brand_id="brand-store", name="MCP 手工店铺").one()
            assert store.exposure_count == 1
        r = client.delete(f"/api/mcp/product-cards/{manual_id}",
                          headers=_headers(MCP_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            assert db.query(m.Store).filter_by(
                brand_id="brand-store", name="MCP 手工店铺").count() == 0

    print("product card stats & stores: OK")


if __name__ == "__main__":
    main()
