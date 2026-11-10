"""公开分享链接验收：用无登录的全新浏览器上下文打开链接并校验内容归属。

用法：
  python scripts/verify_share_url_public.py <platform> <share_url> <probe_dir>

读取 <probe_dir>/meta.json 中 answer_before/answer_after 的当前回答文本，校验：

- URL 通过平台公开路径规则（shared/share_url.normalize_share_url）；
- 无登录上下文可打开（HTTP < 400，未出现登录墙）；
- 页面正文包含当前回答的多个 20 字 shingle；
- 同时记录上一条回答的重合度，用于判断是否串到上一条回答。

输出 <probe_dir>/public_verify.json / public_page.png / public_page.html。
"""

from __future__ import annotations

import json
import os
import re
import sys
import time
import traceback
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from shared.share_url import normalize_share_url  # noqa: E402

SHINGLE_SIZE = 20
MIN_MATCHES = 5
MIN_RATIO = 0.3
LOGIN_WORDS = (
    "登录后查看", "请先登录", "请登录", "扫码登录", "登录后继续",
    "sign in to continue", "log in to continue", "sign in to view",
)


def _norm(text: str) -> str:
    text = text or ""
    text = re.sub(r"https?://\S+", "", text)
    text = re.sub(r"\[\d+\]", "", text)      # 引用角标
    return re.sub(r"\s+", "", text)


def _shingles(text: str, size: int = SHINGLE_SIZE) -> set[str]:
    normed = _norm(text)
    if len(normed) < 8:
        return set()
    # 短回答（如元宝 37 字）自动缩小 shingle，避免完全无法校验。
    size = min(size, max(8, len(normed) // 3))
    step = max(1, size // 2)
    return {normed[i:i + size]
            for i in range(0, len(normed) - size + 1, step)}


def _required_matches(overlap: dict) -> int:
    total = int(overlap.get("answer_shingles") or 0)
    return min(MIN_MATCHES, max(1, total // 2)) if total else MIN_MATCHES


def _contains_answer(overlap: dict) -> bool:
    total = int(overlap.get("answer_shingles") or 0)
    return bool(total
                and overlap.get("matched", 0) >= _required_matches(overlap)
                and overlap.get("ratio", 0.0) >= MIN_RATIO)


def _overlap(answer: str, page_text: str) -> dict:
    answer_shingles = _shingles(answer)
    if not answer_shingles:
        return {"answer_shingles": 0, "matched": 0, "ratio": 0.0}
    page_normed = _norm(page_text)
    matched = sum(1 for item in answer_shingles if item in page_normed)
    return {
        "answer_shingles": len(answer_shingles),
        "matched": matched,
        "ratio": round(matched / len(answer_shingles), 4),
    }


def _private_path(url: str) -> bool:
    try:
        path = urlparse(url or "").path or "/"
    except ValueError:
        return True
    return bool(re.match(r"^/(?:chat|conversation|a/chat|c)/", path, re.I)) \
        and "/share/" not in path.lower()


def _load_answer(meta: dict) -> tuple[str, str]:
    for key in ("answer_after", "answer_before"):
        item = meta.get(key) or {}
        current = str(item.get("current_answer") or "").strip()
        previous = str(item.get("previous_answer") or "").strip()
        if current:
            return current, previous
    return "", ""


def _verify_once(pw, url: str, answer: str, previous: str,
                 headless: bool) -> dict:
    result: dict = {"headless": headless}
    browser = None
    try:
        browser = pw.chromium.launch(headless=headless)
        context = browser.new_context(locale="zh-CN")
        page = context.new_page()
        response = page.goto(url, wait_until="domcontentloaded", timeout=60000)
        result["http_status"] = response.status if response else None
        try:
            page.wait_for_load_state("networkidle", timeout=15000)
        except Exception:  # noqa: BLE001
            pass
        page.wait_for_timeout(5000)
        result["final_url"] = page.url
        result["title"] = page.title()
        try:
            body = page.inner_text("body")
        except Exception:  # noqa: BLE001
            body = ""
        result["page_text_chars"] = len(body)
        result["current_overlap"] = _overlap(answer, body)
        result["required_matches"] = _required_matches(result["current_overlap"])
        result["previous_overlap"] = _overlap(previous, body) if previous else None
        result["login_markers"] = [w for w in LOGIN_WORDS
                                   if w.lower() in body.lower()]
        result["contains_current_answer"] = _contains_answer(
            result["current_overlap"])
        result["ok"] = bool(
            (result["http_status"] or 0) < 400
            and result["contains_current_answer"]
            and not result["login_markers"])
        result["body_excerpt"] = " ".join(body.split())[:1500]
        result["page"] = page
        result["context"] = context
        result["browser"] = browser
        return result
    except Exception as exc:  # noqa: BLE001
        result["error"] = f"{type(exc).__name__}: {exc}"
        result["trace"] = traceback.format_exc()[:4000]
        if browser is not None:
            try:
                browser.close()
            except Exception:  # noqa: BLE001
                pass
        return result


def _save_page(result: dict, probe_dir: str) -> None:
    page = result.pop("page", None)
    context = result.pop("context", None)
    browser = result.pop("browser", None)
    try:
        if page is not None:
            page.screenshot(path=os.path.join(probe_dir, "public_page.png"),
                            full_page=True)
            with open(os.path.join(probe_dir, "public_page.html"),
                      "w", encoding="utf-8") as handle:
                handle.write(page.content())
    except Exception as exc:  # noqa: BLE001
        result["save_error"] = f"{type(exc).__name__}: {exc}"
    try:
        if context is not None:
            context.close()
    except Exception:  # noqa: BLE001
        pass
    try:
        if browser is not None:
            browser.close()
    except Exception:  # noqa: BLE001
        pass


def main() -> int:
    if len(sys.argv) < 4:
        raise SystemExit("用法: python scripts/verify_share_url_public.py "
                         "<platform> <share_url> <probe_dir>")
    platform, share_url, probe_dir = sys.argv[1], sys.argv[2], sys.argv[3]
    meta_path = os.path.join(probe_dir, "meta.json")
    meta = {}
    try:
        with open(meta_path, encoding="utf-8") as handle:
            meta = json.load(handle)
    except Exception as exc:  # noqa: BLE001
        print(f"读取 meta.json 失败：{exc}")

    answer, previous = _load_answer(meta)
    normalized = normalize_share_url(share_url, platform)
    result: dict = {
        "platform": platform,
        "share_url": share_url,
        "normalized_url": normalized,
        "url_public": bool(normalized),
        "private_path": _private_path(share_url),
        "probe_dir": probe_dir,
        "started": time.strftime("%Y-%m-%d %H:%M:%S"),
        "current_answer_chars": len(answer),
        "previous_answer_chars": len(previous),
        "shingle_size": SHINGLE_SIZE,
        "min_matches": MIN_MATCHES,
        "min_ratio": MIN_RATIO,
    }

    if not normalized:
        result["ok"] = False
        result["error"] = "share_url_not_public"
    elif not answer:
        result["ok"] = False
        result["error"] = "answer_text_missing_in_meta"
    else:
        from playwright.sync_api import sync_playwright
        with sync_playwright() as pw:
            attempt = _verify_once(pw, share_url, answer, previous, True)
            _save_page(attempt, probe_dir)
            if not attempt.get("ok"):
                # 部分平台拦截无头浏览器；用无登录的可见窗口再验证一次。
                headful = _verify_once(pw, share_url, answer, previous, False)
                _save_page(headful, probe_dir)
                if headful.get("ok"):
                    headful["headless_fallback"] = True
                    attempt = headful
                else:
                    attempt["headful_fallback"] = headful
            result.update(attempt)
            result["ok"] = bool(result.get("ok"))

    result["finished"] = time.strftime("%Y-%m-%d %H:%M:%S")
    out_path = os.path.join(probe_dir, "public_verify.json")
    with open(out_path, "w", encoding="utf-8") as handle:
        json.dump(result, handle, ensure_ascii=False, indent=2)
    printable = {k: v for k, v in result.items() if k not in ("headful_fallback",)}
    print(json.dumps(printable, ensure_ascii=False, indent=2))
    print("结果已保存：", out_path)
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
