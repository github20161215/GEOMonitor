"""Regression: Farm 分享事件 → 商品卡写入 → answer 关联 / MCP 返回 / 去重。

运行：python backend/scripts/test_farm_product_cards.py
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

_TMP = tempfile.mkdtemp(prefix="farm_cards_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'farm_cards.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.farm_auth import hash_device_token  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

TOKEN = "abfh_farm_cards_token_0123456789"
MCP_TOKEN = "abmcp_farm_cards_test"
MCP_HASH = hashlib.sha256(f"answerbit-mcp:{MCP_TOKEN}".encode("utf-8")).hexdigest()

CARDS = [
    {
        "product_name": "飞鹰FBS成人轮滑鞋",
        "brand_name": "飞鹰",
        "shop_name": "柚子轮滑YOYOSKATE",
        "shop_id": "1650431",
        "price": 363.8,
        "price_label": "满减价",
        "sales_text": "已售200+",
        "promo_tags": "满1件8.5折、运费险",
        "image_url": "https://img.example.com/flying-eagle.png",
        "product_url": "sslocal://ec_goods_pdp?pid=3489773252157548333",
        "pid": "3489773252157548333",
        "sku_id": "3643171651954946",
        "sku_detail": "颜色分类:黑色 鞋码大小:35/36",
        "widget": "render_ecom_card_widget",
        "position": 1,
        "raw": {"pid": "3489773252157548333", "ext": {"query": "飞鹰FBS成人轮滑鞋"}},
    },
    {
        "product_name": "Cannup儿童轮滑鞋",
        "brand_name": "Cannup",
        "shop_name": "Cannup官方旗舰店",
        "price": 73.0,
        "price_label": "券后价",
        "sales_text": "已售9万+",
        "image_url": "https://img.example.com/cannup.png",
        "product_url": "sslocal://ec_goods_pdp?pid=3671966664959852597",
        "position": 2,
        "raw": {"query": "Cannup儿童轮滑鞋"},
    },
]


def _auth(token: str = TOKEN) -> dict:
    return {"Authorization": f"Bearer {token}"}


def _mcp_auth() -> dict:
    return {"Authorization": f"Bearer {MCP_TOKEN}"}


def _seed(db) -> dict:
    now = now_cn()
    brand = m.Brand(id="brand-cards", brand_name="商品卡测试品牌",
                    collect_platforms=["doubao"])
    platform = m.Platform(code="doubao", name="豆包", enabled=True)
    group = m.PromptGroup(id="group-cards", brand_id=brand.id, title_name="轮滑鞋")
    prompt = m.Prompt(id="prompt-cards", brand_id=brand.id, group_id=group.id,
                      query_str="在抖音推荐直接可以下单的轮滑鞋", platforms=["doubao"])
    shares, batches, jobs = [], [], []
    for i in range(3):
        share = m.CollectShare(id=f"share-cards-{i}", brand_id=brand.id,
                               token=f"share-cards-token-{i}", prompt_ids=[prompt.id])
        batch = m.CollectShareBatch(
            id=f"batch-cards-{i}", share_id=share.id, fingerprint="__unbound__",
            prompt_ids=[prompt.id], adapter="browser", status="assigned",
            prompt_results={}, platform_results={}, created_at=now,
        )
        job = m.FarmJob(
            id=f"job-cards-{i}", batch_id=batch.id, prompt_id=prompt.id,
            platform_code="doubao", device_id="device-cards", state="active",
            lease_until=now + timedelta(hours=2), created_at=now,
        )
        shares.append(share)
        batches.append(batch)
        jobs.append(job)
    device = m.FarmDevice(
        id="device-cards", name="Card Test Device", token_sha256=hash_device_token(TOKEN),
        status="active", share_id=shares[0].id, batch_id=batches[0].id,
        last_seen=now,
    )
    config = m.BrandPlatformConfig(
        brand_id=brand.id, platform_code="doubao", enabled=True,
        execution_config={"chat_url": "https://www.doubao.com/chat/"},
    )
    admin = m.AdminUser(id=9001, username="mcp-cards", password_hash="x",
                        is_super=True, enabled=True)
    mcp_token = m.McpToken(id="mcp-cards-token", admin_id=9001,
                           token_hash=MCP_HASH, enabled=True)
    db.add_all([brand, platform, group, prompt, *shares, *batches, *jobs, device,
                config, admin, mcp_token])
    db.commit()
    return {"brand": brand, "prompt": prompt, "jobs": jobs}


def _payload(job_id: str, url: str, key: str | None = None) -> dict:
    return {
        "device_id": "device-cards",
        "job_id": job_id,
        "share_url": url,
        "source": "clipboard",
        "captured_at": now_cn().isoformat(),
        "idempotency_key": key or uuid.uuid4().hex,
        "helper_version": "0.2.5",
        "canary_hash": "a" * 64,
    }


def main() -> None:
    from app.main import app
    import app.farm_service as fs

    fs.SHOT_DIR = Path(_TMP) / "shots"

    def fake_capture(url, out_path, **kwargs):
        Path(out_path).parent.mkdir(parents=True, exist_ok=True)
        Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\nmock")
        return {
            "ok": True, "bytes": 12, "text_len": 200,
            "text": "这是分享页解析出的回答正文。" * 10,
            "links": [],
            "product_cards": [dict(c) for c in CARDS],
        }

    fs.share_shot_capture = fake_capture
    original_write = fs._write_product_cards
    state = {"fail_cards": False}

    def maybe_write(*args, **kwargs):
        if state["fail_cards"]:
            raise RuntimeError("mock card write failure")
        return original_write(*args, **kwargs)

    fs._write_product_cards = maybe_write

    with TestClient(app) as client:
        with SessionLocal() as db:
            seed = _seed(db)
            brand_id = seed["brand"].id
            prompt_id = seed["prompt"].id
            job_ids = [job.id for job in seed["jobs"]]

        # 1) 成功事件：正文 + 2 张卡
        body = _payload(job_ids[0], "https://www.doubao.com/thread/cards-1")
        r = client.post("/api/farm/share-events", json=body, headers=_auth())
        assert r.status_code == 200, r.text
        data = r.json()
        assert data["status"] == "accepted" and data.get("answer_id"), data
        answer1 = data["answer_id"]

        with SessionLocal() as db:
            cards = db.query(m.ProductCard).filter_by(answer_id=answer1).all()
            assert len(cards) == 2, [(c.id, c.product_name) for c in cards]
            by_pid = {c.pid: c for c in cards if c.pid}
            assert by_pid["3489773252157548333"].brand_name == "飞鹰"
            assert by_pid["3489773252157548333"].product_url.startswith("sslocal://")
            assert isinstance(by_pid["3489773252157548333"].raw, dict)
            assert by_pid["3489773252157548333"].prompt_id == prompt_id
            assert by_pid["3489773252157548333"].group_id == "group-cards"
            assert by_pid["3489773252157548333"].shop_id == "1650431"
            links = db.query(m.ProductCardAnswer).filter_by(answer_id=answer1).all()
            assert len(links) == 2, links
            assert {x.group_id for x in links} == {"group-cards"}
            no_pid = next(c for c in cards if not c.pid)
            assert no_pid.product_name == "Cannup儿童轮滑鞋"
            assert no_pid.shop_name == "Cannup官方旗舰店"

        # 2) MCP 返回 product_url / raw / brand_name
        r = client.get("/api/mcp/product-cards", params={
            "brand_id": brand_id, "answer_id": answer1, "page_size": 20,
        }, headers=_mcp_auth())
        assert r.status_code == 200, r.text
        items = r.json().get("items") or r.json().get("list") or []
        assert len(items) == 2, r.text
        item = next(x for x in items if x.get("pid") == "3489773252157548333")
        assert item["product_url"].startswith("sslocal://"), item
        assert isinstance(item["raw"], dict) and item["raw"], item
        assert item["brand_name"] == "飞鹰", item

        # 3) 同一 idempotency_key 重复事件不重复写卡
        r = client.post("/api/farm/share-events", json=body, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] in ("duplicate", "accepted"), r.text
        with SessionLocal() as db:
            assert db.query(m.ProductCard).filter_by(answer_id=answer1).count() == 2

        # 4) 第二个事件：有 pid 按 pid 去重，无 pid 按商品名+店铺去重
        body2 = _payload(job_ids[1], "https://www.doubao.com/thread/cards-2")
        r = client.post("/api/farm/share-events", json=body2, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
        answer2 = r.json()["answer_id"]
        with SessionLocal() as db:
            assert db.query(m.ProductCard).filter_by(brand_id=brand_id).count() == 2
            row = db.query(m.ProductCard).filter_by(
                pid="3489773252157548333").one()
            assert row.answer_id == answer2, row.answer_id
            assert db.query(m.ProductCardAnswer).count() == 4
        # 历史回答仍能通过出现记录查到自己的两张卡
        r = client.get("/api/mcp/product-cards", params={
            "brand_id": brand_id, "answer_id": answer1, "page_size": 20,
        }, headers=_mcp_auth())
        assert r.status_code == 200, r.text
        items = r.json().get("list") or r.json().get("items") or []
        assert len(items) == 2, r.text
        assert {x["answer_id"] for x in items} == {answer1}, items

        # 5) 商品卡写失败不影响正文入库
        state["fail_cards"] = True
        body3 = _payload(job_ids[2], "https://www.doubao.com/thread/cards-3")
        r = client.post("/api/farm/share-events", json=body3, headers=_auth())
        assert r.status_code == 200 and r.json()["status"] == "accepted", r.text
        answer3 = r.json()["answer_id"]
        state["fail_cards"] = False
        with SessionLocal() as db:
            assert db.get(m.AnswerRecord, answer3) is not None
            assert db.query(m.ProductCard).filter_by(answer_id=answer3).count() == 0
            assert db.query(m.ProductCard).filter_by(brand_id=brand_id).count() == 2

        # 6) 「不含商品卡」统计：有卡/无卡回答都能按 answer_id 识别
        today = now_cn().strftime("%Y-%m-%d")
        r = client.get("/api/mcp/product-cards/stats", params={
            "brand_id": brand_id, "start": today, "end": today,
        }, headers=_mcp_auth())
        assert r.status_code == 200, r.text
        stats = r.json()["summary"]
        assert stats["runs_total"] >= 3, stats
        assert stats["runs_with_card"] >= 2, stats
        assert stats["runs_without_card"] >= 1, stats
        assert stats["no_card_rate"] > 0, stats

    print("farm product cards: OK")


if __name__ == "__main__":
    main()
