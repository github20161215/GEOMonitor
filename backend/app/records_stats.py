"""回答记录「统计分析」Excel 导出。

按回答记录页当前的筛选条件（提问 / 平台 / 采集时间）生成四张表：
  1. 当前筛选统计：提及率、平均排名、正面率、准确率、信源引用情况（含分平台明细）
  2. 前 2 期对比：与当前区间紧邻的前两个同长度区间的指标对比
  3. 负面情况要点：AI 判定里的负面原话，按内容去重汇总
  4. 负面信源列表：整体负面回答引用到的信源，按 URL 聚合

口径与回答记录页保持一致：
  - 提及率 / 平均排名 / 正面率 / 准确率 = metrics.record_filter_averages（分母 = 筛选后总样本数）
  - 引用数 = citations 明细行；官网引用 = citations.is_own
  - 整体负面回答 = 正面率 < 50%，或未判定正面率时情感为 negative
    （仅有负面原话、但整体判定为正面的回答只进「负面要点」，不进「负面信源」；
      citations 与 negative_quotes 没有逐条对应关系，信源正文不做二次情感判定）
"""

from __future__ import annotations

import io
import re
from datetime import date, datetime, timedelta
from typing import Iterable

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter
from sqlalchemy import case, distinct, func
from sqlalchemy.orm import Session

from . import metrics
from . import models as m
from .platforms import platform_label
from .timeutil import now_cn

NEGATIVE_POSITIVE_RATE = 50.0  # 正面率低于该值视为负面回答
MAX_DOMAIN_ROWS = 30           # Sheet1 信源域名明细条数
MAX_SOURCE_ROWS = 500          # Sheet4 负面信源条数

RANGE_LABELS = {
    "today": "今天", "week": "本周", "month": "本月", "lastmonth": "上月",
    "m3": "最近3个月", "m6": "最近半年", "custom": "自定义", "all": "全部时间",
    "": "全部时间",
}

# ---------------- openpyxl 样式 ----------------
_TITLE_FONT = Font(bold=True, size=15, color="1E3A8A")
_SECTION_FILL = PatternFill("solid", fgColor="E0E7FF")
_SECTION_FONT = Font(bold=True, size=11, color="1E3A8A")
_HEADER_FILL = PatternFill("solid", fgColor="DBEAFE")
_HEADER_FONT = Font(bold=True, color="1E3A8A")
_ZEBRA_FILL = PatternFill("solid", fgColor="F8FAFC")
_NOTE_FONT = Font(size=10, color="64748B")
_THIN = Side(style="thin", color="E2E8F0")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_WRAP = Alignment(wrap_text=True, vertical="top")
_CENTER = Alignment(horizontal="center", vertical="center")


def _parse_date(value: str) -> date | None:
    try:
        return datetime.strptime((value or "").strip(), "%Y-%m-%d").date()
    except ValueError:
        return None


def _conditions(brand_id: str, prompt_id: str, platform: str,
                start_d: date | None, end_d: date | None) -> list:
    conds = [m.AnswerRecord.brand_id == brand_id]
    if prompt_id:
        conds.append(m.AnswerRecord.prompt_id == prompt_id)
    if platform:
        conds.append(m.AnswerRecord.platform_code == platform)
    if start_d:
        conds.append(m.AnswerRecord.collected_at >= datetime.combine(start_d, datetime.min.time()))
    if end_d:
        conds.append(m.AnswerRecord.collected_at
                     < datetime.combine(end_d + timedelta(days=1), datetime.min.time()))
    return conds


def _records_query(db: Session, conds: list):
    return db.query(m.AnswerRecord).filter(*conds)


def _citations_query(db: Session, conds: list):
    return (db.query(m.Citation)
            .join(m.AnswerRecord, m.AnswerRecord.id == m.Citation.answer_id)
            .filter(*conds))


def _core_metrics(db: Session, conds: list) -> dict:
    q = _records_query(db, conds)
    total = int(q.count())
    av = metrics.record_filter_averages(q, sample_count=total)
    cite_row = _citations_query(db, conds).with_entities(
        func.count(m.Citation.id),
        func.count(distinct(func.nullif(m.Citation.url, ""))),
        func.count(distinct(func.nullif(m.Citation.domain, ""))),
        func.count(distinct(m.Citation.answer_id)),
        func.coalesce(func.sum(case((m.Citation.is_own.is_(True), 1), else_=0)), 0),
    ).one()
    c_total, c_urls, c_domains, c_answers, c_own = [int(x or 0) for x in cite_row]
    return {
        "sample_count": total,
        "mention_rate": av.get("mention_rate", 0.0),
        "avg_rank": av.get("avg_rank", 0.0),
        "positive_rate": av.get("positive_rate", 0.0),
        "accuracy_rate": av.get("accuracy_rate", 0.0),
        "citation_total": c_total,
        "citation_urls": c_urls,
        "citation_domains": c_domains,
        "citation_answers": c_answers,
        "citation_own": c_own,
        "citation_avg": round(c_total / total, 2) if total else 0.0,
        "citation_answer_rate": round(c_answers / total * 100, 2) if total else 0.0,
        "citation_own_rate": round(c_own / c_total * 100, 2) if c_total else 0.0,
    }


def _platform_rows(db: Session, conds: list) -> list[list]:
    rows = _records_query(db, conds).with_entities(
        m.AnswerRecord.platform_code,
        func.count(m.AnswerRecord.id),
        func.coalesce(func.sum(case((m.AnswerRecord.mentioned.is_(True), 1), else_=0)), 0),
        func.coalesce(func.sum(func.coalesce(m.AnswerRecord.rank, 0)), 0),
        func.coalesce(func.sum(func.coalesce(m.AnswerRecord.positive_rate, 0)), 0),
        func.coalesce(func.sum(func.coalesce(m.AnswerRecord.accuracy_rate, 0)), 0),
    ).group_by(m.AnswerRecord.platform_code).all()
    cite_rows = _citations_query(db, conds).with_entities(
        m.AnswerRecord.platform_code,
        func.count(m.Citation.id),
        func.count(distinct(func.nullif(m.Citation.domain, ""))),
    ).group_by(m.AnswerRecord.platform_code).all()
    cite_map = {r[0]: (int(r[1] or 0), int(r[2] or 0)) for r in cite_rows}
    out = []
    for code, total, mentioned, rank_sum, pos_sum, acc_sum in rows:
        total = int(total or 0)
        c_total, c_domains = cite_map.get(code, (0, 0))
        out.append([
            platform_label(code or "") or "（未知平台）",
            total,
            round(float(mentioned or 0) / total * 100, 2) if total else 0.0,
            round(float(rank_sum or 0) / total, 2) if total else 0.0,
            round(float(pos_sum or 0) / total, 2) if total else 0.0,
            round(float(acc_sum or 0) / total, 2) if total else 0.0,
            c_total,
            c_domains,
        ])
    out.sort(key=lambda x: (-x[1], x[0]))
    return out


def _domain_rows(db: Session, conds: list, total_citations: int) -> list[list]:
    rows = _citations_query(db, conds).with_entities(
        m.Citation.domain,
        func.count(m.Citation.id),
        func.count(distinct(m.Citation.answer_id)),
        func.max(case((m.Citation.is_own.is_(True), 1), else_=0)),
    ).group_by(m.Citation.domain).order_by(
        func.count(m.Citation.id).desc()).limit(MAX_DOMAIN_ROWS).all()
    out = []
    for domain, cnt, answers, own in rows:
        cnt = int(cnt or 0)
        out.append([
            domain or "（未识别域名）",
            cnt,
            round(cnt / total_citations * 100, 2) if total_citations else 0.0,
            int(answers or 0),
            "是" if own else "否",
        ])
    return out


def _negative_data(db: Session, conds: list) -> dict:
    """收集负面回答、负面原话与负面回答的引用信源。"""
    cols = _records_query(db, conds).with_entities(
        m.AnswerRecord.id,
        m.AnswerRecord.prompt_id,
        m.AnswerRecord.query_str,
        m.AnswerRecord.platform_code,
        m.AnswerRecord.collected_at,
        m.AnswerRecord.positive_rate,
        m.AnswerRecord.sentiment,
        m.AnswerRecord.ai_judgement,
    )
    rows = cols.all()
    info_by_id: dict[str, dict] = {}
    neg_ids: set[str] = set()
    quotes: list[tuple[str, dict]] = []
    for row in rows:
        aj = row[7] if isinstance(row[7], dict) else {}
        raw_quotes = aj.get("negative_quotes")
        quote_texts = []
        if isinstance(raw_quotes, list):
            for item in raw_quotes:
                text = item if isinstance(item, str) else (
                    (item or {}).get("quote") if isinstance(item, dict) else "")
                text = str(text or "").strip()
                if text:
                    quote_texts.append(text)
        pos = row[5]
        sentiment = (row[6] or "").strip().lower()
        # 整体负面：正面率 < 50%；未判定正面率时看情感
        is_overall_neg = (
            (pos is not None and float(pos) < NEGATIVE_POSITIVE_RATE)
            or (pos is None and sentiment == "negative")
        )
        if not quote_texts and not is_overall_neg:
            continue
        info = {
            "id": row[0],
            "prompt_id": row[1] or "",
            "query_str": row[2] or "",
            "platform": row[3] or "",
            "collected_at": row[4],
            "positive_rate": float(pos) if pos is not None else None,
        }
        info_by_id[info["id"]] = info
        if is_overall_neg:
            neg_ids.add(info["id"])
        for text in quote_texts:
            quotes.append((text, info))

    # 负面原话按内容去重（空白归一化），保留首次出现的原文
    grouped: dict[str, dict] = {}
    for text, info in quotes:
        key = re.sub(r"\s+", " ", text).strip()
        g = grouped.setdefault(key, {
            "quote": text,
            "count": 0,
            "platforms": set(),
            "prompt_ids": set(),
            "answer_ids": set(),
            "min_positive": None,
            "latest": None,
            "example_query": info["query_str"],
            "example_id": info["id"],
        })
        g["count"] += 1
        if info["platform"]:
            g["platforms"].add(info["platform"])
        if info["prompt_id"]:
            g["prompt_ids"].add(info["prompt_id"])
        g["answer_ids"].add(info["id"])
        if info["positive_rate"] is not None:
            g["min_positive"] = (info["positive_rate"] if g["min_positive"] is None
                                 else min(g["min_positive"], info["positive_rate"]))
        if info["collected_at"] and (g["latest"] is None or info["collected_at"] > g["latest"]):
            g["latest"] = info["collected_at"]
    quote_rows = sorted(grouped.values(),
                        key=lambda g: (g["count"], g["latest"] or datetime.min),
                        reverse=True)

    # 只取整体负面回答引用到的信源（按 URL 聚合；无 URL 时按域名+标题）。
    # 仅有负面原话但整体判正面的回答不进这里，避免把中性/正面来源列成"负面信源"。
    citations = []
    ids = list(neg_ids)
    for i in range(0, len(ids), 800):
        citations.extend(db.query(m.Citation)
                         .filter(m.Citation.answer_id.in_(ids[i:i + 800])).all())
    sources: dict[str, dict] = {}
    source_answer_ids: set[str] = set()
    for c in citations:
        url = (c.url or "").strip()
        key = url.rstrip("/") or f"{c.domain or ''}|{c.title or ''}"
        s = sources.setdefault(key, {
            "domain": c.domain or "",
            "title": c.title or "",
            "url": url,
            "count": 0,
            "answer_ids": set(),
            "platforms": set(),
            "is_own": False,
            "min_positive": None,
            "first": None,
            "last": None,
        })
        s["count"] += 1
        s["answer_ids"].add(c.answer_id)
        source_answer_ids.add(c.answer_id)
        s["is_own"] = s["is_own"] or bool(c.is_own)
        if not s["title"] and c.title:
            s["title"] = c.title
        info = info_by_id.get(c.answer_id) or {}
        if info.get("platform"):
            s["platforms"].add(info["platform"])
        pos = info.get("positive_rate")
        if pos is not None:
            s["min_positive"] = pos if s["min_positive"] is None else min(s["min_positive"], pos)
        ts = info.get("collected_at")
        if ts:
            s["first"] = ts if s["first"] is None else min(s["first"], ts)
            s["last"] = ts if s["last"] is None else max(s["last"], ts)
    source_rows = sorted(sources.values(), key=lambda s: (-s["count"], s["domain"]))[:MAX_SOURCE_ROWS]

    quote_answer_ids = {info["id"] for _t, info in quotes}
    return {
        "negative_answers": len(neg_ids),
        "negative_platforms": sorted({info_by_id[i]["platform"] for i in neg_ids
                                      if info_by_id[i]["platform"]}),
        "negative_without_quotes": len(neg_ids - quote_answer_ids),
        "quote_rows": quote_rows,
        "quote_occurrences": len(quotes),
        "answers_with_quotes": len(quote_answer_ids),
        "quote_platforms": sorted({info["platform"] for _t, info in quotes if info["platform"]}),
        "source_rows": source_rows,
        "source_answer_count": len(source_answer_ids),
    }


# ---------------- 表格写入辅助 ----------------
def _set_widths(ws, widths: Iterable[int]):
    for i, w in enumerate(widths, start=1):
        ws.column_dimensions[get_column_letter(i)].width = w


def _title(ws, row: int, text: str, span: int = 8):
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = _TITLE_FONT
    ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=span)
    return row + 1


def _note(ws, row: int, text: str, span: int = 8):
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = _NOTE_FONT
    if span > 1:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=span)
    return row + 1


def _section(ws, row: int, text: str, span: int = 8):
    cell = ws.cell(row=row, column=1, value=text)
    cell.font = _SECTION_FONT
    cell.fill = _SECTION_FILL
    cell.alignment = Alignment(vertical="center")
    for col in range(2, span + 1):
        ws.cell(row=row, column=col).fill = _SECTION_FILL
    if span > 1:
        ws.merge_cells(start_row=row, start_column=1, end_row=row, end_column=span)
    ws.row_dimensions[row].height = 20
    return row + 1


def _table(ws, row: int, headers: list[str], rows: list[list],
           formats: dict[int, str] | None = None) -> int:
    """写一个带表头/斑马纹的表格，返回下一行行号。formats 按列序号(1-based)。"""
    formats = formats or {}
    for col, title in enumerate(headers, start=1):
        cell = ws.cell(row=row, column=col, value=title)
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.border = _BORDER
        cell.alignment = _CENTER
    # 只有第一张表冻结表头；后面追加的分表不覆盖
    if ws.freeze_panes is None:
        ws.freeze_panes = ws.cell(row=row + 1, column=1)
    row += 1
    for idx, values in enumerate(rows):
        for col, value in enumerate(values, start=1):
            cell = ws.cell(row=row, column=col, value=value)
            # 防止 AI 原话/提问以 = + - @ 开头被 Excel 当公式执行
            if isinstance(value, str) and value[:1] in ("=", "+", "-", "@"):
                cell.data_type = "s"
            cell.border = _BORDER
            cell.alignment = _WRAP if col == 2 and isinstance(value, str) else Alignment(vertical="top")
            if idx % 2 == 1:
                cell.fill = _ZEBRA_FILL
            if col in formats:
                cell.number_format = formats[col]
        row += 1
    return row


def _filter_text(db: Session, prompt_id: str, platform: str,
                 start: str, end: str, range_key: str) -> str:
    parts = []
    if prompt_id:
        p = db.get(m.Prompt, prompt_id)
        parts.append("提问：" + (p.query_str if p else prompt_id))
    else:
        parts.append("提问：全部提问")
    parts.append("平台：" + (platform_label(platform) if platform else "全部平台"))
    if start and end and (start != end):
        parts.append(f"时间：{start} ~ {end}（{RANGE_LABELS.get(range_key, range_key or '自定义')}）")
    elif start and end:
        parts.append(f"时间：{start}（{RANGE_LABELS.get(range_key, range_key or '自定义')}）")
    else:
        parts.append("时间：全部时间")
    return " · ".join(parts)


def _fmt_rate(value) -> float:
    return round(float(value or 0), 2)


# ---------------- 四张表 ----------------
def _sheet_current(ws, brand_name, filter_text, core, platform_rows, domain_rows):
    _set_widths(ws, [26, 14, 14, 14, 14, 14, 14, 16])
    row = _title(ws, 1, f"回答记录统计分析 · {brand_name}", 8)
    row = _note(ws, row, filter_text, 8)
    row = _note(ws, row, "生成时间：" + now_cn().strftime("%Y-%m-%d %H:%M"), 8)
    row += 1

    row = _section(ws, row, "一、核心指标（当前筛选条件）", 8)
    metrics_rows = [
        ["样本数（回答记录）", core["sample_count"], "", "", "", "", "", ""],
        ["提及率（%）", _fmt_rate(core["mention_rate"]), "", "", "", "", "", ""],
        ["平均排名", _fmt_rate(core["avg_rank"]), "", "", "", "", "", ""],
        ["正面率（%）", _fmt_rate(core["positive_rate"]), "", "", "", "", "", ""],
        ["准确率（%）", _fmt_rate(core["accuracy_rate"]), "", "", "", "", "", ""],
        ["引用总数", core["citation_total"], "", "", "", "", "", ""],
        ["有引用回答数", core["citation_answers"], "", "", "", "", "", ""],
        ["有引用回答占比（%）", _fmt_rate(core["citation_answer_rate"]), "", "", "", "", "", ""],
        ["平均每条回答引用数", _fmt_rate(core["citation_avg"]), "", "", "", "", "", ""],
        ["去重信源 URL 数", core["citation_urls"], "", "", "", "", "", ""],
        ["去重信源域名数", core["citation_domains"], "", "", "", "", "", ""],
        ["官网引用数", core["citation_own"], "", "", "", "", "", ""],
        ["官网引用占比（%）", _fmt_rate(core["citation_own_rate"]), "", "", "", "", "", ""],
    ]
    row = _table(ws, row, ["指标", "数值"], metrics_rows,
                 formats={2: "0.00"})
    row += 1

    row = _section(ws, row, "二、分平台明细", 8)
    row = _table(ws, row,
                 ["平台", "样本数", "提及率（%）", "平均排名", "正面率（%）", "准确率（%）", "引用数", "信源域名数"],
                 platform_rows,
                 formats={2: "0", 3: "0.00", 4: "0.00", 5: "0.00", 6: "0.00", 7: "0", 8: "0"})
    row += 1

    row = _section(ws, row, f"三、信源引用情况（按域名，TOP {MAX_DOMAIN_ROWS}）", 8)
    if domain_rows:
        row = _table(ws, row,
                     ["域名", "引用次数", "占全部引用（%）", "涉及回答数", "是否官网"],
                     domain_rows,
                     formats={2: "0", 3: "0.00", 4: "0"})
    else:
        row = _note(ws, row, "当前筛选条件下暂无引用信源。", 8)


def _sheet_compare(ws, filter_text, start_d, end_d,
                   current: dict, prev1: dict | None, prev2: dict | None,
                   periods: list[tuple[date, date]]):
    _set_widths(ws, [26, 16, 16, 16, 16, 16])
    row = _title(ws, 1, "前 2 期指标对比", 6)
    row = _note(ws, row, filter_text, 6)
    if not (start_d and end_d):
        row = _note(ws, row, "当前筛选为「全部时间」，无法确定对比区间；请选择预设或自定义时间范围后重新导出。", 6)
        return
    row = _note(ws, row,
                "对比口径：与当前区间紧邻的前两个同长度区间（样本量可能随采集情况变化）。", 6)
    label_parts = []
    for i, (s, e) in enumerate(periods):
        label_parts.append(f"{'本期' if i == 0 else f'前{i}期'}：{s} ~ {e}")
    row = _note(ws, row, " ｜ ".join(label_parts), 6)
    row += 1

    def diff(key, digits=2):
        if prev1 is None:
            return ""
        return round(current[key] - prev1[key], digits)

    def diff2(key, digits=2):
        if prev2 is None:
            return ""
        return round(current[key] - prev2[key], digits)

    rows = [
        ["样本数", current["sample_count"], prev1["sample_count"] if prev1 else "", prev2["sample_count"] if prev2 else "", diff("sample_count", 0), diff2("sample_count", 0)],
        ["提及率（%）", _fmt_rate(current["mention_rate"]), _fmt_rate(prev1["mention_rate"]) if prev1 else "", _fmt_rate(prev2["mention_rate"]) if prev2 else "", diff("mention_rate"), diff2("mention_rate")],
        ["平均排名", _fmt_rate(current["avg_rank"]), _fmt_rate(prev1["avg_rank"]) if prev1 else "", _fmt_rate(prev2["avg_rank"]) if prev2 else "", diff("avg_rank"), diff2("avg_rank")],
        ["正面率（%）", _fmt_rate(current["positive_rate"]), _fmt_rate(prev1["positive_rate"]) if prev1 else "", _fmt_rate(prev2["positive_rate"]) if prev2 else "", diff("positive_rate"), diff2("positive_rate")],
        ["准确率（%）", _fmt_rate(current["accuracy_rate"]), _fmt_rate(prev1["accuracy_rate"]) if prev1 else "", _fmt_rate(prev2["accuracy_rate"]) if prev2 else "", diff("accuracy_rate"), diff2("accuracy_rate")],
        ["引用总数", current["citation_total"], prev1["citation_total"] if prev1 else "", prev2["citation_total"] if prev2 else "", diff("citation_total", 0), diff2("citation_total", 0)],
        ["有引用回答数", current["citation_answers"], prev1["citation_answers"] if prev1 else "", prev2["citation_answers"] if prev2 else "", diff("citation_answers", 0), diff2("citation_answers", 0)],
        ["有引用回答占比（%）", _fmt_rate(current["citation_answer_rate"]), _fmt_rate(prev1["citation_answer_rate"]) if prev1 else "", _fmt_rate(prev2["citation_answer_rate"]) if prev2 else "", diff("citation_answer_rate"), diff2("citation_answer_rate")],
        ["去重信源域名数", current["citation_domains"], prev1["citation_domains"] if prev1 else "", prev2["citation_domains"] if prev2 else "", diff("citation_domains", 0), diff2("citation_domains", 0)],
        ["官网引用数", current["citation_own"], prev1["citation_own"] if prev1 else "", prev2["citation_own"] if prev2 else "", diff("citation_own", 0), diff2("citation_own", 0)],
        ["官网引用占比（%）", _fmt_rate(current["citation_own_rate"]), _fmt_rate(prev1["citation_own_rate"]) if prev1 else "", _fmt_rate(prev2["citation_own_rate"]) if prev2 else "", diff("citation_own_rate"), diff2("citation_own_rate")],
    ]
    row = _table(ws, row,
                 ["指标", "本期", "前 1 期", "前 2 期", "本期 - 前1期", "本期 - 前2期"],
                 rows,
                 formats={2: "0.00", 3: "0.00", 4: "0.00", 5: "0.00", 6: "0.00"})


def _sheet_negative(ws, neg: dict):
    _set_widths(ws, [6, 60, 10, 20, 10, 10, 12, 18, 40, 22])
    row = _title(ws, 1, "负面情况要点", 10)
    row = _note(ws, row,
                "口径：负面要点取自 AI 判定的 negative_quotes；整体判定为正、但回答里出现负面原话的也计入。"
                "按内容去重。", 10)
    row = _note(ws, row,
                f"含负面原话的回答数：{neg['answers_with_quotes']} · 负面要点出现次数：{neg['quote_occurrences']} · "
                f"去重要点数：{len(neg['quote_rows'])} · 涉及平台：{('、'.join(neg['quote_platforms']) or '—')}", 10)
    row = _note(ws, row,
                f"整体负面回答（正面率 < 50%，或未判定且情感为负面）：{neg['negative_answers']} 条，"
                f"其中 {neg['negative_without_quotes']} 条未记录负面原话。", 10)
    row += 1
    if not neg["quote_rows"]:
        _note(ws, row, "当前筛选条件下暂无负面要点。", 10)
        return
    rows = []
    for i, g in enumerate(neg["quote_rows"], start=1):
        rows.append([
            i,
            g["quote"],
            g["count"],
            "、".join(sorted(platform_label(p) for p in g["platforms"])) or "—",
            len(g["prompt_ids"]),
            len(g["answer_ids"]),
            round(g["min_positive"], 2) if g["min_positive"] is not None else "未判定",
            g["latest"].strftime("%Y-%m-%d %H:%M") if g["latest"] else "",
            g["example_query"],
            g["example_id"],
        ])
    _table(ws, row,
           ["序号", "负面要点（原话）", "出现次数", "涉及平台", "涉及提问数", "涉及回答数",
            "最低正面率（%）", "最近出现时间", "示例提问", "示例回答ID"],
           rows,
           formats={1: "0", 3: "0", 5: "0", 6: "0", 7: "0.00"})


def _sheet_sources(ws, neg: dict):
    _set_widths(ws, [6, 24, 40, 60, 10, 12, 14, 20, 10, 18, 18])
    row = _title(ws, 1, "负面信源列表", 11)
    row = _note(ws, row,
                "口径：整体负面回答（正面率 < 50%，或未判定时情感为负面）引用到的信源，按 URL 聚合；"
                "无 URL 时按「域名 + 标题」聚合。信源正文未逐条判定情感，"
                "整体正面但含负面原话的回答不会把它的信源算进来。", 11)
    truncated = "（按引用次数最多展示前 %d 条）" % MAX_SOURCE_ROWS if len(neg["source_rows"]) >= MAX_SOURCE_ROWS else ""
    row = _note(ws, row,
                f"负面回答数：{neg['negative_answers']} · 有引用的负面回答数：{neg['source_answer_count']} · "
                f"负面信源条数：{len(neg['source_rows'])}{truncated}", 11)
    row += 1
    if not neg["source_rows"]:
        _note(ws, row, "当前筛选条件下暂无负面信源（整体负面回答没有引用信源）。", 11)
        return
    rows = []
    for i, s in enumerate(neg["source_rows"], start=1):
        rows.append([
            i,
            s["domain"] or "（未识别域名）",
            s["title"] or "（无标题）",
            s["url"] or "（无链接）",
            s["count"],
            len(s["answer_ids"]),
            round(s["min_positive"], 2) if s["min_positive"] is not None else "未判定",
            "、".join(sorted(platform_label(p) for p in s["platforms"])) or "—",
            "是" if s["is_own"] else "否",
            s["first"].strftime("%Y-%m-%d %H:%M") if s["first"] else "",
            s["last"].strftime("%Y-%m-%d %H:%M") if s["last"] else "",
        ])
    _table(ws, row,
           ["序号", "域名", "信源标题", "链接", "被引用次数", "涉及负面回答数",
            "最低正面率（%）", "涉及平台", "是否官网", "首次出现", "最近出现"],
           rows,
           formats={1: "0", 5: "0", 6: "0", 7: "0.00"})


def build_records_statistics(db: Session, brand_id: str, prompt_id: str = "",
                             platform: str = "", start: str = "", end: str = "",
                             range_key: str = "") -> bytes:
    brand = db.get(m.Brand, brand_id)
    brand_name = brand.brand_name if brand else brand_id
    start_d, end_d = _parse_date(start), _parse_date(end)
    if start_d and end_d and start_d > end_d:
        start_d, end_d = end_d, start_d
        start, end = end, start

    conds = _conditions(brand_id, prompt_id, platform, start_d, end_d)
    current = _core_metrics(db, conds)
    platform_rows = _platform_rows(db, conds)
    domain_rows = _domain_rows(db, conds, current["citation_total"])
    negative = _negative_data(db, conds)

    periods: list[tuple[date, date]] = []
    prev1 = prev2 = None
    if start_d and end_d:
        days = (end_d - start_d).days + 1
        periods.append((start_d, end_d))
        for k in (1, 2):
            p_end = start_d - timedelta(days=1 + (k - 1) * days)
            p_start = p_end - timedelta(days=days - 1)
            periods.append((p_start, p_end))
            stats = _core_metrics(db, _conditions(brand_id, prompt_id, platform, p_start, p_end))
            if k == 1:
                prev1 = stats
            else:
                prev2 = stats

    filter_text = _filter_text(db, prompt_id, platform, start, end, range_key)

    wb = Workbook()
    ws1 = wb.active
    ws1.title = "当前筛选统计"
    _sheet_current(ws1, brand_name, filter_text, current, platform_rows, domain_rows)

    ws2 = wb.create_sheet("前2期对比")
    _sheet_compare(ws2, filter_text, start_d, end_d, current, prev1, prev2, periods)

    ws3 = wb.create_sheet("负面情况要点")
    _sheet_negative(ws3, negative)

    ws4 = wb.create_sheet("负面信源列表")
    _sheet_sources(ws4, negative)

    buf = io.BytesIO()
    wb.save(buf)
    return buf.getvalue()
