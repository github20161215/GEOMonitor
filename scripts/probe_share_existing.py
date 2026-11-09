"""只读验证：打开已有元宝会话，不提问，只点分享/复制验证 ShareUrlCapturer。

用法：python scripts/probe_share_existing.py [conversation_id]
默认使用 2026-11-09 现场保存的会话 ID。
"""

from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from desktop.collector import LocalCollector, start_playwright  # noqa: E402

CONV_ID = "0Rvksbo4xwe"
BASE_URL = "https://yuanbao.tencent.com/chat/"


def app_dir() -> str:
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                        "AnswerBitCollector")


def main() -> None:
    conv_id = (sys.argv[1] if len(sys.argv) > 1 else CONV_ID).strip()
    url = BASE_URL + conv_id
    base = app_dir()
    out_dir = os.path.join(base, "probes",
                           time.strftime("%Y%m%d-%H%M%S") + "-yuanbao-existing-share")
    os.makedirs(out_dir, exist_ok=True)
    collector = LocalCollector(os.path.join(base, "profiles"), print,
                               failures_root=os.path.join(base, "failures"))
    cfg = {"code": "yuanbao", "name": "元宝", "chat_url": "https://yuanbao.tencent.com/chat"}
    sel = collector.selectors_for(cfg)
    pw = None
    ctx = None
    result: dict = {"url": url, "conversation_id": conv_id}
    try:
        pw, flavor = start_playwright(prefer_patchright=True)
        print(f"浏览器驱动：{flavor}")
        ctx = collector.launch_context(pw, "yuanbao", headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto("https://yuanbao.tencent.com/chat", wait_until="domcontentloaded",
                  timeout=60000)
        page.wait_for_timeout(3500)
        try:
            item = page.locator(
                f'.yb-recent-conv-list__item[data-conversation-id="{conv_id}"]').first
            if item.count() == 0:
                item = page.locator('.yb-recent-conv-list__item').first
            item.click(timeout=5000)
            page.wait_for_timeout(4000)
        except Exception as exc:  # noqa: BLE001
            print("最近会话打开失败：", str(exc)[:200])
        print("最终 URL：", page.url)
        result["url"] = page.url
        try:
            answer = page.locator(".agent-chat__list__item__content")
            answer.last.wait_for(state="visible", timeout=20000)
            text = (answer.last.inner_text(timeout=5000) or "").strip()
        except Exception as exc:  # noqa: BLE001
            text = ""
            print("未找到回答正文：", str(exc)[:200])
        result["answer_chars"] = len(text)
        print("回答字数：", len(text))
        if len(text) < 20:
            result["error"] = "answer_not_found"
            with open(os.path.join(out_dir, "page.html"), "w", encoding="utf-8") as f:
                f.write(page.content())
            print("页面已保存：", out_dir)
            return
        share_url = collector._extract_share_url(
            page, sel, cfg["chat_url"], "yuanbao")
        result["share_url"] = share_url
        result["share_capture"] = collector.last_share_capture
        print("分享链接：", share_url)
        print(json.dumps(collector.last_share_capture, ensure_ascii=False, indent=2))
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:
                pass
        with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
            json.dump(result, f, ensure_ascii=False, indent=2)
        print("结果已保存：", out_dir)


if __name__ == "__main__":
    main()
