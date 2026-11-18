"""回归：回答记录 JSON 导出（公开接口 / 默认今天 / 本地快照链接 / 信源）。"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="records_export_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'records_export.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app import share_snapshot as ss  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.routers import api  # noqa: E402
from app.routers import portal_auth  # noqa: E402
from app.timeutil import now_cn  # noqa: E402
from starlette.requests import Request  # noqa: E402


def _req() -> Request:
    return Request({
        "type": "http", "scheme": "https",
        "server": ("geo.zs-sy.com", 443), "root_path": "",
        "path": "/api/records/export", "query_string": b"", "headers": [],
    })


def main() -> None:
    Base.metadata.create_all(engine)
    ss.SNAPSHOT_ROOT = Path(_TMP) / "snapshots"
    db = SessionLocal()
    try:
        today = now_cn()
        db.add(m.Brand(id="brand-a", brand_name="品牌 A"))
        db.add(m.AnswerRecord(
            id="rec-today", brand_id="brand-a", platform_code="doubao",
            query_str="今天的问题", share_url="https://doubao.com/thread/a",
            answer_text="今天的回答", share_thumb="",
            collected_at=today,
            raw={"share_snapshot_url": "/api/admin/records/rec-today/share-page"},
        ))
        db.add(m.AnswerRecord(
            id="rec-old", brand_id="brand-a", platform_code="kimi",
            query_str="昨天的问题", share_url="https://kimi.com/share/b",
            answer_text="昨天的回答",
            share_thumb="https://cdn.example.com/t.png",
            collected_at=today - timedelta(days=1), raw={},
        ))
        db.add(m.Citation(id=1, answer_id="rec-today", domain="example.com",
                          url="https://example.com/a", title="信源 A", is_own=True))
        db.commit()
        folder = ss.snapshot_dir("rec-today")
        folder.mkdir(parents=True, exist_ok=True)
        (folder / "page.png").write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 100)

        # 公开白名单
        assert "/api/records/export" in portal_auth._PUBLIC_EXACT
        assert any(p.rstrip("/") == "/api/share-snapshots"
                   for p in portal_auth._PUBLIC_PREFIXES)

        # 不带条件 -> 默认今天
        out = api.export_records_json(_req(), brand_id="brand-a", db=db)
        assert out["filters"]["start"] == today.strftime("%Y-%m-%d"), out["filters"]
        assert out["total"] == 1 and out["returned"] == 1, out
        row = out["list"][0]
        assert row["id"] == "rec-today"
        assert row["query"] == "今天的问题"
        assert row["ai_share_url"] == "https://doubao.com/thread/a"
        assert row["local_share_url"] == "https://geo.zs-sy.com/api/share-snapshots/rec-today"
        assert row["screenshot"] == "https://geo.zs-sy.com/api/share-snapshots/rec-today/page.png"
        assert row["answer"] == "今天的回答"
        assert row["citations"] == [{
            "title": "信源 A", "url": "https://example.com/a",
            "domain": "example.com", "is_own": True,
        }]

        # 显式日期范围 -> 包含昨天
        old_day = (today - timedelta(days=1)).strftime("%Y-%m-%d")
        out2 = api.export_records_json(
            _req(), brand_id="brand-a", start=old_day, end=old_day, db=db)
        assert out2["total"] == 1 and out2["list"][0]["id"] == "rec-old", out2
        # 没有本地快照时回退缩略图
        assert out2["list"][0]["local_share_url"] == ""
        assert out2["list"][0]["screenshot"] == "https://cdn.example.com/t.png"

        # range=all（全部时间）不受默认今天限制
        out_all = api.export_records_json(
            _req(), brand_id="brand-a", range_key="all", db=db)
        assert out_all["total"] == 2, out_all
        assert out_all["filters"]["start"] == "" and out_all["filters"]["end"] == ""

        # 分页：size 最多 20；page 从 1 开始
        p1 = api.export_records_json(
            _req(), brand_id="brand-a", range_key="all", page=1, size=1, db=db)
        assert p1["total"] == 2 and p1["pages"] == 2 and p1["returned"] == 1, p1
        assert p1["page"] == 1 and p1["size"] == 1
        assert p1["list"][0]["id"] == "rec-today"
        p2 = api.export_records_json(
            _req(), brand_id="brand-a", range_key="all", page=2, size=1, db=db)
        assert p2["returned"] == 1 and p2["list"][0]["id"] == "rec-old", p2
        clamped = api.export_records_json(
            _req(), brand_id="brand-a", range_key="all", page=0, size=100, db=db)
        assert clamped["page"] == 1 and clamped["size"] == 20, clamped
        assert clamped["returned"] == 2

        # 公开快照页面 / 图片
        html_resp = api.public_share_snapshot("rec-today", db=db)
        assert b"data:image/png;base64," in html_resp.body
        png_resp = api.public_share_snapshot_png("rec-today", db=db)
        assert str(png_resp.path).endswith("page.png")
        print("records export: OK")
    finally:
        db.close()


if __name__ == "__main__":
    main()
