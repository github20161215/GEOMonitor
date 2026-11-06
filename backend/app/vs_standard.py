"""核验标准的读写 helper：按「品牌 + 管理员」各存一条。

后台（admin.py）与 MCP（mcp_api.py）共用同一套取用口径，避免两边理解不一致：
  - 生成 / 评分按「执行人」取标准（后台=当前登录管理员，MCP=令牌所属管理员）
  - 每个管理员在每个品牌下最多一条，没有就是空（不借用别人的）
"""

from __future__ import annotations

from sqlalchemy.orm import Session

from . import models as m


def get_row(db: Session, brand_id: str, admin_id: int):
    return (
        db.query(m.VerificationStandard)
        .filter(
            m.VerificationStandard.brand_id == brand_id,
            m.VerificationStandard.admin_id == int(admin_id or 0),
        )
        .first()
    )


def get_content(db: Session, brand_id: str, admin_id: int) -> str:
    """取某管理员在某品牌下的核验标准；没有则返回空串。"""
    row = get_row(db, brand_id, admin_id)
    return (row.content or "") if row else ""


def upsert(db: Session, brand_id: str, admin_id: int, admin_name: str, content: str):
    row = get_row(db, brand_id, admin_id)
    if row is None:
        row = m.VerificationStandard(
            brand_id=brand_id,
            admin_id=int(admin_id or 0),
            admin_name=admin_name or "",
            content=content or "",
        )
        db.add(row)
    else:
        row.admin_name = admin_name or row.admin_name
        row.content = content or ""
    db.flush()
    return row
