"""商品卡删除语义回归测试（P0-D）。

覆盖：
- 删除回答只删该回答的出现记录；共享卡片保留并回填到剩余最新出现；
- 独占卡片才删除实体；
- 删除无关回答不影响卡片；
- 后台与 MCP 两条删除路径结果一致；
- 删除商品卡、删除提问后不留下孤立 product_card_answers；
- 卡片删除/归属变化后店铺曝光同步。

运行：python backend/scripts/test_product_card_delete_semantics.py
"""
from __future__ import annotations

import hashlib
import os
import sys
import tempfile
import uuid
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

_TMP = tempfile.mkdtemp(prefix="product_cards_delete_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'delete.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import models as m  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

ADMIN_TOKEN = "admin-delete-semantics-token"
MCP_TOKEN = "abmcp_delete_semantics_token"
MCP_HASH = hashlib.sha256(f"answerbit-mcp:{MCP_TOKEN}".encode("utf-8")).hexdigest()
BASE_TIME = datetime(2026, 11, 13, 10, 0, 0)


def _headers(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _mk_brand(db, key: str, prompt_names=("P1",)) -> dict:
    brand = m.Brand(id=f"brand-{key}", brand_name=f"删除语义-{key}",
                    collect_platforms=["doubao"])
    group = m.PromptGroup(id=f"group-{key}", brand_id=brand.id,
                          title_name=f"分组-{key}")
    db.add_all([brand, group])
    db.flush()
    prompts = []
    for idx, name in enumerate(prompt_names, start=1):
        prompt = m.Prompt(id=f"prompt-{key}-{idx}", brand_id=brand.id,
                          group_id=group.id, query_str=name,
                          platforms=["doubao"])
        db.add(prompt)
        prompts.append(prompt)
    db.flush()
    return {"brand": brand, "group": group, "prompts": prompts}


def _mk_answer(db, aid: str, brand, prompt, offset: int) -> m.AnswerRecord:
    rec = m.AnswerRecord(
        id=aid, brand_id=brand.id, prompt_id=prompt.id,
        platform_code="doubao", query_str=prompt.query_str,
        answer_text="删除语义测试正文", collected_at=BASE_TIME + timedelta(minutes=offset),
    )
    db.add(rec)
    return rec


def _mk_card(db, cid: str, brand, prompt, *, answer_id: str, offset: int,
             shop: str, pid: str, position: int = 2) -> m.ProductCard:
    card = m.ProductCard(
        id=cid, brand_id=brand.id, platform_code="doubao",
        product_name=f"商品-{cid}", shop_name=shop, pid=pid,
        price=100.0, position=position, card_type="own",
        exposure_count=1, answer_id=answer_id, prompt_id=prompt.id,
        group_id=prompt.group_id, first_seen_at=BASE_TIME,
        last_seen_at=BASE_TIME + timedelta(minutes=offset),
        created_at=BASE_TIME,
    )
    db.add(card)
    return card


def _mk_link(db, cid: str, answer_id: str, prompt, *, offset: int,
             position: int = 1):
    db.add(m.ProductCardAnswer(
        id=f"pca-{uuid.uuid4().hex[:12]}", card_id=cid, answer_id=answer_id,
        prompt_id=prompt.id, group_id=prompt.group_id,
        platform_code="doubao", position=position,
        created_at=BASE_TIME + timedelta(minutes=offset),
    ))


def _seed(db) -> dict:
    admin = m.AdminUser(id=9301, username="delete-admin", password_hash="x",
                        is_super=True, enabled=True)
    db.add(admin)
    db.add(m.McpToken(id="tok-delete", admin_id=9301,
                      token_hash=MCP_HASH, enabled=True))

    # 场景 1：共享卡 A/B + 独占卡 A + 无关回答 D
    b1 = _mk_brand(db, "shared", ("P1", "P2"))
    a = _mk_answer(db, "ans-shared-a", b1["brand"], b1["prompts"][0], 0)
    b = _mk_answer(db, "ans-shared-b", b1["brand"], b1["prompts"][1], 10)
    solo = _mk_answer(db, "ans-solo", b1["brand"], b1["prompts"][0], 20)
    _mk_answer(db, "ans-unrelated", b1["brand"], b1["prompts"][0], 30)
    _mk_card(db, "card-shared", b1["brand"], b1["prompts"][1],
             answer_id=b.id, offset=10, shop="共享店铺",
             pid="pid-shared", position=2)
    _mk_link(db, "card-shared", a.id, b1["prompts"][0], offset=0, position=1)
    _mk_link(db, "card-shared", b.id, b1["prompts"][1], offset=10, position=2)
    _mk_card(db, "card-solo", b1["brand"], b1["prompts"][0],
             answer_id=solo.id, offset=20, shop="独占店铺",
             pid="pid-solo", position=1)
    _mk_link(db, "card-solo", solo.id, b1["prompts"][0], offset=20, position=1)

    # 场景 2：删除无关回答 D，卡片应不变
    b2 = _mk_brand(db, "unrelated", ("P1", "P2"))
    ua = _mk_answer(db, "ans-unrel-a", b2["brand"], b2["prompts"][0], 0)
    ub = _mk_answer(db, "ans-unrel-b", b2["brand"], b2["prompts"][1], 10)
    _mk_answer(db, "ans-unrel-d", b2["brand"], b2["prompts"][0], 20)
    _mk_card(db, "card-unrel", b2["brand"], b2["prompts"][1],
             answer_id=ub.id, offset=10, shop="无关店铺", pid="pid-unrel")
    _mk_link(db, "card-unrel", ua.id, b2["prompts"][0], offset=0)
    _mk_link(db, "card-unrel", ub.id, b2["prompts"][1], offset=10, position=2)

    # 场景 3：MCP 删除路径
    b3 = _mk_brand(db, "mcp", ("P1", "P2"))
    ma = _mk_answer(db, "ans-mcp-a", b3["brand"], b3["prompts"][0], 0)
    mb = _mk_answer(db, "ans-mcp-b", b3["brand"], b3["prompts"][1], 10)
    _mk_card(db, "card-mcp", b3["brand"], b3["prompts"][1],
             answer_id=mb.id, offset=10, shop="MCP店铺", pid="pid-mcp")
    _mk_link(db, "card-mcp", ma.id, b3["prompts"][0], offset=0)
    _mk_link(db, "card-mcp", mb.id, b3["prompts"][1], offset=10, position=2)

    # 场景 4：删除提问（卡片跨两个提问）
    b4 = _mk_brand(db, "prompt", ("P1", "P2"))
    pa = _mk_answer(db, "ans-prompt-a", b4["brand"], b4["prompts"][0], 0)
    pb = _mk_answer(db, "ans-prompt-b", b4["brand"], b4["prompts"][1], 10)
    _mk_card(db, "card-prompt", b4["brand"], b4["prompts"][1],
             answer_id=pb.id, offset=10, shop="提问店铺", pid="pid-prompt")
    _mk_link(db, "card-prompt", pa.id, b4["prompts"][0], offset=0)
    _mk_link(db, "card-prompt", pb.id, b4["prompts"][1], offset=10, position=2)

    # 场景 5：删除商品卡显式清理出现记录
    b5 = _mk_brand(db, "carddel", ("P1",))
    ca = _mk_answer(db, "ans-carddel", b5["brand"], b5["prompts"][0], 0)
    _mk_card(db, "card-del", b5["brand"], b5["prompts"][0],
             answer_id=ca.id, offset=0, shop="删卡店铺", pid="pid-carddel")
    _mk_link(db, "card-del", ca.id, b5["prompts"][0], offset=0)

    db.commit()

    # 建立店铺聚合（服务口径）
    from app import product_card_service as pcs
    for key in ("shared", "unrelated", "mcp", "prompt", "carddel"):
        pcs.sync_stores(db, f"brand-{key}")
    db.commit()
    return {
        "shared": b1, "unrelated": b2, "mcp": b3, "prompt": b4,
        "carddel": b5, "solo_answer": solo, "unrelated_answer": "ans-unrel-d",
    }


def _orphans(db) -> tuple[int, int]:
    orphan_card = db.execute(text(
        "SELECT COUNT(*) FROM product_card_answers a "
        "LEFT JOIN product_cards c ON c.id = a.card_id WHERE c.id IS NULL"
    )).scalar()
    orphan_answer = db.execute(text(
        "SELECT COUNT(*) FROM product_card_answers a "
        "LEFT JOIN answer_records r ON r.id = a.answer_id WHERE r.id IS NULL"
    )).scalar()
    return int(orphan_card), int(orphan_answer)


def _summary(client, brand_id: str) -> dict:
    r = client.get("/api/product-cards", params={"brand_id": brand_id},
                   headers=_headers(ADMIN_TOKEN))
    assert r.status_code == 200, r.text
    return r.json()["summary"]


def main() -> None:
    from app.main import app
    from app.routers import auth_admin

    auth_admin.TOKENS[ADMIN_TOKEN] = {
        "id": 9301, "exp": now_cn() + timedelta(hours=2)}

    with TestClient(app) as client:
        with SessionLocal() as db:
            _seed(db)

        # ---------------- 1) 删除共享卡的最新回答 B ----------------
        r = client.delete("/api/admin/records/ans-shared-b",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        body = r.json()["removed"]
        assert body["product_cards"] == 0, body
        assert body["product_cards_relinked"] == 1, body
        assert body["product_card_links"] == 1, body

        with SessionLocal() as db:
            card = db.get(m.ProductCard, "card-shared")
            assert card is not None, "共享卡不应被删除"
            assert card.answer_id == "ans-shared-a", card.answer_id
            assert card.prompt_id == "prompt-shared-1", card.prompt_id
            assert card.group_id == "group-shared", card.group_id
            assert card.position == 1, card.position
            assert card.last_seen_at == BASE_TIME, card.last_seen_at
            links = db.query(m.ProductCardAnswer).filter_by(
                card_id="card-shared").all()
            assert len(links) == 1, links
            assert links[0].answer_id == "ans-shared-a"
            assert _orphans(db) == (0, 0), _orphans(db)
            assert db.query(m.Store).filter_by(
                brand_id="brand-shared", name="共享店铺").one().exposure_count == 1

        # 历史回答 A 仍能查到卡片，统计正确
        r = client.get("/api/mcp/product-cards", params={
            "brand_id": "brand-shared", "answer_id": "ans-shared-a",
        }, headers=_headers(MCP_TOKEN))
        assert r.status_code == 200, r.text
        items = r.json()["list"]
        assert len(items) == 1 and items[0]["id"] == "card-shared", items
        assert items[0]["answer_id"] == "ans-shared-a"
        summary = _summary(client, "brand-shared")
        assert (summary["runs_total"], summary["runs_with_card"],
                summary["runs_without_card"]) == (3, 2, 1), summary

        # ---------------- 2) 删除独占卡所在回答 A ----------------
        r = client.delete("/api/admin/records/ans-solo",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        assert r.json()["removed"]["product_cards"] == 1, r.text
        with SessionLocal() as db:
            assert db.get(m.ProductCard, "card-solo") is None
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-solo").count() == 0
            assert db.query(m.Store).filter_by(
                brand_id="brand-shared", name="独占店铺").count() == 0
            assert _orphans(db) == (0, 0), _orphans(db)

        # ---------------- 3) 删除无关回答 D，卡片不变 ----------------
        r = client.delete("/api/admin/records/ans-unrel-d",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        assert r.json()["removed"]["product_cards"] == 0
        assert r.json()["removed"]["product_cards_relinked"] == 0
        with SessionLocal() as db:
            card = db.get(m.ProductCard, "card-unrel")
            assert card is not None
            assert card.answer_id == "ans-unrel-b"
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-unrel").count() == 2
            assert _orphans(db) == (0, 0)

        # ---------------- 4) MCP 删除路径与后台一致 ----------------
        r = client.delete("/api/mcp/records/ans-mcp-b",
                          headers=_headers(MCP_TOKEN))
        assert r.status_code == 200, r.text
        removed = r.json()["removed"]
        assert removed["product_cards"] == 0, removed
        assert removed["product_cards_relinked"] == 1, removed
        with SessionLocal() as db:
            card = db.get(m.ProductCard, "card-mcp")
            assert card is not None
            assert card.answer_id == "ans-mcp-a"
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-mcp").count() == 1
            assert _orphans(db) == (0, 0)
        # 再删 A：卡片与出现记录全部删除
        r = client.delete("/api/mcp/records/ans-mcp-a",
                          headers=_headers(MCP_TOKEN))
        assert r.status_code == 200, r.text
        assert r.json()["removed"]["product_cards"] == 1, r.text
        with SessionLocal() as db:
            assert db.get(m.ProductCard, "card-mcp") is None
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-mcp").count() == 0
            assert _orphans(db) == (0, 0)

        # ---------------- 5) 删除提问：共享卡先回填，随后删除 ----------------
        r = client.delete("/api/admin/prompts/prompt-prompt-1",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            card = db.get(m.ProductCard, "card-prompt")
            assert card is not None, "共享卡不应随提问删除"
            assert card.answer_id == "ans-prompt-b"
            assert card.prompt_id == "prompt-prompt-2"
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-prompt").count() == 1
            assert _orphans(db) == (0, 0)
        r = client.delete("/api/admin/prompts/prompt-prompt-2",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            assert db.get(m.ProductCard, "card-prompt") is None
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-prompt").count() == 0
            assert _orphans(db) == (0, 0)
            assert db.query(m.Store).filter_by(
                brand_id="brand-prompt", name="提问店铺").count() == 0

        # ---------------- 6) 删除商品卡：显式清理出现记录 ----------------
        r = client.delete("/api/admin/product-cards/card-del",
                          headers=_headers(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        with SessionLocal() as db:
            assert db.get(m.ProductCard, "card-del") is None
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id="card-del").count() == 0
            assert _orphans(db) == (0, 0)
            assert db.query(m.Store).filter_by(
                brand_id="brand-carddel", name="删卡店铺").count() == 0

    print("product card delete semantics: OK")


if __name__ == "__main__":
    main()
