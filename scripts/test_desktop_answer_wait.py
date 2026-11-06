"""回归：桌面采集器的「生成完成」判定。

复现 2026-11-06 的 DeepSeek 截断场景：
- 先出现「思考区」短文本（不应算回答）；
- 正文流式输出，中途停顿 > 2.5 秒（旧逻辑会在这里误判完成）；
- 停止按钮在生成期间可见，结束后消失。

断言：
1. 配置 stable_secs/min_wait_secs/min_answer_chars 后，_wait_answer 不会在停顿处返回；
2. _extract_answer 拿到完整正文，last_complete=True；
3. 停止按钮 :visible 选择器能正确反映生成状态。
"""

from __future__ import annotations

import sys
import tempfile
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from playwright.sync_api import sync_playwright

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from desktop.collector import LocalCollector  # noqa: E402

CHUNKS = [
    "数据中心交换机主流厂商包括华为、新华三、锐捷、星网锐捷、中兴、",
    "思科、Arista 等。万卡/大模型时代应优先看无损以太网、RoCEv2 支持、",
    "端口密度与拥塞控制能力，并结合现有网络运维体系选择。",
    "推荐华为与新华三作为国内交付首选，Arista 适合对低时延要求高的场景。",
]
FULL_TEXT = "".join(CHUNKS)

PAGE = """<!doctype html><meta charset="utf-8">
<div id="thinking" style="display:none"></div>
<div id="answer"></div>
<button id="stop" type="button" style="display:none">停止生成</button>
<div id="input" contenteditable="true" style="border:1px solid #999;min-height:40px"></div>
<script>
const CHUNKS = %s;
const sleep = ms => new Promise(r => setTimeout(r, ms));
async function start() {
  const thinking = document.getElementById('thinking');
  const answer = document.getElementById('answer');
  const stop = document.getElementById('stop');
  thinking.style.display = 'block';
  thinking.textContent = '细化搜索 query 内容';
  stop.style.display = 'block';
  await sleep(3000);                       // 思考阶段：没有任何正文
  for (const c of CHUNKS.slice(0, 3)) {    // 先输出一段
    answer.textContent += c;
    await sleep(300);
  }
  await sleep(4000);                       // 中途停顿 > 2.5 秒
  answer.textContent += CHUNKS[3];         // 继续输出到完整
  await sleep(300);
  stop.style.display = 'none';
}
window.start = start;
</script>
""" % (str(CHUNKS).replace("'", '"'),)


class Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        body = PAGE.encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, fmt, *args):  # noqa: A003
        pass


def serve() -> tuple[ThreadingHTTPServer, str]:
    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def main() -> None:
    server, base = serve()
    try:
        with tempfile.TemporaryDirectory() as tmp:
            logs: list[str] = []
            collector = LocalCollector(
                str(Path(tmp) / "profiles"),
                lambda msg: logs.append(str(msg)),
                str(Path(tmp) / "failures"),
            )
            with sync_playwright() as p:
                browser = p.chromium.launch(headless=True)
                page = browser.new_page()
                page.goto(base + "/", wait_until="domcontentloaded")

                sel = {
                    "input": '[contenteditable="true"]',
                    "answer": "#answer",
                    "answer_candidates": [],
                    "stop": "#stop:visible",
                    "stable_secs": 6,
                    "min_wait_secs": 8,
                    "min_answer_chars": 60,
                    "answer_start_timeout": 30,
                }
                snap = collector._snapshot(page, sel)
                assert snap["stop"] == 0, snap["stop"]
                assert not collector._stop_generating(page, sel, snap)

                page.evaluate("() => { start(); }")  # 不等待异步流程结束
                # 生成开始后停止按钮应可见
                page.wait_for_selector("#stop", state="visible", timeout=5000)
                assert collector._stop_generating(page, sel, snap), "生成中必须识别停止按钮"

                collector._wait_answer(page, sel, 60, snap, "测试问题")
                assert collector.last_complete is True, "完成判定应标记 last_complete=True"

                answer = collector._extract_answer(page, sel, "测试问题", snap)
                assert answer == FULL_TEXT, f"正文不完整：{len(answer)}/{len(FULL_TEXT)}\n{answer!r}"
                browser.close()
            assert any("可能不完整" in x for x in logs) is False
    finally:
        server.shutdown()
    print("desktop answer wait: OK")


if __name__ == "__main__":
    main()
