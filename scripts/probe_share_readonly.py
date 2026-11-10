"""只读分享入口探测：打开已有会话，不提问，可选执行真实分享抓取。

用法：
  python scripts/probe_share_readonly.py deepseek <会话URL>
  python scripts/probe_share_readonly.py qwen <会话URL> --capture
  python scripts/probe_share_readonly.py kimi <会话URL> --resolve
  python scripts/probe_share_readonly.py kimi <会话URL> --inspect --capture

不带 --capture 时只定位回答容器、枚举工具栏按钮并读取 hover tooltip，
不点击任何按钮。带 --capture 才会调用 ShareUrlCapturer（会创建公开分享链接）。
所有过程不发送新问题；结果保存到
%APPDATA%/AnswerBitCollector/probes/<时间>-<平台>-readonly-share/。
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
import time
import traceback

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

# 已有会话直链失效时，用最近会话列表打开一条（只读，不提问）。
RECENT_ITEM_SELECTORS = {
    "yuanbao": ".yb-recent-conv-list__item",
}


def app_dir() -> str:
    return os.path.join(os.environ.get("APPDATA") or os.path.expanduser("~"),
                        "AnswerBitCollector")


INSPECT_JS = """
(scopeSel) => {
  const vis = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0 && cs.display !== 'none'
      && cs.visibility !== 'hidden' && Number(cs.opacity || 1) > 0.05;
  };
  const scope = document.querySelector(scopeSel);
  if (!scope) return {ok: false};
  let root = scope;
  const chain = [];
  for (let i = 0; i < 4 && root; i++) {
    chain.push({
      tag: root.tagName,
      cls: String(root.className || '').slice(0, 160),
      testid: root.getAttribute('data-testid') || '',
    });
    root = root.parentElement;
  }
  const containers = [scope];
  let cur = scope;
  for (let i = 0; i < 3 && cur; i++) {
    cur = cur.parentElement;
    if (cur) containers.push(cur);
  }
  const seen = new Set();
  const controls = [];
  for (const c of containers) {
    for (const el of c.querySelectorAll(
        'button, [role="button"], [aria-label], [title]')) {
      if (!vis(el) || seen.has(el)) continue;
      seen.add(el);
      controls.push({
        tag: el.tagName,
        cls: String(el.className || '').slice(0, 120),
        aria: el.getAttribute('aria-label') || '',
        title: el.getAttribute('title') || '',
        text: (el.innerText || '').replace(/\\s+/g, ' ').slice(0, 80),
      });
    }
  }
  const tooltips = [...document.querySelectorAll(
      '[role="tooltip"], [class*="tooltip"], [class*="Tooltip"]')]
    .filter(vis).map(el => (el.innerText || el.textContent || '')
      .replace(/\\s+/g, ' ').trim().slice(0, 80));
  return {
    ok: true,
    chain,
    controls: controls.slice(-60),
    control_count: controls.length,
    tooltips,
    answer_chars: (document.querySelector(scopeSel)?.innerText || '').length,
  };
}
"""

def hover_tooltips(capturer, page) -> list[dict]:
    """按生产代码的识别顺序逐个 hover，只读记录每个按钮的 tooltip。"""
    out: list[dict] = []
    for depth, container in enumerate(capturer._scope_containers()):
        try:
            controls = container.locator(
                'button, [role="button"], [aria-label], [title], .ds-button')
            count = controls.count()
        except Exception:  # noqa: BLE001
            continue
        for i in range(max(0, count - 40), count):
            item = controls.nth(i)
            try:
                if not item.is_visible():
                    continue
                page.mouse.move(1, 1)
                # 与生产路径一致：旧 tooltip 未消失时只接受新出现/变化的 tooltip。
                cleared = capturer._wait_tooltips_clear()
                baseline = set() if cleared else capturer._tooltip_state()
                item.hover(timeout=700)
                page.wait_for_timeout(220)
                tip = capturer._tooltip_for_control(item, baseline)
                out.append({
                    "depth": depth,
                    "index": i,
                    "class": (item.get_attribute("class") or "")[:100],
                    "aria": item.get_attribute("aria-label") or "",
                    "title": item.get_attribute("title") or "",
                    "text": (item.inner_text(timeout=300) or "")[:60],
                    "tooltip": tip[:100],
                })
            except Exception:  # noqa: BLE001
                continue
    return out


def resolve_trigger(capturer, page) -> dict:
    """只 hover 定位，不点击：验证真实页面会被哪个控件命中。"""
    containers = capturer._scope_containers()
    boundary = []
    for node in containers:
        try:
            boundary.append(node.evaluate(
                """el => ({
                  tag: el.tagName,
                  cls: String(el.className || '').slice(0, 120),
                  testid: el.getAttribute('data-testid') || '',
                })"""))
        except Exception:
            pass
    item = capturer._find_control_by_tooltip(("分享",))
    if item is None:
        more = capturer._find_more_control()
        more_info = None
        if more is not None:
            try:
                more_info = more.evaluate(
                    """el => ({
                      tag: el.tagName,
                      cls: String(el.className || '').slice(0, 120),
                      text: (el.innerText || '').slice(0, 40),
                      testid: el.getAttribute('data-testid') || '',
                    })""")
            except Exception:
                pass
        return {"found": False, "boundary": boundary, "more": more_info}
    info = item.evaluate(
        """el => ({
          tag: el.tagName,
          cls: String(el.className || '').slice(0, 120),
          aria: el.getAttribute('aria-label') || '',
          title: el.getAttribute('title') || '',
          text: (el.innerText || '').slice(0, 40),
          testid: el.getAttribute('data-testid') || '',
          rect: (() => { const r = el.getBoundingClientRect();
            return [Math.round(r.left), Math.round(r.top),
                    Math.round(r.width), Math.round(r.height)]; })(),
        })""")
    return {
        "found": True,
        "control": info,
        "is_link": capturer._is_link(item),
        "boundary": boundary,
        "tooltip": capturer._tooltip_for_control(item),
    }


def _norm_text(text: str) -> str:
    return " ".join((text or "").split())


def _answer_text_in(root, capturer) -> str:
    """在消息容器内优先取回答正文，取不到再退回容器全文。"""
    for selector in capturer._answer_selectors():
        try:
            loc = root.locator(selector)
            count = loc.count()
            best = ""
            for i in range(count):
                node = loc.nth(i)
                try:
                    if not node.is_visible():
                        continue
                    text = _norm_text(node.inner_text(timeout=2000))
                except Exception:  # noqa: BLE001
                    continue
                if len(text) > len(best):
                    best = text
            if len(best) >= 20:
                return best
        except Exception:  # noqa: BLE001
            continue
    try:
        return _norm_text(root.inner_text(timeout=2000))
    except Exception:  # noqa: BLE001
        return ""


def _node_has_answer(node, capturer) -> bool:
    for selector in capturer._answer_selectors():
        try:
            if node.locator(selector).count():
                return True
        except Exception:  # noqa: BLE001
            continue
    return False


def collect_answer_evidence(capturer) -> dict:
    """记录当前/上一条回答文本及哈希，用于 URL 归属和“未发新问题”校验。"""
    page = capturer.page
    scope = page.locator('[data-ab-share-scope="1"]')
    current_scope_text = ""
    current_answer = ""
    if scope.count():
        try:
            current_scope_text = _norm_text(scope.last.inner_text(timeout=2000))
        except Exception:  # noqa: BLE001
            pass
        current_answer = _answer_text_in(scope.last, capturer)

    message_count = 0
    previous_answer = ""
    previous_message_text = ""
    for selector in capturer.adapter.message_selectors:
        try:
            nodes = page.locator(selector)
            count = nodes.count()
            visible_indices: list[int] = []
            current_pos = -1
            for i in range(count):
                node = nodes.nth(i)
                try:
                    if not node.is_visible():
                        continue
                except Exception:  # noqa: BLE001
                    continue
                visible_indices.append(i)
                try:
                    # 标记节点可能就是消息容器自身（DeepSeek/Kimi/豆包）。
                    contains = node.evaluate(
                        "(el, s) => el.matches(s) || !!el.querySelector(s)",
                        '[data-ab-share-scope="1"]')
                except Exception:  # noqa: BLE001
                    contains = False
                if contains:
                    current_pos = len(visible_indices) - 1
            if current_pos < 0:
                continue
            message_count = len(visible_indices)
            # 向前找最近一条含回答正文的消息，避免把用户提问当成上一条回答。
            for pos in range(current_pos - 1, -1, -1):
                prev = nodes.nth(visible_indices[pos])
                text = _norm_text(prev.inner_text(timeout=2000))
                if _node_has_answer(prev, capturer):
                    previous_message_text = text
                    previous_answer = _answer_text_in(prev, capturer)
                    break
            if not previous_message_text and current_pos > 0:
                prev = nodes.nth(visible_indices[current_pos - 1])
                previous_message_text = _norm_text(prev.inner_text(timeout=2000))
            break
        except Exception:  # noqa: BLE001
            continue
    return {
        "current_answer": current_answer,
        "current_scope_text": current_scope_text,
        "current_chars": len(current_answer),
        "current_sha256": hashlib.sha256(
            current_answer.encode("utf-8")).hexdigest(),
        "previous_answer": previous_answer,
        "previous_message_text": previous_message_text,
        "previous_chars": len(previous_answer),
        "message_count": message_count,
    }


def main() -> None:
    argv = [a for a in sys.argv[1:] if not a.startswith("--")]
    caps = {a for a in sys.argv[1:] if a.startswith("--")}
    if len(argv) < 2 or argv[0] not in CHAT_URLS:
        raise SystemExit("用法: python scripts/probe_share_readonly.py "
                         + "|".join(CHAT_URLS)
                         + " <已有会话URL> [--recent] [--inspect] [--hover] "
                         + "[--resolve] [--capture]")
    code, url = argv[0], argv[1]
    do_inspect = (not caps or "--inspect" in caps or "--hover" in caps
                  or "--resolve" in caps or "--capture" in caps)
    do_capture = "--capture" in caps
    do_hover = "--hover" in caps
    do_resolve = "--resolve" in caps
    do_recent = "--recent" in caps

    base = app_dir()
    out_dir = os.path.join(
        base, "probes", time.strftime("%Y%m%d-%H%M%S") + f"-{code}-readonly-share")
    os.makedirs(out_dir, exist_ok=True)
    print(f"输出目录：{out_dir}")
    print(f"平台：{code} · 会话：{url}")

    collector = LocalCollector(os.path.join(base, "profiles"), print,
                               failures_root=os.path.join(base, "failures"))
    cfg = {"code": code, "name": code, "chat_url": CHAT_URLS[code], "timeout": 300}
    sel = collector.selectors_for(cfg)
    meta: dict = {"platform": code, "url": url, "started": time.strftime("%Y-%m-%d %H:%M:%S")}
    pw = None
    ctx = None
    try:
        pw, flavor = start_playwright(prefer_patchright=True)
        print(f"浏览器驱动：{flavor}")
        ctx = collector.launch_context(pw, code, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        page.goto(url, wait_until="domcontentloaded", timeout=60000)
        page.wait_for_timeout(6000)
        if do_recent and code in RECENT_ITEM_SELECTORS:
            try:
                selector = RECENT_ITEM_SELECTORS[code]
                count = page.locator(selector).count()
                print(f"最近会话数：{count}")
                page.locator(selector).first.click(timeout=5000)
                page.wait_for_timeout(5000)
                print("已打开最近会话：", page.url)
                meta["opened_recent"] = True
            except Exception as exc:  # noqa: BLE001
                print("打开最近会话失败：", str(exc)[:160])
                meta["opened_recent"] = False
        meta["final_url"] = page.url
        meta["title"] = page.title()
        print("最终 URL：", page.url)
        print("标题：", page.title())

        capturer = ShareUrlCapturer(page, code, sel, CHAT_URLS[code], log=print)
        marked = capturer._mark_answer_scope()
        meta["scope_marked"] = marked
        print("标记回答范围：", marked)
        if marked:
            meta["inspect"] = page.evaluate(INSPECT_JS, '[data-ab-share-scope="1"]')
            print("范围链：", json.dumps(meta["inspect"].get("chain"), ensure_ascii=False))
            print("回答字数：", meta["inspect"].get("answer_chars"))
            print("可见控件数：", meta["inspect"].get("control_count"))
            print("控件：", json.dumps(meta["inspect"].get("controls"), ensure_ascii=False)[:4000])
            print("当前可见 tooltip：", meta["inspect"].get("tooltips"))
            meta["answer_before"] = collect_answer_evidence(capturer)
            print("当前回答字数：", meta["answer_before"].get("current_chars"),
                  "· 上一条回答字数：", meta["answer_before"].get("previous_chars"),
                  "· 消息数：", meta["answer_before"].get("message_count"))
            try:
                page.locator('[data-ab-share-scope="1"]').last.screenshot(
                    path=os.path.join(out_dir, "scope_before.png"))
            except Exception:  # noqa: BLE001
                pass
        if do_resolve and marked:
            meta["resolve"] = resolve_trigger(capturer, page)
            print("只读定位：", json.dumps(meta["resolve"],
                                      ensure_ascii=False, indent=2))
        if do_hover and marked:
            # 复刻生产流程：先 hover 当前回答，等工具栏渲染后再枚举。
            try:
                page.locator('[data-ab-share-scope="1"]').last.hover(timeout=1500)
                page.wait_for_timeout(600)
            except Exception:  # noqa: BLE001
                pass
            meta["inspect_after_hover"] = page.evaluate(
                INSPECT_JS, '[data-ab-share-scope="1"]')
            print("hover 后可见控件数：",
                  meta["inspect_after_hover"].get("control_count"))
            print("hover 后控件：", json.dumps(
                meta["inspect_after_hover"].get("controls"), ensure_ascii=False)[:4000])
            meta["hover"] = hover_tooltips(capturer, page)
            print("hover 探测：", json.dumps(meta["hover"], ensure_ascii=False)[:6000])
        if do_capture:
            started = time.time()
            share_url = collector._extract_share_url(page, sel, CHAT_URLS[code], code)
            meta["share_url"] = share_url
            meta["share_capture"] = collector.last_share_capture
            meta["capture_seconds"] = round(time.time() - started, 2)
            print("分享链接：", share_url)
            print("抓取元数据：", json.dumps(collector.last_share_capture,
                                          ensure_ascii=False, indent=2))
            print("抓取耗时：", meta["capture_seconds"], "s")
            try:
                meta["answer_after"] = collect_answer_evidence(capturer)
                before = meta.get("answer_before") or {}
                after = meta["answer_after"]
                meta["answer_unchanged"] = bool(
                    before.get("current_sha256")
                    and before.get("current_sha256") == after.get("current_sha256"))
                print("抓取后当前回答字数：", after.get("current_chars"),
                      "· 未发新问题：", meta["answer_unchanged"])
            except Exception as exc:  # noqa: BLE001
                meta["answer_after_error"] = f"{type(exc).__name__}: {exc}"
            try:
                page.screenshot(path=os.path.join(out_dir, "page_after_capture.png"))
            except Exception:  # noqa: BLE001
                pass
    except Exception as exc:  # noqa: BLE001
        meta["error"] = f"{type(exc).__name__}: {exc}"
        meta["trace"] = traceback.format_exc()[:6000]
        print("探测失败：", meta["error"])
    finally:
        try:
            if ctx is not None:
                with open(os.path.join(out_dir, "page.html"), "w", encoding="utf-8") as f:
                    f.write(ctx.pages[0].content() if ctx.pages else "")
        except Exception:  # noqa: BLE001
            pass
        try:
            if ctx is not None:
                ctx.close()
        except Exception:  # noqa: BLE001
            pass
        try:
            if pw is not None:
                pw.stop()
        except Exception:  # noqa: BLE001
            pass
        with open(os.path.join(out_dir, "meta.json"), "w", encoding="utf-8") as f:
            json.dump(meta, f, ensure_ascii=False, indent=2)
        print("结果已保存：", out_dir)


if __name__ == "__main__":
    main()
