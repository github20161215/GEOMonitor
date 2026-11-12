"""Farm / Android Helper 设备令牌鉴权。

- provisioning 生成随机令牌，数据库只存 SHA-256；
- Helper 每个请求带 `Authorization: Bearer <device_token>`；
- 校验令牌与路径/请求体中的 device_id 一致；错误统一 401。
"""
from __future__ import annotations

import hashlib
import secrets

from fastapi import HTTPException
from sqlalchemy.orm import Session

from . import models as m

TOKEN_PREFIX = "abfh_"


def hash_device_token(token: str) -> str:
    return hashlib.sha256((token or "").encode("utf-8")).hexdigest()


def generate_device_token() -> str:
    """生成设备令牌；只在 provisioning 时输出一次。"""
    return TOKEN_PREFIX + secrets.token_urlsafe(32)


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
