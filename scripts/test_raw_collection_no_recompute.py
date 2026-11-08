"""Regression: collection and manual record writes never recompute tag metrics.

Tagging (mention/rank/sentiment/accuracy) has been removed; writing an answer
must only store the raw fields and must not trigger metrics recompute.
"""

from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent


def function_source(rel: str, name: str) -> str:
    path = ROOT / rel
    source = path.read_text(encoding="utf-8")
    tree = ast.parse(source)
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    raise AssertionError(f"{name} not found in {rel}")


def main() -> None:
    forbidden = [
        ("backend/app/collector.py", "run_collection", "recompute"),
        ("backend/app/collector.py", "run_single_prompt", "recompute"),
        ("backend/app/routers/collect_share.py", "desktop_finish", "recompute"),
        ("backend/app/routers/admin.py", "fetch_share_content", "recompute"),
        ("backend/app/routers/admin.py", "_bg_platform_test", "recompute"),
        ("backend/app/routers/admin.py", "_bg_platform_test", "write_answer"),
    ]
    for rel, func, token in forbidden:
        src = function_source(rel, func)
        assert token not in src, f"{func} in {rel} still contains {token}"

    # 手动 MCP 录入/改文/删除也不再触发打标指标重算
    for func in ("import_record", "update_record", "delete_record"):
        src = function_source("backend/app/routers/mcp_api.py", func)
        assert "recompute_run" not in src, f"{func} still recomputes tag metrics"

    print("raw collection no-recompute: OK")


if __name__ == "__main__":
    main()
