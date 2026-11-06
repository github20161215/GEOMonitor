"""AI 采集规则：管理员 × 通用平台覆盖参数（一份参数对所有平台生效，采集时按「分配采集分享创建人」应用）。"""
from . import models as m

UNIVERSAL_CODE = "*"

# 「AI 采集规则」全局规则说明（后台只读弹窗与 MCP 查询接口共用一份文案）
GLOBAL_RULES = [
    {"title": "采集通道", "desc": "仅浏览器拟人化采集：开始前须按指纹逐平台配置登录态（服务器弹出有头浏览器扫码登录），各指纹登录信息互不干扰；批次完成后数据从分享页消失。"},
    {"title": "分配采集", "desc": "一条分享链接打开后自动分配 3 条提问采集；上一个分配采集未全部完成前，不能创建新分配。"},
    {"title": "当天跳过", "desc": "同一提问当天已有成功采集的回答即跳过，不再重复采集。"},
    {"title": "隔天解锁", "desc": "分享链接隔天不再锁定：昨天创建的分享只要没有进行中的采集批次，即可创建新分配。"},
    {"title": "完成判定", "desc": "发送后至少等待 min_wait 秒，正文长度连续 stable_secs 秒不变且字数 ≥ min_answer_chars 才认为渲染完成（防止抓到「思考中」的半截回答）。配置了平台完成接口（stream_urls）的通道以流结束为准，等待参数仅作兜底。"},
    {"title": "坏数据标红", "desc": "正文 <60 字、或去掉「搜索/筛选/参考」等引导行后 <50 字，判定为「疑似抓取不完整」：列表/详情标红，并自动放行「重新抓取正文」覆盖。"},
    {"title": "情感打标", "desc": "采集、补填、改文、MCP 更新等所有入库链路都会自动触发 AI 情感判定（judged 标记），无需人工操作。"},
]


def rules_for(db, admin_id) -> dict:
    """返回 {platform_code: CollectRuleConfig}；admin_id 为 0 时返回空。"""
    try:
        aid = int(admin_id or 0)
    except (TypeError, ValueError):
        aid = 0
    if not aid:
        return {}
    rows = (db.query(m.CollectRuleConfig)
            .filter(m.CollectRuleConfig.owner_admin_id == aid)
            .all())
    return {r.platform_code: r for r in rows}


def universal_rule(db, admin_id):
    """取管理员通用平台规则（platform_code='*'）；无则返回 None。"""
    return rules_for(db, admin_id).get(UNIVERSAL_CODE)


def apply_rule_selectors(db, admin_id, platform_code: str, selectors: dict) -> dict:
    """把管理员规则覆盖进 selectors（数值 0 = 不覆盖，保留平台默认）。
    规则为「通用平台」维度：优先精确匹配平台，其次通用规则（'*'）。"""
    rmap = rules_for(db, admin_id)
    r = rmap.get(platform_code) or rmap.get(UNIVERSAL_CODE)
    if not r:
        return selectors
    out = dict(selectors)
    if r.min_wait_secs:
        out["min_wait_secs"] = float(r.min_wait_secs)
    if r.stable_secs:
        out["stable_secs"] = float(r.stable_secs)
    if r.min_answer_chars:
        out["min_answer_chars"] = int(r.min_answer_chars)
    return out


def skip_disabled_all(db, admin_id) -> bool:
    """通用规则关闭「当天已采则跳过」时返回 True（对所有平台生效）。"""
    r = universal_rule(db, admin_id)
    return bool(r and r.skip_today is False)


def rule_admin_id(db, username) -> int:
    """分享创建人 username → 管理员 id；找不到返回 0。"""
    u = (username or "").strip()
    if not u:
        return 0
    a = db.query(m.AdminUser).filter(m.AdminUser.username == u).first()
    return int(a.id) if a else 0
