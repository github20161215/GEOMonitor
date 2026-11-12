"""回归：DeepSeek / 豆包 / Kimi / 元宝 共用 MCP 分享页信源提取。

覆盖：
- 通用来源展开（aria-label「引用 N 篇资料作为参考」）；
- DOM a[href] / data-url / 相对链接（解析后按分享页自身域名过滤）；
- 各平台自有域名过滤（deepseek / doubao / moonshot / yuanbao）；
- XHR JSON 信源接口路径对所有平台都生效；
- 静态图片过滤。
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

from app.routers.mcp_api import _platform_from_url  # noqa: E402
from app.share_shot import capture  # noqa: E402

BODY = "这是一段用于稳定正文采样的通用回答正文。" * 20

PAGE = f"""<!doctype html><html><body>
  <div style="height:300px">{BODY}</div>
  <div id="toggle" aria-label="引用 3 篇资料作为参考"><span>参考来源</span></div>
  <div id="sources"></div>
  <script>
    document.querySelector('#toggle').addEventListener('click', () => {{
      document.querySelector('#sources').innerHTML =
        '<a href="https://news.example.com/a">外部文章 A</a>' +
        '<div data-url="https://data.example.com/b">外部文章 B</div>' +
        '<a href="/relative/self">站内相对链接</a>' +
        '<a href="https://chat.deepseek.com/share/self">DeepSeek 自身</a>' +
        '<a href="https://www.doubao.com/promo">豆包自身</a>' +
        '<a href="https://kimi.moonshot.cn/self">Kimi 自身</a>' +
        '<a href="https://yuanbao.tencent.com/self">元宝自身</a>' +
        '<img src="https://static.example.com/logo.png">';
    }});
    fetch('/api/sources').then(r => r.json());
  </script>
</body></html>"""

API_JSON = {
    "references": [
        {"url": "https://api.example.com/c", "title": "接口文章 C"},
        {"url": "https://chat.deepseek.com/api/self", "title": "接口 DeepSeek 自身"},
        {"url": "https://www.doubao.com/api/self", "title": "接口豆包自身"},
        {"url": "https://kimi.moonshot.cn/api/self", "title": "接口 Kimi 自身"},
        {"url": "https://yuanbao.tencent.com/api/self", "title": "接口元宝自身"},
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
        if path == "/share":
            self._send(PAGE, "text/html; charset=utf-8")
        elif path == "/api/sources":
            self._send(json.dumps(API_JSON, ensure_ascii=False), "application/json")
        else:
            self.send_response(404)
            self.end_headers()


def main() -> None:
    # 分享链接域名 → 平台代码（MCP 新建记录模式依赖它）
    assert _platform_from_url("https://chat.deepseek.com/share/x") == "deepseek"
    assert _platform_from_url("https://www.doubao.com/thread/x") == "doubao"
    assert _platform_from_url("https://kimi.com/share/x") == "kimi"
    assert _platform_from_url("https://kimi.moonshot.cn/share/x") == "kimi"
    assert _platform_from_url("https://qianwen.my.cn/share/chat/x") == "qwen"
    assert _platform_from_url("https://yuanbao.tencent.com/chat/x") == "yuanbao"
    assert _platform_from_url("https://yb.tencent.com/s/x") == "yuanbao"
    assert _platform_from_url("https://example.com/share/x") == ""

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    try:
        with tempfile.TemporaryDirectory(prefix="answerbit-plat-cite-") as tmp:
            root = Path(tmp)
            common = {"https://news.example.com/a", "https://data.example.com/b",
                      "https://api.example.com/c"}
            own = {
                "deepseek": {"https://chat.deepseek.com/share/self",
                             "https://chat.deepseek.com/api/self"},
                "doubao": {"https://www.doubao.com/promo",
                           "https://www.doubao.com/api/self"},
                "kimi": {"https://kimi.moonshot.cn/self",
                         "https://kimi.moonshot.cn/api/self"},
                "yuanbao": {"https://yuanbao.tencent.com/self",
                            "https://yuanbao.tencent.com/api/self"},
            }
            for code in ("deepseek", "doubao", "kimi", "yuanbao"):
                shot = capture(
                    base + "/share", root / f"{code}.png",
                    platform_code=code, max_wait_ms=4000, full_page=False)
                assert shot["ok"] is True, (code, shot)
                assert shot["source_toggle_clicked"] is True, (code, shot)
                urls = {c["url"] for c in shot["citations"]}
                missing = common - urls
                assert not missing, (code, "缺少通用信源", missing, urls)
                leaked = own[code] & urls
                assert not leaked, (code, "平台自身链接泄漏", leaked, urls)
                assert not any("static.example.com/logo.png" in u for u in urls), (
                    code, urls)
                assert "http://127.0.0.1" not in " ".join(urls), (code, urls)
                # 接口标题保留
                api = next(c for c in shot["citations"]
                           if c["url"] == "https://api.example.com/c")
                assert api["source"] == "api" and api["title"] == "接口文章 C", api
    finally:
        server.shutdown()
    print("share citations platforms: OK")


if __name__ == "__main__":
    main()
