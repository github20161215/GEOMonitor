"""MySQL/InnoDB 商品卡原子性验证（P0-C）。

SQLite 的 SAVEPOINT 语义与 MySQL 不完全一致，本脚本在真实 MySQL 上验证：
- 第 2 张卡失败时，第 1 张卡不残留；
- 店铺同步随同一 SAVEPOINT 回滚；
- 回滚后连接/会话仍可用（SELECT 1 + 后续写卡成功）；
- 回答正文仍在。

用法（必须指向可清空的测试库，库名需包含 test）：

```bash
MYSQL_TEST_URL="mysql+pymysql://root:密码@127.0.0.1:3306/answerbit_geo_mysql_test?charset=utf8mb4" \
  python backend/scripts/test_product_cards_mysql.py
```

脚本会创建库、建表、执行验证，最后删除测试库。
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

URL = (os.environ.get("MYSQL_TEST_URL") or "").strip()
if not URL:
    print("SKIP: 未设置 MYSQL_TEST_URL（需指向可清空的 MySQL 测试库）")
    raise SystemExit(0)

from sqlalchemy.engine import make_url  # noqa: E402

_PARSED = make_url(URL)
_DB = _PARSED.database or ""
if "test" not in _DB.lower():
    raise SystemExit(f"拒绝执行：测试库名必须包含 test，当前为 {_DB!r}")

os.environ["DATABASE_URL"] = URL

import pymysql  # noqa: E402
from sqlalchemy import text  # noqa: E402

from app import models as m  # noqa: E402
from app import product_card_service as pcs  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _server_connect():
    return pymysql.connect(
        host=_PARSED.host or "127.0.0.1",
        port=int(_PARSED.port or 3306),
        user=_PARSED.username or "root",
        password=_PARSED.password or "",
        charset="utf8mb4",
    )


def _create_database() -> None:
    conn = _server_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(
                f"CREATE DATABASE IF NOT EXISTS `{_DB}` "
                "CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci")
        conn.commit()
    finally:
        conn.close()


def _drop_database() -> None:
    engine.dispose()
    conn = _server_connect()
    try:
        with conn.cursor() as cur:
            cur.execute(f"DROP DATABASE IF EXISTS `{_DB}`")
        conn.commit()
    finally:
        conn.close()


def _seed(db):
    brand = m.Brand(id="brand-mysql", brand_name="MySQL原子性测试",
                    collect_platforms=["doubao"])
    group = m.PromptGroup(id="group-mysql", brand_id=brand.id,
                          title_name="测试分组")
    prompt = m.Prompt(id="prompt-mysql", brand_id=brand.id,
                      group_id=group.id, query_str="轮滑鞋",
                      platforms=["doubao"])
    db.add_all([brand, group])
    db.flush()
    db.add(prompt)
    db.flush()
    rec = m.AnswerRecord(
        id="ans-mysql", brand_id=brand.id, prompt_id=prompt.id,
        platform_code="doubao", query_str=prompt.query_str,
        answer_text="MySQL 原子性测试正文", collected_at=now_cn(),
    )
    db.add(rec)
    db.commit()
    return brand, prompt, rec


def main() -> None:
    _create_database()
    Base.metadata.create_all(engine)
    with engine.connect() as conn:
        print("mysql_version:", conn.execute(text("SELECT VERSION()")).scalar())
    try:
        with SessionLocal() as db:
            brand, prompt, rec = _seed(db)
            orig_apply = pcs._apply_snapshot

            def broken_apply(row, card, **kwargs):
                if card.get("product_name") == "坏卡":
                    raise RuntimeError("mock failure on second card")
                return orig_apply(row, card, **kwargs)

            pcs._apply_snapshot = broken_apply
            try:
                try:
                    pcs.write_product_cards(
                        db, brand=brand, prompt=prompt, rec=rec,
                        platform_code="doubao",
                        cards=[
                            {"product_name": "好卡", "pid": "pid-mysql-1",
                             "shop_name": "MySQL店铺", "position": 1},
                            {"product_name": "坏卡", "pid": "pid-mysql-2",
                             "shop_name": "MySQL店铺", "position": 2},
                        ],
                        source="farm",
                    )
                    raise AssertionError("应抛出 ProductCardWriteError")
                except pcs.ProductCardWriteError as exc:
                    assert "rolled back" in str(exc), exc
            finally:
                pcs._apply_snapshot = orig_apply

            # 回滚后连接仍可用，没有进入不可用事务状态
            assert db.execute(text("SELECT 1")).scalar() == 1
            db.commit()
            assert db.query(m.ProductCard).count() == 0, "第 1 张卡不应残留"
            assert db.query(m.Store).count() == 0, "店铺应随 SAVEPOINT 回滚"
            assert db.get(m.AnswerRecord, "ans-mysql") is not None
            print("[1] mid-write rollback: cards=0 stores=0 session_ok=1 "
                  "answer_kept=1")

            # 同一连接继续写卡应成功
            stats = pcs.write_product_cards(
                db, brand=brand, prompt=prompt, rec=rec,
                platform_code="doubao",
                cards=[{"product_name": "成功卡", "pid": "pid-mysql-3",
                        "shop_name": "MySQL店铺", "position": 1}],
                source="farm",
            )
            db.commit()
            assert stats["created"] == 1, stats
            assert stats["stores_created"] == 1, stats
            card = db.query(m.ProductCard).filter_by(pid="pid-mysql-3").one()
            assert card.answer_id == "ans-mysql"
            store = db.query(m.Store).filter_by(name="MySQL店铺").one()
            assert store.exposure_count == 1
            print("[2] after rollback write: cards=1 stores=1 exposure=1")

            # ---- P0-D：删除共享回答只删出现记录并回填最新归属 ----
            rec_b = m.AnswerRecord(
                id="ans-mysql-b", brand_id=brand.id, prompt_id=prompt.id,
                platform_code="doubao", query_str=prompt.query_str,
                answer_text="MySQL 删除语义", collected_at=now_cn(),
            )
            db.add(rec_b)
            db.flush()
            link_b = m.ProductCardAnswer(
                id="pca-mysql-b", card_id=card.id, answer_id="ans-mysql-b",
                prompt_id=prompt.id, group_id=prompt.group_id,
                platform_code="doubao", position=2, created_at=now_cn(),
            )
            db.add(link_b)
            card.answer_id = "ans-mysql-b"
            card.position = 2
            db.commit()

            stats = pcs.detach_answers(db, ["ans-mysql-b"])
            pcs.sync_stores(db, brand.id)
            db.commit()
            assert stats["deleted_cards"] == 0, stats
            assert stats["relinked_cards"] == 1, stats
            card = db.query(m.ProductCard).filter_by(pid="pid-mysql-3").one()
            assert card.answer_id == "ans-mysql", card.answer_id
            assert card.position == 1, card.position
            assert db.query(m.ProductCardAnswer).filter_by(
                card_id=card.id).count() == 1
            orphan_card = db.execute(text(
                "SELECT COUNT(*) FROM product_card_answers a "
                "LEFT JOIN product_cards c ON c.id=a.card_id "
                "WHERE c.id IS NULL")).scalar()
            orphan_answer = db.execute(text(
                "SELECT COUNT(*) FROM product_card_answers a "
                "LEFT JOIN answer_records r ON r.id=a.answer_id "
                "WHERE r.id IS NULL")).scalar()
            assert orphan_card == 0 and orphan_answer == 0
            print("[3] delete shared answer: card_kept=1 links=1 "
                  "answer_id=ans-mysql position=1 orphans=0")

            # 删除最后一条出现记录：卡片与店铺一并清理
            stats = pcs.detach_answers(db, ["ans-mysql"])
            pcs.sync_stores(db, brand.id)
            db.commit()
            assert stats["deleted_cards"] == 1, stats
            assert db.query(m.ProductCard).filter_by(pid="pid-mysql-3").count() == 0
            assert db.query(m.ProductCardAnswer).count() == 0
            assert db.query(m.Store).filter_by(name="MySQL店铺").count() == 0
            print("[4] delete last answer: card_deleted=1 links=0 stores=0 "
                  "orphans=0")

        print("product cards mysql atomicity: OK")
    finally:
        try:
            Base.metadata.drop_all(engine)
        finally:
            _drop_database()


if __name__ == "__main__":
    main()
