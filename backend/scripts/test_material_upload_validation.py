"""回归：知识库上传必须明确拒绝不支持格式和无法提取正文的文件。"""
from __future__ import annotations

import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi import HTTPException  # noqa: E402

from app.routers import admin  # noqa: E402


def expect_status(code: int, filename: str, data: bytes) -> str:
    try:
        admin._required_material_text(filename, data)
    except HTTPException as exc:
        assert exc.status_code == code, (filename, exc.status_code, exc.detail)
        return str(exc.detail)
    raise AssertionError(f"{filename} 应返回 HTTP {code}")


def main() -> None:
    detail = expect_status(415, "legacy.doc", b"legacy word")
    assert ".doc" in detail and "docx" in detail, detail
    detail = expect_status(415, "slides.pptx", b"pptx")
    assert "pptx" in detail, detail
    expect_status(422, "empty.txt", b"")
    expect_status(422, "scan.pdf", b"not a text pdf")

    text = admin._required_material_text(
        "normal.txt", "这是可提取的知识库正文。".encode("utf-8"))
    assert text == "这是可提取的知识库正文。", text
    csv_text = admin._required_material_text(
        "table.csv", "名称,说明\n戴尔,知识库".encode("utf-8"))
    assert "戴尔 | 知识库" in csv_text, csv_text
    print("material upload validation: OK")


if __name__ == "__main__":
    main()
