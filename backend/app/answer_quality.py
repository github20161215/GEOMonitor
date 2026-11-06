"""回答完整性判定。

背景（2026-11-06）：DeepSeek 三条回答分别只有 198/79/158 字就落库，且被
`successful_platforms()` 当成「当天已成功」，导致补采直接跳过。这里做一道
保守的服务端守门：明显截断的回答标记 `is_complete=False`，不计入当天成功，
下次连接分享时自动补采。

只做低误判的判定，宁可漏判也不要把正常短回答标成坏数据。
"""

from __future__ import annotations

import re

# 只对「正常回答一定很长」的平台做长度判定，避免把真实短回答反复判成截断。
# 0 = 不按长度判定，只看结尾形态。
PLATFORM_MIN_CHARS = {
    "deepseek": 200,
    "doubao": 200,
}
DEFAULT_MIN_CHARS = 0

# 结尾只剩孤立角标/编号：DeepSeek 截断的典型形态（"96%。- 1 - 3 -"）
# 只匹配纯数字/横线组成的行，不匹配 "第3点"、"3. 总结" 这类正常内容。
DANGLING_MARKERS = re.compile(
    r"^[-–—•*\s]*(?:\d{1,3})(?:[-–—•*\s]+\d{1,3})*[-–—•*\s]*$"
)


def looks_truncated(text: str, platform_code: str = "", min_chars: int | None = None) -> tuple[bool, str]:
    """返回 (是否疑似截断, 原因)。空正文视为截断。"""
    t = (text or "").strip()
    if not t:
        return True, "正文为空"
    floor = int(min_chars) if min_chars else PLATFORM_MIN_CHARS.get(
        (platform_code or "").lower(), DEFAULT_MIN_CHARS
    )
    if floor > 0 and len(t) < floor:
        return True, f"正文仅 {len(t)} 字，低于该平台正常长度（≥{floor}）"
    lines = [ln.strip() for ln in t.splitlines() if ln.strip()]
    if lines and DANGLING_MARKERS.match(lines[-1]):
        return True, f"结尾停在孤立角标「{lines[-1][:16]}」"
    return False, ""
