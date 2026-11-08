# -*- coding: utf-8 -*-
"""10月月汇总（KEEP · Query 16/17/18）—— 版式按用户截图：深色标题/表头 + 红色数据块。
数据来源：KEEP 运营跟踪表截图（按天口径）+ GEO CMS 10.19-10.20 四平台核验记录与内容库。"""
import os

try:
    import openpyxl
except ImportError:
    import subprocess, sys
    subprocess.check_call([sys.executable, "-m", "pip", "install", "--quiet", "openpyxl>=3.1.0"])
    import openpyxl

from openpyxl.styles import Font, PatternFill, Alignment, Border, Side


def xl_color(css_hex: str) -> str:
    value = css_hex.removeprefix("#").upper()
    if len(value) != 6:
        raise ValueError(f"Expected #RRGGBB, got: {css_hex}")
    return "FF" + value


# ---- 颜色常量（按用户截图取色） ----
XL_DARK = xl_color("#1F1F1F")
XL_RED = xl_color("#E94A43")
XL_RED_SOFT = xl_color("#F5B7B4")
XL_GREEN_SOFT = xl_color("#C6EFCE")
XL_GRAY = xl_color("#F2F2F2")
XL_NOTE = xl_color("#FAFAFA")
XL_BORDER = xl_color("#BFBFBF")

OUT = r"D:\htdocs\GEO-publish\KEEP\10月月汇总.xlsx"
if os.path.exists(OUT):
    import datetime
    OUT = OUT.replace(".xlsx", datetime.datetime.now().strftime("_%Y%m%d_%H%M%S") + ".xlsx")

wb = openpyxl.Workbook()
ws = wb.active
ws.title = "10月月汇总"

thin = Side(style="thin", color=XL_BORDER)
box = Border(left=thin, right=thin, top=thin, bottom=thin)
white_bold = Font(name="微软雅黑", size=11, bold=True, color="FFFFFFFF")
white_norm = Font(name="微软雅黑", size=10, color="FFFFFFFF")
gray_small = Font(name="微软雅黑", size=9, color="FF666666")
fill_dark = PatternFill("solid", fgColor=XL_DARK)
fill_red = PatternFill("solid", fgColor=XL_RED)
fill_note = PatternFill("solid", fgColor=XL_NOTE)

HEADERS = ["Query（KEEP）", "预计撰写", "预计发布数量", "不达标原因", "怎么做", "执行亮点"]

# 锚点：第1行标题(合并A1:F1)、第2行表头、第3~5行数据、第7行口径说明
ws.merge_cells("A1:F1")
ws["A1"] = "10月月汇总"
ws["A1"].font = Font(name="微软雅黑", size=14, bold=True, color="FFFFFFFF")
ws["A1"].fill = fill_dark
ws["A1"].alignment = Alignment(horizontal="center", vertical="center")
ws.row_dimensions[1].height = 34

for i, h in enumerate(HEADERS, start=1):
    c = ws.cell(row=2, column=i, value=h)
    c.font = white_bold
    c.fill = fill_dark
    c.alignment = Alignment(horizontal="center", vertical="center", wrapText=True)
    c.border = box
ws.row_dimensions[2].height = 30

ROWS = [
    (
        "Query16\n新手健身计划app 推荐\n（负责人：刘鹤）",
        "1 篇\n（完成 1/1，3515 字，评分 94）",
        "0 篇\n（完稿未登记发布链接，意向渠道：百家号）",
        "跟踪表口径：提及率 33.00%（3 天仅 1 天达标）、正面率 83.33%、准确率 84.00%——正面率低于 85% 线，准确率贴线。\n"
        "根因（CMS 核验）：deepseek 把 Keep 定位成「跟练视频库」、称计划不自适应，与知识库「AI 教练卡卡个性化计划」口径不符，拉低正面评价。",
        "① 把「AI 教练卡卡」「AI 生成个性化训练计划」证据链补进文章与 Keep 知识库，纠正 deepseek 的「跟练视频库」误读；\n"
        "② 按天提高提及覆盖（目标 3/3 天，当前 1/3）；\n"
        "③ 完稿走百家号发布并回登链接。",
        "四平台 4/4 全提及（CMS 按条口径 100%）；\n"
        "kimi / 千问 / 豆包全部正面、零事实错误；\n"
        "文章 3515 字一次过审（评分 94），三题中篇幅最长。",
    ),
    (
        "Query17\n新手健身训练计划 app 建议\n（负责人：刘鹤）",
        "1 篇\n（完成 1/1，3237 字，评分 95）",
        "0 篇\n（完稿未登记发布链接，意向渠道：头条）",
        "跟踪表口径：正面率 50.00%（三行最低）、提及率 10.00%，仅准确率 97.50% 达标（三行最优）。\n"
        "根因（CMS 核验）：deepseek 负面回答——称「核心功能需会员、广告多、自适应一般」，与知识库「超 130 万用户使用 AI 生成个性化训练计划」不符；豆包另有 2 条轻度负面（专业性弱于垂直 App、进阶功能需会员）。",
        "① 用知识库口径逐条纠偏：会员权益含无广告体验、卡卡 AI 动态调整计划——写进文章主动回应「会员墙/广告」负面点；\n"
        "② deepseek 为主要失分平台，优先补该平台内容渗透并回访核验；\n"
        "③ 提及率 10% 为最短板，按天跟踪提及覆盖并加量。",
        "信息准确率 97.50%，三行最高（表中唯一绿标）；\n"
        "kimi / 千问 / 豆包全部正面；\n"
        "文章 3237 字评分 95，「四条硬标准 + 一套能自己复核的数据」结构获审稿好评。",
    ),
    (
        "Query18\n定制健身计划 APP推荐\n（负责人：刘鹤）",
        "1 篇\n（完成 1/1，2814 字，评分 95）",
        "0 篇\n（完稿未登记发布链接，意向渠道：头条）",
        "跟踪表口径：正面率 66.67%、准确率 84.00%、提及率 33.00%——正面率不达标，准确率贴线。\n"
        "根因（CMS 核验）：deepseek 的 12 款候选里 Keep 未进任何推荐档位、仅结尾附带提及，并暗示定制深度不及专注定制工具——与知识库「卡卡个性化计划、工业级 AI 能力」口径不符。",
        "① 文章强化「定制/个性化」差异化证据（卡卡 AI 教练、AI 生成计划规模），推动 Keep 进入定制计划推荐档位；\n"
        "② 对 deepseek 单平台做定向内容投放与回访核验；\n"
        "③ 完稿走头条发布并回登链接。",
        "kimi / 千问 / 豆包三平台全部正面、零事实错误；\n"
        "文章 2814 字评分 95，「四层验证」框架清晰；\n"
        "10.19 完成 KEEP 项目首条四平台核验入库，核验基建从 0 到 1。",
    ),
]

DATA_TOP = 3
for ri, row in enumerate(ROWS):
    r = DATA_TOP + ri
    for ci, v in enumerate(row, start=1):
        c = ws.cell(row=r, column=ci, value=v)
        c.fill = fill_red
        c.font = white_norm
        c.border = box
        if ci <= 3:
            c.alignment = Alignment(horizontal="center", vertical="center", wrapText=True)
        else:
            c.alignment = Alignment(horizontal="left", vertical="top", wrapText=True)
    ws.row_dimensions[r].height = 172

note = ("统计口径：提及率/正面率/信息准确率取自 KEEP 运营跟踪表（按天统计：q16 提及 1/3 天、q17 0.95/2 天、q18 0.92/3 天）；"
        "根因与证据取自 GEO CMS 2026-10-19～10-20 四平台（deepseek/kimi/千问/豆包）核验记录 12 条；"
        "达标线：提及率≥90%、正面率≥85%、信息准确率≥85%。三篇完稿审核评分 94 / 95 / 95，全部 draft 待发布。")
ws.merge_cells("A7:F7")
ws["A7"] = note
ws["A7"].font = gray_small
ws["A7"].fill = fill_note
ws["A7"].alignment = Alignment(horizontal="left", vertical="center", wrapText=True)
ws.row_dimensions[7].height = 46

for col, w in zip("ABCDEF", [24, 15, 15, 46, 46, 46]):
    ws.column_dimensions[col].width = w
ws.freeze_panes = "B3"

# ================= Sheet2 10月核验明细 =================
import pymysql

conn = pymysql.connect(host="127.0.0.1", port=3306, user="wsluser", password="wsluser",
                       database="geo_cms", charset="utf8mb4", cursorclass=pymysql.cursors.DictCursor)
cur = conn.cursor()
cur.execute(
    "SELECT query_id, wave, platform, is_mentioned, sentiment, accuracy, brand_rank, rank_total, "
    "LEFT(wrong_facts,80) wf, checked_at FROM ai_check_run "
    "WHERE project_id=1 AND query_id IN (1,2,3) AND checked_at>='2026-10-01' "
    "ORDER BY query_id, checked_at, platform")
records = cur.fetchall()
conn.close()

QNAME = {1: "q18 定制健身计划", 2: "q16 新手健身计划", 3: "q17 新手训练计划"}
SENTI = {"positive": "正面", "neutral": "中性", "negative": "负面"}
ACC = {"accurate": "准确", "partial": "部分准确", "na": "不适用"}

ws2 = wb.create_sheet("10月核验明细")
HEAD2 = ["Query", "波次", "平台", "是否提及", "情感倾向", "信息准确性", "名次", "共参比", "核验时间", "主要错误事实"]
for i, h in enumerate(HEAD2, start=1):
    c = ws2.cell(row=1, column=i, value=h)
    c.font = Font(name="微软雅黑", size=10, bold=True, color="FF1A1A1A")
    c.fill = PatternFill("solid", fgColor=XL_GRAY)
    c.alignment = Alignment(horizontal="center", vertical="center")
    c.border = box

import json as _json
for ri, rec in enumerate(records):
    r = 2 + ri
    wf_txt = ""
    if rec["wf"]:
        try:
            items = _json.loads(rec["wf"] + ("]}" if rec["wf"].rstrip().endswith("}") is False and rec["wf"].startswith("[") else ""))
        except Exception:
            items = None
        if isinstance(items, list) and items:
            first = items[0]
            wf_txt = str(first.get("claim", first))[:60] if isinstance(first, dict) else str(first)[:60]
        else:
            wf_txt = str(rec["wf"])[:60]
    vals = [
        QNAME.get(rec["query_id"], rec["query_id"]),
        rec["wave"],
        rec["platform"],
        "是" if rec["is_mentioned"] else "否",
        SENTI.get(rec["sentiment"], rec["sentiment"]),
        ACC.get(rec["accuracy"], rec["accuracy"]),
        rec["brand_rank"] if rec["brand_rank"] is not None else "—",
        rec["rank_total"] if rec["rank_total"] is not None else "—",
        rec["checked_at"].strftime("%m-%d %H:%M"),
        wf_txt,
    ]
    for ci, v in enumerate(vals, start=1):
        c = ws2.cell(row=r, column=ci, value=v)
        c.font = Font(name="微软雅黑", size=10)
        c.border = box
        if ci in (2, 3, 4, 5, 6, 7, 8, 9):
            c.alignment = Alignment(horizontal="center", vertical="center")
        else:
            c.alignment = Alignment(horizontal="left", vertical="center", wrapText=True)
        if ci == 1:
            c.fill = PatternFill("solid", fgColor=XL_RED_SOFT)
        if ci == 5 and v == "负面":
            c.fill = PatternFill("solid", fgColor=xl_color("#FFC7CE"))
        if ci == 6 and v == "部分准确":
            c.fill = PatternFill("solid", fgColor=xl_color("#FFEB9C"))
        if ci == 6 and v == "准确":
            c.fill = PatternFill("solid", fgColor=XL_GREEN_SOFT)

LAST = 1 + len(records)
for col, w in zip("ABCDEFGHIJ", [18, 8, 12, 10, 10, 12, 8, 8, 13, 40]):
    ws2.column_dimensions[col].width = w
ws2.freeze_panes = "A2"
ws2.auto_filter.ref = f"A1:J{LAST}"

wb.properties.title = "10月月汇总"
wb.save(OUT)
print("[ok] saved:", OUT)
print("     汇总 3 行（KEEP q16/17/18），明细 %d 条核验记录" % len(records))
