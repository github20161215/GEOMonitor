"""回归：分享页本地复刻（快照落盘 + raw 状态 + 本地快照页面 + 重试节流）。"""
from __future__ import annotations

import os
import sys
import tempfile
import time
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="share_snapshot_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'share_snapshot.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app import share_snapshot as ss  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _fake_capture(url, out_path, **kw):
    Path(out_path).parent.mkdir(parents=True, exist_ok=True)
    Path(out_path).write_bytes(b"\x89PNG\r\n\x1a\n" + b"x" * 5000)
    hp = kw.get("html_path")
    if hp:
        Path(hp).write_text("<html><body>复刻页面</body></html>", encoding="utf-8")
    return {"ok": True, "text_len": 600, "reason": ""}


def _fail_capture(url, out_path, **kw):
    return {"ok": False, "text_len": 3, "reason": "页面拦截"}


def main() -> None:
    Base.metadata.create_all(engine)
    ss.SNAPSHOT_ROOT = Path(_TMP) / "snapshots"
    ss.capture = _fake_capture
    db = SessionLocal()
    try:
        db.add(m.Brand(id="brand-a", brand_name="品牌 A"))
        db.add(m.AnswerRecord(
            id="rec-a", brand_id="brand-a", platform_code="doubao",
            query_str="测试提问", share_url="https://example.com/share/a",
            answer_text="", collected_at=now_cn(), raw={"keep": "me"},
        ))
        db.add(m.AnswerRecord(
            id="rec-b", brand_id="brand-a", platform_code="kimi",
            query_str="失败记录", share_url="https://example.com/share/b",
            answer_text="", collected_at=now_cn(), raw={},
        ))
        db.commit()

        ss._process("rec-a")
        db.expire_all()
        rec = db.get(m.AnswerRecord, "rec-a")
        raw = rec.raw
        assert raw["share_snapshot_status"] == "ok", raw
        assert raw["share_snapshot_url"] == "/api/admin/records/rec-a/share-page", raw
        assert raw["keep"] == "me", raw  # 其它 raw 字段不能被覆盖
        folder = ss.snapshot_dir("rec-a")
        assert (folder / "page.png").is_file()
        assert (folder / "page.html").read_text(encoding="utf-8").startswith("<html>")
        assert (folder / "meta.json").is_file()
        assert ss._eligible(rec, time.time()) is False

        ss.capture = _fail_capture
        ss._process("rec-b")
        db.expire_all()
        rec_b = db.get(m.AnswerRecord, "rec-b")
        assert rec_b.raw["share_snapshot_status"] == "failed", rec_b.raw
        assert rec_b.raw["share_snapshot_attempts"] == 1, rec_b.raw
        assert ss._eligible(rec_b, time.time()) is False
        assert ss._eligible(rec_b, time.time() + 700) is True

        from app.routers import admin
        resp = admin.share_snapshot_page("rec-a", db=db)
        body = resp.body.decode("utf-8")
        assert "本地快照" in body
        assert "data:image/png;base64," in body
        assert "https://example.com/share/a" not in body  # 顶部不再显示原始链接
        assert "width: auto" in body and "max-width: 100%" in body  # 按原始像素显示
        print("share snapshot: OK")
    finally:
        db.close()


if __name__ == "__main__":
    main()
