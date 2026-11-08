# -*- coding: utf-8 -*-
"""校验生成的 docx：表格、正文完整性、元信息位置。"""
import os
import re
import sys

from docx import Document

sys.stdout.reconfigure(encoding="utf-8", errors="replace")

SRC_DIR = r"C:\Users\40776\WorkBuddy\2026-11-02-10-05-31\新华三_GEO文章"
FILES = [
    "01_数据中心交换机怎么选_头条号对比评测.md",
    "02_企业园区网5个常见故障点_头条号场景清单.md",
    "03_VMware国产化替代选型_百家号选型指南.md",
]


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


norm = lambda s: re.sub(r"\s+", "", s)

for f in FILES:
    md = os.path.join(SRC_DIR, f)
    title, alts, meta, body = parse_md(md)
    out = os.path.join(SRC_DIR, re.sub(r'[\\/:*?"<>|\r\n]+', "·", title).strip() + ".docx")
    d = Document(out)
    texts = [p.text.strip() for p in d.paragraphs if p.text.strip()]
    joined = norm("".join(texts))
    for tb in d.tables:
        for row in tb.rows:
            for c in row.cells:
                joined += norm(c.text)

    missing = []
    for line in body:
        if not line:
            continue
        for chunk in line.split("|"):
            chunk = norm(chunk)
            if chunk and chunk not in joined:
                missing.append(chunk[:30])

    body_first = next((t for t in texts if t.startswith("【")), "")
    print(f"== {os.path.basename(out)}")
    print(f"   表格数={len(d.tables)} 每个表格行数={[len(t.rows) for t in d.tables]} 段落数={len(texts)}")
    print(f"   正文覆盖完整={not missing} 缺失片段数={len(missing)} {missing[:3]}")
    print(f"   文档标题={texts[0][:50]}")
    print(f"   正文首段={body_first[:40]}")
    print(f"   元信息是否只在正文前={'是' if texts.index(meta[0]) < texts.index(body_first) else '否'}")
