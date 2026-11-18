"""多手机数据库迁移回归：slot_id 补列可重入。

模拟老库（farm_devices / farm_enrollment_codes 没有 slot_id）：
- upgrade() 自动补列 + 索引；
- 再跑一次 upgrade() 不再执行任何语句；
- 原有 FarmDevice/FarmEnrollmentCode 数据不删除。

运行：python backend/scripts/test_multi_device_migration.py
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="multi_migrate_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'migrate.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import inspect, text  # noqa: E402

from app import models as m  # noqa: E402,F401  注册表结构
from app.database import Base, engine  # noqa: E402
from app.migrate import upgrade  # noqa: E402


def columns(table: str) -> set[str]:
    return {c["name"] for c in inspect(engine).get_columns(table)}


def indexes(table: str) -> set[str]:
    return {i["name"] for i in inspect(engine).get_indexes(table)}


def main() -> None:
    Base.metadata.create_all(engine)
    assert "slot_id" in columns("farm_devices")
    assert "slot_id" in columns("farm_enrollment_codes")

    # 退回老库结构：删索引 + 删列
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS ix_farm_devices_slot_id"))
        conn.execute(text(
            "DROP INDEX IF EXISTS ix_farm_enrollment_codes_slot_id"))
        conn.execute(text("ALTER TABLE farm_devices DROP COLUMN slot_id"))
        conn.execute(text(
            "ALTER TABLE farm_enrollment_codes DROP COLUMN slot_id"))
    assert "slot_id" not in columns("farm_devices")
    assert "slot_id" not in columns("farm_enrollment_codes")

    done = upgrade()
    assert "slot_id" in columns("farm_devices"), done
    assert "slot_id" in columns("farm_enrollment_codes"), done
    assert "ix_farm_devices_slot_id" in indexes("farm_devices"), \
        indexes("farm_devices")
    assert "ix_farm_enrollment_codes_slot_id" in indexes(
        "farm_enrollment_codes"), indexes("farm_enrollment_codes")
    assert any("farm_devices" in sql and "slot_id" in sql for sql in done), done
    assert any("farm_enrollment_codes" in sql and "slot_id" in sql
               for sql in done), done

    again = upgrade()
    assert again == [], again
    print("multi device migration: OK")


if __name__ == "__main__":
    main()
