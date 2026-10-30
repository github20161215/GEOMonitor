"""API / 浏览器双通道口径校准（不写业务库）。

回答一个问题：API 通道的回答能不能代表用户在消费端网页看到的？
判定通过才允许用 API 铺量；否则两通道分开报（surface 维度已落库，见 models.AnswerRecord）。

用法（backend 目录下）
--------------------
    python -m app.calibrate --brand <brand_id> --platform qwen --limit 10 --runs 3
    python -m app.calibrate --brand <id> --platform qwen --limit 5 --runs 2 --surfaces api

同一平台 code 需同时配置 API（execution_config.endpoint/api_key）与浏览器（chat_url）；
某一侧配置缺失时降级为单通道基线（无判定）。

判定口径（tasks.md §9.28 / 文档/Linux采集端设计.md §1）
------------------------------------------------------
    κ ≥ 0.6 且 品牌 Jaccard 均值 ≥ 0.5 且 提及一致率 ≥ 0.8
    → PASS：API 可铺量（对外数字标注 surface=api，浏览器抽样复核）
    否则 FAIL：分开报，勿混算。

注意
----
- 校准不往 answer_records 写任何数据；报告落 data/calibration/
- 浏览器侧每条之间随机停顿（execution_config.interval，默认 3~8 秒），别拿它压测
- 遇风控/登录失效立即整体中止（与采集同规则，见 app/failures.py）
- API Key 不会写入报告（脱敏）
"""

from __future__ import annotations

import argparse
import json
import os
import random
import time
from datetime import datetime
from app.timeutil import now_cn
from difflib import SequenceMatcher

from . import failures
from . import models as m
from .collector import get_adapter, parse_mentions, split_test_prompts
from .database import SessionLocal

PASS_KAPPA = 0.6
PASS_BRAND_JACCARD = 0.5
PASS_AGREE = 0.8


def _jaccard(a: set, b: set) -> float:
    if not a and not b:
        return 1.0
    if not a or not b:
        return 0.0
    return len(a & b) / len(a | b)


def _kappa(pairs: list[tuple[bool, bool]]):
    """Cohen's kappa：两条通道对「目标品牌是否被提及」的一致性（剔除随机一致部分）。"""
    n = len(pairs)
    if not n:
        return None
    po = sum(1 for a, b in pairs if a == b) / n
    pa = sum(1 for a, _ in pairs) / n
    pb = sum(1 for _, b in pairs) / n
    pe = pa * pb + (1 - pa) * (1 - pb)
    if pe >= 0.999:
        return None
    return round((po - pe) / (1 - pe), 4)


def _observe(raw, brand, competitors) -> dict:
    mentions = parse_mentions(raw.answer_text or "", brand, competitors)
    return {
        "text": (raw.answer_text or "")[:2000],
        "brands": {x.brand_name for x in mentions},
        "target": any(x.is_target for x in mentions),
        "cites": {c.domain for c in (raw.citations or [])},
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="API/浏览器 双通道口径校准")
    ap.add_argument("--brand", required=True, help="品牌 ID")
    ap.add_argument("--platform", required=True, help="平台 code（需同时具备 API 与浏览器配置）")
    ap.add_argument("--limit", type=int, default=10, help="参与校准的提问条数")
    ap.add_argument("--runs", type=int, default=3, help="每条提问每通道跑几次")
    ap.add_argument("--surfaces", default="api,browser", help="逗号分隔：api,browser")
    ap.add_argument("--out", default="", help="报告输出目录（默认 <项目根>/data/calibration）")
    args = ap.parse_args()

    surfaces = [s.strip() for s in args.surfaces.split(",") if s.strip() in ("api", "browser")]
    if not surfaces:
        print("--surfaces 只支持 api / browser")
        return 2

    report: dict = {
        "generated_at": now_cn().isoformat(),
        "brand_id": args.brand, "platform": args.platform,
        "limit": args.limit, "runs": args.runs, "surfaces": surfaces,
        "config": {}, "prompts": [], "summary": {}, "verdict": "", "aborted": "",
    }
    api_ad = browser_ad = None
    db = SessionLocal()
    try:
        brand = db.get(m.Brand, args.brand)
        if not brand:
            print(f"品牌不存在：{args.brand}")
            return 2
        competitors = db.query(m.Competitor).filter(m.Competitor.brand_id == brand.id).all()
        prompts = (
            db.query(m.Prompt)
            .filter(m.Prompt.brand_id == brand.id, m.Prompt.status == 1)
            .all()
        )
        prompts = [
            p for p in prompts
            if args.platform in ([x for x in (p.platforms or []) if x] or [args.platform])
        ]
        real, junk = split_test_prompts(prompts)
        prompts = (real or junk)[:max(1, args.limit)]
        if not prompts:
            print("没有可校准的提问（无启用提问，或平台范围不匹配）")
            return 2
        print(f"校准：brand={brand.brand_name} platform={args.platform} "
              f"提问={len(prompts)} runs={args.runs} surfaces={surfaces}")

        # ---- 通道准备（配置不可用降级为单通道基线）----
        if "api" in surfaces:
            api_ad = get_adapter("http", db)
            try:
                api_ad.prepare(db, brand, args.platform)
                # 报告脱敏：绝不能把 api_key 写进报告
                report["config"]["api"] = {
                    "endpoint": api_ad.cfg.get("endpoint", ""),
                    "model": api_ad.cfg.get("model", ""),
                    "stream": api_ad.cfg.get("stream", True),
                }
            except Exception as exc:  # noqa: BLE001
                print(f"[api] 配置不可用，跳过 API 侧：{exc}")
                api_ad = None
                surfaces = [s for s in surfaces if s != "api"]
        if "browser" in surfaces:
            browser_ad = get_adapter("browser", db)
            try:
                browser_ad.prepare(db, brand, args.platform)
                report["config"]["browser"] = {
                    "chat_url": browser_ad.cfg.get("chat_url", ""),
                    "profile": bool((browser_ad.cfg.get("profile_dir") or "").strip()),
                }
            except Exception as exc:  # noqa: BLE001
                print(f"[browser] 配置不可用，跳过浏览器侧：{exc}")
                browser_ad = None
                surfaces = [s for s in surfaces if s != "browser"]
        if not surfaces:
            print("两个通道都不可用，无法校准")
            return 2

        interval = (browser_ad.cfg.get("interval") if browser_ad else None) or [3, 8]
        hard_stop = ""

        for i, p in enumerate(prompts, 1):
            row: dict = {"prompt_id": p.id, "query": (p.query_str or "")[:60],
                         "api": [], "browser": [], "errors": []}
            for surf in surfaces:
                ad = api_ad if surf == "api" else browser_ad
                for r in range(1, args.runs + 1):
                    try:
                        raw = ad.fetch_answer(p, brand, competitors)
                        row[surf].append(_observe(raw, brand, competitors))
                        obs = row[surf][-1]
                        print(f"  [{i}/{len(prompts)}] {surf} #{r}: {len(obs['text'])}字 · "
                              f"品牌{len(obs['brands'])}个 · 目标命中 {'有' if obs['target'] else '无'} · "
                              f"引用{len(obs['cites'])}个域")
                    except Exception as exc:  # noqa: BLE001
                        cat = failures.classify(exc)
                        row["errors"].append(
                            {"surface": surf, "run": r, "category": cat, "detail": str(exc)[:200]})
                        print(f"  [{i}/{len(prompts)}] {surf} #{r} ✗ "
                              f"{failures.LABELS.get(cat, cat)}：{str(exc)[:120]}")
                        if cat in failures.HARD_STOP:
                            hard_stop = f"{surf}: {failures.LABELS[cat]}"
                            break
                    if surf == "browser":
                        time.sleep(random.uniform(float(interval[0]), float(interval[1])))
                if hard_stop:
                    break
            report["prompts"].append(row)
            if hard_stop:
                break
        report["aborted"] = hard_stop

        # ---- 汇总：逐对比较（第 i 次 API vs 第 i 次浏览器）----
        pairs: list[tuple[bool, bool]] = []
        brand_js, cite_js, ratios, agrees = [], [], [], []
        for row in report["prompts"]:
            a_list, b_list = row.get("api") or [], row.get("browser") or []
            for x, y in zip(a_list, b_list):
                bj = _jaccard(x["brands"], y["brands"])
                cj = _jaccard(x["cites"], y["cites"])
                tr = SequenceMatcher(None, x["text"], y["text"]).ratio()
                agree = x["target"] == y["target"]
                pairs.append((x["target"], y["target"]))
                brand_js.append(bj)
                cite_js.append(cj)
                ratios.append(round(tr, 4))
                agrees.append(agree)
                row.setdefault("compare", []).append({
                    "brand_jaccard": bj, "cite_jaccard": cj,
                    "text_ratio": round(tr, 4), "target_agree": agree,
                })

        def mean(xs):
            return round(sum(xs) / len(xs), 4) if xs else None

        kappa = _kappa(pairs)
        agree_rate = round(sum(agrees) / len(agrees), 4) if agrees else None
        report["summary"] = {
            "pairs": len(pairs),
            "brand_jaccard_mean": mean(brand_js),
            "cite_jaccard_mean": mean(cite_js),
            "text_ratio_mean": mean(ratios),
            "target_agree_rate": agree_rate,
            "kappa": kappa,
            "errors": sum(len(r.get("errors") or []) for r in report["prompts"]),
        }

        if api_ad and browser_ad and pairs:
            ok = (
                kappa is not None and kappa >= PASS_KAPPA
                and (report["summary"]["brand_jaccard_mean"] or 0) >= PASS_BRAND_JACCARD
                and (agree_rate or 0) >= PASS_AGREE
            )
            report["verdict"] = (
                "PASS：API 可铺量（对外数字标注 surface=api，浏览器抽样复核）" if ok
                else "FAIL：API 与浏览器口径差异过大，分开报，勿混算"
            )
        else:
            report["verdict"] = "单通道基线（缺另一通道配置/数据，无判定）"

        print("\n===== 校准摘要 =====")
        for k, v in report["summary"].items():
            print(f"  {k}: {v}")
        print(f"  判定: {report['verdict']}")
        if hard_stop:
            print(f"  ⚠ 中止原因：{hard_stop}")

        out_dir = args.out or os.path.join(
            os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
            "data", "calibration",
        )
        os.makedirs(out_dir, exist_ok=True)
        path = os.path.join(
            out_dir, f"{args.platform}-{datetime.now().strftime('%Y%m%d-%H%M%S')}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(report, f, ensure_ascii=False, indent=2)
        print(f"报告已写入：{path}")
        return 0
    finally:
        db.close()
        for ad in (api_ad, browser_ad):
            if ad is not None:
                try:
                    ad.close()
                except Exception:  # noqa: BLE001
                    pass


if __name__ == "__main__":
    raise SystemExit(main())
