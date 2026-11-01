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
]

INDEXES: list[tuple[str, str, str]] = [
    ("product_cards", "ix_product_cards_prompt_id", "prompt_id"),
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
