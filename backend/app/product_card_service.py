"""商品卡落库公共服务：Farm 真机采集与 MCP 分享链接采集共用。

设计要点（2026-11-13 验收返工 P0-1 / P0-2 / P0-3）
-------------------------------------------------
1. **单一实现**：分享页解析出的 ``shot["product_cards"]`` 由本模块统一落库，
   Farm（``farm_service._persist_success``）和 MCP（``records/share-collect``）
   都只调用 :func:`write_product_cards`，不再各写一份。

2. **合并语义（P0-2）**：命中已有卡片时，新快照只补充/更新，不清空已有非空值。
   - 空字符串、空列表、空 ``raw`` 不覆盖旧值；
   - ``price`` 为 0 视为「本次没解析出价格」，不覆盖已有正价；
   - ``raw`` 只在本次是非空 dict 时替换；
   - ``card_type`` 只在显式传入 own / competitor 时更新，避免缺省值把竞品卡刷成本品牌；
   - ``pid`` 是商品实体身份，首次识别后保持稳定；空值和不同 pid 都不覆盖已有值；
   - ``answer_id / prompt_id / group_id / position / last_seen_at`` 属于「本次出现」信息，始终更新。

3. **原子性（P0-3）**：
   - 写库前先完整规范化并校验整批卡片，任何一张格式异常都不会产生半批数据；
   - 实际写库包在 SAVEPOINT（``begin_nested``）里，任意一张卡写库失败时整批回滚，
     调用方的正文 / 信源 / 截图事务不受影响。

4. **出现记录**：卡片实体按「平台 + pid（无 pid 用商品名 + 店铺）」去重，
   只保留最新快照；同一次回答里的每次出现都写 ``product_card_answers``，
   保证按历史 answer_id 查询时能还原当时的归属与位置。
   同一批里重复 pid / 重复「商品名 + 店铺」只保留一张卡，位置取该批首次出现。
"""

from __future__ import annotations

import math
import secrets
from typing import Any

from sqlalchemy.orm import Session

from . import models as m
from .timeutil import now_cn

# 文本字段 → 列宽（与 models.ProductCard 保持一致）
TEXT_FIELDS: dict[str, int] = {
    "brand_name": 200,
    "shop_name": 200,
    "sku_id": 64,
    "shop_id": 64,
    "image_url": 512,
    "product_url": 1000,
    "price_label": 32,
    "sales_text": 64,
    "promo_tags": 512,
    "shop_label": 64,
    "sku_detail": 255,
    "coupon_text": 255,
    "widget": 64,
}

CARD_TYPES = ("own", "competitor")


class ProductCardFormatError(ValueError):
    """卡片列表格式异常：整批不写库（可重试 / 需排查解析器）。"""


class ProductCardWriteError(RuntimeError):
    """卡片写库失败：本批 SAVEPOINT 已回滚，数据库没有半批数据。"""


def _text(value: Any, width: int) -> str:
    """列表按「、」拼接；其余转字符串去空白后按列宽截断。"""
    if isinstance(value, (list, tuple)):
        value = "、".join(str(x).strip() for x in value if str(x).strip())
    if value is None:
        return ""
    return str(value).strip()[:width]


def _price(value: Any) -> float:
    if value in (None, ""):
        return 0.0
    try:
        price = float(value)
    except (TypeError, ValueError) as exc:
        raise ProductCardFormatError(f"price 不是数字：{value!r}") from exc
    if not math.isfinite(price) or price < 0:
        raise ProductCardFormatError(f"price 非法：{value!r}")
    return price


def _int(value: Any, default: int, *, minimum: int, field: str) -> int:
    if value in (None, ""):
        return default
    try:
        number = int(value)
    except (TypeError, ValueError) as exc:
        raise ProductCardFormatError(f"{field} 不是整数：{value!r}") from exc
    return max(minimum, number)


def normalize_card(card: Any, index: int = 1) -> dict:
    """把一张原始卡片归一化；格式异常抛 ProductCardFormatError。"""
    if not isinstance(card, dict):
        raise ProductCardFormatError(f"第 {index} 张商品卡不是对象")
    name = card.get("product_name")
    if not isinstance(name, str) or not name.strip():
        raise ProductCardFormatError(f"第 {index} 张商品卡缺少 product_name")
    raw = card.get("raw")
    if raw is not None and not isinstance(raw, dict):
        raise ProductCardFormatError(f"第 {index} 张商品卡的 raw 不是对象")
    card_type = str(card.get("card_type") or "").strip().lower()
    if card_type and card_type not in CARD_TYPES:
        raise ProductCardFormatError(f"第 {index} 张商品卡的 card_type 非法：{card_type}")
    values = {
        "product_name": name.strip()[:300],
        "pid": _text(card.get("pid"), 64),
        "price": _price(card.get("price")),
        "position": _int(card.get("position"), index, minimum=1, field="position"),
        "exposure_count": _int(card.get("exposure_count"), 1, minimum=0,
                               field="exposure_count"),
        "card_type": card_type,
        "raw": dict(raw) if raw else {},
    }
    for field, width in TEXT_FIELDS.items():
        values[field] = _text(card.get(field), width)
    return values


def normalize_cards(cards: Any) -> list[dict]:
    """完整校验整批卡片；任何一张异常都会在写库前抛错。"""
    if cards is None:
        return []
    if not isinstance(cards, (list, tuple)):
        raise ProductCardFormatError("商品卡列表必须是数组")
    return [normalize_card(card, idx) for idx, card in enumerate(cards, start=1)]


def _new_card_id() -> str:
    return f"PC-{int(now_cn().timestamp() * 1000)}{secrets.token_hex(4)}"[:32]


def _new_store_id() -> str:
    return f"ST-{int(now_cn().timestamp() * 1000)}{secrets.token_hex(4)}"[:32]


def linked_answer_ids(db: Session, brand_id: str, *,
                      own_only: bool = False) -> set[str]:
    """品牌下「出现过商品卡」的回答 ID 集合。

    口径（P0-A）：
    - 以 ``product_card_answers`` 出现记录为准；
    - 迁移前/手工写入、没有出现记录的历史卡，回退到 ``product_cards.answer_id``；
    - 绝不只使用卡片实体的最新 ``answer_id``，否则同一商品再次出现在后续回答时，
      早先的回答会被误判为「不含商品卡」。
    """
    appearance = (
        db.query(m.ProductCardAnswer.answer_id)
        .join(m.ProductCard, m.ProductCardAnswer.card_id == m.ProductCard.id)
        .filter(m.ProductCard.brand_id == brand_id)
    )
    direct = db.query(m.ProductCard.answer_id).filter(
        m.ProductCard.brand_id == brand_id,
        m.ProductCard.answer_id.isnot(None),
    )
    if own_only:
        appearance = appearance.filter(m.ProductCard.card_type == "own")
        direct = direct.filter(m.ProductCard.card_type == "own")
    return ({aid for (aid,) in appearance.all() if aid}
            | {aid for (aid,) in direct.all() if aid})


def appeared_card_ids(db: Session, brand_id: str) -> set[str]:
    """品牌下有出现记录（product_card_answers）的卡片实体 ID。"""
    return {
        card_id for (card_id,) in (
            db.query(m.ProductCardAnswer.card_id)
            .join(m.ProductCard, m.ProductCardAnswer.card_id == m.ProductCard.id)
            .filter(m.ProductCard.brand_id == brand_id)
            .all()
        ) if card_id
    }


def _latest_link(db: Session, card_id: str) -> m.ProductCardAnswer | None:
    """该卡片剩余出现记录中最新的那条（按出现时间，其次按 id）。"""
    return (
        db.query(m.ProductCardAnswer)
        .filter(m.ProductCardAnswer.card_id == card_id)
        .order_by(m.ProductCardAnswer.created_at.desc(),
                  m.ProductCardAnswer.id.desc())
        .first()
    )


def _relink_card(db: Session, card: m.ProductCard,
                 latest: m.ProductCardAnswer) -> None:
    """把卡片实体的最新归属回填到剩余出现记录。

    last_seen_at 用出现记录的真实 created_at，不写 now，避免伪造一次新快照；
    updated_at 只表示本次记录调整时间。
    """
    card.answer_id = latest.answer_id
    card.prompt_id = latest.prompt_id
    card.group_id = latest.group_id
    card.position = latest.position
    if latest.created_at:
        card.last_seen_at = latest.created_at
    card.updated_at = now_cn()


def _drop_card_links(db: Session, card_id: str) -> int:
    """显式删除卡片剩余出现记录，不依赖 MySQL ON DELETE CASCADE。"""
    return int(db.query(m.ProductCardAnswer).filter(
        m.ProductCardAnswer.card_id == card_id
    ).delete(synchronize_session=False) or 0)


def _detach_cards(db: Session, card_ids: set[str]) -> dict:
    """处理一批受影响卡片：有剩余出现记录则回填归属，否则删除卡片。"""
    stats = {"removed_links": 0, "kept_cards": 0, "relinked_cards": 0,
             "deleted_cards": 0, "removed_orphan_links": 0, "brand_ids": set()}
    for card_id in sorted(card_ids):
        card = db.get(m.ProductCard, card_id)
        if card is None:
            # 卡片已不存在：清掉残留出现记录，避免 SQLite 孤立行
            stats["removed_orphan_links"] += _drop_card_links(db, card_id)
            continue
        stats["brand_ids"].add(card.brand_id)
        latest = _latest_link(db, card_id)
        if latest is not None:
            _relink_card(db, card, latest)
            stats["kept_cards"] += 1
            stats["relinked_cards"] += 1
        else:
            stats["removed_orphan_links"] += _drop_card_links(db, card_id)
            db.delete(card)
            stats["deleted_cards"] += 1
    db.flush()
    return stats


def detach_answers(db: Session, answer_ids: list[str] | set[str] | tuple) -> dict:
    """回答删除前调用：只删这些回答的出现记录，并修正受影响卡片（P0-D）。

    - 共享卡片：保留实体，回填为剩余出现记录中最新一条的
      ``answer_id / prompt_id / group_id / position``；
    - 只出现在这些回答里的卡片：删除实体；
    - 历史卡（无出现记录、只有 ``answer_id``）：若 ``answer_id`` 在待删集合里，
      没有其他出现记录时删除，避免 MySQL 外键阻塞。

    返回 ``removed_links / kept_cards / relinked_cards / deleted_cards /
    removed_orphan_links / brand_ids``。
    """
    ids = {str(x) for x in (answer_ids or []) if str(x)}
    if not ids:
        return {"removed_links": 0, "kept_cards": 0, "relinked_cards": 0,
                "deleted_cards": 0, "removed_orphan_links": 0,
                "brand_ids": set()}

    # 分批查询/删除，避免批量清理提问时超过数据库占位符上限
    card_ids: set[str] = set()
    removed = 0
    ordered = sorted(ids)
    for start in range(0, len(ordered), 500):
        chunk = ordered[start:start + 500]
        card_ids |= {
            card_id for (card_id,) in (
                db.query(m.ProductCardAnswer.card_id)
                .filter(m.ProductCardAnswer.answer_id.in_(chunk))
                .all()
            ) if card_id
        }
        card_ids |= {
            card_id for (card_id,) in (
                db.query(m.ProductCard.id)
                .filter(m.ProductCard.answer_id.in_(chunk))
                .all()
            ) if card_id
        }
        removed += int(
            db.query(m.ProductCardAnswer)
            .filter(m.ProductCardAnswer.answer_id.in_(chunk))
            .delete(synchronize_session=False) or 0
        )
        db.flush()
    stats = _detach_cards(db, card_ids)
    stats["removed_links"] = removed
    return stats


def detach_prompt(db: Session, prompt_id: str) -> dict:
    """删除提问前调用：清理仍指向该提问、但没有剩余出现记录的商品卡。

    已由 :func:`detach_answers` 处理过的卡片会保留并回填到其它提问；
    本函数兜底处理「只有 prompt_id、没有出现记录」的历史卡，避免
    MySQL 外键阻塞和 SQLite 孤立记录。
    """
    card_ids = {
        card_id for (card_id,) in (
            db.query(m.ProductCard.id)
            .filter(m.ProductCard.prompt_id == prompt_id)
            .all()
        ) if card_id
    }
    return _detach_cards(db, card_ids)


def sync_stores(db: Session, brand_id: str) -> tuple[int, int]:
    """按商品卡刷新店铺曝光聚合（P0-B），返回 (新建数, 更新数)。

    口径与原 MCP 手工商品卡接口一致：
    - 店铺曝光 = 该店铺下所有商品卡的 ``max(exposure_count, 1)`` 之和；
    - 店铺名称为空不生成店铺；
    - 平台取该店铺下卡片最多的平台；
    - 由商品卡自动建出来的店铺（id 前缀 ``ST-``）在无卡片命中时删除，
      手工店铺只把曝光归零。
    """
    cards = db.query(m.ProductCard).filter(
        m.ProductCard.brand_id == brand_id).all()
    exposure: dict[str, int] = {}
    platforms: dict[str, dict[str, int]] = {}
    for c in cards:
        name = (c.shop_name or "").strip()
        if not name:
            continue
        exposure[name] = exposure.get(name, 0) + max(c.exposure_count or 0, 1)
        platforms.setdefault(name, {})
        code = c.platform_code or "doubao"
        platforms[name][code] = platforms[name].get(code, 0) + 1

    stores = {
        s.name: s
        for s in db.query(m.Store).filter(m.Store.brand_id == brand_id).all()
    }
    created = updated = 0
    for name, exp in exposure.items():
        store = stores.get(name)
        if store:
            if (store.exposure_count or 0) != exp:
                store.exposure_count = exp
                updated += 1
            continue
        code = max(platforms.get(name, {"doubao": 0}).items(),
                   key=lambda kv: kv[1])[0]
        db.add(m.Store(
            id=_new_store_id(),
            brand_id=brand_id,
            name=name[:200],
            platform=code,
            exposure_count=exp,
        ))
        created += 1

    # 反向清理：卡片被删/改店铺后，旧店铺不能保留过期曝光，否则 reach_stores 会虚高。
    for name, store in stores.items():
        if name in exposure:
            continue
        if (store.id or "").startswith("ST-"):
            db.delete(store)
            updated += 1
        elif (store.exposure_count or 0) != 0:
            store.exposure_count = 0
            updated += 1
    return created, updated


def _apply_snapshot(row: m.ProductCard, card: dict, *, answer_id: str,
                    prompt_id: str | None, group_id: str | None,
                    now, update_position: bool) -> None:
    """把本次快照合并进卡片实体；空值不覆盖已有非空值。"""
    row.answer_id = answer_id
    if prompt_id:
        row.prompt_id = prompt_id
    if group_id:
        row.group_id = group_id
    if update_position:
        row.position = card["position"]
    row.product_name = card["product_name"]
    # pid 是商品实体身份：首次识别后保持稳定；空值不覆盖，也不因同名+店铺兜底匹配而
    # 把已有 pid 换成另一个商品的 pid。
    if card["pid"] and not row.pid:
        row.pid = card["pid"]
    if card["price"] > 0:
        row.price = card["price"]
    elif not (row.price or 0):
        row.price = 0.0
    for field in TEXT_FIELDS:
        value = card[field]
        if value:  # 空字符串 / 空列表不覆盖旧值
            setattr(row, field, value)
    if card["raw"]:  # 只在本次 raw 非空时替换
        row.raw = card["raw"]
    if card["card_type"]:
        row.card_type = card["card_type"]
    row.last_seen_at = now
    row.updated_at = now


def _write_batch(db: Session, *, brand: m.Brand, rec: m.AnswerRecord,
                 prompt_id: str | None, group_id: str | None,
                 platform: str, normalized: list[dict], source: str,
                 owner_admin_id: int, owner_admin_name: str, stats: dict) -> None:
    existing = db.query(m.ProductCard).filter(
        m.ProductCard.brand_id == brand.id).all()
    by_pid = {
        (c.platform_code, (c.pid or "").strip()): c
        for c in existing if (c.pid or "").strip()
    }
    by_key = {
        (c.platform_code, (c.product_name or "").strip(),
         (c.shop_name or "").strip()): c
        for c in existing
    }
    # 同一回答已经建过的出现记录不再重复写
    linked = {
        card_id for (card_id,) in db.query(m.ProductCardAnswer.card_id)
        .filter(m.ProductCardAnswer.answer_id == rec.id).all()
    }
    now = now_cn()
    touched: set[str] = set()
    for card in normalized:
        pid = card["pid"]
        row = by_pid.get((platform, pid)) if pid else None
        if row is None:
            row = by_key.get((platform, card["product_name"], card["shop_name"]))
        if row is None:
            row = m.ProductCard(
                id=_new_card_id(),
                brand_id=brand.id,
                platform_code=platform,
                product_name=card["product_name"],
                pid=card["pid"],
                price=0.0,
                raw={},
                card_type=card["card_type"] or "own",
                exposure_count=max(0, card["exposure_count"]),
                answer_id=rec.id,
                prompt_id=prompt_id,
                group_id=group_id,
                position=card["position"],
                first_seen_at=now,
                last_seen_at=now,
                created_at=now,
                source=source,
                owner_admin_id=owner_admin_id,
                owner_admin_name=owner_admin_name,
            )
            db.add(row)
            _apply_snapshot(row, card, answer_id=rec.id, prompt_id=prompt_id,
                            group_id=group_id, now=now, update_position=False)
            if pid:
                by_pid[(platform, pid)] = row
            by_key[(platform, card["product_name"], card["shop_name"])] = row
            touched.add(row.id)
            stats["created"] += 1
        else:
            # 同一批里重复 pid / 重复商品名+店铺：只补充字段，不重复计数、不改位置
            duplicate = row.id in touched
            _apply_snapshot(row, card, answer_id=rec.id, prompt_id=prompt_id,
                            group_id=group_id, now=now,
                            update_position=not duplicate)
            if not duplicate:
                touched.add(row.id)
                stats["updated"] += 1
            if not row.first_seen_at:
                row.first_seen_at = now
        if row.id not in linked:
            db.add(m.ProductCardAnswer(
                id=f"PCA-{int(now.timestamp() * 1000)}{secrets.token_hex(4)}"[:32],
                card_id=row.id,
                answer_id=rec.id,
                prompt_id=prompt_id,
                group_id=group_id,
                platform_code=platform,
                position=card["position"],
                # 本次出现的完整快照：按回答采集时间归日展示，后续采集不覆盖。
                # 带 platform 便于历史视图按当天平台聚合，避免商品改名/换平台后归错。
                snapshot={**dict(card), "platform": platform},
                created_at=now,
            ))
            linked.add(row.id)
            stats["linked"] += 1
    stats["total"] = len(touched)


def write_product_cards(
    db: Session,
    *,
    brand: m.Brand,
    prompt: m.Prompt | None,
    rec: m.AnswerRecord,
    platform_code: str,
    cards: Any,
    source: str = "farm",
    owner_admin_id: int = 0,
    owner_admin_name: str = "",
) -> dict:
    """把一组分享页商品卡写入商品卡表，返回写入统计。

    返回值：``{"total", "created", "updated", "linked"}``
    - total：本批去重后的卡片数；
    - created / updated：新建 / 合并的卡片实体数；
    - linked：本次新增的商品卡出现记录数。

    格式异常抛 :class:`ProductCardFormatError`（写库前）；
    写库中途失败抛 :class:`ProductCardWriteError`（SAVEPOINT 已回滚，不会留下半批）。
    调用方决定是否把卡片失败视为非致命（Farm / MCP 均只记录日志，正文照常入库）。
    """
    normalized = normalize_cards(cards)
    stats = {"total": 0, "created": 0, "updated": 0, "linked": 0,
             "stores_created": 0, "stores_updated": 0}
    if not normalized:
        return stats

    platform = (platform_code or "doubao").strip()[:50] or "doubao"
    try:
        if prompt is not None:
            prompt_id = prompt.id or None
            group_id = prompt.group_id or None
        elif rec.prompt_id:
            prompt = db.get(m.Prompt, rec.prompt_id)
            prompt_id = rec.prompt_id or None
            group_id = (prompt.group_id or None) if prompt else None
        else:
            prompt_id = None
            group_id = None

        with db.begin_nested():
            _write_batch(
                db, brand=brand, rec=rec, prompt_id=prompt_id,
                group_id=group_id, platform=platform, normalized=normalized,
                source=source, owner_admin_id=owner_admin_id,
                owner_admin_name=owner_admin_name, stats=stats,
            )
            # 店铺聚合与卡片写入共用同一个 SAVEPOINT：
            # 任意一步失败，卡片和店铺都整批回滚。
            # Session 配置了 autoflush=False，必须先 flush 让 sync_stores 看到新卡。
            db.flush()
            stats["stores_created"], stats["stores_updated"] = sync_stores(
                db, brand.id)
            db.flush()
    except Exception as exc:  # noqa: BLE001 整批回滚，交给调用方决定是否致命
        raise ProductCardWriteError(
            f"product card batch rolled back: {type(exc).__name__}: {exc}") from exc
    return stats


__all__ = [
    "ProductCardFormatError",
    "ProductCardWriteError",
    "appeared_card_ids",
    "detach_answers",
    "detach_prompt",
    "linked_answer_ids",
    "normalize_card",
    "normalize_cards",
    "sync_stores",
    "write_product_cards",
]
