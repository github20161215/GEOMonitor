"""列出并物理清理跨日遗留 FarmJob。

默认只做 dry-run。真正删除必须同时传 --apply 和 --backup：

    python scripts/purge_stale_farm_jobs.py --backup /tmp/farm-jobs.json
    python scripts/purge_stale_farm_jobs.py --apply --backup /tmp/farm-jobs.json

清理条件由 app.batch_lifecycle.find_stale_farm_jobs 统一决定：
旧批次 done/released、任务无回答、无有效租约、无 job/event 处理锁。
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from app import models as m  # noqa: E402
from app.batch_lifecycle import (  # noqa: E402
    cleanup_stale_farm_jobs,
    find_stale_farm_jobs,
    start_of_today,
)
from app.database import SessionLocal  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def parse_cutoff(value: str) -> datetime:
    raw = (value or "").strip()
    if not raw:
        return start_of_today()
    for fmt in ("%Y-%m-%d", "%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    raise SystemExit(f"无法解析 --before：{raw}")


def job_row(job: m.FarmJob) -> dict:
    out: dict = {}
    for column in job.__table__.columns:
        value = getattr(job, column.name)
        out[column.name] = value.isoformat() if isinstance(value, datetime) else value
    return out


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--brand-id", default="")
    parser.add_argument("--batch-id", default="",
                        help="精确清理一个已 done/released 批次；不再按日期过滤")
    parser.add_argument("--before", default="",
                        help="默认今天 00:00；支持 YYYY-MM-DD 或带时间")
    parser.add_argument("--backup", default="",
                        help="JSON 备份路径；--apply 时必填")
    parser.add_argument("--summary-only", action="store_true",
                        help="标准输出不打印逐条 job，仅打印汇总")
    parser.add_argument("--apply", action="store_true",
                        help="真正删除；不传时只 dry-run")
    args = parser.parse_args()

    if args.apply and not args.backup:
        raise SystemExit("--apply 必须同时提供 --backup，先保存可恢复快照")

    cutoff = parse_cutoff(args.before)
    db = SessionLocal()
    try:
        jobs = find_stale_farm_jobs(
            db,
            brand_id=args.brand_id or None,
            batch_id=args.batch_id or None,
            today_start=cutoff,
            now=now_cn(),
        )
        ids = [job.id for job in jobs]
        batch_ids = sorted({job.batch_id for job in jobs})
        batches = {
            row.id: row
            for row in db.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.id.in_(batch_ids or ["-"])).all()
        }
        by_batch_status: dict[str, int] = {}
        by_job_state: dict[str, int] = {}
        for job in jobs:
            batch = batches.get(job.batch_id)
            status = str(getattr(batch, "status", "") or "")
            by_batch_status[status] = by_batch_status.get(status, 0) + 1
            by_job_state[job.state or ""] = by_job_state.get(job.state or "", 0) + 1

        payload = {
            "created_at": now_cn().isoformat(),
            "cutoff": cutoff.isoformat(),
            "brand_id": args.brand_id or None,
            "batch_id": args.batch_id or None,
            "count": len(jobs),
            "batch_count": len(batch_ids),
            "by_batch_status": by_batch_status,
            "by_job_state": by_job_state,
            "jobs": [job_row(job) for job in jobs],
        }
        if args.backup:
            path = Path(args.backup)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(
                json.dumps(payload, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
        if args.summary_only:
            payload.pop("jobs", None)

        deleted_ids: list[str] = []
        if args.apply and ids:
            deleted_ids = cleanup_stale_farm_jobs(
                db,
                brand_id=args.brand_id or None,
                batch_id=args.batch_id or None,
                today_start=cutoff,
                now=now_cn(),
                job_ids=ids,
            )
            db.commit()
            payload["deleted"] = len(deleted_ids)
        else:
            db.rollback()
            payload["deleted"] = 0
        payload["mode"] = "apply" if args.apply else "dry-run"
        print(json.dumps(payload, ensure_ascii=False, indent=2))
        return 0
    except Exception:
        db.rollback()
        raise
    finally:
        db.close()


if __name__ == "__main__":
    raise SystemExit(main())
