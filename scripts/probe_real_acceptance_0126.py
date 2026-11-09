"""0.1.26 真实平台验收：DeepSeek 两条 + 千问两条（只本地采集，不回传生产）。

用法：
  python scripts/probe_real_acceptance_0126.py

会使用本机 %APPDATA%\\AnswerBitCollector\\profiles 的登录态，运行前关闭采集小组件。
结果保存到 %APPDATA%\\AnswerBitCollector\\e2e\\<时间>-0.1.26\\：
  - summary.json   结构化验收数据（含正文全文、信源、完成判据）
  - run.log        采集器日志
  - q*.txt         每条回答全文，便于人工核对
"""

from __future__ import annotations

import json
import os
import sys
import time
import traceback
from urllib.parse import urlparse

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from desktop.collector import (  # noqa: E402
    CaptchaError,
    LocalCollector,
    start_playwright,
)

APP_DIR = os.path.join(
    os.environ.get("APPDATA") or os.path.expanduser("~"), "AnswerBitCollector")
OUT_DIR = os.path.join(
    APP_DIR, "e2e", time.strftime("%Y%m%d-%H%M%S") + "-0.1.26")
os.makedirs(OUT_DIR, exist_ok=True)

# 平台自身域名：这些链接不算外部信源
OWN_HOSTS = (
    "deepseek.com",
    "qianwen.com", "qianwen.my.cn", "qwen.ai", "tongyi.com",
    "mmstat.com", "aliapp.org", "aliyun.com", "aliyuncs.com", "alicdn.com",
)
ASSET_SUFFIXES = (
    ".png", ".jpg", ".jpeg", ".gif", ".webp", ".svg", ".ico", ".bmp",
    ".css", ".js", ".mjs", ".map", ".woff", ".woff2", ".ttf", ".eot", ".otf",
    ".mp4", ".m4v", ".webm", ".mov", ".mp3", ".wav", ".ogg",
)

PLATFORMS = {
    "deepseek": {
        "code": "deepseek",
        "name": "DeepSeek",
        "chat_url": "https://chat.deepseek.com",
        "timeout": 300,
    },
    "qwen": {
        "code": "qwen",
        "name": "千问",
        "chat_url": "https://www.qianwen.com/",
        "timeout": 300,
    },
}

QUESTIONS = {
    "deepseek": [
        "数据中心交换机主流厂商有哪些？",
        "数据中心液冷散热方案的主要供应商有哪些？",
    ],
    "qwen": [
        "数据中心交换机主流厂商有哪些？",
        "企业级 Wi-Fi 6 接入点的主要厂商有哪些？",
    ],
}

EVENTS = {"captcha_prompt": 0, "captcha_passed": 0, "captcha_timeout": 0}
PARTIAL: dict[str, list[dict]] = {}
LOG_PATH = os.path.join(OUT_DIR, "run.log")


def log(msg: str) -> None:
    if "等待人工过码" in msg:
        EVENTS["captcha_prompt"] += 1
    if "验证已通过" in msg:
        EVENTS["captcha_passed"] += 1
    line = f"[{time.strftime('%H:%M:%S')}] {msg}"
    print(line, flush=True)
    try:
        with open(LOG_PATH, "a", encoding="utf-8") as f:
            f.write(line + "\n")
    except Exception:  # noqa: BLE001
        pass


def external_links(links: list[str]) -> list[str]:
    out: list[str] = []
    for raw in links or []:
        raw = (raw or "").strip()
        try:
            parsed = urlparse(raw)
        except ValueError:
            continue
        if parsed.scheme not in ("http", "https"):
            continue
        host = (parsed.hostname or "").lower()
        if host.startswith("www."):
            host = host[4:]
        if not host or any(
                host == root or host.endswith("." + root) for root in OWN_HOSTS):
            continue
        if (parsed.path or "").lower().endswith(ASSET_SUFFIXES):
            continue
        out.append(raw)
    return out


def ask_one(collector: LocalCollector, page, cfg: dict, question: str,
            first: bool, index: int) -> dict:
    events_before = dict(EVENTS)
    started = time.time()
    item: dict = {
        "index": index,
        "question": question,
        "first": first,
        "started_at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        text, links = collector.ask(page, cfg, question, first=first)
        external = external_links(links)
        item.update({
            "ok": True,
            "elapsed_seconds": round(time.time() - started, 1),
            "answer_len": len(text or ""),
            "answer_head": (text or "")[:300],
            "answer_tail": (text or "")[-300:],
            "answer": text or "",
            "links": links,
            "link_count": len(links or []),
            "external_links": external,
            "external_link_count": len(external),
            "share_url": getattr(collector, "last_share_url", ""),
            "complete": bool(getattr(collector, "last_complete", False)),
            "completion_source": getattr(
                collector, "last_completion_source", ""),
            "stream_ok": bool(getattr(collector, "last_stream_ok", False)),
            "stream_complete": bool(
                getattr(collector, "last_stream_complete", False)),
            "stream_content_filtered": bool(
                getattr(collector, "last_stream_content_filtered", False)),
            "stream_answer_len": len(
                getattr(collector, "last_stream_answer", "") or ""),
            "stream_link_count": len(
                getattr(collector, "last_stream_links", []) or []),
            "stream_summary": getattr(collector, "last_stream_summary", []),
            "page_url": getattr(page, "url", ""),
        })
        text_path = os.path.join(OUT_DIR, f"q{index}.txt")
        with open(text_path, "w", encoding="utf-8") as f:
            f.write(text or "")
            f.write("\n\n--- links ---\n")
            f.write("\n".join(links or []))
        item["answer_file"] = text_path
        try:
            with open(os.path.join(OUT_DIR, f"dom_q{index}.html"),
                      "w", encoding="utf-8") as f:
                f.write(page.content())
        except Exception:  # noqa: BLE001
            pass
    except CaptchaError as exc:
        EVENTS["captcha_timeout"] += 1
        item.update({
            "ok": False,
            "elapsed_seconds": round(time.time() - started, 1),
            "error_type": "CaptchaError",
            "error": str(exc),
            "page_url": getattr(page, "url", ""),
        })
    except Exception as exc:  # noqa: BLE001
        item.update({
            "ok": False,
            "elapsed_seconds": round(time.time() - started, 1),
            "error_type": type(exc).__name__,
            "error": str(exc),
            "trace": traceback.format_exc()[:6000],
            "page_url": getattr(page, "url", ""),
        })
    item["captcha_events"] = {
        "prompt": EVENTS["captcha_prompt"] - events_before["captcha_prompt"],
        "passed": EVENTS["captcha_passed"] - events_before["captcha_passed"],
    }
    return item


def run_platform(code: str) -> list[dict]:
    cfg = PLATFORMS[code]
    results: list[dict] = []
    pw = None
    ctx = None
    try:
        pw, flavor = start_playwright(prefer_patchright=True)
        log(f"{code} 浏览器驱动：{flavor}")
        ctx = collector.launch_context(pw, code, headless=False)
        page = ctx.pages[0] if ctx.pages else ctx.new_page()
        for i, question in enumerate(QUESTIONS[code], 1):
            item = ask_one(collector, page, cfg, question, first=(i == 1), index=i)
            results.append(item)
            log(
                f"{code} 第 {i} 条："
                + ("OK" if item.get("ok") else f"FAIL {item.get('error_type')}")
                + f" · 正文 {item.get('answer_len', 0)} 字"
                + f" · 信源 {item.get('link_count', 0)} 条"
                + f" · complete={item.get('complete')}"
                + f" · source={item.get('completion_source')}"
            )
            PARTIAL[code] = list(results)
            write_summary({"platforms": PARTIAL})
            if not item.get("ok"):
                break
    except Exception as exc:  # noqa: BLE001
        log(f"{code} 平台级失败：{type(exc).__name__}: {exc}")
        results.append({
            "ok": False,
            "error_type": type(exc).__name__,
            "error": str(exc),
            "trace": traceback.format_exc()[:6000],
        })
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
    return results


def analyze(all_results: dict[str, list[dict]]) -> dict:
    checks: dict[str, dict] = {}

    def add(name: str, passed: bool, detail: str) -> None:
        checks[name] = {"passed": bool(passed), "detail": detail}

    ds = all_results.get("deepseek") or []
    ds_ok = len(ds) == 2 and all(x.get("ok") for x in ds)
    add(
        "deepseek_two_answers",
        ds_ok,
        f"成功 {sum(1 for x in ds if x.get('ok'))}/2",
    )
    if len(ds) == 2 and all(x.get("ok") for x in ds):
        a1, a2 = ds[0].get("answer", ""), ds[1].get("answer", "")
        head1 = (a1 or "")[:60].strip()
        contaminated = bool(head1) and head1 in (a2 or "")
        add(
            "deepseek_second_not_contaminated",
            not contaminated,
            "第二条回答未包含第一条开头" if not contaminated
            else f"第二条回答包含第一条开头：{head1!r}",
        )
        add(
            "deepseek_complete_true",
            all(x.get("complete") for x in ds),
            f"complete={[x.get('complete') for x in ds]}",
        )
        add(
            "deepseek_answer_length",
            all(x.get("answer_len", 0) >= 300 for x in ds),
            f"字数={[x.get('answer_len') for x in ds]}（要求≥300）",
        )
        add(
            "deepseek_sources_gt_3",
            all(x.get("external_link_count", 0) > 3 for x in ds),
            f"外部信源={[x.get('external_link_count') for x in ds]}（要求>3）",
        )
        add(
            "deepseek_filter_template_absent",
            all("TEMPLATE_RESPONSE" not in (x.get("answer") or "")
                for x in ds),
            "正文未出现 TEMPLATE_RESPONSE 标记",
        )
        add(
            "deepseek_stream_parsed",
            all(x.get("stream_ok") and x.get("stream_complete") for x in ds),
            f"stream_ok={[x.get('stream_ok') for x in ds]} "
            f"stream_complete={[x.get('stream_complete') for x in ds]}",
        )

    qw = all_results.get("qwen") or []
    qw_ok = [x for x in qw if x.get("ok")]
    add(
        "qwen_answer_extracted",
        len(qw_ok) >= 1,
        f"成功 {len(qw_ok)} 条"
        + ("（未触发验证码）" if not any(
            x.get("captcha_events", {}).get("prompt") for x in qw_ok) else ""),
    )
    if qw_ok:
        add(
            "qwen_complete_true",
            all(x.get("complete") for x in qw_ok),
            f"complete={[x.get('complete') for x in qw_ok]}",
        )
        add(
            "qwen_answer_length",
            all(x.get("answer_len", 0) >= 300 for x in qw_ok),
            f"字数={[x.get('answer_len') for x in qw_ok]}（要求≥300）",
        )
        add(
            "qwen_sources_gt_3",
            all(x.get("external_link_count", 0) > 3 for x in qw_ok),
            f"外部信源={[x.get('external_link_count') for x in qw_ok]}（要求>3）",
        )
    prompts = sum(
        (x.get("captcha_events") or {}).get("prompt", 0)
        for x in qw if x.get("ok") or x.get("error_type") == "CaptchaError"
    )
    safe_passed = sum(
        (x.get("captcha_events") or {}).get("passed", 0) for x in qw)
    add(
        "qwen_captcha_path",
        not any(x.get("error_type") == "CaptchaError" for x in qw),
        ("出现验证码并已通过，后续回答正常提取"
         if prompts and safe_passed else
         "本轮未出现验证码；只验证了无验证码时的正常采集")
    )
    return checks


def write_summary(data: dict) -> None:
    path = os.path.join(OUT_DIR, "summary.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)


def main() -> int:
    log(f"输出目录：{OUT_DIR}")
    log("提示：真实平台采集需要可见浏览器；如出现验证码请人工处理")
    wanted = [c for c in sys.argv[1:] if c in PLATFORMS]
    codes = wanted or list(PLATFORMS)
    all_results: dict[str, list[dict]] = {}
    for code in codes:
        all_results[code] = run_platform(code)
        write_summary({"platforms": all_results})
    checks = analyze(all_results)
    write_summary({
        "generated_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "out_dir": OUT_DIR,
        "events": EVENTS,
        "platforms": all_results,
        "checks": checks,
    })
    print(json.dumps(checks, ensure_ascii=False, indent=2))
    return 0 if all(c.get("passed") for c in checks.values()) else 2


collector = LocalCollector(
    os.path.join(APP_DIR, "profiles"),
    log,
    failures_root=os.path.join(APP_DIR, "failures"),
)

if __name__ == "__main__":
    raise SystemExit(main())
