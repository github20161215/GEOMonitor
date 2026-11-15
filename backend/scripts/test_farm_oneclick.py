"""回归：Helper 安卓采集一键化后端链路。

覆盖：
- 创建分享自动生成 FarmJob（平台一致性过滤）；
- 5 分钟一次性绑定码 / 兑换 / 重复使用失败；
- assignments 只返回本设备 share/batch 的任务；
- 环境检查状态归一；
- 开始采集 -> Host 指令 -> 状态回传；
- collect 页面 android/status 与二维码接口。
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

_TMP = tempfile.mkdtemp(prefix="farm_oneclick_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'farm.db').as_posix()}"
# 本测试仍用 device_token 模拟 Host；生产默认关闭该兼容分支
os.environ["FARM_ALLOW_DEVICE_TOKEN_FOR_HOST"] = "1"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.farm_service import (  # noqa: E402
    assignments_payload,
    auto_start_ready_job,
    environment_status,
    ensure_farm_jobs_for_batch,
    create_enrollment_code,
    redeem_enrollment_code,
)
from app.routers import collect_share  # noqa: E402
from app.timeutil import now_cn  # noqa: E402


def _seed(db):
    brand = m.Brand(id="brand-oneclick", brand_name="一键化测试品牌")
    prompts = [
        m.Prompt(id="p-one-1", brand_id=brand.id, query_str="VMware 国产化替代厂商有哪些？",
                 platforms=["deepseek", "doubao", "kimi"]),
        m.Prompt(id="p-one-2", brand_id=brand.id, query_str="园区网主流厂商有哪些？",
                 platforms=["deepseek"]),
    ]
    db.add_all([
        brand,
        m.Platform(code="deepseek", name="DeepSeek", enabled=True),
        m.Platform(code="doubao", name="豆包", enabled=True),
        m.Platform(code="kimi", name="Kimi", enabled=True),
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="deepseek",
                              enabled=True, execution_config={"chat_url": "https://chat.deepseek.com/"}),
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="doubao",
                              enabled=False, execution_config={}),
        m.BrandPlatformConfig(brand_id=brand.id, platform_code="kimi",
                              enabled=True, execution_config={"chat_url": "https://kimi.com/"}),
        *prompts,
    ])
    db.commit()
    return brand, prompts


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    brand, prompts = _seed(db)
    payload = collect_share.ShareCreateBody(
        prompt_ids=[p.id for p in prompts], note="一键化测试")
    with patch.object(collect_share, "get_current_admin", return_value=None):
        created = collect_share.create_share(payload, db)
    share_id = created["id"]
    share = db.get(m.CollectShare, share_id)
    batch = (db.query(m.CollectShareBatch)
             .filter(m.CollectShareBatch.share_id == share_id)
             .order_by(m.CollectShareBatch.created_at.asc()).first())
    assert share and batch, (share, batch)
    jobs = db.query(m.FarmJob).filter(m.FarmJob.batch_id == batch.id).all()
    keys = {(j.prompt_id, j.platform_code) for j in jobs}
    assert keys == {
        ("p-one-1", "deepseek"), ("p-one-1", "kimi"),
        ("p-one-2", "deepseek"),
    }, (keys, "doubao 品牌停用、kimi 启用，应按有效平台生成")

    # 平台停用后再次 ensure 不新增；assignments 会剔除并标记失败
    kimi = db.get(m.Platform, "kimi")
    kimi.enabled = False
    db.commit()
    before = db.query(m.FarmJob).count()
    ensure_farm_jobs_for_batch(db, batch, share)
    assert db.query(m.FarmJob).count() == before

    # 绑定码：5 分钟一次性；重复兑换失败
    code, row = create_enrollment_code(db, share, batch, created_by="test")
    assert row.code_hash and code not in row.code_hash
    result, reason = redeem_enrollment_code(
        db, code,
        {"device_name": "HONOR BSN-AN00", "android_version": "16",
         "model": "BSN-AN00", "helper_version": "0.1.0"})
    assert reason == "ok", reason
    device = result["device"]
    assert device.share_id == share.id and device.batch_id == batch.id
    assert result["device_token"].startswith("abfh_")
    again, reason = redeem_enrollment_code(db, code, {})
    assert again is None and reason == "code_already_used", reason

    # 过期码
    code2, row2 = create_enrollment_code(db, share, batch, created_by="test")
    row2.expires_at = now_cn() - timedelta(minutes=1)
    db.commit()
    expired, reason = redeem_enrollment_code(db, code2, {})
    assert expired is None and reason == "enrollment_code_expired", reason

    # assignments：只返回本设备；kimi 平台停用被剔除
    data = assignments_payload(db, device, base_url="https://geo.zs-sy.com")
    assert data["batch_progress"]["total"] == 3, data
    platforms = {a["platform_code"] for a in data["assignments"]}
    assert platforms == {"deepseek"}, data["assignments"]
    assert all(a["query_str"] for a in data["assignments"]), data
    assert all(a["collect_url"].endswith(f"token={share.token}")
               for a in data["assignments"]), data
    assert any(j.state == "failed" and j.error_code == "platform_disabled"
               for j in jobs), [j.state for j in jobs]

    # 环境状态归一
    assert environment_status({})["status"] == "CHECKING_ENV"
    assert environment_status({"host_online": False})["status"] == "HOST_OFFLINE"
    assert environment_status({"adb_online": False})["status"] == "ADB_DISCONNECTED"
    assert environment_status({"appium_running": False})["status"] == "APPIUM_UNAVAILABLE"
    assert environment_status({
        "host_online": True, "adb_online": True, "appium_running": True,
        "ui2_driver": "4.2.9", "appium_settings": True, "ui2_server": True,
        "session_ok": True,
    }, "deepseek")["status"] == "NEEDS_USER_ACTION"
    ready_env = {
        "host_online": True, "adb_online": True, "appium_running": True,
        "ui2_driver": "4.2.9", "appium_settings": True, "ui2_server": True,
        "session_ok": True,
        "apps": {"deepseek": {"installed": True, "version_ok": True,
                              "logged_in": True}},
    }
    assert environment_status(ready_env, "deepseek")["status"] == "READY"
    assert environment_status({
        **ready_env, "apps": {"deepseek": {"installed": False}}},
        "deepseek")["status"] == "APP_MISSING"
    assert environment_status({
        **ready_env, "apps": {"deepseek": {"installed": True,
                                           "logged_in": False}}},
        "deepseek")["status"] == "NEEDS_LOGIN"

    # 让服务层创建的测试设备退出，HTTP 端到端重新扫码领取同一批任务
    device.status = "disabled"
    db.query(m.FarmJob).filter(m.FarmJob.batch_id == batch.id).update(
        {"device_id": None, "lease_until": None}, synchronize_session=False)
    db.commit()

    # HTTP 端到端：collect 页 status / 二维码 / enroll / assignments /
    # environment / start / host-commands / state / job status
    from app.main import app
    with TestClient(app) as client:
        page = client.get("/app/collect.html?token=demo")
        assert page.status_code == 200 and "安卓 App 采集" in page.text
        enroll_page = client.get("/app/helper-enroll?code=demo")
        assert enroll_page.status_code == 200
        assert "answerbit://enroll" in enroll_page.text

        token = share.token
        st = client.get(f"/api/collect-share/{token}/android/status")
        assert st.status_code == 200, st.text
        assert st.json()["status"] in ("WAITING_ENROLLMENT", "ENROLLED"), st.text

        qr = client.post(f"/api/collect-share/{token}/android/enrollment-code")
        assert qr.status_code == 200, qr.text
        qr_data = qr.json()
        assert qr_data["qr_png"].startswith("data:image/png;base64,"), qr_data
        assert "/app/helper-enroll?code=" in qr_data["enrollment_url"], qr_data

        # 从 enrollment_url 取 code，兑换
        code3 = qr_data["enrollment_url"].split("code=", 1)[1]
        enroll = client.post("/api/farm/enroll", json={
            "enrollment_code": code3,
            "device_name": "HONOR BSN-AN00",
            "android_version": "16",
            "helper_version": "0.1.0",
            "model": "BSN-AN00",
        })
        assert enroll.status_code == 200, enroll.text
        enrolled = enroll.json()
        dev_id = enrolled["device_id"]
        dev_token = enrolled["device_token"]
        headers = {"Authorization": f"Bearer {dev_token}"}

        asg = client.get(f"/api/farm/devices/{dev_id}/assignments", headers=headers)
        assert asg.status_code == 200, asg.text
        body = asg.json()
        assert body["assignments"], body
        job_id = body["assignments"][0]["job_id"]

        env = client.post(f"/api/farm/devices/{dev_id}/environment/check",
                          headers=headers, json=ready_env)
        assert env.status_code == 200 and env.json()["status"] == "READY", env.text

        started = client.post(f"/api/farm/jobs/{job_id}/start",
                              headers=headers, json={"device_id": dev_id})
        assert started.status_code == 200, started.text
        assert started.json()["state"] == "start_requested", started.text

        cmds = client.get(f"/api/farm/devices/{dev_id}/host-commands",
                          headers=headers)
        assert cmds.status_code == 200, cmds.text
        cmd = cmds.json()["commands"][0]
        assert cmd["job_id"] == job_id and cmd["app_package"], cmd
        assert cmd["query_str"], cmd

        running = client.post(f"/api/farm/jobs/{job_id}/state",
                              headers=headers, json={
                                  "device_id": dev_id, "state": "running"})
        assert running.status_code == 200, running.text
        status = client.get(f"/api/farm/jobs/{job_id}/status",
                            headers=headers, params={"device_id": dev_id})
        assert status.status_code == 200, status.text
        assert status.json()["state"] == "running", status.text
        assert status.json()["batch_progress"]["total"] == 3, status.text

        st2 = client.get(f"/api/collect-share/{token}/android/status")
        assert st2.status_code == 200, st2.text
        assert st2.json()["device"]["device_id"] == dev_id, st2.text
        assert st2.json()["batch"]["progress"]["total"] == 3, st2.text
        summary = st2.json()["batch"]["summary"]
        assert summary["total"] == 3, summary
        assert {"success", "failed", "skipped", "pending", "finished"} <= set(summary), summary

    # 僵尸 running：旧 Host 退出后租约过期，新设备环境就绪时应接管并重新启动，
    # 不能因为 start_requested/running 状态永远卡住。
    db.expire_all()
    dev = db.get(m.FarmDevice, dev_id)
    dev.environment = dict(ready_env)
    dev.environment_at = now_cn()
    target = db.get(m.FarmJob, job_id)
    target.state = "running"
    target.device_id = device.id          # 已经退出的旧设备
    target.lease_until = now_cn() - timedelta(minutes=1)
    target.start_requested_at = now_cn() - timedelta(minutes=20)
    db.query(m.FarmJob).filter(
        m.FarmJob.batch_id == batch.id, m.FarmJob.id != job_id
    ).update({"state": "failed"}, synchronize_session=False)
    db.commit()
    taken = auto_start_ready_job(db, dev)
    assert taken and taken.id == job_id, (taken, target.state, target.lease_until)
    assert taken.device_id == dev.id and taken.state == "start_requested", taken.state

    # 重新扫码 = 换机/重绑：旧设备立即失效，未完成任务释放，
    # 新设备不用等旧租约 15 分钟自然过期。
    code4, _ = create_enrollment_code(db, share, batch, created_by="test")
    result4, reason4 = redeem_enrollment_code(
        db, code4, {"device_name": "新采集手机"})
    assert reason4 == "ok", reason4
    db.expire_all()
    assert db.get(m.FarmDevice, dev.id).status == "replaced"
    released = db.get(m.FarmJob, job_id)
    assert released.device_id is None, released.device_id
    assert released.state == "assigned", released.state

    # 删除分配采集分享：安卓链路的设备/任务/绑定码/分享事件必须先清理，
    # 否则生产 MySQL 外键会拒绝删除。
    batch_id_value = batch.id
    collect_share.delete_share(share_id, brand_id=brand.id, db=db)
    db.expire_all()
    assert db.get(m.CollectShare, share_id) is None
    assert db.query(m.CollectShareBatch).filter_by(
        share_id=share_id).count() == 0
    assert db.query(m.FarmJob).filter_by(
        batch_id=batch_id_value).count() == 0
    assert db.query(m.FarmDevice).filter_by(share_id=share_id).count() == 0
    assert db.query(m.FarmEnrollmentCode).filter_by(
        share_id=share_id).count() == 0

    db.close()
    print("farm oneclick: OK")


if __name__ == "__main__":
    main()
