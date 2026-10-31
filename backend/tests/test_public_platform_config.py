"""公开品牌详情不得回传平台凭据；管理端在登录后仍可读取以便编辑。"""

import json
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

_DB = Path(tempfile.gettempdir()) / "answerbit_public_redact.db"
if _DB.exists():
    _DB.unlink()
os.environ["DATABASE_URL"] = f"sqlite:///{_DB}"

from fastapi.testclient import TestClient  # noqa: E402

from app.database import SessionLocal  # noqa: E402
from app.main import app  # noqa: E402
from app import models as m  # noqa: E402
from app.redact import merge_execution_config, public_platform_config  # noqa: E402

BRAND_ID = "brand-redact-1"
API_KEY = "sk-live-AUDIT-KEY-9f3a"
NESTED_KEY = "sk-nested-params-KEY-22"
OPENAI_KEY = "sk-openai-field-KEY-77"
STORAGE = "D:/data/states/SECRET-qwen-session.json"
COOKIE = "COOKIESECRET-abc"
REFRESH = "rt-SECRET-refresh"
CHAT_URL = "https://chat.deepseek.com"
ENDPOINT = "https://api.deepseek.com/v1/chat/completions"

SECRETS = (API_KEY, NESTED_KEY, OPENAI_KEY, STORAGE, COOKIE, REFRESH)


def _seed():
    db = SessionLocal()
    try:
        if db.get(m.Brand, BRAND_ID):
            return
        db.add(m.Team(id="team-redact", name="redact"))
        db.add(m.Brand(id=BRAND_ID, team_id="team-redact", brand_name="脱敏品牌", status=1))
        db.add(m.Platform(code="deepseek", name="DeepSeek", market_group="domestic", enabled=True, capabilities={}))
        db.add(m.Platform(code="kimi", name="Kimi", market_group="domestic", enabled=True, capabilities={}))
        db.add(m.BrandPlatformConfig(
            brand_id=BRAND_ID,
            platform_code="deepseek",
            enabled=True,
            frequency_count=2,
            frequency_unit="day",
            associated_prompt_count=4,
            execution_config={
                "endpoint": ENDPOINT,
                "model": "deepseek-chat",
                "chat_url": CHAT_URL,
                "headless": True,
                "profile_dir": "D:/profiles/qwen",
                "params": {"temperature": 0.7, "api_key": NESTED_KEY},
                "api_key": API_KEY,
                "openai_api_key": OPENAI_KEY,
                "storage_state": STORAGE,
                "cookies": [{"name": "sid", "value": COOKIE}],
                "refresh_token": REFRESH,
                "selectors": {"input": "textarea"},
            },
        ))
        db.add(m.BrandPlatformConfig(
            brand_id=BRAND_ID,
            platform_code="kimi",
            enabled=False,
            frequency_count=1,
            frequency_unit="hour",
            associated_prompt_count=0,
            execution_config={"model": "kimi", "endpoint": "https://api.moonshot.cn/v1/chat/completions"},
        ))
        db.add(m.Platform(code="qwen", name="千问", market_group="domestic", enabled=True, capabilities={}))
        db.add(m.BrandPlatformConfig(
            brand_id=BRAND_ID,
            platform_code="qwen",
            enabled=True,
            frequency_count=1,
            frequency_unit="day",
            execution_config={
                "endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                "model": "qwen-plus",
                "api_key": API_KEY,
                "storage_state": STORAGE,
                "params": {"temperature": 0.7, "api_key": NESTED_KEY, "refresh_token": REFRESH},
            },
        ))
        db.add(m.Prompt(
            id="prompt-redact-1",
            brand_id=BRAND_ID,
            group_id="",
            query_str="脱敏提问",
            platforms=["deepseek"],
        ))
        db.add(m.CollectShare(
            id="share-redact-1",
            brand_id=BRAND_ID,
            token="share-token-redact",
            prompt_ids=["prompt-redact-1"],
        ))
        db.commit()
    finally:
        db.close()


client = TestClient(app)
client.__enter__()
_seed()


def _blob(payload) -> str:
    return json.dumps(payload, ensure_ascii=False, default=str)


def _assert_no_secrets(payload):
    text = _blob(payload)
    for secret in SECRETS:
        assert secret not in text, secret


def test_public_brand_detail_redacts_secrets_and_keeps_flags():
    res = client.get(f"/api/brands/{BRAND_ID}")
    assert res.status_code == 200
    body = res.json()
    _assert_no_secrets(body)

    configs = {c["platform_code"]: c for c in body["platform_configs"]}
    deepseek = configs["deepseek"]
    assert deepseek["enabled"] is True
    assert deepseek["frequency_count"] == 2
    assert deepseek["associated_prompt_count"] == 4
    assert deepseek["api_key_set"] is True
    assert deepseek["storage_state_set"] is True
    ec = deepseek["execution_config"]
    assert ec["endpoint"] == ENDPOINT
    assert ec["model"] == "deepseek-chat"
    assert ec["chat_url"] == CHAT_URL
    assert ec["headless"] is True
    assert ec["profile_dir"] == "D:/profiles/qwen"
    assert ec["params"] == {"temperature": 0.7}
    assert ec["selectors"] == {"input": "textarea"}
    for forbidden in ("api_key", "openai_api_key", "storage_state", "cookies", "refresh_token"):
        assert forbidden not in ec

    kimi = configs["kimi"]
    assert kimi["api_key_set"] is False
    assert kimi["storage_state_set"] is False
    assert kimi["enabled"] is False
    assert kimi["execution_config"]["model"] == "kimi"
    assert kimi["frequency_unit"] == "hour"


def test_public_brand_list_and_meta_do_not_echo_secrets():
    brands = client.get("/api/brands")
    assert brands.status_code == 200
    _assert_no_secrets(brands.json())
    meta = client.get("/api/meta")
    assert meta.status_code == 200
    _assert_no_secrets(meta.json())


def test_public_collect_share_platforms_do_not_echo_secrets():
    res = client.get("/api/collect-share/share-token-redact/platforms", params={"fp": "fp-redact"})
    assert res.status_code == 200
    body = res.json()
    _assert_no_secrets(body)
    deepseek = next(p for p in body["platforms"] if p["code"] == "deepseek")
    assert deepseek["name"] == "DeepSeek"
    assert deepseek["chat_url"] == CHAT_URL
    assert "api_key" not in deepseek
    assert "storage_state" not in deepseek


def test_admin_platform_configs_require_auth_and_then_return_secrets():
    anon = client.get(f"/api/admin/brands/{BRAND_ID}/platform-configs")
    assert anon.status_code == 401
    _assert_no_secrets(anon.json())

    login = client.post("/api/admin/auth/login", json={"username": "admin", "password": "admin"})
    assert login.status_code == 200, login.text
    token = login.json()["token"]
    authed = client.get(
        f"/api/admin/brands/{BRAND_ID}/platform-configs",
        headers={"Authorization": f"Bearer {token}"},
    )
    assert authed.status_code == 200, authed.text
    configs = {c["platform_code"]: c for c in authed.json()["list"]}
    deepseek = configs["deepseek"]
    assert deepseek["execution_config"]["api_key"] == API_KEY
    assert deepseek["execution_config"]["storage_state"] == STORAGE
    assert deepseek["execution_config"]["cookies"][0]["value"] == COOKIE
    assert deepseek["api_key_set"] is True
    assert deepseek["storage_state_set"] is True
    assert deepseek["execution_config"]["endpoint"] == ENDPOINT


def test_blank_key_save_keeps_existing_secret_including_nested():
    login = client.post("/api/admin/auth/login", json={"username": "admin", "password": "admin"})
    token = login.json()["token"]
    headers = {"Authorization": f"Bearer {token}"}
    saved = client.patch(
        f"/api/admin/brands/{BRAND_ID}/platform-configs/qwen",
        headers=headers,
        json={
            "execution_config": {
                "endpoint": "https://dashscope.aliyuncs.com/compatible-mode/v1/chat/completions",
                "model": "qwen-plus",
                "api_key": "",
                "params": {"temperature": 0.2},
            }
        },
    )
    assert saved.status_code == 200, saved.text
    ec = saved.json()["execution_config"]
    assert ec["api_key"] == API_KEY
    assert ec["params"]["temperature"] == 0.2
    assert ec["params"]["api_key"] == NESTED_KEY
    assert ec["params"]["refresh_token"] == REFRESH
    assert ec["storage_state"] == STORAGE

    # 公开读回仍然看不到这些值，但标记还在
    public = client.get(f"/api/brands/{BRAND_ID}").json()
    _assert_no_secrets(public)
    qwen = next(c for c in public["platform_configs"] if c["platform_code"] == "qwen")
    assert qwen["api_key_set"] is True
    assert qwen["storage_state_set"] is True
    assert qwen["execution_config"]["params"] == {"temperature": 0.2}
    assert qwen["execution_config"]["model"] == "qwen-plus"

    rotated = "sk-rotated-NEW-1"
    replaced = client.patch(
        f"/api/admin/brands/{BRAND_ID}/platform-configs/qwen",
        headers=headers,
        json={"execution_config": {"api_key": rotated}},
    )
    assert replaced.status_code == 200, replaced.text
    assert replaced.json()["execution_config"]["api_key"] == rotated
    assert replaced.json()["execution_config"]["storage_state"] == STORAGE
    after = client.get(f"/api/brands/{BRAND_ID}").json()
    assert rotated not in _blob(after)
    qwen_after = next(c for c in after["platform_configs"] if c["platform_code"] == "qwen")
    assert qwen_after["api_key_set"] is True
    assert "api_key" not in qwen_after["execution_config"]


def test_merge_and_public_serializer_unit():
    merged = merge_execution_config(
        {"api_key": API_KEY, "params": {"temperature": 0.7, "refresh_token": REFRESH}, "model": "old"},
        {"api_key": "", "params": {"temperature": 0.1}, "model": "new"},
    )
    assert merged["api_key"] == API_KEY
    assert merged["model"] == "new"
    assert merged["params"]["temperature"] == 0.1
    assert merged["params"]["refresh_token"] == REFRESH

    replaced = merge_execution_config({"api_key": API_KEY}, {"api_key": "sk-replaced"})
    assert replaced["api_key"] == "sk-replaced"

    class _Col:
        def __init__(self, name):
            self.name = name

    class _Table:
        columns = [_Col("platform_code"), _Col("enabled"), _Col("execution_config")]

    class _Row:
        __table__ = _Table()
        platform_code = "deepseek"
        enabled = True
        execution_config = {"api_key": API_KEY, "model": "m", "storageState": STORAGE}

    safe = public_platform_config(_Row())
    assert safe["api_key_set"] is True
    assert safe["storage_state_set"] is True
    assert safe["execution_config"] == {"model": "m"}
    assert API_KEY not in _blob(safe)
    assert STORAGE not in _blob(safe)
