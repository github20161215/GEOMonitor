"""Regression: collection rules are enforced by the collection pipeline."""

from __future__ import annotations

import sys
from pathlib import Path

from playwright.sync_api import sync_playwright
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app import collector  # noqa: E402
from app import models as m  # noqa: E402
from app.collector_browser import BrowserAdapter  # noqa: E402
from app.collector_http import HTTPChatAdapter, _find_share_url  # noqa: E402
from app.routers.collect_share import DesktopPlatformResult  # noqa: E402
from desktop.collector import LocalCollector  # noqa: E402


def test_http_share_and_citations() -> None:
    adapter = HTTPChatAdapter("deepseek")
    text, citations, share_url = adapter._extract({
        "choices": [{
            "message": {
                "content": "回答正文 https://source.example/article/1",
                "share_url": "https://chat.example/share/abc",
                "citations": [{
                    "url": "https://source.example/article/1",
                    "title": "来源",
                }],
            }
        }]
    })
    assert text.startswith("回答正文")
    assert citations == [{"url": "https://source.example/article/1", "title": "来源"}]
    assert share_url == "https://chat.example/share/abc"
    # 公开分享链接：通用 /share/；豆包 /thread/；私有会话地址拒绝
    assert _find_share_url({"data": {"conversation_link": "https://chat.example/thread/xyz"}}) == ""
    assert _find_share_url({"data": {"chat_url": "https://chat.example/chat/xyz"}}) == ""
    assert _find_share_url({"data": {"conversation_url": "https://chat.example/conversation/xyz"}}) == ""
    assert _find_share_url({"data": {"share_url": "https://chat.example/share/xyz"}}) == "https://chat.example/share/xyz"
    assert _find_share_url({"data": {"share_url": "https://qianwen.my.cn/share/chat/abc"}}, "qwen") == "https://qianwen.my.cn/share/chat/abc"
    assert _find_share_url({"data": {"share_url": "https://www.doubao.com/thread/xyz"}}, "doubao") == "https://www.doubao.com/thread/xyz"
    assert _find_share_url({"data": {"share_url": "https://chat.deepseek.com/a/chat/s/abc"}}, "deepseek") == ""


def test_browser_share_ui() -> None:
    html = """
    <button id="share" aria-label="分享">分享</button>
    <div id="dialog" role="dialog" style="display:none">
      <a href="https://chat.example/share/abc">复制链接</a>
    </div>
    <script>
      document.querySelector('#share').addEventListener('click', () => {
        document.querySelector('#dialog').style.display = 'block';
      });
    </script>
    """
    backend = BrowserAdapter()
    desktop = LocalCollector(
        profiles_root=str(ROOT / "_shot" / "collect-rule-test-profiles"),
        log=lambda _message: None,
    )
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(html)
        backend_url = backend._extract_share_url(page, "https://chat.example/")
        page.set_content(html)
        desktop_url = desktop._extract_share_url(
            page, desktop.selectors_for({"code": "test"}), "https://chat.example/",
        )
        browser.close()
    assert backend_url == "https://chat.example/share/abc"
    assert desktop_url == "https://chat.example/share/abc"

    # 豆包公开分享链接是 /thread/；仅 doubao 平台接受
    doubao_html = """
    <button id="share" aria-label="分享">分享</button>
    <div id="dialog" role="dialog" style="display:none">
      <a href="https://www.doubao.com/thread/xyz">复制链接</a>
    </div>
    <script>
      document.querySelector('#share').addEventListener('click', () => {
        document.querySelector('#dialog').style.display = 'block';
      });
    </script>
    """
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(doubao_html)
        backend.platform_code = "doubao"
        doubao_url = backend._extract_share_url(page, "https://www.doubao.com/chat/")
        page.set_content(doubao_html)
        doubao_desktop = desktop._extract_share_url(
            page, desktop.selectors_for({"code": "doubao"}),
            "https://www.doubao.com/chat/", "doubao",
        )
        browser.close()
    assert doubao_url == "https://www.doubao.com/thread/xyz"
    assert doubao_desktop == "https://www.doubao.com/thread/xyz"

    # DeepSeek 私有 /a/chat/s/ 不能被当成分享链接
    private_html = """
    <button id="share" aria-label="分享">分享</button>
    <div id="dialog" role="dialog" style="display:none">
      <a href="https://chat.deepseek.com/a/chat/s/abc">复制链接</a>
    </div>
    <script>
      document.querySelector('#share').addEventListener('click', () => {
        document.querySelector('#dialog').style.display = 'block';
      });
    </script>
    """
    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=True)
        page = browser.new_page()
        page.set_content(private_html)
        backend.platform_code = "deepseek"
        private_url = backend._extract_share_url(page, "https://chat.deepseek.com/")
        page.set_content(private_html)
        private_desktop = desktop._extract_share_url(
            page, desktop.selectors_for({"code": "deepseek"}),
            "https://chat.deepseek.com/", "deepseek",
        )
        browser.close()
    assert private_url == ""
    assert private_desktop == ""
    for bad in ("https://chat.example/thread/xyz", "https://chat.example/chat/xyz",
                "https://chat.example/conversation/xyz",
                "https://chat.deepseek.com/a/chat/s/abc"):
        assert BrowserAdapter._valid_share_url(bad) == ""
        assert LocalCollector._valid_share_url(bad) == ""
    assert BrowserAdapter._valid_share_url("https://www.doubao.com/thread/xyz", "doubao").endswith("/thread/xyz")
    assert LocalCollector._valid_share_url("https://www.doubao.com/thread/xyz", "doubao").endswith("/thread/xyz")
    assert BrowserAdapter._valid_share_url("https://chat.example/share/xyz").endswith("/share/xyz")
    assert LocalCollector._valid_share_url("https://chat.example/share/xyz").endswith("/share/xyz")


def test_share_url_is_persisted() -> None:
    engine = create_engine("sqlite:///:memory:")
    m.Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    with Session() as db:
        brand = m.Brand(id="brand-test", brand_name="测试品牌")
        prompt = m.Prompt(id="prompt-test", brand_id=brand.id, query_str="测试问题")
        db.add_all([brand, prompt])
        db.flush()
        rec = collector.write_answer(
            db, brand, prompt,
            collector.RawAnswer(
                answer_text="测试回答",
                citations=[collector.Citation(
                    domain="source.example",
                    url="https://source.example/article/1",
                    title="来源",
                )],
                share_url="https://chat.example/share/abc",
            ),
            "deepseek",
            surface="browser",
        )
        assert rec.share_url == "https://chat.example/share/abc"
        assert rec.screenshot_path in (None, "")
        assert db.query(m.Citation).count() == 1

    parsed = DesktopPlatformResult(
        platform="deepseek",
        status="success",
        answer_text="回答",
        links=["https://source.example/article/1"],
        share_url="https://chat.example/share/abc",
    )
    assert parsed.share_url.endswith("/share/abc")


def test_auto_sentiment_removed() -> None:
    collector_src = (ROOT / "backend" / "app" / "collector.py").read_text(encoding="utf-8")
    share_src = (
        ROOT / "backend" / "app" / "routers" / "collect_share.py"
    ).read_text(encoding="utf-8")
    assert "label_records_async" not in collector_src
    assert "label_records_async" not in share_src

    browser_src = (
        ROOT / "backend" / "app" / "collector_browser.py"
    ).read_text(encoding="utf-8")
    success_block = browser_src.split("# 4) 只抓正文、引用信源、分享链接", 1)[1]
    success_block = success_block.split("except Exception as exc:", 1)[0]
    assert "_screenshot(" not in success_block


def main() -> None:
    test_http_share_and_citations()
    test_browser_share_ui()
    test_share_url_is_persisted()
    test_auto_sentiment_removed()
    print("collection rule enforcement: OK")


if __name__ == "__main__":
    main()
