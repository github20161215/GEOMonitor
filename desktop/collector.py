"""本机浏览器采集：用访客自己的 Chrome/Edge、自己的网络和账号提问。

只负责「打开对话页 → 输入问题 → 等回答 → 抓正文/引用」，
品牌提及解析与入库统一在服务端完成（与网页版口径一致）。

登录态保存在本机 %APPDATA%/AnswerBitCollector/profiles/<platform>，
不会上传服务器。
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
import time
from urllib.parse import urlparse

try:  # 包内运行（python -m desktop.main）
    from .stream_capture import StreamCapture
    from .stream_parsers import parse_stream
except ImportError:  # 直接运行（python desktop/main.py）
    from stream_capture import StreamCapture
    from stream_parsers import parse_stream

try:
    from shared.share_capture import ShareUrlCapturer
    from shared.share_url import (
        first_share_url_from_text,
        normalize_share_url,
    )
except ImportError:  # 直接运行/打包时把仓库根目录加入路径
    sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    from shared.share_capture import ShareUrlCapturer
    from shared.share_url import (
        first_share_url_from_text,
        normalize_share_url,
    )


def _ensure_frozen_browser_path() -> None:
    """打包成 EXE 后，让 Playwright/Patchright 能找到本机已有的浏览器缓存。

    PyInstaller 冻结环境里 patchright 默认把 PLAYWRIGHT_BROWSERS_PATH 设为 "0"
    （到 EXE 解压目录找浏览器），但浏览器二进制没有打进 EXE，内置 Chromium 会报
    "Executable doesn't exist"，百度AI+ 只能回退系统 Chrome，遇到企业代理策略
    时仍会失败。这里主动指向本机 Playwright 缓存（%LOCALAPPDATA%/ms-playwright），
    缓存不存在时保持原行为（回退系统 Chrome/Edge），不影响其它平台。
    """
    if not getattr(sys, "frozen", False):
        return
    if os.environ.get("PLAYWRIGHT_BROWSERS_PATH"):
        return
    if os.name == "nt":
        base = os.path.join(
            os.environ.get("LOCALAPPDATA") or os.path.expanduser("~"),
            "ms-playwright",
        )
    elif sys.platform == "darwin":
        base = os.path.expanduser("~/Library/Caches/ms-playwright")
    else:
        base = os.path.expanduser("~/.cache/ms-playwright")
    if os.path.isdir(base):
        os.environ["PLAYWRIGHT_BROWSERS_PATH"] = base


_ensure_frozen_browser_path()

def merge_citation_links(dom_links, stream_links, limit: int = 200) -> list[str]:
    """合并 DOM 与网络流信源，按完整 URL（去 fragment）去重。

    不能只在 DOM 少于 3 条时才用网络流：分享页常在 DOM 只渲染 3 张卡片，
    网络流里却有几十条引用。
    """
    out: list[str] = []
    seen: set[str] = set()
    for url in list(dom_links or []) + list(stream_links or []):
        url = (url or "").strip()
        if not url.startswith("http"):
            continue
        key = url.split("#", 1)[0].lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(url)
        if len(out) >= limit:
            break
    return out


DEFAULT_SELECTORS = {
    "new_chat": "",
    "input": "textarea",
    "send": "button[type=submit]",
    "answer": "main",
    "answer_candidates": [],
    "cite": "",
    "stop": "",
    "share_trigger": (
        'button:has-text("分享"), [role="button"]:has-text("分享"), '
        '[aria-label*="分享"]'
    ),
    "share_copy": (
        'button:has-text("复制链接"), [role="menuitem"]:has-text("复制链接"), '
        'button:has-text("复制分享链接"), [role="menuitem"]:has-text("复制分享链接")'
    ),
    # 等待参数（与服务端 collector_browser.py 同名同义，0 表示用默认行为）
    "min_wait_secs": 0,
    "stable_secs": 0,
    "min_answer_chars": 0,
    "answer_start_timeout": 0,
    "captcha_grace_secs": 0,
    # 网络层完成判据（2026-11-06）：命中平台完成接口的 URL 片段 / 解析器名 / 结束后的 DOM 稳定时间
    "stream_urls": [],
    "stream_parser": "",
    "stream_settle_secs": 0,
    # 页面就绪 / 分享抓取预算（2026-11-12）：平台可覆盖，0 表示用调用方默认
    "ready_timeout": 0,
    "ready_timeout_cold": 0,
    "share_deadline_secs": 30,
}

# 平台实测预设：服务端 `_desktop_platforms` 也会下发同一份，桌面端保留一份
# 作为旧版服务端/离线调试时的兜底。空字符串表示用 Enter 发送。
PLATFORM_SELECTORS = {
    "qwen": {
        "new_chat": "text=新对话",
        "input": '[contenteditable="true"]',
        "send": "",
        "login_indicator": (
            '[role="dialog"][class*="login"], '
            '[class*="login-modal"][class*="mask"], '
            '[class*="login-dialog"]'
        ),
        "answer": ".answer-common-card",
        "cite": ".answer-common-card a[href]",
        "cite_expand": True,
        # 千问验证码频繁：给 120 秒人工过码窗口
        "captcha_grace_secs": 120,
        # 分享工具栏/弹窗渲染慢，留足预算
        "share_deadline_secs": 40,
        # 实测（2026-11-06）：chat2.qianwen.com/api/v2/chat 返回 text/event-stream，
        # 每帧 messages[].content 是累计正文，最后一帧 status=complete。
        "stream_urls": ["/api/v2/chat"],
        "stream_parser": "qwen",
        "stream_settle_secs": 1.0,
    },
    "doubao": {
        "new_chat": '[data-testid="create_conversation_button"]',
        "input": '[contenteditable="true"]',
        "send": "",
        "login_indicator": '[data-testid="to_login_button"], [data-testid="not_login_about_us"]',
        # 2026-11-30 实测：首页会弹「下载电脑版」引导弹窗（Radix 全屏遮罩，
        # pointer-events 拦截点击），输入框节点存在但写不进内容。
        # 先点「下次提醒我」或弹窗右上角关闭按钮。
        "dismiss_overlay": (
            '[role="dialog"] button:has-text("下次提醒我"), '
            '[role="dialog"] button[aria-label="关闭"]'
        ),
        "login_trigger": '[data-testid="to_login_button"]',
        # 新版工作台 UI：思考区（data-thinking-box）会先出现，正文区在 receive_message 内
        "answer_candidates": [
            '[data-testid="receive_message"] [class*="md-box-root"]',
            '[data-testid="receive_message"] [data-testid="message_text_content"]',
        ],
        "cite": '[data-testid="receive_message"] a[href]',
        "cite_expand": True,
        # 生成中才可见的停止按钮；:visible 让常驻隐藏节点不参与计数
        "stop": '[data-testid="chat_input_local_break_button"]:visible',
        "min_wait_secs": 12,
        "stable_secs": 6,
        "min_answer_chars": 200,
        "answer_start_timeout": 180,
        # 冷启动 / 无 Chrome 回退 Edge/Chromium 时豆包首屏可能较慢
        "ready_timeout": 35,
        "ready_timeout_cold": 45,
        # 实测（2026-11-06）：www.doubao.com/chat/completion 返回 text/event-stream，
        # 正文分散在 CHUNK_DELTA 与 STREAM_CHUNK 的 text_block 里，流结束即生成结束。
        "stream_urls": ["/chat/completion"],
        "stream_parser": "doubao",
        "stream_settle_secs": 1.0,
    },
    # DeepSeek 前端稳定类名（其自身滚动逻辑即用 ds-assistant-message-main-content）：
    # 正文容器天然不含 ds-think-content 思考区；推理型回答中途停顿远超 2.5s。
    "deepseek": {
        "new_chat": "text=新对话",
        "input": "textarea",
        "send": "",
        "answer": ".ds-assistant-message-main-content",
        "answer_candidates": [
            ".ds-markdown",
            "[class*='ds-assistant-message-main-content']",
        ],
        "cite": ".ds-assistant-message-main-content a[href], .ds-markdown a[href]",
        "cite_expand": True,
        "min_wait_secs": 20,
        "stable_secs": 10,
        "min_answer_chars": 300,
        "answer_start_timeout": 240,
        # 生成结束以这两个 SSE 接口的请求生命周期为准；body 解析作为增强
        "stream_urls": [
            "/api/v0/chat/completion",
            "/api/v0/chat/resume_stream",
            "/api/v0/chat/continue",
        ],
        "stream_parser": "deepseek",
        "stream_settle_secs": 1.0,
    },
    "kimi": {
        "new_chat": 'text=新建会话',
        # 2026-11-12：新版 Kimi 的编辑器初始 contenteditable=false，
        # 只认 [contenteditable="true"] 会在页面已渲染时误判未就绪。
        "input": (
            '[contenteditable="true"], .chat-input-editor, '
            '[data-testid="chat-editor"] .chat-input-editor, '
            '[data-testid="chat-editor"] textarea'
        ),
        # 新版 Kimi 的发送键是 .send-button-container；找不到时 _send 仍会回退 Enter
        "send": ".send-button-container",
        "login_indicator": (
            ".login-modal-next-mask, .login-desktop-cn, "
            '[data-testid="login-phone-input"], '
            '[data-testid="login-code-input"], '
            '[data-testid="login-submit"]'
        ),
        "login_trigger": 'header button:has-text("登录"), button:has-text("登录")',
        # Kimi 暂无稳定的回答区引用选择器：保持为空，不抓全页；信源仅靠网络流补充
        "cite": "",
        # 2026-11-13 实测：新版分享入口是无文字/aria 的图标按钮，
        # svg 带 name="Share_a"；文本/aria 选择器全部落空。
        "share_trigger": (
            'div.icon-button:has(svg[name="Share_a"]), '
            '[role="button"]:has(svg[name="Share_a"]), '
            'button:has(svg[name="Share_a"]), '
            'svg[name="Share_a"], '
            'div[aria-label*="分享"], button:has-text("分享")'
        ),
        # 有来源面板时允许通用展开；找不到入口会直接跳过，不会退回全页链接
        "cite_expand": True,
        # 思考区先输出且会短暂稳定：流结束前不能只靠 2.5 秒 DOM 判稳
        "min_wait_secs": 12,
        "stable_secs": 8,
        "min_answer_chars": 300,
        "answer_start_timeout": 240,
        # 实测（2026-11-06）：Connect 流 application/connect+json，
        # block.text.content 增量是正文，MESSAGE_STATUS_COMPLETED 结束。
        "stream_urls": ["/kimi.gateway.chat.v1.ChatService/Chat"],
        "stream_parser": "kimi",
        "stream_settle_secs": 1.0,
        # 2026-11-12：Kimi 冷启动慢，页面就绪独立预算；分享工具栏在消息行内，
        # 给 40 秒避免 18 秒 deadline 在工具栏渲染前就超时。
        "ready_timeout": 35,
        "ready_timeout_cold": 45,
        "share_deadline_secs": 40,
    },
    # 元宝（2026-10 实测类名；类名漂移时仍保留文本锚点和结构兜底）
    "yuanbao": {
        "new_chat": 'text="新建对话"',
        "input": '[contenteditable="true"], textarea',
        # 新版 UI 的发送键是 aria-label="发送" 的 div；旧版是 #yuanbao-send-btn，两者都保留
        "send": 'div[aria-label="发送"], #yuanbao-send-btn',
        # 2026-11-09 实测：回答工具栏和分享弹窗都用 aria-label，按钮本身是 div
        "share_trigger": (
            'div[aria-label="分享"], [aria-label*="分享"], '
            'button:has-text("分享")'
        ),
        "share_copy": (
            'div[aria-label*="复制链接"], [role="button"][aria-label*="复制链接"], '
            'button:has-text("复制链接"), [role="menuitem"]:has-text("复制链接")'
        ),
        "login_indicator": ".agent-dialogue__tool__login, .hyc-login__dialog",
        "dismiss_overlay": (
            'button[data-testid="unified-guide-cta"], '
            ".unified-guide-content_closeBtn__OIkku, "
            '.t-dialog:has-text("无水印保存功能") button[aria-label="关闭"]'
        ),
        "activity_timeout": 20,
        "answer_start_timeout": 75,
        "answer": (
            ".agent-chat__list__content-wrapper [class*='markdown'], "
            ".agent-dialogue__content-wrapper [class*='markdown'], "
            "[class*='hyc-common-markdown']"
        ),
        "answer_candidates": [
            ".agent-chat__list__content-wrapper [class*='markdown']",
            ".agent-dialogue__content-wrapper [class*='markdown']",
            "[class*='hyc-common-markdown']",
            ".agent-chat__list__content-wrapper [class*='conv-item']",
        ],
        "cite": (
            ".hyc-common-markdown__ref_card a[href], "
            ".agent-chat__list__content-wrapper a[href]"
        ),
        # 实测（2026-11-06）：yuanbao.tencent.com/api/chat/<id> 返回 text/event-stream，
        # deepSearchAgent.contents 按 cmpid 分组增量；meta + [DONE] 表示结束。
        # 用正则限定「chat + 会话 id」，避免把 /api/chat/ 下其他接口误判为完成。
        "stream_urls": [
            r"re:/api/chat/(?:[A-Za-z0-9_-]*\d[A-Za-z0-9_-]*|[A-Za-z0-9_-]{8,})(?:\?|$)"
        ],
        "stream_parser": "yuanbao",
        "stream_settle_secs": 1.0,
    },
    # 百度AI+：百度搜索结果页顶部的 AI 总结（不是文心聊天页）。
    # 不登录、无输入框对话流程；每条 query 直接打开搜索 URL，提取 DOM。
    "baidu_ai": {
        "search_mode": True,
        "search_url": "https://www.baidu.com/s?ie=utf-8&wd={query}",
        "new_chat": "",
        "input": "textarea",
        "send": "",
        "login_indicator": "",
        "answer": "div.result-op.c-container.new-pmd",
        "answer_candidates": ["div.cosc-card"],
        "cite": "",
        "min_wait_secs": 0,
        "stable_secs": 0,
        "min_answer_chars": 20,
        "answer_start_timeout": 30,
        "ready_timeout": 15,
        "ready_timeout_cold": 20,
        "share_deadline_secs": 10,
    },
}

# 千问统一入口：避免经过 tongyi.com/qianwen 或 /qianwen/ 中间重定向后卡骨架屏
QWEN_CHAT_URL = "https://www.qianwen.com/"
KIMI_CHAT_URL = "https://www.kimi.com/"

# 浏览器级直连：国内 AI 平台和风控校验资源不经过用户本机代理。
DOMESTIC_DIRECT_BYPASS = ";".join((
    "localhost", "127.0.0.1", "<local>",
    "deepseek.com", "*.deepseek.com",
    "doubao.com", "*.doubao.com", "*.bytedance.com", "*.zijieapi.com",
    "*.byteimg.com", "*.volccdn.com",
    "kimi.com", "*.kimi.com", "moonshot.cn", "*.moonshot.cn",
    "qianwen.com", "*.qianwen.com",
    "aliyun.com", "*.aliyun.com", "aliyuncs.com", "*.aliyuncs.com",
    "alicdn.com", "*.alicdn.com", "*.tbcdn.cn",
    "tencent.com", "*.tencent.com", "qq.com", "*.qq.com",
    "baidu.com", "*.baidu.com", "*.bdstatic.com", "*.baidustatic.com",
))

# 风控冷却阶梯：第 1 次 10 分钟、第 2 次 2 小时、连续第 3 次当天停止该平台。
# -1 表示冷却到本地时间次日 0 点。
RISK_COOLDOWN_STEPS = (10 * 60, 2 * 60 * 60, -1)


def _seconds_until_tomorrow(now: float | None = None) -> int:
    """距离本地时间次日 0 点的秒数（至少 60 秒）。"""
    now = time.time() if now is None else now
    local = time.localtime(now)
    tomorrow = time.mktime((
        local.tm_year, local.tm_mon, local.tm_mday + 1,
        0, 0, 0, 0, 0, -1,
    ))
    return max(60, int(tomorrow - now))

# 与 backend/app/collector_browser.py 保持一致的回答区兜底链
ANSWER_FALLBACKS = [
    ".answer-common-card",
    ".agent-chat__list__content-wrapper [class*='markdown']",
    ".agent-dialogue__content-wrapper [class*='markdown']",
    "[class*='hyc-common-markdown']",
    ".agent-chat__list__content-wrapper [class*='conv-item']",
    ".agent-dialogue__content-wrapper [class*='content']",
    '[data-testid*="receive_message"]',
    '[data-testid*="assistant"]',
    '[data-testid*="message"]',
    '[class*="receive-message"]',
    '[class*="receive_message"]',
    '[class*="message-content"]',
    '[class*="wrapper-answer"]',
    '[class*="markdown"]',
    "main",
]

# 新消息锚点：用于判断“发送后页面真的多了一条消息/回答”，
# 避免只盯回答节点导致上一轮内容被当成新回答。
ACTIVITY_SELECTORS = [
    '[data-testid*="message"]',
    '[data-testid*="chat-item"]',
    '[class*="conv-item"]',
    '[class*="message-item"]',
    '[class*="chat-item"]',
    '[class*="user-message"]',
    '[class*="user_message"]',
    '[class*="question-item"]',
    '[class*="receive-message"]',
    "article",
]

UI_CHROME_LABELS = {
    "对话", "新对话", "新建对话", "图像生成", "图片生成", "PPT 生成", "帮我写作", "写作",
    "视频生成", "录音转写", "音乐生成", "更多", "专家", "智能体", "AI 搜索", "深度思考",
    "联网搜索", "发送", "停止生成", "复制", "重新生成", "分享", "点赞", "点踩", "编辑",
    "展开", "收起", "登录", "注册", "首页", "发现", "我的", "文档", "翻译", "学习", "工作",
    "回到顶部", "上传", "附件", "语音", "清空对话",
    "相关视频", "参考来源", "参考资料", "为你推荐", "猜你想问",
}
UI_CHROME_RES = (
    re.compile(r"^(今天|昨天|前天|刚刚|上午|下午|晚上)\s*\d{0,2}:?\d{0,2}$"),
    re.compile(r"^\d{1,2}:\d{2}(:\d{2})?$"),
    re.compile(r"^\d{4}[-/年]\d{1,2}[-/月]\d{1,2}日?$"),
    # 豆包/DeepSeek 的思考/搜索状态行（不是回答正文，避免误伤以「深度思考」开头的正文）
    re.compile(r"^(细化搜索|正在搜索|已搜索)(\s*query.*)?$"),
    re.compile(r"^(正在思考|思考中)$"),
    re.compile(r"^已深度思考\s*[（(].{0,40}[)）]$"),
)
GENERIC_CONTAINERS = ("main", "body", "#app", "#root", "div")

CAPTCHA_KEYWORDS = (
    "请拖动下方滑块", "拖动滑块", "完成验证", "安全验证", "请完成以下操作",
    "通过验证以确保正常访问", "请选择所有符合", "拖拽到下方", "请按住滑块",
    "请完成下列验证", "点击此处完成验证", "请拖拽", "语义推理",
    "请求过于频繁", "操作过于频繁", "访问过于频繁",
)
CAPTCHA_URL_HINTS = (
    "verifycenter/captcha", "verify.zijieapi.com", "captcha/v2",
    "captcha-delivery", "geetest", "nocaptcha", "action=captcha",
    "baxia-dialog-content", "punish?x5secdata",
)
QUOTA_TEXT_HINTS = (
    "额度紧张", "额度不足", "余额不足", "额度已用完", "免费额度已用完",
    "今日额度已用完", "账户余额不足", "服务额度已用尽", "开通豆包订阅",
)
VISIBLE_IFRAMES_JS = """
() => Array.from(document.querySelectorAll('iframe')).filter(el => {
  const r = el.getBoundingClientRect();
  if (r.width <= 60 || r.height <= 60) return false;
  // 祖级 display:none / visibility:hidden / opacity:0 也要算隐藏
  let n = el;
  while (n && n !== document.documentElement) {
    const cs = getComputedStyle(n);
    if (cs.display === 'none' || cs.visibility === 'hidden'
        || Number(cs.opacity || 1) < 0.05) return false;
    n = n.parentElement;
  }
  return true;
}).map(el => el.src || '')
"""
# 通用来源面板展开：只在当前回答附近找“N 篇资料 / N 个网页 / 参考来源 / 查看全部”，
# 不点外链，不点整页导航。
SOURCE_TOGGLE_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0
      && cs.display !== 'none' && cs.visibility !== 'hidden'
      && Number(cs.opacity || 1) > 0.1;
  };
  const answerSelectors = [
    '.ds-assistant-message-main-content',
    '.answer-common-card',
    '[class*="assistant-message"]',
    '[class*="agent-dialogue__content"]',
    '[class*="markdown"]'
  ];
  const answers = [...document.querySelectorAll(answerSelectors.join(','))]
    .filter(visible);
  const answer = answers.pop();
  if (!answer) return false;
  // 从父节点找消息容器，DeepSeek 的“N 个网页”可能在主内容外的 footer 里
  const scope = (answer.parentElement
    && answer.parentElement.closest(
      '[class*="message"], [class*="conv"], [class*="dialogue"], [class*="answer"], article'
    )) || answer.closest(
      '[class*="message"], [class*="conv"], [class*="dialogue"], [class*="answer"], article'
    ) || answer.parentElement || answer;
  const re = /(?:\\d+\\s*(?:篇资料|个网页|个来源|条来源|个资料|篇来源)|参考来源|参考资料|查看全部|全部来源|查看来源|view\\s*all\\s*sources?|view\\s*all|sources?)/i;
  const nodes = [...scope.querySelectorAll(
    'button, [role="button"], span, a, div'
  )].filter(el => {
    if (!visible(el)) return false;
    if (el.tagName === 'A' && /^https?:/i.test(el.href || '')) return false;
    const aria = el.getAttribute('aria-label') || '';
    const text = ((el.textContent || '') + ' ' + aria).replace(/\\s+/g, ' ').trim();
    if (!text || text.length > 40 || !re.test(text)) return false;
    return el.children.length === 0 || re.test(aria)
      || el.tagName === 'BUTTON'
      || el.getAttribute('role') === 'button';
  });
  const preferred = nodes.filter(el =>
    el.tagName === 'BUTTON' || el.getAttribute('role') === 'button');
  const el = (preferred.length ? preferred : nodes).pop();
  if (!el) return false;
  el.click();
  return true;
}
"""

SOURCE_PANEL_LINKS_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0
      && cs.display !== 'none' && cs.visibility !== 'hidden'
      && Number(cs.opacity || 1) > 0.1;
  };
  const roots = [...document.querySelectorAll(
    '[role="dialog"], [class*="source-panel"], [class*="source-list"], '
    + '[class*="source-card"], [class*="source-item"], '
    + '[class*="reference"], [class*="cite"], [class*="link-title"]'
  )].filter(visible);
  if (!roots.length) return [];
  const out = [];
  for (const root of roots) {
    for (const el of root.querySelectorAll('a[href], [data-url], [data-href]')) {
      if (el.tagName === 'A' && !visible(el)) continue;
      const url = el.href || el.getAttribute('data-url')
        || el.getAttribute('data-href') || '';
      if (/^https?:\\/\\//i.test(url)) out.push(url);
    }
  }
  return [...new Set(out)];
}
"""

SOURCE_PANEL_SCROLL_JS = """
() => {
  const visible = el => {
    if (!el) return false;
    const r = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    return r.width > 0 && r.height > 0
      && cs.display !== 'none' && cs.visibility !== 'hidden';
  };
  const roots = [...document.querySelectorAll(
    '[role="dialog"], [class*="source-panel"], [class*="source-list"], '
    + '[class*="reference"], [class*="cite"]'
  )].filter(visible);
  for (const root of roots) {
    const scrollables = [root, ...root.querySelectorAll('*')]
      .filter(el => el.scrollHeight > el.clientHeight + 20)
      .slice(0, 8);
    for (const el of scrollables) el.scrollTop = el.scrollHeight;
  }
}
"""

# DeepSeek 新页面会把一条回答拆成多个 .ds-markdown 区块；从当前区块向上
# 找所属 assistant message，合并其中的全部区块，避免只拿到中间片段。
DEEPSEEK_MERGE_BLOCKS_JS = """
el => {
  let root = el.closest('.ds-assistant-message-main-content, [class*="ds-assistant-message"], [class*="assistant-message"]');
  if (!root) root = el.parentElement;
  if (!root) return el.innerText || el.textContent || '';
  const blocks = [...root.querySelectorAll('.ds-markdown')].filter(b => {
    let p = b.parentElement;
    while (p && p !== root) {
      if (p.classList && p.classList.contains('ds-markdown')) return false;
      p = p.parentElement;
    }
    return true;
  });
  if (blocks.length <= 1) return el.innerText || el.textContent || '';
  return blocks.map(b => (b.innerText || b.textContent || '').trim())
    .filter(Boolean).join('\\n');
}
"""
VISIBLE_TEXT_JS = """
(keywords) => {
  const out = [];
  const walker = document.createTreeWalker(document.body, NodeFilter.SHOW_TEXT);
  let node;
  while ((node = walker.nextNode()) && out.length < 6) {
    const text = (node.nodeValue || '').replace(/\\s+/g, ' ').trim();
    if (!text || !keywords.some(k => text.includes(k))) continue;
    const el = node.parentElement;
    if (!el) continue;
    const rect = el.getBoundingClientRect();
    const cs = getComputedStyle(el);
    if (rect.width > 0 && rect.height > 0
        && cs.display !== 'none' && cs.visibility !== 'hidden'
        && Number(cs.opacity || 1) > 0.05) {
      out.push(text.slice(0, 240));
    }
  }
  return out;
}
"""


class CaptchaError(RuntimeError):
    """平台弹出滑块/选图/语义验证。"""


class LoginExpiredError(RuntimeError):
    """页面显示未登录，需要重新登录。"""


class PlatformUnavailableError(RuntimeError):
    """平台页面暂时无法访问（网络 / 代理 / 浏览器启动失败），不是登录态问题。

    不能当成 LoginExpiredError：否则会误删登录标记，并让用户陷入
    「点开始采集 → 提示重新登录 → 再点开始采集」的死循环。
    """


_NETWORK_ERROR_HINTS = (
    "net::err_",
    "err_proxy_connection_failed",
    "err_name_not_resolved",
    "err_internet_disconnected",
    "err_connection_",
    "err_tunnel_connection_failed",
    "err_network_access_denied",
    "err_cert_",
    "navigation timeout",
    "无法启动本机浏览器",
)


def is_platform_unavailable_error(exc: BaseException) -> bool:
    """判断异常是否属于「平台暂时不可达」，而不是登录态失效。"""
    text = str(exc or "").lower()
    if any(hint in text for hint in _NETWORK_ERROR_HINTS):
        return True
    # Playwright 的 page.goto 超时：Timeout 30000ms exceeded
    return "timeout" in text and "exceeded" in text


def _unavailable_reason(exc: BaseException, name: str) -> str:
    """把底层网络错误翻译成用户能看懂、能处理的一句话。"""
    text = str(exc or "")
    upper = text.upper()
    if "ERR_PROXY_CONNECTION_FAILED" in upper:
        return (
            f"{name} 暂时无法访问：浏览器代理连接失败（系统/Chrome 代理指向的地址没有启动）。"
            "请检查代理设置，或把该平台域名加入直连后重试"
        )
    if "ERR_NAME_NOT_RESOLVED" in upper:
        return f"{name} 暂时无法访问：域名解析失败，请检查网络或 DNS 后重试"
    if "ERR_INTERNET_DISCONNECTED" in upper or "ERR_NETWORK_ACCESS_DENIED" in upper:
        return f"{name} 暂时无法访问：本机网络不可用或访问被拦截，请检查网络/代理后重试"
    if "无法启动本机浏览器" in text:
        return f"{name} 暂时无法访问：本机浏览器启动失败，请安装或修复 Chrome/Edge 后重试"
    if "net::err" in text.lower():
        return f"{name} 暂时无法访问：{text.splitlines()[0][:160]}"
    return f"{name} 暂时无法访问：{text.splitlines()[0][:160]}"


class PageReadyTimeout(RuntimeError):
    """页面超时后仍没有出现可交互输入框。"""


class PageInitTimeout(RuntimeError):
    """千问骨架屏刷新一次后仍未就绪。"""


class SendNotDetectedError(RuntimeError):
    """发送后 10–15 秒内没有新消息/新回答：可能没发出去，也可能登录态失效。

    这是页面交互错误，不等同于登录失效。引擎不得因此清除登录标记；只有页面
    真正出现 login_indicator 时才抛 LoginExpiredError。
    """


class QuotaExceededError(RuntimeError):
    """平台账号余额/额度不足，需要充值、换号或改用 API 兜底。"""


class AnswerTimeoutError(RuntimeError):
    """已经看到新回答，但等待超时仍未完成。"""


def chromium_sandbox_enabled() -> bool:
    """Windows 默认开启 Chromium 沙箱；其他平台允许显式开启。"""
    override = os.getenv("BROWSER_CHROMIUM_SANDBOX", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False
    return os.name == "nt"


def start_playwright(prefer_patchright: bool = True):
    """优先 patchright（Playwright 反检测分支），未安装/启动失败退回原版 playwright。

    登录流程请传 prefer_patchright=False：阿里系「获取验证码」会在 CDP/自动化环境下直接禁用。
    """
    if prefer_patchright:
        try:
            from patchright.sync_api import sync_playwright as _patchright

            try:
                return _patchright().start(), "patchright"
            except Exception:  # noqa: BLE001
                pass
        except ImportError:
            pass
    from playwright.sync_api import sync_playwright as _playwright

    return _playwright().start(), "playwright"


def _win_create_no_window() -> int:
    """Windows CREATE_NO_WINDOW：子进程不闪控制台窗口。"""
    return getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0


def _run_powershell_hidden(script: str, *, timeout: int = 15, text: bool = False):
    """静默跑一段 PowerShell（无窗口、无 Profile）。失败抛出原异常。"""
    args = [
        "powershell.exe",
        "-NoProfile",
        "-NonInteractive",
        "-WindowStyle",
        "Hidden",
        "-Command",
        script,
    ]
    kwargs = {
        "args": args,
        "capture_output": True,
        "timeout": timeout,
    }
    if text:
        kwargs["text"] = True
    if os.name == "nt":
        kwargs["creationflags"] = _win_create_no_window()
        # 额外兜底：隐藏窗口
        si = subprocess.STARTUPINFO()
        si.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        si.wShowWindow = 0  # SW_HIDE
        kwargs["startupinfo"] = si
    return subprocess.run(**kwargs)


class LocalCollector:
    def __init__(self, profiles_root: str, log, failures_root: str | None = None):
        self.profiles_root = profiles_root
        self.failures_root = failures_root or os.path.join(
            os.path.dirname(os.path.abspath(profiles_root)), "failures"
        )
        self.log = log
        self.last_diagnostic = ""
        self.last_complete = True          # 本轮回答是否确认生成完成（不是等超时截断）
        self.last_stream_answer = ""       # 网络流解析出的正文（DOM 为空时的兜底）
        self.last_stream_links: list[str] = []  # 网络流解析出的引用（补充 DOM）
        self.last_stream_complete = False  # 网络流解析结果是否确认生成完成
        self.last_stream_ok = False        # 网络流是否解析出可用正文
        self.last_stream_content_filtered = False  # 平台内容过滤/撤回
        self.last_share_url = ""            # 本轮回答的平台分享/会话链接
        self.last_share_capture: dict = {}  # 分享链接抓取元数据（status/source/attempt/errors）
        self.last_completion_source = "dom"  # stream | dom | timeout
        self.last_stream_summary: list[dict] = []
        self._captcha_grace_used = False   # 每条提问只给一次人工过码窗口
        self._verified_logins: set[str] = set()
        # 人工接管：由桌面引擎注入。签名见 _check_captcha 调用处；
        # 返回 verified | paused | timeout，回调期间不得关闭 page/context/browser。
        self.captcha_wait = None
        self.verification_timeout_secs = 300.0
        # 最近一次人工验证耗时：等待回答的总超时需要顺延，避免验证 5 分钟后
        # 把本该完整的回答误判成超时截断。
        self.last_verification_wait_secs = 0.0
        self._current_phase = ""            # before_send | after_send_before_answer | ...
        self._current_prompt_id = ""
        self._current_query = ""

    # ---- 档案与登录态 ----
    def profile_dir(self, platform: str) -> str:
        path = os.path.join(self.profiles_root, re.sub(r"[^A-Za-z0-9_-]", "_", platform or "default"))
        os.makedirs(path, exist_ok=True)
        return path

    def login_flag(self, platform: str) -> str:
        return os.path.join(self.profile_dir(platform), "answerbit_login.flag")

    def is_logged_in(self, platform: str) -> bool:
        return os.path.isfile(self.login_flag(platform))

    def is_login_verified(self, platform: str) -> bool:
        """本次进程内是否已通过真实页面校验；存档标记本身不算已验证。"""
        return platform in self._verified_logins

    def mark_login_verified(self, platform: str) -> None:
        self._verified_logins.add(platform)

    def mark_logged_in(self, platform: str) -> None:
        with open(self.login_flag(platform), "w", encoding="utf-8") as f:
            f.write(time.strftime("%Y-%m-%d %H:%M:%S"))
        self.mark_login_verified(platform)
        self.clear_risk_state(platform)

    def clear_login_flag(self, platform: str) -> None:
        """登录态失效时只摘标记，保留 profile 方便用户重新登录。"""
        self._verified_logins.discard(platform)
        try:
            os.remove(self.login_flag(platform))
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            pass

    def clear_platform(self, platform: str) -> None:
        import shutil

        path = self.profile_dir(platform)
        shutil.rmtree(path, ignore_errors=True)
        self._verified_logins.discard(platform)

    # ---- 风控冷却：只阻止频繁重试，不尝试绕过验证码 ----
    def risk_state_path(self, platform: str) -> str:
        return os.path.join(self.profile_dir(platform), "risk_state.json")

    def _read_risk_state(self, platform: str) -> dict:
        try:
            with open(self.risk_state_path(platform), "r", encoding="utf-8") as f:
                state = json.load(f)
            return state if isinstance(state, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def risk_cooldown_remaining(self, platform: str) -> int:
        state = self._read_risk_state(platform)
        try:
            remaining = int(float(state.get("blocked_until") or 0) - time.time())
        except (TypeError, ValueError):
            return 0
        return max(0, remaining)

    def record_risk_hit(self, platform: str) -> int:
        """记录验证码/风控，返回本次冷却秒数。连续命中逐步延长。"""
        now = time.time()
        state = self._read_risk_state(platform)
        try:
            last_hit = float(state.get("last_hit") or 0)
        except (TypeError, ValueError):
            last_hit = 0
        try:
            strikes = int(state.get("strikes") or 0)
        except (TypeError, ValueError):
            strikes = 0
        if now - last_hit > 24 * 60 * 60:
            strikes = 0
        strikes = min(len(RISK_COOLDOWN_STEPS), max(1, strikes + 1))
        cooldown = RISK_COOLDOWN_STEPS[strikes - 1]
        if cooldown < 0:
            cooldown = _seconds_until_tomorrow(now)
        blocked_until = now + cooldown
        with open(self.risk_state_path(platform), "w", encoding="utf-8") as f:
            json.dump({
                "strikes": strikes,
                "last_hit": now,
                "blocked_until": blocked_until,
                "cooldown_seconds": cooldown,
            }, f, ensure_ascii=False, indent=2)
        return cooldown

    def clear_risk_state(self, platform: str) -> None:
        try:
            os.remove(self.risk_state_path(platform))
        except FileNotFoundError:
            pass
        except Exception:  # noqa: BLE001
            pass

    # ---- 选择器 ----
    @staticmethod
    def selectors_for(cfg: dict) -> dict:
        """平台预设 + 服务端配置。

        旧版服务端只会下发 DEFAULT_SELECTORS（如 answer=main），不能让它覆盖
        桌面端针对元宝等平台的新预设；空值和默认值都视为“未定制”。
        """
        code = (cfg.get("code") or "").strip()
        preset = PLATFORM_SELECTORS.get(code, {})
        merged = {**DEFAULT_SELECTORS, **preset}
        for key, value in (cfg.get("selectors") or {}).items():
            if value is None or value == "" or value == [] or value == {}:
                continue
            if key in preset and value == DEFAULT_SELECTORS.get(key):
                continue
            merged[key] = value
        return merged

    @staticmethod
    def chat_url_for(cfg: dict) -> str:
        """千问/Kimi 统一走最新入口，兼容旧服务端下发的重定向地址。"""
        code = (cfg.get("code") or "").strip()
        url = (cfg.get("chat_url") or "").strip()
        low = url.lower()
        if (code == "qwen" or "qianwen.com" in low
                or "tongyi.com/qianwen" in low or "chat.qwen.ai" in low):
            return QWEN_CHAT_URL
        if code == "kimi" or "kimi.moonshot.cn" in low:
            return KIMI_CHAT_URL
        return url

    @staticmethod
    def _search_mode(sel: dict) -> bool:
        """搜索引擎结果页模式（百度AI+）：不需要聊天输入框/发送流程。"""
        return bool((sel or {}).get("search_mode"))

    @staticmethod
    def _baidu_ai():
        try:
            from . import baidu_ai  # noqa: PLC0415
        except ImportError:
            import baidu_ai  # noqa: PLC0415
        return baidu_ai

    @staticmethod
    def answer_selectors(sel: dict) -> list[str]:
        configured = (sel.get("answer") or "").strip()
        candidates = sel.get("answer_candidates") or []
        if isinstance(candidates, str):
            candidates = [candidates]
        merged = [configured, *candidates, *ANSWER_FALLBACKS]
        return [s for s in dict.fromkeys(merged) if s and s.strip()]

    @classmethod
    def specific_answer_selectors(cls, sel: dict) -> list[str]:
        """明确回答区选择器；main/body 等泛容器不参与新回答判定。"""
        return [s for s in cls.answer_selectors(sel) if s not in GENERIC_CONTAINERS]

    # ---- 浏览器启动 ----
    @staticmethod
    def _transient_launch_error(exc: Exception) -> bool:
        """浏览器秒退/被顶掉类瞬时错误，清理残留后重试有意义。

        「Executable doesn't exist」（驱动缺浏览器下载）等确定性错误不在此列。
        """
        text = str(exc).lower()
        return (
            "has been closed" in text
            or "target closed" in text
            or "browser closed" in text
            or "crashed" in text
        )

    def _recover_profile(self, profile: str) -> None:
        """启动失败后的自愈：杀掉占用采集 profile 的残留浏览器并清掉陈旧锁文件。"""
        self.kill_profile_browsers()
        time.sleep(1.0)
        for name in ("lockfile", "SingletonLock", "SingletonCookie", "SingletonSocket"):
            path = os.path.join(profile, name)
            try:
                if os.path.isfile(path) or os.path.islink(path):
                    os.remove(path)
            except OSError:  # noqa: PERF203
                pass

    def _launch_channel(self, pw, channel: str | None, common: dict, for_login: bool):
        kwargs = dict(common)
        if channel:
            kwargs["channel"] = channel
        ctx = pw.chromium.launch_persistent_context(**kwargs)
        if not for_login:
            self._stealth(ctx)
        return ctx

    def launch_context(self, pw, platform: str, headless: bool = False,
                       *, for_login: bool = False, prefer_bundled: bool = False):
        """真实 Chrome / Edge 优先；都没有才退回内置 Chromium。

        for_login=True：不加 stealth 脚本，并阻止 AutomationControlled 黄条（仅作 CDP 回退路径）。
        采集流程仍走默认反检测注入。

        prefer_bundled=True：优先用组件内置 Chromium（成功后不再尝试系统 Chrome）。
        搜索结果页平台（百度AI+）不需要登录，但系统 Chrome 可能被企业代理策略
        强制走一个未启动的代理（net::ERR_PROXY_CONNECTION_FAILED）；内置 Chromium
        不读取 Google Chrome 策略，可直连。内置浏览器缺失时仍回退系统 Chrome/Edge。

        任一渠道报「浏览器秒退/已关闭」类瞬时错误（多为残留进程占着采集 profile、
        Edge 启动增强后台驻留、浏览器自动更新瞬间），自动清理残留进程与锁文件后
        重试一次——不要求业务手动杀进程或关设置。
        """
        profile = self.profile_dir(platform)
        args = ["--lang=zh-CN", f"--proxy-bypass-list={DOMESTIC_DIRECT_BYPASS}"]
        if for_login:
            args.append("--disable-blink-features=IdleDetection")
        common = dict(
            user_data_dir=profile,
            headless=headless,
            no_viewport=True,
            locale="zh-CN",
            args=args,
            ignore_default_args=["--enable-automation"],
            chromium_sandbox=chromium_sandbox_enabled(),
        )
        last: Exception | None = None
        channels = ("chrome", "msedge", None)
        if prefer_bundled:
            channels = (None, "chrome", "msedge")
        for channel in channels:
            label = channel or "chromium"
            for attempt in (1, 2):
                try:
                    return self._launch_channel(pw, channel, common, for_login)
                except Exception as exc:  # noqa: BLE001
                    last = exc
                    self.log(f"启动 {label}（第 {attempt} 次）失败：{str(exc)[:160]}")
                    if attempt == 1 and self._transient_launch_error(exc):
                        self._recover_profile(profile)
                        time.sleep(1.5)
                        continue
                    break
        raise RuntimeError(
            f"无法启动本机浏览器（请先安装 Chrome 或 Edge）：{str(last or '')[:200]}"
        ) from last

    @staticmethod
    def _stealth(ctx) -> None:
        """基础自动化标记清理；patchright 级别的补丁后续可替换进来。"""
        try:
            ctx.add_init_script(
                """
                try {
                  Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
                } catch (e) {}
                """
            )
        except Exception:  # noqa: BLE001
            pass

    # ---- 系统浏览器（登录用，不走 CDP） ----
    @staticmethod
    def _discovered_browser_exes() -> list[str]:
        """尽力枚举本机 Chrome/Edge 安装路径：标准目录 + 常见盘符 + 注册表 App Paths。

        覆盖绿色版/装到 D 盘等非标准安装位置，避免「明明装了 Chrome 却找不到」。
        顺序保证 Chrome 优先于 Edge。
        """
        local = os.environ.get("LOCALAPPDATA", "")
        pf = os.environ.get("ProgramFiles", r"C:\Program Files")
        pf86 = os.environ.get("ProgramFiles(x86)", r"C:\Program Files (x86)")
        bases = [pf, pf86, local]
        for letter in "DEFGHIJKLMNOPQRSTUVWXYZ":
            drive = f"{letter}:\\"
            if os.path.isdir(drive):
                bases.extend((
                    os.path.join(drive, "Program Files"),
                    os.path.join(drive, "Program Files (x86)"),
                    drive,
                ))
        chrome: list[str] = []
        edge: list[str] = []
        for base in bases:
            chrome.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
            edge.append(os.path.join(base, "Microsoft", "Edge", "Application", "msedge.exe"))
        # 注册表 App Paths：覆盖任意自定义安装位置
        try:
            import winreg

            for hive in (winreg.HKEY_LOCAL_MACHINE, winreg.HKEY_CURRENT_USER):
                for root in (
                    "SOFTWARE\\Microsoft\\Windows\\CurrentVersion\\App Paths",
                    "SOFTWARE\\WOW6432Node\\Microsoft\\Windows\\CurrentVersion\\App Paths",
                ):
                    for exe in ("chrome.exe", "msedge.exe"):
                        try:
                            with winreg.OpenKey(hive, "\\".join((root, exe))) as key:
                                val = (winreg.QueryValueEx(key, "")[0] or "").strip().strip('"')
                        except OSError:
                            continue
                        if val.lower().endswith(".exe") and os.path.isfile(val):
                            (chrome if exe == "chrome.exe" else edge).append(
                                os.path.normpath(val)
                            )
        except Exception:  # noqa: BLE001  非 Windows / 注册表不可读
            pass
        return [*chrome, *edge]

    @staticmethod
    def _system_browser_candidates() -> list[tuple[str, str]]:
        """返回 (可执行文件, 名称) 列表，Chrome 优先。"""
        out: list[tuple[str, str]] = []
        seen: set[str] = set()
        for exe in LocalCollector._discovered_browser_exes():
            key = os.path.normcase(os.path.abspath(exe)) if exe else ""
            if exe and key not in seen and os.path.isfile(exe):
                seen.add(key)
                label = "Edge" if os.path.normcase(exe).endswith("msedge.exe") else "Chrome"
                out.append((exe, label))
        return out

    def spawn_system_browser(self, platform: str, url: str):
        """无 CDP 拉起系统 Chrome/Edge，写入同一 user-data-dir，供真人点「获取验证码」。"""
        candidates = self._system_browser_candidates()
        if not candidates:
            self.log(
                "未在本机找到 Chrome/Edge（已检查标准目录、常见盘符与注册表），"
                "将回退为组件内浏览器"
            )
            return None, ""
        profile = self.profile_dir(platform)
        self.kill_profile_browsers()
        time.sleep(0.8)
        last_err = None
        for exe, label in candidates:
            args = [
                exe,
                f"--user-data-dir={profile}",
                "--no-first-run",
                "--no-default-browser-check",
                "--disable-features=TranslateUI",
                f"--proxy-bypass-list={DOMESTIC_DIRECT_BYPASS}",
                "--new-window",
                url,
            ]
            try:
                creationflags = (
                    getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
                    if os.name == "nt" else 0
                )
                proc = subprocess.Popen(
                    args,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=creationflags,
                )
                return proc, label
            except Exception as exc:  # noqa: BLE001
                last_err = exc
                self.log(f"启动系统 {label} 失败：{str(exc)[:120]}")
        if last_err:
            self.log(f"系统浏览器均启动失败：{str(last_err)[:160]}")
        return None, ""

    def kill_profile_browsers(self) -> None:
        """关掉命令行里带本组件 profiles 目录的 Chrome/Edge（含无 CDP 登录窗）。"""
        if os.name != "nt":
            return
        marker = os.path.abspath(self.profiles_root).replace("'", "''")
        script = (
            "Get-CimInstance Win32_Process | "
            "Where-Object { ($_.Name -eq 'chrome.exe' -or $_.Name -eq 'msedge.exe') "
            f"-and $_.CommandLine -like '*{marker}*' }} | "
            "ForEach-Object { Stop-Process -Id $_.ProcessId -Force -ErrorAction SilentlyContinue }"
        )
        try:
            _run_powershell_hidden(script, timeout=15)
        except Exception:  # noqa: BLE001
            pass

    def profile_browser_running(self) -> bool:
        """是否还有占用本组件 profiles 目录的 Chrome/Edge。"""
        if os.name != "nt":
            return False
        marker = os.path.abspath(self.profiles_root).replace("'", "''")
        script = (
            "$p = Get-CimInstance Win32_Process | "
            "Where-Object { ($_.Name -eq 'chrome.exe' -or $_.Name -eq 'msedge.exe') "
            f"-and $_.CommandLine -like '*{marker}*' }}; "
            "if ($p) { '1' } else { '0' }"
        )
        try:
            proc = _run_powershell_hidden(script, timeout=15, text=True)
            return "1" in (proc.stdout or "")
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _visible_input_locator(scope, target: str, wait_ms: int = 1000):
        """返回第一个可见且可用的匹配节点；避免 skeleton/隐藏模板占用 .first。"""
        deadline = time.time() + max(0, wait_ms) / 1000
        while True:
            try:
                loc = scope.locator(target)
                for idx in range(min(loc.count(), 8)):
                    node = loc.nth(idx)
                    if node.is_visible() and node.is_enabled():
                        return node
            except Exception:  # noqa: BLE001
                pass
            if time.time() >= deadline:
                return None
            time.sleep(0.1)

    def _open_login_ui(self, page, cfg: dict) -> bool:
        """尽力点开登录入口（右上角「登录」/平台 login_indicator），方便用户继续扫码或输账号。"""
        sel = self.selectors_for(cfg)
        candidates = []
        trigger = (sel.get("login_trigger") or "").strip()
        if trigger:
            candidates.extend([part.strip() for part in trigger.split(",") if part.strip()])
        indicator = (sel.get("login_indicator") or "").strip()
        if indicator:
            candidates.extend([part.strip() for part in indicator.split(",") if part.strip()])
        candidates.extend([
            'header button:has-text("登录")',
            'button:has-text("登录")',
            'a:has-text("登录")',
            '[class*="login"] >> text=/^登录$/',
            'text=/^登录$/',
        ])
        seen = set()
        for target in candidates:
            if not target or target in seen:
                continue
            seen.add(target)
            try:
                loc = page.locator(target)
                total = loc.count()
            except Exception:  # noqa: BLE001
                continue
            for idx in range(min(total, 6)):
                try:
                    node = loc.nth(idx)
                    if not node.is_visible():
                        continue
                    box = node.bounding_box()
                    if (not box or box.get("width", 0) < 8
                            or box.get("height", 0) < 8):
                        continue
                    node.click(timeout=4000)
                    time.sleep(0.6)
                    return True
                except Exception:  # noqa: BLE001
                    continue
        return False

    def _verify_saved_login(self, cfg: dict, where: str = "保存登录时") -> None:
        """系统浏览器登录后，用短生命周期 CDP 会话校验档案是否已登录。"""
        pw, flavor = start_playwright(prefer_patchright=False)
        self.log(f"校验登录态驱动：{flavor}")
        ctx = None
        try:
            code = cfg["code"]
            target_url = self.chat_url_for(cfg)
            ctx = self.launch_context(pw, code, headless=False, for_login=True)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            sel = self.selectors_for(cfg)
            self.ensure_page_ready(
                page, cfg,
                timeout=int(cfg.get("ready_timeout_cold")
                            or sel.get("ready_timeout_cold")
                            or cfg.get("ready_timeout")
                            or sel.get("ready_timeout") or 20),
                initial_url=target_url,
            )
            self.verify_login(page, cfg, where)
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

    # ---- 登录 ----
    def login(self, cfg: dict, save_event, stop_event, timeout: int = 600) -> None:
        """打开本机浏览器供用户登录。

        优先：无 CDP 的系统 Chrome/Edge（同一 user-data-dir）。阿里系在自动化/CDP
        窗口里常禁用「获取验证码」，真人系统浏览器不受影响。
        回退：stock Playwright（不用 patchright）+ for_login 启动参数。
        """
        cfg = {**cfg, "chat_url": self.chat_url_for(cfg)}
        code = cfg["code"]
        name = cfg.get("name") or code
        self._current_platform = code
        self._current_phase = "before_send"
        self._current_prompt_id = ""
        self._current_query = ""
        target_url = cfg.get("chat_url") or ""
        self.profile_dir(code)
        deadline = time.time() + timeout

        proc, browser_label = self.spawn_system_browser(code, target_url)
        if proc is not None:
            self.log(
                f"已用系统 {browser_label} 打开 {name}（非自动化控制）：请点击「登录」后"
                "正常获取验证码/扫码；完成后回小组件点「我已登录，保存」"
            )
            try:
                next_alive_check = 0.0
                while time.time() < deadline:
                    if stop_event.is_set():
                        raise RuntimeError("已取消登录")
                    if save_event.wait(1.0):
                        break
                    now = time.time()
                    if now < next_alive_check:
                        continue
                    next_alive_check = now + 5.0
                    launcher_dead = proc.poll() is not None
                    alive = self.profile_browser_running()
                    if launcher_dead and not alive:
                        raise RuntimeError("浏览器窗口被关闭，登录未保存，请重新登录")
                else:
                    raise RuntimeError("等待登录超时（10 分钟）：请重新点「去登录」")
                self.log("正在保存登录态…")
                self.kill_profile_browsers()
                time.sleep(1.2)
                self._verify_saved_login(cfg, where="保存登录时")
                self.mark_logged_in(code)
                self.log(f"{name} 登录态已验证并保存到本机（不会上传服务器）")
            except LoginExpiredError:
                self.clear_login_flag(code)
                raise
            finally:
                try:
                    if proc.poll() is None:
                        proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            self.kill_profile_browsers()
            return

        self.log("未找到系统 Chrome/Edge，回退为组件内浏览器（验证码可能仍不可点）")
        pw, flavor = start_playwright(prefer_patchright=False)
        self.log(f"浏览器驱动：{flavor}（登录模式）")
        ctx = None
        try:
            ctx = self.launch_context(pw, code, headless=False, for_login=True)
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            nav_started = time.time()
            page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
            dom_ms = int((time.time() - nav_started) * 1000)
            # 登录窗口不能只看到 HTML 骨架就提示“已打开”：必须等输入框可交互
            sel = self.selectors_for(cfg)
            self.ensure_page_ready(
                page, cfg,
                timeout=int(cfg.get("ready_timeout_cold")
                            or sel.get("ready_timeout_cold")
                            or cfg.get("ready_timeout")
                            or sel.get("ready_timeout") or 20),
                initial_url=target_url, dom_ms=dom_ms,
            )
            try:
                page.bring_to_front()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(0.8)
            opened = False
            try:
                opened = self._open_login_ui(page, cfg)
            except Exception as exc:  # noqa: BLE001
                self.log(f"{name} 自动打开登录入口失败：{str(exc)[:120]}")
            if opened:
                self.log(
                    f"已打开 {name} 登录入口：若「获取验证码」点不了，请安装 Chrome 后重试；"
                    "也可改用右侧扫码。完成后回小组件点「我已登录，保存」"
                )
            else:
                self.log(
                    f"已打开 {name}：请点击「登录」。若验证码按钮无效请改用扫码或安装 Chrome。"
                )
            while time.time() < deadline:
                if stop_event.is_set():
                    raise RuntimeError("已取消登录")
                if save_event.wait(1.0):
                    break
                try:
                    if page.is_closed():
                        raise RuntimeError("浏览器窗口被关闭，登录未保存，请重新登录")
                    pages = list(ctx.pages)
                except RuntimeError:
                    raise
                except Exception as exc:  # noqa: BLE001
                    raise RuntimeError(
                        "浏览器窗口被关闭，登录未保存，请重新登录"
                    ) from exc
                if not pages:
                    raise RuntimeError("浏览器窗口被关闭，登录未保存，请重新登录")
            else:
                raise RuntimeError("等待登录超时（10 分钟）：请重新点「去登录」")
            self.log("正在保存登录态…")
            # 标记文件不能当作登录成功的证明：保存前必须在当前页面验证一次
            self.verify_login(page, cfg, "保存登录时")
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
            ctx = None
            self.mark_logged_in(code)
            self.log(f"{name} 登录态已验证并保存到本机（不会上传服务器）")
        except LoginExpiredError:
            self.clear_login_flag(code)
            raise
        except Exception:
            # 页面初始化/网络/浏览器启动失败不清登录标记，避免误删有效档案
            raise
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

    def preflight_login(self, cfg: dict, *, ready_timeout: int = 12) -> None:
        """开跑前轻量校验：短超时打开对话页并 verify_login。

        只证明当前档案还能进对话页；登录态问题抛 LoginExpiredError（调用方清标记），
        网络/代理/浏览器启动失败抛 PlatformUnavailableError（调用方只跳过本批，
        不能摘登录标记，更不能让用户误以为需要重新登录）。
        """
        code = (cfg.get("code") or "").strip()
        name = cfg.get("name") or code or "平台"
        self._current_platform = code
        self._current_phase = "before_send"
        self._current_prompt_id = ""
        self._current_query = ""
        target_url = self.chat_url_for(cfg)
        if not target_url:
            raise LoginExpiredError(f"开跑前校验失败：{name} 未配置对话页地址")
        pw, flavor = start_playwright(prefer_patchright=True)
        ctx = None
        try:
            self.log(f"开跑前校验 {name}（{flavor}，超时 {ready_timeout}s）…")
            ctx = self.launch_context(
                pw, code, headless=False,
                prefer_bundled=self._search_mode(self.selectors_for(cfg)),
            )
            page = ctx.pages[0] if ctx.pages else ctx.new_page()
            page.goto(target_url, wait_until="domcontentloaded", timeout=30000)
            try:
                self.ensure_page_ready(
                    page, cfg, timeout=ready_timeout, initial_url=target_url,
                )
            except (PageReadyTimeout, PageInitTimeout) as exc:
                raise LoginExpiredError(
                    f"开跑前校验失败：{name} 页面未就绪，请重新登录该平台"
                ) from exc
            self.verify_login(page, cfg, "开跑前校验")
            self.log(f"  ✓ {name} 登录态有效")
        except (CaptchaError, LoginExpiredError, PlatformUnavailableError):
            raise
        except Exception as exc:  # noqa: BLE001
            if is_platform_unavailable_error(exc):
                raise PlatformUnavailableError(_unavailable_reason(exc, name)) from exc
            raise LoginExpiredError(
                f"开跑前校验失败：{name}（{type(exc).__name__}: {exc}）"
            ) from exc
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

    def _ask_search(self, page, cfg: dict, query: str, set_phase) -> tuple[str, list[str]]:
        """百度AI+：每条 query 直接打开搜索结果页并提取 AI 总结。"""
        code = (cfg.get("code") or "").strip()
        sel = self.selectors_for(cfg)
        module = self._baidu_ai()
        url = module.search_url(query, sel.get("search_url") or "")
        self.last_share_url = url
        self.last_completion_source = "dom"
        self.last_complete = False
        self.log(f"[{code}] 打开百度搜索页：{query[:30]}…")
        set_phase("waiting_answer")
        try:
            page.goto(url, wait_until="domcontentloaded", timeout=45000)
        except Exception as exc:  # noqa: BLE001
            raise PageReadyTimeout(
                f"[{code}] 打开百度搜索页失败：{type(exc).__name__}: {exc}"
            ) from exc
        result = module.extract(
            page, query,
            timeout=int(sel.get("answer_start_timeout") or 30),
        )
        if result.get("verification"):
            raise CaptchaError(
                f"[{code}] 百度安全验证：请在打开的浏览器完成验证后重试"
            )
        if not result.get("ok"):
            raise PageReadyTimeout(
                f"[{code}] 未取得百度AI+总结（{result.get('reason') or '无 AI 总结'}）；"
                "该 query 可能没有 AI+ 卡片或页面未加载"
            )
        text = str(result.get("text") or "")
        links = [x for x in (result.get("links") or []) if isinstance(x, str)]
        self.last_complete = True
        self.last_completion_source = "dom"
        self.log(f"[{code}] AI+ 总结 {len(text)} 字 · 来源 {len(links)} 条")
        return text, links

    # ---- 单条提问 ----
    def ask(self, page, cfg: dict, text: str, first: bool = False, phase_cb=None,
            prompt_id: str = "") -> tuple[str, list[str]]:
        cfg = {**cfg, "chat_url": self.chat_url_for(cfg)}
        sel = self.selectors_for(cfg)
        self.last_complete = True
        self.last_stream_answer = ""
        self.last_stream_links = []
        self.last_stream_complete = False
        self.last_stream_ok = False
        self.last_stream_content_filtered = False
        self.last_share_url = ""
        self.last_share_capture = {}
        self.last_completion_source = "dom"
        self.last_stream_summary = []
        self._current_platform = (cfg.get("code") or "").strip()
        self._current_query = text
        self._current_prompt_id = prompt_id or ""
        self._current_phase = "before_send"
        self._stream_diag_saved = False
        self._captcha_grace_used = False
        self.last_verification_wait_secs = 0.0
        target_url = cfg.get("chat_url") or ""
        # 冷启动预算只用于本平台第一次导航；后续新建会话用常规预算。
        # 服务端会下发 top-level ready_timeout；离线/旧服务端从 selectors 预设兜底。
        if first:
            ready_timeout = int(
                cfg.get("ready_timeout_cold")
                or sel.get("ready_timeout_cold")
                or cfg.get("ready_timeout")
                or sel.get("ready_timeout") or 20
            )
        else:
            ready_timeout = int(
                cfg.get("ready_timeout") or sel.get("ready_timeout") or 20
            )
        started = time.time()
        phase = "typing"

        def set_phase(name: str) -> None:
            nonlocal phase
            phase = name
            self._current_phase = {
                "typing": "before_send",
                "waiting_answer": "waiting_answer",
                "reporting": "before_share",
                "gap": "before_send",
            }.get(name, name)
            if phase_cb:
                try:
                    phase_cb(name)
                except Exception:  # noqa: BLE001
                    pass

        if self._search_mode(sel):
            return self._ask_search(page, cfg, text, set_phase)

        capture = None
        try:
            if first:
                nav_started = time.time()
                page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                dom_ms = int((time.time() - nav_started) * 1000)
                self.ensure_page_ready(
                    page, cfg, timeout=ready_timeout,
                    initial_url=target_url, dom_ms=dom_ms,
                )
            else:
                if not self._new_chat(page, sel):
                    nav_started = time.time()
                    page.goto(target_url, wait_until="domcontentloaded", timeout=60000)
                    dom_ms = int((time.time() - nav_started) * 1000)
                    # 新建会话失败后重新导航属于冷启动，用冷启动预算。
                    retry_timeout = int(
                        cfg.get("ready_timeout_cold")
                        or sel.get("ready_timeout_cold") or ready_timeout)
                    self.ensure_page_ready(
                        page, cfg, timeout=retry_timeout,
                        initial_url=target_url, dom_ms=dom_ms,
                    )
                else:
                    # 新建会话不重新导航，但仍要等输入框真正可交互
                    self.ensure_page_ready(
                        page, cfg, timeout=ready_timeout,
                        initial_url=page.url, dom_ms=None,
                    )

            self.verify_login(page, cfg, "采集前")
            self._check_quota(page, "采集前")
            self._human_settle(page, (cfg.get("code") or "").strip(), first)

            # 发送前记录“旧回答”快照：后面只认新增节点/文本变化，
            # 避免把上一轮回答当成这一轮的结果。
            set_phase("typing")
            snap = self._snapshot(page, sel)
            # 网络层捕获必须在发送前挂上，否则会漏掉第一帧
            capture = self._start_stream_capture(page, sel)

            self._dismiss_transient_overlays(page, sel)
            input_ctx = self._fill_input(page, sel, text)
            time.sleep(random.uniform(0.8, 2.4))
            # 发送前最后一检：验证码可能出现在填写之后。验证通过后按“发送前”
            # 规则重新确认输入内容，再发送一次（不重复发送）。
            self._check_captcha(page, "发送提问前", sel, phase="before_send")
            try:
                pending_text = self._read_input(
                    input_ctx["locator"], input_ctx["editable"]).strip()
            except Exception:  # noqa: BLE001
                pending_text = ""
            if pending_text != (text or "").strip():
                input_ctx = self._fill_input(page, sel, text)
            self._send(page, sel, input_ctx=input_ctx,
                       code=(cfg.get("code") or "").strip())
            set_phase("waiting_answer")
            self._current_phase = "after_send_before_answer"
            self._check_quota(page, "发送后")
            self._wait_answer(page, sel, int(cfg.get("timeout") or 120), snap, text,
                              capture=capture)
            self._current_phase = "before_share"
            self._check_captcha(page, "抓取回答时", sel, phase="before_share")

            answer = self._extract_answer(
                page, sel, text, snap, capture=capture,
                platform_code=(cfg.get("code") or ""),
            )
            if not answer:
                raise RuntimeError(
                    "未抓到本轮新回答正文（页面改版或选择器失效）；"
                    "已保留当前页面快照，不会回退读取上一轮回答"
                )
            links = self._harvest_links(page, sel)
            # 网络流信源与 DOM 信源按完整 URL 合并，不能二选一：
            # 分享页 DOM 常只渲染 3 张引用卡片，网络流里却可能有几十条。
            if self.last_stream_links:
                merged = merge_citation_links(links, self.last_stream_links)
                if len(merged) > len(links):
                    self.log(f"合并网络流引用 {len(merged) - len(links)} 条")
                links = merged
            self.last_share_url = self._extract_share_url(page, sel, target_url, (cfg.get("code") or ""))
            return answer, links
        except Exception as exc:
            if capture is not None:
                try:
                    self.last_stream_summary = capture.summaries()
                except Exception:  # noqa: BLE001
                    pass
            existing = (getattr(exc, "diagnostic_dir", "") or "").strip()
            if existing:
                raise
            diag = self._save_failure_bundle(page, cfg, sel, text, exc, started, phase)
            if diag:
                try:
                    exc.diagnostic_dir = diag  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
                self.log(f"失败诊断包已保存：{diag}")
            raise
        finally:
            if capture is not None:
                try:
                    self.last_stream_summary = capture.summaries()
                except Exception:  # noqa: BLE001
                    pass
                capture.stop()

    # ---- 网络层完成判定 ----
    def _start_stream_capture(self, page, sel: dict):
        patterns = sel.get("stream_urls") or []
        if isinstance(patterns, str):
            patterns = [patterns]
        if not patterns:
            return None
        try:
            capture = StreamCapture(page, patterns)
            capture.start()
            self.log(
                "网络层完成判定已启用："
                + ", ".join(str(x) for x in patterns[:3])
            )
            return capture
        except Exception as exc:  # noqa: BLE001
            self.log(f"网络层捕获启动失败（继续用 DOM 判稳）：{exc}")
            return None

    def _consume_stream(self, capture, sel: dict) -> bool:
        """读取已完成流的正文并解析；有可用正文时返回 True。"""
        if capture is None:
            return False
        try:
            capture.read_bodies()
            body, summary = capture.latest_body()
            self.last_stream_summary = capture.summaries()
            if not body:
                return False
            parsed = parse_stream(
                sel.get("stream_parser") or "",
                body,
                (summary or {}).get("content_type") or "",
            )
            if parsed.errors:
                detail = ""
                if self.last_stream_summary:
                    last = self.last_stream_summary[-1] or {}
                    detail = (
                        f"（{last.get('url') or '?'} · "
                        f"{last.get('body_bytes') or 0}B · "
                        f"payloads={parsed.meta.get('payloads', '?')}）"
                    )
                self.log(f"网络流解析告警{detail}：{'；'.join(parsed.errors[:2])}")
            # 正文解析失败时也要保留已解析出的信源：DeepSeek 的答案 fragment
            # 可能解析不出来，但 search_results 里的引用是完整的。
            if parsed.citations:
                self.last_stream_links = list(dict.fromkeys(
                    url for url in parsed.citations
                    if isinstance(url, str) and url.startswith("http")
                ))
            self.last_stream_ok = bool(parsed.ok)
            self.last_stream_complete = bool(parsed.complete)
            self.last_stream_content_filtered = bool(parsed.meta.get("content_filtered"))
            if not parsed.ok:
                self._save_stream_diagnostic(body, summary, parsed)
                return False
            self.last_stream_answer = parsed.text
            self.log(
                f"网络流解析成功：正文 {len(parsed.text)} 字 · 思考 "
                f"{len(parsed.thinking)} 字 · 引用 {len(parsed.citations)} 条"
                + (" · 平台内容过滤，已保留过滤前正文"
                   if self.last_stream_content_filtered else "")
            )
            return True
        except Exception as exc:  # noqa: BLE001
            self.log(f"网络流解析失败（回退 DOM）：{str(exc)[:160]}")
            return False

    def _save_stream_diagnostic(self, body, summary, parsed) -> None:
        """解析失败时保存原始 SSE，便于后续核对协议。

        不保存请求头/Cookie；URL query 里的 token/key/auth/session 做脱敏；
        单文件最多 2MB，避免诊断包过大。
        """
        try:
            if getattr(self, "_stream_diag_saved", False):
                return
            raw = body.decode("utf-8", "replace") if isinstance(body, bytes) else str(body or "")
            if not raw.strip():
                return
            raw = raw[:2_000_000]
            raw = re.sub(
                r"(?i)([?&](?:token|access_token|api_key|key|auth|session|sign)=)[^&\"'\s]+",
                r"\1***",
                raw,
            )
            stamp = time.strftime("%Y%m%d-%H%M%S")
            platform = re.sub(
                r"[^a-zA-Z0-9_-]+", "",
                getattr(self, "_current_platform", "") or "unknown",
            ) or "unknown"
            folder = os.path.join(
                self.failures_root, f"{stamp}-{platform}-stream")
            os.makedirs(folder, exist_ok=True)
            with open(os.path.join(folder, "stream.txt"), "w",
                      encoding="utf-8") as f:
                f.write(raw)
            meta = {
                "time": stamp,
                "platform": platform,
                "query": (getattr(self, "_current_query", "") or "")[:500],
                "url": (summary or {}).get("url") or "",
                "content_type": (summary or {}).get("content_type") or "",
                "bytes": len(body) if isinstance(body, bytes) else len(raw),
                "errors": parsed.errors[:10],
                "payloads": parsed.meta.get("payloads"),
                "content_filtered": bool(parsed.meta.get("content_filtered")),
            }
            with open(os.path.join(folder, "meta.json"), "w",
                      encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)
            self._stream_diag_saved = True
            self.log(f"网络流原始数据已保存：{folder}")
        except Exception as exc:  # noqa: BLE001
            self.log(f"保存网络流原始数据失败：{str(exc)[:120]}")

    # ---- 页面交互 ----
    def _new_chat(self, page, sel: dict) -> bool:
        target = (sel.get("new_chat") or "").strip()
        if not target:
            return False
        try:
            loc = page.locator(target).first
            loc.wait_for(state="visible", timeout=6000)
            self._human_click(page, loc)
            time.sleep(random.uniform(0.6, 1.8))
            return True
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _human_click(page, loc) -> None:
        try:
            box = loc.bounding_box()
        except Exception:  # noqa: BLE001
            box = None
        if box and box.get("width") and box.get("height"):
            x = box["x"] + box["width"] * random.uniform(0.3, 0.7)
            y = box["y"] + box["height"] * random.uniform(0.3, 0.7)
            page.mouse.move(x, y, steps=random.randint(6, 16))
            time.sleep(random.uniform(0.08, 0.35))
            page.mouse.click(x, y)
        else:
            loc.click()

    def _human_settle(self, page, code: str, first: bool) -> None:
        """输入前短暂停留并移动鼠标，避免页面刚渲染完就立即操作。"""
        risky = code in {"doubao", "kimi", "qwen"}
        time.sleep(random.uniform(1.2, 2.8) if risky or first else random.uniform(0.6, 1.4))
        try:
            size = page.evaluate(
                "() => ({w: Math.max(800, window.innerWidth), "
                "h: Math.max(600, window.innerHeight)})"
            ) or {}
            width = int(size.get("w") or 1200)
            height = int(size.get("h") or 800)
            page.mouse.move(
                random.uniform(width * 0.25, width * 0.75),
                random.uniform(height * 0.25, height * 0.72),
                steps=random.randint(8, 20),
            )
        except Exception:  # noqa: BLE001
            pass

    def _fill_input(self, page, sel: dict, text: str) -> dict:
        # 弹窗可能在就绪检查之后才渲染出来（如豆包首页桌面版引导），
        # 每次写入前都先尝试关闭，失败重写时也能兜住。
        self._dismiss_transient_overlays(page, sel)
        tried = []
        last_write_error = ""
        for target in dict.fromkeys([sel.get("input") or "", "textarea", '[contenteditable="true"]']):
            if not target:
                continue
            tried.append(target)
            editable = "contenteditable" in target
            try:
                loc = self._visible_input_locator(page, target, wait_ms=2000)
                if loc is None:
                    continue
                try:
                    editable = bool(loc.evaluate(
                        "el => !!el.isContentEditable || "
                        "el.getAttribute('contenteditable') === 'true'"
                    ))
                except Exception:  # noqa: BLE001
                    pass
                self._human_click(page, loc)
                time.sleep(random.uniform(0.2, 0.6))
                if editable:
                    page.keyboard.press("Control+A")
                    page.keyboard.press("Backspace")
                    self._type_chunks(page, text)
                else:
                    loc.fill("")
                    self._type_chunks(page, text, locator=loc)
                # 少数富文本编辑器不吃合成键盘事件：输入为空/明显缺失时退回整段插入
                current = self._read_input(loc, editable)
                if len((current or "").strip()) < max(1, len((text or "").strip()) // 2):
                    if editable:
                        page.keyboard.press("Control+A")
                        page.keyboard.press("Backspace")
                        page.keyboard.insert_text(text)
                    else:
                        loc.fill(text)
                    self.log("逐字输入未完全生效，已改用整段输入")
                    current = self._read_input(loc, editable)
                    if len((current or "").strip()) < max(1, len((text or "").strip()) // 2):
                        last_write_error = (
                            "输入框仍未写入问题内容，可能被页面引导弹窗遮挡，请重试"
                        )
                        continue
                return {"locator": loc, "editable": editable}
            except Exception:  # noqa: BLE001
                continue
        if last_write_error:
            raise SendNotDetectedError(last_write_error)
        raise RuntimeError(
            f"未找到输入框（试过 {', '.join(tried)}），请在平台配置的 selectors.input 里补齐"
        )

    @staticmethod
    def _read_input(loc, editable: bool) -> str:
        try:
            return loc.inner_text(timeout=2000) if editable else loc.input_value(timeout=2000)
        except Exception:  # noqa: BLE001
            return ""

    def _type_chunks(self, page, text: str, locator=None) -> None:
        """逐字输入 + 分段停顿，比 insert_text 的瞬时粘贴更像真人。"""
        text = text or ""
        chunks = [text]
        if len(text) > 60:
            parts = [p for p in re.split(r"(?<=[，。！？；,.!?;])", text) if p]
            chunks, buf = [], ""
            for part in parts:
                buf += part
                if len(buf) >= max(18, len(text) // 3):
                    chunks.append(buf)
                    buf = ""
            if buf:
                chunks.append(buf)
            if not chunks:
                chunks = [text]
        for idx, chunk in enumerate(chunks):
            delay = random.randint(35, 95)
            try:
                if locator is not None:
                    locator.press_sequentially(chunk, delay=delay)
                else:
                    page.keyboard.type(chunk, delay=delay)
            except Exception:  # noqa: BLE001
                page.keyboard.insert_text(chunk)
            if idx < len(chunks) - 1:
                time.sleep(random.uniform(0.5, 1.5))

    def _send(self, page, sel: dict, input_ctx: dict | None = None,
              code: str = "") -> None:
        self._dismiss_transient_overlays(page, sel)
        target = (sel.get("send") or "").strip()
        clicked = False
        if target:
            try:
                loc = page.locator(target).first
                loc.wait_for(state="visible", timeout=5000)
                try:
                    loc.click(timeout=3500)
                except Exception:
                    # 部分平台用 div 模拟发送按钮，坐标点击比 DOM click 更接近真人。
                    self._human_click(page, loc)
                clicked = True
            except Exception:  # noqa: BLE001
                pass
        if clicked:
            time.sleep(random.uniform(0.7, 1.1))
            if input_ctx is None:
                return
            deadline = time.time() + 3.0
            while time.time() < deadline:
                if not self._read_input(
                    input_ctx["locator"], input_ctx["editable"]
                ).strip():
                    return
                time.sleep(0.25)
        if input_ctx is not None:
            self.log("发送按钮未清空输入框，尝试关闭提示弹窗并使用 Enter 发送")
            self._dismiss_transient_overlays(page, sel)
        page.keyboard.press("Enter")
        time.sleep(random.uniform(0.9, 1.3))
        if input_ctx is None:
            return
        deadline = time.time() + 2.5
        while time.time() < deadline:
            if not self._read_input(
                input_ctx["locator"], input_ctx["editable"]
            ).strip():
                return
            time.sleep(0.25)
        if code == "yuanbao":
            raise SendNotDetectedError(
                "发送未生效：输入框内容仍未清空，页面引导或广告弹窗可能遮挡了发送按钮。"
                "系统已尝试关闭弹窗并用 Enter 重发，请重试当前条"
            )

    def _dismiss_transient_overlays(self, page, sel: dict) -> int:
        """关闭不承载业务数据的引导/广告弹窗，避免遮罩拦截输入和发送。"""
        raw = (sel.get("dismiss_overlay") or "").strip()
        if not raw:
            return 0
        dismissed = 0
        for target in [part.strip() for part in raw.split(",") if part.strip()]:
            try:
                loc = page.locator(target)
                total = loc.count()
            except Exception:  # noqa: BLE001
                continue
            for idx in range(min(total, 4)):
                try:
                    node = loc.nth(idx)
                    if not node.is_visible():
                        continue
                    try:
                        node.click(timeout=2500)
                    except Exception:
                        node.evaluate("el => el.click()")
                    time.sleep(0.35)
                    dismissed += 1
                    break
                except Exception:  # noqa: BLE001
                    continue
        if dismissed:
            self.log("已关闭平台引导/广告弹窗，继续操作")
        return dismissed

    # ---- 风控 / 登录态检测 ----
    def _captcha_hit(self, page) -> str:
        """检测验证弹窗；命中返回描述，未命中返回空字符串。"""
        try:
            srcs = page.evaluate(VISIBLE_IFRAMES_JS) or []
        except Exception:  # noqa: BLE001
            srcs = []
        for src in srcs:
            low = (src or "").lower()
            if any(h in low for h in CAPTCHA_URL_HINTS):
                return "可见的验证弹窗"
        # 只扫描可见 frame 内的可见文本：千问验证码 iframe 自动解除后仍留在 DOM，
        # 直接读 frame.inner_text("body") 会把隐藏的“请拖动下方滑块”当成风控。
        for frame in page.frames:
            try:
                if frame.parent_frame is not None:
                    el = frame.frame_element()
                    if not el.is_visible():
                        continue
                hits = frame.evaluate(
                    VISIBLE_TEXT_JS, list(CAPTCHA_KEYWORDS)) or []
            except Exception:  # noqa: BLE001
                continue
            if hits:
                text = str(hits[0])[:240]
                hit = next(
                    (kw for kw in CAPTCHA_KEYWORDS if kw in text), text[:60]
                )
                return f"「{hit}」"
        return ""

    def _check_captcha(self, page, where: str, sel: dict | None = None,
                       phase: str = "") -> None:
        """检测验证码并按“暂停 → 真人验证 → 从当前阶段继续”处理。

        引擎注入 captcha_wait 时，检测到验证码会阻塞等待用户处理：
        - verified：原调用点直接返回，不关闭 page/context，不重复发送问题；
        - paused / timeout：抛 CaptchaError，由引擎记录冷却并跳过该平台。
        未注入回调时保留旧的固定 grace 等待逻辑（兼容独立运行/测试）。
        """
        hit = self._captcha_hit(page)
        if not hit:
            return
        verification_phase = phase or self._current_phase or "waiting_answer"
        wait_cb = getattr(self, "captcha_wait", None)
        if callable(wait_cb):
            try:
                timeout = float((sel or {}).get("verification_timeout_secs")
                                or getattr(self, "verification_timeout_secs", 300) or 300)
            except (TypeError, ValueError):
                timeout = 300.0
            try:
                outcome = wait_cb(
                    platform_code=self._current_platform or "",
                    prompt_id=self._current_prompt_id or "",
                    query=self._current_query or "",
                    phase=verification_phase,
                    reason=hit,
                    page=page,
                    sel=sel or {},
                    timeout=timeout,
                )
            except Exception as exc:  # noqa: BLE001 接管接口异常按风控失败处理
                raise CaptchaError(
                    f"{where}检测到平台风控（{hit}），人工接管失败：{exc}"
                ) from exc
            if outcome == "verified":
                self.log("人工验证已完成，从当前阶段继续采集")
                return
            reason_text = {
                "paused": "用户已暂停该平台",
                "stopped": "用户停止采集",
            }.get(outcome, "人工验证窗口已超时")
            err = CaptchaError(
                f"{where}检测到平台风控（{hit}），{reason_text}"
            )
            try:
                err.verification_outcome = outcome  # type: ignore[attr-defined]
            except Exception:  # noqa: BLE001
                pass
            raise err
        try:
            grace = float((sel or {}).get("captcha_grace_secs") or 0)
        except (TypeError, ValueError):
            grace = 0.0
        if grace > 0 and not self._captcha_grace_used:
            self._captcha_grace_used = True
            self.log(
                f"{where}检测到平台风控（{hit}）：等待人工过码，最多 {int(grace)} 秒…"
            )
            deadline = time.time() + grace
            while time.time() < deadline:
                time.sleep(2.0)
                hit = self._captcha_hit(page)
                if not hit:
                    self.log("验证已通过，继续采集")
                    return
            raise CaptchaError(
                f"{where}触发了平台风控（{hit}），人工过码窗口 {int(grace)} 秒已超时"
            )
        raise CaptchaError(f"{where}触发了平台风控（检测到{hit}）")

    def _check_quota(self, page, where: str) -> None:
        """只匹配当前可见的额度提示，避免历史会话或隐藏资源误报。"""
        try:
            hits = page.evaluate(VISIBLE_TEXT_JS, list(QUOTA_TEXT_HINTS)) or []
        except Exception:  # noqa: BLE001
            hits = []
        if hits:
            hint = str(hits[0])[:160]
            raise QuotaExceededError(
                f"{where}检测到账号额度不足：{hint}。"
                "本批将跳过该平台，请充值、切换账号或使用 AI 接口兜底"
            )

    def _check_login(self, page, sel: dict) -> None:
        indicator = (sel.get("login_indicator") or "").strip()
        if not indicator:
            return
        try:
            loc = page.locator(indicator)
            for idx in range(min(max(loc.count(), 0), 8)):
                try:
                    if loc.nth(idx).is_visible():
                        raise LoginExpiredError(
                            "登录态已失效（页面处于未登录状态），请先在小组件里重新登录该平台"
                        )
                except LoginExpiredError:
                    raise
                except Exception:  # noqa: BLE001
                    continue
        except LoginExpiredError:
            raise
        except Exception:  # noqa: BLE001
            return

    def _input_available(self, page, sel: dict, wait_ms: int = 1000) -> bool:
        """输入框可见且可用。

        wait_ms 是整体预算而不是每个选择器各等一次：豆包等 SPA 首屏会先渲染
        一个临时输入框，随后重渲染把它摘掉再放回来；登录校验要能跨过这段空缺，
        否则会把“正在重渲染”误判成“登录失效”。
        """
        targets = [
            t for t in dict.fromkeys(
                [sel.get("input") or "", "textarea", '[contenteditable="true"]']
            ) if t
        ]
        deadline = time.time() + max(0, int(wait_ms)) / 1000
        while True:
            for target in targets:
                if self._visible_input_locator(page, target, wait_ms=0) is not None:
                    return True
            if time.time() >= deadline:
                return False
            time.sleep(0.2)

    def verify_login(self, page, cfg: dict, where: str = "采集前",
                     input_wait_ms: int = 6000) -> dict:
        """真实登录态校验：未登录标记 + 输入框可用性，flag 文件不作为证明。"""
        sel = self.selectors_for(cfg)
        if self._search_mode(sel):
            # 百度AI+ 不登录：搜索页有搜索框即可用；不要扫描整页验证码文案
            # （搜索结果正文里出现“验证码”会误报风控）。
            if not self._input_available(page, sel, wait_ms=3000):
                raise LoginExpiredError(f"{where}：百度搜索页未加载（未找到搜索框）")
            self.log(f"  ✓ 百度AI+ 页面可用（无需登录）")
            self.mark_login_verified((cfg.get("code") or "").strip())
            return sel
        self._dismiss_transient_overlays(page, sel)
        self._check_login(page, sel)
        self._check_captcha(page, where, sel)
        started = time.time()
        if not self._input_available(page, sel, wait_ms=input_wait_ms):
            raise LoginExpiredError(
                f"{where}未检测到可用输入框，登录态可能已失效，请在小组件里重新登录"
            )
        waited = time.time() - started
        if waited >= 1.0:
            code = (cfg.get("code") or "").strip()
            self.log(
                f"[{code}] 页面重渲染期间输入框暂时消失，已恢复（等待 {waited:.1f}s）"
            )
        self.mark_login_verified((cfg.get("code") or "").strip())
        return sel

    # ---- 页面就绪（千问骨架屏 / Kimi 新编辑器） ----
    @staticmethod
    def _ready_input_targets(sel: dict, code: str = "") -> list[str]:
        base = [sel.get("input") or "", "textarea", '[contenteditable="true"]']
        if code == "kimi":
            # 2026-11-12：新版 Kimi 初始 contenteditable=false，只认 true 会误判未就绪。
            base = [
                sel.get("input") or "",
                ".chat-input-editor",
                '[data-testid="chat-editor"] .chat-input-editor',
                '[data-testid="chat-editor"] textarea',
                '[contenteditable="true"]',
                "textarea",
            ]
        return [s for s in dict.fromkeys(base) if s]

    @staticmethod
    def _node_editable(node) -> bool:
        try:
            return bool(node.evaluate(
                """el => {
                  const tag = (el.tagName || '').toLowerCase();
                  if (tag === 'textarea' || tag === 'input') {
                    return !el.disabled && !el.readOnly;
                  }
                  return !!el.isContentEditable
                    || el.getAttribute('contenteditable') === 'true';
                }"""
            ))
        except Exception:  # noqa: BLE001
            return False

    @staticmethod
    def _node_editable_value(node) -> str:
        try:
            return str(node.get_attribute("contenteditable") or "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _kimi_ready_diag(page) -> dict:
        try:
            return dict(page.evaluate(
                """() => ({
                  chat_editor_count: document.querySelectorAll(
                    '.chat-editor, [data-testid="chat-editor"]').length,
                  chat_input_editor_count: document.querySelectorAll(
                    '.chat-input-editor').length,
                  contenteditable_values: [...document.querySelectorAll(
                    '.chat-input-editor')].map(
                      el => el.getAttribute('contenteditable') || ''),
                  textarea_count: document.querySelectorAll(
                    '[data-testid="chat-editor"] textarea').length,
                })"""
            ) or {})
        except Exception:  # noqa: BLE001
            return {}

    def _visible_ready_node(self, scope, target: str):
        """返回第一个可见的就绪候选；contenteditable 节点不要求 is_enabled。"""
        try:
            loc = scope.locator(target)
            count = min(loc.count(), 8)
        except Exception:  # noqa: BLE001
            return None
        for idx in range(count):
            try:
                node = loc.nth(idx)
                if not node.is_visible():
                    continue
                tag = str(node.evaluate("el => (el.tagName || '').toLowerCase()"))
                if tag in ("input", "textarea", "button") and not node.is_enabled():
                    continue
                return node
            except Exception:  # noqa: BLE001
                continue
        return None

    @staticmethod
    def _qwen_prompt_hit(page, input_targets: list[str]) -> bool:
        """“向千问提问”是千问 SPA 完成渲染的辅助锚点；仅用于诊断，不作为硬条件。"""
        try:
            if page.get_by_text("向千问提问", exact=False).count() > 0:
                return True
        except Exception:  # noqa: BLE001
            pass
        for target in input_targets:
            try:
                loc = page.locator(target)
                for idx in range(min(loc.count(), 6)):
                    node = loc.nth(idx)
                    if not node.is_visible():
                        continue
                    for attr in ("placeholder", "aria-label", "data-placeholder"):
                        value = node.get_attribute(attr) or ""
                        if "向千问提问" in value:
                            return True
            except Exception:  # noqa: BLE001
                continue
        return False

    def wait_ready(self, page, cfg: dict, timeout: int = 20) -> dict:
        """等待页面真正可交互（输入框可见），不再依赖固定 sleep。

        Kimi（2026-11-12）：编辑器可能先以 `.chat-input-editor[contenteditable=false]`
        出现。允许点击编辑区一次并等待其变为可编辑；只点编辑区，绝不点发送按钮。
        千问额外检查“向千问提问”渲染锚点，仅记录是否命中，不因缺失而失败。
        超时抛 PageReadyTimeout，调用方决定是否刷新重试。
        """
        started = time.time()
        code = (cfg.get("code") or "").strip()
        chat_url = self.chat_url_for(cfg)
        is_qwen = (
            code == "qwen"
            or "qianwen.com" in chat_url.lower()
            or "tongyi.com" in chat_url.lower()
        )
        is_kimi = code == "kimi" or "kimi.com" in chat_url.lower()
        sel = self.selectors_for(cfg)
        input_targets = self._ready_input_targets(sel, code)
        deadline = started + max(1, int(timeout))
        last_url = ""
        editor_clicked = False
        clicked_before = ""
        clicked_after = ""
        editor_found = False
        self._last_ready_diag = {
            **getattr(self, "_last_ready_diag", {}),
            "ready_started": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        while time.time() < deadline:
            try:
                if page.is_closed():
                    raise PageReadyTimeout("页面已关闭，无法等待输入框")
                last_url = page.url
            except PageReadyTimeout:
                raise
            except Exception:  # noqa: BLE001
                last_url = ""
            for scope in self._answer_scopes(page):
                for target in input_targets:
                    node = self._visible_ready_node(scope, target)
                    if node is None:
                        continue
                    if not is_kimi:
                        prompt_hit = (
                            self._qwen_prompt_hit(page, input_targets)
                            if is_qwen else False
                        )
                        info = {
                            "initial_url": "",
                            "final_url": last_url,
                            "dom_ms": None,
                            "input_wait_ms": int((time.time() - started) * 1000),
                            "prompt_hit": prompt_hit,
                            "retries": 0,
                            "editor_found": False,
                            "editor_clicked": False,
                            "contenteditable_before": "",
                            "contenteditable_after": "",
                        }
                        self._last_ready_diag.update({
                            "is_kimi": False,
                            "readiness_ms": info["input_wait_ms"],
                        })
                        return info
                    # ---- Kimi：必须真正可编辑才算就绪 ----
                    editor_found = True
                    if self._node_editable(node):
                        info = {
                            "initial_url": "",
                            "final_url": last_url,
                            "dom_ms": None,
                            "input_wait_ms": int((time.time() - started) * 1000),
                            "prompt_hit": False,
                            "retries": 0,
                            "editor_found": True,
                            "editor_clicked": editor_clicked,
                            "contenteditable_before": clicked_before,
                            "contenteditable_after": self._node_editable_value(node),
                        }
                        self._last_ready_diag.update({
                            "is_kimi": True,
                            "readiness_ms": info["input_wait_ms"],
                            "editor_found": True,
                            "editor_clicked": editor_clicked,
                            "contenteditable_before": clicked_before,
                            "contenteditable_after": info["contenteditable_after"],
                        })
                        return info
                    if not editor_clicked:
                        # 只点击编辑区一次；不能通过点击发送按钮激活输入框。
                        clicked_before = self._node_editable_value(node)
                        editor_clicked = True
                        try:
                            node.scroll_into_view_if_needed(timeout=2000)
                        except Exception:  # noqa: BLE001
                            pass
                        try:
                            self._human_click(page, node)
                        except Exception:  # noqa: BLE001
                            try:
                                node.click(timeout=2000)
                            except Exception:  # noqa: BLE001
                                pass
                        time.sleep(0.4)
                        clicked_after = self._node_editable_value(node)
                        if self._node_editable(node):
                            info = {
                                "initial_url": "",
                                "final_url": last_url,
                                "dom_ms": None,
                                "input_wait_ms": int((time.time() - started) * 1000),
                                "prompt_hit": False,
                                "retries": 0,
                                "editor_found": True,
                                "editor_clicked": True,
                                "contenteditable_before": clicked_before,
                                "contenteditable_after": clicked_after,
                            }
                            self._last_ready_diag.update({
                                "is_kimi": True,
                                "readiness_ms": info["input_wait_ms"],
                                "editor_found": True,
                                "editor_clicked": True,
                                "contenteditable_before": clicked_before,
                                "contenteditable_after": clicked_after,
                            })
                            return info
            time.sleep(0.25)
        diag = self._kimi_ready_diag(page) if is_kimi else {}
        diag.update({
            "readiness_ms": int((time.time() - started) * 1000),
            "editor_found": editor_found,
            "editor_clicked": editor_clicked,
            "contenteditable_before": clicked_before,
            "contenteditable_after": clicked_after or self._current_editor_values(page),
            "is_kimi": is_kimi,
        })
        existing = dict(getattr(self, "_last_ready_diag", {}) or {})
        existing.update(diag)
        self._last_ready_diag = existing
        raise PageReadyTimeout(
            f"{code or '平台'} 页面初始化超时（{int(timeout)} 秒）："
            f"输入框未出现或不可编辑，当前 URL：{last_url or '-'}"
        )

    @staticmethod
    def _current_editor_values(page) -> str:
        try:
            return str(page.evaluate(
                """() => [...document.querySelectorAll('.chat-input-editor')]
                  .map(el => el.getAttribute('contenteditable') || '').join(',')"""
            ) or "")
        except Exception:  # noqa: BLE001
            return ""

    @staticmethod
    def _ready_log_line(code: str, info: dict) -> str:
        parts = [
            f"[{code}] 页面就绪",
            f"最终 URL：{info.get('final_url') or '-'}",
            f"DOMContentLoaded：{info.get('dom_ms') if info.get('dom_ms') is not None else '-'}ms",
            f"输入框等待：{info.get('input_wait_ms', 0)}ms",
            f"命中“向千问提问”：{'是' if info.get('prompt_hit') else '否'}",
            f"重试次数：{info.get('retries', 0)}",
        ]
        if info.get("editor_found"):
            parts.extend([
                f"编辑器点击：{'是' if info.get('editor_clicked') else '否'}",
                f"contenteditable：{info.get('contenteditable_before') or '-'}"
                f"→{info.get('contenteditable_after') or '-'}",
            ])
        return "；".join(parts)

    def ensure_page_ready(self, page, cfg: dict, timeout: int = 20,
                          initial_url: str = "", dom_ms: int | None = None) -> dict:
        """等待页面就绪。

        - Kimi：首次超时后自动 refresh 重试 1 次，第二次仍失败才保存诊断并标记失败；
        - 千问：骨架屏超时后最多导航重试 2 次（沿用原逻辑）；
        - 其他平台：失败即保存诊断包。
        """
        code = (cfg.get("code") or "").strip()
        chat_url = self.chat_url_for(cfg)
        is_qwen = (
            code == "qwen"
            or "qianwen.com" in chat_url.lower()
            or "tongyi.com" in chat_url.lower()
        )
        is_kimi = code == "kimi" or "kimi.com" in chat_url.lower()
        started = time.time()
        self._last_ready_diag = {
            "dom_ms": dom_ms,
            "initial_url": initial_url,
            "timeout_secs": timeout,
            "reload_attempted": False,
        }
        self.log(
            f"[{code}] 初始 URL：{initial_url or 'about:blank'}；"
            f"DOMContentLoaded：{dom_ms if dom_ms is not None else '-'}ms；"
            f"就绪预算：{timeout}s"
        )
        try:
            info = self.wait_ready(page, cfg, timeout=timeout)
        except PageReadyTimeout as first:
            self.log(f"[{code}] 页面未就绪：{first}")
            try:
                self._last_selector_counts = self._count_selectors(page)
            except Exception:  # noqa: BLE001
                pass
            if is_kimi:
                # 允许 refresh 一次；第二次失败才保存诊断并终止。
                reload_dom_ms = 0
                self.log(
                    f"[{code}] 首次就绪超时，自动刷新重试一次"
                    f"（仍最多 {timeout} 秒）…"
                )
                reload_started = time.time()
                try:
                    page.reload(wait_until="domcontentloaded", timeout=60000)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[{code}] 刷新失败：{exc}")
                    try:
                        page.goto(chat_url, wait_until="domcontentloaded", timeout=60000)
                    except Exception as goto_exc:  # noqa: BLE001
                        self.log(f"[{code}] 重新打开失败：{goto_exc}")
                reload_dom_ms = int((time.time() - reload_started) * 1000)
                try:
                    info = self.wait_ready(page, cfg, timeout=timeout)
                    info["retries"] = 1
                    info["reload"] = True
                    info["dom_ms"] = reload_dom_ms
                    info["initial_url"] = initial_url
                    self._last_ready_diag.update({
                        "reload_attempted": True,
                        "reload_dom_ms": reload_dom_ms,
                    })
                    self.log(self._ready_log_line(code, info))
                    return info
                except PageReadyTimeout as retry_err:
                    self.log(f"[{code}] 刷新后仍未就绪：{retry_err}")
                    try:
                        self._last_selector_counts = self._count_selectors(page)
                    except Exception:  # noqa: BLE001
                        pass
                    self._last_ready_diag.update({
                        "reload_attempted": True,
                        "reload_dom_ms": reload_dom_ms,
                        "readiness_ms": int((time.time() - started) * 1000),
                    })
                    diag = self._save_failure_bundle(
                        page, cfg, self.selectors_for(cfg), "",
                        PageReadyTimeout(
                            f"Kimi 页面刷新一次后仍未就绪（当前 URL：{page.url}）"
                        ),
                        started, "page_ready",
                    )
                    if diag:
                        self.log(f"[{code}] 页面就绪失败诊断包：{diag}")
                    msg = f"Kimi 页面初始化超时（已刷新重试 1 次）"
                    if diag:
                        msg += f"；诊断包：{diag}"
                    exc = PageReadyTimeout(msg)
                    if diag:
                        try:
                            exc.diagnostic_dir = diag  # type: ignore[attr-defined]
                        except Exception:  # noqa: BLE001
                            pass
                    raise exc from retry_err
            if not is_qwen:
                diag = self._save_failure_bundle(
                    page, cfg, self.selectors_for(cfg), "", first, started, "page_ready"
                )
                if diag:
                    try:
                        first.diagnostic_dir = diag  # type: ignore[attr-defined]
                    except Exception:  # noqa: BLE001
                        pass
                    self.log(f"[{code}] 页面就绪失败诊断包：{diag}")
                raise
            max_retries = 2
            last_nav_ms = 0
            info = None
            for attempt in range(1, max_retries + 1):
                self.log(
                    f"[{code}] 千问疑似骨架屏，导航到 {QWEN_CHAT_URL}后重试"
                    f"（{attempt}/{max_retries}，每次最多 {timeout} 秒）…"
                )
                nav_started = time.time()
                try:
                    page.goto(QWEN_CHAT_URL, wait_until="domcontentloaded", timeout=30000)
                except Exception as exc:  # noqa: BLE001
                    self.log(f"[{code}] 导航失败：{exc}")
                    try:
                        page.reload(wait_until="domcontentloaded", timeout=30000)
                    except Exception as reload_exc:  # noqa: BLE001
                        self.log(f"[{code}] 刷新失败：{reload_exc}")
                last_nav_ms = int((time.time() - nav_started) * 1000)
                try:
                    info = self.wait_ready(page, cfg, timeout=timeout)
                    info["retries"] = attempt
                    info["dom_ms"] = last_nav_ms
                    info["initial_url"] = initial_url
                    self.log(self._ready_log_line(code, info))
                    return info
                except PageReadyTimeout as retry_err:
                    self.log(f"[{code}] 第 {attempt} 次重试仍未就绪：{retry_err}")
            final_url = ""
            try:
                final_url = page.url
            except Exception:  # noqa: BLE001
                pass
            try:
                self._last_selector_counts = self._count_selectors(page)
            except Exception:  # noqa: BLE001
                pass
            diag = self._save_failure_bundle(
                page, cfg, self.selectors_for(cfg), "", PageInitTimeout("千问页面初始化超时"),
                started, "page_ready",
            )
            msg = f"千问页面初始化超时（已导航重试 {max_retries} 次，当前 URL：{final_url or '-'}）"
            if diag:
                msg += f"；诊断包：{diag}"
            exc = PageInitTimeout(msg)
            if diag:
                try:
                    exc.diagnostic_dir = diag  # type: ignore[attr-defined]
                except Exception:  # noqa: BLE001
                    pass
            self.log(
                f"[{code}] 千问页面初始化超时；最终 URL：{final_url or '-'}；"
                f"诊断包：{diag or '保存失败'}"
            )
            raise exc
        info["initial_url"] = initial_url
        info["dom_ms"] = dom_ms
        info["retries"] = 0
        self.log(self._ready_log_line(code, info))
        return info

    # ---- 回答等待与提取 ----
    def _answer_scopes(self, page):
        scopes = [page]
        try:
            frames = list(page.frames)
        except Exception:  # noqa: BLE001
            return scopes
        for frame in frames:
            try:
                if frame == page.main_frame:
                    continue
                url = frame.url or ""
            except Exception:  # noqa: BLE001
                continue
            if "/chat/" in url or "/chat" in url.rstrip("/"):
                scopes.append(frame)
        return scopes

    def _scope_list(self, page):
        return list(enumerate(self._answer_scopes(page)))

    @staticmethod
    def _count(scope, target: str) -> int:
        try:
            return scope.locator(target).count()
        except Exception:  # noqa: BLE001
            return 0

    @staticmethod
    def _visible_any(scope, target: str) -> bool:
        """选择器命中且至少一个可见（用于停止按钮常驻 DOM 的平台）。"""
        try:
            loc = scope.locator(target)
            for idx in range(min(loc.count(), 3)):
                try:
                    if loc.nth(idx).is_visible():
                        return True
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
        return False

    @staticmethod
    def _node_text(scope, target: str, idx: int, timeout: int = 2500) -> str:
        try:
            return scope.locator(target).nth(idx).inner_text(timeout=timeout) or ""
        except Exception:  # noqa: BLE001
            return ""

    def _snapshot(self, page, sel: dict) -> dict:
        """发送前快照：回答节点数量/最后一条文本 + 新消息锚点数量。

        之后只认“数量增加”或“最后一条文本变化”的节点，避免把上一轮回答
        当成这一轮结果。
        """
        snap = {"answers": {}, "activity": {}, "stop": 0, "stop_visible": 0}
        scopes = self._scope_list(page)
        answer_targets = self.specific_answer_selectors(sel)
        for si, scope in scopes:
            for target in answer_targets:
                n = self._count(scope, target)
                snap["answers"][(si, target)] = {
                    "count": n,
                    "last": self._node_text(scope, target, n - 1) if n else "",
                }
            for target in ACTIVITY_SELECTORS:
                snap["activity"][(si, target)] = self._count(scope, target)
        stop = (sel.get("stop") or "").strip()
        if stop:
            snap["stop"] = sum(self._count(scope, stop) for _, scope in scopes)
            snap["stop_visible"] = 1 if any(
                self._visible_any(scope, stop) for _, scope in scopes
            ) else 0
        return snap

    def _stop_generating(self, page, sel: dict, snap: dict) -> bool:
        """平台是否仍在生成。

        两种判定：①停止按钮数量比发送前增加（按钮运行时才插入）；
        ②按钮常驻 DOM 时看是否可见（发送前不可见、现在可见）。
        """
        stop = (sel.get("stop") or "").strip()
        if not stop:
            return False
        scopes = self._scope_list(page)
        total = sum(self._count(scope, stop) for _, scope in scopes)
        if total > int(snap.get("stop") or 0):
            return True
        # 常驻按钮：发送前本来就可见的选择器不参与判断，避免永远判“生成中”
        if total and not int(snap.get("stop_visible") or 0):
            return any(self._visible_any(scope, stop) for _, scope in scopes)
        return False

    def _activity_seen(self, page, sel: dict, snap: dict) -> bool:
        scopes = self._scope_list(page)
        for (si, target), info in snap["answers"].items():
            if si >= len(scopes):
                continue
            scope = scopes[si][1]
            total = self._count(scope, target)
            if total > info["count"]:
                for idx in range(info["count"], total):
                    if self._is_user_node(scope, target, idx):
                        continue
                    if self._node_text(scope, target, idx).strip():
                        return True
            if total and total == info["count"]:
                text = self._node_text(scope, target, total - 1)
                # 单容器原地刷新时数量不变，但文本会变化（新旧回答长度不定）
                if text.strip() and text != info["last"]:
                    return True
        for (si, target), before in snap["activity"].items():
            if si >= len(scopes):
                continue
            scope = scopes[si][1]
            total = self._count(scope, target)
            if total > before:
                # 新增的用户提问不算回答开始；必须是带正文的非用户节点。
                for idx in range(before, total):
                    if self._is_user_node(scope, target, idx):
                        continue
                    if self._node_text(scope, target, idx).strip():
                        return True
        return self._stop_generating(page, sel, snap)

    @staticmethod
    def _last_new_only(target: str) -> bool:
        """通用消息容器（conv-item 等）同时包含提问和回答，只看最后一条。"""
        low = (target or "").lower()
        return (
            ("conv-item" in low or "message-item" in low or "chat-item" in low)
            and "markdown" not in low
        )

    @staticmethod
    def _is_echo(text: str, query: str) -> bool:
        q = re.sub(r"\s+", "", query or "")
        t = re.sub(r"\s+", "", text or "")
        if not q or not t:
            return False
        return t == q or (t.startswith(q) and len(t) <= len(q) + 8)

    @staticmethod
    def _is_user_node(scope, target: str, idx: int) -> bool:
        """尽量排除用户提问节点，避免把提问当回答。

        同时看自身和最多两层父节点的 class，覆盖 `.user-message > .markdown`
        这类“用户消息内部才是回答选择器”的结构；只认 message/content/item
        等消息语义，避免把 `user-logged-in` 这类页面状态误判为提问。
        """
        try:
            classes = scope.locator(target).nth(idx).evaluate(
                """el => {
                  const out = [];
                  let n = el;
                  for (let i = 0; i < 3 && n; i++, n = n.parentElement) {
                    out.push(String(n.className || ''));
                  }
                  return out.join(' ').toLowerCase();
                }"""
            ) or ""
        except Exception:  # noqa: BLE001
            return False
        tokens = [t for t in re.split(r"[^a-z0-9]+", classes) if t]
        if not tokens:
            return False
        if "human" in tokens:
            return True
        has_user = any(t in ("user", "question") for t in tokens)
        has_msg = any(
            ("message" in t) or ("content" in t) or ("item" in t) or ("question" in t)
            for t in tokens
        )
        return has_user and has_msg

    def _new_answer_len(self, page, sel: dict, snap: dict, query: str) -> int:
        """只看本轮新增/变化的正文长度，用于判断流式输出是否稳定。"""
        scopes = self._scope_list(page)
        best = 0
        for (si, target), info in snap["answers"].items():
            if si >= len(scopes):
                continue
            scope = scopes[si][1]
            total = self._count(scope, target)
            if not total:
                continue
            before = int(info["count"])
            if total > before:
                indices = [total - 1] if self._last_new_only(target) else range(before, total)
            elif total == before:
                if self._node_text(scope, target, total - 1) == info["last"]:
                    continue
                indices = [total - 1]
            else:
                continue
            for idx in indices:
                if self._is_user_node(scope, target, idx):
                    continue
                cleaned = self._clean_answer(self._node_text(scope, target, idx), query)
                if self._is_echo(cleaned, query):
                    continue
                best = max(best, len(cleaned))
        if best:
            return best
        # 没有明确的回答区选择器时，退到“新增消息节点”（最后一条通常是回答）
        for (si, target), before in snap["activity"].items():
            if si >= len(scopes):
                continue
            scope = scopes[si][1]
            total = self._count(scope, target)
            if total <= before:
                continue
            # 新增消息里只有最后一条是当前回答，前面的通常是刚发出的提问
            for idx in range(max(before, total - 1), total):
                if self._is_user_node(scope, target, idx):
                    continue
                cleaned = self._clean_answer(self._node_text(scope, target, idx), query)
                if self._is_echo(cleaned, query):
                    continue
                best = max(best, len(cleaned))
        return best

    def _wait_answer(self, page, sel: dict, timeout: int, snap: dict, query: str,
                     capture=None) -> None:
        """等待本轮新回答；发送已确认时只判断平台是否在限定时间开始输出。

        平台可通过 selectors 覆盖等待参数（与服务端 collector_browser.py 同义）：
        - min_wait_secs：发送后至少等待的秒数；
        - stable_secs：正文长度需连续不变的秒数（默认 2.5）；
        - min_answer_chars：正文少于此字数不认为渲染完成（拦截思考区/半截回答）。
        参数不满足时等到总超时，按当前内容继续，并标记 last_complete=False。

        capture 不为空时，网络层「完成接口的请求结束」优先作为完成信号；
        DOM 判稳只作为兜底（capture 为空/未命中/失败时行为与旧版一致）。
        """
        started = time.time()
        deadline = started + max(20, timeout)
        try:
            stable_need = max(0.5, float(sel.get("stable_secs") or 2.5))
        except (TypeError, ValueError):
            stable_need = 2.5
        try:
            min_len = max(0, int(sel.get("min_answer_chars") or 0))
        except (TypeError, ValueError):
            min_len = 0
        try:
            min_wait = max(0.0, float(sel.get("min_wait_secs") or 0))
        except (TypeError, ValueError):
            min_wait = 0.0
        self.last_complete = False
        try:
            answer_start_timeout = float(sel.get("answer_start_timeout") or 60)
        except (TypeError, ValueError):
            answer_start_timeout = 60.0
        answer_start_timeout = min(
            float(max(20, timeout)), max(30.0, answer_start_timeout)
        )
        answer_start_timeout = max(answer_start_timeout, min_wait)
        answer_start_deadline = started + answer_start_timeout
        seen = False
        seen_net = False
        terminal_consumed = False
        last_len, stable_since = -1, time.time()
        tick = 0
        last_wait_log = 0
        while time.time() < deadline:
            time.sleep(1.0)
            tick += 1
            if tick % 3 == 0:
                self._check_login(page, sel)
                self._check_captcha(
                    page, "发送提问后", sel,
                    phase=("waiting_answer" if seen else "after_send_before_answer"),
                )
                try:
                    extra = float(getattr(self, "last_verification_wait_secs", 0) or 0)
                except (TypeError, ValueError):
                    extra = 0.0
                if extra > 0:
                    self.last_verification_wait_secs = 0.0
                    deadline += extra
                    answer_start_deadline += extra
                    self.log(f"人工验证耗时 {int(extra)} 秒，回答等待超时已顺延")
                self._check_quota(page, "等待回答时")
            if capture is not None:
                try:
                    state = capture.poll()
                except Exception:  # noqa: BLE001
                    state = {}
                if state.get("started"):
                    seen_net = True
                if state.get("terminal") and not terminal_consumed:
                    terminal_consumed = True
                    # 流结束前再确认一次风控/登录/额度，避免把验证码页当完成
                    self._check_login(page, sel)
                    self._check_captcha(page, "抓取回答时", sel,
                                        phase="waiting_answer")
                    try:
                        extra = float(getattr(self, "last_verification_wait_secs", 0) or 0)
                    except (TypeError, ValueError):
                        extra = 0.0
                    if extra > 0:
                        self.last_verification_wait_secs = 0.0
                        deadline += extra
                        answer_start_deadline += extra
                        self.log(f"人工验证耗时 {int(extra)} 秒，回答等待超时已顺延")
                    self._check_quota(page, "等待回答时")
                    self._consume_stream(capture, sel)
                    try:
                        settle = max(0.0, float(sel.get("stream_settle_secs") or 0))
                    except (TypeError, ValueError):
                        settle = 0.0
                    if settle:
                        time.sleep(min(settle, 3.0))  # 等 DOM 把最后一帧渲染出来
                    # 只有解析出正文且流本身确认完成，才按网络流完成；
                    # 解析失败/只有片段时继续 DOM 判稳，不能提前提取局部 DOM。
                    if self.last_stream_answer and self.last_stream_complete:
                        self.last_completion_source = "stream"
                        self.last_complete = True
                        self.log(
                            "网络层判定生成结束，流正文已解析"
                            + ("（平台内容过滤，已保留过滤前正文）"
                               if self.last_stream_content_filtered else "")
                        )
                        return
                    self.log("网络层已结束但未确认正文完整，继续等待 DOM 判稳")
            if not seen:
                if seen_net or self._stop_generating(page, sel, snap) or self._activity_seen(page, sel, snap):
                    seen = True
                elif time.time() >= answer_start_deadline:
                    # 发送动作已由 _send 确认；这里只说明平台迟迟没有开始输出。
                    self._check_login(page, sel)
                    self._check_quota(page, "等待回答时")
                    raise AnswerTimeoutError(
                        f"提问已发出，但 {int(answer_start_timeout)} 秒内平台没有开始输出回答。"
                        "本次未判定为登录失效，请重试当前条"
                    )
                if not seen:
                    waited = int(
                        answer_start_timeout
                        - max(0, answer_start_deadline - time.time())
                    )
                    if waited >= last_wait_log + 10:
                        last_wait_log = waited
                        self.log(
                            f"已发送，等待平台开始输出（{waited}s/"
                            f"{int(answer_start_timeout)}s）…"
                        )
                    continue
            if self._stop_generating(page, sel, snap):
                last_len, stable_since = -1, time.time()
                continue
            cur = self._new_answer_len(page, sel, snap, query)
            if cur <= 0 and time.time() >= answer_start_deadline and not seen_net:
                self._check_login(page, sel)
                self._check_quota(page, "等待回答时")
                raise AnswerTimeoutError(
                    f"检测到生成状态，但 {int(answer_start_timeout)} 秒内正文仍为空。"
                    "本批将把当前平台标记为输出卡住，请重试当前条"
                )
            if cur > 0 and cur == last_len:
                if (time.time() - stable_since >= stable_need
                        and cur >= min_len
                        and time.time() - started >= min_wait):
                    # 命中完成接口的流还在生成时，DOM 稳定可能只是思考区/半截
                    # （Kimi 思考区先稳定就是典型），不能抢在流结束前判完成。
                    if capture is not None:
                        try:
                            net = capture.poll()
                        except Exception:  # noqa: BLE001
                            net = {}
                        if net.get("in_flight"):
                            last_len, stable_since = cur, time.time()
                            continue
                    self.last_complete = True
                    return
            else:
                last_len, stable_since = cur, time.time()
            if cur <= 0:
                waited = int(
                    answer_start_timeout
                    - max(0, answer_start_deadline - time.time())
                )
                if waited >= last_wait_log + 10:
                    last_wait_log = waited
                    self.log(
                        f"平台已进入生成状态，正文尚未输出（{waited}s/"
                        f"{int(answer_start_timeout)}s）…"
                    )
        if capture is not None and not self.last_stream_answer:
            try:
                if capture.poll().get("finished"):
                    self._consume_stream(capture, sel)
            except Exception:  # noqa: BLE001
                pass
        cur = self._new_answer_len(page, sel, snap, query)
        if cur > 0:
            self.log(
                f"等待回答超过 {int(timeout)} 秒，按当前内容继续（可能不完整，已标记补采）"
            )
            self.last_complete = False
            return
        if self.last_stream_answer:
            self.log("等待回答超时，改用网络流正文继续（可能不完整，已标记补采）")
            self.last_completion_source = "stream"
            self.last_complete = False
            return
        raise AnswerTimeoutError(f"等待回答超时（{int(timeout)} 秒），未检测到本轮新回答正文")

    @staticmethod
    def _merge_dom_fragments(texts: list[str]) -> str:
        """按 DOM 顺序聚合同一轮回答片段，并去除父/子节点的重复文本。"""
        uniq: list[str] = []
        for raw in texts or []:
            text = (raw or "").strip()
            if not text:
                continue
            if any(text in kept for kept in uniq):
                continue
            uniq = [kept for kept in uniq if kept not in text]
            uniq.append(text)
        return "\n\n".join(uniq)

    def _clean_answer(self, text: str, query: str = "") -> str:
        query = (query or "").strip()
        kept = []
        for raw in (text or "").splitlines():
            line = raw.strip()
            if not line or line in UI_CHROME_LABELS:
                continue
            if any(r.match(line) for r in UI_CHROME_RES):
                continue
            if query and line == query:
                continue
            kept.append(line)
        return "\n".join(kept).strip()

    def _answer_node_text(self, scope, target: str, idx: int,
                          platform_code: str = "") -> str:
        """读取回答节点文本；DeepSeek 的 markdown 区块合并成整条回答。"""
        raw = self._node_text(scope, target, idx, timeout=6000)
        if platform_code == "deepseek" and "markdown" in (target or "").lower():
            try:
                merged = scope.locator(target).nth(idx).evaluate(
                    DEEPSEEK_MERGE_BLOCKS_JS)
                if isinstance(merged, str) and len(merged.strip()) > len(raw.strip()):
                    return merged
            except Exception:  # noqa: BLE001
                pass
        return raw

    def _extract_answer(self, page, sel: dict, query: str = "", snap: dict | None = None,
                        capture=None, platform_code: str = "") -> str:
        """提取本轮新回答；有快照时绝不回退读上一轮内容。

        DOM 仍是正文首选（渲染后的纯文本、引用展示与下游解析口径一致）；
        只有 DOM 完全提取不到时才用网络流解析出的 Markdown 兜底。
        """
        scopes = self._scope_list(page)
        # 有发送前快照时只认明确回答区；main/body 这类泛容器会把整页导航当回答
        selectors = self.specific_answer_selectors(sel) if snap is not None else self.answer_selectors(sel)
        specific = [s for s in selectors if s not in GENERIC_CONTAINERS]
        generic = [s for s in selectors if s in GENERIC_CONTAINERS]
        best, best_score = "", -1.0
        for si, scope in scopes:
            for target in specific + generic:
                info = (snap or {}).get("answers", {}).get((si, target))
                try:
                    loc = scope.locator(target)
                    total = loc.count()
                except Exception:  # noqa: BLE001
                    continue
                if not total:
                    continue
                before = int(info["count"]) if info else 0
                if total > before:
                    indices = [total - 1] if self._last_new_only(target) else range(before, total)
                elif info is not None and total == before:
                    if not total:
                        continue
                    if self._node_text(scope, target, total - 1) == info.get("last"):
                        continue  # 还是发送前那条，跳过
                    indices = [total - 1]
                elif info is None:
                    indices = range(max(0, total - 3), total)
                else:
                    continue
                yuanbao_fragments: list[str] = []
                for idx in indices:
                    if self._is_user_node(scope, target, idx):
                        continue
                    raw = self._answer_node_text(scope, target, idx, platform_code)
                    cleaned = self._clean_answer(raw, query)
                    if len(cleaned) < 20 or self._is_echo(cleaned, query):
                        continue
                    if platform_code == "yuanbao":
                        # 元宝可能把一轮回答拆成多个 markdown 节点；先收集，
                        # 循环结束后聚合成完整正文，避免只取到 108/199 字片段。
                        yuanbao_fragments.append(cleaned)
                        continue
                    dropped = max(0, len(raw.splitlines()) - len(cleaned.splitlines()))
                    score = len(cleaned) / (1 + dropped * 0.8) + max(0, idx - before) * 0.5
                    if score > best_score:
                        best, best_score = cleaned, score
                if platform_code == "yuanbao" and yuanbao_fragments:
                    merged = self._merge_dom_fragments(yuanbao_fragments)
                    if len(merged) >= 20 and not self._is_echo(merged, query):
                        score = len(merged) + 100  # 聚合后的同轮正文优先
                        if score > best_score:
                            best, best_score = merged, score
                            if len(yuanbao_fragments) > 1:
                                self.log(
                                    f"元宝正文由 {len(yuanbao_fragments)} 个 DOM 节点聚合"
                                    f"（{len(merged)} 字）"
                                )
        if best:
            return self._prefer_stream_answer(best, query)
        # 最后兜底：新增消息节点（比 main 更精确，但仍排在回答区之后）
        if snap:
            for (si, target), before in snap.get("activity", {}).items():
                if si >= len(scopes):
                    continue
                scope = scopes[si][1]
                try:
                    loc = scope.locator(target)
                    total = loc.count()
                except Exception:  # noqa: BLE001
                    continue
                if total <= before:
                    continue
                for idx in range(max(before, total - 1), total):
                    if self._is_user_node(scope, target, idx):
                        continue
                    raw = self._answer_node_text(scope, target, idx, platform_code)
                    cleaned = self._clean_answer(raw, query)
                    if len(cleaned) < 20 or self._is_echo(cleaned, query):
                        continue
                    score = len(cleaned) - 100  # 低于明确回答区
                    if score > best_score:
                        best, best_score = cleaned, score
        if best:
            return self._prefer_stream_answer(best, query)
        # 最后兜底：网络流解析出的正文（DOM 改版/选择器失效时）
        if self.last_stream_answer:
            cleaned = self._clean_answer(self.last_stream_answer, query)
            if len(cleaned) >= 20:
                self.log("DOM 未提取到正文，改用网络流正文")
                return cleaned
        return ""

    def _prefer_stream_answer(self, dom_text: str, query: str = "") -> str:
        """网络流正文明显更完整时优先使用（DOM 容器改版/虚拟列表只渲染片段）。

        默认仍以 DOM 为主：只有流正文至少是 DOM 的 2 倍且 >=200 字时才切换，
        避免把带思考前缀/引用标记的流正文覆盖正常 DOM 文本。
        """
        dom = dom_text or ""
        raw = getattr(self, "last_stream_answer", "") or ""
        if not raw:
            return dom
        stream = self._clean_answer(raw, query)
        complete = bool(getattr(self, "last_stream_complete", False))
        # 流已确认完整时，只要比 DOM 长就用流；流未确认完整时仍要求至少 2 倍，
        # 避免把带思考/引用标记的半截流正文覆盖正常 DOM。
        prefer = len(stream) >= 20 and (
            len(stream) >= max(200, len(dom) * 2)
            or (complete and len(stream) >= max(200, len(dom)))
        )
        if prefer:
            reason = "已确认完整" if complete else "远长于 DOM"
            self.log(
                f"网络流正文（{len(stream)} 字，{reason}）"
                f"优先于 DOM（{len(dom)} 字）"
            )
            return stream
        return dom

    # ---- 失败诊断包 ----
    def _selector_counts(self, page, sel: dict) -> dict:
        targets = []
        for key in ("new_chat", "input", "send", "login_indicator",
                    "dismiss_overlay", "answer", "cite", "stop"):
            value = sel.get(key)
            if value:
                targets.append((key, value))
        for i, value in enumerate(sel.get("answer_candidates") or []):
            if value:
                targets.append((f"answer_candidates[{i}]", value))
        scopes = self._answer_scopes(page)
        out = {}
        for label, target in targets:
            out[label] = {
                "selector": target,
                "counts": [self._count(scope, target) for scope in scopes],
            }
        return {
            "selectors": out,
            "activity": {
                target: [self._count(scope, target) for scope in scopes]
                for target in ACTIVITY_SELECTORS
            },
            # 2026-11-12：Kimi 新编辑器诊断（页面已渲染但 contenteditable=false）
            "kimi_editor": self._kimi_ready_diag(page),
        }

    def _save_failure_bundle(self, page, cfg: dict, sel: dict, query: str,
                             exc: Exception, started: float, phase: str) -> str:
        """失败现场：HTML + meta.json + body 文本，便于远程定位（不采集截图）。"""
        try:
            code = re.sub(r"[^A-Za-z0-9_-]", "_", cfg.get("code") or "platform") or "platform"
            stamp = time.strftime("%Y%m%d-%H%M%S")
            base = f"{stamp}-{code}"
            folder = os.path.join(self.failures_root, base)
            suffix = 1
            while os.path.exists(folder):
                suffix += 1
                folder = os.path.join(self.failures_root, f"{base}-{suffix}")
            os.makedirs(folder, exist_ok=False)

            meta = {
                "time": time.strftime("%Y-%m-%d %H:%M:%S"),
                "platform": code,
                "platform_name": cfg.get("name") or code,
                "chat_url": cfg.get("chat_url") or "",
                "url": "",
                "query": query,
                "error_type": type(exc).__name__,
                "error": str(exc)[:2000],
                "phase": phase,
                "elapsed_seconds": round(time.time() - started, 2),
                "browser_version": "",
                "user_agent": "",
                "selector_counts": {},
                "ready_diag": dict(getattr(self, "_last_ready_diag", {}) or {}),
                "completion_source": getattr(self, "last_completion_source", ""),
                "stream_capture": getattr(self, "last_stream_summary", []),
            }
            try:
                meta["url"] = page.url
            except Exception:  # noqa: BLE001
                pass
            try:
                meta["user_agent"] = page.evaluate("() => navigator.userAgent") or ""
            except Exception:  # noqa: BLE001
                pass
            try:
                meta["browser_version"] = getattr(page.context.browser, "version", "") or ""
            except Exception:  # noqa: BLE001
                pass
            try:
                meta["selector_counts"] = self._selector_counts(page, sel)
            except Exception as err:  # noqa: BLE001
                meta["selector_counts"] = {"error": str(err)[:200]}
            try:
                with open(os.path.join(folder, "page.html"), "w", encoding="utf-8") as f:
                    f.write(page.content())
            except Exception as err:  # noqa: BLE001
                meta["html_error"] = str(err)[:200]
            try:
                body = page.inner_text("body", timeout=5000)
                with open(os.path.join(folder, "body.txt"), "w", encoding="utf-8") as f:
                    f.write(body[:300_000])
            except Exception as err:  # noqa: BLE001
                meta["body_error"] = str(err)[:200]
            with open(os.path.join(folder, "meta.json"), "w", encoding="utf-8") as f:
                json.dump(meta, f, ensure_ascii=False, indent=2)

            self.last_diagnostic = folder
            return folder
        except Exception as err:  # noqa: BLE001
            try:
                self.log(f"保存失败诊断包失败：{err}")
            except Exception:  # noqa: BLE001
                pass
            return ""

    def _harvest_links(self, page, sel: dict) -> list[str]:
        links: list[str] = []
        cite = (sel.get("cite") or "").strip()
        if cite:
            try:
                links += page.eval_on_selector_all(
                    cite, "els => els.map(e => e.href).filter(Boolean)"
                )
            except Exception:  # noqa: BLE001
                pass
        if sel.get("cite_expand"):
            links += self._expand_citations(page)
        out, seen = [], set()
        for url in links:
            key = url.split("#")[0]
            if key in seen:
                continue
            seen.add(key)
            out.append(url)
        return out[:200]

    @staticmethod
    def _valid_share_url(value: str, platform_code: str = "") -> str:
        return normalize_share_url(value, platform_code)

    @staticmethod
    def _share_url_from_text(text: str, platform_code: str = "") -> str:
        """从剪贴板等混合文本中提取第一条合法公开分享 URL。"""
        return first_share_url_from_text(text, platform_code)

    @staticmethod
    def _clipboard_text(page, timeout_ms: int = 1500) -> str:
        """读取剪贴板文本；必须带超时。

        headful Chrome 未授权剪贴板时会弹权限请求，``readText()`` 的 Promise 一直
        pending；Playwright 的 ``page.evaluate`` 本身没有超时，采集线程会永久卡死。
        JS 侧用 Promise.race 兜底，拿不到就当空字符串，分享链接退回弹窗/DOM 提取。
        """
        try:
            return str(page.evaluate(
                """async (timeout) => {
                    try {
                        if (!navigator.clipboard || !navigator.clipboard.readText) return "";
                        const read = Promise.resolve(navigator.clipboard.readText())
                            .then(v => (typeof v === "string" ? v : ""))
                            .catch(() => "");
                        return await Promise.race([
                            read,
                            new Promise(resolve => setTimeout(() => resolve(""), timeout)),
                        ]);
                    } catch (e) { return ""; }
                }""",
                int(timeout_ms),
            ) or "").strip()
        except Exception:  # noqa: BLE001
            return ""

    def _extract_share_url(self, page, sel: dict, target_url: str = "", platform_code: str = "") -> str:
        """统一分享链接抓取：网络接口优先，其次弹窗/剪贴板，最后公开会话地址。

        分享操作限定在本轮最后一条 assistant 回答容器内；失败时返回空字符串，
        不影响正文和信源入库，元数据写入 last_share_capture 供服务端统计。
        分享过程中触发验证码时：暂停采集等待真人验证，验证通过后重新执行一次
        分享链接获取（不重新发送问题）。
        """
        result = None
        for attempt in range(2):
            self._current_phase = "sharing"
            capturer = ShareUrlCapturer(
                page, platform_code, sel, target_url,
                log=self.log,
                captcha_check=lambda: self._captcha_hit(page),
                clipboard_read=lambda: self._clipboard_text(page),
                deadline_secs=float(sel.get("share_deadline_secs") or 30),
                diagnostics_dir=str(self.failures_root),
            )
            result = capturer.capture()
            if result.status == "captcha" and attempt == 0:
                # 分享阶段的中转：人工验证后重试一次分享，正文和来源保持已抓取结果。
                try:
                    self._check_captcha(page, "获取分享链接时", sel,
                                        phase="sharing")
                except CaptchaError:
                    self.last_share_capture = result.to_meta()
                    raise
                continue
            break
        self.last_share_capture = result.to_meta()
        if result.errors:
            self.log("分享链接抓取：" + "；".join(result.errors[:3]))
        return result.url

    @staticmethod
    def _close_share_overlay(page) -> None:
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass

    def _expand_citations(self, page) -> list[str]:
        """通用展开“N 篇资料 / N 个网页 / 来源”面板，只从面板提取链接。

        只点当前回答附近的入口，不点外链，不回退全页 a[href]；最多 200 条。
        """
        try:
            clicked = bool(page.evaluate(SOURCE_TOGGLE_JS))
        except Exception:  # noqa: BLE001
            clicked = False
        if not clicked:
            return []
        page.wait_for_timeout(1800)
        out: list[str] = []
        seen: set[str] = set()
        stale = 0
        for _ in range(3):
            try:
                links = page.evaluate(SOURCE_PANEL_LINKS_JS) or []
            except Exception:  # noqa: BLE001
                links = []
            new = 0
            for url in links:
                if not isinstance(url, str) or not url.startswith("http"):
                    continue
                key = url.split("#", 1)[0]
                if key in seen:
                    continue
                seen.add(key)
                out.append(url)
                new += 1
                if len(out) >= 200:
                    break
            if len(out) >= 200:
                break
            if not new:
                stale += 1
                if stale >= 2:
                    break
            else:
                stale = 0
            self._hover_source_items(page)
            try:
                page.evaluate(SOURCE_PANEL_SCROLL_JS)
            except Exception:  # noqa: BLE001
                pass
            page.wait_for_timeout(900)
        self._close_source_panel(page)
        return out[:200]

    @staticmethod
    def _hover_source_items(page) -> None:
        """逐项 hover 来源卡，触发懒渲染；最多 30 个/轮。"""
        selectors = (
            '[role="dialog"] [class*="link-title"], '
            '[class*="source-panel"] [class*="link"], '
            '[class*="source-list"] [class*="item"], '
            '[class*="reference"] [class*="link-title"], '
            '[class*="reference-item"], [class*="source-item"]'
        )
        try:
            items = page.locator(selectors)
            total = min(items.count(), 30)
            for i in range(total):
                try:
                    item = items.nth(i)
                    if item.is_visible():
                        item.hover(timeout=600)
                        page.wait_for_timeout(80)
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass

    @staticmethod
    def _close_source_panel(page) -> None:
        """尽力关闭来源面板，避免遮挡下一条操作。"""
        try:
            page.keyboard.press("Escape")
        except Exception:  # noqa: BLE001
            pass
        try:
            close = page.locator(
                '[role="dialog"] button[aria-label*="关闭"], '
                '[role="dialog"] [class*="close"]'
            )
            for i in range(min(close.count(), 3)):
                try:
                    if close.nth(i).is_visible():
                        close.nth(i).click(timeout=1000)
                        break
                except Exception:  # noqa: BLE001
                    continue
        except Exception:  # noqa: BLE001
            pass
