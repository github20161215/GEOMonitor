# -*- coding: utf-8 -*-
"""把 WorkBuddy 目录下的三篇 md 稿转成 Word：md 头部元信息移入文档信息区，不混进正文。"""
import io
import os
import re
import sys

from docx import Document
from docx.shared import Pt, Cm, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.enum.table import WD_TABLE_ALIGNMENT
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

SRC_DIR = r"C:\Users\40776\WorkBuddy\2026-11-02-10-05-31\新华三_GEO文章"
FILES = [
    "01_数据中心交换机怎么选_头条号对比评测.md",
    "02_企业园区网5个常见故障点_头条号场景清单.md",
    "03_VMware国产化替代选型_百家号选型指南.md",
]
SEC_RE = re.compile(r"^[一二三四五六七八九十]+、")
BAD = re.compile(r'[\\/:*?"<>|\r\n]+')


def set_run_font(run, cn="宋体", size=None, bold=None, color=None):
    run.font.name = cn
    rpr = run._element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.append(rf)
    for a in ("w:eastAsia", "w:ascii", "w:hAnsi", "w:cs"):
        rf.set(qn(a), cn)
    if size is not None:
        run.font.size = Pt(size)
    if bold is not None:
        run.font.bold = bold
    if color is not None:
        run.font.color.rgb = color


def style_font(style, cn, size, bold=False, color=RGBColor(0, 0, 0)):
    style.font.name = cn
    style.font.size = Pt(size)
    style.font.bold = bold
    style.font.color.rgb = color
    rpr = style.element.get_or_add_rPr()
    rf = rpr.find(qn("w:rFonts"))
    if rf is None:
        rf = OxmlElement("w:rFonts")
        rpr.append(rf)
    for a in ("w:eastAsia", "w:ascii", "w:hAnsi", "w:cs"):
        rf.set(qn(a), cn)


def add_hr(doc):
    p = doc.add_paragraph()
    pr = p._p.get_or_add_pPr()
    pbdr = OxmlElement("w:pBdr")
    bottom = OxmlElement("w:bottom")
    bottom.set(qn("w:val"), "single")
    bottom.set(qn("w:sz"), "6")
    bottom.set(qn("w:space"), "1")
    bottom.set(qn("w:color"), "BFBFBF")
    pbdr.append(bottom)
    pr.append(pbdr)


def parse_md(path):
    lines = [l.rstrip("\n") for l in open(path, encoding="utf-8")]
    title, alts, meta, body = "", [], [], []
    in_body = False
    for ln in lines:
        s = ln.strip()
        if not s:
            if in_body:
                body.append("")
            continue
        if not in_body:
            if s.startswith("# "):
                title = s[2:].strip()
            elif s.startswith(">"):
                alts.append(s.lstrip("> ").strip())
            elif s.startswith("- "):
                meta.append(s[2:].strip())
            elif s.startswith("---"):
                in_body = True
            continue
        body.append(s)
    return title, alts, meta, body


def add_table(doc, rows):
    cols = max(len(r) for r in rows)
    t = doc.add_table(rows=len(rows), cols=cols)
    t.style = "Table Grid"
    t.alignment = WD_TABLE_ALIGNMENT.CENTER
    for i, row in enumerate(rows):
        for j in range(cols):
            cell = t.cell(i, j)
            cell.paragraphs[0].paragraph_format.space_after = Pt(2)
            txt = row[j] if j < len(row) else ""
            set_run_font(cell.paragraphs[0].add_run(txt), "宋体", 9, bold=(i == 0))
    return t


def add_body(doc, body):
    buf = []
    for line in body:
        if "|" in line and line.count("|") >= 1 and not line.startswith("Q：") and not line.startswith("A："):
            cells = [c.strip() for c in line.strip("|").split("|")]
            if all(re.fullmatch(r"[-: ]*", c) for c in cells):
                continue
            buf.append(cells)
            continue
        if buf:
            add_table(doc, buf)
            buf = []
            doc.add_paragraph()
        if line.startswith("【"):
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(6)
            r = p.add_run(line)
            set_run_font(r, "微软雅黑", 11, bold=True, color=RGBColor(0x1F, 0x3B, 0x63))
        elif SEC_RE.match(line):
            p = doc.add_paragraph(style="Heading 2")
            r = p.add_run(line)
            set_run_font(r, "微软雅黑", 13, bold=True, color=RGBColor(0x1F, 0x3B, 0x63))
        elif line.startswith("Q："):
            p = doc.add_paragraph()
            p.paragraph_format.space_before = Pt(8)
            r = p.add_run(line)
            set_run_font(r, "微软雅黑", 10.5, bold=True)
        else:
            p = doc.add_paragraph()
            r = p.add_run(line)
            set_run_font(r, "宋体", 10.5)
    if buf:
        add_table(doc, buf)


def build(md_path, out_path):
    title, alts, meta, body = parse_md(md_path)
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2.6)
    sec.top_margin, sec.bottom_margin = Cm(2.4), Cm(2.2)

    normal = doc.styles["Normal"]
    style_font(normal, "宋体", 10.5)
    normal.paragraph_format.line_spacing = 1.45
    normal.paragraph_format.space_after = Pt(5)
    for name, size in (("Heading 1", 17), ("Heading 2", 13)):
        st = doc.styles[name]
        style_font(st, "微软雅黑", size, bold=True, color=RGBColor(0x1F, 0x3B, 0x63))
        st.paragraph_format.space_before = Pt(14)
        st.paragraph_format.space_after = Pt(8)

    p = doc.add_paragraph(style="Heading 1")
    set_run_font(p.add_run(title), "微软雅黑", 17, bold=True, color=RGBColor(0x1F, 0x3B, 0x63))

    chars = len(re.sub(r"\s", "", "".join(body)))
    for m in meta:
        q = doc.add_paragraph()
        q.paragraph_format.space_after = Pt(2)
        set_run_font(q.add_run(m), "宋体", 8.5, color=RGBColor(0x80, 0x80, 0x80))
    q = doc.add_paragraph()
    q.paragraph_format.space_after = Pt(2)
    set_run_font(q.add_run(f"正文字数：约 {chars} 字　｜　源文件：{os.path.basename(md_path)}"),
                 "宋体", 8.5, color=RGBColor(0x80, 0x80, 0x80))
    for a in alts:
        q = doc.add_paragraph()
        q.paragraph_format.space_after = Pt(2)
        set_run_font(q.add_run(a), "宋体", 8.5, color=RGBColor(0x99, 0x99, 0x99))

    add_hr(doc)
    add_body(doc, body)

    doc.add_paragraph()
    add_hr(doc)
    tail = doc.add_paragraph()
    set_run_font(tail.add_run("正文与源稿一致；使用画像、关联提问、备选标题与自查分数已移入文档信息区，未混入正文。"),
                 "宋体", 8, color=RGBColor(0x80, 0x80, 0x80))
    doc.save(out_path)
    return title, chars, len(body)


def main():
    for f in FILES:
        md = os.path.join(SRC_DIR, f)
        title, alts, meta, body = parse_md(md)
        out = os.path.join(SRC_DIR, BAD.sub("·", title).strip() + ".docx")
        t, chars, nlines = build(md, out)
        print(f"OK  {os.path.basename(out)}")
        print(f"    标题={t}")
        print(f"    字数≈{chars}　段落行={nlines}　备选标题={len(alts)}　元信息={len(meta)}")


if __name__ == "__main__":
    main()
