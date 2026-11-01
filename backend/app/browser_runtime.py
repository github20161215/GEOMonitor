"""Browser launch settings and runtime capability detection.

The production API image ships Playwright with Chromium for server-side trial
collection.  The share page still probes the capability so deployments can
explicitly disable it or expose a clear diagnostic when the runtime is broken.
"""

from __future__ import annotations

import importlib.util
import os
import shutil

# Cached capability probe. Detection starts the Playwright driver, which is too
# expensive to repeat on every share-page load; reset after an admin install.
_STATUS_CACHE: dict | None = None


def chromium_sandbox_enabled() -> bool:
    """Keep Chromium's sandbox on Windows; allow explicit opt-in elsewhere."""
    override = os.getenv("BROWSER_CHROMIUM_SANDBOX", "").strip().lower()
    if override in {"1", "true", "yes", "on"}:
        return True
    if override in {"0", "false", "no", "off"}:
        return False
    return os.name == "nt"


def _driver_module() -> str:
    """Return the installed driver module name, patchright first."""
    for name in ("patchright", "playwright"):
        try:
            if importlib.util.find_spec(name) is not None:
                return name
        except (ImportError, ValueError):
            continue
    return ""


def _system_chrome() -> str:
    """Best-effort lookup for a system Chrome/Chromium (channel="chrome" path)."""
    if os.name == "nt":
        roots = (
            os.getenv("PROGRAMFILES"),
            os.getenv("PROGRAMFILES(X86)"),
            os.getenv("LOCALAPPDATA"),
        )
        rels = (
            r"Google\Chrome\Application\chrome.exe",
            r"Chromium\Application\chrome.exe",
        )
        for root in roots:
            if not root:
                continue
            for rel in rels:
                path = os.path.join(root, rel)
                if os.path.isfile(path):
                    return path
        return ""
    for name in ("google-chrome-stable", "google-chrome", "chromium", "chromium-browser"):
        path = shutil.which(name)
        if path:
            return path
    return ""


def _driver_chromium(driver: str) -> str:
    """Path of the browser bundled with the driver; empty when not installed."""
    try:
        module = __import__(f"{driver}.sync_api", fromlist=["sync_playwright"])
        with module.sync_playwright() as p:
            return p.chromium.executable_path or ""
    except Exception:  # noqa: BLE001 - probe must never raise
        return ""


def server_browser_status(refresh: bool = False) -> dict:
    """Whether this process can launch a browser for server-side collection.

    Returns ``{available, enabled, driver, reason}``.  ``SERVER_BROWSER_ENABLED``
    is an explicit deployment switch: ``0/false/no/off`` disables the web path
    even when a runtime happens to be installed.
    """
    global _STATUS_CACHE
    if _STATUS_CACHE is not None and not refresh:
        return dict(_STATUS_CACHE)

    enabled = (os.getenv("SERVER_BROWSER_ENABLED") or "").strip().lower() not in {
        "0", "false", "no", "off",
    }
    driver = _driver_module() if enabled else ""
    reason = ""
    available = False

    if not enabled:
        reason = "服务器浏览器采集已由部署方关闭（SERVER_BROWSER_ENABLED=0）"
    elif not driver:
        reason = "服务器未安装 Playwright/Patchright（当前部署不包含浏览器运行时）"
    else:
        bundled = _driver_chromium(driver)
        if (bundled and os.path.isfile(bundled)) or _system_chrome():
            available = True
        else:
            reason = f"已安装 {driver}，但未找到可用的 Chrome/Chromium 内核"

    _STATUS_CACHE = {
        "available": available,
        "enabled": enabled,
        "driver": driver,
        "reason": reason,
    }
    return dict(_STATUS_CACHE)


def reset_server_browser_status() -> None:
    """Drop the cached probe, e.g. after the admin installs the runtime."""
    global _STATUS_CACHE
    _STATUS_CACHE = None
