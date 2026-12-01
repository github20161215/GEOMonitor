"""对外的 /api/* 接口层。

铁律：本文件**不允许**出现任何指标算式（乘法、减法、求均）。
所有数字必须来自：
  1. app/metrics.py          —— 实时口径
  2. metric_daily / prompts / prompt_groups —— recompute.py 已算好落库的值
  3. 明细表直出（answer_mentions / citations / articles …）

如需新指标，先加到 metrics.py，再在这里调用。
"""

from datetime import date, datetime, timedelta
import hashlib
from app.timeutil import now_cn
from app.platforms import platform_sort_key
from urllib.parse import parse_qs, unquote, urlparse
import html as _html
import json
import re
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Optional

import requests
import urllib3

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from pydantic import BaseModel
from sqlalchemy import and_, case, desc, func, or_
from sqlalchemy.orm import Session

from .. import metrics
from .. import models as m
from .. import product_card_service


def _apply_filters_pub(q, brand_id: str, **f):
    """给路由层复用 metrics._apply_filters（排名分布等同源过滤）。"""
    return metrics._apply_filters(q, brand_id, **f)
from ..database import get_db, SessionLocal
from ..platforms import platform_label as _platform_label
from .portal_auth import portal_brand_ids
from .auth_admin import (
    admin_brand_guard, admin_brand_ids, admin_can_access_brand,
    get_current_admin, resolve_optional_admin,
)

router = APIRouter(prefix="/api", dependencies=[Depends(admin_brand_guard)])

# 文章状态语义（对齐抓包 content_008.json）
ARTICLE_STATUS = {1: "草稿", 2: "发布中", 3: "已发布", 4: "已下线"}
PROMPT_STATUS = {1: "启用", 2: "停用"}


def _scoped_brands(db: Session) -> list:
    """按当前身份过滤品牌列表：前台门户看 brand_ids，后台管理员看品牌授权。

    普通后台管理员 brand_ids 非 NULL 时只返回授权品牌；NULL/超管 = 全部。
    公开接口（无身份）也不限制。
    """
    ids = portal_brand_ids()
    admin_ids = admin_brand_ids(get_current_admin())
    q = db.query(m.Brand).filter(m.Brand.deleted_at.is_(None))
    if ids is not None:
        if not ids:
            return []
        q = q.filter(m.Brand.id.in_(ids))
    elif admin_ids is not None:
        if not admin_ids:
            return []
        q = q.filter(m.Brand.id.in_(admin_ids))
    return q.order_by(m.Brand.created_at.asc()).all()


def _assert_brand_access(brand_id: str) -> None:
    """后台管理员品牌范围校验（无 identity / 超管 / 未限制则放行）。"""
    admin = get_current_admin()
    if admin and not admin_can_access_brand(admin, brand_id):
        raise HTTPException(403, "当前管理员无权访问该品牌")


def row(obj):
    return {c.name: getattr(obj, c.name) for c in obj.__table__.columns}


# 提及和排名是 AI 判定后的正式展示字段；其余历史打标字段不对外返回。
_TAG_FIELDS = ("sentiment", "sentiment_judged", "sentiment_score", "score", "sample_count")


def _record_row(obj):
    data = row(obj)
    for key in _TAG_FIELDS:
        data.pop(key, None)
    raw = data.get("raw")
    # 缩略图状态：manual/screenshot/auto/cleared/default_rejected/empty。
    # 默认图被拒绝后缩略图为空，后台据此显示“仅找到平台默认图，缩略图待采集”。
    data["thumb_status"] = (
        str(raw.get("share_thumb_status") or raw.get("share_thumb_source") or "")
        if isinstance(raw, dict) else ""
    )
    return data


_PROMPT_TAG_FIELDS = ("exposure", "avg_rank", "score", "fluctuation",
                      "sample_count", "daily_avg_score", "category")


def _prompt_row(obj):
    data = row(obj)
    for key in _PROMPT_TAG_FIELDS:
        data.pop(key, None)
    return data


def _brand_or_404(db: Session, brand_id: str) -> m.Brand:
    _assert_brand_access(brand_id)
    brand = db.get(m.Brand, brand_id)
    if not brand or brand.deleted_at is not None:
        raise HTTPException(404, "brand not found")
    return brand


def _latest_daily(db: Session, brand_id: str, platform: str = "all") -> Optional[m.MetricDaily]:
    return (
        db.query(m.MetricDaily)
        .filter(m.MetricDaily.brand_id == brand_id, m.MetricDaily.platform_code == platform)
        .order_by(m.MetricDaily.date.desc())
        .first()
    )


def _kpi_payload(db: Session, brand_id: str, start: Optional[date] = None,
                 end: Optional[date] = None, **f) -> dict:
    """KPI 一律现算，保证与趋势图/分组/竞品同源。

    同时带出已落库的环比（recompute 写入 metric_daily.fluctuation 等）。
    传了 start/end（用户在概览页自选的时间区间）时，样本、指标、环比都按该区间重算，
    不再用「库内最后一天」当锚点，否则会出现趋势按区间、环比按全量的错配。

    带了维度筛选（platforms / group_ids）时，环比也改成现算：
    metric_daily 落库的是全量口径，直接拿来用会和被筛选后的 KPI 对不上。
    """
    filtered = bool(f.get("platforms") or f.get("group_ids"))
    if start and end:
        mt = metrics.mention_stats(db, brand_id, start=start, end=end, **f)
        return {
            **mt.as_dict(),
            "exposure_fluctuation": metrics.range_fluctuation(db, brand_id, "exposure", start, end, **f)[2],
            "rank_fluctuation": metrics.range_fluctuation(db, brand_id, "avg_rank", start, end, **f)[2],
            "score_fluctuation": metrics.range_fluctuation(db, brand_id, "score", start, end, **f)[2],
            "as_of": end.isoformat(),
            "period": [start.isoformat(), end.isoformat()],
        }

    mt = metrics.mention_stats(db, brand_id, **f)
    if filtered:
        first, last = metrics.latest_period(db, brand_id, **f)
        return {
            **mt.as_dict(),
            "exposure_fluctuation": metrics.fluctuation(
                db, brand_id, "exposure", none_if_empty=True, **f)[2],
            "rank_fluctuation": metrics.fluctuation(
                db, brand_id, "avg_rank", none_if_empty=True, **f)[2],
            "score_fluctuation": metrics.fluctuation(
                db, brand_id, "score", none_if_empty=True, **f)[2],
            "as_of": last.isoformat(),
            "period": [first.isoformat(), last.isoformat()],
        }

    latest = _latest_daily(db, brand_id, "all")
    return {
        **mt.as_dict(),
        "exposure_fluctuation": latest.fluctuation if latest else 0,
        "rank_fluctuation": latest.rank_fluctuation if latest else 0,
        "score_fluctuation": latest.score_fluctuation if latest else 0,
        "as_of": latest.date.isoformat() if latest else None,
        "period": [d.isoformat() for d in metrics.latest_period(db, brand_id)],
    }


def _group_payload(db: Session, brand_id: str, start: Optional[date] = None,
                   end: Optional[date] = None, **f) -> list[dict]:
    """分组维度的完整指标 + 三项环比，供概览页三张分组卡直接渲染。

    必须在同一处算出三个指标，避免前端出现"提及率有环比、排名没有"的残缺。
    传了 start/end 时整张表跟着时间筛选走；传了 group_ids 时只返回被选中的分组。
    """
    q = db.query(m.PromptGroup).filter(m.PromptGroup.brand_id == brand_id)
    if f.get("group_ids"):
        q = q.filter(m.PromptGroup.id.in_(list(f["group_ids"])))
    out = []
    for g in q.order_by(m.PromptGroup.created_at).all():
        # 平台筛选要一并透传（**f 里只有 platforms，没有 group_id/group_ids）
        sub = {k: v for k, v in f.items() if k not in ("group_id", "group_ids")}
        if start and end:
            mt = metrics.mention_stats(db, brand_id, group_id=g.id, start=start, end=end, **sub)
            fl_exp = metrics.range_fluctuation(db, brand_id, "exposure", start, end, group_id=g.id, **sub)[2]
            fl_rank = metrics.range_fluctuation(db, brand_id, "avg_rank", start, end, group_id=g.id, **sub)[2]
            fl_score = metrics.range_fluctuation(db, brand_id, "score", start, end, group_id=g.id, **sub)[2]
        else:
            mt = metrics.mention_stats(db, brand_id, group_id=g.id, **sub)
            # none_if_empty：上期无样本时环比给 None，前端显示「无对比数据」而不是 +100pp
            _, _, fl_exp = metrics.fluctuation(db, brand_id, "exposure", none_if_empty=True, group_id=g.id, **sub)
            _, _, fl_rank = metrics.fluctuation(db, brand_id, "avg_rank", none_if_empty=True, group_id=g.id, **sub)
            _, _, fl_score = metrics.fluctuation(db, brand_id, "score", none_if_empty=True, group_id=g.id, **sub)
        out.append(
            {
                "id": g.id,
                "title_name": g.title_name,
                "title_desc": g.title_desc,
                "prompt_count": db.query(m.Prompt).filter(m.Prompt.group_id == g.id).count(),
                "creator_name": g.creator_name,
                **mt.as_dict(),
                "exposure_fluctuation": fl_exp,
                "rank_fluctuation": fl_rank,
                "score_fluctuation": fl_score,
            }
        )
    return out


# --------------------------------------------------------------------------
# 基础
# --------------------------------------------------------------------------
@router.get("/health")
def health():
    return {"ok": True, "service": "answerbit-geo-admin", "time": now_cn().isoformat()}


@router.get("/meta")
def meta(db: Session = Depends(get_db)):
    team = db.query(m.Team).first()
    brands = _scoped_brands(db)
    brand = brands[0] if brands else None
    return {
        "team": row(team) if team else None,
        "brand": row(brand) if brand else None,
        "brands": [row(b) for b in brands],
        "platforms": sorted(
            (row(p) for p in db.query(m.Platform).filter(m.Platform.enabled.is_(True)).all()),
            key=lambda p: platform_sort_key(p["code"]),
        ),
        "plans": [row(p) for p in db.query(m.BillingPlan).all()],
        "article_status": ARTICLE_STATUS,
        "prompt_status": PROMPT_STATUS,
    }


# --------------------------------------------------------------------------
# 概览（前端 Overview 主接口）
# --------------------------------------------------------------------------
# 常见引用域名 → 站点显示名（抽屉头部用；按后缀匹配，未命中显示域名本身）
DOMAIN_SITE_NAMES = {
    "zhihu.com": "知乎",
    "mp.weixin.qq.com": "微信公众号",
    "weixin.qq.com": "微信公众号",
    "toutiao.com": "今日头条",
    "baike.baidu.com": "百度百科",
    "baidu.com": "百度",
    "36kr.com": "36氪",
    "csdn.net": "CSDN",
    "csdn.com": "CSDN",
    "juejin.cn": "掘金",
    "sohu.com": "搜狐",
    "163.com": "网易",
    "sina.com.cn": "新浪",
    "sina.com": "新浪",
    "qq.com": "腾讯网",
    "douban.com": "豆瓣",
    "jianshu.com": "简书",
    "eastmoney.com": "东方财富",
    "10jqka.com.cn": "同花顺",
    "eet-china.com": "电子工程专辑",
    "eet-china.com.cn": "电子工程专辑",
    "eenet.com": "电子工程世界",
    "enet.com.cn": "亿邦动力",
    "hibor.com.cn": "慧博投研",
    "c114.com.cn": "C114通信网",
    "c114.net.cn": "C114通信网",
    "chinadevelopment.com.cn": "中国发展网",
    "ccidcom.com": "中国电子报",
    "chinaaet.cn": "电子技术应用",
    "guba.sina.com.cn": "新浪财经股吧",
}


def _site_label(domain: str) -> str:
    """域名 → 站点名：最长后缀匹配 DOMAIN_SITE_NAMES，未命中返回原域名。"""
    d = (domain or "").lower()
    best = ""
    for host, name in DOMAIN_SITE_NAMES.items():
        if d == host or d.endswith("." + host):
            if len(host) > len(best):
                best, name_best = host, name
    return name_best if best else domain


def _own_markers(db: Session, brand_id: str) -> tuple[set[str], set[str]]:
    """「我的引用」判定素材：(官网域名集合, 已登记发布链接的精确 URL 集合)。

    引用算"我的"：citation 域名与官网同域，或 citation.url 精确命中用户
    在内容管理里登记过的发布链接（知乎/公众号等第三方平台自己发的文章）。
    """
    brand = db.get(m.Brand, brand_id)
    hosts: set[str] = set()
    sites = brand.website if brand and isinstance(brand.website, list) else (
        [brand.website] if brand and isinstance(brand.website, str) and brand.website else []
    )
    for site in sites:
        host = (urlparse(str(site)).hostname or "").lower()
        host = host[4:] if host.startswith("www.") else host
        if host:
            hosts.add(host)
    urls = {
        (l.url or "").strip().rstrip("/")
        for l in db.query(m.ArticleLink).filter(m.ArticleLink.brand_id == brand_id).all()
        if l.url
    }
    return hosts, urls


# 详情页路径里的通用段，不能当标题用（.../article/details/12345 之类）
_GENERIC_SEGMENTS = {
    "details", "detail", "index", "default", "article", "articles", "post", "posts",
    "news", "content", "view", "item", "items", "story", "page", "p", "a", "s",
    "question", "answer", "info", "html", "main", "web", "m", "mp", "share",
}


def _readable_segment(seg: str) -> str:
    """URL 路径段 → 可读标题片段；ID 型/通用词/过短的一律不要。"""
    s = (seg or "").strip()
    s = re.sub(r"\.(s?htm|html|php|aspx?|jsp)$", "", s, flags=re.I)
    s = unquote(s).strip()
    if len(s) < 4 or s.isdigit() or s.lower() in _GENERIC_SEGMENTS:
        return ""
    # A202609141277267、3944962806873478、1363571_961592_0 这类 ID 型串不是标题
    if re.fullmatch(r"[A-Za-z]{0,6}\d{6,}", s):
        return ""
    if all(ch.isascii() for ch in s) and sum(ch.isdigit() for ch in s) >= 5 and not re.search(r"[A-Za-z]{4,}", s):
        return ""
    # slug 形式（keep-ai-yun-dong-jiao-lian）转成可读词
    if s.count("-") >= 2 and all(ch.isascii() for ch in s):
        s = s.replace("-", " ")
    if "." in s and " " not in s and all(ch.isascii() for ch in s):
        return ""
    return s[:80]


def _article_label(url: str, title: str, domain: str) -> str:
    """引用文章的显示标题。

    采集链路没抓到页面标题时，title 里存的是域名本身；这种情况依次回退：
    商店类 URL 的应用 ID（?id=com.xxx）→ 路径里可读的 slug → 「域名 · #数字ID」。
    """
    t = (title or "").strip()
    d = (domain or "").lower()
    if d.startswith("www."):
        d = d[4:]
    looks_like_domain = bool(t) and (
        (t.lower()[4:] if t.lower().startswith("www.") else t.lower()) == d
        or ("." in t and " " not in t and all(ch.isascii() for ch in t) and "/" not in t)
    )
    if t and not looks_like_domain:
        return t

    parsed = urlparse(url or "")
    # 应用商店详情页：Google Play 等用 ?id=com.xxx（或 appId/package），包名比域名可辨识
    qs = parse_qs(parsed.query or "")
    for key in ("id", "appId", "app_id", "package"):
        app_id = (qs.get(key) or [""])[0].strip()
        if app_id and re.fullmatch(r"[A-Za-z0-9_.\-]{3,80}", app_id) and "." in app_id:
            store = "Google Play" if "play.google" in d else "应用商店"
            return f"{store} · {app_id}"[:80]

    segs = [s for s in (parsed.path or "").split("/") if s]
    # 1) 末段本身可读就直接用
    if segs:
        tail = _readable_segment(segs[-1])
        if tail:
            return tail
    # 2) 末段是 ID、次末段像 slug（含连字符 / 中文 / 足够长）时才用次末段
    #    仅此一档，避免把 aibrief、article 这类栏目名当标题
    if len(segs) >= 2:
        prev_raw = segs[-2]
        prev = _readable_segment(prev_raw)
        if prev and (re.search(r"[\u4e00-\u9fff]", prev) or "-" in prev_raw or len(prev) >= 10):
            return prev

    # 3) 只剩 ID 型路径段：带上域名，至少能看出是哪个站点
    for seg in reversed(segs):
        ident = re.sub(r"\.(s?htm|html|php|aspx?|jsp)$", "", unquote(seg), flags=re.I).strip()
        if re.fullmatch(r"[A-Za-z]{0,6}\d{5,}", ident):
            return f"{d} · #{ident}" if d else f"文章 #{ident}"
    return t or "未命名文章"


@router.get("/domains/detail")
def domain_detail(
    brand_id: str,
    domain: str,
    days: int = 30,
    platform: Optional[str] = None,
    db: Session = Depends(get_db),
):
    """引用域名详情（前台概览「引用域名排行榜」点行弹出的抽屉数据源）。

    - total / own_total：该域名被 AI 引用的总次数 / 其中"我的"引用次数
    - platforms：平台分布（不受 platform 参数影响，供 Tab 渲染）
    - trend：按天 全部引用 / 我的引用 两条序列
    - articles：该域名下被引用的文章列表（按引用次数排序）
    """
    _brand_or_404(db, brand_id)
    domain = (domain or "").strip().lower()
    if not domain:
        raise HTTPException(400, "domain 不能为空")
    days = max(1, min(days, 366))
    now = now_cn()
    cutoff = now - timedelta(days=days)
    plat_filter = [p for p in (platform or "").split(",") if p]

    own_hosts, own_urls = _own_markers(db, brand_id)

    def _is_own(dom: str, url: str) -> bool:
        d = (dom or "").lower()
        if any(d == h or d.endswith("." + h) for h in own_hosts):
            return True
        u = (url or "").strip().rstrip("/")
        return bool(u) and u in own_urls

    q = (
        db.query(m.Citation, m.AnswerRecord.platform_code, m.AnswerRecord.collected_at)
        .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
        .filter(
            m.AnswerRecord.brand_id == brand_id,
            m.Citation.domain == domain,
            m.AnswerRecord.collected_at >= cutoff,
        )
    )
    rows = q.all()
    if plat_filter:
        rows = [r for r in rows if r[1] in plat_filter]

    total = len(rows)
    own_total = sum(1 for c, _, _ in rows if _is_own(c.domain, c.url))

    # 平台分布（全量，不受 platform 参数影响）
    plat_names = {p.code: p.name for p in db.query(m.Platform).all()}
    plat_map: dict[str, dict] = {}
    for c, code, _ in rows:
        item = plat_map.setdefault(code or "unknown", {"code": code or "unknown", "total": 0, "own": 0})
        item["total"] += 1
        if _is_own(c.domain, c.url):
            item["own"] += 1
    platforms = sorted(plat_map.values(), key=lambda x: -x["total"])
    for item in platforms:
        item["name"] = plat_names.get(item["code"]) or _platform_label(item["code"])

    # 引用趋势：按天（轴取有数据的日期范围，空天补 0）
    by_day: dict[str, dict] = {}
    for c, _, at in rows:
        key = at.date().isoformat() if at else ""
        if not key:
            continue
        day = by_day.setdefault(key, {"total": 0, "own": 0})
        day["total"] += 1
        if _is_own(c.domain, c.url):
            day["own"] += 1
    trend = []
    if by_day:
        d0 = date.fromisoformat(min(by_day))
        d1 = date.fromisoformat(max(by_day))
        cur = d0
        while cur <= d1 and (d1 - d0).days <= 62:  # 轴最长 63 天，防爆炸
            key = cur.isoformat()
            day = by_day.get(key, {"total": 0, "own": 0})
            trend.append({"date": key, "total": day["total"], "own": day["own"]})
            cur += timedelta(days=1)

    # 文章排行：按 URL（无 URL 用标题）分组
    art_map: dict[str, dict] = {}
    for c, _, _ in rows:
        key = (c.url or "").strip().rstrip("/") or f"title::{(c.title or '').strip()}"
        if key not in art_map:
            art_map[key] = {
                "title": _article_label(c.url, c.title, c.domain),
                "url": c.url or "",
                "count": 0,
                "own": False,
            }
        item = art_map[key]
        item["count"] += 1
        if _is_own(c.domain, c.url):
            item["own"] = True
    articles = sorted(art_map.values(), key=lambda x: -x["count"])
    article_count = len(articles)

    return {
        "domain": domain,
        "site_name": _site_label(domain),
        "days": days,
        "range": [(now - timedelta(days=days)).date().isoformat(), now.date().isoformat()],
        "total": total,
        "own_total": own_total,
        "article_count": article_count,
        "own_ratio": round(own_total / total * 100, 1) if total else 0.0,
        "platforms": platforms,
        "trend": trend,
        "articles": articles[:200],
    }


# ---- 高频关键词（9.43）：jieba TF-IDF 提取 + 进程内缓存，避免每次请求重算分词 ----
_KW_STOP = set(
    """方面 总体 相比 进行 通过 提供 包括 支持 使用 选择 相关 以上 以下 目前 之一 或者 并且
    而且 此外 同时 因此 其实 只是 还是 已经 可能 应该 需要 不是 一些 这些 那些 对于 作为
    首先 其次 最后 关于 时候 这个 那个 什么 怎么 哪些 非常 更多 较高 较低 表现 总体来看
    the and with for you your that this from are was will can has have its not but all
    more most also into than then when what which their there about over such only very
    just like some been were they them who how why where""".split()
)
_KW_CACHE: dict = {}  # cache_key -> (ts, rows)


def _keyword_stats(answers: list, cache_key: tuple, protect_names=()) -> list[dict]:
    """从回答文本提取高频关键词。count=出现次数（提及次数），answers=含该词的回答数，
    sentiments=按情感维度的出现次数（前端 chip 过滤用）。结果缓存 10 分钟。

    protect_names：品牌/竞品名。分词常把「新华三」切成「新华」、「深信服」切成「信服」，
    这类碎片既是噪音又重复计分，凡是某个名称的真子串一律过滤（完整名保留）。"""
    hit = _KW_CACHE.get(cache_key)
    if hit and time.time() - hit[0] < 600:
        return hit[1]

    def _fragment(kw: str) -> bool:
        for n in protect_names:
            n = (n or "").strip()
            if len(n) >= 2 and kw != n and kw in n:
                return True
        return False

    from collections import defaultdict

    agg = defaultdict(lambda: {"count": 0, "answers": 0, "sent": defaultdict(int)})
    try:
        import jieba.analyse
    except Exception:
        jieba = None
    sen_map = {"positive": "正面", "negative": "负面", "mixed": "褒贬不一"}
    for a in answers:
        text = (a.answer_text or "").strip()
        if len(text) < 20 or jieba is None:
            continue
        sen = sen_map.get(a.sentiment, "中性")
        try:
            kws = jieba.analyse.extract_tags(text, topK=8)
        except Exception:
            kws = []
        for kw in kws:
            if len(kw) < 2 or kw in _KW_STOP or _fragment(kw):
                continue
            rec = agg[kw]
            rec["count"] += max(1, text.count(kw))
            rec["answers"] += 1
            rec["sent"][sen] += 1
    rows = [
        {"keyword": k, "count": v["count"], "answers": v["answers"], "sentiments": dict(v["sent"])}
        for k, v in agg.items()
    ]
    rows.sort(key=lambda r: -r["count"])
    rows = rows[:200]
    _KW_CACHE[cache_key] = (time.time(), rows)
    return rows


def _domain_rank_rows(db: Session, brand_id: str, days: int = 30, limit: int = 10) -> list[dict]:
    """引用域名排行：从 citations 实算，替代 domain_ranks 快照表。

    domain_ranks 只有 seed 演示数据在写，真实采集链路从来不写它，
    导致前台概览的「引用域名排行榜」一直空着；admin 后台的排行是按
    citations 实算的，所以后台有数、前台没有。这里统一成同一口径。

    - 当前窗口 = 最近 days 天（按回答采集时间），与再往前一个等长窗口比计数
    - 变化方向：前窗口没出现 → entered（新进）；计数升/降 → up/down；持平 → unchanged
    - is_own 动态判断：引用域名与品牌官网同域（含子域），不依赖采集时是否填过
    """
    brand = db.get(m.Brand, brand_id)
    own_hosts: set[str] = set()
    sites = brand.website if brand and isinstance(brand.website, list) else (
        [brand.website] if brand and isinstance(brand.website, str) and brand.website else []
    )
    for site in sites:
        host = (urlparse(str(site)).hostname or "").lower()
        host = host[4:] if host.startswith("www.") else host
        if host:
            own_hosts.add(host)

    def _count(window_start: datetime, window_end: datetime) -> dict[str, int]:
        rows = (
            db.query(m.Citation.domain, func.count(m.Citation.id))
            .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
            .filter(
                m.AnswerRecord.brand_id == brand_id,
                m.Citation.domain != "",
                m.AnswerRecord.collected_at >= window_start,
                m.AnswerRecord.collected_at < window_end,
            )
            .group_by(m.Citation.domain)
            .all()
        )
        return {d: int(c) for d, c in rows}

    now = now_cn()
    cur = _count(now - timedelta(days=days), now + timedelta(days=1))
    prev = _count(now - timedelta(days=days * 2), now - timedelta(days=days))

    out = []
    for i, (dom, cnt) in enumerate(sorted(cur.items(), key=lambda x: (-x[1], x[0]))[:limit], 1):
        p = prev.get(dom, 0)
        if p == 0:
            status, change = "entered", 0
        elif cnt > p:
            status, change = "up", cnt - p
        elif cnt < p:
            status, change = "down", p - cnt
        else:
            status, change = "unchanged", 0
        out.append(
            {
                "domain": dom,
                "count": cnt,
                "current_rank": i,
                "is_own": any(dom == h or dom.endswith("." + h) for h in own_hosts),
                "rank_change_status": status,
                "rank_change": change,
            }
        )
    return out


@router.get("/domains")
def domains_list(
    brand_id: str,
    days: int = 30,
    limit: int = 500,
    db: Session = Depends(get_db),
):
    """引用域名完整排行榜（前台概览「查看全部」弹框数据源）。

    与概览卡片的 top10 同口径（citations 实算 + 前窗口对比），
    只是 limit 放开，并附带站点名与总数。
    """
    _brand_or_404(db, brand_id)
    days = max(1, min(days, 366))
    limit = max(1, min(limit, 2000))
    now = now_cn()

    rows = _domain_rank_rows(db, brand_id, days=days, limit=limit)
    for r in rows:
        r["site_name"] = _site_label(r["domain"])

    total_q = (
        db.query(func.count(func.distinct(m.Citation.domain)))
        .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
        .filter(
            m.AnswerRecord.brand_id == brand_id,
            m.Citation.domain != "",
            m.AnswerRecord.collected_at >= now - timedelta(days=days),
        )
        .scalar()
    )
    return {
        "days": days,
        "range": [(now - timedelta(days=days)).date().isoformat(), now.date().isoformat()],
        "total": int(total_q or 0),
        "list": rows,
    }


@router.get("/articles/rank")
def articles_rank(
    brand_id: str,
    days: int = 30,
    limit: int = 500,
    db: Session = Depends(get_db),
):
    """引用文章完整排行榜（前台概览「引用文章排行榜 · 查看全部」弹框数据源）。

    与概览卡同口径：citations 实算、按 URL（无 URL 用标题）分组，
    附站点域名与总数，供搜索过滤。
    """
    _brand_or_404(db, brand_id)
    days = max(1, min(days, 366))
    limit = max(1, min(limit, 2000))
    now = now_cn()

    all_rows = _article_rank_rows(db, brand_id, days=days, limit=None, titles="sync")
    return {
        "days": days,
        "range": [(now - timedelta(days=days)).date().isoformat(), now.date().isoformat()],
        "total": len(all_rows),
        "list": all_rows[:limit],
    }


_TITLE_HEADERS = {
    "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0.0.0 Safari/537.36",
    "Accept": "text/html,application/xhtml+xml;q=0.9,*/*;q=0.8",
    "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.6",
}
_title_fail: dict[str, float] = {}   # 抓取失败的 URL -> 时间戳（1 小时内不重试）
_title_lock = threading.Lock()
urllib3.disable_warnings()


def _needs_title(title: str, domain: str) -> bool:
    """标题缺失、仍是域名本身、或是编码乱码时需要（重新）回填。"""
    t = (title or "").strip()
    if not t:
        return True
    # 乱码检测：UTF-8/GBK 字节被按 Latin-1 误解码时会出现大量 0x80-0xFF 区字符
    latin = sum(1 for c in t if 0x80 <= ord(c) <= 0xFF)
    if len(t) >= 6 and latin / len(t) > 0.2:
        return True
    d = (domain or "").lower()
    d = d[4:] if d.startswith("www.") else d
    tt = t.lower()
    tt = tt[4:] if tt.startswith("www.") else tt
    if d and tt == d:
        return True
    if "." in t and " " not in t and all(ch.isascii() for ch in t) and "/" not in t:
        return True
    return False


def _fetch_page_title(url: str) -> str:
    """抓取页面 <title>，失败返回空串。"""
    if not re.match(r"^https?://", url or "", re.I):
        return ""
    try:
        r = requests.get(
            url, headers=_TITLE_HEADERS, timeout=(3, 5),
            verify=False, allow_redirects=True, stream=True,
        )
        if r.status_code >= 400:
            return ""
        data = b""
        for chunk in r.iter_content(65536):
            data += chunk
            if len(data) >= 131072:
                break
        r.close()
        if not data:
            return ""

        def _mojibake_ratio(s: str) -> float:
            if len(s) < 6:
                return 0.0
            latin = sum(1 for c in s if 0xC0 <= ord(c) <= 0xFF)
            return latin / len(s)

        # 候选解码并按乱码率择优：响应头 > utf-8 > meta charset > gb18030
        encs, seen = [], set()
        hdr = (r.encoding or "").strip().lower()
        for e in [hdr, "utf-8"]:
            if e and e not in ("iso-8859-1", "latin-1") and e not in seen:
                seen.add(e); encs.append(e)
        mcs = re.search(rb"charset\s*=\s*[\"']?([\w-]+)", data[:2048], re.I)
        if mcs:
            e = mcs.group(1).decode("ascii", "ignore").lower()
            if e not in seen:
                seen.add(e); encs.append(e)
        if "gb18030" not in seen:
            encs.append("gb18030")
        text, best = None, None
        for enc in encs:
            try:
                cand = data.decode(enc)
            except Exception:
                continue
            score = _mojibake_ratio(cand)
            if score < 0.05:
                text = cand
                break
            if best is None or score < best[1]:
                best = (cand, score)
        if text is None:
            text = best[0] if best else data.decode("utf-8", errors="ignore")
        mt = re.search(r"<title[^>]*>(.*?)</title>", text, re.I | re.S)
        if not mt:
            return ""
        t = _html.unescape(re.sub(r"\s+", " ", mt.group(1))).strip()
        return t[:200]
    except Exception:
        return ""


def _backfill_titles(urls: dict[str, str]) -> dict[str, str]:
    """并发抓取缺失标题，成功则写回 citations.title（所有同 URL 记录）。

    urls: {规范化url: domain}；返回 {url: 抓到的标题}。
    """
    now = time.time()
    todo = []
    with _title_lock:
        for u in urls:
            if u in _title_fail and now - _title_fail[u] < 3600:
                continue
            todo.append(u)
    if not todo:
        return {}
    got: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=12) as ex:
        for u, t in zip(todo, ex.map(_fetch_page_title, todo)):
            if t:
                got[u] = t
    with _title_lock:
        for u in todo:
            if u not in got:
                _title_fail[u] = time.time()
    if got:
        db = SessionLocal()
        try:
            for u, t in got.items():
                db.query(m.Citation).filter(
                    (m.Citation.url == u) | (m.Citation.url == u + "/")
                ).update({"title": t}, synchronize_session=False)
            db.commit()
        except Exception:
            db.rollback()
        finally:
            db.close()
    return got


def _article_rank_rows(db: Session, brand_id: str, days: int = 30, limit: int | None = 10,
                       titles: Optional[str] = None) -> list[dict]:
    """引用文章排行：citations 实算，替代 Article.ref_count 快照。

    - 与域名排行同口径：最近 days 天（按回答采集时间）的 citation，
      按 URL（无 URL 用标题）分组计数
    - own：文章域名与品牌官网同域，或 URL 精确命中登记的发布链接
    - limit=None 返回全部（供完整榜单弹框）
    """
    own_hosts, own_urls = _own_markers(db, brand_id)
    # 自有文章反查：引用的 URL 或标题命中系统内登记的文章 → 带出 article_id + article_state，
    # 前端点自有文章可直接跳内容管理的文章详情、状态列显示真实状态。匹配源：发布追踪链接 + 文章发布链接，标题兜底。
    url2art: dict[str, tuple[str, str]] = {}
    title2art: dict[str, tuple[str, str]] = {}
    for aid, atitle, astate in (
        db.query(m.Article.id, m.Article.title, m.Article.article_state)
        .filter(m.Article.brand_id == brand_id)
        .all()
    ):
        t_n = (atitle or "").strip().lower()
        if t_n and t_n not in title2art:
            title2art[t_n] = (aid, astate or "draft")
    for aid, lurl, astate in (
        db.query(m.ArticleLink.article_id, m.ArticleLink.url, m.Article.article_state)
        .join(m.Article, m.Article.id == m.ArticleLink.article_id)
        .filter(m.ArticleLink.brand_id == brand_id)
        .all()
    ):
        u_n = (lurl or "").strip().rstrip("/")
        if u_n and aid and u_n not in url2art:
            url2art[u_n] = (aid, astate or "draft")
    now = now_cn()
    rows = (
        db.query(m.Citation.url, m.Citation.title, m.Citation.domain)
        .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
        .filter(
            m.AnswerRecord.brand_id == brand_id,
            m.AnswerRecord.collected_at >= now - timedelta(days=days),
        )
        .all()
    )
    art_map: dict[str, dict] = {}
    for url, title, dom in rows:
        key = (url or "").strip().rstrip("/") or f"title::{(title or '').strip()}"
        if key == "title::":
            continue
        item = art_map.setdefault(
            key,
            {
                "title": _article_label(url, title, dom),
                "_raw_title": (title or "").strip(),
                "url": url or "",
                "domain": (dom or "").lower(),
                "count": 0,
                "own": False,
                "article_id": None,
                "article_state": None,   # 命中系统内文章时回填；None = 站外内容
            },
        )
        item["count"] += 1
        d = (dom or "").lower()
        if any(d == h or d.endswith("." + h) for h in own_hosts):
            item["own"] = True
        u = (url or "").strip().rstrip("/")
        if u and u in own_urls:
            item["own"] = True
        if not item.get("article_id"):
            if u and u in url2art:
                item["article_id"], item["article_state"] = url2art[u]
            else:
                t1 = (title or "").strip().lower()
                t2 = (item["title"] or "").strip().lower()
                hit = title2art.get(t1) or title2art.get(t2)
                if hit:
                    item["article_id"], item["article_state"] = hit
    out = sorted(art_map.values(), key=lambda x: (-x["count"], x["title"]))
    if limit is not None:
        out = out[:limit]

    # 标题回填：titles="sync" 同步抓（完整榜单接口，结果立即可见）；
    # titles="bg" 后台线程抓（看板接口不阻塞，刷新后生效）
    if titles:
        src = out if titles == "sync" else list(art_map.values())
        need = {
            x["url"]: x["domain"]
            for x in src
            if x.get("url") and _needs_title(x["_raw_title"], x["domain"])
        }
        if need:
            if titles == "bg":
                threading.Thread(target=_backfill_titles, args=(need,), daemon=True).start()
            else:
                got = _backfill_titles(need)
                for x in out:
                    t = got.get(x["url"])
                    if t:
                        x["title"] = t
    for x in out:
        x.pop("_raw_title", None)

    for i, x in enumerate(out, 1):
        x["rank"] = i
    return out


@router.get("/dashboard/overview")
def dashboard_overview(brand_id: str, days: int = 14,
                       start: Optional[str] = None, end: Optional[str] = None,
                       platform: Optional[str] = None,
                       group_id: Optional[str] = None,
                       competitors: Optional[str] = None,
                       db: Session = Depends(get_db)):
    """概览页唯一数据源。

    时间口径有两种传法，二选一：
      - `days=N`：以库内最后一天为锚，往前 N 天（默认 14）
      - `start=YYYY-MM-DD&end=YYYY-MM-DD`：用户在前端点选的自选区间（含端点，最长 366 天）

    维度筛选（三个 chip，均为逗号分隔的多选，缺省/`all` = 不限）：
      - `platform=kimi,doubao`   只统计这些平台（「全部大模型」）
      - `group_id=g1,g2`         只统计这些提问分组（「全部分组」）
      - `competitors=id1,id2`    只对比这些竞品（「全部竞品」，自家始终保留）

    与旧版的区别：
      - competitors 不再写死"伊利 55.48 / 光明 35.65"，改为按 answer_mentions 实算
      - trend 改为【逐点实算】的序列，与 KPI 完全同源
      - 新增 competitor_trends：竞品曲线，前端不再用合成函数
      - 新增 groups_metrics：三张分组卡（提及率/排名/分数）都来自同一口径
      - 新增 quality：替换前端 98.6%
      - 新增 range：回传实际生效的区间，前端据此显示 chips 文案
      - 新增 filter_options：三个筛选器的可选项（带样本数），前端据此渲染面板
    """
    brand = _brand_or_404(db, brand_id)
    _, last = metrics.latest_period(db, brand_id)

    # 维度筛选：解析成列表，全空即"不限"
    def _csv(v: Optional[str]) -> list[str]:
        return [x.strip() for x in (v or "").split(",") if x.strip() and x.strip() != "all"]

    sel_platforms = _csv(platform)
    sel_groups = _csv(group_id)
    sel_comps = _csv(competitors)
    f: dict = {}
    if sel_platforms:
        f["platforms"] = sel_platforms
    if sel_groups:
        f["group_ids"] = sel_groups

    custom = bool(start or end)
    if custom:
        try:
            first = date.fromisoformat(start) if start else last
            final = date.fromisoformat(end) if end else last
        except ValueError as exc:
            raise HTTPException(400, "start / end 需为 YYYY-MM-DD 格式") from exc
        if first > final:
            first, final = final, first
        if (final - first).days > 366:
            raise HTTPException(400, "时间跨度最长 366 天")
    else:
        final = last
        first = last - timedelta(days=max(1, days) - 1)

    trend = metrics.daily_series(db, brand_id, first, final, **f)

    # 竞品趋势：三项指标（提及率 / 平均排名 / 曝光分数）都按 trend 的日期轴对齐，
    # 某天该品牌没有样本时给 null，避免"竞品少一天导致曲线整体左移"的错位。
    # 自选区间时，竞品榜（右侧排名面板 / 竞品对比表）也只统计该区间，
    # 否则会看到"趋势按区间、排名按全量"的两套口径。
    competitor_rows = metrics.competitor_metrics(
        db, brand_id, **({"start": first, "end": final} if custom else {}), **f
    )
    # 「全部竞品」筛选：自家始终保留，只裁掉没勾选的竞品
    if sel_comps:
        keep = set(sel_comps)
        competitor_rows = [c for c in competitor_rows if c["is_own"] or c["competitor_id"] in keep]
    trend_dates = [t["date"] for t in trend]
    own_map = {t["date"]: t for t in trend}

    def _series_by_metric(series_map: dict) -> dict:
        def pick(key: str, zero_as_null: bool = False) -> list:
            vals = []
            for d in trend_dates:
                row = series_map.get(d)
                if row is None:
                    vals.append(None)
                else:
                    v = row.get(key)
                    if zero_as_null and not v:
                        vals.append(None)   # 当天未提及 → 无排名，交给前端断线/沿用
                    else:
                        vals.append(v)
            return vals

        return {
            "values": pick("exposure"),
            "avg_rank": pick("avg_rank", zero_as_null=True),
            "score": pick("score"),
        }

    competitor_trends = []
    for c in competitor_rows:
        if c["is_own"]:
            series_map = own_map
        else:
            series = metrics.daily_series(
                db, brand_id, first, final, competitor_name=c["competitor_name"], **f
            )
            series_map = {s["date"]: s for s in series}
        competitor_trends.append(
            {
                "competitor_id": c["competitor_id"],
                "competitor_name": c["competitor_name"],
                "is_own": bool(c["is_own"]),
                **_series_by_metric(series_map),
            }
        )

    groups = db.query(m.PromptGroup).filter(m.PromptGroup.brand_id == brand_id).all()

    # 筛选器可选项：平台取"有采集数据"的平台（带样本数），分组/竞品取该品牌下的全部
    plat_counts = dict(
        db.query(m.AnswerRecord.platform_code, func.count(m.AnswerRecord.id))
        .filter(m.AnswerRecord.brand_id == brand_id, m.AnswerRecord.platform_code.isnot(None))
        .group_by(m.AnswerRecord.platform_code)
        .all()
    )
    plat_names = {p.code: p.name for p in db.query(m.Platform).all()}
    platform_options = [
        {"code": code, "name": plat_names.get(code) or _platform_label(code), "sample_count": int(n)}
        for code, n in sorted(plat_counts.items(), key=lambda kv: kv[1], reverse=True)
        if code
    ]
    group_options = [
        {
            "id": g.id,
            "title_name": g.title_name,
            "prompt_count": db.query(m.Prompt).filter(m.Prompt.group_id == g.id).count(),
        }
        for g in sorted(groups, key=lambda x: (x.created_at or datetime.min))
    ]
    comp_options = [
        {"id": c.id, "name": c.name}
        for c in db.query(m.Competitor)
        .filter(m.Competitor.brand_id == brand_id)
        .order_by(m.Competitor.created_at.asc())
        .all()
    ]

    domains = _domain_rank_rows(db, brand_id)
    articles = _article_rank_rows(db, brand_id, titles="bg")
    issue_counts = dict(
        db.query(m.Issue.status, func.count(m.Issue.id))
        .filter(m.Issue.brand_id == brand_id)
        .group_by(m.Issue.status)
        .all()
    )

    cards = db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id).all()
    linked = [c for c in cards if c.answer_id]
    own_cards = sum(1 for c in cards if c.card_type == "own")

    # 品牌口碑：情感 4 类 + 逐日趋势 + 高频关键词（与洞察分析同口径）
    _q_rep = _apply_filters_pub(db.query(m.AnswerRecord), brand_id, **f)
    _ans_rep = _q_rep.all()
    sen_keys = ["正面", "负面", "褒贬不一", "中性"]
    sen_map = {"positive": "正面", "negative": "负面", "mixed": "褒贬不一"}
    sentiment = {k: 0 for k in sen_keys}
    sen_trend = {k: {} for k in sen_keys}
    for a in _ans_rep:
        key = sen_map.get(a.sentiment, "中性")
        sentiment[key] += 1
        day = a.collected_at.date().isoformat()
        sen_trend[key][day] = sen_trend[key].get(day, 0) + 1
    rep_axis = [t["date"] for t in trend]
    sentiment_trend = {"dates": rep_axis, **{k: [sen_trend[k].get(d, 0) for d in rep_axis] for k in sen_keys}}
    kw_key = (
        brand_id,
        first.isoformat(),
        final.isoformat(),
        tuple(sorted(sel_platforms or [])),
        tuple(sorted(sel_groups or [])),
    )
    protect = [brand.brand_name] + [c["competitor_name"] for c in competitor_rows]
    keywords = _keyword_stats(_ans_rep, kw_key, protect_names=protect)

    return {
        "brand": row(brand),
        "range": {
            "start": first.isoformat(),
            "end": final.isoformat(),
            "days": (final - first).days + 1,
            "custom": custom,
        },
        # 自选区间：KPI / 分组也按该区间重算；默认视角沿用原口径（全量 + 落库环比），
        # 避免用户没点筛选时数字忽然和以前不一样。
        "kpi": _kpi_payload(db, brand_id, first, final, **f) if custom
        else _kpi_payload(db, brand_id, **f),
        "trend": trend,
        "competitors": competitor_rows,
        "competitor_trends": competitor_trends,
        "groups": [row(g) for g in groups],
        "groups_metrics": _group_payload(db, brand_id, first, final, **f) if custom
        else _group_payload(db, brand_id, **f),
        # 当前生效的维度筛选（空列表 = 不限），前端据此渲染 chip 文案
        "filters": {
            "platforms": sel_platforms,
            "groups": sel_groups,
            "competitors": sel_comps,
        },
        "filter_options": {
            "platforms": platform_options,
            "groups": group_options,
            "competitors": comp_options,
        },
        "domains": domains,
        "articles": articles,
        "reputation": {
            "sentiment": [{"label": k, "count": sentiment[k]} for k in sen_keys],
            "sentiment_trend": sentiment_trend,
            "keywords": keywords,
        },
        "issue_counts": issue_counts,
        "quality": metrics.quality(db, brand_id),
        "product_cards": {
            "count": len(cards),
            "own_count": own_cards,
            "competitor_count": len(cards) - own_cards,
            "linked_count": len(linked),
            "unlinked_count": len(cards) - len(linked),
            # 商品卡是快照，不是逐次曝光；这里不提供"触发率"
            "snapshot_at": max((c.created_at for c in cards if c.created_at), default=None),
        },
    }


@router.get("/team/overview")
def team_overview(db: Session = Depends(get_db)):
    team = db.query(m.Team).first()
    brands = _scoped_brands(db)
    rows = []
    for brand in brands:
        rows.append(
            {
                "brand_id": brand.id,
                "brand_name": brand.brand_name,
                "prompt_count": db.query(m.Prompt).filter(m.Prompt.brand_id == brand.id).count(),
                "answer_count": db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand.id).count(),
                "article_count": db.query(m.Article).filter(m.Article.brand_id == brand.id).count(),
                "issue_count": db.query(m.Issue)
                .filter(m.Issue.brand_id == brand.id, m.Issue.status != "closed")
                .count(),
            }
        )
    return {
        "team": row(team) if team else None,
        "brands": rows,
        "summary": {
            "brand_count": len(rows),
            "prompt_count": sum(r["prompt_count"] for r in rows),
            "answer_count": sum(r["answer_count"] for r in rows),
            "article_count": sum(r["article_count"] for r in rows),
            "open_issue_count": sum(r["issue_count"] for r in rows),
        },
    }


# --------------------------------------------------------------------------
# 多维分析
# --------------------------------------------------------------------------
@router.get("/analytics/overview")
def analytics_overview(
    brand_id: str,
    platform: Optional[str] = None,
    group_id: Optional[str] = None,
    prompt_id: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    days: int = 14,
    db: Session = Depends(get_db),
):
    """洞察分析页唯一数据源。

    时间口径二选一：`days=N`（默认 14，锚定库内最后一天）或
    `start=YYYY-MM-DD&end=YYYY-MM-DD` 自选区间（含端点，最长 366 天）。
    维度筛选（逗号分隔多选，缺省/all = 不限）：
      - `platform=kimi,doubao`  只统计这些平台
      - `group_id=g1,g2`        只统计这些提问分组
      - `prompt_id=p1`          只统计某个提问（分组面板展开后单选）
    回传 range / filters / filter_options，前端据此渲染 chip 与面板。
    """
    brand = _brand_or_404(db, brand_id)

    def _csv(v: Optional[str]) -> list[str]:
        return [x.strip() for x in (v or "").split(",") if x.strip() and x.strip() != "all"]

    sel_platforms = _csv(platform)
    sel_groups = _csv(group_id)
    sel_prompt = (prompt_id or "").strip()
    f: dict = {}
    if sel_platforms:
        f["platforms"] = sel_platforms
    if sel_groups:
        f["group_ids"] = sel_groups
    if sel_prompt:
        f["prompt_id"] = sel_prompt

    custom = bool(start or end)
    _, last = metrics.latest_period(db, brand_id)
    if custom:
        try:
            first = date.fromisoformat(start) if start else last
            final = date.fromisoformat(end) if end else last
        except ValueError as exc:
            raise HTTPException(400, "start / end 需为 YYYY-MM-DD 格式") from exc
        if first > final:
            first, final = final, first
        if (final - first).days > 366:
            raise HTTPException(400, "时间跨度最长 366 天")
    else:
        final = last
        first = last - timedelta(days=max(1, days) - 1)
    wf = {**f, "start": first, "end": final}

    kpi = metrics.mention_stats(db, brand_id, **wf)
    trend = metrics.daily_series(db, brand_id, first, final, **f)

    # 平台维度：只列有采集数据的平台（组内指标不受平台筛选影响，便于对比）
    active = [
        r[0]
        for r in db.query(m.AnswerRecord.platform_code)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .distinct()
        .all()
        if r[0]
    ]
    name_map = {p.code: p.name for p in db.query(m.Platform).all()}
    gf = {k: v for k, v in wf.items() if k != "platforms"}
    platforms = []
    for code in active:
        pm = metrics.mention_stats(db, brand_id, platform=code, **gf)
        platforms.append(
            {
                "platform": code,
                "name": name_map.get(code, code),
                **pm.as_dict(),
            }
        )
    platforms.sort(key=lambda x: x["exposure"], reverse=True)

    # 平台 × 日期 每日序列（曝光效果分数趋势热力图数据源，9.36）；
    # daily_series 跳过无采集的日期，前端按 trend_dates 补空格
    pf = {k: v for k, v in f.items() if k != "platforms"}
    trend_dates = [(first + timedelta(days=i)).isoformat() for i in range((final - first).days + 1)]
    platform_trends = [
        {
            "platform": code,
            "name": name_map.get(code, code),
            "values": metrics.daily_series(db, brand_id, first, final, platform=code, **pf),
        }
        for code in active
    ]

    # 排名分布：与 KPI 同源（同一批样本、同一区间）
    q = _apply_filters_pub(db.query(m.AnswerRecord), brand_id, **wf)
    answers_all = q.all()
    buckets = {"TOP1": 0, "TOP2": 0, "TOP3": 0, "TOP4-5": 0, "未提及": 0}
    for a in answers_all:
        if not a.mentioned or not a.rank:
            buckets["未提及"] += 1
        elif a.rank <= 1:
            buckets["TOP1"] += 1
        elif a.rank <= 2:
            buckets["TOP2"] += 1
        elif a.rank <= 3:
            buckets["TOP3"] += 1
        else:
            buckets["TOP4-5"] += 1

    # 品牌口碑（9.43）：情感扩到 4 类（正面/负面/褒贬不一/中性），
    # 同时产出逐日情感趋势（口径与 trend 同轴，仅含有采集数据的日期）
    sen_keys = ["正面", "负面", "褒贬不一", "中性"]
    sen_map = {"positive": "正面", "negative": "负面", "mixed": "褒贬不一"}
    sentiment = {k: 0 for k in sen_keys}
    sen_trend = {k: {} for k in sen_keys}
    for a in answers_all:
        key = sen_map.get(a.sentiment, "中性")
        sentiment[key] += 1
        day = a.collected_at.date().isoformat()
        sen_trend[key][day] = sen_trend[key].get(day, 0) + 1
    axis = [t["date"] for t in trend]
    sentiment_trend = {"dates": axis, **{k: [sen_trend[k].get(d, 0) for d in axis] for k in sen_keys}}

    # 竞品对比（9.42）：competitor_rows 榜单 + competitor_trends 逐日序列，
    # 与 trend 同一区间/维度口径，逐点对齐（当天无样本给 null，前端断线处理）
    competitor_rows = metrics.competitor_metrics(db, brand_id, **wf)
    own_map = {t["date"]: t for t in trend}
    axis = [t["date"] for t in trend]
    competitor_trends = []
    for c in competitor_rows:
        if c["is_own"]:
            series_map = own_map
        else:
            series = metrics.daily_series(
                db, brand_id, first, final, competitor_name=c["competitor_name"], **f
            )
            series_map = {s["date"]: s for s in series}

        def _pick(key: str, zero_as_null: bool = False) -> list:
            vals = []
            for dt in axis:
                row = series_map.get(dt)
                if row is None:
                    vals.append(None)
                else:
                    v = row.get(key)
                    vals.append(None if (zero_as_null and not v) else v)
            return vals

        competitor_trends.append(
            {
                "competitor_id": c["competitor_id"],
                "competitor_name": c["competitor_name"],
                "is_own": bool(c["is_own"]),
                "values": _pick("exposure"),
                "avg_rank": _pick("avg_rank", zero_as_null=True),
                "score": _pick("score"),
            }
        )

    # 筛选器可选项（与概览同口径）
    plat_counts = dict(
        db.query(m.AnswerRecord.platform_code, func.count(m.AnswerRecord.id))
        .filter(m.AnswerRecord.brand_id == brand_id, m.AnswerRecord.platform_code.isnot(None))
        .group_by(m.AnswerRecord.platform_code)
        .all()
    )
    platform_options = [
        {"code": code, "name": name_map.get(code) or _platform_label(code), "sample_count": int(n)}
        for code, n in sorted(plat_counts.items(), key=lambda kv: kv[1], reverse=True)
        if code
    ]
    group_options = [
        {
            "id": g.id,
            "title_name": g.title_name,
            "prompt_count": db.query(m.Prompt).filter(m.Prompt.group_id == g.id).count(),
        }
        for g in db.query(m.PromptGroup)
        .filter(m.PromptGroup.brand_id == brand_id)
        .order_by(m.PromptGroup.created_at)
        .all()
    ]

    domains = _domain_rank_rows(db, brand_id)
    articles = _article_rank_rows(db, brand_id, titles="bg")
    kw_key = (
        brand_id,
        first.isoformat(),
        final.isoformat(),
        tuple(sorted(sel_platforms or [])),
        tuple(sorted(sel_groups or [])),
    )
    protect = [brand.brand_name] + [c["competitor_name"] for c in competitor_rows]
    keywords = _keyword_stats(answers_all, kw_key, protect_names=protect)
    return {
        "kpi": kpi.as_dict(),
        "trend": trend,
        "trend_dates": trend_dates,
        "platform_trends": platform_trends,
        "platforms": platforms,
        "competitors": competitor_rows,
        "competitor_trends": competitor_trends,
        "rank_distribution": [{"label": k, "count": v} for k, v in buckets.items()],
        "sentiment": [{"label": k, "count": v} for k, v in sentiment.items()],
        "reputation": {"sentiment_trend": sentiment_trend, "keywords": keywords},
        "domains": domains,
        "articles": articles,
        "quality": metrics.quality(db, brand_id),
        "range": {
            "start": first.isoformat(),
            "end": final.isoformat(),
            "days": (final - first).days + 1,
            "custom": custom,
        },
        "filters": {"platforms": sel_platforms, "groups": sel_groups, "prompt_id": sel_prompt},
        "filter_options": {"platforms": platform_options, "groups": group_options},
    }


@router.get("/alerts/trends")
def alert_trends(brand_id: str, db: Session = Depends(get_db)):
    """概览页点击 KPI 时的弹出趋势（按平台拆），全部实算。"""
    _brand_or_404(db, brand_id)
    start, last = metrics.latest_period(db, brand_id)
    start = max(start, last - timedelta(days=13))
    active = [
        r[0]
        for r in db.query(m.AnswerRecord.platform_code)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .distinct()
        .all()
        if r[0]
    ]
    name_map = {p.code: p.name for p in db.query(m.Platform).all()}
    out = []
    for code in active:
        series = metrics.daily_series(db, brand_id, start, last, platform=code)
        out.append({"platform": code, "name": name_map.get(code, code), "values": series})
    return {"list": out}


# --------------------------------------------------------------------------
# 提问 / 分组
# --------------------------------------------------------------------------
@router.get("/prompt-groups")
def prompt_groups(brand_id: str, db: Session = Depends(get_db)):
    _brand_or_404(db, brand_id)
    brand = db.query(m.Brand).get(brand_id)
    # 提问未单独配置平台时的生效配置：品牌采集平台（再空 = 全部启用平台）
    brand_plats = [_platform_label(c) for c in (brand.collect_platforms or [])]
    items = []
    for g in (
        db.query(m.PromptGroup)
        .filter(m.PromptGroup.brand_id == brand_id)
        .order_by(m.PromptGroup.created_at)
        .all()
    ):
        data = _prompt_row(g)
        # 模型配置：聚合组内提问配置的平台（去重）；全空 = 跟随品牌配置
        union: list[str] = []
        for (pls,) in (
            db.query(m.Prompt.platforms).filter(m.Prompt.group_id == g.id).all()
        ):
            for c in pls or []:
                if c and c not in union:
                    union.append(c)
        data["platform_labels"] = (
            [_platform_label(c) for c in union] if union else brand_plats
        )
        data["platform_codes"] = union or list(brand.collect_platforms or [])
        data.update({
            "prompt_count": db.query(m.Prompt).filter(m.Prompt.group_id == g.id).count(),
            "creator_name": g.creator_name,
        })
        items.append(data)
    return {"list": items, "total": len(items)}


@router.get("/prompts")
def prompts(
    brand_id: str,
    group_id: Optional[str] = None,
    status: Optional[int] = None,
    page: int = 1,
    page_size: int = 50,
    db: Session = Depends(get_db),
):
    _brand_or_404(db, brand_id)
    brand = db.query(m.Brand).get(brand_id)
    # 提问未单独配置平台时的生效配置：品牌采集平台（再空 = 全部启用平台）
    brand_plats = [_platform_label(c) for c in (brand.collect_platforms or [])]
    q = db.query(m.Prompt).filter(m.Prompt.brand_id == brand_id)
    if group_id:
        q = q.filter(m.Prompt.group_id == group_id)
    if status is not None:
        q = q.filter(m.Prompt.status == status)
    total = q.count()
    items = (
        q.order_by(m.Prompt.created_at.desc(), m.Prompt.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    group_names = {g.id: g.title_name for g in db.query(m.PromptGroup).filter(m.PromptGroup.brand_id == brand_id).all()}
    classification_ids = {
        int(p.classification_id or 0) for p in items if int(p.classification_id or 0)
    }
    classification_names = {
        int(c.id): c.name
        for c in (
            db.query(m.BrandCategory).filter(m.BrandCategory.id.in_(classification_ids)).all()
            if classification_ids else []
        )
    }
    # 批量预取标签，消除逐条 N+1
    ids = [p.id for p in items]
    tag_rows = (
        db.query(m.PromptTagRel.prompt_id, m.PromptTag)
        .join(m.PromptTag, m.PromptTag.id == m.PromptTagRel.tag_id)
        .filter(m.PromptTagRel.prompt_id.in_(ids))
        .all()
    )
    tags_map: dict[str, list] = {}
    for pid, t in tag_rows:
        tags_map.setdefault(pid, []).append(row(t))
    # 真实采集记录数（剔除 demo 回填）：提问明细据此判断"从未成功采集过"，默认勾选可分配
    real_map: dict[str, int] = {}
    success_plat_map: dict[str, set[str]] = {}
    today_start = now_cn().replace(hour=0, minute=0, second=0, microsecond=0)
    if ids:
        real_rows = (
            db.query(m.AnswerRecord.prompt_id, func.count(m.AnswerRecord.id))
            .filter(
                m.AnswerRecord.brand_id == brand_id,
                m.AnswerRecord.prompt_id.in_(ids),
                func.coalesce(m.AnswerRecord.surface, "") != "demo",
            )
            .group_by(m.AnswerRecord.prompt_id)
            .all()
        )
        real_map = {pid: int(cnt) for pid, cnt in real_rows}
        # 今日已成功的平台（非 demo）：渠道状态按自然日重置，昨日成功仍需今日重采。
        plat_rows = (
            db.query(m.AnswerRecord.prompt_id, m.AnswerRecord.platform_code)
            .filter(
                m.AnswerRecord.brand_id == brand_id,
                m.AnswerRecord.prompt_id.in_(ids),
                m.AnswerRecord.collected_at >= today_start,
                func.coalesce(m.AnswerRecord.surface, "") != "demo",
                m.AnswerRecord.platform_code.isnot(None),
                m.AnswerRecord.platform_code != "",
            )
            .distinct()
            .all()
        )
        for pid, code in plat_rows:
            if pid and code:
                success_plat_map.setdefault(pid, set()).add(code)
    # 最近一次真实采集尝试是否失败（看采集批次明细，近 3 天）：失败 → 前端默认勾选
    last_failed: set[str] = set()
    if ids:
        recent_runs = (
            db.query(m.CollectionRun.details)
            .filter(m.CollectionRun.brand_id == brand_id,
                    m.CollectionRun.started_at >= now_cn() - timedelta(days=3))
            .order_by(m.CollectionRun.started_at.desc())
            .limit(80)
            .all()
        )
        last_attempt: dict[str, str] = {}
        for (details,) in recent_runs:
            for d in (details or []):
                pid, st = d.get("prompt_id"), d.get("status")
                if pid and st and pid not in last_attempt:
                    last_attempt[pid] = st
        # 最近一次尝试只要不是 success（failed/skipped 等都算未成功）→ 前端默认勾选
        last_failed = {pid for pid, st in last_attempt.items() if st != "success"}
    result = []
    for p in items:
        data = _prompt_row(p)
        data.update(
            {
                # 关键补齐：抓包 prompts_019.json 每个 prompt 都带 creator_name
                "creator_id": p.creator_id or "",
                "creator_name": p.creator_name or "",
                "status_text": PROMPT_STATUS.get(p.status, str(p.status)),
                "group_name": group_names.get(p.group_id, ""),
                "classification_name": classification_names.get(int(p.classification_id or 0), ""),
                "real_sample_count": real_map.get(p.id, 0),
                "last_failed": p.id in last_failed,
                "tags": tags_map.get(p.id, []),
                # 模型配置：该提问配置的采集平台；空 = 跟随品牌配置
                "platform_labels": [_platform_label(c) for c in (p.platforms or [])] or brand_plats,
                # 原始平台 code（与 platform_labels 一一对应；前端多选筛选用）
                "platform_codes": list(p.platforms or []) or list(brand.collect_platforms or []),
                # 各平台采集结果：success=已有真实回答；failed=尚未成功（后台模型配置标红）
                "platform_collect_status": {
                    c: ("success" if c in success_plat_map.get(p.id, set()) else "failed")
                    for c in (list(p.platforms or []) or list(brand.collect_platforms or []))
                },
            }
        )
        result.append(data)
    return {"prompts": result, "total": total, "page": page, "page_size": page_size}


# --------------------------------------------------------------------------
# 回答记录
# --------------------------------------------------------------------------
@router.get("/records")
def records(
    brand_id: str,
    platform: Optional[str] = None,
    surface: Optional[str] = None,
    prompt_id: Optional[str] = None,
    day: Optional[str] = None,
    platforms: Optional[str] = None,
    groups: Optional[str] = None,
    start: Optional[str] = None,
    end: Optional[str] = None,
    page: int = 1,
    page_size: int = 20,
    db: Session = Depends(get_db),
):
    q = db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id)
    if platform:
        q = q.filter(m.AnswerRecord.platform_code == platform)
    # 多平台过滤（9.43）：洞察分析回答证据 Tab 接筛选用，逗号分隔
    if platforms:
        codes = [x.strip() for x in platforms.split(",") if x.strip()]
        if codes:
            q = q.filter(m.AnswerRecord.platform_code.in_(codes))
    # 分组过滤（9.43）：按提问分组展开为 prompt_id 集合，逗号分隔
    if groups:
        gids = [x.strip() for x in groups.split(",") if x.strip()]
        if gids:
            pids = [r[0] for r in db.query(m.Prompt.id).filter(m.Prompt.group_id.in_(gids)).all()]
            # 分组下无提问时返回空集，而不是退化为全量
            q = q.filter(m.AnswerRecord.prompt_id.in_(pids)) if pids else q.filter(m.AnswerRecord.id == "")
    # 时间范围（9.43）：与洞察分析的时间筛选同口径，start/end 为 YYYY-MM-DD（end 含当日）
    # 通道过滤（9.28）：surface=api|browser，校准/分开报用
    if surface:
        q = q.filter(m.AnswerRecord.surface == surface)
    if prompt_id:
        q = q.filter(m.AnswerRecord.prompt_id == prompt_id)
    # 单日过滤（9.36）：热力图点格子跳转「每日追踪记录」用
    if day:
        try:
            d0 = datetime.strptime(day, "%Y-%m-%d").date()
            q = q.filter(
                m.AnswerRecord.collected_at >= datetime(d0.year, d0.month, d0.day),
                m.AnswerRecord.collected_at < datetime(d0.year, d0.month, d0.day) + timedelta(days=1),
            )
        except ValueError:
            pass
    if start:
        try:
            d0 = datetime.strptime(start, "%Y-%m-%d").date()
            q = q.filter(m.AnswerRecord.collected_at >= datetime(d0.year, d0.month, d0.day))
        except ValueError:
            pass
    if end:
        try:
            d1 = datetime.strptime(end, "%Y-%m-%d").date()
            q = q.filter(m.AnswerRecord.collected_at < datetime(d1.year, d1.month, d1.day) + timedelta(days=1))
        except ValueError:
            pass
    total = q.count()
    averages = metrics.record_filter_averages(q, sample_count=total)
    items = (
        q.order_by(m.AnswerRecord.collected_at.desc())
        .offset((page - 1) * page_size)
        .limit(page_size)
        .all()
    )
    result = []
    for rec in items:
        data = _record_row(rec)
        data["citations"] = [
            row(x) for x in db.query(m.Citation).filter(m.Citation.answer_id == rec.id).all()
        ]
        result.append(data)
    # 「关联文章链接」匹配：拿每条信源 URL 去比对内容管理里登记的发布链接。
    # 只按 URL（标题会变，不适合做口径），规则与 article_link_citations 一致：
    # 相等（忽略尾斜杠）、或以登记 URL 开头接 ? / #。
    if result:
        link_rows = (
            db.query(m.ArticleLink.id, m.ArticleLink.url)
            .filter(m.ArticleLink.brand_id == brand_id)
            .all()
        )
        bases = []
        for link_id, link_url in link_rows:
            base = (link_url or "").strip().rstrip("/").lower()
            if base:
                bases.append((link_id, base))
        for data in result:
            matched: set[str] = set()
            for cite in data.get("citations") or []:
                cu = (cite.get("url") or "").strip().lower()
                hit = False
                if cu:
                    for link_id, base in bases:
                        if (cu == base or cu == base + "/" or cu.startswith(base + "?")
                                or cu.startswith(base + "/?")
                                or cu.startswith(base + "#")):
                            matched.add(link_id)
                            hit = True
                cite["article_link_match"] = hit
            data["article_link_count"] = len(matched)
    return {
        "list": result,
        "total": total,
        "page": page,
        "page_size": page_size,
        "averages": averages,
    }


# --------------------------------------------------------------------------
# 预览弹窗：品牌排名与提及次数（从回答正文解析）
# --------------------------------------------------------------------------
_MENTION_ALIAS_SPLIT = re.compile(r"[,，;；、]")


def _mention_aliases(name: str, alias: str) -> list[str]:
    """品牌名 + 别名（逗号/分号/顿号分隔），去重并按长度倒序，长名优先。"""
    raw = ",".join([name or "", alias or ""])
    return sorted({x.strip() for x in _MENTION_ALIAS_SPLIT.split(raw)
                   if x.strip() and len(x.strip()) >= 2},
                  key=len, reverse=True)


def _mention_regex_piece(alias: str) -> str:
    """英文/数字品牌加词边界，避免 Cisco 命中 Ciscolive 这类词内子串。"""
    piece = re.escape(alias)
    head, tail = alias[:1], alias[-1:]
    if head.isascii() and head.isalnum():
        piece = r"(?<![A-Za-z0-9])" + piece
    if tail.isascii() and tail.isalnum():
        piece = piece + r"(?![A-Za-z0-9])"
    return piece


def _brand_mention_dictionary(db: Session, target_brand_id: str):
    """识别词典：当前品牌 + 该品牌配置的竞品（含名称/别名）。

    只覆盖这条回答所属品牌的竞品范围，不把系统里其他品牌的名称算进来；
    竞品名单里没有的陌生品牌无法识别。目标品牌先占位，避免别名被竞品抢走。
    """
    entries: dict[str, tuple[str, bool]] = {}
    target_name = ""

    def add(name: str, alias: str, display: str, is_target: bool) -> None:
        for item in _mention_aliases(name, alias):
            entries.setdefault(item.lower(), (display, is_target))

    target = db.get(m.Brand, target_brand_id) if target_brand_id else None
    if target and target.deleted_at is None:
        target_name = (target.brand_name or "").strip()
        add(target.brand_name or "", target.alias or "", target_name, True)
        competitors = (
            db.query(m.Competitor)
            .filter(m.Competitor.brand_id == target.id)
            .all()
        )
        for c in competitors:
            display = (c.name or "").strip()
            if display:
                add(c.name or "", c.alias or "", display, False)
    return entries, target_name


_BRAND_EXTRACT_CACHE: dict[tuple[str, str], list[str]] = {}
_BRAND_EXTRACT_LOCK = threading.Lock()
_BRAND_EXTRACT_SYSTEM = (
    "你是信息抽取助手。只从用户给出的 AI 回答正文中抽取被提到的品牌/厂商/公司名称，"
    "按首次出现顺序返回 JSON 数组。规则：\n"
    "1) 只输出正文里真实出现的名称，不要补充或编造；\n"
    "2) 每条只写品牌名本身，不要写描述；\n"
    "3) 同一品牌只出现一次；\n"
    "4) 只输出 JSON 数组，例如 [\"华为\", \"新华三\"]，不要输出解释或 Markdown。"
)


def _clean_brand_name(name: str) -> str:
    name = re.sub(r"[（(].*?[）)]", "", str(name or ""))
    name = re.sub(r"^\s*\d+[.、)]\s*", "", name)
    return name.strip(" \t\r\n:：,，.。;；、-—*#")


def _parse_brand_names(reply: str) -> list[str]:
    """解析 AI 返回的 JSON 数组；模型偶尔带代码块/解释，尽量容错。"""
    raw = (reply or "").strip()
    raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.I | re.S).strip()
    data = None
    try:
        data = json.loads(raw)
    except ValueError:
        match = re.search(r"\[[\s\S]*\]", raw)
        if match:
            try:
                data = json.loads(match.group(0))
            except ValueError:
                data = None
    if isinstance(data, dict):
        data = data.get("brands") or data.get("names") or []
    if not isinstance(data, list):
        return []
    out: list[str] = []
    for item in data:
        if isinstance(item, str):
            name = _clean_brand_name(item)
        elif isinstance(item, dict):
            name = _clean_brand_name(
                str(item.get("name") or item.get("brand") or ""))
        else:
            name = ""
        if name and name not in out:
            out.append(name)
    return out[:50]


def _ai_extract_brands(db: Session, rec: m.AnswerRecord, text: str) -> list[str]:
    """用品牌已配置的 AI 接口从正文抽品牌名；失败或未配置时返回空列表。

    结果按（回答 id + 正文哈希）缓存在内存里，同一回答再次预览不再调用。
    """
    if not text.strip():
        return []
    key = (rec.id, hashlib.sha1(text.encode("utf-8")).hexdigest())
    with _BRAND_EXTRACT_LOCK:
        if key in _BRAND_EXTRACT_CACHE:
            return list(_BRAND_EXTRACT_CACHE[key])
    try:
        from .admin import _call_llm, _pick_gen_platform
        provider = _pick_gen_platform(db, rec.brand_id or "")
        if not provider:
            return []
        reply = _call_llm(db, rec.brand_id or "", provider,
                          _BRAND_EXTRACT_SYSTEM, text[:8000], timeout=25)
        names = _parse_brand_names(reply)
    except Exception:  # noqa: BLE001 抽取失败退回主品牌+竞品匹配
        return []
    with _BRAND_EXTRACT_LOCK:
        if len(_BRAND_EXTRACT_CACHE) >= 1000:
            _BRAND_EXTRACT_CACHE.clear()
        _BRAND_EXTRACT_CACHE[key] = names
    return list(names)


@router.get("/records/{answer_id}/brand-mentions")
def record_brand_mentions(answer_id: str, db: Session = Depends(get_db)):
    """预览弹窗「品牌排名与提及」卡片。

    - 品牌：AI 从正文抽取的品牌 + 当前品牌（含别名）+ 该品牌的竞品（含别名）；
    - 排名：按正文首次出现位置，1 开始；本品牌未出现时 rank=0 排最后；
    - 提及次数：名称/别名在正文中的出现次数（长别名优先、不重叠）。
    """
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "回答记录不存在")
    _assert_brand_access(rec.brand_id or "")
    text = rec.answer_text or ""
    entries, target_name = _brand_mention_dictionary(db, rec.brand_id or "")
    ai_names = _ai_extract_brands(db, rec, text)
    for name in ai_names:
        clean = (name or "").strip()
        if len(clean) >= 2:
            entries.setdefault(clean.lower(),
                               (clean, bool(target_name) and clean == target_name))
    if not text.strip():
        rows = ([{"name": target_name, "rank": 0, "count": 0,
                  "is_target": True, "first_pos": -1}] if target_name else [])
        return {"answer_id": answer_id, "target_brand": target_name,
                "source": "empty", "brands": rows}
    found: dict[str, dict] = {}
    if entries:
        aliases = sorted(entries, key=len, reverse=True)
        pattern = re.compile(
            "|".join(_mention_regex_piece(a) for a in aliases), re.IGNORECASE)
        last_name = ""
        last_end = -1
        for match in pattern.finditer(text):
            key = (match.group(0) or "").strip().lower()
            display, is_target = entries.get(key, ("", False))
            if not display:
                continue
            row = found.get(display)
            if row is None:
                found[display] = {"name": display, "rank": 0, "count": 1,
                                  "is_target": is_target,
                                  "first_pos": match.start()}
                last_name, last_end = display, match.end()
                continue
            # 「中文名（英文名）」这类紧邻重复只算一次提及。
            gap = text[last_end:match.start()] if last_name == display and last_end >= 0 else None
            if (gap is not None and len(gap) <= 12
                    and re.fullmatch(r"[\s（）()\[\]【】/／:：]*", gap)):
                last_end = max(last_end, match.end())
                continue
            row["count"] += 1
            last_name, last_end = display, match.end()
    rows = sorted(found.values(), key=lambda x: (x["first_pos"], x["name"]))
    for i, row in enumerate(rows, start=1):
        row["rank"] = i
    if target_name:
        target_row = next((x for x in rows if x["name"] == target_name), None)
        if target_row is None:
            rows.append({"name": target_name, "rank": 0, "count": 0,
                         "is_target": True, "first_pos": -1})
        else:
            target_row["is_target"] = True
    return {"answer_id": answer_id, "target_brand": target_name,
            "source": "ai" if ai_names else "rules", "brands": rows}


@router.get("/records/export")
def export_records_json(request: Request, brand_id: str, prompt_id: str = "",
                        platform: str = "", start: str = "", end: str = "",
                        range_key: str = Query("", alias="range"),
                        page: int = 1, size: int = 20,
                        db: Session = Depends(get_db)):
    """公开接口：按回答记录页的筛选条件分页导出问答 JSON。

    不带日期条件时沿用页面默认值「今天」；range=all 表示「全部时间」；
    page 页码从 1 开始，size 每页条数（默认 20，最多 20）。
    字段：问题名称 / AI 原生分享链接 / 本地分享链接 / 截图 / 问答内容 / 信源列表。
    """
    _brand_or_404(db, brand_id)
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 20), 20))
    rk = range_key.strip().lower() if isinstance(range_key, str) else ""
    if rk == "all":
        start = end = ""
    elif not start and not end:
        today = now_cn().strftime("%Y-%m-%d")
        start = end = today
    q = db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id)
    if prompt_id:
        q = q.filter(m.AnswerRecord.prompt_id == prompt_id)
    if platform:
        q = q.filter(m.AnswerRecord.platform_code == platform)
    if start:
        try:
            d0 = datetime.strptime(start, "%Y-%m-%d").date()
            q = q.filter(m.AnswerRecord.collected_at >= datetime(
                d0.year, d0.month, d0.day))
        except ValueError:
            pass
    if end:
        try:
            d1 = datetime.strptime(end, "%Y-%m-%d").date()
            q = q.filter(m.AnswerRecord.collected_at < datetime(
                d1.year, d1.month, d1.day) + timedelta(days=1))
        except ValueError:
            pass
    total = q.count()
    rows = (q.order_by(m.AnswerRecord.collected_at.desc())
            .offset((page - 1) * size).limit(size).all())

    # 线上由 nginx 对外暴露 /api/*，容器内 app 的 root_path=/geomonitor；
    # 这里按 Host + scheme 拼公开地址，避免带上 root_path 导致链接 404。
    host = request.headers.get("host") or request.url.netloc
    base = f"{request.url.scheme}://{host}".rstrip("/")

    def _abs(u: str) -> str:
        raw = (u or "").strip()
        if not raw:
            return ""
        return base + raw if raw.startswith("/") else raw

    cite_map: dict[str, list[dict]] = {}
    ids = [r.id for r in rows]
    if ids:
        for c in (db.query(m.Citation)
                  .filter(m.Citation.answer_id.in_(ids)).all()):
            cite_map.setdefault(c.answer_id, []).append({
                "title": c.title or "",
                "url": c.url or "",
                "domain": c.domain or "",
                "is_own": bool(c.is_own),
            })

    from ..share_snapshot import page_png
    items = []
    for r in rows:
        has_snap = page_png(r.id) is not None
        items.append({
            "id": r.id,
            "query": r.query_str or "",
            "ai_share_url": r.share_url or "",
            "local_share_url": (f"{base}/api/share-snapshots/{r.id}"
                                if has_snap else ""),
            "screenshot": (f"{base}/api/share-snapshots/{r.id}/page.png"
                           if has_snap else _abs(r.share_thumb or "")),
            "answer": r.answer_text or "",
            "citations": cite_map.get(r.id, []),
        })
    return {
        "brand_id": brand_id,
        "filters": {"prompt_id": prompt_id, "platform": platform,
                    "start": start, "end": end},
        "page": page,
        "size": size,
        "pages": (total + size - 1) // size,
        "total": total,
        "returned": len(items),
        "list": items,
    }


@router.get("/share-snapshots/{record_id}")
def public_share_snapshot(record_id: str, db: Session = Depends(get_db)):
    """公开访问的本地分享页快照（按原始像素显示整页截图）。"""
    rec = db.get(m.AnswerRecord, record_id)
    if not rec:
        raise HTTPException(404, "record not found")
    from ..share_snapshot import page_html
    page = page_html(record_id, rec.query_str or "分享页")
    if page is None:
        raise HTTPException(404, "本地快照尚未生成")
    return HTMLResponse(page, headers={"Cache-Control": "no-store"})


@router.get("/share-snapshots/{record_id}/page.png")
def public_share_snapshot_png(record_id: str, db: Session = Depends(get_db)):
    """公开访问的本地分享页完整截图。"""
    rec = db.get(m.AnswerRecord, record_id)
    if not rec:
        raise HTTPException(404, "record not found")
    from ..share_snapshot import page_png
    png = page_png(record_id)
    if png is None:
        raise HTTPException(404, "本地快照尚未生成")
    return FileResponse(png, media_type="image/png",
                        headers={"Cache-Control": "no-store"})


@router.get("/records/{answer_id}")
def record_detail(answer_id: str, db: Session = Depends(get_db)):
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec:
        raise HTTPException(404, "record not found")
    _assert_brand_access(rec.brand_id or "")
    data = _record_row(rec)
    data["citations"] = [
        row(x) for x in db.query(m.Citation).filter(m.Citation.answer_id == answer_id).all()
    ]
    prompt = db.get(m.Prompt, rec.prompt_id) if rec.prompt_id else None
    data["prompt"] = _prompt_row(prompt) if prompt else None
    cards = db.query(m.ProductCard).filter(m.ProductCard.answer_id == answer_id).all()
    data["product_cards"] = [row(c) for c in cards]
    return data


# --------------------------------------------------------------------------
# 回答页面截图（代表性证据）
# --------------------------------------------------------------------------
_SCREENSHOT_ROOT = Path(__file__).resolve().parents[3]  # 项目根 D:\htdocs\Agent-Ai\Ai-answerbit
_SCREENSHOT_EXTS = {".png", ".jpg", ".jpeg", ".webp"}


@router.get("/answers/{answer_id}/screenshot")
def answer_screenshot(answer_id: str, db: Session = Depends(get_db)):
    """返回回答采集时的原始页面截图（浏览器通道落盘，screenshot_path）。

    安全校验：仅允许项目根目录下、白名单后缀的图片文件，防目录穿越。
    """
    rec = db.get(m.AnswerRecord, answer_id)
    if not rec or not (rec.screenshot_path or "").strip():
        raise HTTPException(404, "screenshot not found")
    _assert_brand_access(rec.brand_id or "")
    raw = Path(rec.screenshot_path.strip())
    candidates = [raw] if raw.is_absolute() else [_SCREENSHOT_ROOT / raw, _SCREENSHOT_ROOT / "backend" / raw]
    for cand in candidates:
        try:
            p = cand.resolve()
        except OSError:
            continue
        if (
            p.is_file()
            and p.suffix.lower() in _SCREENSHOT_EXTS
            and _SCREENSHOT_ROOT.resolve() in p.parents
        ):
            return FileResponse(p, media_type=f"image/{p.suffix.lstrip('.').lower().replace('jpg', 'jpeg')}")
    raise HTTPException(404, "screenshot file missing")


# --------------------------------------------------------------------------
# 商品卡
# --------------------------------------------------------------------------
@router.get("/products/flow")
def product_flow(brand_id: str, db: Session = Depends(get_db)):
    """商品卡快照 + 回答运行层。

    与旧版的区别：
      - 不再用 none_exp = total * 0.18 凭空造「不含商品卡」数量；
      - 含卡判定以 ``product_card_answers`` 出现记录为准（P0-A）；
      - 历史卡没有出现记录时才回退到 ``product_cards.answer_id`` /
        ``product_cards.group_id``；
      - 回答运行层（runs_*）与 MCP ``product_card_stats`` 同口径。
    """
    _brand_or_404(db, brand_id)
    cards = db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id).all()
    stores = (
        db.query(m.Store)
        .filter(m.Store.brand_id == brand_id)
        .order_by(m.Store.exposure_count.desc())
        .all()
    )

    own = [c for c in cards if c.card_type == "own"]
    other = [c for c in cards if c.card_type != "own"]
    own_exp = sum(c.exposure_count or 0 for c in own)
    other_exp = sum(c.exposure_count or 0 for c in other)

    card_types = [
        {"name": "本品牌商品卡", "count": len(own), "type": "own"},
        {"name": "竞品商品卡", "count": len(other), "type": "other"},
    ]

    # 回答运行层：商品卡是快照，不按时间过滤；回答取全量。
    linked_any = product_card_service.linked_answer_ids(db, brand_id)
    linked_own = product_card_service.linked_answer_ids(db, brand_id, own_only=True)
    appeared_ids = product_card_service.appeared_card_ids(db, brand_id)
    appearance_groups: dict[str, set[str]] = {}
    for cid, gid in (
        db.query(m.ProductCardAnswer.card_id, m.ProductCardAnswer.group_id)
        .join(m.ProductCard, m.ProductCardAnswer.card_id == m.ProductCard.id)
        .filter(m.ProductCard.brand_id == brand_id,
                m.ProductCardAnswer.group_id.isnot(None))
        .all()
    ):
        if cid and gid:
            appearance_groups.setdefault(gid, set()).add(cid)
    run_rows = (
        db.query(m.AnswerRecord.id, m.Prompt.group_id)
        .outerjoin(m.Prompt, m.AnswerRecord.prompt_id == m.Prompt.id)
        .filter(m.AnswerRecord.brand_id == brand_id)
        .all()
    )
    runs_total = len(run_rows)
    runs_with_card = sum(1 for rid, _ in run_rows if rid in linked_any)
    runs_own_card = sum(1 for rid, _ in run_rows if rid in linked_own)
    runs_competitor_only = runs_with_card - runs_own_card
    runs_without_card = max(0, runs_total - runs_with_card)

    groups = db.query(m.PromptGroup).filter(m.PromptGroup.brand_id == brand_id).all()
    group_rows = []
    for g in groups:
        # 分组卡数按出现记录归组；无出现记录的历史卡才回退到实体 group_id。
        gcard_ids = set(appearance_groups.get(g.id, set())) | {
            c.id for c in cards
            if c.id not in appeared_ids and c.group_id == g.id
        }
        gcards = [c for c in cards if c.id in gcard_ids]
        grows = [rid for rid, gid in run_rows if gid == g.id]
        g_with = sum(1 for rid in grows if rid in linked_any)
        group_rows.append(
            {
                "id": g.id,
                "name": g.title_name,
                "count": db.query(m.Prompt).filter(m.Prompt.group_id == g.id).count(),
                "card_count": len(gcards),
                "exposure": sum(c.exposure_count or 0 for c in gcards),
                "runs_total": len(grows),
                "runs_with_card": g_with,
                "runs_without_card": max(0, len(grows) - g_with),
            }
        )

    products = sorted(
        [
            {
                "name": c.product_name,
                "brand_name": c.brand_name,
                "exposure": c.exposure_count,
                "position": c.position,
                "type": c.card_type,
            }
            for c in cards
        ],
        key=lambda x: x["exposure"] or 0,
        reverse=True,
    )

    observations = sorted({c.created_at for c in cards if c.created_at})
    positions = [c.position for c in cards if c.position]
    return {
        "groups": group_rows,
        "card_types": card_types,
        "products": products,
        "stores": [{"name": s.name, "exposure": s.exposure_count} for s in stores],
        "summary": {
            "card_count": len(cards),
            "own_count": len(own),
            "other_count": len(other),
            "own_exposure": own_exp,
            "other_exposure": other_exp,
            "own_share": round(own_exp / (own_exp + other_exp) * 100, 2) if (own_exp + other_exp) else 0,
            "avg_position": round(sum(positions) / len(positions), 2) if positions else 0,
            "reach_stores": sum(1 for s in stores if (s.exposure_count or 0) > 0),
            # linked = 卡片实体有关联回答（出现记录或最新 answer_id）
            "linked_count": sum(
                1 for c in cards if c.answer_id or c.id in appeared_ids),
            "unlinked_count": sum(
                1 for c in cards if not (c.answer_id or c.id in appeared_ids)),
            # 回答运行层：与 MCP product_card_stats 同口径
            "runs_total": runs_total,
            "runs_with_card": runs_with_card,
            "runs_own_card": runs_own_card,
            "runs_competitor_only": runs_competitor_only,
            "runs_without_card": runs_without_card,
            "no_card_rate": round(runs_without_card / runs_total * 100, 2) if runs_total else 0,
            # 快照性质：让前端能如实标注"该数据来自某次采集快照"
            "snapshot_at": observations[-1].isoformat() if observations else None,
            "snapshot_count": len(observations),
            "coverage_prompts": max((c.exposure_count or 0 for c in cards), default=0),
        },
        "competitor_products": sorted(
            [
                {
                    "name": c.product_name,
                    "brand_name": c.brand_name,
                    "exposure": c.exposure_count,
                    "position": c.position,
                }
                for c in other
            ],
            key=lambda x: x["exposure"] or 0,
            reverse=True,
        ),
    }


# 按天查看时用出现快照覆盖的展示字段（不含 id/brand_id/answer_id 等归属键）
_SNAPSHOT_FIELDS = (
    "product_name", "brand_name", "shop_name", "price", "price_label",
    "sales_text", "promo_tags", "coupon_text", "image_url", "product_url",
    "shop_label", "sku_detail", "sku_id", "shop_id", "pid", "card_type",
    "widget", "raw",
)


def _snap_value(snap: dict, key: str, default=None):
    """快照里存在该键就以此为准（空字符串/0 也是当天真实值，不回退到最新值）。"""
    return snap[key] if key in snap else default


def _merge_snapshot(data: dict, snap) -> dict:
    if not isinstance(snap, dict):
        return data
    for key in _SNAPSHOT_FIELDS:
        if key in snap:
            data[key] = snap[key]
    return data


def _product_entities(cards, exposure_override=None, first_seen_override=None,
                      last_seen_override=None, snapshot_override=None):
    """商品层：商品卡按 平台+商品ID(pid) 聚合成商品实体（无 pid 退回 名称+品牌）。

    口径：曝光=各卡 exposure 合计；价格=有价卡里的最低价（对用户最优惠的报价）；
    在售店铺=卡上去重店铺列表；归属=任一张卡是 own 即记 own。
    按天查看时，曝光/首末次时间/价格/图片等由当天的出现快照覆盖。
    """
    exposure_override = exposure_override or {}
    first_seen_override = first_seen_override or {}
    last_seen_override = last_seen_override or {}
    snapshot_override = snapshot_override or {}
    ent: dict = {}
    for x in cards:
        snap = snapshot_override.get(x.id) or {}
        # 商品实体按「平台 + 商品ID」聚合；没有 pid 时也必须带平台，
        # 否则同名商品会被不同 AI 平台错误合并成一行。
        # 按天查看时，pid/名称/品牌/平台也优先用当天快照，避免商品改名后归错。
        s_pid = _snap_value(snap, "pid", x.pid)
        s_name = _snap_value(snap, "product_name", x.product_name)
        s_brand = _snap_value(snap, "brand_name", x.brand_name)
        s_platform = _snap_value(snap, "platform", x.platform_code)
        key = (
            f"{s_platform or ''}:{s_pid}"
            if s_pid
            else f"name:{s_platform or ''}:"
                 f"{(s_name or '').strip()}|{(s_brand or '').strip()}"
        )
        e = ent.get(key)
        if e is None:
            e = ent[key] = {
                "name": s_name,
                "brand_name": s_brand or "",
                "pid": s_pid or "",
                "platform": s_platform or "doubao",
                "image_url": _snap_value(snap, "image_url", x.image_url) or "",
                "sales_text": _snap_value(snap, "sales_text", x.sales_text) or "",
                "price": 0,
                "price_label": "",
                "shops": [],
                "exposure": 0,
                "card_count": 0,
                "card_type": "competitor",
                "first_seen_at": None,
                "last_seen_at": None,
                "answer_id": "",
            }
        e["exposure"] += exposure_override.get(
            x.id, x.exposure_count or 0)
        e["card_count"] += 1
        ctype = _snap_value(snap, "card_type", x.card_type) or x.card_type
        if ctype == "own":
            e["card_type"] = "own"
        seen_first = (first_seen_override.get(x.id)
                      or x.first_seen_at or x.created_at)
        seen_last = (last_seen_override.get(x.id)
                     or x.last_seen_at or x.updated_at or x.created_at)
        if seen_first and (e["first_seen_at"] is None
                           or seen_first < e["first_seen_at"]):
            e["first_seen_at"] = seen_first
        if seen_last and (e["last_seen_at"] is None
                          or seen_last > e["last_seen_at"]):
            e["last_seen_at"] = seen_last
            # 商品列表「商品卡截图」用最近一次出现的回答快照
            e["answer_id"] = x.answer_id or ""
        if not e["answer_id"] and x.answer_id:
            e["answer_id"] = x.answer_id
        price = _snap_value(snap, "price", x.price) or 0
        if price > 0 and (not e["price"] or price < e["price"]):
            e["price"] = price
            e["price_label"] = _snap_value(
                snap, "price_label", x.price_label) or ""
        e["image_url"] = (e["image_url"]
                          or (_snap_value(snap, "image_url", x.image_url) or ""))
        e["sales_text"] = (e["sales_text"]
                           or (_snap_value(snap, "sales_text", x.sales_text) or ""))
        sn = (_snap_value(snap, "shop_name", x.shop_name) or "").strip()
        if sn and sn not in [s["name"] for s in e["shops"]]:
            e["shops"].append({
                "name": sn,
                "label": _snap_value(snap, "shop_label", x.shop_label) or "",
            })
    out = list(ent.values())
    out.sort(key=lambda e: e["exposure"], reverse=True)
    # 商品卡截图：优先用该商品最近一次出现回答的本地分享页截图
    from ..share_snapshot import page_png
    for e in out:
        aid = e.get("answer_id") or ""
        e["screenshot_url"] = (
            f"/api/share-snapshots/{aid}/page.png"
            if aid and page_png(aid) else ""
        )
    return out


@router.get("/product-cards")
def product_cards(brand_id: str, start: str = "", end: str = "",
                  db: Session = Depends(get_db)):
    """商品卡列表：支持按采集日期区间筛选（与回答记录同口径，end 含当日）。

    商品卡实体本身按商品去重、只保留最新快照；按天查看时用
    product_card_answers（商品卡×回答出现记录）统计当天的曝光次数和首末次时间，
    保证“哪天采集的商品卡归哪天”。
    """
    start_dt = end_excl = None
    try:
        if start:
            d = datetime.strptime(start, "%Y-%m-%d").date()
            start_dt = datetime(d.year, d.month, d.day)
        if end:
            d = datetime.strptime(end, "%Y-%m-%d").date()
            end_excl = datetime(d.year, d.month, d.day) + timedelta(days=1)
    except ValueError:
        start_dt = end_excl = None
    ranged = bool(start_dt or end_excl)

    cards_q = db.query(m.ProductCard).filter(m.ProductCard.brand_id == brand_id)
    range_counts: dict[str, int] = {}
    range_first: dict[str, object] = {}
    range_last: dict[str, object] = {}
    snapshots: dict[str, dict] = {}
    appeared_ids: set[str] = set()
    if ranged:
        app_q = (
            db.query(
                m.ProductCardAnswer.card_id,
                func.count(m.ProductCardAnswer.id),
                func.min(m.AnswerRecord.collected_at),
                func.max(m.AnswerRecord.collected_at),
            )
            .join(m.AnswerRecord,
                  m.AnswerRecord.id == m.ProductCardAnswer.answer_id)
            .filter(m.AnswerRecord.brand_id == brand_id)
        )
        if start_dt:
            app_q = app_q.filter(m.AnswerRecord.collected_at >= start_dt)
        if end_excl:
            app_q = app_q.filter(m.AnswerRecord.collected_at < end_excl)
        app_rows = app_q.group_by(m.ProductCardAnswer.card_id).all()
        for card_id, count, first_at, last_at in app_rows:
            range_counts[card_id] = int(count or 0)
            range_first[card_id] = first_at
            range_last[card_id] = last_at
        appeared_ids = set(range_counts)

        # 每个商品在区间内“最后一次出现”的快照：历史日期只显示当时的
        # 价格/图片/销量等，今天的采集不会回写到以前的日期。
        latest_q = (
            db.query(
                m.ProductCardAnswer.card_id.label("card_id"),
                func.max(m.AnswerRecord.collected_at).label("max_at"),
            )
            .join(m.AnswerRecord,
                  m.AnswerRecord.id == m.ProductCardAnswer.answer_id)
            .filter(m.AnswerRecord.brand_id == brand_id)
        )
        if start_dt:
            latest_q = latest_q.filter(m.AnswerRecord.collected_at >= start_dt)
        if end_excl:
            latest_q = latest_q.filter(m.AnswerRecord.collected_at < end_excl)
        latest = latest_q.group_by(m.ProductCardAnswer.card_id).subquery()
        snap_q = (
            db.query(m.ProductCardAnswer.card_id,
                     m.ProductCardAnswer.snapshot)
            .join(m.AnswerRecord,
                  m.AnswerRecord.id == m.ProductCardAnswer.answer_id)
            .join(latest, and_(
                m.ProductCardAnswer.card_id == latest.c.card_id,
                m.AnswerRecord.collected_at == latest.c.max_at,
            ))
            .filter(m.AnswerRecord.brand_id == brand_id)
            .order_by(m.ProductCardAnswer.id.desc())
        )
        for card_id, snap in snap_q.all():
            if card_id in snapshots:
                continue
            if isinstance(snap, str):
                try:
                    snap = json.loads(snap)
                except (TypeError, ValueError):
                    snap = None
            if isinstance(snap, dict) and snap:
                snapshots[card_id] = snap

        # 兼容没有出现记录的历史卡：以 last_seen_at 落在区间内为准。
        seen_q = cards_q
        if start_dt:
            seen_q = seen_q.filter(m.ProductCard.last_seen_at >= start_dt)
        if end_excl:
            seen_q = seen_q.filter(m.ProductCard.last_seen_at < end_excl)
        card_ids = set(range_counts)
        card_ids.update(c.id for c in seen_q.all())
        cards = cards_q.filter(m.ProductCard.id.in_(card_ids)).all() if card_ids else []
        cards.sort(key=lambda c: range_counts.get(c.id, 1), reverse=True)
    else:
        cards = cards_q.order_by(m.ProductCard.exposure_count.desc()).all()
        appeared_ids = product_card_service.appeared_card_ids(db, brand_id)

    def exposure_of(x) -> int:
        return range_counts.get(x.id, 1) if ranged else (x.exposure_count or 0)

    def effective(x, key, default=None):
        """按天视图取当天最后一次快照；无快照才回退商品卡当前实体。"""
        if ranged and x.id in snapshots:
            return _snap_value(snapshots[x.id], key, default)
        return getattr(x, key, default)

    own = sum(exposure_of(x) for x in cards
              if effective(x, "card_type") == "own")
    competitor = sum(exposure_of(x) for x in cards
                     if effective(x, "card_type") != "own")
    priced = [(x, effective(x, "price"))
              for x in cards if (effective(x, "price") or 0) > 0]

    # 回答运行层：区间内每次采集回答是否挂了卡。
    # 含卡判定以 product_card_answers 出现记录为准（P0-A）：product_cards.answer_id
    # 只保留商品最近一次出现，不能作为唯一依据；历史卡无出现记录时回退到 answer_id。
    runs_q = db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == brand_id)
    if start_dt:
        runs_q = runs_q.filter(m.AnswerRecord.collected_at >= start_dt)
    if end_excl:
        runs_q = runs_q.filter(m.AnswerRecord.collected_at < end_excl)
    runs_total = runs_q.count()
    if ranged:
        linked_q = (
            db.query(m.ProductCardAnswer.answer_id)
            .join(m.AnswerRecord,
                  m.AnswerRecord.id == m.ProductCardAnswer.answer_id)
            .filter(m.AnswerRecord.brand_id == brand_id)
        )
        if start_dt:
            linked_q = linked_q.filter(m.AnswerRecord.collected_at >= start_dt)
        if end_excl:
            linked_q = linked_q.filter(m.AnswerRecord.collected_at < end_excl)
        linked_ids = [r[0] for r in linked_q.distinct().all()]
    else:
        linked_ids = product_card_service.linked_answer_ids(db, brand_id)
    runs_with_card = runs_q.filter(m.AnswerRecord.id.in_(linked_ids)).count() if linked_ids else 0
    runs_without_card = max(0, runs_total - runs_with_card)

    # 商品卡截图：为当前列表里还没有本地快照的回答排入后台队列，
    # 历史商品卡也会逐步补上（不阻塞本接口）。
    from ..share_snapshot import enqueue as enqueue_snapshot, page_png
    for x in cards[:60]:
        aid = x.answer_id or ""
        if aid and page_png(aid) is None:
            enqueue_snapshot(aid)

    def card_row(x) -> dict:
        data = row(x)
        if ranged:
            data = _merge_snapshot(data, snapshots.get(x.id))
            data["exposure_count"] = exposure_of(x)
            if x.id in range_first:
                data["first_seen_at"] = range_first[x.id]
            if x.id in range_last:
                data["last_seen_at"] = range_last[x.id]
        return data

    return {
        "list": [card_row(x) for x in cards],
        # 商品层：卡片按商品ID聚合后的商品实体（漏斗 提问→商品卡→商品→店铺 的"商品"）
        "products": _product_entities(
            cards,
            exposure_override=({x.id: exposure_of(x) for x in cards}
                               if ranged else None),
            first_seen_override=range_first if ranged else None,
            last_seen_override=range_last if ranged else None,
            snapshot_override=snapshots if ranged else None,
        ),
        "range": {"start": start, "end": end},
        "summary": {
            "card_count": len(cards),
            "own_exposure": own,
            "competitor_exposure": competitor,
            "own_share": round(own / (own + competitor) * 100, 2) if own + competitor else 0,
            "linked": sum(1 for c in cards if c.answer_id or c.id in appeared_ids),
            "unlinked": sum(1 for c in cards if not (c.answer_id or c.id in appeared_ids)),
            # 「不含商品卡」：窗口内回答总数 − 挂了卡的回答数（对齐企点商品GEO 漏斗）
            "runs_total": runs_total,
            "runs_with_card": runs_with_card,
            "runs_without_card": runs_without_card,
            "no_card_rate": round(runs_without_card / runs_total * 100, 2) if runs_total else 0,
            # 卡片质量口径：有图/有价/有券/有店铺 ID 的占比，用于判断采到的卡能不能复用。
            # 按天查看时与 list 使用同一份当天快照，不再读商品卡最新实体。
            "stores_count": len({
                (effective(x, "shop_name") or "").strip()
                for x in cards if (effective(x, "shop_name") or "").strip()
            }),
            "avg_price": round(
                sum(price for _x, price in priced) / len(priced), 2
            ) if priced else 0,
            "coupon_count": sum(
                1 for x in cards
                if (effective(x, "promo_tags") or "")
                or (effective(x, "coupon_text") or "")
            ),
            "image_count": sum(1 for x in cards if effective(x, "image_url")),
        },
    }


# --------------------------------------------------------------------------
# 品牌 / 竞品
# --------------------------------------------------------------------------
def _brand_data(db: Session, brand: m.Brand) -> dict:
    data = row(brand)
    category = db.get(m.BrandCategory, int(brand.category_id or 0))
    data["category_name"] = category.name if category else ""
    return data


@router.get("/brands")
def brands(db: Session = Depends(get_db)):
    items = []
    for brand in _scoped_brands(db):
        data = _brand_data(db, brand)
        data["competitors"] = [
            row(c) for c in db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
        ]
        items.append(data)
    return {"list": items, "total": len(items)}


@router.get("/brands/{brand_id}")
def brand_detail(brand_id: str, db: Session = Depends(get_db)):
    brand = _brand_or_404(db, brand_id)
    data = _brand_data(db, brand)
    data["competitors"] = [
        row(c) for c in db.query(m.Competitor).filter(m.Competitor.brand_id == brand_id).all()
    ]
    data["platform_configs"] = [
        row(c) for c in db.query(m.BrandPlatformConfig).filter(m.BrandPlatformConfig.brand_id == brand_id).all()
    ]
    return data


@router.get("/competitors")
def competitors(brand_id: str, db: Session = Depends(get_db)):
    """竞品列表：只返回竞品基础信息，不返回打标派生的指标。"""
    _brand_or_404(db, brand_id)
    return {"list": [
        row(c) for c in db.query(m.Competitor).filter(m.Competitor.brand_id == brand_id).all()
    ]}


# --------------------------------------------------------------------------
# 文章 / 素材
# --------------------------------------------------------------------------
@router.get("/articles/export")
def export_articles_json(brand_id: str, page: int = 1, size: int = 20,
                         state: str = "", query_id: str = "", q: str = "",
                         db: Session = Depends(get_db)):
    """公开接口：分页导出品牌文章内容 JSON。

    page 从 1 开始；size 每页条数（默认 20，最多 20）。
    字段：id / title / summary / keywords / content / publish_time / site_synced。
    publish_time 取文章创建时间（导入已发布文章时为导入时填写的发布时间）。
    site_synced：官网同步状态（0=未同步 / 1=已同步）。
    顶层返回 page / size / total / pages / returned。
    """
    _brand_or_404(db, brand_id)
    page = max(1, int(page or 1))
    size = max(1, min(int(size or 20), 20))
    query = db.query(m.Article).filter(m.Article.brand_id == brand_id)
    st = (state or "").strip()
    if st:
        query = query.filter(m.Article.article_state == st)
    qid = (query_id or "").strip()
    if qid:
        query = query.filter(m.Article.query_id == qid)
    kw = (q or "").strip()
    if kw:
        query = query.filter(m.Article.title.like(f"%{kw}%"))
    total = query.count()
    rows = (query.order_by(m.Article.created_at.desc())
            .offset((page - 1) * size).limit(size).all())
    items = []
    for a in rows:
        items.append({
            "id": a.id,
            "title": a.title or "",
            "summary": a.summary or "",
            "keywords": list(a.keywords or []),
            "content": a.content or "",
            "publish_time": (a.created_at.strftime("%Y-%m-%d %H:%M:%S")
                             if a.created_at else ""),
            "site_synced": 1 if a.site_synced else 0,
        })
    return {
        "brand_id": brand_id,
        "filters": {"state": st, "query_id": qid, "q": kw},
        "page": page,
        "size": size,
        "pages": (total + size - 1) // size,
        "total": total,
        "returned": len(items),
        "list": items,
    }


@router.get("/articles")
def articles(
    brand_id: str,
    page: int = 1,
    page_size: int = 50,
    state: str = "",        # article_state 过滤（draft/pending_review/generating/publishing/reviewing/tracked/published/deprecated）
    origin: str = "",       # ai/local/published
    q: str = "",            # 标题搜索
    request: Request = None,
    db: Session = Depends(get_db),
):
    query = db.query(m.Article).filter(m.Article.brand_id == brand_id)
    # 后台带登录态访问时按归属过滤：超管看全部，普通管理员只看「本人名下 + 未归属」
    _me = resolve_optional_admin(request, db) if request is not None else None
    if _me and not _me.is_super:
        query = query.filter(
            or_(m.Article.owner_admin_id == _me.id, m.Article.owner_admin_id == 0)
        )
    if state:
        query = query.filter(m.Article.article_state == state)
    if origin:
        query = query.filter(m.Article.origin == origin)
    if q:
        query = query.filter(m.Article.title.like(f"%{q}%"))
    total = query.count()
    items = (
        query.order_by(m.Article.created_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    )
    # 批量取关联提问原文，供列表卡片显示「关联 Query」标签
    qids = {a.query_id for a in items if getattr(a, "query_id", "")}
    qmap = (
        {p.id: p.query_str for p in db.query(m.Prompt).filter(m.Prompt.id.in_(qids)).all()}
        if qids else {}
    )
    # 批量取追踪链接（已发布平台 / 监控状态摘要）
    aids = [a.id for a in items]
    link_rows = (
        db.query(m.ArticleLink).filter(m.ArticleLink.article_id.in_(aids)).all()
        if aids else []
    )
    track_map: dict = {}
    link_urls_map: dict = {}
    for lk in link_rows:
        if (lk.url or "").strip():
            link_urls_map.setdefault(lk.article_id, []).append(lk.url.strip())
        t = track_map.setdefault(lk.article_id, {"platforms": [], "link_count": 0, "ok_count": 0, "mention_count": 0, "last_checked_at": ""})
        t["link_count"] += 1
        if lk.platform_name and lk.platform_name not in t["platforms"]:
            t["platforms"].append(lk.platform_name)
        if lk.status == "ok":
            t["ok_count"] += 1
        if lk.brand_mention:
            t["mention_count"] += 1
        ts = lk.last_checked_at.strftime("%Y-%m-%d %H:%M") if lk.last_checked_at else ""
        if ts > t["last_checked_at"]:
            t["last_checked_at"] = ts
    # 修复历史脏数据：状态「已追踪」但既没有关联链接也没有发布链接，
    # 说明追踪关系已不存在，退回「发布中」，避免内容管理里出现空链接已追踪。
    repaired = False
    for a in items:
        if (a.article_state == "tracked"
                and track_map.get(a.id, {}).get("link_count", 0) == 0):
            a.article_state = "publishing"
            a.updated_at = now_cn()
            repaired = True
    if repaired:
        db.commit()
    # 「仅看我的」：关联链接命中品牌自有登记（官网域名 / 登记的发布链接）
    own_hosts, own_urls = _own_markers(db, brand_id)
    out = []
    for a in items:
        data = row(a)
        data["own"] = False
        for lu in link_urls_map.get(a.id, []):
            lu_n = lu.strip().rstrip("/")
            if not lu_n:
                continue
            if lu_n in own_urls:
                data["own"] = True
                break
            try:
                host = urlparse(lu_n).netloc.lower()
                host = host[4:] if host.startswith("www.") else host
                if host and any(host == h or host.endswith("." + h) for h in own_hosts):
                    data["own"] = True
                    break
            except Exception:  # noqa: BLE001
                pass
        data["status_text"] = ARTICLE_STATUS.get(a.status, str(a.status))
        data["query_str"] = qmap.get(a.query_id or "", "") if getattr(a, "query_id", "") else ""
        data["track"] = track_map.get(a.id, {"platforms": [], "link_count": 0, "ok_count": 0, "mention_count": 0, "last_checked_at": ""})
        # 列表展示的「发布平台」统一以文章字段为准：关联链接新增/改名/删除时
        # 已同步写入 published_platforms；若再从链接表追加，详情里清空发布平台后
        # 列表仍会残留旧平台（Bug）。历史 code 在这里翻译成中文。
        plats = []
        for p in (a.published_platforms or []):
            label = _platform_label(p)
            if label and label not in plats:
                plats.append(label)
        data["track"]["platforms"] = plats
        # 引用次数以 citations 实际命中为准，避免 articles.ref_count 与明细不符
        data["ref_count_actual"] = (
            db.query(m.Citation)
            .filter(m.Citation.title == a.title)
            .count()
        )
        out.append(data)
    return {"list": out, "total": total, "status_map": ARTICLE_STATUS}


class ArticleCreate(BaseModel):
    brand_id: str
    title: str
    content: str = ""
    tags: list = []
    keywords: list = []
    keyword_tags: list = []
    status: int = 2


def _normalize_article_text_list(value, max_items: int = 100,
                                  max_len: int = 200) -> list[str]:
    """文章关键词字段统一为去空、去重、限长的字符串数组。"""
    if value is None:
        return []
    items = re.split(r"[,，;；\n]+", value) if isinstance(value, str) else value
    if not isinstance(items, (list, tuple, set)):
        items = [items]
    out: list[str] = []
    seen: set[str] = set()
    for item in items:
        text = str(item or "").strip()[:max_len]
        if not text or text in seen:
            continue
        seen.add(text)
        out.append(text)
        if len(out) >= max_items:
            break
    return out


@router.post("/articles")
def create_article(payload: ArticleCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    article = m.Article(
        id=f"ART-{int(now_cn().timestamp())}",
        brand_id=payload.brand_id,
        title=payload.title,
        content=payload.content,
        tags=payload.tags,
        keywords=_normalize_article_text_list(payload.keywords),
        keyword_tags=_normalize_article_text_list(payload.keyword_tags),
        status=payload.status,
        source=2,
        ref_count=0,
        language="zh-CN",
        published_platforms=[],
        ref_trends=[],
        image_urls=[],
        created_at=now_cn(),
    )
    db.add(article)
    db.commit()
    return row(article)


class ArticleUpdate(BaseModel):
    title: Optional[str] = None
    content: Optional[str] = None
    tags: Optional[list] = None
    keywords: Optional[list] = None
    keyword_tags: Optional[list] = None
    status: Optional[int] = None


@router.patch("/articles/{article_id}")
def update_article(article_id: str, payload: ArticleUpdate, db: Session = Depends(get_db)):
    article = db.get(m.Article, article_id)
    if not article:
        raise HTTPException(404, "article not found")
    _assert_brand_access(article.brand_id or "")
    for field in ("title", "content", "tags", "status"):
        v = getattr(payload, field)
        if v is not None:
            setattr(article, field, v)
    if payload.keywords is not None:
        article.keywords = _normalize_article_text_list(payload.keywords)
    if payload.keyword_tags is not None:
        article.keyword_tags = _normalize_article_text_list(payload.keyword_tags)
    article.updated_at = now_cn()
    db.commit()
    return row(article)


@router.get("/articles/{article_id}/tracking")
def article_tracking(
    article_id: str,
    days: int = 30,
    start: str = "",         # 自定区间 YYYY-MM-DD（与 end 成对出现，优先于 days）
    end: str = "",
    platform: str = "",     # 逗号分隔的平台 code 多选
    db: Session = Depends(get_db),
):
    """文章追踪效果详情：引用次数/引用天数/逐日趋势（分平台）/模型引用排名/引用提问列表。

    引用命中口径与列表 ref_count_actual 一致：citations.title == article.title。
    """
    article = db.get(m.Article, article_id)
    if not article:
        raise HTTPException(404, "article not found")
    _assert_brand_access(article.brand_id or "")
    days = max(1, min(int(days or 30), 366))
    end_dt = now_cn()
    start_dt = end_dt - timedelta(days=days)
    end_exclusive = None  # 有自定区间时为 end 次日 0 点（collected_at < end_exclusive）
    try:
        if start and end:
            s_d = datetime.strptime(start, "%Y-%m-%d")
            e_d = datetime.strptime(end, "%Y-%m-%d")
            if s_d <= e_d:
                start_dt = s_d
                end_dt = e_d
                end_exclusive = e_d + timedelta(days=1)
                days = max(1, (e_d - s_d).days + 1)
    except ValueError:
        pass  # 非法日期格式回退 days 口径

    plat_sel = [p for p in (platform or "").split(",") if p]
    # 命中口径：citations.title == article.title，或引用 url 命中该文章的「关联链接」
    link_urls = [
        (lk.url or "").strip().rstrip("/")
        for lk in db.query(m.ArticleLink)
        .filter(m.ArticleLink.article_id == article.id).all()
        if (lk.url or "").strip()
    ]
    q = (
        db.query(m.Citation, m.AnswerRecord)
        .join(m.AnswerRecord, m.Citation.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerRecord.collected_at >= start_dt)
    )
    if end_exclusive is not None:
        q = q.filter(m.AnswerRecord.collected_at < end_exclusive)
    from sqlalchemy import or_ as _or
    cond = [m.Citation.title == article.title]
    for lu in link_urls:
        lu_esc = lu.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        cond.append(m.Citation.url.like(f"{lu_esc}%", escape="\\"))
    q = q.filter(_or(*cond))
    rows = q.all()
    if plat_sel:
        rows = [(c, a) for (c, a) in rows if (a.platform_code or "") in plat_sel]
    # 上期（start 之前同样长的时间段）引用数，用于 ↑N 环比（口径含平台筛选）
    prev_start = start_dt - timedelta(days=days)
    prev_q = (
        db.query(m.Citation)
        .join(m.AnswerRecord, m.Citation.answer_id == m.AnswerRecord.id)
        .filter(m.AnswerRecord.collected_at >= prev_start, m.AnswerRecord.collected_at < start_dt)
    )
    if plat_sel:
        prev_q = prev_q.filter(m.AnswerRecord.platform_code.in_(plat_sel))
    prev_cond = [m.Citation.title == article.title]
    for lu in link_urls:
        lu_esc = lu.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        prev_cond.append(m.Citation.url.like(f"{lu_esc}%", escape="\\"))
    prev_count = prev_q.filter(_or(*prev_cond)).count()

    # 逐日轴（与洞察分析一致，起始为 start 日期）
    axis = []
    cur = start_dt.date()
    while cur <= end_dt.date():
        axis.append(cur.isoformat())
        cur += timedelta(days=1)

    daily_map: dict = {}
    plat_map: dict = {}   # code -> {date: n}
    plat_count: dict = {}
    questions = []
    cited_days_set = set()
    for c, a in rows:
        day = (a.collected_at or end_dt).date().isoformat()
        cited_days_set.add(day)
        daily_map[day] = daily_map.get(day, 0) + 1
        code = a.platform_code or "other"
        plat_map.setdefault(code, {})
        plat_map[code][day] = plat_map[code].get(day, 0) + 1
        plat_count[code] = plat_count.get(code, 0) + 1
        questions.append(
            {
                "answer_id": a.id,
                "prompt_id": a.prompt_id or "",
                "platform": code,
                "platform_label": _platform_label(code),
                "date": day,
                "query_str": a.query_str or "",
                "cited_url": c.url or "",
                "answer_excerpt": (a.answer_text or "")[:300],
            }
        )

    questions.sort(key=lambda x: x["date"], reverse=True)
    platform_ranks = sorted(
        [{"platform": k, "label": _platform_label(k), "count": v} for k, v in plat_count.items()],
        key=lambda x: -x["count"],
    )
    platform_series = [
        {"platform": k, "label": _platform_label(k), "counts": [plat_map[k].get(d, 0) for d in axis]}
        for k in plat_map
    ]
    first_date = min(cited_days_set) if cited_days_set else ""
    last_date = max(cited_days_set) if cited_days_set else ""

    # 引用提问按「提问分组」聚合（分组名 + 维度数 + 模型引用分布）
    pids = {q["prompt_id"] for q in questions if q.get("prompt_id")}
    pmap = {}
    if pids:
        for p in db.query(m.Prompt).filter(m.Prompt.id.in_(pids)).all():
            pmap[p.id] = p
    gids = {p.group_id for p in pmap.values() if p.group_id}
    gnames = {}
    if gids:
        for g in db.query(m.PromptGroup).filter(m.PromptGroup.id.in_(gids)).all():
            gnames[g.id] = g.title_name
    for item in questions:
        p = pmap.get(item.get("prompt_id") or "")
        gid = (p.group_id if p else "") or ""
        item["group_id"] = gid
        item["group_name"] = gnames.get(gid, "") or "未分组"
    groups_map: dict = {}
    for item in questions:
        gid = item["group_id"] or "__none"
        g = groups_map.setdefault(gid, {
            "id": item["group_id"], "name": item["group_name"],
            "dims": [], "total": 0, "platform_map": {}, "questions": [],
        })
        if item["query_str"] and item["query_str"] not in g["dims"]:
            g["dims"].append(item["query_str"])
        g["total"] += 1
        g["platform_map"][item["platform"]] = g["platform_map"].get(item["platform"], 0) + 1
        g["questions"].append(item)
    groups = [
        {
            "id": g["id"], "name": g["name"], "dim_count": len(g["dims"]),
            "total": g["total"],
            "platforms": sorted(
                [{"platform": k, "label": _platform_label(k), "count": v}
                 for k, v in g["platform_map"].items()],
                key=lambda x: -x["count"],
            ),
            "questions": g["questions"][:200],
        }
        for g in groups_map.values()
    ]
    groups.sort(key=lambda x: -x["total"])
    return {
        "article": {
            "id": article.id,
            "title": article.title,
            "content": article.content or "",
            "summary": article.summary or "",
            "tags": article.tags or [],
            "status": article.status,
            "article_state": article.article_state,
            "origin": article.origin,
            "language": getattr(article, "language", "") or "zh-CN",
            "source": article.source,
            "source_path": article.source_path or "",
            "online_url": article.online_url or "",
            # 发布链接已统一放进「关联链接」；对外用 link_urls 提供，供门户「来源」页展示
            "link_urls": link_urls,
            "created_at": article.created_at.isoformat() if article.created_at else "",
        },
        "range": {"days": days, "start": axis[0], "end": axis[-1]},
        "stats": {
            "total_count": len(rows),
            "cited_days": len(cited_days_set),
            "first_date": first_date,
            "last_date": last_date,
            "previous_count": prev_count,
        },
        "daily": {"dates": axis, "counts": [daily_map.get(d, 0) for d in axis]},
        "platform_series": platform_series,
        "platform_ranks": platform_ranks,
        "groups": groups,
        "questions": questions[:200],
    }


@router.get("/materials")
def materials(brand_id: str, page: int = 1, page_size: int = 50,
              db: Session = Depends(get_db)):
    # 知识库为品牌内「共同所有」：不按归属过滤，所有管理员看到同一份素材
    q = db.query(m.Material).filter(m.Material.brand_id == brand_id)
    total = q.count()
    items = (
        q.order_by(m.Material.updated_at.desc()).offset((page - 1) * page_size).limit(page_size).all()
    )
    parse_map = {0: "未解析", 1: "解析中", 2: "已解析", 3: "解析失败"}
    out = []
    for x in items:
        data = row(x)
        data["parse_status_text"] = parse_map.get(x.parse_status, str(x.parse_status))
        out.append(data)
    return {"list": out, "total": total, "parse_status_map": parse_map}


# --------------------------------------------------------------------------
# 问题 / 报告
# --------------------------------------------------------------------------
@router.get("/issues")
def issues(brand_id: str, status: Optional[str] = None, db: Session = Depends(get_db)):
    q = db.query(m.Issue).filter(m.Issue.brand_id == brand_id)
    if status:
        q = q.filter(m.Issue.status == status)
    items = q.order_by(m.Issue.created_at.desc()).all()
    counts = dict(
        db.query(m.Issue.status, func.count(m.Issue.id))
        .filter(m.Issue.brand_id == brand_id)
        .group_by(m.Issue.status)
        .all()
    )
    severity = dict(
        db.query(m.Issue.severity, func.count(m.Issue.id))
        .filter(m.Issue.brand_id == brand_id)
        .group_by(m.Issue.severity)
        .all()
    )
    return {"list": [row(x) for x in items], "counts": counts, "severity": severity}


class IssueCreate(BaseModel):
    title: str
    severity: str = "warning"
    issue_type: str = "business"
    impact: str = ""
    owner_name: str = ""


@router.post("/issues")
def create_issue(payload: IssueCreate, brand_id: str, db: Session = Depends(get_db)):
    """手动新增问题（问题中心「＋ 新增问题」）。系统告警类问题仍由采集失败自动产生。"""
    import uuid

    iid = f"iss{int(now_cn().timestamp() * 1000)}{uuid.uuid4().int % 10000:04d}"[:32]
    issue = m.Issue(
        id=iid,
        brand_id=brand_id,
        title=payload.title.strip() or "未命名问题",
        severity=payload.severity if payload.severity in ("critical", "serious", "warning") else "warning",
        issue_type=payload.issue_type.strip() or "business",
        status="pending",
        owner_name=payload.owner_name.strip(),
        impact=payload.impact.strip(),
        evidence=[],
    )
    db.add(issue)
    db.commit()
    return row(issue)


class IssueUpdate(BaseModel):
    status: Optional[str] = None
    owner_name: Optional[str] = None


@router.patch("/issues/{issue_id}")
def update_issue(issue_id: str, payload: IssueUpdate, db: Session = Depends(get_db)):
    issue = db.get(m.Issue, issue_id)
    if not issue:
        raise HTTPException(404, "issue not found")
    _assert_brand_access(issue.brand_id or "")
    if payload.status:
        issue.status = payload.status
    if payload.owner_name is not None:
        issue.owner_name = payload.owner_name
    issue.updated_at = now_cn()
    db.commit()
    return row(issue)


@router.get("/reports")
def reports(brand_id: str, db: Session = Depends(get_db)):
    items = (
        db.query(m.Report).filter(m.Report.brand_id == brand_id).order_by(m.Report.created_at.desc()).all()
    )
    return {"list": [row(x) for x in items]}


class ReportCreate(BaseModel):
    brand_id: str
    template_name: str = "月度复盘"
    title: str
    period: str = ""


def _month_range(period: str):
    """'YYYY-MM' → 该月首日/末日（date）；解析失败返回 (None, None)。"""
    try:
        y, mth = period.split("-")
        y, mth = int(y), int(mth)
        start = date(y, mth, 1)
        end = date(y + (mth == 12), (mth % 12) + 1, 1) - timedelta(days=1)
        return start, end
    except Exception:
        return None, None


@router.post("/reports")
def create_report(payload: ReportCreate, db: Session = Depends(get_db)):
    _brand_or_404(db, payload.brand_id)
    # period='YYYY-MM' 时按该月数据出快照；不传则按全量数据（兼容旧调用）
    start, end = _month_range(payload.period)
    sample_q = db.query(m.AnswerRecord).filter(m.AnswerRecord.brand_id == payload.brand_id)
    if start:
        sample_q = sample_q.filter(
            m.AnswerRecord.collected_at >= datetime.combine(start, datetime.min.time()),
            m.AnswerRecord.collected_at < datetime.combine(end + timedelta(days=1), datetime.min.time()),
        )
    sample_count = sample_q.count()
    # 问题快照：指定月份 = 当月新增的全部问题；未指定 = 当前未关闭问题
    iq = db.query(m.Issue).filter(m.Issue.brand_id == payload.brand_id)
    if start:
        iq = iq.filter(
            m.Issue.created_at >= datetime.combine(start, datetime.min.time()),
            m.Issue.created_at < datetime.combine(end + timedelta(days=1), datetime.min.time()),
        )
        issues_scope = "month"
    else:
        iq = iq.filter(m.Issue.status != "closed")
        issues_scope = "open"
    issue_rows = [
        {"title": x.title, "severity": x.severity, "issue_type": x.issue_type,
         "status": x.status, "owner_name": x.owner_name}
        for x in iq.order_by(m.Issue.created_at.desc()).all()
    ]
    brand = db.get(m.Brand, payload.brand_id)
    report = m.Report(
        id=f"RPT-{int(now_cn().timestamp())}",
        brand_id=payload.brand_id,
        template_name=payload.template_name,
        title=payload.title,
        period=payload.period,
        status="generated",
        snapshot={
            "brand_name": brand.brand_name if brand else "",
            "sample_count": sample_count,
            "issues": issue_rows,
            "issues_scope": issues_scope,
            "generated_at": now_cn().isoformat(),
        },
    )
    db.add(report)
    db.commit()
    return row(report)


# --------------------------------------------------------------------------
# 计费
# --------------------------------------------------------------------------
@router.get("/billing")
def billing(db: Session = Depends(get_db)):
    """补齐 usages 用量明细（对齐抓包 brand_home_026.json）。"""
    subscription = db.query(m.Subscription).order_by(m.Subscription.id.desc()).first()
    plan = db.get(m.BillingPlan, subscription.plan_id) if subscription else None
    ledgers = db.query(m.CreditLedger).order_by(m.CreditLedger.expire_time.asc()).all()

    # 余额只统计"未过期且未用尽"的额度
    valid = [x for x in ledgers if (x.total_amount or 0) > (x.used_amount or 0)]
    total = sum(x.total_amount or 0 for x in ledgers)
    used = sum(x.used_amount or 0 for x in ledgers)
    remain = sum((x.total_amount or 0) - (x.used_amount or 0) for x in valid)

    source_map = {1: "套餐赠送", 2: "活动奖励"}
    usages = [
        {
            "id": x.id,
            "source_type": x.source_type,
            "source_name": source_map.get(x.source_type, "其他"),
            "total_amount": x.total_amount or 0,
            "used_amount": x.used_amount or 0,
            "remaining": max((x.total_amount or 0) - (x.used_amount or 0), 0),
            "expire_time": x.expire_time.isoformat() if x.expire_time else None,
            "status": x.status,
            "status_text": {1: "生效中", 2: "已用尽/已过期"}.get(x.status, "未知"),
        }
        for x in ledgers
    ]
    return {
        "subscription": row(subscription) if subscription else None,
        "plan": row(plan) if plan else None,
        "credit": {
            "total_amount": total,
            "used_amount": used,
            "remain_amount": remain,
        },
        "usages": usages,
    }


