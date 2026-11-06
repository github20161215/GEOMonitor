"""命令行生成 MCP 令牌（无浏览器/自动化部署时用）。

用法（在项目根目录）：
    python scripts/mint_mcp_token.py --username admin --days 30 --name "WorkBuddy 本机"

会读取 backend/.env 的 DATABASE_URL（没有则用默认值），在 mcp_tokens 表插入一条记录，
并打印**一次性**明文令牌。也可直接用后台「MCP 接入」页生成。

参数：
    --username  归属管理员用户名，默认 admin
    --days      有效期天数，0 表示永久，默认 30
    --name      令牌备注名
"""

from __future__ import annotations

import argparse
import hashlib
import secrets
import sys
import uuid
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from app.database import Base, SessionLocal, engine  # noqa: E402
from app import models as m  # noqa: E402
from app.routers.auth_admin import ensure_super_admin  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _hash(raw: str) -> str:
    return hashlib.sha256(f"answerbit-mcp:{raw}".encode("utf-8")).hexdigest()


def main() -> int:
    ap = argparse.ArgumentParser(description="生成 AnswerBit MCP 令牌")
    ap.add_argument("--username", default="admin")
    ap.add_argument("--days", type=int, default=30, help="0 = 永不过期")
    ap.add_argument("--name", default="CLI 生成")
    args = ap.parse_args()

    Base.metadata.create_all(engine)
    db = SessionLocal()
    try:
        ensure_super_admin(db)  # 空库时种入 admin/admin，与正常启动一致
        admin = db.query(m.AdminUser).filter(m.AdminUser.username == args.username).first()
        if not admin:
            print(f"[错误] 管理员不存在：{args.username}")
            return 1
        if not admin.enabled:
            print(f"[错误] 管理员已停用：{args.username}")
            return 1
        raw = "abmcp_" + secrets.token_urlsafe(32)
        tok = m.McpToken(
            id=str(int(now_cn().timestamp() * 1_000_000)) + f"{uuid.uuid4().int % 1000:03d}",
            admin_id=admin.id,
            admin_name=admin.username,
            name=(args.name or "").strip()[:128],
            token_hash=_hash(raw),
            token_prefix=raw[:12],
            token_plain=raw,  # 后台列表点击 Token 可直接复制
            expires_at=(now_cn() + timedelta(days=args.days)) if args.days > 0 else None,
            enabled=True,
            created_at=now_cn(),
        )
        db.add(tok)
        db.commit()
        print("=" * 68)
        print("MCP 令牌已生成（明文只显示这一次，请立即保存）")
        print(f"  归属管理员 : {admin.username} (id={admin.id})")
        print(f"  令牌名称   : {tok.name or '未命名'}")
        print(f"  有效期     : {tok.expires_at.isoformat() if tok.expires_at else '永久'}")
        print(f"  令牌       : {raw}")
        print("=" * 68)
        print("填到 MCP 配置：ANSWERBIT_MCP_TOKEN=<上面的令牌>")
        return 0
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
