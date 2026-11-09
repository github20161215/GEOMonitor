"""真实平台分享链接抓取取样。

用法：
  python scripts/probe_share_capture.py yuanbao "数据中心交换机主流厂商有哪些？"
  python scripts/probe_share_capture.py deepseek "..."

使用本机 %APPDATA%/AnswerBitCollector/profiles 的登录态；运行前关闭采集小组件。
会真实提问一次，并打印 ShareUrlCapturer 的结果元数据（status/source/attempt/errors）。
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from desktop.collector import LocalCollector, start_playwright  # noqa: E402

CHAT_URLS = {
    "yuanbao": "https://yuanbao.tencent.com/chat",
    "deepseek": "https://chat.deepseek.com",
    "qwen": "https://www.qianwen.com/",
    "doubao": "https://www.doubao.com/chat/",
    "kimi": "https://www.kimi.com/",
}


def app_dir() -> str:
    base = os.environ.get("APPDATA") or os.path.expanduser("~")
    return os.path.join(base, "AnswerBitCollector")


def main() -> None:
    code = (sys.argv[1] if len(sys.argv) > 1 else "yuanbao").strip()
    if code not in CHAT_URLS:
        raise SystemExit("平台必须是：" + ", ".join(CHAT_URLS))
    question = (sys.argv[2] if len(sys.argv) > 2
                else "数据中心交换机主流厂商有哪些？").strip()
    base = app_dir()
    out_dir = os.path.join(base, "probes", time.strftime("%Y%m%d-%H%M%S") + f"-{code}-share")
    os.makedirs(out_dir, exist_ok=True)
    print(f"输出目录：{out_dir}")
    print(f"平台：{code} · 问题：{question}")

    collector = LocalCollector(
        os.path.join(base, "profiles"), print,
        failures_root=os.path.join(base, "failures"),
    )
    cfg = {
        "code": code, "name": code, "chat_url": CHAT_URLS[code],
        "timeout": 300,
    }
    pw = None
    ctx = None
    result: dict = {"platform": code, "question": question, "out_dir": out_dir}
    try:
        pw, flavor = start_playwright(prefer_patchright=True)
        print(f"浏览器驱动：{flavor}")
        ctx = collector.launch_context(pw, code, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        text, links = collector.ask(page, cfg, question, first=True)
        result.update({
            "ok": True,
            "answer_chars": len(text or ""),
            "link_count": len(links or []),
            "share_url": collector.last_share_url,
            "share_capture": collector.last_share_capture,
        })
        print("回答字数：", len(text or ""))
        print("信源数：", len(links or []))
        print("分享链接：", collector.last_share_url)
        print("抓取元数据：")
        print(json.dumps(collector.last_share_capture, ensure_ascii=False, indent=2))
    except Exception as exc:  # noqa: BLE001
        result.update({
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "share_capture": getattr(collector, "last_share_capture", {}),
            "trace": traceback.format_exc()[:6000],
        })
        print(f"失败：{type(exc).__name__}: {exc}")
        print(json.dumps(result.get("share_capture"), ensure_ascii=False, indent=2))
    finally:
        if ctx is not None:
            try:
                ctx.close()
            except Exception:  # noqa: BLE001
                pass
        if pw is not None:
            try:
                pw.stop()
            except Exception:  # noqa: BLE001
                pass
    with open(os.path.join(out_dir, "result.json"), "w", encoding="utf-8") as f:
        json.dump(result, f, ensure_ascii=False, indent=2)
    print("结果已保存：", os.path.join(out_dir, "result.json"))


if __name__ == "__main__":
    main()
