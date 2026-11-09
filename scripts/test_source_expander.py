"""Regression: generic source-panel expander only clicks near the current answer.

Covers the desktop and server-browser expander contract:
- finds "N 个网页 / N 篇资料 / 参考来源 / 查看全部" near the current answer;
- clicks the toggle, waits for the panel, collects links from the panel only;
- supports data-url sources;
- never falls back to full-page <a href> links;
- caps at 200.
"""

from __future__ import annotations

import sys
import tempfile
import threading
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "backend"))
sys.path.insert(0, str(ROOT))

from app.collector_browser import BrowserAdapter  # noqa: E402
from desktop.collector import LocalCollector  # noqa: E402


PAGES = {
    "/answer": """<!doctype html><meta charset="utf-8">
      <div class="ds-assistant-message-main-content">
        <div class="ds-markdown">回答正文</div>
        <button id="toggle">12 个网页</button>
      </div>
      <div class="nav">
        <a href="https://nav.example/should-not">导航链接</a>
        <span id="global">查看全部</span>
      </div>
      <div role="dialog" class="source-panel" id="panel" style="display:none">
        <a href="https://source.example/a1">来源 1</a>
        <a href="https://source.example/a2">来源 2</a>
        <a href="https://source.example/a3">来源 3</a>
        <a data-url="https://source.example/data1">数据来源 1</a>
        <a data-url="https://source.example/data2">数据来源 2</a>
      </div>
      <script>
        document.getElementById('toggle').addEventListener('click', () => {
          document.getElementById('panel').style.display = 'block';
        });
      </script>""",
    "/no-answer": """<!doctype html><meta charset="utf-8">
      <div class="nav"><span id="global">查看全部</span></div>""",
    "/global-only": """<!doctype html><meta charset="utf-8">
      <div class="ds-assistant-message-main-content">
        <div class="ds-markdown">回答正文</div>
      </div>
      <div class="nav"><span id="global">查看全部</span></div>""",
    "/yuanbao-aria": """<!doctype html><meta charset="utf-8">
      <div class="agent-dialogue__content-wrapper">
        <div class="hyc-common-markdown">回答正文</div>
        <div id="toggle" aria-label="引用2篇资料作为参考"><span>源</span></div>
      </div>
      <div role="dialog" class="source-panel" id="panel" style="display:none">
        <div data-url="https://source.example/yb1">来源 1</div>
        <div data-url="https://source.example/yb2">来源 2</div>
      </div>
      <script>
        document.getElementById('toggle').addEventListener('click', () => {
          document.getElementById('panel').style.display = 'block';
        });
      </script>""",
}

MANY_LINKS = "".join(
    f'<a href="https://source.example/many/{i}">来源 {i}</a>'
    for i in range(250)
)
PAGES["/many"] = f"""<!doctype html><meta charset="utf-8">
  <div class="ds-assistant-message-main-content">
    <div class="ds-markdown">回答正文</div>
    <button id="toggle">250 个网页</button>
  </div>
  <div role="dialog" class="source-panel" id="panel" style="display:none">
    {MANY_LINKS}
  </div>
  <script>
    document.getElementById('toggle').addEventListener('click', () => {{
      document.getElementById('panel').style.display = 'block';
    }});
  </script>"""


class Handler(SimpleHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PAGES.get(self.path)
        if body is None:
            self.send_error(404)
            return
        payload = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def log_message(self, fmt, *args):  # noqa: A003
        pass


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory() as tmp:
            collector = LocalCollector(
                str(Path(tmp) / "profiles"),
                lambda _msg: None,
                str(Path(tmp) / "failures"),
            )
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()

                # 当前回答内展开：只取面板里的 5 条，不取导航链接
                page.goto(base + "/answer", wait_until="domcontentloaded")
                links = collector._expand_citations(page)
                assert len(links) == 5, links
                assert all("source.example" in x for x in links), links
                assert not any("nav.example" in x for x in links), links

                # 没有当前回答：即使页面上有“查看全部”，也不能点
                page.goto(base + "/no-answer", wait_until="domcontentloaded")
                assert collector._expand_citations(page) == []

                # 当前回答附近没有入口：不能点全局“查看全部”
                page.goto(base + "/global-only", wait_until="domcontentloaded")
                assert collector._expand_citations(page) == []

                # 元宝真实结构：入口文案在 aria-label，来源链接在 data-url
                page.goto(base + "/yuanbao-aria", wait_until="domcontentloaded")
                links = collector._expand_citations(page)
                assert set(links) == {
                    "https://source.example/yb1",
                    "https://source.example/yb2",
                }, links
                adapter = BrowserAdapter.__new__(BrowserAdapter)
                page.goto(base + "/yuanbao-aria", wait_until="domcontentloaded")
                items = adapter._expand_citations(page)
                assert {x["href"] for x in items} == {
                    "https://source.example/yb1",
                    "https://source.example/yb2",
                }, items

                # 超过 200 条时截断
                page.goto(base + "/many", wait_until="domcontentloaded")
                links = collector._expand_citations(page)
                assert len(links) == 200, len(links)

                # 服务端浏览器适配器复用同一套规则，返回 {href, text}
                page.goto(base + "/answer", wait_until="domcontentloaded")
                items = adapter._expand_citations(page)
                assert len(items) == 5, items
                assert all("source.example" in x["href"] for x in items), items
                assert not any("nav.example" in x["href"] for x in items), items
                assert any(x["text"].startswith("来源") for x in items), items

                page.goto(base + "/many", wait_until="domcontentloaded")
                assert len(adapter._expand_citations(page)) == 200

                browser.close()
    finally:
        server.shutdown()
    print("source expander: OK")


if __name__ == "__main__":
    main()
