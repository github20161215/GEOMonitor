"""分享页整页截图 + 信源提取公共服务。

tmp + 原子替换 + 正文有效性判定 + 进程内按记录锁。

2026-11-12 增强（千问分享页信源丢失）：
- 监听 XHR/fetch 响应，递归从 JSON 中提取信源对象（接口优先于 DOM）；
- 千问专用的“共参考 N 篇资料 / N 篇来源”展开逻辑，点父级可点击元素；
- 识别千问中转链接（``?url= / target= / redirect_url=`` 等）并解出真实目标 URL；
- 从页面文本解析声明的来源数量，返回 complete / partial / empty / extract_failed；
- extract_failed / partial 时按需落盘诊断包（页面 HTML、信源 DOM、网络摘要）。
"""
import json
import logging
import os
import re
import shutil
import threading
import time
from html import unescape as html_unescape
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlparse

from . import collector as citation_norm

log = logging.getLogger("uvicorn.error")

SHOT_DIR = Path(__file__).resolve().parents[1] / "data" / "share_shots"  # /app/backend/data/share_shots（挂载持久化）
SHOT_URL_PREFIX = "/api/admin/records/"
DIAG_ROOT = Path(__file__).resolve().parents[1] / "data" / "diagnostics" / "qwen-share"

_LOCKS: dict = {}
_LOCKS_GUARD = threading.Lock()

# 百度AI+ 风控：一旦页面落到「百度安全验证」，同一出口 IP 继续硬撞只会持续加罚。
# 命中后进程内冷却一段时间（默认 15 分钟，可用 GEO_BAIDU_SHOT_COOLDOWN_SECONDS 调整），
# 冷却期内直接快速失败并返回剩余秒数，交给上层按已有退避/重试节奏处理。
BAIDU_SHOT_COOLDOWN_SECONDS = max(
    0, int(os.environ.get("GEO_BAIDU_SHOT_COOLDOWN_SECONDS", "900") or 0))
_BAIDU_VERIFY_MARKERS = (
    "百度安全验证", "请输入验证码", "请完成下方验证", "请完成验证",
    "点击完成验证", "拖动滑块", "验证后继续访问", "网络不给力",
)
_baidu_blocked_until = 0.0
_baidu_guard = threading.Lock()


def _baidu_block_remaining() -> int:
    with _baidu_guard:
        return max(0, int(_baidu_blocked_until - time.time()))


def _baidu_set_block(seconds: int) -> None:
    global _baidu_blocked_until
    with _baidu_guard:
        _baidu_blocked_until = time.time() + max(1, int(seconds))


def _baidu_clear_block() -> None:
    global _baidu_blocked_until
    with _baidu_guard:
        _baidu_blocked_until = 0.0


def _baidu_verify_blocked(page_text: str, page_url: str, page_title: str) -> bool:
    """百度AI+ 截图页是否被安全验证/风控页拦截。

    只对 baidu_ai 调用；正常搜索结果页正文远大于 120 字，这里用短正文 + 验证
    关键词兜底，避免把正文里恰好出现「验证码」的普通回答误判成风控页。
    """
    page_url = page_url or ""
    if "wappass.baidu.com" in page_url.lower() or "/captcha" in page_url.lower():
        return True
    joined = f"{page_title or ''}\n{page_text or ''}"
    if "百度安全验证" in joined:
        return True
    if len(page_text or "") < 120 and any(k in joined for k in _BAIDU_VERIFY_MARKERS):
        return True
    return False

# 千问中转链接：这些 query 参数里可能包着真实目标地址。平台自身域名下所有参数都尝试解析；
# 其他域名只认下面这些强跳转参数，避免误伤普通文章的 ?url= 查询参数。
_RELAY_PARAM_KEYS = (
    "url", "target", "target_url", "targeturl", "redirect", "redirect_url",
    "redirecturl", "source_url", "sourceurl", "article_url", "articleurl",
    "original_url", "originalurl", "jump_url", "jumpurl", "link",
)
_RELAY_STRONG_KEYS = {
    "target_url", "targeturl", "redirect", "redirect_url", "redirecturl",
    "source_url", "sourceurl", "article_url", "articleurl",
    "original_url", "originalurl", "jump_url", "jumpurl",
}
# 从接口 JSON 里递归找信源对象：URL 字段 + 标题字段。
_CITE_URL_KEYS = (
    "url", "link", "href", "source_url", "article_url", "original_url",
    "target_url", "link_url", "jump_url", "page_url",
    "sourceUrl", "articleUrl", "originalUrl", "targetUrl", "linkUrl",
    "jumpUrl", "pageUrl",
)
_CITE_TITLE_KEYS = (
    "title", "source_name", "site_name", "sourceName", "siteName",
    "card_title", "cardTitle", "display_name", "displayName", "name", "site",
)
# 页面文本里声明的来源数量。优先匹配千问的“已完成分析，共参考 N 篇资料”。
# “共参考 28 篇资料”可能包含搜索结果/视频等泛参考资料，而“23 篇来源”
# 才是来源卡片数量。优先解析更具体的“N 篇来源 / N 条来源”。
_DECLARED_COUNT_RES = (
    re.compile(r"(?<!\d)(\d{1,3})(?!\d)\s*篇来源"),
    re.compile(r"(?<!\d)(\d{1,3})(?!\d)\s*条来源"),
    re.compile(r"已完成(?:分析|思考)[，,、\s]*共?参考\s*(\d{1,3})(?!\d)\s*篇资料"),
    re.compile(r"共参考\s*(\d{1,3})(?!\d)\s*篇资料"),
    re.compile(r"参考了\s*(\d{1,3})(?!\d)\s*篇资料"),
    re.compile(r"引用(?:了)?\s*(\d{1,3})(?!\d)\s*篇资料"),
    re.compile(r"(?<!\d)(\d{1,3})(?!\d)\s*篇资料"),
    re.compile(r"(?<!\d)(\d{1,3})(?!\d)\s*个网页"),
)
# 接口 JSON 里明确的“来源容器”：找到后只从这里提取，避免把搜索/推荐/导航
# 对象当成信源。
_SOURCE_CONTAINER_KEYS = (
    "sources", "source_list", "sourceList", "references", "citations",
    "annotations",
)
# 没有来源容器时的兜底递归，跳过已知的非信源子树。
_NON_CITATION_JSON_KEYS = {
    "search_results", "searchResults", "multi_load", "multiLoad", "docs",
    "related", "related_questions", "relatedQuestions", "recommend",
    "recommendations", "suggestions", "hot", "trending", "navigation",
    "nav", "menu", "history", "breadcrumbs",
}
_MAX_CITATIONS = 200
# 千问/神马分享页里常见的图片代理/素材 CDN：不是文章信源。
_NON_CITATION_HOST_ROOTS = ("zimgs.cn",)


def _is_non_citation_host(host: str) -> bool:
    bare = (host or "").strip().lower().rstrip(".")
    if bare.startswith("www."):
        bare = bare[4:]
    return any(bare == root or bare.endswith("." + root)
               for root in _NON_CITATION_HOST_ROOTS)

# 展开折叠来源：优先找带“N 篇资料 / N 篇来源 / 共参考 N 篇资料”的小文本节点，
# 点它最近的可点击父级（千问事件常绑在父容器上）。同时命中千问的参考容器。
_EXPAND_SOURCES_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    if (r.width <= 0 || r.height <= 0) return false;
    const cs = getComputedStyle(el);
    return cs.display !== 'none' && cs.visibility !== 'hidden'
      && Number(cs.opacity || 1) > 0.05;
  };
  const re = /(?:(?:已完成(?:分析|思考)[，,、\\s]*)?(?:共参考|参考了|引用了?)?\\s*\\d{1,3}\\s*(?:篇资料|篇来源|个网页|个来源|条来源))|(?:(?:展开|查看|全部)\\s*\\d{1,3}\\s*(?:篇|个|条))/;
  const seen = new Set();
  const targets = [];
  const push = el => {
    if (!el || !visible(el)) return;
    let t = el.closest('button, a, [role="button"], [aria-expanded], [class*="reference-wrap"], [class*="source-wrap"], [class*="toggle"]');
    if (!t || !visible(t)) t = el;
    if (seen.has(t)) return;
    seen.add(t);
    targets.push(t);
  };
  const nodes = [...document.querySelectorAll('button,a,span,div,[role="button"],[aria-label]')]
    .filter(e => {
      if (!visible(e)) return false;
      const aria = e.getAttribute('aria-label') || '';
      const text = ((e.textContent || '') + ' ' + aria).replace(/\\s+/g, ' ').trim();
      return text.length <= 80 && re.test(text);
    });
  // 叶子节点更可能是折叠条本身，最多点 3 个不同入口
  nodes.slice(-8).forEach(push);
  const containers = [...document.querySelectorAll(
    '[class*="reference-wrap"],[class*="source-wrap"],[class*="reference-toggle"],[class*="source-toggle"]'
  )].filter(visible);
  containers.slice(0, 3).forEach(push);

  // 来源卡片本身可能是外链：展开点击时阻止默认跳转，保留 SPA 自己的展开事件。
  const preventNav = ev => {
    const a = ev.target && ev.target.closest ? ev.target.closest('a[href]') : null;
    if (a && !/^javascript:/i.test(a.getAttribute('href') || '')) ev.preventDefault();
  };
  document.addEventListener('click', preventNav, true);
  let clicked = 0;
  for (const t of targets.slice(0, 3)) {
    try { t.click(); clicked += 1; } catch (e) { /* 单个入口失败不影响其它入口 */ }
  }
  setTimeout(() => document.removeEventListener('click', preventNav, true), 900);
  return clicked;
}
"""

# 百度AI+：搜索结果页顶部的 AI 总结卡（div.cosc-card）。截图只截卡片，
# 不再保存整页搜索结果。
_BAIDU_AI_CARD_INDEX_JS = """
() => {
  const cards = [...document.querySelectorAll('div.cosc-card')];
  const hints = ['AI总结', '百度AI+'];
  const isAd = (el) => {
    if (el.closest('[data-tuiguang], .ec_ad, .ad-result, [class*="ec_ad"]')) return true;
    const head = (el.innerText || '').trim().slice(0, 120);
    return /^(广告|推广|赞助|品牌广告)/.test(head);
  };
  const scored = [];
  cards.forEach((c, i) => {
    if (isAd(c)) return;
    const t = c.innerText || '';
    const md = c.querySelector('.cosd-markdown-content');
    const mdLen = md ? (md.innerText || '').length : 0;
    if (!c.querySelector('[data-show="summary"]')
        && !hints.some(h => t.includes(h)) && mdLen < 40) return;
    let s = 0;
    if (c.querySelector('[data-show="summary"]')) s += 100;
    if (md) s += 50 + Math.min(30, mdLen / 20);
    if (hints.some(h => t.includes(h))) s += 30;
    scored.push([s, i]);
  });
  scored.sort((a, b) => b[0] - a[0]);
  return scored.length ? scored[0][1] : -1;
}
"""

_BAIDU_AI_EXPAND_FOLD_JS = """
() => {
  let clicked = 0;
  for (const c of document.querySelectorAll('div.cosc-card')) {
    const f = c.querySelector('.cos-fold-switch-text');
    if (f && (f.innerText || '').includes('展开剩余')) {
      try { f.click(); clicked += 1; } catch (e) {}
    }
  }
  return clicked;
}
"""

_DOM_LINK_COUNT_JS = """
() => document.querySelectorAll('a[href], [data-url], [data-href]').length
"""

# DOM 信源兜底：a[href] / data-* URL 属性 + 来源卡片区域内的内联 URL。
_DOM_CITATIONS_JS = """
() => {
  const out = [];
  const seen = new Set();
  const add = (url, title) => {
    const u = String(url || '').trim();
    if (!/^https?:\\/\\//i.test(u) || seen.has(u)) return;
    seen.add(u);
    out.push({url: u, title: String(title || '').replace(/\\s+/g, ' ').trim().slice(0, 300)});
  };
  const attrs = ['href', 'data-url', 'data-href', 'data-link', 'data-source-url',
                 'data-original-url', 'data-target-url', 'data-targeturl', 'data-jump-url'];
  const toAbs = (v) => {
    const s = String(v || '').trim();
    if (!s) return '';
    try {
      const u = new URL(s, location.href);
      return /^https?:$/i.test(u.protocol) ? u.href : '';
    } catch (e) { return ''; }
  };
  const selector = attrs.map(a => '[' + a + ']').join(',')
    + ',[class*="reference"] a,[class*="source"] a';
  let examined = 0;
  for (const el of document.querySelectorAll(selector)) {
    if (++examined > 3000) break;
    let url = '';
    for (const a of attrs) {
      url = toAbs(el.getAttribute(a));
      if (url) break;
    }
    if (!url) continue;
    add(url, el.getAttribute('aria-label') || el.textContent || '');
    if (out.length >= 600) break;
  }
  // 千问部分来源卡片只在 onclick / 内联 HTML 里出现 URL
  const regions = [...document.querySelectorAll(
    '[class*="reference"],[class*="source"],[class*="link-title"],.reference-wrap'
  )].slice(0, 80);
  for (const n of regions) {
    const html = n.outerHTML || '';
    const urls = html.match(/https?:\\/\\/[^\\s"'<>\\\\]+/g) || [];
    const title = (n.textContent || '').trim();
    for (const u of urls.slice(0, 40)) add(u, title);
    if (out.length >= 600) break;
  }
  return out.slice(0, 600);
}
"""

_SOURCE_DOM_JS = """
() => {
  const nodes = [...document.querySelectorAll(
    '[class*="reference"],[class*="source"],[class*="link-title"],.reference-wrap')];
  return nodes.slice(0, 20).map(n => n.outerHTML).join('\\n').slice(0, 200000);
}
"""


def lock_for(key: str) -> threading.Lock:
    """同一记录的截图任务共用一把进程内锁（uvicorn 单进程，够用）。"""
    with _LOCKS_GUARD:
        return _LOCKS.setdefault(key, threading.Lock())


def _parse_declared_count(text: str) -> int | None:
    """从页面文本解析“共参考 N 篇资料 / N 篇来源”等声明数量。"""
    body = (text or "")[:50000]
    for pattern in _DECLARED_COUNT_RES:
        m = pattern.search(body)
        if m:
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                continue
    return None


def _citation_status(expected: int | None, extracted: int) -> tuple[str, str]:
    """返回 (citation_status, citation_warning)。"""
    if expected is None:
        if extracted:
            return "complete", ""
        return "empty", ""
    if expected <= 0:
        if extracted:
            return "complete", ""
        return "empty", ""
    if extracted <= 0:
        return "extract_failed", f"页面声明 {expected} 篇来源，但未提取到有效 URL"
    if extracted < expected:
        return "partial", f"页面声明 {expected} 篇来源，仅提取到 {extracted} 条有效 URL"
    return "complete", ""


def _unwrap_relay_url(url: str, *, own_host: str = "", platform_code: str = "") -> str:
    """解析千问等平台的中转链接，返回真实目标 URL；不是中转时原样返回。

    只在中转参数是强跳转字段，或链接域名属于平台自身时才解包，避免误伤
    普通文章里合法的 ``?url=`` 查询参数。
    """
    current = (url or "").strip()
    for _ in range(3):
        try:
            parsed = urlparse(current)
        except ValueError:
            return current
        if (parsed.scheme or "").lower() not in ("http", "https"):
            return current
        host = (parsed.hostname or "").lower()
        is_own = bool(host) and citation_norm.is_platform_host(
            host, own_host=own_host, platform_code=platform_code)
        try:
            params = parse_qs(parsed.query or "", keep_blank_values=False)
        except ValueError:
            return current
        params_lower = {str(k).lower(): v for k, v in params.items()}
        target = ""
        for key in _RELAY_PARAM_KEYS:
            values = params_lower.get(key.lower())
            if not values:
                continue
            if not (is_own or key in _RELAY_STRONG_KEYS):
                continue
            value = unquote(values[0]).strip()
            # 有些中转会做二次 URL 编码
            for _ in range(2):
                if "%3a%2f%2f" in value.lower() or "%2f%2f" in value.lower():
                    value = unquote(value).strip()
            if value.startswith(("http://", "https://")) and value != current:
                target = value
                break
        if not target:
            return current
        current = target
    return current


def _find_json_nodes(value, keys: tuple, out: list, depth: int = 0) -> None:
    """递归找出 JSON 中指定 key 的节点（如 Qwen 的 sources）。"""
    if depth > 12 or len(out) >= 20:
        return
    if isinstance(value, dict):
        for key, node in value.items():
            if key in keys and node:
                out.append(node)
            _find_json_nodes(node, keys, out, depth + 1)
    elif isinstance(value, list):
        for node in value[:200]:
            _find_json_nodes(node, keys, out, depth + 1)


def _walk_json_citations(value, out: list[dict], depth: int = 0,
                         skip_keys: set | None = None) -> None:
    """递归从接口 JSON 中提取信源对象（url/link/source_url/... + title）。"""
    if len(out) >= 2000 or depth > 12:
        return
    if isinstance(value, dict):
        url = ""
        for key in _CITE_URL_KEYS:
            v = value.get(key)
            if isinstance(v, str) and v.strip().startswith(("http://", "https://")):
                url = v.strip()
                break
        if url:
            title = ""
            for key in _CITE_TITLE_KEYS:
                v = value.get(key)
                if isinstance(v, str) and v.strip():
                    title = v.strip()
                    break
            out.append({"url": url, "title": title[:300]})
        for key, v in value.items():
            if skip_keys and key in skip_keys:
                continue
            _walk_json_citations(v, out, depth + 1, skip_keys)
    elif isinstance(value, list):
        for v in value[:200]:
            _walk_json_citations(v, out, depth + 1, skip_keys)


def _collect_network_citations(responses: list,
                               platform_code: str = "") -> tuple[list[dict], list[dict]]:
    """从已捕获的 Playwright Response 中读 JSON，返回 (信源候选, 网络摘要)。

    优先只从明确的来源容器（sources/references/citations/...）提取；
    找不到容器时才递归兜底，并跳过 search_results、multi_load、推荐/导航等子树。
    """
    items: list[dict] = []
    summary: list[dict] = []
    for resp in (responses or [])[:400]:
        try:
            req = resp.request
            resource_type = req.resource_type
            if resource_type not in ("xhr", "fetch"):
                continue
            if len(summary) < 120:
                headers = resp.headers or {}
                ctype = (headers.get("content-type") or "").lower()
                summary.append({
                    "url": (resp.url or "")[:500],
                    "status": int(resp.status or 0),
                    "content_type": ctype[:120],
                    "resource_type": resource_type,
                })
            else:
                headers = resp.headers or {}
                ctype = (headers.get("content-type") or "").lower()
            if "json" not in ctype and not (
                    ctype.startswith("text/") and resource_type in ("xhr", "fetch")):
                continue
            try:
                declared = int((resp.headers or {}).get("content-length") or 0)
            except (TypeError, ValueError):
                declared = 0
            if declared > 3_000_000:
                continue
            try:
                payload = resp.json()
            except Exception:  # noqa: BLE001 非 JSON / 响应体不可用
                continue
            source_nodes: list = []
            _find_json_nodes(payload, _SOURCE_CONTAINER_KEYS, source_nodes)
            before = len(items)
            for node in source_nodes[:20]:
                _walk_json_citations(node, items)
            if len(items) == before:
                # 没有明确的来源容器，才退回通用递归；跳过搜索/推荐/导航子树。
                _walk_json_citations(payload, items,
                                     skip_keys=_NON_CITATION_JSON_KEYS)
        except Exception:  # noqa: BLE001 单个响应异常不影响其它响应
            continue
    return items, summary


# --------------------------------------------------------------------------
# 商品卡：豆包分享页 SSR data-fn-args 里的 render_ecom_card_widget
# --------------------------------------------------------------------------
def _decode_card_layers(value, max_layers: int = 10):
    """商品卡 widget_data 可能被套了多层 JSON 字符串，逐层解开。"""
    for _ in range(max_layers):
        if not isinstance(value, str):
            return value
        text = value.strip()
        if not text or text[0] not in '{["':
            return value
        try:
            value = json.loads(text)
        except Exception:  # noqa: BLE001
            return value
    return value


def _looks_like_product_card(node: dict) -> bool:
    return (
        ("entity_id" in node or "pid" in node)
        and ("name" in node or "text" in node)
        and ("price_info" in node or "shop_info" in node or "price" in node)
    )


def _walk_card_nodes(node, out: list[dict], seen_keys: set, seen_strings: set,
                     depth: int = 0) -> None:
    if depth > 400:
        return
    if isinstance(node, dict):
        if str(node.get("widget_id") or "") == "render_ecom_card_widget":
            _walk_card_nodes(
                _decode_card_layers(node.get("widget_data") or node.get("render_data") or ""),
                out, seen_keys, seen_strings, depth + 1)
        if _looks_like_product_card(node):
            key = str(node.get("pid") or node.get("entity_id") or node.get("name")
                      or node.get("text") or "")
            if key and key not in seen_keys:
                seen_keys.add(key)
                out.append(node)
        for value in node.values():
            _walk_card_nodes(value, out, seen_keys, seen_strings, depth + 1)
    elif isinstance(node, list):
        for item in node:
            _walk_card_nodes(item, out, seen_keys, seen_strings, depth + 1)
    elif isinstance(node, str):
        if "render_ecom_card_widget" in node or (
                "entity_id" in node and "price_info" in node):
            marker = ("str", hash(node))
            if marker in seen_strings:
                return
            seen_strings.add(marker)
            _walk_card_nodes(_decode_card_layers(node), out, seen_keys,
                             seen_strings, depth + 1)


_KNOWN_BRANDS = (
    "Flying Eagle", "Rollerblade", "迪卡侬", "乐秀", "米高", "斯威", "飞鹰",
    "Cannup", "361°", "美洲狮", "罗勒布雷德", "SEBA", "K2", "兰威", "特步",
    "李宁", "安踏", "华为", "小米",
)


def _explicit_brand(node: dict) -> str:
    """平台显式给出的品牌字段优先，缺失才走标题/店铺推断。"""
    for key in ("brand_name", "brandName", "product_brand", "brand"):
        value = node.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()[:200]
    for key in ("brand_info", "shop_info"):
        info = node.get(key)
        if not isinstance(info, dict):
            continue
        for sub in ("brand_name", "brandName", "name"):
            value = info.get(sub)
            if isinstance(value, str) and value.strip():
                return value.strip()[:200]
    return ""


def _infer_brand(name: str, shop_name: str = "") -> str:
    """商品卡没有独立品牌字段时，从标题/店铺推断品牌；推断不出返回空。

    只认已知品牌和「品牌/系列 商品」这种明确格式，不猜任意英文单词，
    避免把 Children、Adult 之类描述词伪造成品牌。
    """
    text = f"{name or ''} {shop_name or ''}"
    low = text.lower()
    for brand in _KNOWN_BRANDS:
        if brand.lower() in low:
            return ("飞鹰" if brand == "Flying Eagle" else brand)[:200]
    match = re.match(r"^([A-Za-z][A-Za-z0-9.&+ -]{1,30}?)\s*[/|｜]\s*", name or "")
    if match:
        return match.group(1).strip()[:200]
    return ""


def _card_from_node(node: dict, position: int = 1) -> dict | None:
    name = str(node.get("name") or node.get("text") or "").strip()
    if not name:
        return None
    shop = node.get("shop_info") if isinstance(node.get("shop_info"), dict) else {}
    price_info = node.get("price_info") if isinstance(node.get("price_info"), dict) else {}
    image = node.get("image_url")
    if not image and isinstance(node.get("image"), dict):
        image = node["image"].get("image_url")
    if not image and isinstance(node.get("images"), list) and node["images"]:
        first = node["images"][0]
        image = first.get("image_url") if isinstance(first, dict) else ""
    price_raw = node.get("price")
    if price_raw in (None, ""):
        price_raw = price_info.get("show_price")
    try:
        price = float(re.sub(r"[^\d.]", "", str(price_raw or "0")) or 0)
    except (TypeError, ValueError):
        price = 0.0
    sell_points = node.get("sell_points") if isinstance(node.get("sell_points"), list) else []
    promo_tags = "、".join(
        str(x.get("text") or "").strip()
        for x in sell_points
        if isinstance(x, dict) and str(x.get("text") or "").strip()
    )
    sku_id = ""
    sku_detail = ""
    sku_list = node.get("sku_list") if isinstance(node.get("sku_list"), list) else []
    if sku_list and isinstance(sku_list[0], dict):
        sku_id = str(sku_list[0].get("sku_id") or "")
        sku_detail = " ".join(str(sku_list[0].get("detail") or "").split())
    product_url = str(
        node.get("product_detail_schema")
        or node.get("ecom_search_schema")
        or node.get("product_url")
        or ""
    ).strip()
    shop_name = str(shop.get("shop_name") or node.get("seller_name") or "")[:200]
    return {
        "product_name": name[:300],
        "brand_name": _explicit_brand(node) or _infer_brand(name, shop_name),
        "shop_name": shop_name,
        "price": price,
        "position": max(1, int(position)),
        "card_type": "own",
        "exposure_count": 1,
        "pid": str(node.get("pid") or node.get("entity_id") or "")[:64],
        "sku_id": sku_id[:64],
        "shop_id": str(shop.get("shop_id") or "")[:64],
        "image_url": str(image or "")[:512],
        "product_url": product_url[:1000],
        "price_label": str(node.get("price_label")
                           or price_info.get("price_subfix") or "")[:32],
        "sales_text": str(node.get("sales_display") or "")[:64],
        "promo_tags": promo_tags[:512],
        "shop_label": "",
        "sku_detail": sku_detail[:255],
        "coupon_text": "",
        "widget": "render_ecom_card_widget",
        "raw": node,
    }


def extract_product_cards(page_html: str) -> list[dict]:
    """从豆包分享页 SSR 数据里提取商品卡（标题/图片/链接/价格/原始字段）。

    豆包把回答及商品卡放在 ``data-fn-args`` 属性里，卡片数据是嵌套 JSON 字符串，
    ``widget_id=render_ecom_card_widget``。没有卡片时返回空列表。
    """
    html_text = page_html or ""
    if "render_ecom_card_widget" not in html_text:
        return []
    roots = []
    for attr in re.findall(r'data-fn-args="([^"]*)"', html_text):
        if "render_ecom_card_widget" not in attr:
            continue
        try:
            roots.append(json.loads(html_unescape(attr)))
        except Exception:  # noqa: BLE001
            continue
    nodes: list[dict] = []
    seen_keys: set = set()
    seen_strings: set = set()
    for root in roots:
        _walk_card_nodes(root, nodes, seen_keys, seen_strings)
    cards: list[dict] = []
    seen_cards: set = set()
    for node in nodes:
        card = _card_from_node(node, len(cards) + 1)
        if not card:
            continue
        key = (card["pid"] or card["product_name"], card["shop_name"])
        if key in seen_cards:
            continue
        seen_cards.add(key)
        card["position"] = len(cards) + 1
        cards.append(card)
    return cards


def _normalize_citation_items(items: list[dict], *, share_url: str,
                              platform_code: str) -> list[dict]:
    """解中转、过滤平台自身/静态资源、按真实 URL 去重，最多 200 条。"""
    own_host = (urlparse(share_url or "").hostname or "").lower()
    seen: set[str] = set()
    out: list[dict] = []
    for item in items or []:
        raw = html_unescape(str((item or {}).get("url") or "")).strip()
        if not raw:
            continue
        resolved = _unwrap_relay_url(
            raw, own_host=own_host, platform_code=platform_code)
        try:
            resolved_host = urlparse(resolved).hostname or ""
        except ValueError:
            continue
        if _is_non_citation_host(resolved_host):
            continue
        key, host = citation_norm.normalize_citation_url(
            resolved, own_host=own_host, platform_code=platform_code)
        if not key or key in seen:
            continue
        seen.add(key)
        title = str((item or {}).get("title") or "").strip()
        if (not title or title.startswith(("http://", "https://"))
                or len(title) > 500):
            title = host
        out.append({
            "url": key[:1000],
            "domain": host[:200],
            "title": title[:500],
            "source": str((item or {}).get("source") or "dom"),
        })
        if len(out) >= _MAX_CITATIONS:
            break
    return out


def _write_diagnostics(root: Path, tag: str, *, shot_path: Path | None,
                       page_html: str, source_dom: str,
                       network_summary: list[dict], extract_result: dict) -> str:
    """落盘 extract_failed / partial 诊断包；返回目录路径（失败返回空串）。"""
    safe_tag = re.sub(r"[^0-9A-Za-z_.-]+", "_", (tag or "share"))[:80] or "share"
    folder = Path(root) / f"{safe_tag}-{time.strftime('%Y%m%d-%H%M%S')}"
    try:
        folder.mkdir(parents=True, exist_ok=True)
        if shot_path and Path(shot_path).exists():
            shutil.copyfile(shot_path, folder / "screenshot.png")
        (folder / "page.html").write_text(page_html or "", encoding="utf-8")
        (folder / "source_dom.html").write_text(source_dom or "", encoding="utf-8")
        (folder / "network-summary.json").write_text(
            json.dumps(network_summary or [], ensure_ascii=False, indent=2),
            encoding="utf-8")
        (folder / "extract-result.json").write_text(
            json.dumps(extract_result or {}, ensure_ascii=False, indent=2),
            encoding="utf-8")
        return str(folder)
    except Exception as exc:  # noqa: BLE001 诊断失败不影响采集
        log.warning("share diagnostics failed %s: %s", tag, exc)
        return ""


def capture(url: str, out_path: Path, *, width: int = 1280,
            max_wait_ms: int = 18000, full_page: bool = True,
            min_text_len: int = 200, platform_code: str = "",
            diagnostics_tag: str = "",
            diagnostics_root: Path | None = None,
            html_path: Path | None = None) -> dict:
    """无头 Chromium 打开分享页截全页图并提取信源。返回 {ok, bytes, text_len, reason, ...}。

    - 先写 <out>.tmp.png，成功且正文有效后 os.replace 原子替换；失败不动目标文件（保留旧好图）；
    - 正文渲染稳定判定沿用原实现：innerText 长度连续两次采样不变且超过 min_text_len，最多等 max_wait_ms；
    - 正文有效性：最后一次采样文本超过 min_text_len（拦截页/登录页通常远小于此）。
      min_text_len 默认 200，保持后台/MCP 既有口径；Helper 回传的短回答分享页可传更小值。
    - 信源：接口 JSON 优先于 DOM，按真实目标 URL 去重；返回 citations / citation_status 等字段。
    - diagnostics_tag 非空且状态为 extract_failed/partial 时，落盘诊断包。
    """
    out_path = Path(out_path)
    out_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = out_path.with_suffix(".tmp.png")
    platform_l = (platform_code or "").lower()
    # 百度AI+ 风控冷却：命中验证页后的冷却期内不启动浏览器，直接返回可重试失败。
    if platform_l == "baidu_ai" and BAIDU_SHOT_COOLDOWN_SECONDS:
        remain = _baidu_block_remaining()
        if remain > 0:
            reason = f"百度安全验证冷却中（约 {max(1, remain // 60)} 分钟后可重试）"
            log.warning("share screenshot skipped %s: %s", url, reason)
            return {"ok": False, "bytes": 0, "text_len": 0, "reason": reason,
                    "verification_blocked": True, "retry_after_seconds": remain,
                    "text": "", "links": [], "citations": [],
                    "citation_expected_count": None,
                    "citation_extracted_count": 0, "citation_extra_count": 0,
                    "citation_status": "empty", "citation_warning": "",
                    "network_summary": [], "diagnostics_dir": "",
                    "product_cards": [], "source_toggle_clicked": False}
    baidu_verify_reason = ""
    text_len = 0
    page_text = ""
    page_links: list[str] = []
    source_toggle_clicked = False
    source_dom = ""
    page_html = ""
    product_cards: list[dict] = []
    response_objects: list = []
    network_summary: list[dict] = []
    api_items: list[dict] = []
    dom_items: list[dict] = []
    citation_items: list[dict] = []
    expected: int | None = None
    citation_status = "empty"
    citation_warning = ""
    diagnostics_dir = ""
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
                # 必须在 goto 前注册：千问信源接口可能在首屏渲染时就已经返回。
                try:
                    page.on("response", lambda r: response_objects.append(r)
                            if len(response_objects) < 400 else None)
                except Exception:  # noqa: BLE001
                    response_objects = []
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
                    if cur == last and cur > min_text_len:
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
                # DeepSeek/豆包/千问等分享页用“N 个网页 / N 篇资料 / 共参考 N 篇资料”
                # 折叠信源；先点击展开，否则 DOM 往往只暴露回答正文里的少量链接。
                try:
                    before_count = int(page.evaluate(_DOM_LINK_COUNT_JS) or 0)
                except Exception:  # noqa: BLE001
                    before_count = 0
                try:
                    source_toggle_clicked = bool(int(page.evaluate(_EXPAND_SOURCES_JS) or 0))
                except Exception:  # noqa: BLE001
                    source_toggle_clicked = False
                if source_toggle_clicked:
                    # 不能只固定等 2.8 秒：先给接口/DOM 一个基础窗口，再在
                    # 链接数量增长时轮询到稳定；接口-only 的页面也至少等 2 秒。
                    page.wait_for_timeout(2000)
                    deadline = time.time() + 4.0
                    last_count = before_count
                    grew = False
                    while time.time() < deadline:
                        try:
                            cur_count = int(page.evaluate(_DOM_LINK_COUNT_JS) or 0)
                        except Exception:  # noqa: BLE001
                            cur_count = last_count
                        if cur_count > before_count:
                            grew = True
                        if grew and cur_count == last_count:
                            break
                        last_count = cur_count
                        page.wait_for_timeout(300)
                    try:
                        page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
                        page.wait_for_timeout(700)
                        page.evaluate("window.scrollTo(0, 0)")
                        page.wait_for_timeout(400)
                    except Exception:  # noqa: BLE001
                        pass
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
                # 百度AI+ 风控页识别：安全验证/验证码页走单独失败分支并进入冷却，
                # 不再尝试找 AI 卡片，也不截整页验证图。
                if platform_l == "baidu_ai":
                    try:
                        _page_title = page.title() or ""
                    except Exception:  # noqa: BLE001
                        _page_title = ""
                    try:
                        _page_url = page.url or url
                    except Exception:  # noqa: BLE001
                        _page_url = url
                    if _baidu_verify_blocked(page_text, _page_url, _page_title):
                        baidu_verify_reason = (
                            f"百度安全验证拦截（页面仅 {len(page_text)} 字，"
                            f"URL={_page_url[:120]}）")
                        if BAIDU_SHOT_COOLDOWN_SECONDS:
                            _baidu_set_block(BAIDU_SHOT_COOLDOWN_SECONDS)
                        log.warning("baidu share screenshot blocked: %s", url)
                # ---- 信源提取：接口 JSON 优先，DOM 兜底 ----
                try:
                    api_items, network_summary = _collect_network_citations(
                        response_objects, platform_code=platform_code)
                except Exception:  # noqa: BLE001
                    api_items, network_summary = [], []
                for item in api_items:
                    item["source"] = "api"
                try:
                    dom_items = page.evaluate(_DOM_CITATIONS_JS) or []
                except Exception:  # noqa: BLE001
                    dom_items = []
                for item in dom_items:
                    item["source"] = "dom"
                # 接口结果优先，DOM 补充；_normalize_citation_items 统一解中转和去重。
                citation_items = _normalize_citation_items(
                    api_items + dom_items, share_url=url, platform_code=platform_code)
                expected = _parse_declared_count(page_text)
                citation_status, citation_warning = _citation_status(
                    expected, len(citation_items))
                extra_count = (
                    max(0, len(citation_items) - expected)
                    if expected is not None else 0
                )
                extra_items = (
                    citation_items[expected:] if extra_count else []
                )
                # 提取数超过声明数时也落诊断包，列出多出的来源供人工核验。
                needs_diagnostics = (
                    citation_status in ("extract_failed", "partial")
                    or extra_count > 0
                )
                # 诊断包需要页面 HTML / 信源 DOM，必须在浏览器关闭前取。
                if diagnostics_tag and needs_diagnostics:
                    try:
                        page_html = page.content()
                    except Exception:  # noqa: BLE001
                        page_html = ""
                    try:
                        source_dom = page.evaluate(_SOURCE_DOM_JS) or ""
                    except Exception:  # noqa: BLE001
                        source_dom = ""
                # 商品卡：豆包分享页 SSR 数据在 page HTML 里，先取 HTML 再解析。
                # 非豆包页面没有 render_ecom_card_widget 标记，解析会立即返回空。
                try:
                    page_html = page.content()
                except Exception:  # noqa: BLE001
                    page_html = ""
                try:
                    product_cards = extract_product_cards(page_html)
                except Exception:  # noqa: BLE001
                    product_cards = []
                # 刚生成的豆包分享页可能先返回正文、数秒后才补全商品卡 SSR 数据。
                # 首次解析为空时用同一浏览器上下文重新拉取页面 HTML（不改动已渲染
                # 页面和截图），最多重试 3 次，避免 Farm 新分享漏卡。
                if not product_cards and (platform_code or "").lower() == "doubao":
                    for _ in range(3):
                        try:
                            page.wait_for_timeout(2000)
                            fresh = page.request.get(url, timeout=15000)
                            if not fresh.ok:
                                continue
                            fresh_html = fresh.text()
                            fresh_cards = extract_product_cards(fresh_html)
                            if fresh_cards:
                                product_cards = fresh_cards
                                page_html = fresh_html
                                break
                        except Exception:  # noqa: BLE001
                            break
                # 百度AI+：只截搜索结果页顶部的 AI 总结卡，避免整页搜索结果。
                # 找不到卡片时不退回整页（保留旧图/留空），避免再次出现全屏截图。
                shot_done = False
                shot_blocked = False
                if platform_l == "baidu_ai" and not baidu_verify_reason:
                    try:
                        page.evaluate(_BAIDU_AI_EXPAND_FOLD_JS)
                        page.wait_for_timeout(600)
                    except Exception:  # noqa: BLE001
                        pass
                    try:
                        card_idx = page.evaluate(_BAIDU_AI_CARD_INDEX_JS)
                    except Exception:  # noqa: BLE001
                        card_idx = -1
                    if isinstance(card_idx, int) and card_idx >= 0:
                        try:
                            card = page.locator("div.cosc-card").nth(card_idx)
                            card.scroll_into_view_if_needed(timeout=3000)
                            card.screenshot(path=str(tmp_path))
                            shot_done = True
                        except Exception:  # noqa: BLE001
                            shot_done = False
                    if not shot_done:
                        shot_blocked = True
                        tmp_path.unlink(missing_ok=True)
                if not shot_done and not shot_blocked and not baidu_verify_reason:
                    page.screenshot(path=str(tmp_path), full_page=full_page)
            finally:
                browser.close()
        size = tmp_path.stat().st_size if tmp_path.exists() else 0
        # 本地复刻：把渲染后的完整 DOM 一并落盘（配合截图做离线快照）。
        if html_path and page_html:
            try:
                hp = Path(html_path)
                hp.parent.mkdir(parents=True, exist_ok=True)
                hp.write_text(page_html, encoding="utf-8")
            except Exception as exc:  # noqa: BLE001 快照失败不影响截图
                log.warning("share html snapshot failed %s: %s", url, exc)
        ok = size > 2000 and text_len > min_text_len
        if not ok or baidu_verify_reason:
            if diagnostics_tag and needs_diagnostics:
                diagnostics_dir = _write_diagnostics(
                    diagnostics_root or DIAG_ROOT, diagnostics_tag,
                    shot_path=tmp_path if tmp_path.exists() else None,
                    page_html=page_html, source_dom=source_dom,
                    network_summary=network_summary,
                    extract_result={
                        "share_url": url,
                        "platform_code": platform_code,
                        "citation_expected_count": expected,
                        "citation_extracted_count": len(citation_items),
                        "citation_extra_count": extra_count,
                        "citation_status": citation_status,
                        "citation_warning": citation_warning,
                        "citations": citation_items,
                        "extra_citations": extra_items,
                        "screenshot_valid": False,
                        "source_toggle_clicked": source_toggle_clicked,
                    },
                )
            tmp_path.unlink(missing_ok=True)
            reason = f"截图无效（{size}B / 正文采样 {text_len} 字，疑似拦截页或空白页）"
            if shot_blocked:
                reason = "未找到百度AI+总结卡片（按规则不截整页，保留旧图/留空）"
            if baidu_verify_reason:
                reason = baidu_verify_reason
            result = {"ok": False, "bytes": 0, "text_len": text_len,
                      "reason": reason,
                      "verification_blocked": bool(baidu_verify_reason),
                      "text": page_text, "links": page_links, "citations": citation_items,
                      "citation_expected_count": expected,
                      "citation_extracted_count": len(citation_items),
                      "citation_extra_count": extra_count,
                      "citation_status": citation_status,
                      "citation_warning": citation_warning,
                      "network_summary": network_summary,
                      "diagnostics_dir": diagnostics_dir,
                      "product_cards": product_cards,
                      "source_toggle_clicked": source_toggle_clicked}
            if baidu_verify_reason and BAIDU_SHOT_COOLDOWN_SECONDS:
                result["retry_after_seconds"] = BAIDU_SHOT_COOLDOWN_SECONDS
            return result
        os.replace(tmp_path, out_path)
        if platform_l == "baidu_ai":
            _baidu_clear_block()  # 能成功出图说明风控已解除
        if diagnostics_tag and needs_diagnostics:
            diagnostics_dir = _write_diagnostics(
                diagnostics_root or DIAG_ROOT, diagnostics_tag,
                shot_path=out_path, page_html=page_html, source_dom=source_dom,
                network_summary=network_summary,
                extract_result={
                    "share_url": url,
                    "platform_code": platform_code,
                    "citation_expected_count": expected,
                    "citation_extracted_count": len(citation_items),
                    "citation_extra_count": extra_count,
                    "citation_status": citation_status,
                    "citation_warning": citation_warning,
                    "citations": citation_items,
                    "extra_citations": extra_items,
                    "source_toggle_clicked": source_toggle_clicked,
                },
            )
        return {"ok": True, "bytes": size, "text_len": text_len, "reason": "",
                "verification_blocked": False,
                "elapsed_ms": int((time.time() - started) * 1000),
                "text": page_text, "links": page_links, "citations": citation_items,
                "citation_expected_count": expected,
                "citation_extracted_count": len(citation_items),
                "citation_extra_count": extra_count,
                "citation_status": citation_status,
                "citation_warning": citation_warning,
                "network_summary": network_summary,
                "diagnostics_dir": diagnostics_dir,
                "product_cards": product_cards,
                "source_toggle_clicked": source_toggle_clicked}
    except Exception as exc:  # noqa: BLE001 尽力而为：失败时保持原缩略图状态
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001
            pass
        log.warning("share screenshot failed %s: %s", url, exc)
        return {"ok": False, "bytes": 0, "text_len": text_len,
                "reason": f"{type(exc).__name__}: {exc}",
                "verification_blocked": bool(baidu_verify_reason),
                "text": page_text, "links": page_links, "citations": citation_items,
                "citation_expected_count": expected,
                "citation_extracted_count": len(citation_items),
                "citation_extra_count": extra_count,
                "citation_status": citation_status,
                "citation_warning": citation_warning,
                "network_summary": network_summary,
                "product_cards": product_cards,
                "source_toggle_clicked": source_toggle_clicked}
