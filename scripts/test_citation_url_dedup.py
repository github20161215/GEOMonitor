"""Regression: citations are capped at 200 and deduplicated by full URL.

Old behavior capped every answer at 3 citations and deduplicated by host, so
multiple articles on the same domain collapsed into one. These checks cover
the normalization helper and the three ingest paths (desktop result, browser,
HTTP) that previously used ``MAX_CITATIONS = 3``.
"""

from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import collector  # noqa: E402
from app.collector import MAX_CITATIONS, normalize_citation_url  # noqa: E402
from app.collector_browser import BrowserAdapter  # noqa: E402
from app.collector_http import HTTPChatAdapter  # noqa: E402
from app.routers.collect_share import _citations_from_links  # noqa: E402
from desktop.collector import merge_citation_links  # noqa: E402


class _FakeBrowser:
    cfg = {"chat_url": "https://chat.deepseek.com/"}
    platform_code = "deepseek"

    @staticmethod
    def _clean_link_text(text: str) -> str:
        return (text or "").strip()


class _FakeHttp:
    cfg = {"chat_url": "https://chat.deepseek.com/"}
    platform_code = "deepseek"


def main() -> None:
    assert MAX_CITATIONS == 200, MAX_CITATIONS

    # 1) 同一域名的 10 篇不同文章全部保留。
    links = [f"https://example.com/article/{i}" for i in range(10)]
    urls = [normalize_citation_url(u)[0] for u in links]
    assert len(set(urls)) == 10, urls

    # 2) 完全相同的 URL（含只有 fragment / utm 不同）只保留一条。
    same = [
        "https://example.com/a",
        "https://example.com/a#part",
        "https://EXAMPLE.com/a?utm_source=feed&utm_medium=social",
        "https://example.com/a?utm_campaign=x",
    ]
    keys = {normalize_citation_url(u)[0] for u in same}
    assert keys == {"https://example.com/a"}, keys

    # 3) 非跟踪 query 保留，不同参数是不同信源。
    k1, _ = normalize_citation_url("https://example.com/a?id=1")
    k2, _ = normalize_citation_url("https://example.com/a?id=2")
    assert k1 != k2

    # 4) 平台自身域名（含子域名）和静态资源不算信源。
    assert normalize_citation_url(
        "https://chat.deepseek.com/a", own_host="chat.deepseek.com",
        platform_code="deepseek") == ("", "")
    assert normalize_citation_url(
        "https://cdn.deepseek.com/static/a.html",
        platform_code="deepseek") == ("", "")
    assert normalize_citation_url(
        "https://example.com/img/logo.png") == ("", "")
    assert normalize_citation_url(
        "https://example.com/app.js?v=1") == ("", "")
    assert normalize_citation_url("http://exa mple.com/a") == ("", "")
    assert normalize_citation_url("http://[::1") == ("", "")
    for u in (
        "https://chat.qwen.ai/x",
        "https://tongyi.com/x",
        "https://mmstat.com/x",
        "https://aliapp.org/x",
        "https://aliyun.com/x",
        "https://www.aliyun.com/x",
    ):
        assert normalize_citation_url(u, platform_code="qwen") == ("", ""), u
    assert normalize_citation_url(
        "https://static.yuanbao.tencent.com/a.js",
        platform_code="yuanbao",
    ) == ("", "")
    assert normalize_citation_url(
        "https://gu.qq.com/resources/article",
        platform_code="yuanbao",
    )[0] == "https://gu.qq.com/resources/article"
    assert normalize_citation_url(
        "https://ima.qq.com/wiki/?shareId=test",
        platform_code="yuanbao",
    )[0] == "https://ima.qq.com/wiki/?shareId=test"

    # 5) domain 字段保留（去掉 www），url 保留完整路径与 query。
    key, host = normalize_citation_url(
        "https://www.example.com/news/2026/a.html?from=home")
    assert host == "example.com", host
    assert key == "https://www.example.com/news/2026/a.html?from=home", key

    # 6) 桌面回传：同域名 10 篇全部入库，不再按域名合并。
    cites = _citations_from_links(links, "https://chat.deepseek.com/", "deepseek")
    assert len(cites) == 10, [c.url for c in cites]
    assert len({c.domain for c in cites}) == 1
    assert cites[0].domain == "example.com"

    # 7) 桌面回传：平台自身链接被过滤，完全重复 URL 只留一条。
    cites = _citations_from_links(
        ["https://chat.deepseek.com/share/abc",
         "https://example.com/a",
         "https://example.com/a#x",
         "https://example.com/a?utm_source=feed"],
        "https://chat.deepseek.com/", "deepseek")
    assert [c.url for c in cites] == ["https://example.com/a"], [c.url for c in cites]

    # 8) 浏览器通道：同域名多篇、标题保留。
    cites = BrowserAdapter._citations(_FakeBrowser(), [
        {"href": f"https://example.com/article/{i}", "text": f"文章 {i}"}
        for i in range(10)
    ])
    assert len(cites) == 10, [c.url for c in cites]
    assert cites[3].title == "文章 3"

    # 9) HTTP 通道：结构化引用同域名多篇全部保留。
    cites = HTTPChatAdapter._citations(_FakeHttp(), "", [
        {"url": f"https://example.com/article/{i}", "title": f"文章 {i}"}
        for i in range(10)
    ])
    assert len(cites) == 10, [c.url for c in cites]
    assert cites[5].title == "文章 5"

    # 10) 超过 200 条时截断到 200。
    many = [f"https://example.com/article/{i}" for i in range(250)]
    cites = _citations_from_links(many, "https://chat.deepseek.com/", "deepseek")
    assert len(cites) == 200, len(cites)

    # 11) 桌面端：DOM 已有 3 条时也要合并网络流里的全部信源。
    dom = [f"https://dom.example.com/a{i}" for i in range(3)]
    stream = [f"https://stream.example.com/b{i}" for i in range(25)]
    merged = merge_citation_links(dom, stream)
    assert len(merged) == 28, len(merged)
    assert merged[:3] == dom
    # DOM 与网络流的同一篇文章只保留一条。
    merged = merge_citation_links(
        ["https://example.com/a#dom"],
        ["https://example.com/a#stream", "https://example.com/b"])
    assert merged == ["https://example.com/a#dom", "https://example.com/b"], merged

    assert collector.normalize_citation_url is normalize_citation_url
    print("citation url dedup: OK")


if __name__ == "__main__":
    main()
