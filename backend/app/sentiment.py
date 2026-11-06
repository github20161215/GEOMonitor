# -*- coding: utf-8 -*-
"""品牌情感打标服务（品牌评价设置）。

流程：回答采集入库后，用品牌配置的大模型（OpenAI 兼容 chat/completions）
对回答中关于该品牌的评价上下文判定情感，写回 answer_records.sentiment，
同步更新品牌自身 mention 的 sentiment，供前台「口碑分布 / 舆论变化」展示。
2026-11-05 起模型同时返回判定理由（正负面情况），只补进目标提及「空」的 evidence，
不覆盖人工内容；accuracy_evidence（准确性情况）始终只由人工/MCP 写入。

设计要点：
- 判定失败/超时 → 保留原值（不动），绝不把错误结果写成 neutral
- 采集链路 hook 走后台线程，不阻塞采集主流程
- 后台设置页可手动「重新打标历史回答」（分批接口，前端循环到剩余为 0）
"""
import json
import logging
import re
import threading
import urllib.error
import urllib.request
from datetime import datetime, timedelta
from app.timeutil import now_cn

from . import models as m
from .database import SessionLocal

log = logging.getLogger(__name__)

SEN_KEYS = ("positive", "negative", "mixed", "neutral")

# 模型偶尔无视指令输出中文判定，做一层兼容映射
_ZH_MAP = {
    "正面": "positive", "积极": "positive", "好评": "positive", "推荐": "positive",
    "负面": "negative", "消极": "negative", "差评": "negative", "不推荐": "negative",
    "褒贬不一": "mixed", "混合": "mixed", "有利有弊": "mixed",
    "中性": "neutral", "客观": "neutral", "客观提及": "neutral",
}

_PROMPT_TMPL = (
    "你是品牌舆情分析助手。判断下面这段 AI 平台回答文本中，对目标品牌「{brand}」的评价倾向。\n"
    "{alias_line}"
    "{comp_line}"
    "判定标准：\n"
    "- positive：明确推荐、称赞，或把该品牌列为优势/首选方案\n"
    "- negative：明确批评、指出该品牌明显短板，或不推荐\n"
    "- mixed：既有明显优点又有明显缺点，或在不同场景下推荐态度分裂\n"
    "- neutral：仅客观提及、罗列参数/事实，无明确褒贬（拿不准时也选 neutral）\n"
    "同时给出判定理由 reason：只写正负面情况（对品牌的正面点/负面点，各附回答里的关键原话摘录，"
    "可标注程度高/中/低），不超过 120 字；不要在这里判断信息是否准确、不要对照外部资料纠错。\n"
    "只输出一个 JSON 对象，不要输出任何其他内容："
    "{{\"sentiment\": \"positive|negative|mixed|neutral\", \"reason\": \"判定理由\"}}\n"
    "注意：sentiment 字段的值必须是上面四个英文小写单词之一，禁止输出中文（如「正面」）。\n"
    "【回答文本】\n{text}"
)


def get_cfg(db, brand_id: str):
    return db.query(m.SentimentConfig).filter(m.SentimentConfig.brand_id == brand_id).first()


def _build_prompt(brand: m.Brand, competitors: list[str], text: str) -> str:
    alias = [x for x in (brand.alias or "").replace("，", ",").split(",") if x.strip()]
    alias_line = f"品牌别名：{'、'.join(alias)}\n" if alias else ""
    comp_line = f"同场竞品（不要评价它们，只评价目标品牌）：{'、'.join(competitors[:10])}\n" if competitors else ""
    return _PROMPT_TMPL.format(
        brand=brand.brand_name, alias_line=alias_line, comp_line=comp_line,
        text=(text or "").strip()[:3500],
    )


def _parse_sen(raw: str) -> str | None:
    """从模型输出里抠出 sentiment 值；支持英文枚举与常见中文表述，失败返回 None。"""
    if not raw:
        return None
    mt = re.search(r"\{[^{}]*\}", raw, re.S)
    if mt:
        try:
            v = str(json.loads(mt.group(0)).get("sentiment") or "").strip().lower()
            if v in SEN_KEYS:
                return v
            for zh, en in _ZH_MAP.items():
                if zh in v or zh in (mt.group(0)):
                    return en
        except Exception:  # noqa: BLE001
            pass
    low = raw.lower()
    for k in SEN_KEYS:
        if k in low:
            return k
    # 纯中文表述兜底：先长词后短词，避免「褒贬不一」被「不一」误吸
    for zh in ("褒贬不一", "有利有弊", "客观提及", "正面", "积极", "好评", "负面", "消极", "差评", "不推荐", "中性", "客观"):
        if zh in raw:
            return _ZH_MAP[zh]
    return None


def _parse_result(raw: str) -> tuple[str | None, str]:
    """从模型输出里抠出 sentiment 与 reason；sentiment 解析失败返回 (None, "")。

    优先用 JSON 里的 sentiment 字段（reason 里出现「负面」等词时不会被误判），
    解析不到再退回 _parse_sen 的宽松兜底。
    """
    reason = ""
    sen: str | None = None
    if raw:
        mt = re.search(r"\{[\s\S]*\}", raw)
        payload = None
        if mt:
            try:
                payload = json.loads(mt.group(0))
            except Exception:  # noqa: BLE001 - 非严格 JSON 时退回只取 sentiment
                payload = None
        if isinstance(payload, dict):
            v = str(payload.get("sentiment") or "").strip().lower()
            if v in SEN_KEYS:
                sen = v
            else:
                for zh, en in _ZH_MAP.items():
                    if zh in v:
                        sen = en
                        break
            r = payload.get("reason")
            if isinstance(r, (list, tuple)):
                r = "；".join(str(x) for x in r if x)
            elif isinstance(r, dict):
                r = "；".join(f"{k}：{v2}" for k, v2 in r.items())
            reason = str(r or "").strip()[:600]
    if sen is None:
        sen = _parse_sen(raw)
        if sen is None:
            reason = ""
    return sen, reason


def _chat(cfg: m.SentimentConfig, system: str, user: str) -> str:
    """OpenAI 兼容对话调用（独立于生文/采集凭据）。"""
    params = {k: v for k, v in (cfg.params or {}).items() if k != "timeout"}
    body = {
        "model": cfg.model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
    }
    body.update(params)
    req = urllib.request.Request(
        cfg.endpoint,
        data=json.dumps(body, ensure_ascii=False).encode("utf-8"),
        headers={"Content-Type": "application/json", "Authorization": f"Bearer {cfg.api_key}"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=int((cfg.params or {}).get("timeout") or 60)) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        raise RuntimeError(f"HTTP {exc.code}: {exc.read().decode('utf-8', 'ignore')[:200]}") from exc
    except urllib.error.URLError as exc:
        raise RuntimeError(f"网络错误: {exc.reason}") from exc
    if isinstance(data.get("error"), dict):
        raise RuntimeError(f"接口报错: {data['error'].get('message', '')[:200]}")
    choices = data.get("choices") or []
    if not choices:
        raise RuntimeError("接口返回为空（无 choices）")
    content = (choices[0].get("message") or {}).get("content", "")
    if isinstance(content, list):
        content = "\n".join(seg.get("text", "") for seg in content if isinstance(seg, dict))
    return (content or "").strip()


def label_record(db, brand: m.Brand, rec: m.AnswerRecord, cfg: m.SentimentConfig,
                 competitors: list[str] | None = None) -> tuple[str, str] | None:
    """对单条回答打标。成功返回 (情感值, 判定理由)；失败/配置不全返回 None（调用方保持原值）。
    注意：这里不检查 enabled（enabled 只在采集链路入口控制是否自动打标，手动重打标不要求启用）。"""
    if not (cfg and cfg.endpoint and cfg.api_key and cfg.model):
        return None
    if not (rec.answer_text or "").strip():
        return None
    if competitors is None:
        competitors = [
            c.name for c in db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
            if getattr(c, "name", None)
        ]
    prompt = _build_prompt(brand, competitors, rec.answer_text)
    try:
        raw = _chat(cfg, "你只输出 JSON。", prompt)
    except Exception as exc:  # noqa: BLE001
        log.warning("情感打标失败 answer=%s: %s", rec.id, exc)
        return None
    sen, reason = _parse_result(raw)
    if sen is None:
        log.warning("情感打标输出无法解析 answer=%s: %r", rec.id, raw[:120])
        return None
    return sen, reason


def _apply(db, rec: m.AnswerRecord, sen: str, reason: str = "",
           overwrite_evidence: bool = False) -> bool:
    """写入 rec.sentiment + 已判定标记 + 目标品牌 mention.sentiment；
    模型给出的判定理由默认只补进「空」的 evidence（正负面情况），不覆盖人工/知识库核对过的内容；
    传 overwrite_evidence=True 时用模型理由覆盖旧 evidence（仅手动重判显式要求时使用）。
    任何情况下都不写 accuracy_evidence（准确性情况只走人工/MCP）。返回情感是否有变化。"""
    changed = rec.sentiment != sen
    rec.sentiment = sen
    rec.sentiment_judged = True  # 只要模型判定过就置位（含判成中性的，避免下轮重复调接口）
    if changed:
        db.query(m.AnswerMention).filter(
            m.AnswerMention.answer_id == rec.id, m.AnswerMention.is_target.is_(True)
        ).update({"sentiment": sen}, synchronize_session=False)
    reason = (reason or "").strip()
    if reason:
        tgt = (db.query(m.AnswerMention)
               .filter(m.AnswerMention.answer_id == rec.id,
                       m.AnswerMention.is_target.is_(True))
               .first())
        if tgt is not None and (overwrite_evidence or not (tgt.evidence or "").strip()):
            tgt.evidence = reason[:2000]
    return changed


def label_answer_records(brand_id: str, answer_ids: list[str],
                         overwrite_evidence: bool = False) -> dict:
    """给一批新采集的回答打标（后台线程调用，自建会话）。
    overwrite_evidence 仅手动重判（MCP relabel）显式传入时才为 True。"""
    if not answer_ids:
        return {"processed": 0, "changed": 0, "failed": 0}
    db = SessionLocal()
    stats = {"processed": 0, "changed": 0, "failed": 0}
    try:
        cfg = get_cfg(db, brand_id)
        brand = db.get(m.Brand, brand_id)
        if not cfg or not (cfg.enabled and cfg.endpoint and cfg.api_key and cfg.model) or not brand:
            return stats
        for rid in answer_ids:
            rec = db.get(m.AnswerRecord, rid)
            if not rec:
                continue
            res = label_record(db, brand, rec, cfg)
            stats["processed"] += 1
            if res is None:
                stats["failed"] += 1
                continue
            sen, reason = res
            if _apply(db, rec, sen, reason, overwrite_evidence):
                stats["changed"] += 1
        db.commit()
        if stats["processed"]:
            log.info("品牌评价打标完成：brand=%s 处理=%s 变更=%s 失败=%s",
                     brand_id, stats["processed"], stats["changed"], stats["failed"])
    except Exception:  # noqa: BLE001
        db.rollback()
        log.exception("品牌评价打标线程异常 brand=%s", brand_id)
    finally:
        db.close()
    return stats


def label_records_async(brand_id: str, answer_ids: list[str]) -> None:
    """采集落库后异步打标：失败只记日志，绝不影响采集主流程。"""
    if not answer_ids:
        return
    threading.Thread(
        target=label_answer_records, args=(brand_id, answer_ids),
        name=f"sen-label-{brand_id[:8]}", daemon=True,
    ).start()


def relabel_batch(db, brand_id: str, scope: str = "neutral", days: int | None = None,
                  limit: int = 50, exclude: list[str] | None = None) -> dict:
    """批量重新打标历史回答（后台设置页手动触发，分批执行）。

    scope: "neutral" = 只处理未判定（neutral）的；"all" = 全部重判。
    exclude: 本轮已处理过的记录 id——判完仍是中性的记录依然命中筛选条件，
             必须显式排除，否则每批都重复捞同一批记录（前端负责累计传入）。
    返回 processed/changed/failed/remaining/ids，前端循环调用直到 remaining=0。
    """
    cfg = get_cfg(db, brand_id)
    brand = db.get(m.Brand, brand_id)
    if not brand:
        return {"error": "品牌不存在"}
    if not cfg:
        return {"error": "请先填写并保存打标模型配置"}
    missing = [name for name, ok in
               (("接口地址", cfg.endpoint), ("模型名", cfg.model), ("API Key", cfg.api_key)) if not ok]
    if missing:
        return {"error": f"打标模型配置不完整，缺少：{'、'.join(missing)}。请填写后点「保存」，再重试"}
    # 注意：手动补跑历史不要求 enabled（enabled 只控制采集后是否自动打标）

    q = db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id)
    if scope == "neutral":
        # 只捞「从未判定过」的：判过是中性的记录已置 sentiment_judged，不再重复调接口
        q = q.filter(
            m.AnswerRecord.sentiment_judged.is_(False),
            m.AnswerRecord.sentiment.is_(None) | (m.AnswerRecord.sentiment == "") |
            (m.AnswerRecord.sentiment == "neutral"),
        )
    if days and days > 0:
        q = q.filter(m.AnswerRecord.collected_at >= now_cn() - timedelta(days=days))
    if exclude:
        q = q.filter(~m.AnswerRecord.id.in_(exclude))
    total = q.count()
    recs = q.order_by(m.AnswerRecord.collected_at.desc(), m.AnswerRecord.id.desc()).limit(max(1, min(limit, 100))).all()
    if not recs:
        return {"processed": 0, "changed": 0, "failed": 0, "remaining": 0, "total": total}

    competitors = [
        c.name for c in db.query(m.Competitor).filter(m.Competitor.brand_id == brand_id).all()
        if getattr(c, "name", None)
    ]
    stats = {"processed": 0, "changed": 0, "failed": 0}
    for rec in recs:
        res = label_record(db, brand, rec, cfg, competitors)
        stats["processed"] += 1
        if res is None:
            stats["failed"] += 1
            continue
        sen, reason = res
        if _apply(db, rec, sen, reason):
            stats["changed"] += 1
    db.commit()
    remaining = max(0, total - stats["processed"])
    return {**stats, "remaining": remaining, "total": total, "ids": [r.id for r in recs]}
