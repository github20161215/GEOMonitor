"""文章 / 问题 / 报告写接口必须带管理员 Bearer。

匿名、过期、停用 → 401；已登录但没有对应栏目 → 403；
超管或持有栏目权限 → 通过（坏请求体才是 422）。
列表 GET 保持匿名可读。
"""

from datetime import datetime, timedelta

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.routers import api as api_mod
from app.routers.auth_admin import TOKENS, hash_password, now_cn
from app import models as m


BRAND = "brand-test"


@pytest.fixture()
def client(monkeypatch):
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    db = Session()
    db.add(m.AdminUser(
        id=1, username="super", password_hash=hash_password("x"),
        is_super=True, perms=[], enabled=True,
    ))
    db.add(m.AdminUser(
        id=2, username="writer", password_hash=hash_password("x"),
        is_super=False, perms=["articles", "issues", "reports"], enabled=True,
    ))
    db.add(m.AdminUser(
        id=3, username="articles-only", password_hash=hash_password("x"),
        is_super=False, perms=["articles"], enabled=True,
    ))
    db.add(m.AdminUser(
        id=4, username="disabled", password_hash=hash_password("x"),
        is_super=True, perms=[], enabled=False,
    ))
    db.commit()
    db.close()

    ticks = {"n": 0}

    def fake_now():
        ticks["n"] += 1
        return datetime(2026, 10, 31, 8, 0, 0) + timedelta(seconds=ticks["n"])

    monkeypatch.setattr(api_mod, "now_cn", fake_now)
    saved_tokens = dict(TOKENS)
    TOKENS.clear()

    def override_db():
        session = Session()
        try:
            yield session
        finally:
            session.close()

    app = FastAPI()
    app.include_router(api_mod.router)
    app.dependency_overrides[get_db] = override_db
    with TestClient(app) as c:
        yield c
    TOKENS.clear()
    TOKENS.update(saved_tokens)
    engine.dispose()


def _mint(admin_id: int, *, expired: bool = False) -> str:
    token = f"tok-{admin_id}-{int(expired)}"
    exp = now_cn() - timedelta(days=1) if expired else now_cn() + timedelta(days=1)
    TOKENS[token] = {"id": admin_id, "exp": exp}
    return token


def _auth(token: str) -> dict:
    return {"Authorization": f"Bearer {token}"}


ARTICLE = {"brand_id": BRAND, "title": "标题", "content": "正文"}
ISSUE = {"title": "问题标题", "severity": "warning", "issue_type": "business"}
REPORT = {"brand_id": BRAND, "title": "月报", "template_name": "月度复盘", "period": ""}


def test_anonymous_write_is_401_even_with_bad_body(client: TestClient):
    cases = [
        ("post", "/api/articles", {}),
        ("post", "/api/articles", {"title": "缺 brand"}),
        ("patch", "/api/articles/nope", {}),
        ("post", "/api/issues?brand_id=" + BRAND, {}),
        ("patch", "/api/issues/nope", {}),
        ("post", "/api/reports", {}),
        ("post", "/api/reports", {"not": "a report"}),
    ]
    for method, path, body in cases:
        res = getattr(client, method)(path, json=body)
        assert res.status_code == 401, (method, path, res.status_code, res.text)
        assert "未登录" in res.json()["detail"]


def test_bad_expired_and_disabled_tokens_are_401(client: TestClient):
    expired = _mint(1, expired=True)
    disabled = _mint(4)
    for headers in ({}, {"Authorization": "Bearer"}, {"Authorization": "Bearer nope"}, _auth(expired), _auth(disabled)):
        res = client.post("/api/articles", json=ARTICLE, headers=headers)
        assert res.status_code == 401, (headers, res.status_code, res.text)
    assert expired not in TOKENS
    assert disabled not in TOKENS


def test_super_and_permitted_admin_can_write(client: TestClient):
    super_h = _auth(_mint(1))
    writer_h = _auth(_mint(2))

    created = client.post("/api/articles", json=ARTICLE, headers=super_h)
    assert created.status_code == 200, created.text
    article_id = created.json()["id"]
    assert created.json()["title"] == "标题"

    patched = client.patch(
        f"/api/articles/{article_id}",
        json={"title": "改后"},
        headers=writer_h,
    )
    assert patched.status_code == 200, patched.text
    assert patched.json()["title"] == "改后"

    missing = client.patch("/api/articles/missing", json={"title": "x"}, headers=super_h)
    assert missing.status_code == 404

    bad = client.post("/api/articles", json={"content": "no title"}, headers=super_h)
    assert bad.status_code == 422

    issue = client.post(f"/api/issues?brand_id={BRAND}", json=ISSUE, headers=writer_h)
    assert issue.status_code == 200, issue.text
    issue_id = issue.json()["id"]
    updated = client.patch(f"/api/issues/{issue_id}", json={"status": "closed"}, headers=super_h)
    assert updated.status_code == 200, updated.text
    assert updated.json()["status"] == "closed"

    bad_issue = client.post(f"/api/issues?brand_id={BRAND}", json={}, headers=super_h)
    assert bad_issue.status_code == 422

    report = client.post("/api/reports", json=REPORT, headers=super_h)
    assert report.status_code == 200, report.text
    assert report.json()["title"] == "月报"

    bad_report = client.post("/api/reports", json={"period": "2026-10"}, headers=writer_h)
    assert bad_report.status_code == 422


def test_missing_section_perm_is_403(client: TestClient):
    headers = _auth(_mint(3))
    ok = client.post("/api/articles", json={**ARTICLE, "title": "仅文章"}, headers=headers)
    assert ok.status_code == 200, ok.text

    issue = client.post(f"/api/issues?brand_id={BRAND}", json=ISSUE, headers=headers)
    assert issue.status_code == 403, issue.text

    report = client.post("/api/reports", json=REPORT, headers=headers)
    assert report.status_code == 403, report.text

    patch_issue = client.patch("/api/issues/whatever", json={"status": "closed"}, headers=headers)
    assert patch_issue.status_code == 403


def test_list_gets_stay_anonymous(client: TestClient):
    for path in (
        f"/api/articles?brand_id={BRAND}",
        f"/api/issues?brand_id={BRAND}",
        f"/api/reports?brand_id={BRAND}",
    ):
        res = client.get(path)
        assert res.status_code == 200, (path, res.status_code, res.text)
