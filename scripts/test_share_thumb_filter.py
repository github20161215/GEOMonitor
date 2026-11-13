"""回归：分享缩略图过滤平台默认品牌图（2026-11-12 P0）。

覆盖：
1. 千问已知 648x648 默认图按 URL / 尺寸 / 内容 hash 过滤；
2. 默认图被拒绝后优先走真实分享页截图；
3. 截图失败时 share_thumb 保持空并标记 default_rejected；
4. 手动填图优先级最高，自动抓图不得覆盖；
5. 更换分享链接先清空旧缩略图，新图失败不沿用旧图；
6. 登记分享链接时返回 thumb_status。
"""

from __future__ import annotations

import struct
import sys
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))

from sqlalchemy import create_engine  # noqa: E402
from sqlalchemy.orm import sessionmaker  # noqa: E402

from app import models as m  # noqa: E402
from app.routers import admin as admin_router  # noqa: E402

KNOWN_DEFAULT = (
    "https://img.alicdn.com/imgextra/i3/O1CN01NowY3l1hDo3AqxWW8_"
    "!!6000000004244-2-tps-648-648.png"
)
PNG_648 = (
    b"\x89PNG\r\n\x1a\n" + b"\x00\x00\x00\rIHDR"
    + struct.pack(">II", 648, 648) + b"\x00" * 5
)


class FakeResponse:
    def __init__(self, body: bytes):
        self.body = body

    def read(self, n: int = -1) -> bytes:
        return self.body if n is None or n < 0 else self.body[:n]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _page_html(image_url: str) -> bytes:
    return (
        "<!doctype html><html><head>"
        f'<meta property="og:image" content="{image_url}">'
        "</head><body>回答分享页</body></html>"
    ).encode("utf-8")


def _fake_urlopen(url, image_url=KNOWN_DEFAULT, html_image_url=None):
    html_image_url = html_image_url or image_url

    def _open(req, timeout=0):
        target = getattr(req, "full_url", str(req))
        if target.startswith("https://share.example/"):
            return FakeResponse(_page_html(html_image_url))
        if target.startswith("https://img."):
            return FakeResponse(PNG_648)
        raise OSError(f"unexpected url: {target}")
    return _open


def test_image_helpers() -> None:
    assert admin_router._is_known_default_image_url(KNOWN_DEFAULT) is True
    assert admin_router._is_known_default_image_url(
        "https://img.alicdn.com/foo/tps-648-648.png") is True
    assert admin_router._is_known_default_image_url(
        "https://img.alicdn.com/foo/product-800-600.png") is False
    assert admin_router._image_size(PNG_648) == (648, 648)
    assert admin_router._image_size(b"not-an-image") == (0, 0)


def test_detail_filters_default_and_learns_hash() -> None:
    admin_router._KNOWN_DEFAULT_IMAGE_HASHES.clear()
    with patch("urllib.request.urlopen", _fake_urlopen("")):
        detail = admin_router._fetch_share_thumb_detail(
            "https://share.example/qwen")
    assert detail["status"] == "default_rejected", detail
    assert detail["url"] == "", detail
    assert detail["rejected"], detail
    assert admin_router._KNOWN_DEFAULT_IMAGE_HASHES, "default image hash not learned"

    # 换一个 URL、同一张图：按内容 hash 继续拒绝
    with patch("urllib.request.urlopen", _fake_urlopen(
            "", image_url="https://img.alicdn.com/other/abc123.png")):
        detail = admin_router._fetch_share_thumb_detail(
            "https://share.example/qwen2")
    assert detail["status"] == "default_rejected", detail
    assert detail["rejected"][0]["reason"] == "known_default_hash", detail


def test_auto_thumb_screenshot_fallback() -> None:
    rec = type("Rec", (), {"id": "rec-shot", "share_url": "https://qianwen.my.cn/share/chat/x"})()
    with patch.object(admin_router, "_fetch_share_thumb_detail",
                      return_value={"url": "", "status": "default_rejected",
                                    "rejected": []}), \
            patch.object(admin_router, "_capture_share_screenshot",
                         return_value=True):
        thumb, status = admin_router._auto_share_thumb(rec)
    assert thumb == "/api/admin/records/rec-shot/share-shot.png", thumb
    assert status == "screenshot", status

    with patch.object(admin_router, "_fetch_share_thumb_detail",
                      return_value={"url": "", "status": "default_rejected",
                                    "rejected": []}), \
            patch.object(admin_router, "_capture_share_screenshot",
                         return_value=False):
        thumb, status = admin_router._auto_share_thumb(rec)
    assert thumb == "" and status == "default_rejected", (thumb, status)


def _session():
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    db.add(m.Brand(id="brand-thumb", brand_name="缩略图测试"))
    db.add(m.Prompt(id="prompt-thumb", brand_id="brand-thumb", query_str="测试"))
    rec = m.AnswerRecord(
        id="rec-thumb", brand_id="brand-thumb", platform_code="qwen",
        query_str="测试", answer_text="回答",
        share_url="https://qianwen.my.cn/share/chat/old",
        share_thumb="", raw={},
    )
    db.add(rec)
    db.commit()
    return db, rec


def test_manual_priority_and_url_change() -> None:
    db, rec = _session()
    try:
        res = admin_router.update_share_thumb(
            rec.id, admin_router.ShareThumbUpdate(
                url="https://img.example/manual.png"), db)
        assert res["source"] == "manual", res
        assert rec.share_thumb == "https://img.example/manual.png"
        assert rec.raw.get("share_thumb_source") == "manual", rec.raw

        # 自动补抓不得覆盖手动图
        called = {"n": 0}

        def _never(_rec):
            called["n"] += 1
            return "https://img.example/auto.png", "ok"

        with patch.object(admin_router, "_auto_share_thumb", _never):
            res = admin_router.update_share_thumb(
                rec.id, admin_router.ShareThumbUpdate(url=""), db)
        assert res["source"] == "manual", res
        assert rec.share_thumb == "https://img.example/manual.png"
        assert called["n"] == 0, called

        # 更换分享链接：旧图清空；新图失败也不沿用旧图
        with patch.object(admin_router, "_auto_share_thumb",
                          return_value=("", "default_rejected")):
            res = admin_router.update_share_url(
                rec.id, admin_router.ShareUrlUpdate(
                    share_url="https://qianwen.my.cn/share/chat/new",
                    fetch_thumb=True), db)
        assert res["share_thumb"] == "", res
        assert res["thumb_status"] == "default_rejected", res
        assert rec.share_thumb == "", rec.share_thumb
        assert rec.raw.get("share_thumb_status") == "default_rejected", rec.raw
    finally:
        db.close()


def test_create_share_record_returns_status() -> None:
    db, _ = _session()
    try:
        with patch.object(admin_router, "_auto_share_thumb",
                          return_value=("/api/admin/records/rec-new/share-shot.png",
                                        "screenshot")):
            res = admin_router.create_share_record(
                admin_router.ShareRecordCreate(
                    brand_id="brand-thumb",
                    share_url="https://qianwen.my.cn/share/chat/new-record",
                ), db)
        assert res["record"]["thumb_status"] == "screenshot", res
        assert res["record"]["share_thumb"].endswith("/share-shot.png"), res
    finally:
        db.close()


def main() -> None:
    test_image_helpers()
    test_detail_filters_default_and_learns_hash()
    test_auto_thumb_screenshot_fallback()
    test_manual_priority_and_url_change()
    test_create_share_record_returns_status()
    print("share thumb filter: OK")


if __name__ == "__main__":
    main()
