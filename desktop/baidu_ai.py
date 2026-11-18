"""百度AI+（百度搜索结果页顶部的 AI 总结）DOM 采集。

与其它平台的聊天页不同，百度AI+ 不是“输入框 + 发送”的对话页：
- 每条 query 直接打开 `https://www.baidu.com/s?ie=utf-8&wd=<query>`；
- AI 总结由服务端直出在 `div.cosc-card`（外层的 `div.result-op` 里）；
- 正文在卡片的 `innerText`，来源 URL 在 `data-show-ext` 的 `refer_info`；
- 聚合引用（“中国日报网 +2 / +3”）需要点击引用标签，浮层里再取跳转链接。

本模块只负责“等卡片 + 提取”，不抛采集器异常，便于用静态 HTML 回归。
"""
from __future__ import annotations

import json
import re
import time
from urllib.parse import quote_plus

DEFAULT_SEARCH_URL = "https://www.baidu.com/s?ie=utf-8&wd={query}"

# AI 总结卡片可能显示为「百度AI+」或「AI总结N篇结果生成」，两者都认。
_CARD_TEXT_HINTS = ("AI总结", "百度AI+")

# 卡片尾部的状态/引导文案，不属于回答正文。
_NOISE_LINES = {
    "展开剩余",
    "收起",
    "长按识别，即刻体验百度AI",
    "以上内容均由AI生成",
}
_NOISE_PATTERNS = (
    re.compile(r"^展开剩余\d+%内容$"),
    re.compile(r"^AI总结\d*篇结果生成$"),
    re.compile(r"^总结全网\d+篇结果$"),
    re.compile(r"^搜索全网\d+篇结果$"),
)


def search_url(query: str, template: str = "") -> str:
    """把 query 拼进百度搜索 URL。template 支持 {query} 占位。"""
    tpl = (template or DEFAULT_SEARCH_URL).strip() or DEFAULT_SEARCH_URL
    if "{query}" not in tpl:
        sep = "&" if "?" in tpl else "?"
        tpl = f"{tpl}{sep}ie=utf-8&wd={{query}}"
    return tpl.format(query=quote_plus((query or "").strip()))


def _clean_line(line: str, query: str) -> bool:
    s = (line or "").strip()
    if not s:
        return True
    if s == (query or "").strip():
        return False
    if s in _NOISE_LINES:
        return False
    if any(p.match(s) for p in _NOISE_PATTERNS):
        return False
    return True


def clean_text(text: str, query: str = "") -> str:
    """去掉卡片里的状态行、query 回显和折叠按钮文案。"""
    # 折叠按钮有时和引用来源挤在同一行，先做全文替换再按行清理。
    text = re.sub(r"展开剩余\d+%内容", "", text or "")
    text = re.sub(r"AI总结\d*篇结果生成", "", text)
    text = re.sub(r"(?m)^\s*收起\s*$", "", text)
    lines = [line for line in text.splitlines() if _clean_line(line, query)]
    out = "\n".join(line.strip() for line in lines).strip()
    return re.sub(r"\n{3,}", "\n\n", out)


_JS_EXTRACT = r"""
() => {
  const cards = [...document.querySelectorAll('div.cosc-card')];
  const hints = ['AI总结', '百度AI+'];
  const isAd = (el) => {
    // 百度搜索结果顶部常有广告卡，不能因为更靠前就误采。
    if (el.closest('[data-tuiguang], .ec_ad, .ad-result, [class*="ec_ad"]')) return true;
    const head = (el.innerText || '').trim().slice(0, 120);
    return /^(广告|推广|赞助|品牌广告)/.test(head);
  };
  const candidates = cards.filter(c => {
    if (isAd(c)) return false;
    const t = c.innerText || '';
    const md = c.querySelector('.cosd-markdown-content');
    const mdLen = md ? (md.innerText || '').length : 0;
    // AI 总结卡通常带 data-show="summary"；仅靠 .cosd-markdown-content
    // 时要求正文够长，避免「正在搜索」占位卡/普通卡片混入。
    return !!c.querySelector('[data-show="summary"]')
        || hints.some(h => t.includes(h))
        || mdLen >= 40;
  });
  const score = (c) => {
    const t = c.innerText || '';
    const md = c.querySelector('.cosd-markdown-content');
    let s = 0;
    if (c.querySelector('[data-show="summary"]')) s += 100;
    if (md) s += 50 + Math.min(30, (md.innerText || '').length / 20);
    if (hints.some(h => t.includes(h))) s += 30;
    return s;
  };
  candidates.sort((a, b) => score(b) - score(a));
  const card = candidates[0];
  if (!card) return null;
  const wrap = card.closest('div.result-op')
            || card.closest('div.c-container')
            || card.parentElement;
  if (!wrap) return null;
  const refs = [];
  const seen = new Set();
  const walk = (node) => {
    if (!node) return;
    if (Array.isArray(node)) { node.forEach(walk); return; }
    if (typeof node !== 'object') return;
    if (typeof node.refer_url === 'string'
        && node.refer_url.startsWith('http')
        && !seen.has(node.refer_url)) {
      seen.add(node.refer_url);
      refs.push({url: node.refer_url, name: node.refer_name || ''});
    }
    for (const value of Object.values(node)) walk(value);
  };
  for (const el of wrap.querySelectorAll('[data-show-ext]')) {
    const raw = el.getAttribute('data-show-ext') || '';
    if (!raw.includes('refer_url')) continue;
    try { walk(JSON.parse(raw)); } catch (e) {}
  }
  return {
    // 只用卡片正文，避免把点击引用后浮层里的来源卡片混进回答。
    text: card.innerText || '',
    refs: refs,
    url: location.href,
    has_fold: [...wrap.querySelectorAll('.cos-fold-switch-text')]
      .some(el => (el.innerText || '').includes('展开剩余'))
  };
}
"""

_JS_CITATION_LINKS = r"""
() => {
  const out = [];
  const seen = new Set();
  const add = (href, text) => {
    if (!href || seen.has(href)) return;
    seen.add(href);
    out.push({url: href, name: (text || '').trim().slice(0, 120)});
  };
  for (const el of document.querySelectorAll(
      '.citation-card a[href], .source-container-pc a[href], .cosc-card-footer a[href]')) {
    add(el.href, el.innerText || el.title || '');
  }
  return out;
}
"""


def _has_verification(page) -> bool:
    """百度安全验证页/滑块：不是登录问题，但需要人工处理。"""
    try:
        url = (page.url or "").lower()
        if "wappass.baidu.com" in url or "/static/captcha" in url:
            return True
        text = page.locator("body").inner_text(timeout=1500) or ""
        head = text[:600]
        return any(k in head for k in (
            "百度安全验证", "请输入验证码", "请完成下方验证", "网络不给力")
        ) and "AI总结" not in text[:2000]
    except Exception:  # noqa: BLE001
        return False


def _click_fold(page) -> None:
    try:
        btn = page.locator("div.cosc-card .cos-fold-switch-text").filter(
            has_text="展开剩余").first
        if btn.count():
            btn.click(timeout=2000, force=True)
            time.sleep(0.5)
    except Exception:  # noqa: BLE001
        pass


def _click_citation_tags(page, limit: int = 4) -> None:
    """点开聚合引用浮层，让 citation-card 的链接进入 DOM。"""
    try:
        tags = page.locator(
            "div.cosc-card .cosd-citation-tag-citationId, "
            "div.cosc-card .cosd-citation-aggregated"
        )
        total = min(tags.count(), limit)
    except Exception:  # noqa: BLE001
        return
    for idx in range(total):
        try:
            tag = tags.nth(idx)
            if not tag.is_visible():
                continue
            tag.click(timeout=2000, force=True)
            time.sleep(0.25)
        except Exception:  # noqa: BLE001
            continue


def _clean_redirect_target(url: str) -> str:
    """部分来源会跳到自家验证码页，真实文章在 uri 参数里；同时剔除百度验证页。"""
    from urllib.parse import parse_qs, unquote, urlparse

    try:
        parsed = urlparse(url or "")
    except ValueError:
        return url
    host = (parsed.hostname or "").lower()
    if "wappass.baidu.com" in host or host.endswith("captcha.eefocus.com"):
        return ""
    if "captcha" in host:
        uri = (parse_qs(parsed.query or "").get("uri") or [""])[0]
        uri = unquote(uri)
        if uri.startswith(("http://", "https://")):
            return uri
        return ""
    return url


def _resolve_redirects(page, links: list[str]) -> list[str]:
    """把 baidu.com/link?url=... 解析成真实来源；失败时保留原链接。"""
    out: list[str] = []
    for url in links:
        target = url
        if "baidu.com/link?" in (url or ""):
            try:
                resp = page.request.get(url, timeout=8000, max_redirects=10)
                if resp and resp.url and resp.url != url:
                    target = resp.url
            except Exception:  # noqa: BLE001
                target = url
        target = _clean_redirect_target(target)
        if target and target not in out:
            out.append(target)
    return out


_LOADING_HINTS = ("正在搜索", "正在生成", "生成中", "搜索中", "请稍候")


def _is_loading(text: str) -> bool:
    s = (text or "").strip()
    return len(s) < 200 and any(h in s for h in _LOADING_HINTS)


def extract(page, query: str, timeout: int = 30, min_chars: int = 120,
            stable_secs: float = 1.5) -> dict:
    """等待并提取百度AI+总结。

    返回 {ok, text, links, reason, verification, raw}；不抛异常。
    - 「正在搜索」占位卡正文很短，不能返回；
    - 百度总结是流式渲染，第一段出现后还会继续追加，必须等正文连续
      stable_secs 不再增长，否则会把 78 字的首段当成完整回答。
    """
    deadline = time.time() + max(5, int(timeout))
    data = None
    last_text = ""
    stable_since = 0.0
    while time.time() < deadline:
        try:
            data = page.evaluate(_JS_EXTRACT)
        except Exception:  # noqa: BLE001
            data = None
        preliminary = clean_text((data or {}).get("text") or "", query)
        if len(preliminary) >= min_chars and not _is_loading(preliminary):
            if preliminary == last_text:
                if stable_since and time.time() - stable_since >= stable_secs:
                    break
            else:
                last_text = preliminary
                stable_since = time.time()
        else:
            last_text = preliminary
            stable_since = 0.0
        if _has_verification(page):
            return {"ok": False, "verification": True,
                    "reason": "百度安全验证", "text": "", "links": []}
        time.sleep(0.4)
    if not data:
        return {"ok": False, "verification": False,
                "reason": "未出现 AI 总结", "text": "", "links": []}

    if data.get("has_fold"):
        _click_fold(page)
        try:
            data = page.evaluate(_JS_EXTRACT) or data
        except Exception:  # noqa: BLE001
            pass

    text = clean_text(data.get("text") or "", query)
    if len(text) < min_chars or _is_loading(text):
        return {"ok": False, "verification": False,
                "reason": "AI 总结未生成完成（页面仍在搜索/生成）",
                "text": "", "links": []}
    links = [r.get("url") for r in (data.get("refs") or [])
             if isinstance(r.get("url"), str) and r["url"].startswith("http")]

    # 聚合引用：点开浮层再补来源链接，并解析百度跳转。
    _click_citation_tags(page)
    extra = []
    try:
        extra = page.evaluate(_JS_CITATION_LINKS) or []
    except Exception:  # noqa: BLE001
        extra = []
    for item in extra:
        url = item.get("url") if isinstance(item, dict) else item
        if isinstance(url, str) and url.startswith("http") and url not in links:
            links.append(url)
    links = _resolve_redirects(page, links)

    return {
        "ok": bool(text),
        "verification": False,
        "reason": "" if text else "AI 总结正文为空",
        "text": text,
        "links": links,
        "raw": data.get("text") or "",
    }
