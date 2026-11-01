"""采集失败分类：把各通道抛出的异常归一成有限的失败类型。

为什么需要（tasks.md §9.20 的教训）
--------------------------------
豆包的实际失败主要是「语义验证 / 登录失效 / 选择器漂移」——这些都不是换隐身引擎能解决的。
先按类型统计（stats.errors_by_type），才能判断瓶颈到底在哪一层：
  - captcha / login_expired 多   → 账号/IP/频率问题，换引擎没用
  - selector 多                  → 页面改版，补选择器
  - timeout / network 多         → 网络/代理问题
  - http_auth / http_403 多      → 配置或鉴权问题

处置规则
--------
HARD_STOP 类（captcha / login_expired）出现时：**停止该平台本轮采集 + 落 Issue 告警**，
多平台任务应踢掉该平台并继续其它平台；绝不盲目重试——重试只会加重风控、加速账号报废。
"""

from __future__ import annotations

import re

from app.timeutil import now_cn

# 分类 code（顺序即匹配优先级：先具体后宽泛）
CATEGORIES = (
    "captcha", "login_expired", "http_403", "http_auth", "http_5xx",
    "quota", "selector", "timeout", "network", "empty", "unknown",
)

LABELS = {
    "captcha": "风控/验证码",
    "login_expired": "登录态失效",
    "http_403": "HTTP 403",
    "http_auth": "HTTP 鉴权失败",
    "http_5xx": "HTTP 服务端错误",
    "quota": "账号额度不足",
    "selector": "选择器/页面结构",
    "timeout": "超时",
    "network": "网络/代理",
    "empty": "返回为空",
    "unknown": "未知",
}

# 出现即停止本轮采集、等人工介入的类型
HARD_STOP = ("captcha", "login_expired", "quota")

# 注意顺序：captcha/login 最优先（风控文案里常带"超时/等待"字样，宽泛规则放后面）；
# selector 先于 timeout（"Timeout 30000ms exceeded waiting for locator" 应归为选择器问题）
_RULES: tuple[tuple[str, re.Pattern], ...] = (
    ("captcha", re.compile(
        r"风控|滑块|验证码|安全验证|语义推理|请完成.{0,8}验证|通过验证|"
        r"captcha|recaptcha|turnstile|verifycenter|geetest|nocaptcha", re.I)),
    ("login_expired", re.compile(
        r"登录态已失效|未登录|请先登录|扫码|二维码|重新登录|"
        r"login (state )?(expired|invalid)|not logged in", re.I)),
    ("http_403", re.compile(r"HTTP 403|403 Forbidden", re.I)),
    ("http_auth", re.compile(r"HTTP 40[12]|invalid api key|unauthorized|authentication", re.I)),
    ("http_5xx", re.compile(r"HTTP 5\d\d")),
    ("quota", re.compile(
        r"额度紧张|额度不足|余额不足|额度已用完|免费额度已用完|今日额度已用完|"
        r"账户余额不足|服务额度已用尽|开通豆包订阅|quota exceeded|insufficient credit",
        re.I)),
    ("selector", re.compile(
        r"选择器|未找到输入框|未抓到回答正文|waiting for|locator|selector|element not found", re.I)),
    ("timeout", re.compile(r"超时|timeout|timed out", re.I)),
    ("network", re.compile(r"网络错误|连接|getaddrinfo|ERR_|SSL|proxy|代理|DNS", re.I)),
    ("empty", re.compile(r"返回为空|empty response", re.I)),
)


def classify(exc: BaseException | str) -> str:
    """把异常/错误消息归入失败类型；匹配不到归 unknown。"""
    msg = str(exc)
    for code, pat in _RULES:
        if pat.search(msg):
            return code
    return "unknown"


def record_issue(db, brand, platform: str, code: str, detail: str = "") -> None:
    """HARD_STOP 类失败落一条 Issue（管理台「问题」可见），不抛异常。"""
    if code not in HARD_STOP:
        return
    import uuid
    from datetime import datetime

    from . import models as m

    impact = (
        "本批已跳过该平台；请充值、切换账号或使用 AI 接口兜底后重试"
        if code == "quota"
        else "本轮采集已中止（未盲目重试）；请处理风控/登录态后重新触发采集"
    )
    iid = f"iss{int(now_cn().timestamp() * 1000)}{uuid.uuid4().int % 10000:04d}"[:32]
    db.add(m.Issue(
        id=iid,
        brand_id=brand.id if brand else "",
        title=f"采集受阻：{platform} {LABELS.get(code, code)}（需人工介入）",
        severity="critical",
        issue_type="collection",
        impact=impact,
        evidence=[{"platform": platform, "category": code, "detail": (detail or "")[:500]}],
    ))
