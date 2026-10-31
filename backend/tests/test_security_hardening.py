"""CORS 白名单与管理员口令硬化。不连接 MySQL。"""

from __future__ import annotations

import hashlib
from pathlib import Path

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.config import DEFAULT_CORS_ORIGINS, cors_middleware_kwargs, cors_origins, is_dev_mode
from app.routers.auth_admin import (
    TOKENS,
    LoginBody,
    ensure_super_admin,
    hash_password,
    login,
    verify_password,
)
from app import models as m


_DEV_KEYS = ("DEBUG", "GEO_DEBUG", "GEO_ENV", "APP_ENV")


@pytest.fixture(autouse=True)
def _production_env(monkeypatch):
    for key in _DEV_KEYS:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.delenv("GEO_CORS_ORIGINS", raising=False)
    TOKENS.clear()
    yield
    TOKENS.clear()


@pytest.fixture()
def db():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    m.AdminUser.__table__.create(engine)
    m.AuditLog.__table__.create(engine)
    session = sessionmaker(bind=engine, autoflush=False, autocommit=False)()
    try:
        yield session
    finally:
        session.close()


def _legacy(pw: str) -> str:
    return hashlib.sha256(f"answerbit:{pw}".encode("utf-8")).hexdigest()


def _user(db, *, username="admin", password_hash, enabled=True, admin_id=1, is_super=True):
    row = m.AdminUser(
        id=admin_id,
        username=username,
        password_hash=password_hash,
        is_super=is_super,
        perms=[],
        enabled=enabled,
        remark="",
    )
    db.add(row)
    db.commit()
    return row


def _printed_password(text: str) -> str:
    mark = "INITIAL_ADMIN_PASSWORD="
    assert mark in text
    return text.split(mark, 1)[1].split()[0]


def _client_for_current_cors():
    app = FastAPI()
    app.add_middleware(CORSMiddleware, **cors_middleware_kwargs())

    @app.get("/ping")
    def ping():
        return {"ok": True}

    return TestClient(app)


def test_default_cors_allowlist_includes_prod_and_local_readme_origins():
    origins = cors_origins()
    assert origins == DEFAULT_CORS_ORIGINS
    assert "https://geo.zs-sy.com" in origins
    assert "http://127.0.0.1:8088" in origins
    assert "http://localhost:8088" in origins
    kwargs = cors_middleware_kwargs()
    assert kwargs["allow_credentials"] is True
    assert "*" not in kwargs["allow_origins"]
    assert "allow_origin_regex" not in kwargs


def test_wildcard_env_never_pairs_with_credentials(monkeypatch):
    monkeypatch.setenv("GEO_CORS_ORIGINS", " * ")
    kwargs = cors_middleware_kwargs()
    assert kwargs["allow_credentials"] is True
    assert "*" not in kwargs["allow_origins"]
    assert kwargs["allow_origins"] == DEFAULT_CORS_ORIGINS


def test_custom_allowlist_drops_wildcard_entries(monkeypatch):
    monkeypatch.setenv("GEO_CORS_ORIGINS", "https://a.example, *, https://*.evil.test, https://b.example/")
    assert cors_origins() == ["https://a.example", "https://b.example"]


def test_cors_reflects_allowlist_and_not_arbitrary_origins():
    client = _client_for_current_cors()
    allowed = client.get("/ping", headers={"Origin": "https://geo.zs-sy.com"})
    assert allowed.headers["access-control-allow-origin"] == "https://geo.zs-sy.com"
    assert allowed.headers["access-control-allow-credentials"] == "true"

    local_admin = client.get("/ping", headers={"Origin": "http://127.0.0.1:8088"})
    assert local_admin.headers["access-control-allow-origin"] == "http://127.0.0.1:8088"
    local_app = client.get("/ping", headers={"Origin": "http://localhost:8088"})
    assert local_app.headers["access-control-allow-origin"] == "http://localhost:8088"

    evil = client.get("/ping", headers={"Origin": "http://evil.test"})
    assert evil.status_code == 200
    assert evil.headers.get("access-control-allow-origin") is None

    preflight = client.options(
        "/ping",
        headers={"Origin": "http://evil.test", "Access-Control-Request-Method": "GET"},
    )
    assert preflight.headers.get("access-control-allow-origin") is None


def test_main_wires_allowlist_helper():
    text = (Path(__file__).resolve().parents[1] / "app" / "main.py").read_text(encoding="utf-8")
    assert 'allow_origins=["*"]' not in text
    assert "allow_origins=['*']" not in text
    assert "cors_middleware_kwargs()" in text


def test_is_dev_mode_requires_explicit_flag(monkeypatch):
    assert is_dev_mode() is False
    monkeypatch.setenv("DEBUG", "1")
    assert is_dev_mode() is True
    monkeypatch.setenv("DEBUG", "0")
    monkeypatch.setenv("GEO_ENV", "dev")
    assert is_dev_mode() is True
    monkeypatch.setenv("GEO_ENV", "production")
    monkeypatch.setenv("APP_ENV", "development")
    assert is_dev_mode() is False


def test_bcrypt_replaces_static_sha256_and_legacy_still_verifies():
    legacy = _legacy("hunter2")
    assert verify_password("hunter2", legacy)
    assert not verify_password("nope", legacy)
    assert verify_password("hunter2", legacy.upper())
    fresh = hash_password("hunter2")
    assert fresh.startswith("$2")
    assert len(fresh) <= 128
    assert fresh != legacy
    assert verify_password("hunter2", fresh)
    assert not verify_password("hunter2!", fresh)
    assert verify_password("密码-β", hash_password("密码-β"))
    assert not verify_password("x", "")
    assert not verify_password("x", "not-a-hash")


def test_prod_empty_db_seeds_random_password_once(db, capsys):
    ensure_super_admin(db)
    admin = db.query(m.AdminUser).one()
    password = _printed_password(capsys.readouterr().out)
    assert password != "admin"
    assert admin.password_hash.startswith("$2")
    assert verify_password(password, admin.password_hash)
    assert not verify_password("admin", admin.password_hash)

    ensure_super_admin(db)
    assert "INITIAL_ADMIN_PASSWORD=" not in capsys.readouterr().out
    db.expire_all()
    again = db.get(m.AdminUser, admin.id)
    assert again.password_hash == admin.password_hash


def test_dev_empty_db_seeds_admin_admin(db, monkeypatch, capsys):
    monkeypatch.setenv("DEBUG", "1")
    ensure_super_admin(db)
    admin = db.query(m.AdminUser).one()
    out = capsys.readouterr().out
    assert "INITIAL_ADMIN_PASSWORD=" not in out
    assert "admin/admin" in out
    assert verify_password("admin", admin.password_hash)
    assert admin.password_hash.startswith("$2")


@pytest.mark.parametrize("stored", ["legacy", "bcrypt"])
def test_prod_rotates_existing_default_once(db, capsys, stored):
    stored_hash = _legacy("admin") if stored == "legacy" else hash_password("admin")
    _user(db, password_hash=stored_hash)
    ensure_super_admin(db)
    password = _printed_password(capsys.readouterr().out)
    db.expire_all()
    admin = db.get(m.AdminUser, 1)
    assert password != "admin"
    assert not verify_password("admin", admin.password_hash)
    assert verify_password(password, admin.password_hash)

    ensure_super_admin(db)
    assert "INITIAL_ADMIN_PASSWORD=" not in capsys.readouterr().out


def test_prod_does_not_rotate_real_password(db, capsys):
    stored = hash_password("correct-horse")
    _user(db, password_hash=stored)
    ensure_super_admin(db)
    assert "INITIAL_ADMIN_PASSWORD=" not in capsys.readouterr().out
    db.expire_all()
    assert db.get(m.AdminUser, 1).password_hash == stored


def test_dev_database_rotated_when_started_as_prod(db, monkeypatch, capsys):
    monkeypatch.setenv("DEBUG", "1")
    ensure_super_admin(db)
    capsys.readouterr()
    monkeypatch.delenv("DEBUG")
    ensure_super_admin(db)
    password = _printed_password(capsys.readouterr().out)
    db.expire_all()
    admin = db.get(m.AdminUser, 1)
    assert not verify_password("admin", admin.password_hash)
    assert verify_password(password, admin.password_hash)


@pytest.mark.parametrize("stored", ["legacy", "bcrypt"])
def test_prod_rejects_admin_admin_without_upgrading_hash(db, stored):
    stored_hash = _legacy("admin") if stored == "legacy" else hash_password("admin")
    _user(db, password_hash=stored_hash)
    with pytest.raises(HTTPException) as exc:
        login(LoginBody(username="admin", password="admin"), db)
    assert exc.value.status_code == 401
    assert "默认口令" in str(exc.value.detail)
    db.expire_all()
    assert db.get(m.AdminUser, 1).password_hash == stored_hash


def test_dev_allows_admin_admin(db, monkeypatch):
    monkeypatch.setenv("GEO_ENV", "dev")
    _user(db, password_hash=_legacy("admin"))
    out = login(LoginBody(username="admin", password="admin"), db)
    assert out["token"]
    db.expire_all()
    admin = db.get(m.AdminUser, 1)
    assert admin.password_hash.startswith("$2")
    assert verify_password("admin", admin.password_hash)


def test_legacy_login_rehashes_and_failed_login_does_not(db):
    _user(db, username="alice", password_hash=_legacy("s3cret-pass"), admin_id=2, is_super=False)
    with pytest.raises(HTTPException) as exc:
        login(LoginBody(username="alice", password="nope"), db)
    assert exc.value.status_code == 401
    db.expire_all()
    assert db.get(m.AdminUser, 2).password_hash == _legacy("s3cret-pass")

    out = login(LoginBody(username="alice", password="s3cret-pass"), db)
    assert out["me"]["username"] == "alice"
    db.expire_all()
    upgraded = db.get(m.AdminUser, 2).password_hash
    assert upgraded.startswith("$2")
    assert verify_password("s3cret-pass", upgraded)

    out = login(LoginBody(username="alice", password="s3cret-pass"), db)
    db.expire_all()
    assert db.get(m.AdminUser, 2).password_hash == upgraded
