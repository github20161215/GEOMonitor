"""引用标题修复：把 title 为空 / 等于域名的引用，重新解析成可读标题。

策略（逐条）：
1) 优先真实抓取该 URL 的 og:title / <title>（8s 超时，失败不影响下一步）；
2) 抓不到或抓到验证/拦截页文案 → 用 URL 结构化兜底（应用 ID / 可读 slug / 域名 · #ID）；
3) 新标题确实比原来更有信息量才更新。

用法（容器内）：
    python /tmp/fix_cite_titles.py --dry     # 只看不写
    python /tmp/fix_cite_titles.py --apply   # 落库
"""

import argparse
import html as htmllib
import re
from concurrent.futures import ThreadPoolExecutor

import requests

from app import models as m
from app.database import SessionLocal
from app.routers.api import _article_label

UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36"
)

# 抓回来这些说明被反爬/验证页拦了，不能当标题
JUNK_PAT = re.compile(
    r"验证|安全检测|访问受限|拒绝访问|403|404|not found|forbidden|just a moment|"
    r"attention required|cloudflare|access denied|captcha|robot|人机|稍后重试",
    re.I,
)


def is_domain_like(title: str, domain: str) -> bool:
    t = (title or "").strip()
    if not t:
        return True
    d = (domain or "").lower()
    if d.startswith("www."):
        d = d[4:]
    tl = t.lower()
    if (tl[4:] if tl.startswith("www.") else tl) == d:
        return True
    return "." in t and " " not in t and all(ch.isascii() for ch in t) and "/" not in t


def fetch_title(url: str) -> str:
    try:
        r = requests.get(
            url,
            headers={"User-Agent": UA, "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8"},
            timeout=8,
            allow_redirects=True,
        )
        if r.status_code >= 400:
            return ""
        ctype = (r.headers.get("Content-Type") or "").lower()
        if ctype and "html" not in ctype and "xml" not in ctype:
            return ""
        text = (r.text or "")[:200000]
    except Exception:  # noqa: BLE001
        return ""

    cand = ""
    for pat in (
        r'property=["\']og:title["\'][^>]*content=["\']([^"\']+)',
        r'content=["\']([^"\']+)["\'][^>]*property=["\']og:title',
    ):
        mm = re.search(pat, text, re.I)
        if mm:
            cand = htmllib.unescape(mm.group(1)).strip()
            break
    if not cand:
        mm = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        if mm:
            cand = htmllib.unescape(re.sub(r"\s+", " ", mm.group(1))).strip()
    cand = re.sub(r"\s+", " ", cand).strip()
    if not cand or len(cand) < 2 or len(cand) > 120 or JUNK_PAT.search(cand):
        return ""
    return cand


def trim_site_suffix(title: str, domain: str) -> str:
    """去掉「标题 | 站点名」里的站点后缀，只保留文章标题本身。

    只按竖线切分（` - ` 常出现在标题正文里，如「Keep - AI 运动教练」，不能切）。
    """
    parts = re.split(r"\s*\|\s*", title)
    if len(parts) < 2 or len(parts[0].strip()) < 6:
        return title
    head, rest = parts[0].strip(), " ".join(parts[1:]).lower()
    # 域名任一段（appfollow / zhihu / huxiu）出现在后缀里，就认定是站点名
    if any(seg in rest.replace(" ", "") for seg in (domain or "").lower().split(".") if len(seg) >= 4):
        return head
    if re.search(r"official|官网|博客|blog|platform|首页|home|news", rest):
        return head
    return title


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true", help="真正写库（默认 dry-run）")
    args = ap.parse_args()

    db = SessionLocal()
    rows = db.query(m.Citation).all()
    bad = [c for c in rows if is_domain_like(c.title, c.domain)]
    print(f"引用总数 {len(rows)}，标题缺失/等于域名 {len(bad)} 条")
    if not bad:
        db.close()
        return 0

    urls = [c.url or "" for c in bad]
    with ThreadPoolExecutor(max_workers=6) as ex:
        fetched = list(ex.map(fetch_title, urls))

    changed = 0
    for c, title in zip(bad, fetched):
        new = trim_site_suffix(title, c.domain) if title else _article_label(c.url, c.title, c.domain)
        new = (new or "").strip()[:120]
        # 只有「确实带来了新信息」才写：不能等于原值、不能等于域名本身
        if not new or new == (c.title or "").strip() or new == (c.domain or "").strip():
            print(f"  [跳过] {c.domain:<22} 无法改善：{c.url[:80]}")
            continue
        print(f"  [修复] {c.domain:<22} {(c.title or '')[:24]!r} → {new[:60]!r}")
        if args.apply:
            c.title = new
        changed += 1

    if args.apply:
        db.commit()
        print(f"已写入 {changed} 条")
    else:
        print(f"dry-run：将修改 {changed} 条（加 --apply 落库）")
    db.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
