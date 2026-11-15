"""Farm / Android Helper 设备令牌鉴权。

- provisioning 生成随机令牌，数据库只存 SHA-256；
- Helper 每个请求带 `Authorization: Bearer <device_token>`；
- 校验令牌与路径/请求体中的 device_id 一致；错误统一 401。
"""
from __future__ import annotations

import hashlib
import os
import secrets

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import models as m
from .timeutil import now_cn

TOKEN_PREFIX = "abfh_"
HOST_TOKEN_PREFIX = "abht_"
HOST_TOKEN_DEFAULT_HOURS = 8
HOST_TOKEN_MAX_HOURS = 24


def hash_device_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def hash_host_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def generate_device_token() -> str:
    """生成设备令牌；只在 provisioning 时输出一次。"""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


def generate_host_token() -> str:
    """生成 Host 专用短时令牌；只在生成时输出一次。"""
    return HOST_TOKEN_PREFIX + secrets.token_urlsafe(32)


def authenticate_host_share(
    db: Session, device_id: str, share_token: str,
) -> tuple[m.FarmDevice, None]:
    """分享 token 直接作为 Host 凭据（和桌面小组件同一套权限）。

    只允许操作「该分享下已绑定、且处于 active 的设备」：
    - 分享 token 就是采集链接里的 ?token=，是这批任务的唯一凭据；
    - 设备必须属于这个分享，防止拿 A 分享的 token 操作 B 分享的设备。
    """
    share_token = (share_token or "").strip()
    device_id = (device_id or "").strip()
    if not share_token or not device_id:
        raise HTTPException(status_code=401, detail="invalid share token")
    share = (
        db.query(m.CollectShare)
        .filter(m.CollectShare.token == share_token)
        .first()
    )
    device = db.get(m.FarmDevice, device_id)
    if (
        not share
        or not device
        or device.status != "active"
        or device.share_id != share.id
    ):
        raise HTTPException(status_code=401, detail="invalid share token")
    return device, None


def device_token_for_host_enabled() -> bool:
    """兼容期开关：默认关闭；本地调试显式设置 =1 才允许 device_token 调 Host。"""
    return (os.getenv("FARM_ALLOW_DEVICE_TOKEN_FOR_HOST", "0").strip().lower()
            in ("1", "true", "yes", "on"))


def extract_bearer(authorization: str | None) -> str:
    auth = (authorization or "").strip()
    if not auth.lower().startswith("bearer "):
        raise HTTPException(status_code=401, detail="missing device token")
    token = auth[7:].strip()
    if not token:
        raise HTTPException(status_code=401, detail="missing device token")
    return token


def authenticate_device(
    db: Session, device_id: str, authorization: str | None,
) -> m.FarmDevice:
    token = extract_bearer(authorization)
    if token.startswith(HOST_TOKEN_PREFIX):
        # Helper 接口不接受 Host Token
        raise HTTPException(status_code=401, detail="invalid device token")
    device_id = (device_id or "").strip()
    if not device_id:
        raise HTTPException(status_code=401, detail="invalid device")
    device = db.get(m.FarmDevice, device_id)
    if not device or device.status != "active":
        raise HTTPException(status_code=401, detail="invalid device token")
    expected = device.token_sha256 or ""
    if not expected or not secrets.compare_digest(expected, hash_device_token(token)):
        raise HTTPException(status_code=401, detail="invalid device token")
    return device


def authenticate_device_or_host(
    db: Session, device_id: str, authorization: str | None,
    share_token: str = "",
) -> tuple[m.FarmDevice, m.FarmHostToken | None]:
    """Helper / Host 共用接口鉴权，仅限 environment/check。

    - `X-Share-Token` → 分享 token（一键采集，和桌面小组件同一凭据）；
    - `abht_` → Host Token（短时、可吊销）；
    - `abfh_` / 其它 → Helper device_token；
    - 不能用于 Host-only 接口（host-commands / job state）。
    """
    if share_token:
        return authenticate_host_share(db, device_id, share_token)
    token = extract_bearer(authorization)
    if token.startswith(HOST_TOKEN_PREFIX):
        return authenticate_host(db, device_id, authorization)
    return authenticate_device(db, device_id, authorization), None


def authenticate_host(
    db: Session, device_id: str, authorization: str | None,
    share_token: str = "",
) -> tuple[m.FarmDevice, m.FarmHostToken | None]:
    """Host Agent 鉴权。

    优先 `X-Share-Token`（一键采集，分享 token 即凭据）；否则走 `abht_`
    Host Token，兼容期可回退 device_token。返回 (device, host_token_row)。
    """
    if share_token:
        return authenticate_host_share(db, device_id, share_token)
    token = extract_bearer(authorization)
    device_id = (device_id or "").strip()
    if token.startswith(HOST_TOKEN_PREFIX):
        if not device_id:
            raise HTTPException(status_code=401, detail="invalid host token")
        row = (
            db.query(m.FarmHostToken)
            .filter(m.FarmHostToken.token_sha256 == hash_host_token(token))
            .first()
        )
        now = now_cn()
        if (
            not row
            or row.device_id != device_id
            or "host" not in (row.scope or "").split(",")
            or row.revoked_at is not None
            or not row.expires_at
            or row.expires_at <= now
        ):
            raise HTTPException(status_code=401, detail="invalid host token")
        device = db.get(m.FarmDevice, device_id)
        if not device or device.status != "active":
            raise HTTPException(status_code=401, detail="invalid host token")
        row.last_used_at = now
        db.commit()
        return device, row

    if not device_token_for_host_enabled():
        raise HTTPException(status_code=401, detail="invalid host token")
    return authenticate_device(db, device_id, authorization), None
