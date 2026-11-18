"""Farm / Android Helper 最小接口。

- GET  /api/farm/devices/{device_id}/active-job
- POST /api/farm/share-events
- POST /api/farm/devices/{device_id}/helper-heartbeat

鉴权：Authorization: Bearer <device_token>，服务端只存令牌 SHA-256。
"""
from __future__ import annotations

import logging

from fastapi import APIRouter, Depends, Header, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel
from sqlalchemy.orm import Session

from .. import models as m
from ..database import get_db
from ..farm_auth import (
    authenticate_device,
    authenticate_device_or_host,
    authenticate_host,
)
from ..farm_service import (
    active_job_payload,
    assignments_payload,
    auto_start_ready_job,
    environment_payload,
    get_active_job,
    handle_share_event,
    host_commands_payload,
    job_status_payload,
    persist_direct_result,
    redeem_enrollment_code,
    start_farm_job,
    update_device_environment,
    update_farm_job_state,
)
from ..timeutil import now_cn

router = APIRouter(prefix="/api/farm", tags=["farm"])
log = logging.getLogger("farm")


class EnrollBody(BaseModel):
    enrollment_code: str
    device_name: str = ""
    android_version: str = ""
    helper_version: str = ""
    app_versions: dict = {}
    model: str = ""
    adb_serial: str = ""
    network_group: str = ""


class EnvironmentCheckBody(BaseModel):
    host_online: bool | None = None
    adb_online: bool | None = None
    appium_running: bool | None = None
    ui2_driver: str | bool | None = None
    appium_settings: bool | None = None
    ui2_server: bool | None = None
    session_ok: bool | None = None
    ime: str = ""
    platform_enabled: bool | None = None
    apps: dict = {}
    battery: int | None = None
    screen_on: bool | None = None
    adb_serial: str = ""
    log: str = ""


class DeviceActionBody(BaseModel):
    device_id: str


class JobStateBody(BaseModel):
    device_id: str
    state: str
    error_code: str = ""
    error_message: str = ""


class DirectResultBody(BaseModel):
    device_id: str
    answer_text: str = ""
    citations: list = []
    screenshot_b64: str = ""
    complete: bool = True
    source: str = "android_direct"


def _server_base(request: Request) -> str:
    return str(request.base_url).rstrip("/")


@router.post("/enroll")
def enroll(payload: EnrollBody, request: Request, db: Session = Depends(get_db)):
    """Helper 扫码兑换：创建设备、返回一次性 device_token 和服务器地址。"""
    result, reason = redeem_enrollment_code(
        db, payload.enrollment_code,
        {
            "device_name": payload.device_name,
            "android_version": payload.android_version,
            "model": payload.model,
            "adb_serial": payload.adb_serial,
            "network_group": payload.network_group,
            "app_versions": payload.app_versions,
        },
        helper_version=payload.helper_version,
    )
    if not result:
        status = 410 if reason in ("enrollment_code_expired",
                                   "code_already_used") else 400
        messages = {
            "slot_mismatch": "绑定码不属于这台手机，请在目标手机上重新扫码",
            "device_limit_reached": "本分享绑定的手机数已达上限，请联系管理员",
            "code_already_used": "绑定码已被使用，请重新生成二维码",
            "enrollment_code_expired": "绑定码已过期，请重新生成二维码",
            "share_or_batch_missing": "分享或批次不存在，请重新生成二维码",
            "batch_owned_by_other_device": "该批次已被另一台手机占用，请重新生成二维码",
        }
        return JSONResponse(status_code=status, content={
            "detail": reason, "message": messages.get(reason, reason),
        })
    device = result["device"]
    return {
        "ok": True,
        "server_base_url": _server_base(request),
        "device_id": device.id,
        "device_token": result["device_token"],
        "share_id": result["share"].id,
        "batch_id": result["batch"].id,
        "brand_id": result["share"].brand_id,
        "device_name": device.name,
    }


class ShareEventBody(BaseModel):
    device_id: str
    job_id: str = ""
    share_url: str
    source: str = "clipboard"
    captured_at: str = ""
    idempotency_key: str
    helper_version: str = ""
    canary_hash: str = ""
    # 可选：无 job 的 orphan 事件用 URL 推断平台；有 job 时以 job 为准
    platform_code: str = ""


class HeartbeatBody(BaseModel):
    helper_version: str = ""
    battery: int | None = None
    screen_on: bool | None = None
    trigger: str = ""
    captured_at: str = ""


@router.get("/devices/{device_id}/active-job")
def active_job(
    device_id: str,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
):
    device = authenticate_device(db, device_id, authorization)
    job = get_active_job(db, device.id)
    if not job:
        return Response(status_code=204)
    return active_job_payload(job, db=db, device=device)


@router.post("/share-events")
def share_event(
    payload: ShareEventBody,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
):
    device = authenticate_device(db, payload.device_id, authorization)
    result = handle_share_event(
        db,
        device,
        job_id=payload.job_id,
        share_url=payload.share_url,
        source=payload.source,
        captured_at=payload.captured_at,
        idempotency_key=payload.idempotency_key,
        helper_version=payload.helper_version,
        canary_hash=payload.canary_hash,
        platform_code=payload.platform_code,
    )
    http_status = int(result.pop("_http_status", 200))
    log.info("farm share response device=%s http=%s status=%s reason=%s event=%s",
             device.id, http_status, result.get("status"),
             result.get("reason"), result.get("event_id"))
    return JSONResponse(status_code=http_status, content=result)


@router.post("/devices/{device_id}/helper-heartbeat")
def helper_heartbeat(
    device_id: str,
    payload: HeartbeatBody,
    authorization: str = Header(default=""),
    db: Session = Depends(get_db),
):
    device = authenticate_device(db, device_id, authorization)
    device.helper_version = (payload.helper_version or device.helper_version or "")[:32]
    device.last_seen = now_cn()
    device.status = "active"
    db.commit()
    log.info("farm heartbeat device=%s trigger=%s battery=%s",
             device.id, (payload.trigger or "")[:32], payload.battery)
    return {
        "ok": True,
        "device_id": device.id,
        "server_time": now_cn().replace(tzinfo=None).isoformat(),
        "trigger": (payload.trigger or "")[:32],
    }


@router.get("/devices/{device_id}/assignments")
def assignments(device_id: str, request: Request,
                authorization: str = Header(default=""),
                db: Session = Depends(get_db)):
    """只返回绑定到当前设备 share/batch 的任务，含 query/平台/批次进度。"""
    device = authenticate_device(db, device_id, authorization)
    device.last_seen = now_cn()
    db.commit()
    data = assignments_payload(db, device, base_url=_server_base(request))
    platform_code = (data["assignments"][0]["platform_code"]
                     if data.get("assignments") else "")
    data["device"] = environment_payload(device, platform_code=platform_code)
    return data


@router.get("/devices/{device_id}/environment")
def get_environment(device_id: str, platform_code: str = "",
                    authorization: str = Header(default=""),
                    db: Session = Depends(get_db)):
    device = authenticate_device(db, device_id, authorization)
    return environment_payload(device, platform_code=platform_code)


@router.post("/devices/{device_id}/environment/check")
def check_environment(device_id: str, payload: EnvironmentCheckBody,
                      authorization: str = Header(default=""),
                      x_share_token: str = Header(default="",
                                                  alias="X-Share-Token"),
                      db: Session = Depends(get_db)):
    """Helper 或 Host 上报环境检查；apps 字段按平台合并。

    接受三种凭据：
    - `X-Share-Token` → 分享 token（一键采集）；
    - `abht_` → authenticate_host；
    - `abfh_` / device_token → authenticate_device（不依赖兼容开关）。
    """
    device, _host = authenticate_device_or_host(
        db, device_id, authorization, share_token=x_share_token)
    patch = payload.model_dump(exclude_none=True)
    update_device_environment(db, device, patch)
    # 一键采集：Host 上报环境就绪后自动开始下一个任务；
    # Helper 自己上报不触发，避免手机端还没准备好就开始跑。
    if x_share_token or _host is not None:
        auto_start_ready_job(db, device)
    return environment_payload(device)


@router.post("/jobs/{job_id}/start")
def start_job(job_id: str, payload: DeviceActionBody,
              authorization: str = Header(default=""),
              db: Session = Depends(get_db)):
    device = authenticate_device(db, payload.device_id, authorization)
    job, reason = start_farm_job(db, device, job_id)
    if not job:
        status = 409 if reason in (
            "platform_disabled", "lease_expired", "job_finished") else 400
        return JSONResponse(status_code=status, content={
            "detail": reason, "status": reason,
        })
    return {"ok": True, "job_id": job.id, "state": job.state,
            "status": "start_requested"}


@router.get("/jobs/{job_id}/status")
def job_status(job_id: str, device_id: str,
               authorization: str = Header(default=""),
               db: Session = Depends(get_db)):
    device = authenticate_device(db, device_id, authorization)
    data = job_status_payload(db, device, job_id)
    if not data:
        return JSONResponse(status_code=404, content={"detail": "job_not_found"})
    return data


@router.post("/jobs/{job_id}/state")
def set_job_state(job_id: str, payload: JobStateBody,
                  authorization: str = Header(default=""),
                  x_share_token: str = Header(default="",
                                              alias="X-Share-Token"),
                  db: Session = Depends(get_db)):
    """Host 回报 running/failed/captcha/needs_login 等状态（Host-only）。"""
    device, _host = authenticate_host(
        db, payload.device_id, authorization, share_token=x_share_token)
    job, reason = update_farm_job_state(
        db, device, job_id, payload.state,
        error_code=payload.error_code, error_message=payload.error_message)
    if not job:
        return JSONResponse(status_code=400, content={"detail": reason})
    return {"ok": True, "job_id": job.id, "state": job.state}


@router.post("/jobs/{job_id}/direct-result")
def direct_result(job_id: str, payload: DirectResultBody,
                  authorization: str = Header(default=""),
                  x_share_token: str = Header(default="",
                                              alias="X-Share-Token"),
                  db: Session = Depends(get_db)):
    """无分享入口时，Host 直接回传正文、可见信源和屏幕截图。"""
    device, _host = authenticate_host(
        db, payload.device_id, authorization, share_token=x_share_token)
    result, reason = persist_direct_result(
        db, device, job_id,
        answer_text=payload.answer_text,
        citations=payload.citations,
        screenshot_b64=payload.screenshot_b64,
        complete=payload.complete,
        source=payload.source,
    )
    if not result:
        status = 409 if reason == "job_finished" else 400
        return JSONResponse(
            status_code=status,
            content={"detail": reason, "status": reason},
        )
    return {"ok": True, "job_id": job_id, **result}


@router.get("/devices/{device_id}/host-commands")
def host_commands(device_id: str, authorization: str = Header(default=""),
                  x_share_token: str = Header(default="",
                                              alias="X-Share-Token"),
                  db: Session = Depends(get_db)):
    """Host 轮询 start_requested 任务；返回平台 App 包名/超时/分享目标。"""
    device, _host = authenticate_host(
        db, device_id, authorization, share_token=x_share_token)
    return host_commands_payload(db, device)
