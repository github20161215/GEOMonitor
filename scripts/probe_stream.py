"""现场取样：抓平台生成过程中的流式/JSON 响应。

用途（2026-11-06 网络层完成判定）
  python scripts/probe_stream.py deepseek "数据中心交换机主流厂商有哪些？"
  python scripts/probe_stream.py doubao "..."

会使用本机 %APPDATA%\\AnswerBitCollector\\profiles\\<平台> 的登录态；
运行前请关闭 AnswerBit 采集小组件，避免 profile 被占用。

输出到 %APPDATA%\\AnswerBitCollector\\probes\\<时间>-<平台>\\：
  - stream_<n>.txt      命中响应的原始 body
  - meta.json           每条响应的 URL / 方法 / 状态 / content-type / 大小 / 首 200 字
控制台同时打印候选 URL，用于确定 PLATFORM_SELECTORS 里的 stream_urls。
"""

from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from desktop.collector import LocalCollector, start_playwright  # noqa: E402
from desktop.stream_capture import _repair_encoding  # noqa: E402

CHAT_URLS = {
    "deepseek": "https://chat.deepseek.com/",
    "doubao": "https://www.doubao.com/chat/",
    "qwen": "https://www.qianwen.com/",
    "kimi": "https://www.kimi.com/",
    "yuanbao": "https://yuanbao.tencent.com/chat",
}

# 发现阶段：这些 URL 片段或 content-type 命中就落盘
URL_HINTS = ("completion", "stream", "chat", "conversation", "message", "sse")
CTYPE_HINTS = ("event-stream", "json")


def app_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AnswerBitCollector")


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in CHAT_URLS:
        print("用法：python scripts/probe_stream.py <deepseek|doubao|qwen|kimi|yuanbao> [问题]")
        raise SystemExit(2)
    code = sys.argv[1]
    question = sys.argv[2] if len(sys.argv) > 2 else "数据中心交换机主流厂商有哪些？"
    url = CHAT_URLS[code]
    base = app_dir()
    out_dir = os.path.join(base, "probes", time.strftime("%Y%m%d-%H%M%S") + f"-{code}-stream")
    os.makedirs(out_dir, exist_ok=True)
    print(f"取样目录：{out_dir}")
    print("提示：运行前请关闭 AnswerBit 采集小组件")

    collector = LocalCollector(os.path.join(base, "profiles"), print, os.path.join(base, "probes"))
    cfg = {"code": code, "name": code, "chat_url": url}
    sel = collector.selectors_for(cfg)

    pw, flavor = start_playwright()
    print(f"浏览器驱动：{flavor}")
    ctx = None
    records: list[dict] = []
    saved: set[str] = set()
    meta = {"platform": code, "url": url, "question": question, "responses": records}
    try:
        ctx = collector.launch_context(pw, code, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()

        def interesting(item) -> bool:
            low_url = (item.get("url") or "").lower()
            ctype = (item.get("content_type") or "").lower()
            return any(h in low_url for h in URL_HINTS) or any(h in ctype for h in CTYPE_HINTS)

        def on_response(resp):
            try:
                records.append({
                    "url": resp.url or "",
                    "status": int(resp.status or 0),
                    "content_type": (resp.headers or {}).get("content-type", ""),
                    "response": resp,
                    "read": False,
                })
                if len(records) > 80:
                    records.pop(0)
            except Exception:  # noqa: BLE001
                pass

        page.on("response", on_response)
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        try:
            collector.ensure_page_ready(page, cfg, timeout=30)
        except Exception as exc:  # noqa: BLE001
            print(f"页面就绪检测失败（继续取样）：{exc}")
        input_ctx = collector._fill_input(page, sel, question)
        page.wait_for_timeout(800)
        collector._send(page, sel, input_ctx=input_ctx, code=code)
        print(f"已发送，开始取样：{time.strftime('%H:%M:%S')}")

        started = time.time()
        while time.time() - started < 150:
            page.wait_for_timeout(500)
            for item in records:
                if item["read"]:
                    continue
                item["read"] = True
                if not interesting(item):
                    continue
                try:
                    resp = item["response"]
                    body = resp.body()
                except Exception as exc:  # noqa: BLE001
                    item["error"] = str(exc)[:200]
                    continue
                body = _repair_encoding(body or b"", item.get("content_type") or "")
                item["body"] = body
                item["size"] = len(body)
                head = body[:200].decode("utf-8", "replace")
                print(
                    f"[{int(time.time() - started):3d}s] {item['status']} "
                    f"{item.get('content_type', '')[:40]} {item.get('size', 0):>7}B "
                    f"{item['url'][:110]}"
                )
                if item.get("size", 0) > 200:
                    name = f"stream_{len(saved) + 1:02d}.txt"
                    with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
                        f.write(body.decode("utf-8", "replace"))
                    item["file"] = name
                    item["head"] = head
                    saved.add(item["url"])
            if time.time() - started > 20 and saved:
                # 至少抓到一条流后，再等 8 秒没有新的大响应就结束
                recent = [x for x in records if x.get("size", 0) > 200 and x["read"]]
                if recent and time.time() - started > 40:
                    break

        with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(
                {
                    "platform": code,
                    "url": url,
                    "question": question,
                    "responses": [
                        {k: v for k, v in r.items() if k not in ("response", "body")}
                        for r in records
                    ],
                },
                f,
                ensure_ascii=False,
                indent=2,
            )
        print(f"完成：{out_dir}（命中 {len(saved)} 条流）")
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
        try:
            pw.stop()
        except Exception:  # noqa: BLE001
            pass


if __name__ == "__main__":
    main()
