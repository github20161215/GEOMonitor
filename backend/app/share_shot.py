"""新建 backend/app/share_shot.py：分享页整页截图公共服务。
tmp + 原子替换 + 正文有效性判定 + 进程内按记录锁。"""
import logging
import os
import threading
import time
from pathlib import Path

log = logging.getLogger("uvicorn.error")

SHOT_DIR = Path(__file__).resolve().parents[1] / "data" / "share_shots"  # /app/backend/data/share_shots（挂载持久化）
SHOT_URL_PREFIX = "/api/admin/records/"

_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()


def lock_for(key: str) -> threading.Lock:
    """同一记录的截图任务共用一把进程内锁（uvicorn 单进程，够用）。"""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def capture(url: str, out_path: Path, *, width: int = 1280,
            max_wait_ms: int = 18000, full_page: bool = True) -> dict:
    """无头 Chromium 打开分享页截全页图。返回 {ok, bytes, text_len, reason, elapsed_ms}。

    - 先写 <out>.tmp.png，成功且正文有效后 os.replace 原子替换；失败不动目标文件（保留旧好图）；
    - 正文渲染稳定判定沿用原实现：innerText 长度连续两次采样不变且 >200 字，最多等 max_wait_ms；
    - 正文有效性：最后一次采样文本 >200 字（拦截页/登录页通常远小于此）。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp.png")
    text_len = 0
    page_text = ""
    page_links: list[str] = []
    source_toggle_clicked = False
    started = time.time()
    try:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as p:
            browser = p.chromium.launch(headless=True, args=["--no-sandbox"])
            page = browser.new_page(
                viewport={"width": width, "height": 1000},
                locale="zh-CN",
                user_agent=("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                            "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"),
            )
            try:
                page.goto(url, timeout=30000, wait_until="domcontentloaded")
                # 等 SPA 把对话正文渲染完：innerText 长度连续两次采样不变且 >200 字算稳定
                page.wait_for_timeout(1500)
                last, stable = -1, 0
                for _ in range(max(1, max_wait_ms // 700)):
                    try:
                        cur = page.evaluate("document.body ? document.body.innerText.trim().length : 0")
                    except Exception:  # noqa: BLE001 上下文销毁时按 0 处理
                        cur = 0
                    text_len = cur
                    if cur == last and cur > 200:
                        stable += 1
                        if stable >= 2:
                            break
                    else:
                        stable = 0
                    last = cur
                    page.wait_for_timeout(700)
                # 长文/图片懒加载：先滚到底再回顶，让整页都完成过一次渲染
                try:
                    page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                    page.wait_for_timeout(900)
                    page.evaluate("window.scrollTo(0, 0)")
                    page.wait_for_timeout(400)
                except Exception:  # noqa: BLE001 滚动失败不影响截图
                    pass
                # DeepSeek 等分享页用“N 个网页 / N 篇资料”折叠信源；先点击展开，
                # 否则 DOM 往往只暴露回答正文中直接引用的少量链接。
                try:
                    source_toggle_clicked = bool(page.evaluate(
                        """() => {
                          const re = /(?:\\d+\\s*(?:个网页|篇资料|个来源|条来源|网页)|引用\\s*\\d+\\s*篇资料)/i;
                          const nodes = [...document.querySelectorAll(
                            'button,a,span,div,[role="button"],[aria-label]'
                          )].filter(e => {
                            const aria = e.getAttribute('aria-label') || '';
                            const text = ((e.textContent || '') + ' ' + aria).trim();
                            return (e.children.length === 0 || re.test(aria)) && re.test(text) &&
                              !!(e.offsetWidth || e.offsetHeight || e.getClientRects().length);
                          });
                          const el = nodes[nodes.length - 1];
                          if (!el) return false;
                          el.click();
                          return true;
                        }"""
                    ))
                    if source_toggle_clicked:
                        page.wait_for_timeout(2800)
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(700)
                        page.evaluate("window.scrollTo(0, 0)")
                        page.wait_for_timeout(400)
                except Exception:  # noqa: BLE001
                    source_toggle_clicked = False
                # 内层滚动容器 SPA（豆包/千问等分享页）：full_page 对内层滚动不生效，
                # 截出来只有 1000 高视口。先找出滚动容器，把视口撑到内容高度，
                # 再逐容器滚到底（触发懒加载）回顶，然后整页截图。
                try:
                    inner_h = page.evaluate(
                        "() => { const c = [...document.querySelectorAll('div,main,section')]"
                        ".filter(e => e.scrollHeight > e.clientHeight + 50)"
                        ".sort((a,b) => b.scrollHeight - a.scrollHeight);"
                        " window.__ss = c.slice(0, 3);"
                        " return c.length ? c[0].scrollHeight : 0; }")
                    if inner_h and inner_h > 1100:
                        page.set_viewport_size(
                            {"width": width, "height": min(int(inner_h) + 200, 16000)})
                        page.wait_for_timeout(900)
                        page.evaluate(
                            "() => { (window.__ss || []).forEach(e => { e.scrollTop = e.scrollHeight; });"
                            " window.scrollTo(0, document.body.scrollHeight); }")
                        page.wait_for_timeout(900)
                        page.evaluate(
                            "() => { (window.__ss || []).forEach(e => { e.scrollTop = 0; });"
                            " window.scrollTo(0, 0); }")
                        page.wait_for_timeout(500)
                except Exception:  # noqa: BLE001 撑高失败退回原行为，不影响出图
                    pass
                try:
                    page_text = (page.inner_text("body") or "").strip()[:50000]
                    page_links = page.eval_on_selector_all(
                        "a[href], [data-url], [data-href]",
                        """els => els.map(e => e.href || e.getAttribute('data-url')
                            || e.getAttribute('data-href') || '').filter(Boolean)""",
                    ) or []
                except Exception:  # noqa: BLE001
                    page_text = ""
                    page_links = []
                page.screenshot(path=str(tmp_path), full_page=full_page)
            finally:
                browser.close()
        size = tmp_path.stat().st_size if tmp_path.exists() else 0
        ok = size > 2000 and text_len > 200
        if not ok:
            tmp_path.unlink(missing_ok=True)
            return {"ok": False, "bytes": 0, "text_len": text_len,
                    "reason": f"截图无效（{size}B / 正文采样 {text_len} 字，疑似拦截页或空白页）",
                    "text": page_text, "links": page_links,
                    "source_toggle_clicked": source_toggle_clicked}
        os.replace(tmp_path, out_path)
        return {"ok": True, "bytes": size, "text_len": text_len, "reason": "",
                "elapsed_ms": int((time.time() - started) * 1000),
                "text": page_text, "links": page_links,
                "source_toggle_clicked": source_toggle_clicked}
    except Exception as exc:  # noqa: BLE001 尽力而为：失败时保持原缩略图状态
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        log.warning("share screenshot failed %s: %s", url, exc)
        return {"ok": False, "bytes": 0, "text_len": text_len,
                "reason": f"{type(exc).__name__}: {exc}",
                "text": page_text, "links": page_links,
                "source_toggle_clicked": source_toggle_clicked}
