"""文章字段的通用校验/归一化。"""

from __future__ import annotations

MAX_ARTICLE_IMAGES = 20


def normalize_image_urls(value, max_items: int = MAX_ARTICLE_IMAGES) -> list[str]:
    """文章图片 URL 列表：去空、去重、限长、限数量。

    只接受 http(s) 外链或本站 /api/uploads/... 上传地址，避免 javascript:/data: 等
    危险协议进入正文或缩略图列表。
    """
    if value is None:
        return []
    items = [value] if isinstance(value, str) else value
    if not isinstance(items, (list, tuple, set)):
        return []
    out: list[str] = []
    for item in items:
        url = str(item or "").strip()
        if not url or len(url) > 1000:
            continue
        if not (url.startswith("http://") or url.startswith("https://")
                or url.startswith("/api/uploads/")):
            continue
        if url not in out:
            out.append(url)
        if len(out) >= max_items:
            break
    return out
