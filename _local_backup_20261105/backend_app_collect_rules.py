"""AI 抓取规则：管理员 × 通用平台覆盖参数（一份参数对所有平台生效，采集时按「分配采集分享创建人」应用）。"""
from . import models as m

UNIVERSAL_CODE = "*"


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
