"""诊断：打开豆包，提一个问题，在聊天 iframe 内列出候选回答容器（不写库）。

用法: python diag_doubao.py [headless|headed]
"""
import json
import sys
import time

from playwright.sync_api import sync_playwright

from app.database import SessionLocal
from app import models as m

HEADLESS = (sys.argv[1] if len(sys.argv) > 1 else "headless") != "headed"

db = SessionLocal()
cfg = (
    db.query(m.BrandPlatformConfig)
    .filter(
        m.BrandPlatformConfig.brand_id == "1792710969272073230",
        m.BrandPlatformConfig.platform_code == "doubao",
    )
    .first()
)
ec = cfg.execution_config or {}
db.close()

JS = """
() => {
  const out = [];
  const seen = new Set();
  document.querySelectorAll('div,section,article,p').forEach(el => {
    const t = (el.innerText || '').trim();
    if (t.length < 120) return;
    if (el.children.length > 10) return;
    const key = el.tagName + '|' + (el.className || '') + '|' + t.length;
    if (seen.has(key)) return;
    seen.add(key);
    out.push({tag: el.tagName, cls: String(el.className || '').slice(0, 100),
              tid: el.getAttribute('data-testid') || '', len: t.length, head: t.slice(0, 70)});
  });
  return out.slice(-18);
}
"""

CAPTCHA_HINTS = ("请选择所有符合", "拖拽到下方", "请按住滑块", "完成验证", "语义推理")

with sync_playwright() as p:
    browser = p.chromium.launch(headless=HEADLESS)
    ctx = browser.new_context(
        locale="zh-CN",
        viewport={"width": 1440, "height": 900},
        storage_state=ec.get("storage_state") or None,
    )
    page = ctx.new_page()
    page.goto(ec["chat_url"], wait_until="domcontentloaded")
    time.sleep(4)

    box = page.locator('[contenteditable="true"]').first
    box.wait_for(state="visible", timeout=8000)
    box.click()
    page.keyboard.insert_text("为什么方便面是弯的？")
    time.sleep(1)
    page.keyboard.press("Enter")
    print("sent, waiting ...")

    captcha = ""
    for _ in range(20):  # 最多等 40 秒，期间查风控
        time.sleep(2)
        for f in page.frames:
            url = (f.url or "").lower()
            if "captcha" in url or "verify.zijieapi" in url:
                captcha = "iframe:" + url[:80]
                break
            try:
                body = f.inner_text("body", timeout=1500)
            except Exception:
                continue
            hit = next((k for k in CAPTCHA_HINTS if k in body), "")
            if hit:
                captcha = "keyword:" + hit
                break
        if captcha:
            break
    print("captcha:", captcha or "无")

    page.screenshot(path="D:/htdocs/Agent-Ai/Ai-answerbit/data/shots/diag-doubao.png")
    print("frames:", [(f.name, f.url[:70]) for f in page.frames])
    for f in page.frames:
        if f == page.main_frame:
            continue
        try:
            blocks = f.evaluate(JS)
        except Exception as exc:
            print("frame eval failed:", str(exc)[:80])
            continue
        print("=== blocks in", (f.url or "")[:60])
        for b in blocks:
            print(json.dumps(b, ensure_ascii=False))
    ctx.close()
    browser.close()
