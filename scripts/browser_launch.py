"""Playwright 浏览器启动公共逻辑。

优先使用 Playwright 自带 Chromium；本机未安装 Chromium 时，按顺序回退到系统
Chrome（Program Files -> Program Files (x86) -> LocalAppData）。两者都不可用
时给出明确的安装提示并失败，避免“浏览器没装却当成测试通过”。
"""
from __future__ import annotations

import os
from pathlib import Path

INSTALL_HINT = (
    "Playwright Chromium 与系统 Chrome 均不可用；请先执行 "
    "`python -m playwright install chromium`。"
)

CHROME_CANDIDATES = [
    Path(os.environ.get("ProgramFiles", "C:/Program Files")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("ProgramFiles(x86)", "C:/Program Files (x86)")) / "Google/Chrome/Application/chrome.exe",
    Path(os.environ.get("LocalAppData", "")) / "Google/Chrome/Application/chrome.exe",
]


def launch_chromium(p, *, headless: bool = True):
    """启动 Chromium；返回 Playwright Browser 对象。"""
    try:
        return p.chromium.launch(headless=headless)
    except Exception as first:
        for chrome in CHROME_CANDIDATES:
            if not chrome.exists():
                continue
            try:
                return p.chromium.launch(headless=headless, executable_path=str(chrome))
            except Exception:
                continue
        raise RuntimeError(f"{INSTALL_HINT} 原始错误：{first}") from first
