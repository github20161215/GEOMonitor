"""Farm 设备 / 测试 job provisioning CLI。

用法示例：
    python scripts/farm_provision_device.py \
        --name honor-x80-001 --device-id honor-x80-001 \
        --platform deepseek --batch-id csb-xxx --prompt-id p-xxx \
        --token-out data/farm_device_token.txt

- 设备令牌只在首次生成（或 --rotate-token）时输出一次，数据库只存 SHA-256；
- 重复执行不会重复创建设备或同一 (batch, prompt, platform) 的 job；
- 创建 job 前校验 batch / prompt 关联存在。
"""
from __future__ import annotations

import argparse
import json
import os
import secrets
import sys
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))


def _parse_args() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Provision AnswerBit Helper device/job")
    parser.add_argument("--name", required=True)
    parser.add_argument("--device-id", required=True)
    parser.add_argument("--platform", default="deepseek")
    parser.add_argument("--batch-id", default="")
    parser.add_argument("--prompt-id", default="")
    parser.add_argument("--token-out", default="data/farm_device_token.txt")
    parser.add_argument("--rotate-token", action="store_true",
                        help="为已存在设备重新生成令牌（旧令牌立即失效）")
    parser.add_argument("--lease-hours", type=int, default=24)
    parser.add_argument("--database-url", default="",
                        help="可选：覆盖 DATABASE_URL（测试/本地 sqlite）")
    return parser.parse_args()


def _new_job_id() -> str:
    from app.timeutil import now_cn
    return f"fj{int(now_cn().timestamp() * 1000)}{secrets.token_hex(5)}"


def _write_token_file(path: Path, token: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(token + "\n", encoding="utf-8")


def provision(
    db,
    *,
    name: str,
    device_id: str,
    platform: str = "deepseek",
    batch_id: str = "",
    prompt_id: str = "",
    token_out: str | Path | None = None,
    rotate_token: bool = False,
    lease_hours: int = 24,
) -> dict:
    """幂等地创建设备与测试 job；返回摘要（含 generated_token 仅首次）。"""
    from app import models as m
    from app.farm_auth import generate_device_token, hash_device_token
    from app.timeutil import now_cn
    from shared.share_url import PLATFORM_HOSTS

    device_id = (device_id or "").strip()[:64]
    name = (name or "").strip()[:200]
    platform = (platform or "deepseek").strip().lower()
    if not device_id:
        raise ValueError("device_id is required")
    if platform not in PLATFORM_HOSTS and not db.get(m.Platform, platform):
        raise ValueError(f"unknown platform: {platform}")

    token = ""
    device = db.get(m.FarmDevice, device_id)
    device_created = device is None
    if device is None:
        token = generate_device_token()
        device = m.FarmDevice(
            id=device_id,
            name=name,
            token_sha256=hash_device_token(token),
            status="active",
            created_at=now_cn(),
            updated_at=now_cn(),
        )
        db.add(device)
        db.flush()
    else:
        device.name = name or device.name
        device.status = "active"
        device.updated_at = now_cn()
        if rotate_token:
            token = generate_device_token()
            device.token_sha256 = hash_device_token(token)

    job = None
    if batch_id or prompt_id:
        if not batch_id or not prompt_id:
            raise ValueError("--batch-id and --prompt-id must be provided together")
        batch = db.get(m.CollectShareBatch, batch_id)
        if not batch:
            raise ValueError(f"batch not found: {batch_id}")
        prompt = db.get(m.Prompt, prompt_id)
        if not prompt:
            raise ValueError(f"prompt not found: {prompt_id}")
        if prompt_id not in (batch.prompt_ids or []):
            raise ValueError(f"prompt {prompt_id} is not in batch {batch_id}")
        share = db.get(m.CollectShare, batch.share_id)
        if not share:
            raise ValueError(f"share not found for batch: {batch_id}")
        if prompt.brand_id != share.brand_id:
            raise ValueError("prompt brand does not match batch share brand")

        # UNIQUE(batch_id, prompt_id, platform_code)：一个 tuple 只允许一个 job。
        job = (db.query(m.FarmJob)
               .filter(m.FarmJob.batch_id == batch_id,
                       m.FarmJob.prompt_id == prompt_id,
                       m.FarmJob.platform_code == platform)
               .order_by(m.FarmJob.created_at.desc())
               .first())
        if job is not None and job.device_id != device_id:
            raise ValueError(
                f"job already provisioned for device {job.device_id}: {job.id}")
        if job is None:
            job = m.FarmJob(
                id=_new_job_id(),
                batch_id=batch_id,
                prompt_id=prompt_id,
                platform_code=platform,
                device_id=device_id,
                state="active",
                lease_until=now_cn() + timedelta(hours=lease_hours),
                created_at=now_cn(),
            )
            db.add(job)
            db.flush()

    db.commit()

    if token and token_out:
        _write_token_file(Path(token_out), token)

    return {
        "device_id": device.id,
        "device_created": device_created,
        "job_id": job.id if job else "",
        "job_state": job.state if job else "",
        "platform": platform,
        "generated_token": token,
        "token_out": str(token_out or ""),
    }


def main() -> int:
    args = _parse_args()
    if args.database_url:
        os.environ["DATABASE_URL"] = args.database_url

    from app import models as m  # noqa: F401
    from app.database import Base, SessionLocal, engine
    from app.migrate import upgrade_safely

    Base.metadata.create_all(engine)
    upgrade_safely()

    with SessionLocal() as db:
        try:
            result = provision(
                db,
                name=args.name,
                device_id=args.device_id,
                platform=args.platform,
                batch_id=args.batch_id,
                prompt_id=args.prompt_id,
                token_out=args.token_out,
                rotate_token=args.rotate_token,
                lease_hours=args.lease_hours,
            )
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2

    token = result.pop("generated_token", "")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    if token:
        # 令牌只输出这一次；请立即保存，服务端不保存明文。
        print(f"device_token={token}")
    else:
        print("device_token=(unchanged; use --rotate-token to regenerate)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
