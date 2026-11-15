"""回归：分享 token 直接作为 Host 凭据 + 扫码后自动开始采集。

覆盖：
- 有效分享 token 可以调 host-commands / environment/check；
- Host 上报环境 READY 后自动把下一个 job 置为 start_requested；
- 分享 token 与设备绑定分享不一致 → 401；
- 停用设备 → 401；
- 没有凭据 → 401；
- 分享 token 不能调 Helper 的 assignments 接口。
"""
from __future__ import annotations

import os
import sys
import tempfile
from datetime import timedelta
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="farm_share_host_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'farm.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

DEVICE_ID = "dev-share-host"
SHARE_TOKEN = "share-host-token"
OTHER_TOKEN = "share-other-token"
JOB_ID = "fj-share-host"


def _seed(db):
    now = now_cn()
    brand = m.Brand(id="brand-share-host", brand_name="分享鉴权测试品牌")
    prompt = m.Prompt(
        id="p-share-host", brand_id=brand.id,
        query_str="VMware 国产化替代厂商有哪些？", platforms=["deepseek"])
    platform = m.Platform(code="deepseek", name="DeepSeek", enabled=True)
    share = m.CollectShare(
        id="cs-share-host", token=SHARE_TOKEN, brand_id=brand.id,
        prompt_ids=[prompt.id], note="分享 token Host 鉴权测试")
    other = m.CollectShare(
        id="cs-share-other", token=OTHER_TOKEN, brand_id=brand.id,
        prompt_ids=[], note="另一个分享")
    batch = m.CollectShareBatch(
        id="csb-share-host", share_id=share.id, fingerprint="fp-share-host",
        prompt_ids=[prompt.id], adapter="browser", status="assigned",
        prompt_results={}, log=[], created_at=now)
    device = m.FarmDevice(
        id=DEVICE_ID, name="HONOR 测试机",
        token_sha256="0" * 64, status="active",
        share_id=share.id, batch_id=batch.id,
        created_at=now, updated_at=now)
    job = m.FarmJob(
        id=JOB_ID, batch_id=batch.id, prompt_id=prompt.id,
        platform_code="deepseek", state="assigned",
        lease_until=now + timedelta(hours=1), created_at=now)
    db.add_all([brand, prompt, platform, share, other, batch, device, job])
    db.commit()
    return share, other, device, job


READY_ENV = {
    "host_online": True, "adb_online": True, "appium_running": True,
    "ui2_driver": "4.2.9", "appium_settings": True, "ui2_server": True,
    "session_ok": True,
    "apps": {"deepseek": {"installed": True, "version_ok": True}},
    "adb_serial": "SER123",
}


def main() -> None:
    Base.metadata.create_all(engine)
    db = SessionLocal()
    share, other, device, job = _seed(db)

    from app.main import app
    with TestClient(app) as client:
        def host_commands(share_token: str = "", authorization: str = ""):
            headers = {}
            if share_token:
                headers["X-Share-Token"] = share_token
            if authorization:
                headers["Authorization"] = authorization
            return client.get(
                f"/api/farm/devices/{device.id}/host-commands", headers=headers)

        # 有效分享 token
        ok = host_commands(SHARE_TOKEN)
        assert ok.status_code == 200, ok.text
        assert ok.json()["commands"] == [], ok.text

        # 没有凭据 / 错误分享 / 别的分享
        assert host_commands().status_code == 401
        assert host_commands("wrong-token").status_code == 401
        assert host_commands(OTHER_TOKEN).status_code == 401

        # Host 上报 READY → 自动开始下一个 job
        env = client.post(
            f"/api/farm/devices/{device.id}/environment/check",
            headers={"X-Share-Token": SHARE_TOKEN},
            json=READY_ENV)
        assert env.status_code == 200, env.text
        db.expire_all()
        started = db.get(m.FarmJob, JOB_ID)
        assert started.state == "start_requested", started.state
        assert started.device_id == device.id, started.device_id

        # 再轮询 host-commands 就能拿到执行指令
        cmds = host_commands(SHARE_TOKEN)
        assert cmds.status_code == 200, cmds.text
        commands = cmds.json()["commands"]
        assert len(commands) == 1, commands
        assert commands[0]["job_id"] == JOB_ID, commands
        assert commands[0]["query_str"], commands

        # 分享 token 不能调 Helper 接口
        assignments = client.get(
            f"/api/farm/devices/{device.id}/assignments",
            headers={"X-Share-Token": SHARE_TOKEN})
        assert assignments.status_code == 401, assignments.text

        # 设备停用后分享 token 立即失效
        device.status = "disabled"
        db.commit()
        assert host_commands(SHARE_TOKEN).status_code == 401

    db.close()
    print("farm share host auth: OK")


if __name__ == "__main__":
    main()
