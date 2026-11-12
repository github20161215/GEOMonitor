"""SQLite 迁移回归：farm_jobs UNIQUE(batch_id,prompt_id,platform_code)。

覆盖：
- 旧表缺唯一索引时 upgrade() 自动补建，第二次 upgrade() 为 0 条；
- 有重复 tuple 时输出明确 SKIP 冲突，不删除数据、不建索引；
- 有 NULL/空值时输出明确 SKIP 冲突；
- 清理冲突后可重新建索引。

运行：python backend/scripts/test_farm_job_unique_migration.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

_TMP = tempfile.mkdtemp(prefix="farm_job_unique_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'unique.db').as_posix()}"

from sqlalchemy import inspect, text  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models as m  # noqa: E402
from app.database import engine  # noqa: E402
from app.migrate import FARM_JOB_UNIQUE_NAME, upgrade  # noqa: E402

Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)


def _has_unique() -> bool:
    indexes = {i["name"] for i in inspect(engine).get_indexes("farm_jobs")}
    uniques = {c.get("name") for c in inspect(engine).get_unique_constraints("farm_jobs")}
    return FARM_JOB_UNIQUE_NAME in indexes or FARM_JOB_UNIQUE_NAME in uniques


def _drop_index() -> None:
    with engine.begin() as conn:
        conn.execute(text(f'DROP INDEX IF EXISTS "{FARM_JOB_UNIQUE_NAME}"'))


def _job(job_id: str, batch: str, prompt: str, platform: str = "deepseek") -> m.FarmJob:
    return m.FarmJob(
        id=job_id, batch_id=batch, prompt_id=prompt, platform_code=platform,
        device_id=None, state="active", created_at=None,
    )


def main() -> None:
    # 模拟旧库：只有 prompts / collect_share_batches / farm_jobs（无唯一约束、无新列）
    with engine.begin() as conn:
        conn.execute(text("CREATE TABLE prompts (id VARCHAR(32) PRIMARY KEY)"))
        conn.execute(text("CREATE TABLE collect_share_batches (id VARCHAR(32) PRIMARY KEY)"))
        conn.execute(text(
            "CREATE TABLE farm_jobs ("
            "id VARCHAR(64) PRIMARY KEY, "
            "batch_id VARCHAR(32) NOT NULL, "
            "prompt_id VARCHAR(32) NOT NULL, "
            "platform_code VARCHAR(50) NOT NULL DEFAULT 'deepseek', "
            "device_id VARCHAR(64), state VARCHAR(20) DEFAULT 'active', "
            "lease_until DATETIME, answer_id VARCHAR(32), "
            "created_at DATETIME, finished_at DATETIME)"
        ))
    assert not _has_unique()

    first = upgrade()
    assert _has_unique(), first
    assert upgrade() == []

    # 重复 tuple：明确冲突，不建索引，不删除数据
    _drop_index()
    with Session() as db:
        db.add_all([
            _job("dup-1", "batch-dup", "prompt-dup"),
            _job("dup-2", "batch-dup", "prompt-dup"),
        ])
        db.commit()
    result = upgrade()
    joined = "\n".join(result)
    assert "SKIP UNIQUE" in joined and "duplicates=" in joined, result
    assert not _has_unique(), result
    with Session() as db:
        assert db.query(m.FarmJob).count() == 2

    with Session() as db:
        db.query(m.FarmJob).delete()
        db.commit()
    result = upgrade()
    assert _has_unique(), result
    assert upgrade() == []

    # NULL/空值：明确冲突
    _drop_index()
    with Session() as db:
        db.add(_job("null-1", "", "prompt-null"))
        db.commit()
    result = upgrade()
    joined = "\n".join(result)
    assert "SKIP UNIQUE" in joined and "null_or_empty=" in joined, result
    assert not _has_unique(), result

    with Session() as db:
        db.query(m.FarmJob).delete()
        db.commit()
    result = upgrade()
    assert _has_unique(), result
    assert upgrade() == []

    print("farm job unique migration: OK")


if __name__ == "__main__":
    main()
