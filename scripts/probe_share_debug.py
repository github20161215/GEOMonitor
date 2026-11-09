"""元宝真实分享面板现场调试：定位入口/弹窗/网络接口/剪贴板。

用法：python scripts/probe_share_debug.py [yuanbao]
会真实提问一次；结果保存到 %APPDATA%/AnswerBitCollector/probes/<时间>-<平台>-share-debug/。
"""

from __future__ import annotations

import json
import os
import sys
import time

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from desktop.collector import LocalCollector, start_playwright  # noqa: E402
from shared.share_capture import ShareUrlCapturer  # noqa: E402

CHAT_URLS = {
    "yuanbao": "https://yuanbao.tencent.com/chat",
    "deepseek": "https://chat.deepseek.com",
    "qwen": "https://www.qianwen.com/",
    "doubao": "https://www.doubao.com/chat/",
    "kimi": "https://www.kimi.com/",
}


def app_dir() -> str:
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                        "AnswerBitCollector")


VISIBLE_JS = """
() => {
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.display !== 'none'
      && cs.visibility !== 'hidden' && Number(cs.opacity || 1) > 0.05;
  };
  const out = [];
  for (const el of document.querySelectorAll(
      '[role="dialog"], [role="menu"], [class*="popover"], [class*="modal"], '
      + '[class*="share"], [class*="menu"], [class*="hyc-"]')) {
    if (!vis(el)) continue;
    out.push({
      tag: el.tagName, cls: String(el.className || '').slice(0, 200),
      aria: el.getAttribute('aria-label') || '',
      text: (el.innerText || '').replace(/\\s+/g, ' ').slice(0, 600),
      html: el.outerHTML.slice(0, 3000),
    });
  }
  const copy = [...document.querySelectorAll(
      '[aria-label*="复制"], [class*="copy"], button')]
    .filter(vis).map(el => ({
      tag: el.tagName, cls: String(el.className || '').slice(0, 160),
      aria: el.getAttribute('aria-label') || '',
      text: (el.innerText || '').replace(/\\s+/g, ' ').slice(0, 200),
      html: el.outerHTML.slice(0, 1000),
    })).slice(0, 40);
  return {panels: out.slice(0, 30), copy};
}
"""

TRIGGER_JS = """
() => {
  const vis = el => {
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.display !== 'none'
      && cs.visibility !== 'hidden';
  };
  return [...document.querySelectorAll('[aria-label*="分享"], button')]
    .filter(vis).map(el => ({
      tag: el.tagName, cls: String(el.className || '').slice(0, 160),
      aria: el.getAttribute('aria-label') || '',
      text: (el.innerText || '').replace(/\\s+/g, ' ').slice(0, 120),
      html: el.outerHTML.slice(0, 600),
    })).slice(0, 30);
}
"""


def main() -> None:
    code = (sys.argv[1] if len(sys.argv) > 1 else "yuanbao").strip()
    if code not in CHAT_URLS:
        raise SystemExit("平台必须是：" + ", ".join(CHAT_URLS))
    question = (sys.argv[2] if len(sys.argv) > 2
                else "数据中心交换机主流厂商有哪些？").strip()
    base = app_dir()
    out_dir = os.path.join(base, "probes",
                           time.strftime("%Y%m%d-%H%M%S") + f"-{code}-share-debug")
    os.makedirs(out_dir, exist_ok=True)
    print(f"输出目录：{out_dir}")
    collector = LocalCollector(os.path.join(base, "profiles"), print,
                               failures_root=os.path.join(base, "failures"))
    cfg = {"code": code, "name": code, "chat_url": CHAT_URLS[code], "timeout": 300}
    # 跳过 ask 自带的分享抓取，本次手动调试
    collector._extract_share_url = lambda *a, **k: ""
    pw = None
    ctx = None
    responses: list[dict] = []
    meta: dict = {"platform": code, "question": question}
    try:
        pw, flavor = start_playwright(prefer_patchright=True)
        print(f"浏览器驱动：{flavor}")
        ctx = collector.launch_context(pw, code, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        text, links = collector.ask(page, cfg, question, first=True)
        print("回答字数：", len(text or ""), "信源：", len(links or []))
        page.keyboard.press("Escape")
        page.wait_for_timeout(400)

        def on_response(resp) -> None:
            try:
                url = resp.url or ""
                if "share" in url.lower() or "general" in url.lower():
                    responses.append({
                        "url": url,
                        "status": int(resp.status or 0),
                        "ctype": (resp.headers or {}).get("content-type", ""),
                        "response": resp,
                    })
            except Exception:
                pass

        page.on("response", on_response)
        meta["triggers"] = page.evaluate(TRIGGER_JS)
        print("可见分享入口：", json.dumps(meta["triggers"], ensure_ascii=False)[:1000])

        capturer = ShareUrlCapturer(page, code, collector.selectors_for(cfg),
                                    cfg["chat_url"], log=print)
        print("标记回答范围：", capturer._mark_answer_scope())
        scope = page.evaluate(
            "() => (document.querySelector('[data-ab-share-scope]') || {}).outerHTML?.slice(0, 2000) || ''")
        meta["scope_html"] = scope
        print("范围 HTML：", (scope or "")[:800])
        print("点击分享入口：", capturer._click_share_trigger())
        page.wait_for_timeout(1600)
        meta["after_click"] = page.evaluate(VISIBLE_JS)
        print("点击后可见面板：",
              json.dumps(meta["after_click"], ensure_ascii=False)[:3000])
        print("点击复制：", capturer._click_copy())
        page.wait_for_timeout(1200)
        capturer._grant_clipboard()
        try:
            meta["clipboard"] = page.evaluate(
                """async (timeout) => {
                    try {
                        const read = Promise.resolve(navigator.clipboard.readText())
                          .catch(() => "");
                        return await Promise.race([
                          read,
                          new Promise(resolve => setTimeout(() => resolve(""), timeout)),
                        ]);
                    } catch (e) { return ""; }
                }""", 1500)
        except Exception:
            meta["clipboard"] = ""
        print("剪贴板：", repr(meta["clipboard"]))
        page.wait_for_timeout(700)
        resp_out = []
        for item in responses:
            row = {k: item[k] for k in ("url", "status", "ctype")}
            try:
                body = item["response"].body()
                row["body"] = body.decode("utf-8", "replace")[:3000]
            except Exception as exc:  # noqa: BLE001
                row["body_error"] = str(exc)[:200]
            resp_out.append(row)
        meta["responses"] = resp_out
        print("分享相关响应：",
              json.dumps([{k: r.get(k) for k in ("url", "status", "ctype", "body_error")}
                          for r in resp_out], ensure_ascii=False)[:2000])
        meta["after_copy"] = page.evaluate(VISIBLE_JS)
        with open(os.path.join(out_dir, "page.html"), "w", encoding="utf-8") as f:
            f.write(page.content())
        with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        print("已保存：", out_dir)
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


if __name__ == "__main__":
    main()
