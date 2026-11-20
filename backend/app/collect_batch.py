"""分配采集批次公共逻辑（桌面回传 / Helper 回传共用）。

2026-11-11：从 routers/collect_share.py 抽出，避免 Helper 分享回传再复制一套
「平台结果 → 提问结果 → 批次完成」的判定规则。
"""
from __future__ import annotations

from urllib.parse import urlparse

from sqlalchemy.orm import Session

from . import collector
from . import failures as failures_svc
from . import models as m
from .timeutil import now_cn

ACTIVE_BATCH_STATUSES = ("assigned", "running", "incomplete", "failed")


def required_platforms(db: Session, brand_id: str, prompt_ids: list[str]) -> list[dict]:
    """批次实际会采集的平台：各提问勾选 > 品牌默认 collect_platforms > 品牌启用平台。"""
    prompts = db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids or [])).all()
    codes: list[str] = []
    for p in prompts:
        for x in (p.platforms or []):
            if x and x not in codes:
                codes.append(x)
    if not codes:
        brand = db.get(m.Brand, brand_id)
        for x in (getattr(brand, "collect_platforms", None) or []):
            if x and x not in codes:
                codes.append(x)
    if not codes:
        for c in (db.query(m.BrandPlatformConfig)
                  .filter(m.BrandPlatformConfig.brand_id == brand_id,
                          m.BrandPlatformConfig.enabled.is_(True))
                  .all()):
            if c.platform_code not in codes:
                codes.append(c.platform_code)

    platform_rows = db.query(m.Platform).filter(m.Platform.code.in_(codes or ["-"])).all()
    cfg_rows = db.query(m.BrandPlatformConfig).filter(
        m.BrandPlatformConfig.brand_id == brand_id,
        m.BrandPlatformConfig.platform_code.in_(codes or ["-"]),
    ).all()
    enabled_codes = {p.code for p in platform_rows if p.enabled}
    disabled_codes = {c.platform_code for c in cfg_rows if not c.enabled}
    codes = [c for c in codes if c in enabled_codes and c not in disabled_codes]
    names = {p.code: p.name for p in platform_rows}
    cfgs = {c.platform_code: (c.execution_config or {}) for c in cfg_rows}
    # 搜索结果页平台没有「对话页」概念，用固定入口占位；旧服务端/旧配置
    # 即使没填 chat_url 也能进入采集流程。
    default_chat_urls = {
        "baidu_ai": "https://www.baidu.com/s?ie=utf-8&wd=百度AI",
    }
    return [
        {"code": code, "name": names.get(code, code),
         "chat_url": (cfgs.get(code) or {}).get("chat_url", "")
                     or default_chat_urls.get(code, "")}
        for code in codes
    ]


def reconcile_batch_completion(
    db: Session, share: m.CollectShare, batch: m.CollectShareBatch,
    *, required_fn=None,
) -> bool:
    """按当前启用平台范围重新结算未完成批次。

    平台从品牌/提问配置中移除后，不应继续因为该平台的历史失败而锁住 query。
    required_fn 仅用于兼容既有调用方/测试的可见平台注入。
    """
    if not batch or batch.status not in ACTIVE_BATCH_STATUSES:
        return False
    from .collector import successful_platforms, resolve_prompt_platforms

    brand = db.get(m.Brand, share.brand_id)
    prompt_ids = list(batch.prompt_ids or [])
    prompts = {
        p.id: p
        for p in db.query(m.Prompt).filter(m.Prompt.id.in_(prompt_ids or ["-"])).all()
    }
    visible_rows = (required_fn() if required_fn is not None
                    else required_platforms(db, share.brand_id, prompt_ids))
    visible = {p["code"] for p in visible_rows}
    # 只认本批次创建之后产生的成功回答：历史采集不算完成
    done_map = successful_platforms(db, share.brand_id, prompt_ids,
                                    since=getattr(batch, "created_at", None))
    results = dict(batch.prompt_results or {})
    changed = False
    for pid in prompt_ids:
        prompt = prompts.get(pid)
        if not prompt or not brand:
            continue
        allowed = [
            code for code in resolve_prompt_platforms(db, brand, prompt)
            if code in visible
        ]
        if allowed and set(allowed) <= done_map.get(pid, set()):
            if results.get(pid) != "success":
                results[pid] = "success"
                changed = True
    if changed:
        batch.prompt_results = results
    if prompt_ids and all(results.get(pid) == "success" for pid in prompt_ids):
        batch.status = "done"
        batch.done_at = now_cn()
        batch.log = (batch.log or [])[-200:] + [
            f"[{now_cn().strftime('%H:%M:%S')}] "
            "按当前启用平台重新结算：所有 query 均已成功，分配数据已释放"
        ]
        changed = True
    return changed


def should_replace_citations(extracted_count: int, stored_count: int) -> bool:
    """分享页信源增量升级：只有新提取数量更多时才整体替换旧信源。

    提取失败（0 条）时绝不能清空数据库里已有的信源。
    """
    return int(extracted_count or 0) > int(stored_count or 0)


def citations_from_items(items: list, chat_url: str,
                         platform_code: str = "") -> list:
    """把分享页提取的信源（{url,title} 或纯 URL）归一成 Citation。

    平台自身域名不算引用信源；按完整 URL 去重，同域名下的不同文章全部保留；
    有标题时保留标题（分享页接口/DOM 通常能给出真实标题）。
    """
    own = (urlparse(chat_url or "").hostname or "").lower()
    seen: set[str] = set()
    out = []
    for item in (items or [])[:400]:
        if isinstance(item, dict):
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
        else:
            url = str(item or "").strip()
            title = ""
        key, host = collector.normalize_citation_url(
            url, own_host=own, platform_code=platform_code)
        if not key or key in seen:
            continue
        seen.add(key)
        if not title or title.startswith(("http://", "https://")):
            title = host
        out.append(collector.Citation(
            domain=host, url=key, title=title[:500]))
        if len(out) >= collector.MAX_CITATIONS:
            break
    return out


def citations_from_links(links: list[str], chat_url: str,
                         platform_code: str = "") -> list:
    """把回传的外链归一成 Citation；平台自身域名不算引用信源。

    按完整 URL 去重，同域名下的不同文章全部保留；最多 200 条。
    """
    return citations_from_items(links, chat_url, platform_code)


def sync_prompt_platform_results(
    db: Session,
    batch: m.CollectShareBatch,
    prompt_id: str,
    *,
    reported_statuses: dict[str, dict],
    allowed: set[str],
    successes: set[str],
    failures: list[tuple[str, str, str]],
    not_applicable: set[str] | None = None,
    log_line: str = "",
) -> str:
    """把一次回传的平台结果写入批次，并返回该提问的汇总状态。

    与桌面端 desktop_result 共用同一套判定：
    - 任一平台 failed → 提问 failed；
    - 只有 skipped → skipped；
    - 扣除 not_applicable（如百度AI+ 该 query 无 AI 总结）后，
      allowed 全部 success → success；
    - 所有目标平台都 not_applicable（没有可采内容）→ success，避免批次永远卡住；
    - 其余 → failed（保证未回传的平台不会误判完成）。
    """
    na = set(not_applicable or ())
    effective = set(allowed) - na
    if any(kind == "failed" for _, kind, _ in failures):
        prompt_status = "failed"
    elif failures:
        prompt_status = "skipped"
    elif effective and effective <= successes:
        prompt_status = "success"
    elif not effective and na:
        prompt_status = "success"
    else:
        prompt_status = "failed"

    results = dict(batch.prompt_results or {})
    results[prompt_id] = prompt_status
    batch.prompt_results = results

    platform_results = dict(batch.platform_results or {})
    prompt_platforms = dict(platform_results.get(prompt_id) or {})
    prompt_platforms.update(reported_statuses)
    platform_results[prompt_id] = prompt_platforms
    batch.platform_results = platform_results

    if log_line:
        batch.log = (batch.log or [])[-200:] + [log_line]

    if failures:
        prompt = db.get(m.Prompt, prompt_id)
        brand = db.get(m.Brand, prompt.brand_id) if prompt else None
        if brand:
            for code, _kind, err in failures:
                cat = failures_svc.classify(err)
                if cat in failures_svc.HARD_STOP:
                    failures_svc.record_issue(db, brand, code, cat, err)
    return prompt_status
