"""Host Token 回归测试。

覆盖：
- 后台生成 abht_ Host Token，库内只存 SHA-256；
- Host Token 可调用 host-commands / environment/check / job state；
- device_token 可调用共用 environment/check，即使兼容开关为 0；
- device_token 调 Host-only 的 host-commands / job state 在兼容开关为 0 时 401；
- Host Token 不能调用 Helper 的 share-events；
- 过期、吊销、设备停用后的两类令牌行为；
- last_used_at / 审计字段可查。

运行：python backend/scripts/test_farm_host_token.py
"""
from __future__ import annotations

import os
import sys
import tempfile
import uuid
from datetime import timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
BACKEND = ROOT / "backend"
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(BACKEND))

_TMP = tempfile.mkdtemp(prefix="farm_host_token_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'host_token.db').as_posix()}"

from fastapi.testclient import TestClient  # noqa: E402

from app import models as m  # noqa: E402
from app.database import SessionLocal  # noqa: E402
from app.farm_auth import hash_device_token, hash_host_token  # noqa: E402
from app.timeutil import now_cn  # noqa: E402

DEVICE_TOKEN = "abfh_host_token_device_0123456789"
ADMIN_TOKEN = "admin-host-token-test"


def _seed(db):
    brand = m.Brand(id="brand-host", brand_name="Host Token 测试品牌")
    platform = m.Platform(code="doubao", name="豆包", enabled=True)
    group = m.PromptGroup(id="group-host", brand_id=brand.id, title_name="测试")
    prompt = m.Prompt(id="prompt-host", brand_id=brand.id, group_id=group.id,
                      query_str="Host Token 测试提问", platforms=["doubao"])
    share = m.CollectShare(id="share-host", brand_id=brand.id,
                           token="share-host-token", prompt_ids=[prompt.id])
    batch = m.CollectShareBatch(
        id="batch-host", share_id=share.id, fingerprint="__unbound__",
        prompt_ids=[prompt.id], adapter="browser", status="assigned",
        prompt_results={}, platform_results={}, created_at=now_cn(),
    )
    device = m.FarmDevice(
        id="device-host", name="Host Token Device",
        token_sha256=hash_device_token(DEVICE_TOKEN), status="active",
        share_id=share.id, batch_id=batch.id, last_seen=now_cn(),
    )
    job = m.FarmJob(
        id="job-host", batch_id=batch.id, prompt_id=prompt.id,
        platform_code="doubao", device_id=device.id, state="start_requested",
        lease_until=now_cn() + timedelta(hours=2), created_at=now_cn(),
    )
    admin = m.AdminUser(id=9401, username="host-admin", password_hash="x",
                        is_super=True, enabled=True)
    db.add_all([brand, platform, group, prompt, share, batch, device, job, admin])
    db.commit()


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


def main() -> None:
    from app.main import app
    from app.routers import auth_admin

    auth_admin.TOKENS[ADMIN_TOKEN] = {
        "id": 9401, "exp": now_cn() + timedelta(hours=2)}

    with TestClient(app) as client:
        with SessionLocal() as db:
            _seed(db)

        # 1) 后台生成 Host Token（只返回一次明文）
        r = client.post("/api/admin/farm/devices/device-host/host-tokens",
                        json={"ttl_hours": 8}, headers=_auth(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        data = r.json()
        raw = data["token"]
        token_id = data["id"]
        assert raw.startswith("abht_"), data
        assert data["scope"] == "host"
        assert data["expires_at"], data

        with SessionLocal() as db:
            row = db.get(m.FarmHostToken, token_id)
            assert row is not None
            assert row.token_sha256 == hash_host_token(raw)
            assert raw not in (row.token_sha256 or "")

        # 2) Host Token 可调用三个 Host 接口
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(raw))
        assert r.status_code == 200 and r.json()["commands"], r.text

        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": True, "adb_online": True,
                              "apps": {"doubao": {"installed": True}}},
                        headers=_auth(raw))
        assert r.status_code == 200, r.text

        r = client.post("/api/farm/jobs/job-host/state",
                        json={"device_id": "device-host", "state": "running"},
                        headers=_auth(raw))
        assert r.status_code == 200, r.text

        r = client.get("/api/admin/farm/devices/device-host/host-tokens",
                       headers=_auth(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        rows = r.json()["list"]
        assert rows and rows[0]["last_used_at"], rows

        # 2b) 共用 environment/check：device_token 在兼容开关为 0 时也应 200
        os.environ["FARM_ALLOW_DEVICE_TOKEN_FOR_HOST"] = "0"
        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": True, "adb_online": True,
                              "apps": {"kimi": {"installed": True}}},
                        headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 200, r.text
        assert r.json()["checks"]["apps"]["kimi"]["installed"] is True, r.text

        # Host-only 接口不能因 Helper 兼容而放宽
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 401, r.text
        r = client.post("/api/farm/jobs/job-host/state",
                        json={"device_id": "device-host", "state": "running"},
                        headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 401, r.text

        # 3) Host Token 不能调用 Helper 接口
        r = client.post("/api/farm/share-events", json={
            "device_id": "device-host", "share_url": "https://www.doubao.com/thread/x",
            "idempotency_key": uuid.uuid4().hex,
        }, headers=_auth(raw))
        assert r.status_code == 401, r.text

        # 4) 过期
        with SessionLocal() as db:
            db.get(m.FarmHostToken, token_id).expires_at = (
                now_cn() - timedelta(minutes=1))
            db.commit()
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(raw))
        assert r.status_code == 401, r.text
        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": False}, headers=_auth(raw))
        assert r.status_code == 401, r.text
        # Host Token 过期不影响 Helper 自己的 device_token
        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": True}, headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 200, r.text

        # 5) 吊销
        r = client.post("/api/admin/farm/devices/device-host/host-tokens",
                        json={"ttl_hours": 1}, headers=_auth(ADMIN_TOKEN))
        raw2, id2 = r.json()["token"], r.json()["id"]
        r = client.delete(
            f"/api/admin/farm/devices/device-host/host-tokens/{id2}",
            headers=_auth(ADMIN_TOKEN))
        assert r.status_code == 200, r.text
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(raw2))
        assert r.status_code == 401, r.text
        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": True}, headers=_auth(raw2))
        assert r.status_code == 401, r.text

        # 6) 设备停用
        r = client.post("/api/admin/farm/devices/device-host/host-tokens",
                        json={"ttl_hours": 1}, headers=_auth(ADMIN_TOKEN))
        raw3 = r.json()["token"]
        with SessionLocal() as db:
            db.get(m.FarmDevice, "device-host").status = "disabled"
            db.commit()
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(raw3))
        assert r.status_code == 401, r.text
        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": True}, headers=_auth(raw3))
        assert r.status_code == 401, r.text
        r = client.post("/api/farm/devices/device-host/environment/check",
                        json={"host_online": True}, headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 401, r.text
        with SessionLocal() as db:
            db.get(m.FarmDevice, "device-host").status = "active"
            db.commit()

        # 7) 兼容开关
        os.environ["FARM_ALLOW_DEVICE_TOKEN_FOR_HOST"] = "0"
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 401, r.text
        os.environ["FARM_ALLOW_DEVICE_TOKEN_FOR_HOST"] = "1"
        r = client.get("/api/farm/devices/device-host/host-commands",
                       headers=_auth(DEVICE_TOKEN))
        assert r.status_code == 200, r.text

    print("farm host token: OK")


if __name__ == "__main__":
    main()
