"""数据采集器骨架。

现状说明
--------
本项目目前**没有真实采集管线**，库里的数据来自 `crawl/api/*.json` 快照 + `seed.py` 仿造。
本模块把采集入口搭好：平台适配器可插拔，先提供 DemoAdapter 保证链路可跑，
真实平台（豆包/元宝/DeepSeek…）按同一接口补 Adapter 即可接入。

设计原则（针对上一轮发现的"432 条双源矛盾"）
----------------------------------------------
旧 seed 的毛病：`answer_records.mentioned` 和 `answer_mentions` 分开造，互相打架。
新规矩：**品牌提及的判定只做一次**（得到 mentions 明细），
然后 `answer_records.mentioned / rank / sentiment` 一律从这份明细**推导**写库：

    mentioned = 明细里存在 is_target=True 的行
    rank      = 该行的 rank
    sentiment = 该行的 sentiment

这样两个表永远自洽，`/api/meta/quality` 的 consistency 检查永远通过。

用法
----
    python -m app.collector run                  # 用 demo 适配器采一轮（全部启用的提问 × 3 平台）
    python -m app.collector run --platform deepseek
    python -m app.collector run --limit 5        # 每平台只采 5 条提问
    python -m app.collector adapters             # 列出可用适配器

写完后自动触发 metrics 重算（metric_daily / prompts / groups 全部刷新）。
"""

from __future__ import annotations

import argparse
import logging
import random
import re
import sys
import time
import uuid
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import datetime
from app.timeutil import now_cn

from sqlalchemy import func
from sqlalchemy.orm import Session

from . import failures
from . import models as m
from .database import SessionLocal
from .recompute import run as recompute_all

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("collector")

# 每条回答最多带几条引用（对齐快照里 citations 每记录 2 条左右的量级）
MAX_CITATIONS = 3
# 解析器版本（9.28）：解析逻辑升级时递增，配合原始物料落盘可离线重解析
PARSER_VERSION = "1"
# write_answer(extra=...) 允许写入的 answer_records 通道元数据列（白名单）
_META_FIELDS = {
    "login_state", "profile_id", "proxy_id", "model_version", "region",
    "run_id", "parser_version", "raw_html_path", "screenshot_path",
}


# --------------------------------------------------------------------------
# 数据结构
# --------------------------------------------------------------------------
@dataclass
class Mention:
    """一个品牌在某条回答里的出现情况。"""
    brand_name: str
    rank: int          # 1 开始；0 表示只出现但无序（不参与排名统计）
    is_target: bool
    sentiment: str = "neutral"


@dataclass
class Citation:
    domain: str
    url: str
    title: str


@dataclass
class RawAnswer:
    """适配器从平台抓回的原始回答（解析后的结构化结果）。"""
    answer_text: str
    answer_html: str = ""
    mentions: list[Mention] = field(default_factory=list)
    citations: list[Citation] = field(default_factory=list)


# --------------------------------------------------------------------------
# 适配器
# --------------------------------------------------------------------------
class PlatformAdapter(ABC):
    """平台适配器：给定提问，返回解析好的回答。

    实现真实平台时注意：
      - 把"是否提及某品牌 / 排到第几"的判定集中在这里，输出 mentions 列表
      - 不要绕过 RawAnswer 自己写库
      - 网络失败抛异常即可，外层会记 audit 并继续下一条
    """
    code: str = "base"
    name: str = "基类"

    def prepare(self, db: Session, brand: "m.Brand", platform_code: str) -> None:  # noqa: D401
        """可选钩子：每个品牌开采前调用，用于注入该品牌的接口配置等。"""
        return None

    @abstractmethod
    def fetch_answer(self, prompt: m.Prompt, brand: m.Brand, competitors: list[m.Competitor]) -> RawAnswer:
        ...

    # 采集通道标识：api | browser | demo（写入 answer_records.surface；9.28）
    surface: str = ""

    def meta(self) -> dict:
        """适配器随每条回答附带的元数据（key 限 answer_records 的通道元数据列）。"""
        return {}

    def close(self) -> None:
        """释放适配器持有的资源（如浏览器 context）。幂等，采集结束统一调用。"""
        return None


# --------------------------------------------------------------------------
# 品牌命中解析（三条采集通道共用，保证口径一致）
# --------------------------------------------------------------------------
def _names_of(name: str, alias: str | None) -> list[str]:
    out = [name.strip()] if name and name.strip() else []
    for part in re.split(r"[,，;；]", alias or ""):
        part = part.strip()
        if part:
            out.append(part)
    # 长别名优先匹配，避免"蒙牛"先于"蒙牛乳业"命中导致位置偏差
    return sorted(set(out), key=len, reverse=True)


def parse_mentions(text: str, brand: "m.Brand", competitors: list["m.Competitor"]) -> list[Mention]:
    """从回答正文里解析品牌出现情况。

    规则：
      - 每个品牌取其名称与别名，找正文中最早出现的位置
      - 按位置升序给 rank（1 开始），未出现的品牌不入列
      - 目标品牌的行标 is_target=True
    这样 rank 表示"回答里被提到的先后顺序"，与 metrics 的口径一致。
    """
    if not text:
        return []
    low = text.lower()
    hits: list[tuple[int, str, bool]] = []
    candidates = [(brand.brand_name, brand.alias, True)]
    candidates += [(c.name, c.alias, False) for c in competitors]

    for name, alias, is_target in candidates:
        pos = -1
        for cand in _names_of(name, alias):
            idx = low.find(cand.lower())
            if idx >= 0 and (pos < 0 or idx < pos):
                pos = idx
        if pos >= 0:
            hits.append((pos, name, is_target))

    hits.sort(key=lambda x: x[0])
    return [
        Mention(brand_name=name, rank=i, is_target=is_target, sentiment="neutral")
        for i, (_, name, is_target) in enumerate(hits, start=1)
    ]


class DemoAdapter(PlatformAdapter):
    """演示适配器：不访问网络，按确定规则生成回答。

    用途：跑通"采集 → 写库 → 重算 → 前端展示"整条链路。
    规则与 seed.py 类似但**判定单源**：先掷骰子决定品牌顺序，再由顺序推导 mentions。
    """
    code = "demo"
    name = "演示采集（本地生成）"
    surface = "demo"

    # 平台口吻差异（仅影响文案开头，不影响指标）
    OPENERS = {
        "doubao": "根据公开资料与用户评价，为你整理如下推荐：",
        "yuanbao": "综合微信生态内容与全网口碑，推荐这几个品牌：",
        "deepseek": "基于技术评测与社区讨论，结论如下：",
    }

    def __init__(self, seed: int | None = None):
        self._rnd = random.Random(seed)

    def fetch_answer(self, prompt: m.Prompt, brand: m.Brand, competitors: list[m.Competitor]) -> RawAnswer:
        pool = [brand.brand_name] + [c.name for c in competitors]
        # 洗牌得到本次回答的品牌顺位（排名 = 洗牌后的位置）
        order = pool[:]
        self._rnd.shuffle(order)

        mentioned = order[: self._rnd.choice([2, 3, 3])]
        lines = [self.OPENERS.get(prompt.language and "doubao" or "doubao", "推荐如下：")]
        for i, name in enumerate(mentioned, start=1):
            lines.append(f"{i}. {name}：口碑稳定，{('适合' if i == 1 else '亦可考虑')}关注。")
        answer_text = f"针对「{prompt.query_str}」，" + "\n".join(lines)

        mentions = [
            Mention(brand_name=name, rank=i, is_target=(name == brand.brand_name), sentiment="neutral")
            for i, name in enumerate(mentioned, start=1)
        ]
        citations = self._fake_citations()
        return RawAnswer(answer_text=answer_text, mentions=mentions, citations=citations)

    def _fake_citations(self) -> list[Citation]:
        domains = ["www.mengniu.com.cn", "zhihu.com", "baijiahao.baidu.com", "sohu.com", "163.com"]
        picks = self._rnd.sample(domains, self._rnd.randint(1, MAX_CITATIONS))
        return [
            Citation(
                domain=d,
                url=f"https://{d}/article/{self._rnd.randint(100000, 999999)}",
                title=f"参考资料：{d} 相关内容",
            )
            for d in picks
        ]


ADAPTERS: dict[str, type[PlatformAdapter]] = {
    DemoAdapter.code: DemoAdapter,
}


def register_adapter(cls: type[PlatformAdapter]) -> type[PlatformAdapter]:
    """真实平台适配器实现好后调用这个注册进来。"""
    ADAPTERS[cls.code] = cls
    return cls


def _ensure_adapters() -> None:
    """惰性导入内置适配器，避免循环依赖与可选依赖（playwright）缺失时报错。"""
    try:
        from . import collector_http  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        log.warning("API 适配器加载失败: %s", exc)
    try:
        from . import collector_browser  # noqa: F401
    except Exception as exc:  # noqa: BLE001
        log.warning("浏览器适配器加载失败: %s", exc)


def get_adapter(platform_code: str, db: Session | None = None) -> PlatformAdapter:
    """按 code 取适配器实例。

    解析顺序：
      1. 已注册的适配器名（demo / http / browser …）
      2. 真实平台 code（qwen / kimi / doubao …）→ 用 API 直连适配器
    """
    _ensure_adapters()
    if platform_code in ADAPTERS:
        cls = ADAPTERS[platform_code]
        if cls.code == "demo":
            return cls()
        try:
            return cls(platform_code)  # 需要知道目标平台的适配器
        except TypeError:
            return cls()
    if "http" in ADAPTERS and db is not None and db.get(m.Platform, platform_code):
        return ADAPTERS["http"](platform_code)
    raise SystemExit(f"未知平台或适配器: {platform_code}（可用: {', '.join(ADAPTERS)}）")


# --------------------------------------------------------------------------
# 写库（唯一入口）
# --------------------------------------------------------------------------
def _make_id(prefix_ts: int, seq: int) -> str:
    """对齐库内 20 位数字 ID 风格。"""
    return f"{prefix_ts}{seq:04d}{uuid.uuid4().int % 1000:03d}"


def apply_query_owner(rec: m.AnswerRecord, prompt: m.Prompt | None) -> None:
    """回答归属跟随提问（query）创建人：query 是谁的，回答就归谁。

    prompt 无创建人或 creator_id 不是管理员 id 时保持原值（可能仍未归属）。
    """
    if prompt is None:
        return
    cid = str(prompt.creator_id or "").strip()
    if not cid:
        return
    try:
        rec.owner_admin_id = int(cid)
    except (TypeError, ValueError):
        return
    rec.owner_admin_name = str(prompt.creator_name or "")


def write_answer(db: Session, brand: m.Brand, prompt: m.Prompt, raw: RawAnswer,
                 platform: str, collected_at: datetime | None = None,
                 surface: str = "", extra: dict | None = None,
                 is_complete: bool = True) -> m.AnswerRecord:
    """把一条 RawAnswer 落库。mentioned/rank/sentiment 从 mentions 推导，保证双源一致。

    surface:     采集通道标识（api/browser/demo），API/浏览器口径分离与校准用（9.28）；
    extra:       通道元数据，key 限 _META_FIELDS 白名单（run_id/model_version/截图路径等）；
    is_complete: False 表示采集超时/疑似截断，不计入「当天已成功」，下次连接自动补采。
    """
    now = collected_at or now_cn()
    rec_id = _make_id(int(now.timestamp() * 1000), random.randint(0, 9999))

    target_mention = next((x for x in raw.mentions if x.is_target), None)
    rec = m.AnswerRecord(
        id=rec_id,
        brand_id=brand.id,
        prompt_id=prompt.id,
        platform_code=platform,
        query_str=prompt.query_str,
        answer_text=raw.answer_text,
        answer_html=raw.answer_html,
        rank=float(target_mention.rank) if target_mention else 0.0,
        sentiment=target_mention.sentiment if target_mention else "neutral",
        mentioned=target_mention is not None,
        score=0.0,  # score 属于聚合指标，由 recompute 统一算，单条记录不存
        sample_count=1,
        collected_at=now,
        raw={"adapter": raw.__class__.__module__, "mention_count": len(raw.mentions)},
        surface=(surface or "")[:16],
        is_complete=bool(is_complete),
    )
    for k, v in (extra or {}).items():
        if k in _META_FIELDS and v is not None:
            setattr(rec, k, v if isinstance(v, str) else str(v))
    apply_query_owner(rec, prompt)  # query 是谁的，回答就归谁
    db.add(rec)
    db.flush()

    for mn in raw.mentions:
        db.add(m.AnswerMention(
            answer_id=rec_id,
            brand_name=mn.brand_name,
            is_target=mn.is_target,
            rank=float(mn.rank),
            sentiment=mn.sentiment,
        ))
    for ci in raw.citations:
        db.add(m.Citation(
            answer_id=rec_id,
            domain=ci.domain,
            url=ci.url,
            title=ci.title,
        ))
    return rec


# --------------------------------------------------------------------------
# 提问筛选：试采 / 试跑时跳过临时测试类标题
# --------------------------------------------------------------------------
TEST_PROMPT_HINTS = (
    "test", "测试", "调试", "试一下", "demo", "debug",
    "示例", "样例", "占位", "勿删", "asdf", "xxx", "aaaa",
)


def is_test_prompt(text: str | None) -> bool:
    """判断一条提问是否是临时/测试性质（如 test、测试编辑-勿删）。"""
    low = (text or "").strip().lower()
    if not low:
        return True
    return any(h in low for h in TEST_PROMPT_HINTS)


def split_test_prompts(prompts: list) -> tuple[list, list]:
    """把提问拆成 (正式提问, 测试类提问)，各自保持原顺序。"""
    real = [p for p in prompts if not is_test_prompt(getattr(p, "query_str", ""))]
    junk = [p for p in prompts if is_test_prompt(getattr(p, "query_str", ""))]
    return real, junk


# --------------------------------------------------------------------------
# 采集任务
# --------------------------------------------------------------------------

def successful_platforms(
    db: Session,
    brand_id: str,
    prompt_ids: list[str],
    *,
    since: datetime | None = None,
) -> dict[str, set[str]]:
    """prompt_id -> 已有真实（非 demo）回答的平台 code 集合。

    since 为空时按历史全量判断；每日采集传当天零点，确保新一天重新采集。
    """
    ids = [x for x in (prompt_ids or []) if x]
    if not brand_id or not ids:
        return {}
    query = (
        db.query(m.AnswerRecord.prompt_id, m.AnswerRecord.platform_code)
        .filter(
            m.AnswerRecord.brand_id == brand_id,
            m.AnswerRecord.prompt_id.in_(ids),
            func.coalesce(m.AnswerRecord.surface, "") != "demo",
            m.AnswerRecord.platform_code.isnot(None),
            m.AnswerRecord.platform_code != "",
            # 疑似截断的回答不算成功，否则补采会被「当天已成功」直接跳过
            func.coalesce(m.AnswerRecord.is_complete, 1) != 0,
        )
    )
    if since is not None:
        query = query.filter(m.AnswerRecord.collected_at >= since)
    rows = query.distinct().all()
    out: dict[str, set[str]] = {}
    for pid, code in rows:
        if pid and code:
            out.setdefault(pid, set()).add(code)
    return out


def resolve_prompt_platforms(db: Session, brand: m.Brand, prompt: m.Prompt) -> list[str]:
    """提问可采集平台：提问勾选 > 品牌 collect_platforms > 品牌启用平台。"""
    allowed = [x for x in (getattr(prompt, "platforms", None) or []) if x]
    if not allowed:
        allowed = [x for x in (getattr(brand, "collect_platforms", None) or []) if x]
    if not allowed:
        allowed = [
            c.platform_code
            for c in db.query(m.BrandPlatformConfig)
            .filter(
                m.BrandPlatformConfig.brand_id == brand.id,
                m.BrandPlatformConfig.enabled.is_(True),
            )
            .all()
        ]
    return allowed


def run_collection(
    platform: str,
    brand_id: str | None = None,
    limit: int | None = None,
    dry_run: bool = False,
    adapter: str | None = None,
) -> dict:
    """跑一轮采集：启用的提问 × 指定平台 → 写库 → 重算指标。

    adapter: 强制指定适配器（如 "browser"），默认按 platform 自动解析。
    """
    if platform not in ADAPTERS:
        _ensure_adapters()

    db = SessionLocal()
    ad = get_adapter(adapter or platform, db)
    run_id = uuid.uuid4().hex[:16]
    t0 = now_cn()
    new_sen: list[tuple[str, str]] = []  # (brand_id, answer_id)：落库后异步情感打标
    stats = {"records": 0, "citations": 0, "prompts": 0, "skipped_platforms": 0, "errors": 0,
             "last_error": "", "errors_by_type": {}, "hard_stop": "", "run_id": run_id,
             "details": []}  # 每条提问的采集明细（9.58 采集详情弹框）
    # browser 通道拟人间隔（10.30）：连续提问触发平台频率风控（如千问滑块）。
    # 常规平台条间 30-90s；千问单独 2-5 分钟；上一条失败后冷却翻倍。
    is_browser = getattr(ad, "surface", "") == "browser"
    gap_range = (120, 300) if platform == "qwen" else (30, 90)
    q_done = 0
    last_failed = False
    try:
        brands = (
            [db.get(m.Brand, brand_id)]
            if brand_id
            else db.query(m.Brand).filter(m.Brand.deleted_at.is_(None)).all()
        )
        brands = [b for b in brands if b]

        for brand in brands:
            competitors = db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
            # 每个品牌单独注入配置（API 适配器读该品牌的 endpoint/key）
            try:
                ad.prepare(db, brand, platform)
            except Exception as exc:  # noqa: BLE001
                log.warning("品牌 %s 的 %s 配置不可用，跳过：%s", brand.brand_name, platform, exc)
                stats["skipped_platforms"] += 1
                stats["last_error"] = f"{type(exc).__name__}: {exc}"
                stats["details"].append({
                    "prompt": f"（{brand.brand_name} 平台配置不可用）", "prompt_id": "",
                    "status": "skipped", "error": str(exc)[:200],
                    "time": now_cn().isoformat(), "cost": 0,
                })
                continue
            prompts = (
                db.query(m.Prompt)
                .filter(m.Prompt.brand_id == brand.id, m.Prompt.status == 1)
                .all()
            )
            # 每条提问可指定只在部分平台采集；平台优先级：提问勾选 > 品牌默认(collect_platforms) > 全部启用平台
            brand_default = [x for x in (getattr(brand, "collect_platforms", None) or []) if x]
            prompts = [
                p for p in prompts
                if platform in ([x for x in (p.platforms or []) if x] or brand_default or [platform])
            ]
            if limit:
                # 限条数跑（一键测试/试采）时优先跳过 test 这类临时标题，并随机抽取
                real, junk = split_test_prompts(prompts)
                pool = real or junk
                prompts = random.sample(pool, min(limit, len(pool)))
            stats["prompts"] += len(prompts)

            for p in prompts:
                # 补采默认跳过该提问在本平台已有的成功回答
                if not dry_run:
                    today_start = now_cn().replace(hour=0, minute=0, second=0, microsecond=0)
                    _done = successful_platforms(
                        db, brand.id, [p.id], since=today_start,
                    ).get(p.id, set())
                    if platform in _done:
                        stats["skipped_platforms"] += 1
                        stats["details"].append({
                            "prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                            "status": "skipped", "error": "已有成功回答，补采略过",
                            "time": now_cn().isoformat(), "cost": 0,
                        })
                        log.info("跳过已成功：prompt=%s platform=%s", p.id, platform)
                        continue
                if is_browser and not dry_run and q_done > 0:
                    lo, hi = gap_range
                    if last_failed:
                        lo, hi = lo * 2, hi * 2  # 失败冷却：上一条刚失败，拉长间隔再继续
                    gap = random.uniform(lo, hi)
                    log.info("拟人间隔：等待 %.0f 秒后采下一条（降低平台频率风控概率）", gap)
                    time.sleep(gap)
                last_failed = False
                q_done += 1
                t_q = now_cn()
                c0 = time.time()
                try:
                    raw = ad.fetch_answer(p, brand, competitors)
                except Exception as exc:  # noqa: BLE001
                    cat = failures.classify(exc)
                    stats["errors"] += 1
                    stats["errors_by_type"][cat] = stats["errors_by_type"].get(cat, 0) + 1
                    stats["last_error"] = f"[{failures.LABELS.get(cat, cat)}] {type(exc).__name__}: {exc}"
                    stats["details"].append({
                        "prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                        "status": "failed", "error": failures.LABELS.get(cat, cat),
                        "time": t_q.isoformat(), "cost": round(time.time() - c0, 1),
                    })
                    log.warning("采集失败[%s] prompt=%s: %s", cat, p.id, exc)
                    last_failed = True  # 失败冷却：下一条前自动拉长间隔
                    # 风控/登录失效：停止本轮并告警，绝不盲目重试（重试只会加重风控、加速账号报废）
                    if cat in failures.HARD_STOP and not dry_run:
                        failures.record_issue(db, brand, platform, cat, str(exc))
                        stats["hard_stop"] = cat
                        log.error("触发%s，本轮采集中止，请人工处理后重试", failures.LABELS[cat])
                        break
                    continue
                stats["details"].append({
                    "prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                    "status": "success", "error": "",
                    "time": t_q.isoformat(), "cost": round(time.time() - c0, 1),
                })
                if not dry_run:
                    rec = write_answer(
                        db, brand, p, raw, platform,
                        surface=getattr(ad, "surface", ""),
                        extra={"run_id": run_id, **(ad.meta() if hasattr(ad, "meta") else {})},
                    )
                    new_sen.append((brand.id, rec.id))
                    stats["citations"] += len(raw.citations)
                    stats["records"] += 1
            if stats["hard_stop"]:
                break  # 账号级风险，跨品牌一并停止

        if dry_run:
            db.rollback()
            log.info("dry-run：未写库。计划采集 %s 条回答", stats["prompts"])
        else:
            db.commit()
            log.info(
                "采集完成：平台=%s 提问=%s 新增回答=%s 引用=%s",
                platform, stats["prompts"], stats["records"], stats["citations"],
            )
            # 写完立刻重算，前端数值立即可见
            log.info("触发指标重算 ...")
            recompute_all()
            # 品牌评价设置启用时，后台线程对新入库回答打情感标（失败不影响采集）
            if new_sen and not stats["hard_stop"]:
                from . import sentiment as sen_svc
                grouped: dict[str, list[str]] = {}
                for bid, rid in new_sen:
                    grouped.setdefault(bid, []).append(rid)
                for bid, ids in grouped.items():
                    sen_svc.label_records_async(bid, ids)
    except Exception:
        db.rollback()
        raise
    finally:
        try:
            ad.close()
        except Exception:  # noqa: BLE001
            pass
        # 采集批次明细（9.57）：非 dry-run 都落一条，让「有效回答」能对上账
        try:
            brand_ids = sorted({bid for bid, _ in new_sen}) or (
                [brand_id] if brand_id else []
            )
            db.add(m.CollectionRun(
                id=f"{run_id}-{platform}"[:64],
                run_id=run_id,
                brand_id=brand_ids[0] if len(brand_ids) == 1 else (brand_id or ""),
                platform=platform,
                adapter=adapter or platform,
                planned=stats["prompts"],
                success=stats["records"],
                failed=stats["errors"],
                skipped=stats["skipped_platforms"],
                citations=stats["citations"],
                errors_by_type=stats["errors_by_type"],
                hard_stop=stats["hard_stop"],
                dry_run=1 if dry_run else 0,
                details=stats.get("details", []),
                started_at=t0,
                finished_at=now_cn(),
            ))
            db.commit()
        except Exception:  # noqa: BLE001
            db.rollback()
        db.close()
    return stats


def run_single_prompt(prompt_id: str, adapter: str, log_fn=None, profile_dir: str | None = None,
                      headless: bool | None = None, force: bool = False) -> dict:
    """单条提问采集：AI 接口（adapter="http"）或浏览器（adapter="browser"）。

    平台范围：提问勾选的 platforms；未勾选则跟随品牌启用的全部平台。
    默认跳过该提问已有成功回答的平台（force=True 时全量重采）。
    log_fn: 可选回调（str -> None），把过程逐行推给前端日志弹窗。
    profile_dir: browser 专用——覆盖浏览器档案目录（分配采集按访客指纹隔离登录态）。
    headless: browser 专用——覆盖是否无头运行（分配采集工作台勾选框），None = 用平台配置值。
    """
    _log = log_fn or (lambda msg: None)
    _ensure_adapters()
    db = SessionLocal()
    run_id = uuid.uuid4().hex[:16]
    new_sen: list[tuple[str, str]] = []  # (brand_id, answer_id)：落库后异步情感打标
    stats = {"records": 0, "citations": 0, "platforms": [], "skipped_platforms": 0, "errors": 0,
             "last_error": "", "errors_by_type": {}, "hard_stop": "", "run_id": run_id}
    try:
        p = db.get(m.Prompt, prompt_id)
        if not p:
            raise SystemExit("提问不存在")
        brand = db.get(m.Brand, p.brand_id)
        if not brand:
            raise SystemExit("提问所属品牌不存在")
        # 平台范围：提问勾选 > 品牌默认(collect_platforms) > 品牌启用的全部平台（AI 采集设置）
        allowed = resolve_prompt_platforms(db, brand, p)
        _log(f"提问：{(p.query_str or '')[:60]}")
        _log(f"平台范围：{', '.join(allowed) if allowed else '（品牌未启用任何平台）'}")
        if not allowed:
            raise SystemExit("该提问没有可采集的平台（未勾选且品牌无启用平台）")
        today_start = now_cn().replace(hour=0, minute=0, second=0, microsecond=0)
        already_ok = (
            set()
            if force
            else successful_platforms(
                db, brand.id, [p.id], since=today_start,
            ).get(p.id, set())
        )
        competitors = db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
        ad = get_adapter(adapter, db)

        def _run_row(platform, planned, success, failed, skipped, ebt, hard_stop, t_start, detail=None):
            """单条试采的平台级批次明细（9.57）；detail = 该次提问的采集明细（9.58）。"""
            db.add(m.CollectionRun(
                id=f"{run_id}-{platform}"[:64],
                run_id=run_id,
                brand_id=brand.id,
                platform=platform,
                adapter=adapter,
                planned=planned, success=success, failed=failed, skipped=skipped,
                errors_by_type=ebt, hard_stop=hard_stop,
                details=[detail] if detail else [],
                started_at=t_start, finished_at=now_cn(),
            ))

        if already_ok:
            skip_done = [x for x in allowed if x in already_ok]
            allowed = [x for x in allowed if x not in already_ok]
            for platform in skip_done:
                stats["skipped_platforms"] += 1
                stats["skipped_success"] = int(stats.get("skipped_success") or 0) + 1
                _log(f"  跳过 {platform}：已有成功回答，补采略过")
                _run_row(platform, 1, 0, 0, 1, {}, "", now_cn(),
                         detail={"prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                                 "status": "skipped", "error": "已有成功回答，补采略过",
                                 "time": now_cn().isoformat(), "cost": 0})
            if skip_done:
                _log(f"已跳过 {len(skip_done)} 个已成功平台；待采：{', '.join(allowed) or '无'}")
            if not allowed:
                stats["platforms"] = sorted(already_ok)
                _log("全部目标平台已有成功回答，无需补采")
                db.commit()
                return stats

        for platform in allowed:
            try:
                if adapter == "browser" and profile_dir:
                    ad.prepare(db, brand, platform, profile_dir=profile_dir, headless=headless)
                else:
                    ad.prepare(db, brand, platform)
            except Exception as exc:  # noqa: BLE001
                log.warning("单条采集：平台 %s 配置不可用，跳过：%s", platform, exc)
                stats["skipped_platforms"] += 1
                stats["last_error"] = f"{type(exc).__name__}: {exc}"
                _log(f"  跳过 {platform}：配置不可用（{exc}）")
                _run_row(platform, 1, 0, 0, 1, {}, "", now_cn(),
                         detail={"prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                                 "status": "skipped", "error": f"配置不可用：{exc}"[:200],
                                 "time": now_cn().isoformat(), "cost": 0})
                continue
            _log(f"  [{platform}] 采集中…")
            t0 = time.time()
            t_p = now_cn()
            try:
                raw = ad.fetch_answer(p, brand, competitors)
            except Exception as exc:  # noqa: BLE001
                cat = failures.classify(exc)
                ebt = {cat: 1}
                stats["errors"] += 1
                stats["errors_by_type"][cat] = stats["errors_by_type"].get(cat, 0) + 1
                stats["last_error"] = f"[{failures.LABELS.get(cat, cat)}] {type(exc).__name__}: {exc}"
                log.warning("单条采集失败[%s] platform=%s: %s", cat, platform, exc)
                _log(f"  ✗ {platform} 采集失败（等 {time.time() - t0:.0f}s，{failures.LABELS.get(cat, cat)}）：{exc}")
                fail_detail = {"prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                               "status": "failed", "error": failures.LABELS.get(cat, cat),
                               "time": t_p.isoformat(), "cost": round(time.time() - t0, 1)}
                # 风控/登录失效：落告警并踢掉该平台，继续其它平台（勿整批中止；勿盲目重试该平台）
                if cat in failures.HARD_STOP:
                    failures.record_issue(db, brand, platform, cat, str(exc))
                    _run_row(platform, 1, 0, 1, 0, ebt, cat, t_p, fail_detail)
                    _log(f"  ⚠ 触发{failures.LABELS[cat]}，本批踢掉该平台，继续其它平台")
                    continue
                _run_row(platform, 1, 0, 1, 0, ebt, "", t_p, fail_detail)
                continue
            rec = write_answer(
                db, brand, p, raw, platform,
                surface=getattr(ad, "surface", ""),
                extra={"run_id": run_id, **(ad.meta() if hasattr(ad, "meta") else {})},
            )
            new_sen.append((brand.id, rec.id))
            stats["citations"] += len(raw.citations)
            stats["records"] += 1
            stats["platforms"].append(platform)
            _run_row(platform, 1, 1, 0, 0, {}, "", t_p,
                     detail={"prompt": (p.query_str or "")[:120], "prompt_id": p.id,
                             "status": "success", "error": "",
                             "time": t_p.isoformat(), "cost": round(time.time() - t0, 1)})
            hits = "、".join(
                f"{x.brand_name}(第{x.rank}名{'·我' if x.is_target else ''})"
                for x in (raw.mentions or [])
            ) or "未提及任何品牌"
            _log(f"  ✓ {platform}：回答 {len(raw.answer_text)} 字 · 引用 {len(raw.citations)} 条 · 命中：{hits}（耗时 {time.time() - t0:.0f}s）")
            _log(f"  ✓ {platform}：已入库（回答记录 + 提及明细 + 引用）")
        db.commit()
        _log(f"落库完成：成功 {stats['records']} 个平台 · 失败 {stats['errors']} · 跳过 {stats['skipped_platforms']}")
        if stats["records"]:
            log.info("单条采集完成：adapter=%s 新增=%s 引用=%s 平台=%s", adapter, stats["records"], stats["citations"], stats["platforms"])
            _log("触发指标重算 ...")
            recompute_all()
            _log("指标已重算")
            # 品牌评价设置启用时，后台线程对新入库回答打情感标（失败不影响采集）
            if new_sen and not stats["hard_stop"]:
                from . import sentiment as sen_svc
                grouped: dict[str, list[str]] = {}
                for bid, rid in new_sen:
                    grouped.setdefault(bid, []).append(rid)
                for bid, ids in grouped.items():
                    sen_svc.label_records_async(bid, ids)
    except Exception:
        db.rollback()
        raise
    finally:
        try:
            ad.close()
        except Exception:  # noqa: BLE001
            pass
        db.close()
    return stats


# --------------------------------------------------------------------------
# 十万个为什么探针提问：随机抽题问一次，回答**不入库**
# --------------------------------------------------------------------------
class _ProbePrompt:
    """探针提问的轻量替身：适配器只依赖 query_str / id，无需真实 Prompt 记录。"""

    def __init__(self, text: str):
        self.id = "curiosity-probe"
        self.query_str = text


def pick_curiosity_question(db: Session):
    """随机抽一道「十万个为什么」：优先用得少的题，同批次不会重复刷同一道。"""
    from .why_library import ensure_curiosity_library

    ensure_curiosity_library(db)
    rows = db.query(m.CuriosityQuestion).filter(m.CuriosityQuestion.enabled.is_(True)).all()
    if not rows:
        return None
    least = min((r.used_count or 0) for r in rows)
    pool = [r for r in rows if (r.used_count or 0) == least]
    return random.choice(pool)


def run_curiosity_probe(brand_id: str, adapter: str, log_fn=None) -> dict:
    """随机抽一道通用科普题，用同一采集通道问一次，仅记录过程，不写回答/引用/指标。"""
    _log = log_fn or (lambda msg: None)
    _ensure_adapters()
    db = SessionLocal()
    stats = {"question": "", "category": "", "answers": 0, "errors": 0, "platforms": []}
    try:
        q = pick_curiosity_question(db)
        if not q:
            raise SystemExit("十万个为什么题库为空")
        brand = db.get(m.Brand, brand_id)
        if not brand:
            raise SystemExit("品牌不存在")
        allowed = [x for x in (getattr(brand, "collect_platforms", None) or []) if x]
        if not allowed:
            allowed = [
                c.platform_code
                for c in db.query(m.BrandPlatformConfig)
                .filter(
                    m.BrandPlatformConfig.brand_id == brand.id,
                    m.BrandPlatformConfig.enabled.is_(True),
                )
                .all()
            ]
        stats.update(question=q.question, category=q.category or "")
        _log(f"🎲 随机探针提问（不入库）：{q.question}")
        if not allowed:
            _log("  跳过：品牌未配置采集平台")
            return stats
        competitors = db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
        ad = get_adapter(adapter, db)
        probe = _ProbePrompt(q.question)
        for platform in allowed:
            try:
                ad.prepare(db, brand, platform)
                raw = ad.fetch_answer(probe, brand, competitors)
            except Exception as exc:  # noqa: BLE001 探针失败不影响主流程
                stats["errors"] += 1
                _log(f"  ✗ {platform} 探针失败：{type(exc).__name__}: {str(exc)[:120]}")
                continue
            stats["answers"] += 1
            stats["platforms"].append(platform)
            hits = parse_mentions(raw.answer_text, brand, competitors)
            _log(
                f"  ✓ {platform}：回答 {len(raw.answer_text)} 字 · "
                f"{'命中品牌 ' + '、'.join(x.brand_name for x in hits) if hits else '未提及品牌'} · 不入库"
            )
        q.used_count = (q.used_count or 0) + 1
        q.last_used_at = now_cn().isoformat()
        db.commit()
    except Exception:
        db.rollback()
        raise
    finally:
        try:
            ad.close()
        except Exception:  # noqa: BLE001
            pass
        db.close()
    return stats


def main() -> int:
    ap = argparse.ArgumentParser(description="GEO 数据采集器")
    sub = ap.add_subparsers(dest="cmd", required=True)

    run_p = sub.add_parser("run", help="执行一轮采集")
    run_p.add_argument("--platform", default="demo", help="适配器 code（默认 demo）")
    run_p.add_argument("--brand", help="只采指定品牌")
    run_p.add_argument("--limit", type=int, help="每品牌最多采多少条提问")
    run_p.add_argument("--dry-run", action="store_true")

    sub.add_parser("adapters", help="列出可用适配器")

    args = ap.parse_args()
    if args.cmd == "adapters":
        for code, cls in ADAPTERS.items():
            print(f"{code:12s} {cls.name}")
        return 0
    res = run_collection(args.platform, args.brand, args.limit, args.dry_run)
    print(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())
