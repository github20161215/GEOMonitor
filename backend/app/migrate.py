"""轻量级可重入迁移：给已有表补列。

项目没有引入 alembic，而 create_all() 只建缺失的表、不给已有表加列，
所以新增字段必须在这里显式声明。每次启动/重算都会跑一遍，已存在的列自动跳过。
"""

from __future__ import annotations

import logging

from sqlalchemy import inspect, text

from .database import engine

log = logging.getLogger(__name__)

# (表名, 列名, MySQL 列定义)
COLUMNS: list[tuple[str, str, str]] = [
    # prompt_groups：补分数/环比/样本数/创建人
    ("prompt_groups", "score", "FLOAT DEFAULT 0"),
    ("prompt_groups", "fluctuation", "FLOAT DEFAULT 0"),
    ("prompt_groups", "sample_count", "INT DEFAULT 0"),
    ("prompt_groups", "creator_id", "VARCHAR(32) DEFAULT ''"),
    ("prompt_groups", "creator_name", "VARCHAR(100) DEFAULT ''"),
    # prompts：补分数/环比/创建人
    ("prompts", "score", "FLOAT DEFAULT 0"),
    ("prompts", "fluctuation", "FLOAT DEFAULT 0"),
    ("prompts", "sample_count", "INT DEFAULT 0"),
    ("prompts", "daily_avg_score", "FLOAT DEFAULT 0"),
    ("prompts", "creator_id", "VARCHAR(32) DEFAULT ''"),
    ("prompts", "creator_name", "VARCHAR(100) DEFAULT ''"),
    ("prompts", "platforms", "JSON NULL"),
    # metric_daily：补三类环比
    ("metric_daily", "fluctuation", "FLOAT DEFAULT 0"),
    ("metric_daily", "rank_fluctuation", "FLOAT DEFAULT 0"),
    ("metric_daily", "score_fluctuation", "FLOAT DEFAULT 0"),
    # product_cards：补归属外键与时间窗
    ("product_cards", "prompt_id", "VARCHAR(32) NULL"),
    ("product_cards", "group_id", "VARCHAR(32) NULL"),
    ("product_cards", "first_seen_at", "DATETIME NULL"),
    ("product_cards", "last_seen_at", "DATETIME NULL"),
    # product_cards：MCP 接入（2026-11-03）——写入来源 + 管理员归属
    ("product_cards", "source", "VARCHAR(32) DEFAULT ''"),
    ("product_cards", "owner_admin_id", "INT DEFAULT 0"),
    ("product_cards", "owner_admin_name", "VARCHAR(64) DEFAULT ''"),
    ("product_cards", "updated_at", "DATETIME NULL"),
    # articles：内容管理页新状态体系（2026-10-27 三入口改造）
    ("articles", "article_state", "VARCHAR(32) DEFAULT 'draft'"),
    ("articles", "origin", "VARCHAR(20) DEFAULT 'local'"),
    ("articles", "article_type", "VARCHAR(20) DEFAULT 'normal'"),
    ("articles", "summary", "VARCHAR(500) DEFAULT ''"),
    ("articles", "publish_url", "VARCHAR(1000) DEFAULT ''"),
    ("articles", "generate_error", "VARCHAR(500) DEFAULT ''"),
    ("articles", "profile_id", "VARCHAR(32) DEFAULT ''"),
    ("articles", "query_id", "VARCHAR(32) DEFAULT ''"),
    ("articles", "quality_score", "INT NULL"),
    ("articles", "quality_reason", "VARCHAR(500) DEFAULT ''"),
    # brands：品牌级核验标准（生文注入）
    ("brands", "verification_standard", "TEXT NULL"),
    ("brands", "collect_platforms", "JSON NULL"),
    # answer_records：采集通道元数据（2026-10-28 surface 维度/校准/失败分类）
    ("answer_records", "surface", "VARCHAR(16) DEFAULT ''"),
    ("answer_records", "login_state", "VARCHAR(16) DEFAULT ''"),
    ("answer_records", "profile_id", "VARCHAR(64) DEFAULT ''"),
    ("answer_records", "proxy_id", "VARCHAR(64) DEFAULT ''"),
    ("answer_records", "model_version", "VARCHAR(100) DEFAULT ''"),
    ("answer_records", "region", "VARCHAR(32) DEFAULT ''"),
    ("answer_records", "run_id", "VARCHAR(32) DEFAULT ''"),
    ("answer_records", "parser_version", "VARCHAR(16) DEFAULT ''"),
    ("answer_records", "raw_html_path", "VARCHAR(500) DEFAULT ''"),
    ("answer_records", "screenshot_path", "VARCHAR(500) DEFAULT ''"),
    # answer_records：回答完整性（2026-11-06 DeepSeek 半截回答不再算「当天已采」）
    ("answer_records", "is_complete", "TINYINT(1) DEFAULT 1"),
    # answer_records：品牌评价打标「已判定」标记（2026-10-29 区分判过中性 vs 从未判定）
    ("answer_records", "sentiment_judged", "TINYINT(1) DEFAULT 0"),
    # audit_logs：操作对象名称（2026-10-30 操作日志可读性：显示名称而非雪花 ID）
    ("audit_logs", "target_name", "VARCHAR(300) DEFAULT ''"),
    # collection_runs：每条提问的采集明细（2026-10-30 采集详情弹框）
    ("collection_runs", "details", "JSON NULL"),
    # collect_share_batches：逐 query 结果，重试时只补未完成项（2026-10-30 批次完成闸门）
    ("collect_share_batches", "prompt_results", "JSON NULL"),
    # collect_share_batches：逐 query × 平台状态，用于分享页/桌面端渠道配色
    ("collect_share_batches", "platform_results", "JSON NULL"),
    # ---- MCP / Skill 接入（2026-11-03）：四模块按管理员归属 ----
    ("style_profiles", "owner_admin_id", "INT DEFAULT 0"),
    ("style_profiles", "owner_admin_name", "VARCHAR(64) DEFAULT ''"),
    ("materials", "owner_admin_id", "INT DEFAULT 0"),
    ("materials", "owner_admin_name", "VARCHAR(64) DEFAULT ''"),
    ("articles", "owner_admin_id", "INT DEFAULT 0"),
    ("articles", "owner_admin_name", "VARCHAR(64) DEFAULT ''"),
    ("answer_records", "owner_admin_id", "INT DEFAULT 0"),
    ("answer_records", "owner_admin_name", "VARCHAR(64) DEFAULT ''"),
    # ---- 回答记录分享链接登记（2026-11-03：后台手动补录 AI 分享回答）----
    ("answer_records", "share_url", "VARCHAR(1000) DEFAULT ''"),
    ("answer_records", "share_thumb", "VARCHAR(1000) DEFAULT ''"),
    # ---- 历史快照库补齐（2026-11-03：真实库比模型旧，缺列导致 500）----
    ("brands", "default_gen_platform", "VARCHAR(50) DEFAULT ''"),
    ("sentiment_configs", "provider_code", "VARCHAR(50) DEFAULT ''"),
    ("sentiment_configs", "sen_keys", "JSON NULL"),
    # ---- MCP 令牌明文（2026-11-03：后台点击 Token 直接复制完整令牌）----
    ("mcp_tokens", "token_plain", "VARCHAR(200) DEFAULT ''"),
    # ---- 核验标准归属（2026-11-03：核验标准与令牌/登录管理员绑定，后台展示）----
    ("brands", "verification_owner_admin_id", "INT DEFAULT 0"),
    ("brands", "verification_owner_admin_name", "VARCHAR(64) DEFAULT ''"),
    # ---- 商品卡真实字段（2026-11-03：按抖音 render_ecom_card_widget 结构补齐）----
    ("product_cards", "pid", "VARCHAR(64) DEFAULT ''"),
    ("product_cards", "sku_id", "VARCHAR(64) DEFAULT ''"),
    ("product_cards", "shop_id", "VARCHAR(64) DEFAULT ''"),
    ("product_cards", "image_url", "VARCHAR(512) DEFAULT ''"),
    ("product_cards", "price_label", "VARCHAR(32) DEFAULT ''"),
    ("product_cards", "sales_text", "VARCHAR(64) DEFAULT ''"),
    ("product_cards", "promo_tags", "VARCHAR(512) DEFAULT ''"),
    ("product_cards", "shop_label", "VARCHAR(64) DEFAULT ''"),
    ("product_cards", "sku_detail", "VARCHAR(255) DEFAULT ''"),
    ("product_cards", "coupon_text", "VARCHAR(255) DEFAULT ''"),
    ("product_cards", "widget", "VARCHAR(64) DEFAULT ''"),
    # ---- 提及判定依据拆分（2026-11-05：正负面情况与准确性情况分开存）----
    ("answer_mentions", "accuracy_evidence", "TEXT NULL"),
    # ---- 提问类别 + 正面率按记录得分（2026-11-06：档位制/字数加权分类标准）----
    ("prompts", "category", "VARCHAR(20) DEFAULT ''"),
    ("answer_records", "sentiment_score", "FLOAT NULL"),
]

INDEXES: list[tuple[str, str, str]] = [
    ("product_cards", "ix_product_cards_prompt_id", "prompt_id"),
    # 归属过滤常用：按管理员查自己名下的风格画像/素材/文章/回答
    ("style_profiles", "ix_style_profiles_owner", "owner_admin_id"),
    ("materials", "ix_materials_owner", "owner_admin_id"),
    ("articles", "ix_articles_owner", "owner_admin_id"),
    ("answer_records", "ix_answer_records_owner", "owner_admin_id"),
    # 商品卡：按管理员过滤自己的快照
    ("product_cards", "ix_product_cards_owner", "owner_admin_id"),
    ("product_cards", "ix_product_cards_group_id", "group_id"),
    # 商品卡：按平台商品 ID 追踪同一商品在不同会话/时间的卡位
    ("product_cards", "ix_product_cards_pid", "pid"),
    ("product_cards", "ix_product_cards_shop_id", "shop_id"),
]


def _existing_columns(conn, table: str) -> set[str]:
    insp = inspect(conn)
    if table not in insp.get_table_names():
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _existing_indexes(conn, table: str) -> set[str]:
    insp = inspect(conn)
    if table not in insp.get_table_names():
        return set()
    return {i["name"] for i in insp.get_indexes(table)}


def upgrade() -> list[str]:
    """执行迁移，返回实际执行的语句列表（用于日志/幂等验证）。"""
    done: list[str] = []
    with engine.begin() as conn:
        for table, column, ddl in COLUMNS:
            cols = _existing_columns(conn, table)
            if not cols:  # 表不存在，交给 create_all
                continue
            if column in cols:
                continue
            sql = f"ALTER TABLE `{table}` ADD COLUMN `{column}` {ddl}"
            conn.execute(text(sql))
            done.append(sql)
        for table, name, column in INDEXES:
            if name in _existing_indexes(conn, table):
                continue
            cols = _existing_columns(conn, table)
            if column not in cols:
                continue
            if engine.dialect.name == "sqlite":
                # SQLite 不支持 ALTER TABLE ... ADD INDEX（本地/测试用），改走 CREATE INDEX
                sql = f"CREATE INDEX IF NOT EXISTS `{name}` ON `{table}` (`{column}`)"
            else:
                sql = f"ALTER TABLE `{table}` ADD INDEX `{name}` (`{column}`)"
            conn.execute(text(sql))
            done.append(sql)
    if done:
        log.info("schema upgrade: %d 条语句", len(done))
    return done


def upgrade_safely() -> list[str]:
    """迁移失败不阻断服务启动，只记日志。"""
    try:
        return upgrade()
    except Exception as exc:  # noqa: BLE001
        log.warning("schema upgrade skipped: %s", exc)
        return []


def seed_verification_standards() -> int:
    """把历史「品牌级」核验标准搬到 verification_standards（按原归属管理员，未归属给 id=1）。

    幂等：目标表里已有同一 (brand_id, admin_id) 就跳过。必须在 create_all 之后调用。
    """
    from .timeutil import now_cn

    try:
        with engine.begin() as conn:
            insp = inspect(conn)
            tables = insp.get_table_names()
            if "verification_standards" not in tables or "brands" not in tables:
                return 0
            brand_cols = {c["name"] for c in insp.get_columns("brands")}
            if "verification_standard" not in brand_cols:
                return 0
            ts = now_cn().replace(tzinfo=None)
            sql = text(
                """
                INSERT INTO verification_standards
                    (brand_id, admin_id, admin_name, content, created_at, updated_at)
                SELECT b.id,
                       CASE WHEN COALESCE(b.verification_owner_admin_id, 0) = 0
                            THEN 1 ELSE b.verification_owner_admin_id END,
                       CASE WHEN COALESCE(b.verification_owner_admin_name, '') = ''
                            THEN 'admin' ELSE b.verification_owner_admin_name END,
                       b.verification_standard, :ts, :ts
                FROM brands b
                WHERE b.verification_standard IS NOT NULL
                  AND TRIM(b.verification_standard) <> ''
                  AND b.deleted_at IS NULL
                  AND NOT EXISTS (
                      SELECT 1 FROM verification_standards v
                      WHERE v.brand_id = b.id
                        AND v.admin_id = CASE WHEN COALESCE(b.verification_owner_admin_id, 0) = 0
                                              THEN 1 ELSE b.verification_owner_admin_id END
                  )
                """
            )
            result = conn.execute(sql, {"ts": ts})
            moved = result.rowcount or 0
            if moved:
                log.info("verification_standards 迁移 %d 条品牌级核验标准", moved)
            return moved
    except Exception as exc:  # noqa: BLE001
        log.warning("verification_standards 迁移跳过: %s", exc)
        return 0
