"""采集平台现场取样：抓「思考中 / 生成中 / 生成完成」三个时刻的 DOM。

用途（2026-11-06 豆包改版、DeepSeek 截断排查）：
  python scripts/probe_platform_dom.py deepseek "数据中心交换机主流厂商有哪些？"
  python scripts/probe_platform_dom.py doubao "..."

会使用本机 %APPDATA%\\AnswerBitCollector\\profiles\\<平台> 的登录态，
运行前请先关闭 AnswerBit 采集小组件，避免 profile 被占用。

输出到 %APPDATA%\\AnswerBitCollector\\probes\\<时间>-<平台>\\：
  - dom_3s.html / dom_10s.html / dom_30s.html / dom_60s.html / dom_final.html
  - meta.json（各候选选择器的数量/可见性/文本长度时间序列）
控制台同时打印每个采样点的候选选择器命中情况。
"""

from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from desktop.collector import LocalCollector, start_playwright  # noqa: E402

CHAT_URLS = {
    "deepseek": "https://chat.deepseek.com/",
    "doubao": "https://www.doubao.com/chat/",
    "qwen": "https://www.qianwen.com/",
    "kimi": "https://www.kimi.com/",
    "yuanbao": "https://yuanbao.tencent.com/chat",
}

# 候选选择器：覆盖「停止按钮」「正文容器」「新对话」
PROBES = {
    "stop": [
        '[data-testid*="stop"]',
        '[data-testid*="break"]',
        '[aria-label*="停止"]',
        'button:has-text("停止")',
        '[class*="stop"]',
    ],
    "answer": [
        ".ds-assistant-message-main-content",
        ".ds-markdown",
        "[class*='markdown']",
        '[data-testid="receive_message"]',
        '[data-testid="receive_message"] [class*="md-box-root"]',
        '[data-testid="receive_message"] [data-testid="message_text_content"]',
        '[data-testid="message_text_content"]',
        "main",
    ],
    "new_chat": ["text=新对话", 'text="新建对话"'],
}
SNAP_SECONDS = (3, 10, 30, 60, 120)


def app_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AnswerBitCollector")


def sample(page) -> dict:
    out: dict = {}
    for group, selectors in PROBES.items():
        out[group] = {}
        for sel in selectors:
            try:
                loc = page.locator(sel)
                count = loc.count()
            except Exception as exc:  # noqa: BLE001
                out[group][sel] = {"error": str(exc)[:120]}
                continue
            visible = 0
            texts = []
            for idx in range(min(count, 5)):
                try:
                    node = loc.nth(idx)
                    if node.is_visible():
                        visible += 1
                    txt = (node.inner_text(timeout=800) or "").strip()
                    if txt:
                        texts.append(len(txt))
                except Exception:  # noqa: BLE001
                    continue
            out[group][sel] = {
                "count": count,
                "visible": visible,
                "text_lens": texts,
            }
    try:
        out["url"] = page.url
    except Exception:  # noqa: BLE001
        out["url"] = ""
    return out


def main() -> None:
    if len(sys.argv) < 2 or sys.argv[1] not in CHAT_URLS:
        print("用法：python scripts/probe_platform_dom.py <deepseek|doubao|qwen|kimi|yuanbao> [问题]")
        raise SystemExit(2)
    code = sys.argv[1]
    question = sys.argv[2] if len(sys.argv) > 2 else "数据中心交换机主流厂商有哪些？"
    url = CHAT_URLS[code]
    base = app_dir()
    profiles = os.path.join(base, "profiles")
    out_dir = os.path.join(base, "probes", time.strftime("%Y%m%d-%H%M%S") + f"-{code}")
    os.makedirs(out_dir, exist_ok=True)
    print(f"取样目录：{out_dir}")
    print(f"平台：{code} · 入口：{url}")
    print("提示：运行前请关闭 AnswerBit 采集小组件")

    collector = LocalCollector(profiles, print, os.path.join(base, "probes"))
    cfg = {"code": code, "name": code, "chat_url": url}
    sel = collector.selectors_for(cfg)
    print(f"生效选择器：{json.dumps(sel, ensure_ascii=False)}")

    pw, flavor = start_playwright()
    print(f"浏览器驱动：{flavor}")
    ctx = None
    meta = {"platform": code, "url": url, "question": question, "samples": {}}
    try:
        ctx = collector.launch_context(pw, code, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(3000)
        try:
            collector.ensure_page_ready(page, cfg, timeout=30)
        except Exception as exc:  # noqa: BLE001
            print(f"页面就绪检测失败（继续取样）：{exc}")
        input_ctx = collector._fill_input(page, sel, question)
        page.wait_for_timeout(800)
        collector._send(page, sel, input_ctx=input_ctx, code=code)
        started = time.time()
        print(f"已发送，开始取样：{time.strftime('%H:%M:%S')}")

        next_snap = 0
        while time.time() - started < 150:
            elapsed = time.time() - started
            data = sample(page)
            meta["samples"][f"{int(elapsed)}s"] = data
            stop_vis = sum(v.get("visible", 0) for v in data.get("stop", {}).values() if isinstance(v, dict))
            ans_lens = []
            for name, v in data.get("answer", {}).items():
                if isinstance(v, dict):
                    ans_lens.extend(v.get("text_lens") or [])
            print(f"[{int(elapsed):3d}s] 停止候选可见={stop_vis} 正文候选长度={sorted(ans_lens, reverse=True)[:4]}")
            while next_snap < len(SNAP_SECONDS) and elapsed >= SNAP_SECONDS[next_snap]:
                name = f"dom_{SNAP_SECONDS[next_snap]}s.html"
                with open(os.path.join(out_dir, name), "w", encoding="utf-8") as f:
                    f.write(page.content())
                print(f"  已保存 {name}")
                next_snap += 1
            # 停止候选连续 8 秒不可见且已有正文，认为生成结束
            if elapsed > 10 and stop_vis == 0 and ans_lens and max(ans_lens) > 100:
                tail = [meta["samples"][k] for k in list(meta["samples"])[-8:]]
                if all(sum(v.get("visible", 0) for v in s.get("stop", {}).values() if isinstance(v, dict)) == 0
                       for s in tail):
                    print("检测到生成结束")
                    break
            time.sleep(1.0)

        with open(os.path.join(out_dir, "dom_final.html"), "w", encoding="utf-8") as f:
            f.write(page.content())
        try:
            with open(os.path.join(out_dir, "final.txt"), "w", encoding="utf-8") as f:
                f.write(page.inner_text("body", timeout=5000))
        except Exception:  # noqa: BLE001
            pass
        with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        print(f"完成：{out_dir}")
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
