"""Farm 分享事件服务：状态机、原子领取、分享页解析入库、批次同步。

设计要点（2026-11-11 Helper MVP + 验收修复）：
- 事件状态：received / processing / processed / processing_failed / retryable /
  orphan / rejected；只有 processed 的重复请求返回 duplicate。
- captured_at 是 Helper 首次读取 URL 的时间；重试必须沿用原值，服务端落库并按
  job 时间窗校验。
- 领取使用 `UPDATE ... WHERE status IN (...) AND next_retry_at 到期` 并检查影响行数；
  每次领取生成 processing_token，旧处理者不能用旧 token 提交 processed/failed。
- 先领取并提交，再执行耗时的分享页截图；截图完成后把 answer / citations / 批次结果 /
  job / 事件 processed 放在同一事务里提交，事件更新必须命中 token。
- 处理失败按 processing → processing_failed → retryable 原子更新，retryable 使用
  15/30/60/120/300 秒指数退避。
"""
from __future__ import annotations

import base64
import logging
import math
import os
import re
import secrets
import threading
from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import func, or_, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

try:
    from shared.share_url import normalize_share_url, platform_from_url
except ModuleNotFoundError:  # 兼容只把 backend/ 加入 sys.path 的脚本/测试
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
    from shared.share_url import normalize_share_url, platform_from_url

from . import collector
from . import models as m
from . import product_card_service
from .collect_batch import (
    citations_from_items,
    reconcile_batch_completion,
    required_platforms,
    sync_prompt_platform_results,
)
from .collector import resolve_prompt_platforms
from .farm_auth import generate_device_token, hash_device_token
from .share_shot import SHOT_DIR, SHOT_URL_PREFIX
from .share_shot import capture as share_shot_capture
from .timeutil import TZ_CN, now_cn

log = logging.getLogger("farm")

ACTIVE_JOB_STATES = ("assigned", "active", "start_requested", "running")
# 安卓扫码领取批次时使用的临时指纹；设备兑换绑定码后会改成 abdev:<device_id>。
ANDROID_BATCH_FP = "android:pool"
# 多手机：每个设备槽位独立批次指纹，扫码前先按槽位占住 3 条，避免两台手机抢同一批。
ANDROID_SLOT_FP_PREFIX = "android-slot:"
PROCESSING_STALE_MINUTES = 10
ENROLLMENT_TTL_MINUTES = 5
JOB_LEASE_MINUTES = 15
DEFAULT_MAX_DEVICES_PER_SHARE = 4


def slot_id_from_serial(serial: str) -> str:
    """ADB 串号 → 稳定设备槽位。桌面端与服务端使用同一规则。"""
    raw = str(serial or "").strip()
    return f"serial:{raw}"[:200] if raw else ""


def normalize_slot_id(value: str) -> str:
    return str(value or "").strip()[:200]


def max_devices_per_share() -> int:
    """单个分享允许同时绑定的手机数，可用环境变量配置（默认 4）。"""
    raw = os.environ.get("FARM_MAX_DEVICES_PER_SHARE", "")
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return DEFAULT_MAX_DEVICES_PER_SHARE
    return max(1, min(value, 64))
# 默认平台 App 包名/规则；Host 可下发覆盖。真实版本需在设备上校准。
FARM_PLATFORM_RULES = {
    "deepseek": {"platform_name": "DeepSeek", "app_package": "com.deepseek.chat",
                 "timeout": 180, "share_sheet_helper_text": "AnswerBit Helper"},
    "doubao": {"platform_name": "豆包", "app_package": "com.larus.nova",
               "timeout": 180, "share_sheet_helper_text": "AnswerBit Helper"},
    "qwen": {"platform_name": "千问", "app_package": "com.aliyun.tongyi",
             "timeout": 180, "share_sheet_helper_text": "AnswerBit Helper"},
    "kimi": {"platform_name": "Kimi", "app_package": "com.moonshot.kimichat",
             "timeout": 180, "share_sheet_helper_text": "AnswerBit Helper"},
    "yuanbao": {"platform_name": "腾讯元宝",
                "app_package": "com.tencent.hunyuan.app.chat",
                "timeout": 180, "share_sheet_helper_text": "AnswerBit Helper"},
}

MAX_CAPTURE_TEXT = 100_000
MAX_DIRECT_SCREENSHOT_BYTES = 8 * 1024 * 1024
# 直接回传正文中的登录/封禁/额度限制页面文案：不是模型回答，服务端兜底拒绝。
DIRECT_INVALID_MARKERS = (
    "账号已被禁言", "违反用户使用规范", "请登录", "扫码登录",
    "手机号登录", "验证码", "登录后", "立即登录", "未登录",
    "账号异常", "账号存在风险", "登录/注册",
    "额度已用尽", "额度不足", "余额不足", "免费额度已用完",
    "免费额度已用尽", "今日免费额度", "对话数已达上限",
)
DIRECT_MIN_ANSWER_CHARS = 10
# 千问 AI 生图模板库 / 手机桌面应用抽屉：不是模型回答。
DIRECT_UI_JUNK_MARKERS = (
    "积分特惠", "人用过", "会员5折起", "图片超清", "爆款复刻",
    "描述你想要的画面", "一键同款", "测一测",
    "第 1 屏，共 2 屏", "双指上滑即可展示服务卡片",
    "远程协助", "我的荣耀", "荣耀亲选", "未成年人模式", "条通知",
)
RELEVANCE_STOPGRAMS = {
    "什么", "怎么", "怎样", "如何", "哪些", "哪个", "是否", "有没",
    "没有", "可以", "会不会", "是不是", "这个", "那个", "请问",
}


def direct_answer_invalid(text: str) -> bool:
    value = (text or "").strip()
    if len(value) < DIRECT_MIN_ANSWER_CHARS:
        return True
    if any(marker in value for marker in DIRECT_INVALID_MARKERS):
        return True
    return any(marker in value for marker in DIRECT_UI_JUNK_MARKERS)


def direct_answer_relevant(text: str, query: str) -> bool:
    """正文是否和问题相关：问题 2-4 字片段至少命中两个，或命中一个四字片段。

    只用于直接回传兜底：纯界面文案通常不含问题里的品牌/产品/机构等实体。
    问题太短时不做限制，避免误杀。
    """
    def norm(value: str) -> str:
        return re.sub(
            r"[\s？?！!。.，,、；;：:/／\-_（）()\[\]【】\"']+",
            "", str(value or "")).lower()

    q, t = norm(query), norm(text)
    if len(q) < 4 or not t:
        return True
    grams = set()
    for n in (2, 3, 4):
        for i in range(len(q) - n + 1):
            gram = q[i:i + n]
            if gram.isdigit() or gram in RELEVANCE_STOPGRAMS:
                continue
            grams.add(gram)
    if not grams:
        return True
    hits = [gram for gram in grams if gram in t]
    if any(len(gram) >= 4 for gram in hits):
        return True
    return len(hits) >= 2
CAPTURED_AT_EARLY_GRACE = timedelta(seconds=30)
CAPTURED_AT_FUTURE_GRACE = timedelta(seconds=60)
RETRY_BACKOFF_SECONDS = (15, 30, 60, 120)
MAX_RETRY_BACKOFF_SECONDS = 300


class LeaseLost(Exception):
    """当前处理者已失去 processing 租约（token 不再匹配）。"""


def _new_id(prefix: str) -> str:
    return f"{prefix}{int(now_cn().timestamp() * 1000)}{secrets.token_hex(5)}"


def sha256_text(value: str) -> str:
    import hashlib
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def iso_cn(value):
    if not value:
        return None
    return value.replace(tzinfo=TZ_CN).isoformat() if value.tzinfo is None else value.isoformat()


def parse_captured_at(value: str | None) -> datetime | None:
    """解析 Helper 的 captured_at，统一转成北京时间 naive datetime。

    - 支持 `2026-11-11T20:00:00+08:00`、`...Z`、毫秒/微秒；
    - 不带时区时按北京时间处理；
    - 空值/格式错误返回 None（调用方返回 invalid_captured_at）。
    """
    raw = (value or "").strip()
    if not raw:
        return None
    text = raw[:-1] + "+00:00" if raw[-1:] in ("Z", "z") else raw
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return parsed
    return parsed.astimezone(TZ_CN).replace(tzinfo=None)


def captured_at_in_job_window(captured: datetime | None, job: m.FarmJob,
                              now: datetime | None = None) -> bool:
    """job 时间窗：created_at-30s <= captured_at <= lease_until（为空则 now+60s）。"""
    if captured is None or job is None:
        return False
    now = now or now_cn()
    lower = (job.created_at - CAPTURED_AT_EARLY_GRACE) if job.created_at else None
    upper = job.lease_until or (now + CAPTURED_AT_FUTURE_GRACE)
    return (lower is None or captured >= lower) and captured <= upper


def retry_backoff_seconds(attempt_count: int) -> int:
    """第 1 次失败 15s、第 2 次 30s、第 3 次 60s、第 4 次 120s，之后最多 300s。"""
    index = max(0, int(attempt_count or 0) - 1)
    if index < len(RETRY_BACKOFF_SECONDS):
        return RETRY_BACKOFF_SECONDS[index]
    return MAX_RETRY_BACKOFF_SECONDS


def job_is_active(job: m.FarmJob | None, at=None) -> bool:
    if not job or job.state not in ACTIVE_JOB_STATES:
        return False
    at = at or now_cn()
    return job.lease_until is None or job.lease_until > at


def get_active_job(db: Session, device_id: str) -> m.FarmJob | None:
    at = now_cn()
    return (
        db.query(m.FarmJob)
        .filter(
            m.FarmJob.device_id == device_id,
            m.FarmJob.state.in_(ACTIVE_JOB_STATES),
            (m.FarmJob.lease_until.is_(None)) | (m.FarmJob.lease_until > at),
        )
        .order_by(m.FarmJob.created_at.asc())
        .first()
    )


# --------------------------------------------------------------------------
# Helper 一键化：平台一致性、自动 Job、扫码绑定、assignments、环境、启动
# --------------------------------------------------------------------------
def _enabled_platform_codes(db: Session, brand_id: str) -> set[str]:
    enabled = {
        p.code for p in db.query(m.Platform)
        .filter(m.Platform.enabled.is_(True)).all()
    }
    disabled = {
        c.platform_code for c in db.query(m.BrandPlatformConfig)
        .filter(m.BrandPlatformConfig.brand_id == brand_id,
                m.BrandPlatformConfig.enabled.is_(False)).all()
    }
    return enabled - disabled


def effective_platforms_for_prompt(db: Session, brand: m.Brand,
                                   prompt: m.Prompt) -> list[str]:
    """Prompt.platforms → Brand.collect_platforms → 启用品牌配置，
    再叠加 Platform.enabled / BrandPlatformConfig.enabled 过滤。"""
    allowed = resolve_prompt_platforms(db, brand, prompt)
    enabled = _enabled_platform_codes(db, brand.id)
    return [c for c in dict.fromkeys(allowed) if c in enabled]


def ensure_farm_jobs_for_batch(db: Session, batch: m.CollectShareBatch,
                               share: m.CollectShare) -> list[m.FarmJob]:
    """为 batch 的每条 query × 有效平台创建 FarmJob（幂等）。"""
    brand = db.get(m.Brand, share.brand_id)
    if not brand or brand.deleted_at is not None:
        return []
    prompt_ids = [p for p in (batch.prompt_ids or []) if p]
    prompts = {
        p.id: p for p in db.query(m.Prompt)
        .filter(m.Prompt.id.in_(prompt_ids or ["-"])).all()
    }
    existing = {
        (j.prompt_id, j.platform_code)
        for j in db.query(m.FarmJob)
        .filter(m.FarmJob.batch_id == batch.id).all()
    }
    created: list[m.FarmJob] = []
    for pid in prompt_ids:
        prompt = prompts.get(pid)
        if not prompt or prompt.brand_id != brand.id:
            continue
        for code in effective_platforms_for_prompt(db, brand, prompt):
            if (pid, code) in existing:
                continue
            job = m.FarmJob(
                id=_new_id("fj"), batch_id=batch.id, prompt_id=pid,
                platform_code=code, state="assigned", created_at=now_cn(),
            )
            db.add(job)
            existing.add((pid, code))
            created.append(job)
    if created:
        db.flush()
    return created


def create_enrollment_code(db: Session, share: m.CollectShare,
                           batch: m.CollectShareBatch | None = None,
                           created_by: str = "",
                           slot_id: str = "") -> tuple[str, m.FarmEnrollmentCode]:
    """生成 5 分钟一次性绑定码；库内只存 SHA-256。

    slot_id 非空表示码只允许绑定到该设备槽位；空字符串保留旧版单设备行为。
    """
    if batch is None:
        batch = (
            db.query(m.CollectShareBatch)
            .filter(m.CollectShareBatch.share_id == share.id)
            .order_by(m.CollectShareBatch.created_at.asc())
            .first()
        )
    code = secrets.token_urlsafe(18)
    row = m.FarmEnrollmentCode(
        id=_new_id("en"), code_hash=sha256_text(code),
        share_id=share.id, batch_id=batch.id if batch else None,
        slot_id=normalize_slot_id(slot_id),
        status="active", created_by=(created_by or "")[:100],
        created_at=now_cn(),
        expires_at=now_cn() + timedelta(minutes=ENROLLMENT_TTL_MINUTES),
    )
    db.add(row)
    db.commit()
    return code, row


def same_slot_devices(db: Session, share_id: str, slot_id: str,
                      serial: str = "") -> list[m.FarmDevice]:
    """分享内与目标槽位相同的活动设备（兼容旧数据：空槽位按串号匹配）。"""
    slot = normalize_slot_id(slot_id)
    serial = str(serial or "").strip()
    devices = (
        db.query(m.FarmDevice)
        .filter(m.FarmDevice.share_id == share_id,
                m.FarmDevice.status == "active")
        .order_by(m.FarmDevice.last_seen.desc())
        .all()
    )
    if not slot:
        return devices
    return [
        d for d in devices
        if d.slot_id == slot
        or (not (d.slot_id or "").strip() and serial and d.adb_serial == serial)
    ]


def retire_replaced_devices(db: Session, share_id: str,
                            new_device_id: str,
                            slot_id: str = "",
                            serial: str = "") -> tuple[int, int]:
    """新设备扫码绑定后，旧设备立即失效并释放未完成任务。

    - slot_id 为空：保留旧版单设备语义，替换该分享下所有活动设备；
    - slot_id 非空：只替换同一槽位的旧设备，其他手机不受影响。
    已完成（有 answer_id）的任务保留，未完成任务回到待领取。
    """
    q = (
        db.query(m.FarmDevice)
        .filter(m.FarmDevice.share_id == share_id,
                m.FarmDevice.id != new_device_id,
                m.FarmDevice.status == "active")
    )
    slot = normalize_slot_id(slot_id)
    if slot:
        cond = [m.FarmDevice.slot_id == slot]
        serial = str(serial or "").strip()
        if serial:
            # 升级兼容：旧版设备没有 slot_id，按串号认定是同一台手机。
            cond.append(m.FarmDevice.adb_serial == serial)
        q = q.filter(or_(*cond))
    olds = q.all()
    if not olds:
        return 0, 0
    old_ids = [d.id for d in olds]
    for old in olds:
        old.status = "replaced"
    jobs = (
        db.query(m.FarmJob)
        .filter(m.FarmJob.device_id.in_(old_ids),
                m.FarmJob.state != "done",
                m.FarmJob.answer_id.is_(None))
        .all()
    )
    for job in jobs:
        job.state = "assigned"
        job.device_id = None
        job.lease_until = None
        job.start_requested_at = None
        job.started_at = None
        job.finished_at = None
        job.error_code = ""
        job.error_message = ""
    return len(olds), len(jobs)


# 同进程串行化兑换：SQLite 测试没有行锁；MySQL 下 with_for_update 兜底多进程。
_ENROLL_LOCK = threading.Lock()


def redeem_enrollment_code(db: Session, code: str, device_info: dict,
                           helper_version: str = "") -> tuple[dict | None, str]:
    """兑换绑定码（同进程串行，保证设备上限/同槽位复用判断不被并发穿透）。"""
    with _ENROLL_LOCK:
        return _redeem_enrollment_code_impl(
            db, code, device_info, helper_version=helper_version)


def _redeem_enrollment_code_impl(db: Session, code: str, device_info: dict,
                                 helper_version: str = "") -> tuple[dict | None, str]:
    """兑换绑定码：创建设备、返回一次性 device_token、自动生成 FarmJob。

    多手机规则：
    - 绑定码可携带 slot_id，只允许该槽位兑换；Helper 上报的串号不一致时拒绝；
    - 同一槽位重绑复用原 FarmDevice（device_id 不变），只替换该槽位；
    - 不同槽位互不替换，分享有并发设备上限；
    - 同一槽位旧绑定码、旧设备不会被误认成另一台手机。
    """
    raw = (code or "").strip()
    if not raw:
        return None, "missing_enrollment_code"
    row = (
        db.query(m.FarmEnrollmentCode)
        .filter(m.FarmEnrollmentCode.code_hash == sha256_text(raw))
        .first()
    )
    if not row:
        return None, "invalid_enrollment_code"
    if row.status != "active":
        return None, "code_already_used"
    if row.expires_at and row.expires_at <= now_cn():
        row.status = "expired"
        db.commit()
        return None, "enrollment_code_expired"
    # 锁分享行：两台手机同时兑换/领设备上限时串行化，避免超限或互相替换。
    share = (
        db.query(m.CollectShare)
        .filter(m.CollectShare.id == row.share_id)
        .with_for_update()
        .first()
    )
    batch = db.get(m.CollectShareBatch, row.batch_id) if row.batch_id else None
    if not share or not batch:
        return None, "share_or_batch_missing"
    brand = db.get(m.Brand, share.brand_id)
    if not brand or brand.deleted_at is not None:
        return None, "brand_unavailable"
    info = dict(device_info or {})
    serial = str(info.get("adb_serial") or "").strip()[:200]
    code_slot = normalize_slot_id(row.slot_id)
    # 绑定码指定槽位且 Helper 能上报串号时，必须一致；不一致不消耗码。
    if code_slot and serial and slot_id_from_serial(serial) != code_slot:
        return None, "slot_mismatch"
    slot_id = code_slot or slot_id_from_serial(serial)

    existing = same_slot_devices(db, share.id, slot_id, serial=serial) if slot_id else []
    reuse = existing[0] if existing else None
    # 绑定码指向的批次如果已被另一台活动手机占用，拒绝绑定，避免两台手机
    # 共享同一批 15 个 job（历史上出现过第一台一直空转）。
    if batch and (batch.fingerprint or "").startswith("abdev:"):
        owner_id = (batch.fingerprint or "").split(":", 1)[1]
        owner = db.get(m.FarmDevice, owner_id)
        if owner and owner.status == "active" and owner.slot_id != slot_id:
            return None, "batch_owned_by_other_device"
    # 设备上限：只对「新增槽位」计数；同槽位重绑不算新增。
    if slot_id and not reuse:
        active_count = (
            db.query(func.count(m.FarmDevice.id))
            .filter(m.FarmDevice.share_id == share.id,
                    m.FarmDevice.status == "active")
            .scalar()
        ) or 0
        if int(active_count) >= max_devices_per_share():
            return None, "device_limit_reached"

    token = generate_device_token()
    if reuse is not None:
        device = reuse
        device.name = str(info.get("device_name") or device.name or "Android Helper")[:200]
        device.adb_serial = serial or device.adb_serial or ""
        device.slot_id = slot_id or device.slot_id or ""
        device.token_sha256 = hash_device_token(token)
        device.helper_version = (
            helper_version or str(info.get("helper_version") or "")
            or device.helper_version or "")[:32]
        device.last_seen = now_cn()
        device.status = "active"
        device.share_id = share.id
        device.batch_id = batch.id
        device.model = str(info.get("model") or info.get("device_model")
                           or device.model or "")[:120]
        device.android_version = str(info.get("android_version")
                                      or device.android_version or "")[:32]
        device.network_group = str(info.get("network_group")
                                   or device.network_group or "")[:64]
        device_id = device.id
    else:
        device_id = "abdev_" + secrets.token_hex(6)
        device = m.FarmDevice(
            id=device_id,
            name=str(info.get("device_name") or "Android Helper")[:200],
            adb_serial=serial,
            slot_id=slot_id,
            token_sha256=hash_device_token(token),
            helper_version=(helper_version or str(info.get("helper_version") or ""))[:32],
            status="active", last_seen=now_cn(),
            share_id=share.id, batch_id=batch.id,
            model=str(info.get("model") or info.get("device_model") or "")[:120],
            android_version=str(info.get("android_version") or "")[:32],
            network_group=str(info.get("network_group") or "")[:64],
            environment={},
        )
        db.add(device)
    # 先落库 farm_devices，再更新 farm_jobs.device_id；MySQL 外键要求父行已存在，
    # 不能依赖 Query.update 的 autoflush 顺序（SQLite 测试默认不校验外键）。
    db.flush()
    # 安卓批次在扫码前是 android:pool / __unbound__ / android-slot:*；
    # 兑换后统一归这台设备，避免桌面/网页指纹把同一批 3 条再领走。
    if (batch.fingerprint in ("__unbound__", ANDROID_BATCH_FP)
            or (batch.fingerprint or "").startswith(("abdev:", ANDROID_SLOT_FP_PREFIX))):
        batch.fingerprint = f"abdev:{device_id}"
        batch.log = (batch.log or [])[-200:] + [
            f"[{now_cn().strftime('%H:%M:%S')}] 批次绑定到安卓设备 {device_id[-8:]}…"
        ]
    # 重新扫码 = 换机/重绑：
    # - 新版按槽位生成的码：只让同槽位旧设备失效，其他手机保持运行；
    # - 旧版无槽位码：保留「一个分享一台手机」的老语义，替换全部旧设备。
    retire_replaced_devices(db, share.id, device_id, slot_id=code_slot,
                            serial=serial if code_slot else "")
    updated = db.execute(
        update(m.FarmEnrollmentCode)
        .where(m.FarmEnrollmentCode.id == row.id,
               m.FarmEnrollmentCode.status == "active")
        .values(status="used", used_at=now_cn(),
                used_by_device_id=device_id, device_info=info)
    )
    if int(updated.rowcount or 0) != 1:
        db.rollback()
        return None, "code_already_used"
    ensure_farm_jobs_for_batch(db, batch, share)
    # 未绑定的任务归属本设备，Host 才能轮询到启动指令；已有归属保持不变。
    db.query(m.FarmJob).filter(
        m.FarmJob.batch_id == batch.id,
        m.FarmJob.device_id.is_(None),
    ).update({"device_id": device_id}, synchronize_session=False)
    device.batch_id = batch.id
    db.commit()
    return {
        "device": device, "device_token": token, "share": share,
        "batch": batch, "brand": brand,
    }, "ok"


def claim_device_jobs(db: Session, device: m.FarmDevice,
                      limit: int = 200) -> list[m.FarmJob]:
    """把当前 share/batch 的未占用 job 绑定到设备，并校验平台仍有效。"""
    if not device.batch_id:
        return []
    now = now_cn()
    lease = now + timedelta(minutes=JOB_LEASE_MINUTES)
    jobs = (
        db.query(m.FarmJob)
        .filter(m.FarmJob.batch_id == device.batch_id,
                m.FarmJob.state.in_(ACTIVE_JOB_STATES))
        .order_by(m.FarmJob.created_at.asc())
        .limit(limit)
        .all()
    )
    owned: list[m.FarmJob] = []
    for job in jobs:
        if job.device_id and job.device_id != device.id:
            # 其他设备仍在租约内：不抢。
            if job.lease_until and job.lease_until > now:
                continue
        if job.state in ("start_requested", "running"):
            # 本机或旧设备遗留的启动中/执行中任务：租约未过期不抢；
            # 租约已过期说明 Host 已退出或崩溃，重新放回可领取状态。
            if job.lease_until and job.lease_until > now:
                continue
            job.state = "assigned"
            job.start_requested_at = None
            job.started_at = None
            job.error_code = "lease_taken_over"
            job.error_message = "上一个采集主机租约已过期，任务重新领取"
        job.device_id = device.id
        job.lease_until = lease
        owned.append(job)
    share = db.get(m.CollectShare, device.share_id) if device.share_id else None
    brand = db.get(m.Brand, share.brand_id) if share else None
    prompts = {
        p.id: p for p in db.query(m.Prompt)
        .filter(m.Prompt.id.in_([j.prompt_id for j in owned] or ["-"])).all()
    }
    valid: list[m.FarmJob] = []
    for job in owned:
        prompt = prompts.get(job.prompt_id)
        if not brand or not prompt:
            job.state = "failed"
            job.error_code = "prompt_missing"
            job.error_message = "提问或品牌不存在"
            continue
        if job.platform_code not in effective_platforms_for_prompt(
                db, brand, prompt):
            job.state = "failed"
            job.error_code = "platform_disabled"
            job.error_message = "平台已停用或提问未选择该平台"
            continue
        valid.append(job)
    db.commit()
    return valid


def batch_summary_from_batch(db: Session, batch: m.CollectShareBatch,
                             total: int | None = None) -> dict:
    """没有 FarmJob 时的汇总回退：从批次状态和逐平台结果计算。

    已完成的批次即使 FarmJob 被清理，也要显示「15 success / finished=true」；
    否则 Helper、桌面端和管理端会误以为批次没结束。
    """
    prompt_ids = [p for p in (batch.prompt_ids or []) if p]
    share = db.get(m.CollectShare, batch.share_id) if batch.share_id else None
    brand = db.get(m.Brand, share.brand_id) if share else None
    prompts = {
        p.id: p for p in db.query(m.Prompt)
        .filter(m.Prompt.id.in_(prompt_ids or ["-"])).all()
    }
    platform_results = dict(batch.platform_results or {})
    all_result_platforms: set[str] = set()
    for pid in prompt_ids:
        all_result_platforms.update((platform_results.get(pid) or {}).keys())

    expected: list[tuple[str, str]] = []
    for pid in prompt_ids:
        prompt = prompts.get(pid)
        eff = (effective_platforms_for_prompt(db, brand, prompt)
               if (brand and prompt) else [])
        have = list((platform_results.get(pid) or {}).keys())
        if have:
            # 已有结果的平台优先；补上同批其他提问用过、当前仍有效的平台，
            # 避免部分平台缺结果时 total 被少算。
            base = [c for c in eff
                    if (not all_result_platforms or c in all_result_platforms)]
            platforms = list(dict.fromkeys(have + base))
        elif all_result_platforms:
            platforms = ([c for c in eff if c in all_result_platforms]
                         or list(all_result_platforms))
        else:
            platforms = list(eff)
        for code in platforms:
            expected.append((pid, code))

    if not expected:
        # 连平台都无法确定时退回提问级结果
        pr = dict(batch.prompt_results or {})
        success = sum(1 for pid in prompt_ids if pr.get(pid) == "success")
        failed = sum(1 for pid in prompt_ids if pr.get(pid) == "failed")
        skipped = sum(1 for pid in prompt_ids if pr.get(pid) == "skipped")
        pending = max(0, len(prompt_ids) - success - failed - skipped)
        total_p = int(total) if total is not None else len(prompt_ids)
        return {"success": success, "failed": failed, "skipped": skipped,
                "pending": pending, "total": total_p,
                "finished": bool(total_p) and pending == 0}

    success = failed = skipped = pending = 0
    for pid, code in expected:
        row = (platform_results.get(pid) or {}).get(code)
        status = str((row or {}).get("status") or "") if isinstance(row, dict) else ""
        err = (str(row.get("error_code") or row.get("error") or "")
               if isinstance(row, dict) else "")
        if status == "success":
            success += 1
        elif status == "skipped" or "skipped_no_share" in err:
            skipped += 1
        elif status == "failed":
            failed += 1
        elif batch.status == "done":
            # 已完成批次：平台结果缺失按已完成处理（兼容 FarmJob 被清理）。
            success += 1
        elif (batch.status == "released"
              and (batch.prompt_results or {}).get(pid) == "success"):
            success += 1
        elif batch.status == "released":
            failed += 1
        else:
            pending += 1

    total_n = int(total) if total is not None else len(expected)
    return {"success": success, "failed": failed, "skipped": skipped,
            "pending": pending, "total": total_n,
            "finished": bool(total_n) and pending == 0}


def batch_job_summary(db: Session, batch_id: str,
                      total: int | None = None) -> dict:
    """批次任务汇总：成功 / 失败 / 跳过 / 待执行，供手机端显示“已结束”。

    有 FarmJob 时按任务状态统计；FarmJob 被清理后回退到批次自身的
    prompt_results / platform_results，避免已完成批次显示成 0 条。
    """
    if not batch_id:
        return {"success": 0, "failed": 0, "skipped": 0, "pending": 0,
                "total": 0, "finished": False}
    rows = (
        db.query(m.FarmJob.state, func.count(m.FarmJob.id))
        .filter(m.FarmJob.batch_id == batch_id)
        .group_by(m.FarmJob.state)
        .all()
    )
    counts = {str(state or ""): int(count or 0) for state, count in rows}
    if not counts:
        batch = db.get(m.CollectShareBatch, batch_id)
        if batch:
            return batch_summary_from_batch(db, batch, total)
        return {"success": 0, "failed": 0, "skipped": 0, "pending": 0,
                "total": int(total or 0), "finished": False}
    skipped = int(
        db.query(func.count(m.FarmJob.id))
        .filter(m.FarmJob.batch_id == batch_id,
                m.FarmJob.state == "failed",
                m.FarmJob.error_code == "skipped_no_share")
        .scalar() or 0
    )
    success = counts.get("done", 0)
    failed = max(0, counts.get("failed", 0) - skipped)
    pending = sum(counts.get(key, 0) for key in
                  ("assigned", "active", "start_requested", "running"))
    total = int(total) if total is not None else sum(counts.values())
    return {"success": success, "failed": failed, "skipped": skipped,
            "pending": pending, "total": total,
            "finished": bool(total) and pending == 0}


def batch_farm_progress(db: Session, batch_id: str) -> dict:
    """进度条与 summary 用同一口径：完成=成功+失败+跳过。"""
    summary = batch_job_summary(db, batch_id)
    total = int(summary.get("total") or 0)
    completed = (int(summary.get("success") or 0)
                 + int(summary.get("failed") or 0)
                 + int(summary.get("skipped") or 0))
    return {"completed": min(completed, total) if total else 0,
            "total": total}


def environment_status(environment: dict, platform_code: str = "") -> dict:
    """把 Device.environment 归一成 collect 页面/App 需要的状态。"""
    env = dict(environment or {})
    if not env:
        return {"status": "CHECKING_ENV", "ready": False,
                "reason": "尚未完成环境检查"}
    if env.get("host_online") is False:
        return {"status": "HOST_OFFLINE", "ready": False,
                "reason": "Windows 采集主机未连接"}
    if env.get("adb_online") is False:
        return {"status": "ADB_DISCONNECTED", "ready": False,
                "reason": "ADB 未连接或设备未授权"}
    if env.get("appium_running") is False:
        return {"status": "APPIUM_UNAVAILABLE", "ready": False,
                "reason": "Appium 2 未运行"}
    if not env.get("ui2_driver") or env.get("ui2_driver") is False:
        return {"status": "UI2_UNAVAILABLE", "ready": False,
                "reason": "UiAutomator2 Driver 不可用"}
    if env.get("appium_settings") is False or env.get("ui2_server") is False:
        return {"status": "UI2_UNAVAILABLE", "ready": False,
                "reason": "Appium Settings / UiAutomator2 Server 缺失"}
    if env.get("session_ok") is False:
        return {"status": "SESSION_FAILED", "ready": False,
                "reason": "无法创建 UiAutomator2 Session"}
    apps = env.get("apps") or {}
    info = dict(apps.get(platform_code) or {}) if platform_code else {}
    if platform_code and not info:
        return {"status": "NEEDS_USER_ACTION", "ready": False,
                "reason": "尚未检查目标 AI App"}
    if info.get("installed") is False:
        return {"status": "APP_MISSING", "ready": False,
                "reason": "AI App 未安装"}
    if info.get("version_ok") is False:
        return {"status": "APP_VERSION_MISMATCH", "ready": False,
                "reason": "AI App 版本不匹配"}
    if info.get("captcha"):
        return {"status": "CAPTCHA", "ready": False,
                "reason": "AI App 出现验证码"}
    if info.get("rate_limited"):
        return {"status": "RATE_LIMITED", "ready": False,
                "reason": "AI App 限流"}
    if info.get("quota_insufficient"):
        return {"status": "QUOTA_INSUFFICIENT", "ready": False,
                "reason": "账号额度不足"}
    if info.get("logged_in") is False:
        return {"status": "NEEDS_LOGIN", "ready": False,
                "reason": "AI App 未登录"}
    if env.get("platform_enabled") is False:
        return {"status": "PLATFORM_DISABLED", "ready": False,
                "reason": "平台已停用"}
    return {"status": "READY", "ready": True, "reason": ""}


def update_device_environment(db: Session, device: m.FarmDevice,
                              patch: dict) -> dict:
    """手机/Host 可分别上报部分检查项；apps 字段做合并。"""
    current = dict(device.environment or {})
    incoming = dict(patch or {})
    serial = str(incoming.pop("adb_serial", "") or "").strip()
    if serial:
        device.adb_serial = serial[:200]
    apps = dict(current.get("apps") or {})
    apps.update(incoming.pop("apps", {}) or {})
    current.update(incoming)
    if apps:
        current["apps"] = apps
    logs = [str(x)[:300] for x in (current.get("logs") or [])]
    if incoming.get("log"):
        logs.append(str(incoming.get("log"))[:300])
    current["logs"] = logs[-100:]
    device.environment = current
    device.environment_at = now_cn()
    device.last_seen = now_cn()
    for key in ("battery", "screen_on"):
        if key in patch and patch[key] is not None:
            setattr(device, key, patch[key])
    db.commit()
    return current


def assignments_payload(db: Session, device: m.FarmDevice,
                        base_url: str = "") -> dict:
    jobs = claim_device_jobs(db, device)
    share = db.get(m.CollectShare, device.share_id) if device.share_id else None
    prompts = {
        p.id: p for p in db.query(m.Prompt)
        .filter(m.Prompt.id.in_([j.prompt_id for j in jobs] or ["-"])).all()
    }
    platforms = {
        p.code: p for p in db.query(m.Platform)
        .filter(m.Platform.code.in_(
            [j.platform_code for j in jobs] or ["-"])).all()
    }
    collect_url = ""
    if share and share.token:
        collect_url = f"{base_url.rstrip('/')}/app/collect.html?token={share.token}"
    out = []
    for job in jobs:
        prompt = prompts.get(job.prompt_id)
        if not prompt:
            continue
        status = {
            "assigned": "ready", "active": "ready",
            "start_requested": "start_requested",
            "running": "running", "done": "done", "failed": "failed",
        }.get(job.state, job.state)
        rule = FARM_PLATFORM_RULES.get(job.platform_code) or {}
        out.append({
            "job_id": job.id,
            "batch_id": job.batch_id,
            "prompt_id": job.prompt_id,
            "query_str": prompt.query_str,
            "platform_code": job.platform_code,
            "platform_name": (platforms.get(job.platform_code).name
                              if platforms.get(job.platform_code)
                              else rule.get("platform_name") or job.platform_code),
            "collect_url": collect_url,
            "lease_until": iso_cn(job.lease_until),
            "status": status,
            "error_code": job.error_code or "",
            "error_message": job.error_message or "",
        })
    batch_id = device.batch_id or (share.id if share else "")
    progress = (batch_farm_progress(db, batch_id) if device.batch_id
                else {"completed": 0, "total": 0})
    summary = batch_job_summary(db, device.batch_id or "", progress["total"])
    return {"assignments": out, "batch_progress": progress,
            "summary": summary, "finished": summary["finished"]}


def environment_payload(device: m.FarmDevice, platform_code: str = "") -> dict:
    env = dict(device.environment or {})
    state = environment_status(env, platform_code)
    return {
        "device_id": device.id,
        "device_name": device.name,
        "model": device.model or "",
        "android_version": device.android_version or "",
        "helper_version": device.helper_version or "",
        "adb_serial": device.adb_serial or "",
        "battery": device.battery,
        "screen_on": bool(device.screen_on) if device.screen_on is not None else None,
        "last_seen": iso_cn(device.last_seen),
        "environment_at": iso_cn(device.environment_at),
        "status": state["status"],
        "ready": state["ready"],
        "reason": state["reason"],
        "checks": env,
        "logs": list(env.get("logs") or [])[-100:],
    }


def start_farm_job(db: Session, device: m.FarmDevice,
                   job_id: str) -> tuple[m.FarmJob | None, str]:
    job = db.get(m.FarmJob, job_id)
    if not job or job.device_id != device.id:
        return None, "job_not_found"
    if job.state in ("done", "failed"):
        return None, "job_finished"
    if not job_is_active(job):
        return None, "lease_expired"
    share = db.get(m.CollectShare, device.share_id) if device.share_id else None
    brand = db.get(m.Brand, share.brand_id) if share else None
    prompt = db.get(m.Prompt, job.prompt_id)
    if not brand or not prompt:
        return None, "prompt_or_brand_missing"
    if job.platform_code not in effective_platforms_for_prompt(db, brand, prompt):
        job.state = "failed"
        job.error_code = "platform_disabled"
        job.error_message = "平台已停用或提问未选择该平台"
        db.commit()
        return None, "platform_disabled"
    env_state = environment_status(device.environment, job.platform_code)
    if not env_state["ready"]:
        return None, env_state["status"]
    job.state = "start_requested"
    job.start_requested_at = now_cn()
    job.attempt_count = int(job.attempt_count or 0) + 1
    job.lease_until = now_cn() + timedelta(minutes=JOB_LEASE_MINUTES)
    job.error_code = ""
    job.error_message = ""
    device.last_seen = now_cn()
    db.commit()
    return job, "ok"


def auto_start_ready_job(db: Session, device: m.FarmDevice) -> m.FarmJob | None:
    """一键采集：Host 环境就绪且没有正在执行的任务时，自动开始下一个 job。

    只由 Host（分享 token / Host Token）上报环境后触发；Helper 手动上报不触发。
    """
    now = now_cn()
    running = (
        db.query(m.FarmJob)
        .filter(m.FarmJob.device_id == device.id,
                m.FarmJob.state.in_(("start_requested", "running")),
                or_(m.FarmJob.lease_until.is_(None),
                    m.FarmJob.lease_until > now))
        .first()
    )
    if running:
        return None

    candidates: list[m.FarmJob] = []
    active = get_active_job(db, device.id)
    if active and active.state in ("assigned", "active"):
        candidates.append(active)
    if not candidates:
        candidates = [j for j in claim_device_jobs(db, device)
                      if j.state in ("assigned", "active")]
    for job in candidates:
        if not environment_status(device.environment, job.platform_code)["ready"]:
            continue
        started, _reason = start_farm_job(db, device, job.id)
        if started:
            return started
    return None


def host_commands_payload(db: Session, device: m.FarmDevice) -> dict:
    """Host 轮询启动指令：只返回已由 Helper 点击开始、属于本设备的 job。"""
    jobs = (
        db.query(m.FarmJob)
        .filter(m.FarmJob.device_id == device.id,
                m.FarmJob.state == "start_requested")
        .order_by(m.FarmJob.start_requested_at.asc())
        .all()
    )
    prompts = {
        p.id: p for p in db.query(m.Prompt)
        .filter(m.Prompt.id.in_([j.prompt_id for j in jobs] or ["-"])).all()
    }
    out = []
    for job in jobs:
        prompt = prompts.get(job.prompt_id)
        if not prompt:
            continue
        rule = dict(FARM_PLATFORM_RULES.get(job.platform_code) or {})
        out.append({
            "job_id": job.id,
            "batch_id": job.batch_id,
            "prompt_id": job.prompt_id,
            "query_str": prompt.query_str,
            "platform_code": job.platform_code,
            "platform_name": rule.get("platform_name") or job.platform_code,
            "app_package": rule.get("app_package") or "",
            "timeout": int(rule.get("timeout") or 180),
            "share_sheet_helper_text": rule.get("share_sheet_helper_text")
            or "AnswerBit Helper",
            "lease_until": iso_cn(job.lease_until),
        })
    return {"commands": out, "server_time": iso_cn(now_cn())}


def update_farm_job_state(db: Session, device: m.FarmDevice, job_id: str,
                          state: str, error_code: str = "",
                          error_message: str = "") -> tuple[m.FarmJob | None, str]:
    job = db.get(m.FarmJob, job_id)
    if not job or job.device_id != device.id:
        return None, "job_not_found"
    state = (state or "").strip().lower()
    if state not in ("running", "failed", "needs_login", "captcha",
                     "rate_limited", "quota_insufficient", "cancelled"):
        return None, "invalid_state"
    job.state = state
    if state == "running" and job.started_at is None:
        job.started_at = now_cn()
        job.lease_until = now_cn() + timedelta(minutes=JOB_LEASE_MINUTES)
    if state != "running":
        job.error_code = (error_code or state)[:64]
        job.error_message = (error_message or "")[:500]
        job.finished_at = now_cn()
    device.last_seen = now_cn()
    db.commit()
    return job, "ok"


def job_status_payload(db: Session, device: m.FarmDevice,
                       job_id: str) -> dict | None:
    job = db.get(m.FarmJob, job_id)
    if not job or job.device_id != device.id:
        return None
    prompt = db.get(m.Prompt, job.prompt_id)
    rule = FARM_PLATFORM_RULES.get(job.platform_code) or {}
    return {
        "job_id": job.id,
        "batch_id": job.batch_id,
        "prompt_id": job.prompt_id,
        "query_str": prompt.query_str if prompt else "",
        "platform_code": job.platform_code,
        "platform_name": rule.get("platform_name") or job.platform_code,
        "state": job.state,
        "answer_id": job.answer_id,
        "error_code": job.error_code or "",
        "error_message": job.error_message or "",
        "start_requested_at": iso_cn(job.start_requested_at),
        "started_at": iso_cn(job.started_at),
        "finished_at": iso_cn(job.finished_at),
        "lease_until": iso_cn(job.lease_until),
        "batch_progress": batch_farm_progress(db, job.batch_id),
    }


def recover_stale_processing(db: Session, *, minutes: int = PROCESSING_STALE_MINUTES) -> int:
    """僵死 processing 恢复为 retryable，并清空 token；未超时的 processing 不抢占。"""
    now = now_cn()
    cutoff = now - timedelta(minutes=minutes)
    result = db.execute(
        update(m.FarmShareEvent)
        .where(
            m.FarmShareEvent.status == "processing",
            m.FarmShareEvent.processing_started_at.isnot(None),
            m.FarmShareEvent.processing_started_at < cutoff,
        )
        .values(
            status="retryable",
            processing_token=None,
            next_retry_at=now,
            error_message="processing lease expired",
            updated_at=now,
        )
    )
    db.commit()
    return int(result.rowcount or 0)


def _response(event: m.FarmShareEvent | None, status: str, *, reason: str = "",
              processed: bool = False, http_status: int = 200,
              retry_after_seconds: int | None = None) -> dict:
    body = {
        "status": status,
        "event_id": event.id if event else None,
        "answer_id": event.answer_id if event else None,
        "captured_at": iso_cn(event.captured_at) if event and event.captured_at else None,
        "processed": processed,
        "reason": reason,
        "_http_status": http_status,
    }
    if retry_after_seconds is not None:
        body["retry_after_seconds"] = retry_after_seconds
    return body


def _rejected(reason: str, event: m.FarmShareEvent | None = None) -> dict:
    return _response(event, "rejected", reason=reason)


def _lease_lost(event: m.FarmShareEvent | None = None) -> dict:
    return _response(event, "lease_lost", reason="processing_token_expired")


def _retry_later(event: m.FarmShareEvent, now: datetime | None = None) -> dict:
    now = now or now_cn()
    if not event.next_retry_at:
        seconds = 1
    else:
        seconds = max(1, int(math.ceil((event.next_retry_at - now).total_seconds())))
    return _response(event, "retry_later", reason="retry_not_due",
                     http_status=202, retry_after_seconds=seconds)


def _event_by_keys(db: Session, device_id: str, url_hash: str,
                   idempotency_key: str) -> m.FarmShareEvent | None:
    event = None
    if idempotency_key:
        event = (db.query(m.FarmShareEvent)
                 .filter(m.FarmShareEvent.idempotency_key == idempotency_key)
                 .first())
    if event is None and url_hash:
        event = (db.query(m.FarmShareEvent)
                 .filter(m.FarmShareEvent.device_id == device_id,
                         m.FarmShareEvent.share_url_hash == url_hash)
                 .first())
    return event


def _cross_job_conflict(event: m.FarmShareEvent, job: m.FarmJob | None,
                        platform_code: str) -> bool:
    """同一 URL 已绑定其它 job / 平台时拒绝，不自动改绑。"""
    if job is None:
        return False
    if event.job_id and event.job_id != job.id:
        return True
    if event.prompt_id and job.prompt_id and event.prompt_id != job.prompt_id:
        return True
    if event.platform_code and platform_code and event.platform_code != platform_code:
        return True
    return False


def _resolve_job(db: Session, device: m.FarmDevice, job_id: str) -> tuple[m.FarmJob | None, str]:
    """返回 (job, 错误原因)。job_id 为空不是错误，表示没有绑定 job。"""
    job_id = (job_id or "").strip()
    if not job_id:
        return None, ""
    job = db.get(m.FarmJob, job_id)
    if not job or job.device_id != device.id:
        return None, "job_not_found"
    if not job.prompt_id or not job.batch_id:
        return None, "job_incomplete"
    return job, ""


def _acquire_job_lock(db: Session, job: m.FarmJob, event_id: str) -> bool:
    """原子抢占 job；相同 event 重新获取时 processing_seq 自增，保证 affected_rows=1。"""
    now = now_cn()
    result = db.execute(
        update(m.FarmJob)
        .where(
            m.FarmJob.id == job.id,
            m.FarmJob.state.in_(ACTIVE_JOB_STATES),
            or_(m.FarmJob.lease_until.is_(None), m.FarmJob.lease_until > now),
            or_(m.FarmJob.processing_event_id.is_(None),
                m.FarmJob.processing_event_id == event_id),
        )
        .values(
            processing_event_id=event_id,
            processing_seq=func.coalesce(m.FarmJob.processing_seq, 0) + 1,
        )
    )
    if result.rowcount == 1:
        db.commit()
        db.refresh(job)
        return True
    db.rollback()
    db.refresh(job)
    return False


def _release_job_lock(db: Session, job_id: str, event_id: str) -> bool:
    """释放本事件的 job 锁；不 commit，由调用方与事件状态更新一起提交。"""
    result = db.execute(
        update(m.FarmJob)
        .where(m.FarmJob.id == job_id,
               m.FarmJob.processing_event_id == event_id)
        .values(processing_event_id=None)
    )
    return result.rowcount == 1


def _claim_with_job_lock(db: Session, event: m.FarmShareEvent,
                         job: m.FarmJob) -> tuple[str | None, str]:
    """先原子抢占 job，再领取事件。

    返回 (token, "") 成功；否则 (None, reason)：
    - job_locked: 另一个 event 持有 job 锁，或 job 已 done/失效；
    - bind_failed: orphan 绑定失败；
    - event_not_claimable: 事件未到期/已被其他处理者领取。
    """
    if not _acquire_job_lock(db, job, event.id):
        return None, "job_locked"

    if event.status == "orphan":
        now = now_cn()
        bound = db.execute(
            update(m.FarmShareEvent)
            .where(m.FarmShareEvent.id == event.id,
                   m.FarmShareEvent.status == "orphan")
            .values(job_id=job.id, prompt_id=job.prompt_id,
                    platform_code=job.platform_code, updated_at=now)
        )
        db.commit()
        db.refresh(event)
        if bound.rowcount != 1 and event.job_id != job.id:
            if event.status in ("rejected", "processed"):
                if _release_job_lock(db, job.id, event.id):
                    db.commit()
                else:
                    db.rollback()
            return None, "bind_failed"

    token = _claim(db, event)
    if token is None:
        db.refresh(event)
        # 事件已进入终态时释放 job 锁，避免锁被永久占用；retryable 事件保留锁。
        if event.status in ("rejected", "processed"):
            if _release_job_lock(db, job.id, event.id):
                db.commit()
            else:
                db.rollback()
        return None, "event_not_claimable"
    return token, ""


def _job_conflict_response(db: Session, event: m.FarmShareEvent,
                           job: m.FarmJob) -> dict:
    """job 锁冲突：另一个事件占用 → in_progress；job done → rejected；失效 → orphan。"""
    db.refresh(job)
    if job.state == "done":
        _set_status(db, event, "rejected", error="job_already_done",
                    from_statuses=("received", "retryable", "orphan"))
        return _rejected("job_already_done", event)
    if not job_is_active(job):
        # 租约失效：释放本事件可能持有的旧锁，再退回 orphan。
        _release_job_lock(db, job.id, event.id)
        db.commit()
        _set_status(db, event, "orphan", job_id=None, error="job_not_active",
                    from_statuses=("received", "retryable"))
        return _response(event, "orphan", reason="job_not_active")
    return _response(event, "in_progress", reason="job_processing_by_other_event",
                     http_status=202)


def _mark_retryable_from_failed(db: Session, event: m.FarmShareEvent) -> None:
    now = now_cn()
    db.execute(
        update(m.FarmShareEvent)
        .where(m.FarmShareEvent.id == event.id,
               m.FarmShareEvent.status == "processing_failed")
        .values(status="retryable", processing_token=None,
                next_retry_at=now, updated_at=now)
    )
    db.commit()
    db.refresh(event)


def _claim(db: Session, event: m.FarmShareEvent) -> str | None:
    """原子领取；成功返回本次 processing token，未到期/被抢占返回 None。"""
    now = now_cn()
    token = secrets.token_hex(16)
    result = db.execute(
        update(m.FarmShareEvent)
        .where(
            m.FarmShareEvent.id == event.id,
            m.FarmShareEvent.status.in_(("received", "retryable", "orphan")),
            or_(m.FarmShareEvent.next_retry_at.is_(None),
                m.FarmShareEvent.next_retry_at <= now),
        )
        .values(
            status="processing",
            processing_token=token,
            processing_started_at=now,
            attempt_count=m.FarmShareEvent.attempt_count + 1,
            next_retry_at=None,
            updated_at=now,
        )
    )
    db.commit()
    db.refresh(event)
    return token if result.rowcount == 1 else None


def _claim_failure_response(db: Session, event: m.FarmShareEvent) -> dict:
    db.refresh(event)
    now = now_cn()
    if event.status == "processing":
        return _response(event, "in_progress", reason="event_processing",
                         http_status=202)
    if event.status == "processed":
        return _response(event, "duplicate", processed=True,
                         reason="event_already_processed")
    if event.status == "retryable" and event.next_retry_at and event.next_retry_at > now:
        return _retry_later(event, now)
    if event.status == "rejected":
        return _rejected(event.error_message or "rejected", event)
    return _response(event, event.status or "retryable",
                     reason=event.error_message or "")


def _mark_processing_failed(db: Session, event: m.FarmShareEvent,
                            token: str, error: str,
                            backoff_seconds: int | None = None) -> m.FarmShareEvent | None:
    """processing → processing_failed → retryable；token 不匹配返回 None。

    backoff_seconds 非空时覆盖默认退避（百度安全验证等风控场景用更长冷却）。
    """
    now = now_cn()
    backoff = (max(1, int(backoff_seconds)) if backoff_seconds is not None
               else retry_backoff_seconds(event.attempt_count))
    first = db.execute(
        update(m.FarmShareEvent)
        .where(m.FarmShareEvent.id == event.id,
               m.FarmShareEvent.status == "processing",
               m.FarmShareEvent.processing_token == token)
        .values(status="processing_failed", error_message=(error or "")[:500],
                updated_at=now)
    )
    if first.rowcount != 1:
        db.rollback()
        return None
    second = db.execute(
        update(m.FarmShareEvent)
        .where(m.FarmShareEvent.id == event.id,
               m.FarmShareEvent.status == "processing_failed",
               m.FarmShareEvent.processing_token == token)
        .values(status="retryable", processing_token=None,
                next_retry_at=now + timedelta(seconds=backoff),
                updated_at=now)
    )
    if second.rowcount != 1:
        db.rollback()
        return None
    db.commit()
    db.refresh(event)
    return event


def _set_status(db: Session, event: m.FarmShareEvent, status: str, *,
                job_id: str | None = None, error: str = "",
                token: str | None = None,
                from_statuses: tuple[str, ...] | None = None) -> bool:
    """按状态/token 条件更新；返回是否命中（token 失效时为 False）。"""
    now = now_cn()
    values = {"status": status, "updated_at": now}
    if job_id is not None:
        values["job_id"] = job_id
    if error:
        values["error_message"] = error[:500]
    if token is not None:
        values["processing_token"] = None
        conditions = [m.FarmShareEvent.id == event.id,
                      m.FarmShareEvent.status == "processing",
                      m.FarmShareEvent.processing_token == token]
    else:
        conditions = [m.FarmShareEvent.id == event.id]
        if from_statuses:
            conditions.append(m.FarmShareEvent.status.in_(from_statuses))
    result = db.execute(update(m.FarmShareEvent).where(*conditions).values(**values))
    if result.rowcount != 1:
        db.rollback()
        db.refresh(event)
        return False
    db.commit()
    db.refresh(event)
    return True


def _write_product_cards(db: Session, brand: m.Brand, prompt: m.Prompt,
                         rec: m.AnswerRecord, platform_code: str,
                         cards: list[dict]) -> int:
    """把分享页解析出的商品卡写入 product_cards（委托公共商品卡服务）。

    保留本函数作为 Farm 侧包装：既有测试会 monkeypatch 它模拟卡片写失败。
    合并语义与原子性（SAVEPOINT 整批回滚）由 product_card_service 统一实现。
    """
    stats = product_card_service.write_product_cards(
        db, brand=brand, prompt=prompt, rec=rec,
        platform_code=platform_code, cards=cards, source="farm",
    )
    return int(stats.get("total") or 0)


def _persist_success(db: Session, event: m.FarmShareEvent, job: m.FarmJob,
                     token: str, text: str, shot: dict,
                     temp_shot: Path) -> m.FarmShareEvent:
    """answer/citations/batch/job + event processed 同一事务；event 更新必须命中 token。"""
    prompt = db.get(m.Prompt, job.prompt_id)
    if not prompt:
        raise RuntimeError("prompt_not_found")
    brand = db.get(m.Brand, prompt.brand_id)
    if not brand or brand.deleted_at is not None:
        raise RuntimeError("brand_not_found")
    batch = db.get(m.CollectShareBatch, job.batch_id)
    if not batch:
        raise RuntimeError("batch_not_found")
    share = db.get(m.CollectShare, batch.share_id)
    if not share:
        raise RuntimeError("share_not_found")
    if job.prompt_id not in (batch.prompt_ids or []):
        raise RuntimeError("prompt_not_in_batch")

    citation_items = shot.get("citations") or []
    if not citation_items:
        citation_items = shot.get("links") or []
    citations = citations_from_items(
        citation_items, event.share_url, job.platform_code)
    raw = collector.RawAnswer(
        answer_text=text[:MAX_CAPTURE_TEXT],
        citations=citations,
        share_url=event.share_url[:1000],
        share_capture={
            "status": "success",
            "source": "helper_clipboard",
            "event_id": event.id,
            "job_id": job.id,
        },
    )
    rec = collector.write_answer(db, brand, prompt, raw, job.platform_code)
    try:
        _write_product_cards(
            db, brand, prompt, rec, job.platform_code,
            shot.get("product_cards") or [],
        )
    except Exception as exc:  # noqa: BLE001 卡片失败不影响正文入库
        log.warning("farm product card write failed job=%s: %s", job.id, exc)

    already = collector.successful_platforms(
        db, brand.id, [prompt.id], since=batch.created_at,
    ).get(prompt.id, set())
    successes = set(already) | {job.platform_code}
    allowed = {p["code"] for p in required_platforms(db, brand.id, [prompt.id])}
    if not allowed:
        allowed = {job.platform_code}
    sync_prompt_platform_results(
        db, batch, prompt.id,
        reported_statuses={job.platform_code: {"status": "success", "error": ""}},
        allowed=allowed,
        successes=successes,
        failures=[],
    )
    reconcile_batch_completion(db, share, batch)

    now = now_cn()
    # job 最终更新必须命中本事件的 job 锁；未命中则整个事务回滚。
    job_updated = db.execute(
        update(m.FarmJob)
        .where(m.FarmJob.id == job.id,
               m.FarmJob.processing_event_id == event.id,
               m.FarmJob.state.in_(ACTIVE_JOB_STATES))
        .values(state="done", answer_id=rec.id, finished_at=now,
                processing_event_id=None)
    )
    if job_updated.rowcount != 1:
        db.rollback()
        temp_shot.unlink(missing_ok=True)
        raise LeaseLost(event.id)

    # 事件 processed 也必须命中本事件的 processing token。
    claimed = db.execute(
        update(m.FarmShareEvent)
        .where(m.FarmShareEvent.id == event.id,
               m.FarmShareEvent.status == "processing",
               m.FarmShareEvent.processing_token == token)
        .values(status="processed", answer_id=rec.id, error_message="",
                processed_at=now, next_retry_at=None,
                processing_token=None, updated_at=now)
    )
    if claimed.rowcount != 1:
        db.rollback()
        temp_shot.unlink(missing_ok=True)
        raise LeaseLost(event.id)

    final_shot = SHOT_DIR / f"{rec.id}.png"
    try:
        os.replace(temp_shot, final_shot)
        rec.share_thumb = f"{SHOT_URL_PREFIX}{rec.id}/share-shot.png"
        db.commit()
    except Exception:
        db.rollback()
        final_shot.unlink(missing_ok=True)
        temp_shot.unlink(missing_ok=True)
        raise
    db.refresh(event)
    return event


def persist_direct_result(
    db: Session,
    device: m.FarmDevice,
    job_id: str,
    *,
    answer_text: str,
    citations: list,
    screenshot_b64: str,
    complete: bool = True,
    source: str = "android_direct",
) -> tuple[dict | None, str]:
    """无分享入口时，直接保存 Host 从手机页面提取的正文、信源和截图。"""
    job = db.get(m.FarmJob, job_id)
    if not job or job.device_id != device.id:
        return None, "job_not_found"
    if job.state == "done" or job.answer_id:
        return {"answer_id": job.answer_id, "status": "duplicate"}, "ok"
    if job.state not in ACTIVE_JOB_STATES:
        return None, "job_not_active"

    prompt = db.get(m.Prompt, job.prompt_id)
    if not prompt:
        return None, "prompt_not_found"
    text = (answer_text or "").strip()[:MAX_CAPTURE_TEXT]
    if text and (direct_answer_invalid(text)
                 or not direct_answer_relevant(text, prompt.query_str)):
        # 旧版 Host 可能把额度页/登录页/桌面/生图模板当正文回传；
        # 服务端拒绝，让任务标记失败而不是写入假回答。
        return None, "invalid_answer_text"
    citation_items = list(citations or [])
    png = b""
    raw_b64 = (screenshot_b64 or "").strip()
    if raw_b64.startswith("data:image/"):
        raw_b64 = raw_b64.split(",", 1)[-1]
    if raw_b64:
        try:
            png = base64.b64decode(raw_b64, validate=True)
        except Exception:
            return None, "invalid_screenshot"
        if len(png) > MAX_DIRECT_SCREENSHOT_BYTES:
            return None, "screenshot_too_large"
        if not png.startswith(b"\x89PNG\r\n\x1a\n"):
            return None, "invalid_screenshot"
    if not text and not citation_items and not png:
        return None, "no_content"
    # 只在归一化后仍有有效信源时才算“有内容”，避免 [""] 这类空 shell 误判。
    cites = citations_from_items(citation_items, "", job.platform_code)
    if not text and not cites and not png:
        return None, "no_content"

    brand = db.get(m.Brand, prompt.brand_id)
    if not brand or brand.deleted_at is not None:
        return None, "brand_not_found"
    batch = db.get(m.CollectShareBatch, job.batch_id)
    if not batch:
        return None, "batch_not_found"
    share = db.get(m.CollectShare, batch.share_id)
    if not share:
        return None, "share_not_found"
    if job.prompt_id not in (batch.prompt_ids or []):
        return None, "prompt_not_in_batch"

    raw = collector.RawAnswer(
        answer_text=text,
        citations=cites,
        share_url="",
        share_capture={
            "status": "success",
            "source": source,
            "reason": "no_share_link",
            "job_id": job.id,
        },
    )
    rec = collector.write_answer(
        db, brand, prompt, raw, job.platform_code,
        is_complete=bool(complete),
    )

    final_shot = SHOT_DIR / f"{rec.id}.png"
    temp_shot = SHOT_DIR / f"direct_{job.id}_{secrets.token_hex(4)}.tmp.png"
    try:
        if png:
            SHOT_DIR.mkdir(parents=True, exist_ok=True)
            temp_shot.write_bytes(png)
            os.replace(temp_shot, final_shot)
            rec.share_thumb = f"{SHOT_URL_PREFIX}{rec.id}/share-shot.png"
            rec.screenshot_path = f"data/share_shots/{rec.id}.png"
            rec.raw = {
                **(rec.raw or {}),
                "share_thumb_status": "screenshot",
                "share_thumb_source": source,
            }

        already = collector.successful_platforms(
            db, brand.id, [prompt.id], since=batch.created_at,
        ).get(prompt.id, set())
        successes = set(already) | {job.platform_code}
        allowed = {
            p["code"] for p in required_platforms(db, brand.id, [prompt.id])
        }
        if not allowed:
            allowed = {job.platform_code}
        sync_prompt_platform_results(
            db, batch, prompt.id,
            reported_statuses={
                job.platform_code: {"status": "success", "error": ""},
            },
            allowed=allowed,
            successes=successes,
            failures=[],
        )
        reconcile_batch_completion(db, share, batch)

        now = now_cn()
        updated = db.execute(
            update(m.FarmJob)
            .where(
                m.FarmJob.id == job.id,
                m.FarmJob.device_id == device.id,
                m.FarmJob.state.in_(ACTIVE_JOB_STATES),
                m.FarmJob.answer_id.is_(None),
            )
            .values(
                state="done", answer_id=rec.id, finished_at=now,
                error_code="", error_message="",
                processing_event_id=None,
            )
        )
        if updated.rowcount != 1:
            db.rollback()
            final_shot.unlink(missing_ok=True)
            temp_shot.unlink(missing_ok=True)
            return None, "job_finished"
        device.last_seen = now
        db.commit()
    except Exception:
        db.rollback()
        final_shot.unlink(missing_ok=True)
        temp_shot.unlink(missing_ok=True)
        raise

    log.info(
        "farm direct result job=%s answer=%s text=%s citations=%s shot=%s",
        job.id, rec.id, len(text), len(cites), bool(png),
    )
    return {
        "answer_id": rec.id,
        "status": "success",
        "text_length": len(text),
        "citation_count": len(cites),
        "has_screenshot": bool(png),
    }, "ok"


def _claim_and_process(db: Session, event: m.FarmShareEvent,
                       job: m.FarmJob) -> dict:
    """抢占 job + 领取事件并处理；job 冲突/未到期按状态返回。"""
    token, reason = _claim_with_job_lock(db, event, job)
    if token is None:
        db.refresh(event)
        db.refresh(job)
        if reason == "job_locked":
            return _job_conflict_response(db, event, job)
        return _claim_failure_response(db, event)
    return _process_claimed(db, event, job, token)


def _process_claimed(db: Session, event: m.FarmShareEvent,
                     job: m.FarmJob, token: str) -> dict:
    if not job_is_active(job):
        if not _release_job_lock(db, job.id, event.id):
            db.rollback()
            return _lease_lost(event)
        if not _set_status(db, event, "orphan", job_id=None,
                           error="job_not_active", token=token):
            return _lease_lost(event)
        return _response(event, "orphan", reason="job_not_active")
    if job.platform_code and event.platform_code and job.platform_code != event.platform_code:
        if not _release_job_lock(db, job.id, event.id):
            db.rollback()
            return _lease_lost(event)
        if not _set_status(db, event, "rejected", error="platform_mismatch", token=token):
            return _lease_lost(event)
        return _rejected("platform_mismatch", event)

    temp_shot = SHOT_DIR / f"farm_{event.id}_{secrets.token_hex(4)}.tmp.png"
    try:
        # 短回答的分享页正文可能只有 100 多字（含分享页说明），仍应视为有效。
        shot = share_shot_capture(
            event.share_url, temp_shot, min_text_len=30,
            platform_code=job.platform_code or "",
            diagnostics_tag=(
                (event.answer_id or event.id)
                if (job.platform_code or "") == "qwen" else ""),
        )
    except Exception as exc:  # noqa: BLE001
        temp_shot.unlink(missing_ok=True)
        event = _mark_processing_failed(
            db, event, token, f"capture_exception: {type(exc).__name__}: {exc}")
        if event is None:
            return _lease_lost()
        return _response(event, "retryable", reason=event.error_message or "capture_exception")
    if not shot.get("ok"):
        temp_shot.unlink(missing_ok=True)
        # 百度安全验证命中后按截图服务给出的冷却秒数退避，避免 5 分钟一次硬撞
        # 把出口 IP 的封禁拖得更久；其他失败仍走默认指数退避。
        _retry_hint = (int(shot.get("retry_after_seconds") or 0)
                       if shot.get("verification_blocked") else None)
        event = _mark_processing_failed(
            db, event, token, f"capture_failed: {shot.get('reason') or 'unknown'}",
            backoff_seconds=_retry_hint)
        if event is None:
            return _lease_lost()
        return _response(event, "retryable", reason=event.error_message or "capture_failed")

    text = (shot.get("text") or "").strip()
    if len(text) < 50:
        temp_shot.unlink(missing_ok=True)
        event = _mark_processing_failed(db, event, token, "answer_text_too_short")
        if event is None:
            return _lease_lost()
        return _response(event, "retryable", reason="answer_text_too_short")

    try:
        event = _persist_success(db, event, job, token, text, shot, temp_shot)
    except LeaseLost:
        db.rollback()
        temp_shot.unlink(missing_ok=True)
        return _lease_lost()
    except Exception as exc:  # noqa: BLE001
        db.rollback()
        temp_shot.unlink(missing_ok=True)
        event = _mark_processing_failed(
            db, event, token, f"persist_failed: {type(exc).__name__}: {exc}")
        if event is None:
            return _lease_lost()
        return _response(event, "retryable", reason=event.error_message or "persist_failed")

    log.info("farm share processed event=%s job=%s answer=%s",
             event.id, job.id, event.answer_id)
    return _response(event, "accepted", processed=True)


def _ensure_captured_at(db: Session, event: m.FarmShareEvent,
                        captured: datetime) -> datetime:
    """历史事件 captured_at 为空时，用本次合法值补写。"""
    if event.captured_at is None:
        event.captured_at = captured
        db.commit()
        db.refresh(event)
    return event.captured_at or captured


def handle_share_event(
    db: Session,
    device: m.FarmDevice,
    *,
    job_id: str,
    share_url: str,
    source: str,
    captured_at: str,
    idempotency_key: str,
    helper_version: str,
    canary_hash: str,
    platform_code: str = "",
    _retry: bool = True,
) -> dict:
    """处理一次 Helper 回传；返回带 `_http_status` 的响应体。"""
    recover_stale_processing(db)
    now = now_cn()
    key = (idempotency_key or "").strip()[:64]
    if not key:
        return _rejected("missing_idempotency_key")

    captured = parse_captured_at(captured_at)
    if captured is None:
        return _rejected("invalid_captured_at")
    log.info("farm share event device=%s job=%s captured_at=%s key=%s",
             device.id, (job_id or "")[:64], captured_at, key[:8])

    job, job_error = _resolve_job(db, device, job_id)
    if job_error:
        return _rejected(job_error)

    requested_platform = (platform_code or "").strip().lower()
    platform = (job.platform_code if job else requested_platform).strip().lower()
    raw_url = (share_url or "").strip()
    normalized = normalize_share_url(raw_url, platform)
    if not normalized:
        return _rejected("invalid_share_url")
    url_hash = sha256_text(normalized)
    if not platform:
        platform = platform_from_url(normalized)
    prompt_id = job.prompt_id if job else ""

    existing = _event_by_keys(db, device.id, url_hash, key)
    if existing is not None:
        if existing.device_id != device.id:
            return _rejected("idempotency_key_conflict")
        if existing.share_url_hash != url_hash:
            return _rejected("idempotency_key_conflict", existing)
        # 已处理事件直接返回 duplicate；重试的 captured_at 不改变既有事实。
        if existing.status == "processed":
            if _cross_job_conflict(existing, job, platform):
                return _rejected("share_url_already_bound_to_other_job", existing)
            return _response(existing, "duplicate", processed=True,
                             reason="event_already_processed")
        if _cross_job_conflict(existing, job, platform):
            return _rejected("share_url_already_bound_to_other_job", existing)

        if existing.status == "processing":
            return _response(existing, "in_progress", reason="event_processing",
                             http_status=202)
        if existing.status == "rejected":
            return _rejected(existing.error_message or "rejected", existing)

        effective_captured = _ensure_captured_at(db, existing, captured)
        stored_job = db.get(m.FarmJob, existing.job_id) if existing.job_id else None
        effective_job = job or stored_job

        if existing.job_id and effective_job is None:
            _set_status(db, existing, "orphan", job_id=None, error="job_not_found",
                        from_statuses=("received", "retryable", "orphan"))
            return _response(existing, "orphan", reason="job_not_found")

        if effective_job is not None and not job_is_active(effective_job, now):
            if effective_job.state == "done":
                _set_status(db, existing, "rejected", error="job_already_done",
                            from_statuses=("received", "retryable", "orphan"))
                return _rejected("job_already_done", existing)
            _release_job_lock(db, effective_job.id, existing.id)
            db.commit()
            _set_status(db, existing, "orphan", job_id=None,
                        error="job_not_active",
                        from_statuses=("received", "retryable"))
            return _response(existing, "orphan", reason="job_not_active")

        if existing.status == "processing_failed":
            _mark_retryable_from_failed(db, existing)

        if existing.status == "orphan":
            if effective_job is None:
                return _response(existing, "orphan", reason="no_active_job")
            if existing.platform_code and effective_job.platform_code != existing.platform_code:
                _release_job_lock(db, effective_job.id, existing.id)
                db.commit()
                _set_status(db, existing, "rejected", error="platform_mismatch",
                            from_statuses=("orphan",))
                return _rejected("platform_mismatch", existing)
            # orphan 绑定 job 时必须用原 captured_at 重新校验 job 时间窗。
            if not captured_at_in_job_window(effective_captured, effective_job, now):
                _release_job_lock(db, effective_job.id, existing.id)
                db.commit()
                _set_status(db, existing, "rejected",
                            error="captured_at_out_of_window",
                            from_statuses=("orphan",))
                return _rejected("captured_at_out_of_window", existing)
            return _claim_and_process(db, existing, effective_job)

        if existing.status not in ("received", "retryable"):
            return _claim_failure_response(db, existing)

        if effective_job is None:
            _set_status(db, existing, "orphan", job_id=None, error="job_not_found",
                        from_statuses=("received", "retryable"))
            return _response(existing, "orphan", reason="job_not_found")
        if not captured_at_in_job_window(effective_captured, effective_job, now):
            _release_job_lock(db, effective_job.id, existing.id)
            db.commit()
            _set_status(db, existing, "rejected",
                        error="captured_at_out_of_window",
                        from_statuses=("received", "retryable"))
            return _rejected("captured_at_out_of_window", existing)
        return _claim_and_process(db, existing, effective_job)

    # ---- 新事件 ----
    if job is not None and job.state == "done":
        return _rejected("job_already_done")
    active_job = job if (job is not None and job_is_active(job, now)) else None
    if active_job is not None:
        if active_job.platform_code and platform and active_job.platform_code != platform:
            return _rejected("platform_mismatch")
        if not captured_at_in_job_window(captured, active_job, now):
            return _rejected("captured_at_out_of_window")
        status = "received"
    else:
        status = "orphan"
        active_job = None
        prompt_id = ""

    event = m.FarmShareEvent(
        id=_new_id("fse"),
        device_id=device.id,
        job_id=active_job.id if active_job else None,
        prompt_id=prompt_id,
        platform_code=platform,
        share_url=normalized,
        share_url_hash=url_hash,
        source=(source or "clipboard")[:32],
        status=status,
        idempotency_key=key,
        helper_version=(helper_version or "")[:32],
        canary_hash=(canary_hash or "")[:64],
        captured_at=captured,
        attempt_count=0,
        created_at=now,
        updated_at=now,
    )
    db.add(event)
    try:
        db.commit()
    except IntegrityError:
        # 并发插入：另一个请求先写入，重读后按状态机继续
        db.rollback()
        existing = _event_by_keys(db, device.id, url_hash, key)
        if existing is None:
            return _rejected("event_conflict")
        if not _retry:
            return _rejected("event_conflict", existing)
        return handle_share_event(
            db, device, job_id=job_id, share_url=share_url, source=source,
            captured_at=captured_at, idempotency_key=idempotency_key,
            helper_version=helper_version, canary_hash=canary_hash,
            platform_code=platform_code, _retry=False,
        )
    db.refresh(event)

    if status == "orphan":
        return _response(event, "orphan", reason="no_active_job")
    return _claim_and_process(db, event, active_job)


def active_job_payload(job: m.FarmJob, db: Session | None = None,
                       device: m.FarmDevice | None = None) -> dict:
    data = {
        "job_id": job.id,
        "batch_id": job.batch_id,
        "prompt_id": job.prompt_id,
        "platform_code": job.platform_code,
        "lease_until": iso_cn(job.lease_until),
        "state": job.state,
    }
    if db is not None:
        prompt = db.get(m.Prompt, job.prompt_id)
        rule = FARM_PLATFORM_RULES.get(job.platform_code) or {}
        data.update({
            "query_str": prompt.query_str if prompt else "",
            "platform_name": rule.get("platform_name") or job.platform_code,
            "batch_progress": batch_farm_progress(db, job.batch_id),
            "readiness": environment_status(
                (device.environment if device else {}), job.platform_code),
            "error_code": job.error_code or "",
            "error_message": job.error_message or "",
        })
    return data
