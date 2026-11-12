"""回归：千问分享页信源提取（DOM + XHR JSON + 中转链接 + 数量校验）。

运行：python scripts/test_qwen_share_citations.py

覆盖验收文档 docs/backlog/千问信源问题.md 的自动测试要求：
1. 普通 a[href] 信源；2. 只有 data-url 的信源；3. 只有 XHR JSON 的信源；
4. 千问中转 URL 解析；5. 平台自身链接/静态资源过滤；6. DOM/API 去重；
7. 声明 17 篇提取 0 篇 → extract_failed；8. 声明 0 篇提取 0 篇 → empty；
9. 提取失败不清空已有信源；10. 新提取更多时替换旧信源。
"""

from __future__ import annotations

import json
import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app.collect_batch import citations_from_items, should_replace_citations  # noqa: E402
from app.share_shot import (  # noqa: E402
    _citation_status,
    _parse_declared_count,
    _unwrap_relay_url,
    capture,
)

BODY = "这是一段用于稳定正文采样的回答正文。" * 20
XHR_CITATIONS = {
    "data": {
        "references": [
            {"source_url": "https://api.example.com/a", "source_name": "接口来源 A"},
            {"url": "https://api.example.com/b", "title": "接口来源 B"},
            # 平台自身与静态资源应被过滤
            {"url": "https://www.qianwen.com/promo", "title": "千问推广"},
            {"url": "https://cdn.qianwen.com/static/a.js", "title": "脚本"},
        ]
    }
}

PAGES: dict[str, str] = {
    "/dom": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <button id="toggle">共参考 3 篇资料</button>
      <div id="sources"></div>
      <script>
        document.querySelector('#toggle').addEventListener('click', () => {{
          document.querySelector('#sources').innerHTML =
            '<a href="https://dom.example.com/1">一</a>' +
            '<a href="https://dom.example.com/2">二</a>' +
            '<a href="https://dom.example.com/3">三</a>';
        }});
      </script></body></html>""",
    "/data-url": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div class="source-card" data-url="https://data.example.com/a">A</div>
      <div class="source-card" data-url="https://data.example.com/b">B</div>
      <span>2 篇来源</span></body></html>""",
    "/xhr": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>已完成分析，共参考 2 篇资料</div>
      <div id="sources"></div>
      <script>
        fetch('/api/citations?case=xhr').then(r => r.json()).then(d => {{
          document.querySelector('#sources').textContent = 'loaded';
        }});
      </script></body></html>""",
    "/relay": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>1 篇来源</div>
      <a href="https://qianwen.my.cn/transfer?url=https%3A%2F%2Freal.example%2Farticle%3Fid%3D1">来源 A</a>
      </body></html>""",
    "/filters": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>1 篇来源</div>
      <a href="https://www.qianwen.com/promo">千问推广</a>
      <a href="https://cdn.qianwen.com/static/a.js">脚本</a>
      <a href="https://cdn.example.com/logo.png">图片</a>
      <a href="http://s2.zimgs.cn/ims?at=smstruct&amp;kt=url&amp;key=abc">图片代理</a>
      <a href="https://news.example.com/good">真实来源</a>
      </body></html>""",
    "/dedupe": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>1 篇来源</div>
      <a href="https://news.example.com/a?utm_source=feed">真实来源</a>
      <script>
        fetch('/api/citations?case=dedupe').then(r => r.json());
      </script></body></html>""",
    "/extract-failed": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>已完成分析，共参考 17 篇资料</div>
      <div class="reference-wrap">来源卡片占位（没有可点击 URL）</div>
      </body></html>""",
    "/empty": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      </body></html>""",
    "/search-only": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>1 篇来源</div>
      <script>fetch('/api/citations?case=search-only').then(r => r.json());</script>
      </body></html>""",
    "/search-sources": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>1 篇来源</div>
      <script>fetch('/api/citations?case=search-sources').then(r => r.json());</script>
      </body></html>""",
    "/extra": f"""<!doctype html><html><body>
      <div style="height:300px">{BODY}</div>
      <div>1 篇来源</div>
      <script>fetch('/api/citations?case=extra').then(r => r.json());</script>
      </body></html>""",
}

DEDUPE_XHR = {
    "references": [
        {"url": "https://news.example.com/a", "title": "真实来源"},
    ]
}


class Handler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):  # noqa: A003
        pass

    def _send(self, body: str, ctype: str) -> None:
        data = body.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):  # noqa: N802
        path = self.path.split("?", 1)[0]
        if path == "/api/citations":
            case = self.path.split("case=", 1)[-1] if "case=" in self.path else ""
            if case == "dedupe":
                payload = DEDUPE_XHR
            elif case == "search-only":
                payload = {"search_results": [
                    {"url": "https://search.example.com/x", "title": "搜索结果"}]}
            elif case == "search-sources":
                payload = {
                    "search_results": [
                        {"url": "https://search.example.com/x", "title": "搜索结果"}],
                    "sources": {"list": [
                        {"url": "https://real.example.com/y", "title": "真实来源"}]},
                }
            elif case == "extra":
                payload = {"sources": {"list": [
                    {"url": "https://real.example.com/y", "title": "真来源一"},
                    {"url": "https://real.example.com/z", "title": "真来源二"},
                ]}}
            else:
                payload = XHR_CITATIONS
            self._send(json.dumps(payload, ensure_ascii=False), "application/json")
            return
        html = PAGES.get(path)
        if html is None:
            self.send_response(404)
            self.end_headers()
            return
        self._send(html, "text/html; charset=utf-8")


def main() -> None:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory(prefix="answerbit-qwen-cite-") as tmp:
            root = Path(tmp)

            def run(path: str, **kwargs) -> dict:
                return capture(
                    base + path, root / (path.strip("/") + ".png"),
                    max_wait_ms=4000, full_page=False, **kwargs)

            # 1) 普通 a[href]：点击“共参考 N 篇资料”展开后提取 3 条。
            shot = run("/dom", platform_code="qwen")
            assert shot["ok"] is True, shot
            assert shot["source_toggle_clicked"] is True, shot
            assert {c["url"] for c in shot["citations"]} == {
                "https://dom.example.com/1",
                "https://dom.example.com/2",
                "https://dom.example.com/3",
            }, shot["citations"]
            assert shot["citation_expected_count"] == 3, shot
            assert shot["citation_status"] == "complete", shot

            # 2) 只有 data-url 的信源。
            shot = run("/data-url", platform_code="qwen")
            assert {c["url"] for c in shot["citations"]} == {
                "https://data.example.com/a", "https://data.example.com/b",
            }, shot["citations"]
            assert shot["citation_status"] == "complete", shot

            # 3) 只有 XHR JSON、没有 DOM 链接的信源；接口优先。
            shot = run("/xhr", platform_code="qwen")
            assert {c["url"] for c in shot["citations"]} == {
                "https://api.example.com/a", "https://api.example.com/b",
            }, shot["citations"]
            assert all(c["source"] == "api" for c in shot["citations"]), shot
            assert shot["citation_status"] == "complete", shot

            # 4) 千问中转 URL 解出真实目标地址。
            shot = run("/relay", platform_code="qwen")
            assert [c["url"] for c in shot["citations"]] == [
                "https://real.example/article?id=1"], shot["citations"]
            assert shot["citation_status"] == "complete", shot

            # 5) 平台自身链接、静态资源被过滤。
            shot = run("/filters", platform_code="qwen")
            assert [c["url"] for c in shot["citations"]] == [
                "https://news.example.com/good"], shot["citations"]

            # 6) DOM 与接口同一文章只保留一条。
            shot = run("/dedupe", platform_code="qwen")
            assert [c["url"] for c in shot["citations"]] == [
                "https://news.example.com/a"], shot["citations"]
            assert shot["citation_expected_count"] == 1, shot

            # 7) 页面声明 17 篇但只提取 0 篇 → extract_failed + 诊断包。
            diag_root = root / "diag"
            shot = run("/extract-failed", platform_code="qwen",
                       diagnostics_tag="1794384376582402823",
                       diagnostics_root=diag_root)
            assert shot["citation_status"] == "extract_failed", shot
            assert shot["citation_expected_count"] == 17, shot
            assert shot["citation_extracted_count"] == 0, shot
            assert "17" in (shot["citation_warning"] or ""), shot
            assert shot["diagnostics_dir"], shot
            diag = Path(shot["diagnostics_dir"])
            for name in ("screenshot.png", "page.html", "source_dom.html",
                         "network-summary.json", "extract-result.json"):
                assert (diag / name).exists(), (name, list(diag.iterdir()))
            result = json.loads((diag / "extract-result.json").read_text("utf-8"))
            assert result["citation_status"] == "extract_failed", result

            # 8) 页面声明 0 篇且提取 0 篇 → empty，不报错。
            shot = run("/empty", platform_code="qwen")
            assert shot["ok"] is True, shot
            assert shot["citation_status"] == "empty", shot
            assert shot["citations"] == [], shot

            # 8.1) 只有 search_results、没有来源容器：搜索对象不得当信源。
            shot = run("/search-only", platform_code="qwen")
            assert shot["citations"] == [], shot["citations"]
            assert shot["citation_status"] == "extract_failed", shot

            # 8.2) 同时有 search_results 和 sources：只取 sources。
            shot = run("/search-sources", platform_code="qwen")
            assert [c["url"] for c in shot["citations"]] == [
                "https://real.example.com/y"], shot["citations"]
            assert shot["citation_expected_count"] == 1, shot
            assert shot["citation_extracted_count"] == 1, shot
            assert shot["citation_extra_count"] == 0, shot

            # 8.3) 提取数超过声明数：记录 extra_count，并落诊断包列出多出来源
            extra_diag = root / "diag-extra"
            shot = run("/extra", platform_code="qwen",
                       diagnostics_tag="extra-test",
                       diagnostics_root=extra_diag)
            assert shot["citation_expected_count"] == 1, shot
            assert shot["citation_extracted_count"] == 2, shot
            assert shot["citation_extra_count"] == 1, shot
            assert shot["citation_status"] == "complete", shot
            diag_dir = Path(shot["diagnostics_dir"])
            result = json.loads((diag_dir / "extract-result.json").read_text("utf-8"))
            assert result["citation_extra_count"] == 1, result
            extra_urls = {c["url"] for c in result["extra_citations"]}
            assert extra_urls == {"https://real.example.com/z"}, result["extra_citations"]

            # 9/10) 提取失败不清空旧信源；新提取更多时才替换。
            assert should_replace_citations(0, 5) is False
            assert should_replace_citations(5, 5) is False
            assert should_replace_citations(6, 5) is True

            # 分享页接口/DOM 的标题在入库时保留，不再一律写成域名。
            cites = citations_from_items(
                [{"url": "https://news.example.com/a", "title": "真实标题"}],
                "https://qianwen.my.cn/s/1", "qwen")
            assert len(cites) == 1 and cites[0].title == "真实标题", cites
            assert cites[0].domain == "news.example.com", cites

        # 纯函数：声明数量解析与状态判定。
        assert _parse_declared_count("已完成思考，参考了 8 篇资料") == 8
        assert _parse_declared_count("17 篇来源") == 17
        assert _parse_declared_count("共参考 13 篇资料") == 13
        # 页面同时出现“共参考 28 篇资料”和“23 篇来源”时，以更具体的来源数为准
        assert _parse_declared_count("共参考 28 篇资料\n23篇来源") == 23
        assert _parse_declared_count("没有任何来源声明") is None
        assert _citation_status(None, 0)[0] == "empty"
        assert _citation_status(0, 0)[0] == "empty"
        assert _citation_status(0, 2)[0] == "complete"
        assert _citation_status(17, 0)[0] == "extract_failed"
        assert _citation_status(17, 10)[0] == "partial"
        assert _citation_status(17, 17)[0] == "complete"
        # 非平台域名的普通 ?url= 参数不误改。
        plain = "https://news.example.com/article?url=https%3A%2F%2Fother.example%2Fb"
        assert _unwrap_relay_url(plain) == plain, plain
        # 千问中转链接递归解析。
        relay = ("https://qianwen.my.cn/transfer?url=https%3A%2F%2Freal.example%2Fa"
                 "%3Fid%3D1")
        assert _unwrap_relay_url(relay, platform_code="qwen") == \
            "https://real.example/a?id=1"
    finally:
        server.shutdown()
    print("qwen share citations: OK")


if __name__ == "__main__":
    main()
