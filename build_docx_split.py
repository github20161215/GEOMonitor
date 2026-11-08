# -*- coding: utf-8 -*-
r"""把三篇稿子按标题各存成一个 docx，输出到工作区下的 文档 目录。正文与后台一致，仅标题为优化后版本。"""
import io
import os
import re
import sys

from docx import Document
from docx.shared import Pt, Cm, RGBColor
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml.ns import qn
from docx.oxml import OxmlElement

from build_h3c_docx import ARTICLES, set_run_font, style_font, add_body, add_hr

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

OUT_DIR = os.path.abspath("文档")
BAD = re.compile(r'[\\/:*?"<>|\r\n]+')


def safe_name(title: str) -> str:
    name = BAD.sub("·", title).strip().strip(".")
    return name + ".docx"


def build_one(art: dict, path: str) -> None:
    doc = Document()
    sec = doc.sections[0]
    sec.page_width, sec.page_height = Cm(21), Cm(29.7)
    sec.left_margin = sec.right_margin = Cm(2.6)
    sec.top_margin, sec.bottom_margin = Cm(2.4), Cm(2.2)

    normal = doc.styles["Normal"]
    style_font(normal, "宋体", 10.5)
    normal.paragraph_format.line_spacing = 1.45
    normal.paragraph_format.space_after = Pt(5)

    p = doc.add_paragraph(style="Heading 1")
    set_run_font(p.add_run(art["new_title"]), "微软雅黑", 18, bold=True,
                 color=RGBColor(0x1F, 0x3B, 0x63))

    chars = len(re.sub(r"\s", "", art["content"]))
    meta = doc.add_paragraph()
    meta.paragraph_format.space_after = Pt(2)
    set_run_font(meta.add_run(
        f"文章 ID：{art['id']}　｜　发布渠道：{art['channel']}　｜　状态：已发布　｜　正文字数：约 {chars} 字"),
        "宋体", 8.5, color=RGBColor(0x80, 0x80, 0x80))

    meta2 = doc.add_paragraph()
    meta2.paragraph_format.space_after = Pt(2)
    set_run_font(meta2.add_run(f"关联提问：{art['query']}"), "宋体", 8.5,
                 color=RGBColor(0x80, 0x80, 0x80))

    if art.get("query_url"):
        meta3 = doc.add_paragraph()
        meta3.paragraph_format.space_after = Pt(2)
        set_run_font(meta3.add_run(f"发布链接：{art['query_url']}"), "宋体", 8.5,
                     color=RGBColor(0x80, 0x80, 0x80))

    meta4 = doc.add_paragraph()
    meta4.paragraph_format.space_after = Pt(4)
    set_run_font(meta4.add_run(f"原标题：{art['old_title']}"), "宋体", 8.5,
                 color=RGBColor(0xB0, 0x50, 0x50))

    add_hr(doc)
    add_body(doc, art["content"])

    doc.add_paragraph()
    add_hr(doc)
    tail = doc.add_paragraph()
    set_run_font(tail.add_run("正文与 AnswerBit GEO 内容管理后台逐字一致，仅标题为优化后版本。"),
                 "宋体", 8, color=RGBColor(0x80, 0x80, 0x80))

    doc.save(path)


def verify(art: dict, path: str) -> dict:
    doc = Document(path)
    texts = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
    head_ok = texts[0] == art["new_title"]
    joined = re.sub(r"\s+", "", "".join(texts))
    src = re.sub(r"\s+", "", art["content"])
    body_ok = src in joined
    q_count = sum(1 for t in texts if t.startswith("Q："))
    sec_count = sum(1 for t in texts if re.match(r"^[一二三四五六七八九十]+、", t))
    return {
        "file": os.path.basename(path),
        "heading_ok": head_ok,
        "body_verbatim": body_ok,
        "source_chars": len(src),
        "paras": len(texts),
        "sections": sec_count,
        "faq": q_count,
        "kb": round(os.path.getsize(path) / 1024, 1),
    }


def main():
    os.makedirs(OUT_DIR, exist_ok=True)
    results = []
    for i, art in enumerate(ARTICLES, start=1):
        path = os.path.join(OUT_DIR, safe_name(art["new_title"]))
        build_one(art, path)
        results.append(verify(art, path))

    print(f"输出目录：{OUT_DIR}\n")
    all_ok = True
    for i, r in enumerate(results, start=1):
        all_ok &= r["heading_ok"] and r["body_verbatim"]
        print(f"{i}. {r['file']}")
        print(f"   标题正确={r['heading_ok']}　正文逐字一致={r['body_verbatim']}　"
              f"源字数={r['source_chars']}　段落={r['paras']}　小节={r['sections']}　FAQ={r['faq']}　{r['kb']} KB")
    print("\nALL_OK" if all_ok else "\nFAILED")


if __name__ == "__main__":
    main()
