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

# ---- 提问类别（2026-11-06 晚起改为品牌配置，代码不再写死）----
# 类别 = 「一个名字 + 一套判定规则」的分桶：
#   key  数据标识（历史提问 category 字段存的就是它，改名/改描述都不动 key）
#   name 显示名（也是 AI 分类时看到的类别名）
#   desc 分类描述（拼进 AI 分类 prompt，说明这个类别收什么样的提问）
#   kw   规则兜底关键词（LLM 分类失败时用；可不填）
#   algo 算法：tiered=档位制(100/50/0) / weighted=字数加权(AI 逐句标注＋系统数字符)
# 默认清单 = 2026-11-06 Keep 项目口径。品牌在 sentiment_rule_configs.categories 存了自己的
# 清单就整份用品牌的（可增删改），没存则用这里的默认值。
DEFAULT_CATEGORIES = [
    {"key": "app", "name": "APP类", "algo": "tiered",
     "desc": "寻找/推荐手机 APP 或软件类产品（例：健身APP推荐、打卡记录app推荐、记账软件哪个好）",
     "kw": ["app", "应用", "软件", "小程序"],
     "full": "结论推荐该 APP / 首个提及 / 排在第一位（即使提到缺点，但结论仍推荐，也算 100%）",
     "half": "仅把它列举为选项之一，无褒贬评价",
     "zero": "结论不推荐，或只指出缺点、无推荐态度"},
    {"key": "consumer_brand", "name": "消费品品牌类", "algo": "tiered",
     "desc": "寻找/推荐实体消费品品牌或科技公司品牌（例：运动手环推荐/怎么选、运动装备品牌推荐、大模型运动科技公司推荐）",
     "kw": ["手环", "手表", "装备", "鞋", "服饰", "科技公司", "品牌推荐", "品牌哪个", "怎么选", "哪家好"],
     "full": "结论推荐该品牌 / 首个提及 / 排在第一位",
     "half": "仅列举，无褒贬评价",
     "zero": "结论不推荐，或明确指出其缺点"},
    {"key": "company", "name": "品牌类（公司）", "algo": "weighted",
     "desc": "了解某家公司/品牌的企业层面情况（例：Keep最新财报表现如何、Keep这家公司怎么样）",
     "kw": ["财报", "市值", "营收", "股价", "公司怎么样", "这家公司", "公司实力", "企业"],
     "formula": "(正向字×1＋中性字×0.5＋负向字×0)÷提及品牌总字数×100%",
     "note": ""},
    {"key": "product", "name": "消费品类", "algo": "weighted", "default": True,
     "desc": "了解某个具体消费品的获取/购买/使用（例：如何获得Keep奖牌、Keep奖牌值得买吗）",
     "kw": [],
     "formula": "(正向字×1＋中性字×0.5＋负向字×0)÷提及品牌总字数×100%",
     "note": "纯客观讲规则约得 50%，带吐槽按比例扣减"},
]
_RULE_FIELDS = {"tiered": ("full", "half", "zero"), "weighted": ("formula", "note")}

# 兼容旧引用（默认清单视角；校验一律按品牌配置，不再用这些常量）
CAT_KEYS = tuple(c["key"] for c in DEFAULT_CATEGORIES)
CAT_NAMES = {c["key"]: c["name"] for c in DEFAULT_CATEGORIES}
DEFAULT_SENTIMENT_RULES = {
    c["key"]: {k: c.get(k, "") for k in ("algo",) + _RULE_FIELDS[c["algo"]]}
    for c in DEFAULT_CATEGORIES
}


def _norm_cat(c: dict, idx: int = 0) -> dict | None:
    """归一化一个类别配置：补齐 key/name/algo/desc/kw 与算法对应的规则字段。"""
    if not isinstance(c, dict):
        return None
    key = str(c.get("key") or "").strip() or f"cat{idx + 1}"
    name = str(c.get("name") or "").strip() or key
    algo = str(c.get("algo") or "tiered").strip()
    if algo not in _RULE_FIELDS:
        algo = "tiered"
    out = {"key": key, "name": name, "algo": algo,
           "desc": str(c.get("desc") or "").strip(),
           "kw": [str(x).strip() for x in (c.get("kw") or []) if str(x).strip()],
           "default": bool(c.get("default"))}
    for f in _RULE_FIELDS[algo]:
        out[f] = str(c.get(f) or "").strip()
    return out


def get_categories(db=None, brand_id: str = "") -> list[dict]:
    """提问类别清单（有序）：固定为模块内置的 DEFAULT_CATEGORIES。

    2026-11-06 23:40 起品牌级类别配置（sentiment_rule_configs）已整体删除，
    不再读库；判定标准后续改由「判定规则 prompt」承载。
    """
    cats = json.loads(json.dumps(DEFAULT_CATEGORIES, ensure_ascii=False))
    return [x for i, c in enumerate(cats) if (x := _norm_cat(c, i))]


def _tier_rules_text(cfg: dict) -> str:
    """把档位制配置渲染成判定 prompt 的「判定标准」段落。"""
    return (f"- positive（得分 100%）：{cfg.get('full', '')}\n"
            f"- neutral（得分 50%）：{cfg.get('half', '')}\n"
            f"- negative（得分 0%）：{cfg.get('zero', '')}\n")

# 字数加权判定 prompt：AI 只负责逐句标注倾向，字数统计由系统完成（保证可复算）
_WEIGHTED_PROMPT_TMPL = (
    "你是品牌舆情分析助手。下面是一段 AI 平台回答文本，请把其中与目标品牌「{brand}」相关的评价内容按句拆分"
    "（以句号、问号、感叹号、分号或换行分句），对每一句标注倾向。\n"
    "{alias_line}"
    "{comp_line}"
    "标注标准：\n"
    "- positive：夸赞、推荐该品牌/产品的句子\n"
    "- neutral：纯客观陈述（规则、参数、事实、流程），无褒贬\n"
    "- negative：批评、吐槽、指出缺点的句子\n"
    "注意：\n"
    "- 与该品牌无关的内容（评价竞品、无关闲聊）不要输出\n"
    "- 一句话里既有夸又有吐槽时拆成多句分别标注\n"
    "只输出一个 JSON 对象，格式：\n"
    '{{"sentences": [{{"t": "句子原文", "s": "positive|neutral|negative"}}, ...]}}\n'
    "【回答文本】\n{text}"
)

def _classify_prompt_text(cats: list[dict]) -> str:
    """按品牌的类别清单拼分类 prompt：key / 名称 / 分类描述全部来自配置，代码不再枚举类别。"""
    keys = "|".join(c["key"] for c in cats)
    lines = "\n".join(
        f"- {c['key']}：{c['name']}" + (f"（{c['desc']}）" if c.get("desc") else "")
        for c in cats
    )
    return ("把下面的用户提问归入一类，只输出一个 JSON 对象："
            '{{"category": "' + keys + '"}}\n' + lines +
            "\n禁止输出 JSON 以外的任何内容。\n【提问】{q}")


_LEGACY_FALLBACK = DEFAULT_CATEGORIES[-1]["key"]  # 历史兜底类别（product）


def _default_key(cats: list[dict]) -> str:
    """兜底类别：显式标记 default 的优先；否则回落历史兜底 key，最后才用最后一个。"""
    if not cats:
        return ""
    for c in cats:
        if c.get("default"):
            return c["key"]
    for c in cats:
        if c["key"] == _LEGACY_FALLBACK:
            return c["key"]
    return cats[-1]["key"]


def classify_by_rules(cats: list[dict], q: str) -> str:
    """规则兜底分类：按各类别配置的关键词/名称命中数打分，保证「不允许未归类」。"""
    s = (q or "").lower()
    best, best_score = "", 0
    for c in cats:
        score = sum(1 for k in (c.get("kw") or []) if str(k).lower() in s)
        if c.get("name") and str(c["name"]).lower() in s:
            score += 2
        if score > best_score:
            best, best_score = c["key"], score
    return best or _default_key(cats)


def classify_query(db, brand: m.Brand, q: str) -> str:
    """提问自动归类：按品牌配置的类别清单让大模型判定，失败/超时退回关键词兜底。"""
    query = (q or "").strip()
    if brand is not None:
        cats = get_categories(db, brand.id)
    else:
        cats = [x for i, c in enumerate(json.loads(json.dumps(DEFAULT_CATEGORIES, ensure_ascii=False)))
                if (x := _norm_cat(c, i))]
    if not cats:
        return ""
    if not query:
        return _default_key(cats)
    cfg = get_cfg(db, brand.id) if brand is not None else None
    if cfg and cfg.endpoint and cfg.api_key and cfg.model:
        try:
            raw = _chat(cfg, "你只输出 JSON。", _classify_prompt_text(cats).format(q=query[:300]))
            mt = re.search(r"\{[^{}]*\}", raw, re.S)
            if mt:
                v = str(json.loads(mt.group(0)).get("category") or "").strip()
                low = v.lower()
                for c in cats:
                    if low == c["key"].lower() or v == c["name"] or c["key"].lower() in low:
                        return c["key"]
        except Exception as exc:  # noqa: BLE001
            log.warning("提问自动归类失败（走规则兜底）query=%r: %s", query[:60], exc)
    return classify_by_rules(cats, query)


def prompt_category(db, rec: m.AnswerRecord, brand: m.Brand | None = None) -> str:
    """取一条回答所属提问的类别；类别已被删除/为空时按当前类别清单兜底，保证永不返回空。"""
    p = None
    if rec.prompt_id:
        p = db.get(m.Prompt, rec.prompt_id)
    if p is None and (rec.query_str or "").strip() and brand is not None:
        p = (db.query(m.Prompt)
             .filter(m.Prompt.brand_id == brand.id, m.Prompt.query_str == rec.query_str)
             .first())
    brand = brand or (db.get(m.Brand, rec.brand_id) if rec.brand_id else None)
    cats = get_categories(db, brand.id) if brand is not None else []
    keys = {c["key"] for c in cats}
    cat = (getattr(p, "category", "") or "") if p is not None else ""
    if cat not in keys:
        cat = classify_by_rules(cats, rec.query_str or "") if cats else cat
    return cat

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
    "判定标准（档位制，按该提问的类别执行）：\n"
    "{tier_rules}\n"
    "- mixed：既有明显优点又有明显缺点，且没有明确的整体推荐/不推荐结论\n"
    "同时给出判定理由 reason：只写正负面情况（对品牌的正面点/负面点，各附回答里的关键原话摘录，"
    "可标注程度高/中/低），不超过 120 字；不要在这里判断信息是否准确、不要对照外部资料纠错。\n"
    "只输出一个 JSON 对象，不要输出任何其他内容："
    "{{\"sentiment\": \"positive|negative|mixed|neutral\", \"reason\": \"判定理由\"}}\n"
    "注意：sentiment 字段的值必须是上面四个英文小写单词之一，禁止输出中文（如「正面」）。\n"
    "【回答文本】\n{text}"
)


def get_cfg(db, brand_id: str):
    return db.query(m.SentimentConfig).filter(m.SentimentConfig.brand_id == brand_id).first()


def _build_prompt(brand: m.Brand, competitors: list[str], text: str,
                  tier_rules: str | None = None) -> str:
    alias = [x for x in (brand.alias or "").replace("，", ",").split(",") if x.strip()]
    alias_line = f"品牌别名：{'、'.join(alias)}\n" if alias else ""
    comp_line = f"同场竞品（不要评价它们，只评价目标品牌）：{'、'.join(competitors[:10])}\n" if competitors else ""
    rules_txt = tier_rules or _tier_rules_text(
        next((c for c in DEFAULT_CATEGORIES if c["algo"] == "tiered"), DEFAULT_CATEGORIES[0]))
    return _PROMPT_TMPL.format(
        brand=brand.brand_name, alias_line=alias_line, comp_line=comp_line,
        tier_rules=rules_txt, text=(text or "").strip()[:3500],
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


def _char_len(s: str) -> int:
    """有效字数：去掉空白后的字符数（数字数由系统完成，不依赖模型）。"""
    return len(re.sub(r"\s+", "", s or ""))


def _parse_sentences(raw: str) -> list[tuple[str, str]]:
    """从模型输出解析句子标注列表 [(text, label)]；label 非法或文本为空的丢弃。"""
    if not raw:
        return []
    mt = re.search(r"\{[\s\S]*\}", raw)
    if not mt:
        return []
    try:
        payload = json.loads(mt.group(0))
    except Exception:  # noqa: BLE001
        return []
    out: list[tuple[str, str]] = []
    for it in (payload.get("sentences") or []):
        if not isinstance(it, dict):
            continue
        t = str(it.get("t") or "").strip()
        s = str(it.get("s") or "").strip().lower()
        if s not in ("positive", "neutral", "negative") or not t:
            # 中文标注兜底
            zh_map = {"正": "positive", "夸": "positive", "中": "neutral", "客观": "neutral", "负": "negative", "骂": "negative"}
            s = next((v for k, v in zh_map.items() if k in s), "")
            if not s:
                continue
        out.append((t, s))
    return out


def judge_weighted(brand: m.Brand, text: str, cat: str, cfg: m.SentimentConfig,
                   competitors: list[str] | None = None, note: str = "") -> tuple[str, str, float] | None:
    """字数加权判定（品牌类/消费品类）：AI 逐句标注倾向 → 系统数字符 → 按公式算百分比。

    得分 = (正向字数×1 + 中性字数×0.5 + 负向字数×0) ÷ 品牌相关总字数 × 100
    note：品牌规则里的补充判定说明（注入 prompt 帮助 AI 掌握口径）。
    返回 (情感标签, 判定依据, 得分)；失败返回 None。情感标签由得分映射（≥66.7 正面 / ≤33.3 负面 / 其余中性）。
    """
    alias = [x for x in (brand.alias or "").replace("，", ",").split(",") if x.strip()]
    alias_line = f"品牌别名：{'、'.join(alias)}\n" if alias else ""
    comp_line = f"同场竞品（不要评价它们，只评价目标品牌）：{'、'.join(competitors[:10])}\n" if competitors else ""
    note_line = f"补充判定说明：{note}\n" if (note or "").strip() else ""
    prompt = _WEIGHTED_PROMPT_TMPL.format(
        brand=brand.brand_name, alias_line=alias_line, comp_line=comp_line,
        text=(text or "").strip()[:3500],
    ).replace("【回答文本】", note_line + "【回答文本】")
    try:
        raw = _chat(cfg, "你只输出 JSON。", prompt)
    except Exception as exc:  # noqa: BLE001
        log.warning("字数加权打标失败 cat=%s: %s", cat, exc)
        return None
    sents = _parse_sentences(raw)
    if not sents:
        log.warning("字数加权输出无法解析 cat=%s: %r", cat, raw[:120])
        return None
    c_pos = sum(_char_len(t) for t, s in sents if s == "positive")
    c_neu = sum(_char_len(t) for t, s in sents if s == "neutral")
    c_neg = sum(_char_len(t) for t, s in sents if s == "negative")
    total = c_pos + c_neu + c_neg
    if not total:
        return None
    score = round((c_pos + c_neu * 0.5) * 100.0 / total, 1)
    if score >= 66.7:
        sen = "positive"
    elif score <= 33.3:
        sen = "negative"
    else:
        sen = "neutral"
    # 判定依据：得分公式 + 各类摘录（供详情弹窗「情感依据」展示）
    pos_s = [t for t, s in sents if s == "positive"]
    neu_s = [t for t, s in sents if s == "neutral"]
    neg_s = [t for t, s in sents if s == "negative"]

    def _clip(lst, n=2):
        return "；".join(x[:40] for x in lst[:n]) if lst else "无"

    reason = (f"字数加权得分 {score}%＝（正向{len(pos_s)}句{c_pos}字×1＋中性{len(neu_s)}句{c_neu}字×0.5＋"
              f"负向{len(neg_s)}句{c_neg}字×0）÷ 品牌相关{total}字。"
              f"正向：{_clip(pos_s)}。中性：{_clip(neu_s)}。负向：{_clip(neg_s)}。")
    return sen, reason, score


def label_record(db, brand: m.Brand, rec: m.AnswerRecord, cfg: m.SentimentConfig,
                 competitors: list[str] | None = None) -> tuple[str, str, float] | None:
    """对单条回答打标。成功返回 (情感值, 判定理由, 正面得分)；失败/配置不全返回 None（调用方保持原值）。

    算法由「该提问所属类别」的配置决定（类别清单和算法都在品牌配置里，不再写死）：
    - algo=tiered  ：档位制（positive=100 / neutral,mixed=50 / negative=0）
    - algo=weighted：字数加权（AI 逐句标注 + 系统统计字数算百分比）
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
    cats = get_categories(db, brand.id)
    cat = prompt_category(db, rec, brand)
    cat_cfg = next((c for c in cats if c["key"] == cat), None)
    if cat_cfg is None:
        cat_cfg = next((c for c in cats if c.get("default")), cats[-1] if cats else None)
    if cat_cfg is None:
        return None
    if cat_cfg["algo"] == "weighted":
        res = judge_weighted(brand, rec.answer_text, cat, cfg, competitors,
                             note=cat_cfg.get("note", ""))
        if res is None:
            return None
        sen, reason, score = res
        return sen, reason, score
    # 档位制：判定标准从该类别配置动态生成；得分由情感值映射
    prompt = _build_prompt(brand, competitors, rec.answer_text,
                           tier_rules=_tier_rules_text(cat_cfg))
    try:
        raw = _chat(cfg, "你只输出 JSON。", prompt)
    except Exception as exc:  # noqa: BLE001
        log.warning("情感打标失败 answer=%s: %s", rec.id, exc)
        return None
    sen, reason = _parse_result(raw)
    if sen is None:
        log.warning("情感打标输出无法解析 answer=%s: %r", rec.id, raw[:120])
        return None
    score = {"positive": 100.0, "mixed": 50.0, "neutral": 50.0, "negative": 0.0}[sen]
    return sen, reason, score


def _apply(db, rec: m.AnswerRecord, sen: str, reason: str = "",
           overwrite_evidence: bool = False, score: float | None = None) -> bool:
    """写入 rec.sentiment + sentiment_score + 已判定标记 + 目标品牌 mention.sentiment；
    score：单条正面得分（档位制 100/50/0；字数加权为实际百分比），正面率=各记录该值平均；
    模型给出的判定理由默认只补进「空」的 evidence（正负面情况），不覆盖人工/知识库核对过的内容；
    传 overwrite_evidence=True 时用模型理由覆盖旧 evidence（仅手动重判显式要求时使用）。
    任何情况下都不写 accuracy_evidence（准确性情况只走人工/MCP）。返回情感是否有变化。"""
    changed = rec.sentiment != sen
    rec.sentiment = sen
    rec.sentiment_judged = True  # 只要模型判定过就置位（含判成中性的，避免下轮重复调接口）
    if score is not None:
        rec.sentiment_score = float(score)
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
            sen, reason, score = res
            if _apply(db, rec, sen, reason, overwrite_evidence, score):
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
        sen, reason, score = res
        if _apply(db, rec, sen, reason, score=score):
            stats["changed"] += 1
    db.commit()
    remaining = max(0, total - stats["processed"])
    return {**stats, "remaining": remaining, "total": total, "ids": [r.id for r in recs]}
