# -*- coding: utf-8 -*-
"""校验导出的 docx：标题、结构、正文与后台内容逐字一致。"""
import io
import re
import sys
from docx import Document
from build_h3c_docx import ARTICLES

PATH = "新华三_GEO三篇稿件_标题优化版_20261105.docx"

sys.stdout = io.TextIOWrapper(sys.stdout.buffer, encoding="utf-8", errors="replace", line_buffering=True)

doc = Document(PATH)

paras = [p for p in doc.paragraphs]
texts = [p.text.strip() for p in paras if p.text.strip()]

print("段落总数:", len(doc.paragraphs), "| 非空段落:", len(texts))
print("表格数:", len(doc.tables), "| 表格行数:", [len(t.rows) for t in doc.tables])

# 1) 标题表
table = doc.tables[0]
print("\n-- 标题对照表 --")
for row in table.rows:
    print(" | ".join(c.text.strip() for c in row.cells))

# 2) 每篇的标题与正文完整性
print("\n-- 正文完整性 --")
for idx, art in enumerate(ARTICLES, start=1):
    head = f"{idx}. {art['new_title']}"
    assert head in doc.paragraphs[0].text or any(p.text.strip() == head for p in paras), head
    expected = art["content"]
    # 收集该篇正文段落：从标题之后到下一篇标题之前
    start = None
    end = len(texts)
    for i, t in enumerate(texts):
        if t == head:
            start = i + 1
        elif start is not None and idx < len(ARTICLES) and re.match(r"^\d\. ", t) \
                and t.endswith(ARTICLES[idx]["new_title"]) and i > start:
            end = i
            break
    got = "\n".join(texts[start:end])
    norm = lambda s: re.sub(r"\s+", "", s)
    # 正文段落里混入了元信息行，逐条比对正文行
    body_lines = [l.strip() for l in expected.split("\n") if l.strip()]
    missing = [l for l in body_lines if norm(l) not in norm(got)]
    print(f"{idx}. {art['new_title'][:24]}… 正文行 {len(body_lines)} 行，缺失 {len(missing)} 行")
    for m in missing[:3]:
        print("   缺失:", m[:60])

# 3) 逐字全等校验（整篇拼接）
print("\n-- 整篇逐字比对 --")
for idx, art in enumerate(ARTICLES, start=1):
    head = f"{idx}. {art['new_title']}"
    start = texts.index(head) + 1
    if idx < len(ARTICLES):
        end = texts.index(f"{idx + 1}. {ARTICLES[idx]['new_title']}")
    else:
        end = len(texts) - 1  # 去掉文末说明
    joined = re.sub(r"\s+", "", "".join(texts[start:end]))
    src = re.sub(r"\s+", "", art["content"])
    # 元信息行会额外出现在开头，用包含判断
    ok = src in joined
    print(f"第 {idx} 篇：正文{'完全包含' if ok else '不匹配'}（源 {len(src)} 字 / 文档 {len(joined)} 字）")
    if not ok:
        for k in range(min(len(src), len(joined))):
            if src[k] != joined[k]:
                print("   首个差异位置", k, ":", src[k:k + 30], "||", joined[k:k + 30])
                break
