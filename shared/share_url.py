"""公开分享链接的统一规则（桌面端与服务端共用）。

只接受平台允许公开访问的回答分享地址：
- DeepSeek: chat.deepseek.com/share/<id>
- 豆包:     doubao.com/thread/<id>
- 千问:     qianwen.my.cn/share/chat/<id>（也兼容 qianwen.com/share/...）
- Kimi:     kimi.com / moonshot.cn 下的 /share/（真实格式待抓包确认）
- 元宝:     yb.tencent.com/s/<id>

私有 /chat/、/conversation/、/a/chat/s/ 等会话地址一律拒绝。
"""

from __future__ import annotations

import re
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

MAX_URL_LEN = 1000

# 平台自身域名（含子域名）
PLATFORM_HOSTS: dict[str, tuple[str, ...]] = {
    "deepseek": ("deepseek.com",),
    "doubao": ("doubao.com",),
    "qwen": ("qianwen.com", "qianwen.my.cn"),
    "kimi": ("kimi.com", "moonshot.cn"),
    "yuanbao": ("yb.tencent.com", "yuanbao.tencent.com"),
}

# 平台公开分享路径（正则，匹配 path）
PUBLIC_PATH_RULES: dict[str, tuple[str, ...]] = {
    "deepseek": (r"^/share/",),
    "doubao": (r"^/thread/",),
    "qwen": (r"^/share/",),
    "kimi": (r"^/share/",),
    "yuanbao": (r"^/s/",),
}

# 未知平台只接受通用 /share/，避免把任意链接当分享链接
GENERIC_PUBLIC_PATH = r"^/share/"

# 私有会话路径；公共 /share/ 路径不在此列
PRIVATE_PATH_RE = re.compile(r"^/(?:chat|conversation|a/chat|c)/", re.I)

_TRACKING_PARAMS = {
    "gclid", "fbclid", "msclkid", "yclid", "igshid",
}
_URL_RE = re.compile(r"https?://[^\s<>\"'`]+", re.I)
_TRAILING = ".,;!?，。；！？、）】》」』\"'`"


def _bare_host(host: str) -> str:
    host = (host or "").strip().lower().rstrip(".")
    return host[4:] if host.startswith("www.") else host


def _host_matches(host: str, roots: tuple[str, ...]) -> bool:
    host = _bare_host(host)
    return any(host == root or host.endswith("." + root) for root in roots)


def platform_from_url(url: str) -> str:
    """从分享链接推断平台；无法识别返回空字符串。"""
    try:
        host = _bare_host(urlparse((url or "").strip()).hostname or "")
    except ValueError:
        return ""
    if not host:
        return ""
    for code, roots in PLATFORM_HOSTS.items():
        if _host_matches(host, roots):
            return code
    return ""


def _clean_query(query: str) -> str:
    kept = []
    for key, value in parse_qsl(query or "", keep_blank_values=True):
        low = key.lower()
        if low.startswith("utm_") or low in _TRACKING_PARAMS:
            continue
        kept.append((key, value))
    return urlencode(kept, doseq=True)


def normalize_share_url(url: str, platform_code: str = "") -> str:
    """校验并规范化公开分享链接；不合法返回空字符串。

    - 去 fragment、去 utm_* 等跟踪参数；
    - 按平台校验域名与公开路径；
    - 拒绝私有会话地址。
    """
    raw = (url or "").strip().strip(_TRAILING)
    if not raw or len(raw) > MAX_URL_LEN or not re.match(r"https?://", raw, re.I):
        return ""
    try:
        parsed = urlparse(raw)
    except ValueError:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    host = _bare_host(parsed.hostname)
    if not host or " " in host:
        return ""
    netloc = (parsed.netloc or "").lower().rstrip(".")
    if "@" in netloc:
        netloc = netloc.rsplit("@", 1)[1]
    if not netloc:
        return ""
    path = parsed.path or "/"
    code = (platform_code or "").strip().lower()
    if code in ("share", "manual", "unknown"):
        code = ""
    host_code = platform_from_url(raw)
    if code and host_code and code != host_code:
        return ""
    effective = code or host_code
    if effective:
        if not _host_matches(host, PLATFORM_HOSTS.get(effective, ())):
            # 明确指定平台时必须是对应平台域名；未知平台走通用规则
            if host_code:
                return ""
            if effective in PLATFORM_HOSTS:
                return ""
        rules = PUBLIC_PATH_RULES.get(effective, ())
        if rules and not any(re.match(rule, path, re.I) for rule in rules):
            return ""
    else:
        if not re.match(GENERIC_PUBLIC_PATH, path, re.I):
            return ""
    if PRIVATE_PATH_RE.match(path) and "/share/" not in path.lower():
        return ""
    query = _clean_query(parsed.query)
    return urlunparse((parsed.scheme.lower(), netloc, path, "", query, ""))


def is_public_share_url(url: str, platform_code: str = "") -> bool:
    return bool(normalize_share_url(url, platform_code))


def extract_share_urls_from_text(text: str, platform_code: str = "") -> list[str]:
    """从剪贴板等混合文本中提取全部合法公开分享链接。"""
    out: list[str] = []
    seen: set[str] = set()
    for raw in _URL_RE.findall(text or ""):
        candidate = normalize_share_url(raw, platform_code)
        if candidate and candidate not in seen:
            seen.add(candidate)
            out.append(candidate)
    return out


def first_share_url_from_text(text: str, platform_code: str = "") -> str:
    urls = extract_share_urls_from_text(text, platform_code)
    return urls[0] if urls else ""


def build_share_url(platform_code: str, share_id: str) -> str:
    """已知平台且已抓包确认构造规则时，用 share ID 生成公开链接。

    未确认的平台返回空字符串，避免凭猜测构造。
    """
    share_id = (share_id or "").strip()
    if not share_id:
        return ""
    code = (platform_code or "").strip().lower()
    if code == "yuanbao":
        return f"https://yb.tencent.com/s/{share_id}"
    return ""
