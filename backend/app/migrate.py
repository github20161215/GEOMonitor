"""轻量级可重入迁移：给已有表补列。

项目没有引入 alembic，而 create_all() 只建缺失的表、不给已有表加列，
所以新增字段必须在这里显式声明。每次启动/重算都会跑一遍，已存在的列自动跳过。
"""

from __future__ import annotations

import json
import logging
import time
import uuid
from datetime import datetime
from urllib.parse import urlparse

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
    # product_card_answers：每次出现时的商品卡快照（按天保留价格/图片等）
    ("product_card_answers", "snapshot", "JSON NULL"),
    # articles：内容管理页新状态体系（2026-10-27 三入口改造）
    ("articles", "article_state", "VARCHAR(32) DEFAULT 'draft'"),
    ("articles", "origin", "VARCHAR(20) DEFAULT 'local'"),
    ("articles", "summary", "VARCHAR(500) DEFAULT ''"),
    ("articles", "video_script", "MEDIUMTEXT NULL"),
    ("articles", "source_path", "VARCHAR(1000) DEFAULT ''"),
    ("articles", "online_url", "VARCHAR(1000) DEFAULT ''"),
    ("articles", "generate_error", "VARCHAR(500) DEFAULT ''"),
    ("articles", "profile_id", "VARCHAR(32) DEFAULT ''"),
    ("articles", "query_id", "VARCHAR(32) DEFAULT ''"),
    ("articles", "quality_score", "INT NULL"),
    ("articles", "quality_reason", "VARCHAR(500) DEFAULT ''"),
    # 内容管理「同步官网」状态（2026-11-25：0=未同步 / 1=已同步）
    ("articles", "site_synced", "TINYINT(1) DEFAULT 0"),
    ("articles", "keywords", "JSON NULL"),
    ("articles", "keyword_tags", "JSON NULL"),
    # brands：品牌级核验标准（生文注入）
    ("brands", "verification_standard", "TEXT NULL"),
    ("brands", "collect_platforms", "JSON NULL"),
    ("brands", "category_id", "INT DEFAULT 0"),
    ("brand_categories", "brand_id", "VARCHAR(32) DEFAULT ''"),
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
    # ---- 后台管理员品牌权限（2026-11-27）：NULL=全部品牌；[]=无；[id...]=指定 ----
    ("admin_users", "brand_ids", "JSON NULL"),
    # ---- MCP / Skill 接入（2026-11-03）：业务数据按管理员归属 ----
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
    # 2026-11-13：商品卡补商品链接 + 完整原始数据（含卡片未展示字段）
    ("product_cards", "product_url", "VARCHAR(1000) DEFAULT ''"),
    ("product_cards", "raw", "JSON NULL"),
    # ---- 正面情况 / 准确改为行级百分率（0~100；NULL = 未判定）----
    ("answer_records", "positive_rate", "DOUBLE NULL"),
    ("answer_records", "accuracy_rate", "DOUBLE NULL"),
    ("answer_records", "ai_judgement", "JSON NULL"),
    # 旧提及级准确性字段保留兼容，并同步升级为 DOUBLE
    ("answer_mentions", "accuracy_rate", "DOUBLE NULL"),
    # ---- 提问类别 + 正面率按记录得分（2026-11-06：档位制/字数加权分类标准）----
    ("prompts", "category", "VARCHAR(20) DEFAULT ''"),
    ("prompts", "classification_id", "INT DEFAULT 0"),
    ("answer_records", "sentiment_score", "FLOAT NULL"),
    # ---- Farm Helper（2026-11-11）：原始采集时间 + processing 租约 token ----
    ("farm_share_events", "captured_at", "DATETIME NULL"),
    ("farm_share_events", "processing_token", "VARCHAR(64) NULL"),
    # ---- Farm Helper（2026-11-11）：同一 job 的 event 级互斥锁 ----
    ("farm_jobs", "processing_event_id", "VARCHAR(32) NULL"),
    ("farm_jobs", "processing_seq", "INT DEFAULT 0"),
    # ---- Helper 扫码一键化（2026-11-12）：设备绑定/环境、任务启动状态 ----
    ("farm_devices", "share_id", "VARCHAR(32) NULL"),
    ("farm_devices", "batch_id", "VARCHAR(32) NULL"),
    ("farm_devices", "model", "VARCHAR(120) DEFAULT ''"),
    ("farm_devices", "android_version", "VARCHAR(32) DEFAULT ''"),
    ("farm_devices", "battery", "INT NULL"),
    ("farm_devices", "screen_on", "TINYINT(1) NULL"),
    ("farm_devices", "network_group", "VARCHAR(64) DEFAULT ''"),
    ("farm_devices", "remark", "VARCHAR(300) DEFAULT ''"),
    ("farm_devices", "environment", "JSON NULL"),
    ("farm_devices", "environment_at", "DATETIME NULL"),
    # 多手机：稳定设备槽位（按 ADB 串号派生，重绑不变）
    ("farm_devices", "slot_id", "VARCHAR(200) DEFAULT ''"),
    ("farm_enrollment_codes", "slot_id", "VARCHAR(200) DEFAULT ''"),
    ("farm_jobs", "start_requested_at", "DATETIME NULL"),
    ("farm_jobs", "started_at", "DATETIME NULL"),
    ("farm_jobs", "attempt_count", "INT DEFAULT 0"),
    ("farm_jobs", "error_code", "VARCHAR(64) DEFAULT ''"),
    ("farm_jobs", "error_message", "VARCHAR(500) DEFAULT ''"),
]

INDEXES: list[tuple[str, str, str]] = [
    ("farm_devices", "ix_farm_devices_share_id", "share_id"),
    ("farm_devices", "ix_farm_devices_batch_id", "batch_id"),
    ("farm_devices", "ix_farm_devices_slot_id", "slot_id"),
    ("farm_enrollment_codes", "ix_farm_enrollment_codes_slot_id", "slot_id"),
    ("product_cards", "ix_product_cards_prompt_id", "prompt_id"),
    # 归属过滤常用：按管理员查自己名下的风格画像/素材/文章/回答
    ("style_profiles", "ix_style_profiles_owner", "owner_admin_id"),
    ("materials", "ix_materials_owner", "owner_admin_id"),
    ("articles", "ix_articles_owner", "owner_admin_id"),
    ("answer_records", "ix_answer_records_owner", "owner_admin_id"),
    ("prompts", "ix_prompts_classification_id", "classification_id"),
    ("brand_categories", "ix_brand_categories_brand_id", "brand_id"),
    ("brands", "ix_brands_category_id", "category_id"),
    # 商品卡：按管理员过滤自己的快照
    ("product_cards", "ix_product_cards_owner", "owner_admin_id"),
    ("product_cards", "ix_product_cards_group_id", "group_id"),
    # 商品卡：按平台商品 ID 追踪同一商品在不同会话/时间的卡位
    ("product_cards", "ix_product_cards_pid", "pid"),
    ("product_cards", "ix_product_cards_shop_id", "shop_id"),
]

COLUMN_TYPE_CHANGES: list[tuple[str, str, str]] = [
    # 旧版本曾把提及级准确性建成 DECIMAL(5,2)；统一升级为 DOUBLE。
    ("answer_mentions", "accuracy_rate", "DOUBLE NULL"),
]


def _existing_columns(conn, table: str) -> set[str]:
    insp = inspect(conn)
    if table not in insp.get_table_names():
        return set()
    return {c["name"] for c in insp.get_columns(table)}


def _existing_column_type(conn, table: str, column: str) -> str:
    insp = inspect(conn)
    if table not in insp.get_table_names():
        return ""
    for item in insp.get_columns(table):
        if item["name"] == column:
            return str(item["type"]).lower()
    return ""


def _existing_indexes(conn, table: str) -> set[str]:
    insp = inspect(conn)
    if table not in insp.get_table_names():
        return set()
    return {i["name"] for i in insp.get_indexes(table)}


def _migrate_brand_category_scope(conn) -> list[str]:
    """Backfill brand ownership and replace the old team/name unique index."""
    done: list[str] = []
    tables = set(inspect(conn).get_table_names())
    if "brand_categories" not in tables or "brands" not in tables:
        return done
    cols = _existing_columns(conn, "brand_categories")
    if "brand_id" not in cols:
        return done

    rows = conn.execute(text(
        "SELECT id, team_id FROM brand_categories "
        "WHERE brand_id IS NULL OR brand_id = ''"
    )).mappings().all()
    for row in rows:
        brand_id = conn.execute(text(
            "SELECT id FROM brands "
            "WHERE team_id = :team_id AND deleted_at IS NULL "
            "ORDER BY created_at ASC LIMIT 1"
        ), {"team_id": row["team_id"] or ""}).scalar()
        if not brand_id:
            continue
        conn.execute(text(
            "UPDATE brand_categories SET brand_id = :brand_id WHERE id = :id"
        ), {"brand_id": brand_id, "id": row["id"]})
        done.append(f"brand_categories#{row['id']} -> brand {brand_id}")

    if engine.dialect.name == "mysql":
        indexes = _existing_indexes(conn, "brand_categories")
        if "uq_brand_category_team_name" in indexes:
            sql = "ALTER TABLE `brand_categories` DROP INDEX `uq_brand_category_team_name`"
            conn.execute(text(sql))
            done.append(sql)
        if "uq_brand_category_brand_name" not in indexes:
            sql = (
                "ALTER TABLE `brand_categories` "
                "ADD UNIQUE INDEX `uq_brand_category_brand_name` (`brand_id`, `name`)"
            )
            conn.execute(text(sql))
            done.append(sql)
    return done


def _migrate_farm_tables(conn) -> list[str]:
    """Farm / Android Helper 新表（幂等：表已存在则跳过）。"""
    from . import models as m

    done: list[str] = []
    existing = set(inspect(conn).get_table_names())
    # 全新库还没建 prompts / collect_share_batches 时，farm_jobs 的 FK 无法创建；
    # 交给紧随其后的 Base.metadata.create_all() 按依赖顺序建全部表。
    if not {"prompts", "collect_share_batches", "collect_shares"} <= existing:
        return done
    for table in (m.FarmDevice.__table__, m.FarmHostToken.__table__,
                  m.FarmJob.__table__, m.FarmShareEvent.__table__,
                  m.FarmEnrollmentCode.__table__):
        if table.name in existing:
            continue
        table.create(bind=conn, checkfirst=True)
        done.append(f"CREATE TABLE `{table.name}`")
    return done


FARM_JOB_UNIQUE_NAME = "uq_farm_jobs_batch_prompt_platform"


def _migrate_farm_job_unique(conn) -> list[str]:
    """farm_jobs UNIQUE(batch_id, prompt_id, platform_code)。

    先检查 NULL/空值和重复 tuple；有冲突时只输出明确冲突并跳过
    唯一索引，不删除/修改历史数据。MySQL/SQLite 均可重复执行。
    """
    done: list[str] = []
    if "farm_jobs" not in set(inspect(conn).get_table_names()):
        return done
    cols = _existing_columns(conn, "farm_jobs")
    if not {"batch_id", "prompt_id", "platform_code"} <= cols:
        return done

    conflicts: list[str] = []
    dirty = conn.execute(text(
        "SELECT id, batch_id, prompt_id, platform_code FROM farm_jobs "
        "WHERE batch_id IS NULL OR batch_id = '' "
        "OR prompt_id IS NULL OR prompt_id = '' "
        "OR platform_code IS NULL OR platform_code = ''"
    )).mappings().all()
    if dirty:
        conflicts.append(f"null_or_empty={len(dirty)} rows=" +
                         str([dict(r) for r in dirty[:10]]))
    dups = conn.execute(text(
        "SELECT batch_id, prompt_id, platform_code, COUNT(*) AS cnt "
        "FROM farm_jobs GROUP BY batch_id, prompt_id, platform_code "
        "HAVING COUNT(*) > 1"
    )).mappings().all()
    if dups:
        conflicts.append(f"duplicates={len(dups)} groups=" +
                         str([dict(r) for r in dups[:10]]))
    if conflicts:
        message = "SKIP UNIQUE farm_jobs(batch_id,prompt_id,platform_code): " + \
                  "; ".join(conflicts)
        log.error("%s", message)
        return [message]

    unique_names = {
        c.get("name") for c in inspect(conn).get_unique_constraints("farm_jobs")
    }
    has_unique = (FARM_JOB_UNIQUE_NAME in unique_names
                  or FARM_JOB_UNIQUE_NAME in _existing_indexes(conn, "farm_jobs"))
    if engine.dialect.name == "mysql":
        col_info = {c["name"]: c for c in inspect(conn).get_columns("farm_jobs")}
        for name, ddl in (
            ("batch_id", "VARCHAR(32) NOT NULL"),
            ("prompt_id", "VARCHAR(32) NOT NULL"),
            ("platform_code", "VARCHAR(50) NOT NULL"),
        ):
            if col_info.get(name, {}).get("nullable", True):
                sql = f"ALTER TABLE `farm_jobs` MODIFY COLUMN `{name}` {ddl}"
                conn.execute(text(sql))
                done.append(sql)
        if not has_unique:
            sql = (f"ALTER TABLE `farm_jobs` ADD UNIQUE INDEX "
                   f"`{FARM_JOB_UNIQUE_NAME}` "
                   f"(`batch_id`, `prompt_id`, `platform_code`)")
            conn.execute(text(sql))
            done.append(sql)
    else:
        if not has_unique:
            sql = (f"CREATE UNIQUE INDEX IF NOT EXISTS `{FARM_JOB_UNIQUE_NAME}` "
                   f"ON `farm_jobs` (`batch_id`, `prompt_id`, `platform_code`)")
            conn.execute(text(sql))
            done.append(sql)
    return done


def _migrate_product_card_tables(conn) -> list[str]:
    """商品卡×回答出现表：老库补建，幂等。"""
    from . import models as m

    done: list[str] = []
    existing = set(inspect(conn).get_table_names())
    if "product_cards" not in existing:
        return done
    if "product_card_answers" not in existing:
        m.ProductCardAnswer.__table__.create(bind=conn, checkfirst=True)
        done.append("CREATE TABLE `product_card_answers`")
    return done


def _ensure_baidu_ai_platform(conn) -> list[str]:
    """内置平台目录补「百度AI+」（幂等；只加平台行，不自动启用任何品牌）。

    生产库的平台目录不是每次启动都重新 seed，新增内置平台必须在迁移里补行，
    否则后台 AI 采集设置里看不到它。
    """
    tables = inspect(conn).get_table_names()
    if "platforms" not in tables:
        return []
    hit = conn.execute(
        text("SELECT 1 FROM platforms WHERE code = :code"),
        {"code": "baidu_ai"},
    ).first()
    if hit:
        return []
    conn.execute(
        text(
            "INSERT INTO platforms "
            "(code, name, market_group, enabled, capabilities) "
            "VALUES (:code, :name, :group, 1, :caps)"
        ),
        {
            "code": "baidu_ai",
            "name": "百度AI+",
            "group": "domestic",
            "caps": json.dumps(
                {"web_search": True, "citation": True, "product_card": False},
                ensure_ascii=False,
            ),
        },
    )
    return ["INSERT platforms baidu_ai"]


def _rename_article_column(conn, old: str, new: str) -> str:
    if engine.dialect.name == "mysql":
        sql = (f"ALTER TABLE articles CHANGE COLUMN `{old}` `{new}` "
               "VARCHAR(1000) DEFAULT ''")
    else:
        sql = f"ALTER TABLE articles RENAME COLUMN `{old}` TO `{new}`"
    conn.execute(text(sql))
    return sql


def _rename_article_url_columns(conn) -> list[str]:
    """文章 URL 字段最终命名（2026-11-30）：publish_url/upload_url → online_url
    （服务器文件链接）；source_url → source_path（本地原始文件路径）。

    兼容多种线上状态：老库（publish_url）、上午过渡库（upload_url/source_path）、
    下午过渡库（online_url/source_url）、最终列（online_url/source_path）。幂等。
    """
    cols = _existing_columns(conn, "articles")
    if not cols:
        return []
    done: list[str] = []
    if "online_url" not in cols:
        src = "publish_url" if "publish_url" in cols else (
            "upload_url" if "upload_url" in cols else "")
        if src:
            done.append(_rename_article_column(conn, src, "online_url"))
    if "source_path" not in cols and "source_url" in cols:
        done.append(_rename_article_column(conn, "source_url", "source_path"))
    cols = _existing_columns(conn, "articles")
    # 极端情况：两套过渡列都有值（多次部分迁移并存）——并入最终列后清空过渡列
    if "online_url" in cols:
        for legacy in ("publish_url", "upload_url"):
            if legacy not in cols:
                continue
            moved = conn.execute(text(
                f"UPDATE articles SET online_url = `{legacy}` "
                f"WHERE (online_url IS NULL OR online_url = '') "
                f"AND `{legacy}` IS NOT NULL AND `{legacy}` <> ''"
            )).rowcount
            if moved:
                done.append(f"merge articles.{legacy} → online_url # {moved} 行")
            conn.execute(text(f"UPDATE articles SET `{legacy}` = ''"))
    if "source_path" in cols and "source_url" in cols:
        moved = conn.execute(text(
            "UPDATE articles SET source_path = source_url "
            "WHERE (source_path IS NULL OR source_path = '') "
            "AND source_url IS NOT NULL AND source_url <> ''"
        )).rowcount
        if moved:
            done.append(f"merge articles.source_url → source_path # {moved} 行")
        conn.execute(text("UPDATE articles SET source_url = ''"))
    return done


def _migrate_article_publish_links(conn) -> list[str]:
    """把文章级历史发布链接迁移到「关联链接」，本地路径转入 source_path。

    - http(s) URL：为文章建一条 article_links（同 URL 去重），平台按品牌官网域名/
      域名关键词识别，同步补进 published_platforms，然后清空 online_url；
    - 非 http 的本地路径：转入 source_path（已有值则保留），清空 online_url。
    幂等：迁移完成后 online_url 为空，重复启动不会再处理。
    """
    tables = set(inspect(conn).get_table_names())
    if "articles" not in tables:
        return []
    cols = _existing_columns(conn, "articles")
    need = {"id", "brand_id", "online_url", "source_path", "published_platforms"}
    if not need.issubset(cols):
        return []
    # 极老库可能还没有 article_links：借 ORM 建表（不影响正常库）
    from . import models as m

    m.ArticleLink.__table__.create(bind=conn, checkfirst=True)
    from .platforms import LINK_PLATFORMS

    brand_hosts: dict[str, set[str]] = {}
    if "brands" in tables:
        for bid, website in conn.execute(text("SELECT id, website FROM brands")):
            vals = website
            if isinstance(vals, str):
                try:
                    vals = json.loads(vals)
                except Exception:  # noqa: BLE001
                    vals = [vals] if vals.strip() else []
            if not isinstance(vals, list):
                vals = [vals] if vals else []
            hosts = set()
            for w in vals:
                h = (urlparse(str(w or "")).hostname or "").lower()
                if h.startswith("www."):
                    h = h[4:]
                if h:
                    hosts.add(h)
            brand_hosts[str(bid)] = hosts

    def detect(url: str, brand_id: str) -> tuple[str, str]:
        low = (url or "").lower()
        host = (urlparse(url).hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if host and host in brand_hosts.get(str(brand_id), set()):
            return "guanwang", "官网"
        for h, code, name in LINK_PLATFORMS:
            if h in low:
                return code, name
        return "other", "其他平台"

    rows = conn.execute(text(
        "SELECT id, brand_id, online_url, source_path, published_platforms "
        "FROM articles WHERE online_url IS NOT NULL AND online_url <> ''"
    )).fetchall()
    moved_links = moved_paths = 0
    used_link_ids: set[str] = set()
    for aid, bid, url_raw, source_path, plats_raw in rows:
        url = str(url_raw or "").strip()
        if not url:
            continue
        if url.lower().startswith(("http://", "https://")):
            existing = {
                str(r[0] or "").strip().rstrip("/")
                for r in conn.execute(
                    text("SELECT url FROM article_links WHERE article_id = :aid"),
                    {"aid": aid})
            }
            if url.rstrip("/") not in existing:
                plats = plats_raw
                if isinstance(plats, str):
                    try:
                        plats = json.loads(plats)
                    except Exception:  # noqa: BLE001
                        plats = []
                if not isinstance(plats, list):
                    plats = []
                labels = [str(x).strip() for x in plats
                          if str(x).strip() and str(x).strip() not in ("其他平台", "其他")]
                code, name = detect(url, bid)
                if len(set(labels)) == 1:
                    name = labels[0]
                while True:
                    lid = (str(int(time.time() * 1_000_000))
                           + f"{uuid.uuid4().int % 10000:04d}")
                    if lid not in used_link_ids:
                        used_link_ids.add(lid)
                        break
                conn.execute(text(
                    "INSERT INTO article_links "
                    "(id, brand_id, article_id, platform, platform_name, url, "
                    " status, brand_mention, check_count, created_at) "
                    "VALUES (:id, :bid, :aid, :code, :name, :url, "
                    "        'pending', 0, 0, :now)"
                ), {"id": lid, "bid": bid, "aid": aid, "code": code,
                    "name": name, "url": url, "now": datetime.now()})
                moved_links += 1
                if name not in plats:
                    plats = [*plats, name]
                    conn.execute(text(
                        "UPDATE articles SET published_platforms = :p WHERE id = :aid"
                    ), {"p": json.dumps(plats, ensure_ascii=False), "aid": aid})
            conn.execute(text("UPDATE articles SET online_url = '' WHERE id = :aid"),
                         {"aid": aid})
        else:
            if not str(source_path or "").strip():
                conn.execute(text(
                    "UPDATE articles SET source_path = :sp, online_url = '' "
                    "WHERE id = :aid"
                ), {"sp": url, "aid": aid})
            else:
                conn.execute(text("UPDATE articles SET online_url = '' WHERE id = :aid"),
                             {"aid": aid})
            moved_paths += 1
    if moved_links or moved_paths:
        return [
            "migrate articles.publish_url → 关联链接 "
            f"{moved_links} 条 / source_path {moved_paths} 条"
        ]
    return []


def upgrade() -> list[str]:
    """执行迁移，返回实际执行的语句列表（用于日志/幂等验证）。"""
    done: list[str] = []
    added: set[tuple[str, str]] = set()
    with engine.begin() as conn:
        done.extend(_migrate_farm_tables(conn))
        done.extend(_migrate_product_card_tables(conn))
        done.extend(_ensure_baidu_ai_platform(conn))
        done.extend(_rename_article_url_columns(conn))
        for table, column, ddl in COLUMNS:
            cols = _existing_columns(conn, table)
            if not cols:  # 表不存在，交给 create_all
                continue
            if column in cols:
                continue
            sql = f"ALTER TABLE `{table}` ADD COLUMN `{column}` {ddl}"
            conn.execute(text(sql))
            done.append(sql)
            added.add((table, column))

        # 2026-11-30 文章级发布链接迁到「关联链接」；本地路径转入 source_path
        done.extend(_migrate_article_publish_links(conn))

        # 2026-11-27 内容管理下线文章「类型」（常规/宣传文章）：删除历史列
        if "article_type" in _existing_columns(conn, "articles"):
            sql = "ALTER TABLE articles DROP COLUMN article_type"
            conn.execute(text(sql))
            done.append(sql)

        # 2026-11-27 内容管理状态精简：下线「已调整 / 生成失败」，历史文章统一并回「草稿」
        if "article_state" in _existing_columns(conn, "articles"):
            sql = (
                "UPDATE articles SET article_state = 'draft' "
                "WHERE article_state IN ('adjusted', 'failed')"
            )
            moved = conn.execute(text(sql)).rowcount
            if moved:
                done.append(f"{sql}  # {moved} 行")

        if engine.dialect.name == "mysql":
            for table, column, ddl in COLUMN_TYPE_CHANGES:
                current = _existing_column_type(conn, table, column)
                if not current or "double" in current:
                    continue
                sql = f"ALTER TABLE `{table}` MODIFY COLUMN `{column}` {ddl}"
                conn.execute(text(sql))
                done.append(sql)

        if ("answer_records", "positive_rate") in added:
            sql = (
                "UPDATE answer_records SET positive_rate = sentiment_score "
                "WHERE positive_rate IS NULL AND sentiment_score IS NOT NULL"
            )
            conn.execute(text(sql))
            done.append(sql)
        if ("answer_records", "accuracy_rate") in added:
            sql = (
                "UPDATE answer_records SET accuracy_rate = ("
                "SELECT am.accuracy_rate FROM answer_mentions am "
                "WHERE am.answer_id = answer_records.id AND am.is_target = 1 "
                "ORDER BY am.id DESC LIMIT 1"
                ") WHERE accuracy_rate IS NULL AND EXISTS ("
                "SELECT 1 FROM answer_mentions am "
                "WHERE am.answer_id = answer_records.id AND am.is_target = 1 "
                "AND am.accuracy_rate IS NOT NULL)"
            )
            conn.execute(text(sql))
            done.append(sql)
        done.extend(_migrate_brand_category_scope(conn))
        done.extend(_migrate_farm_job_unique(conn))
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
