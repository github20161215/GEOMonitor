"""Authenticated admin delete must remove article_links (and other article children).

ArticlePrompt, ArticleTag, and ArticleLink all FK to articles.id with no
ON DELETE CASCADE. SQLite here has foreign_keys=ON so a leftover child row
fails the delete the same way MySQL does.
"""

from __future__ import annotations

import os
import tempfile

_fd, _APP_DB = tempfile.mkstemp(prefix="article-delete-app-", suffix=".db")
os.close(_fd)
# Must be set before app.database builds the engine. The test itself uses a
# separate in-memory engine with FK enforcement; this only keeps app startup
# off the default MySQL URL.
os.environ["DATABASE_URL"] = "sqlite:///" + _APP_DB

from fastapi.testclient import TestClient
from sqlalchemy import create_engine, event, text
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from app.database import Base, get_db
from app.main import app
from app import models as m
from app.routers.auth_admin import TOKENS, hash_password


def _fk_engine():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )

    @event.listens_for(engine, "connect")
    def _enable_fk(dbapi_conn, _record):
        cur = dbapi_conn.cursor()
        cur.execute("PRAGMA foreign_keys=ON")
        cur.close()

    return engine


def test_delete_article_with_links_returns_ok_and_removes_rows():
    engine = _fk_engine()
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine, autoflush=False, autocommit=False)

    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_keys")).scalar() == 1

    def _override():
        db = Session()
        try:
            yield db
        finally:
            db.close()

    app.dependency_overrides[get_db] = _override
    TOKENS.clear()
    try:
        db = Session()
        # No ORM relationships, so flush parents before children. SQLite checks
        # FKs immediately and will reject an article row whose brand is not in yet.
        db.add(m.Brand(id="b1", brand_name="Acme"))
        db.add(m.PromptTag(id="t1", name="geo"))
        db.add(m.AdminUser(
            id=1,
            username="admin",
            password_hash=hash_password("admin"),
            is_super=True,
            perms=[],
            enabled=True,
        ))
        db.flush()
        db.add(m.Article(id="a1", brand_id="b1", title="Linked article"))
        db.add(m.Article(id="a2", brand_id="b1", title="Other article"))
        db.add(m.Prompt(id="p1", brand_id="b1", query_str="what is acme"))
        db.flush()
        db.add(m.ArticlePrompt(article_id="a1", prompt_id="p1"))
        db.add(m.ArticleTag(article_id="a1", tag_id="t1"))
        db.add(m.ArticleLink(
            id="l1", brand_id="b1", article_id="a1", url="https://example.com/a",
        ))
        db.add(m.ArticleLink(
            id="l2", brand_id="b1", article_id="a1", url="https://example.com/b",
        ))
        db.add(m.ArticleLink(
            id="l3", brand_id="b1", article_id="a2", url="https://example.com/keep",
        ))
        db.commit()
        db.close()

        with TestClient(app) as client:
            login = client.post(
                "/api/admin/auth/login",
                json={"username": "admin", "password": "admin"},
            )
            assert login.status_code == 200, login.text
            token = login.json()["token"]

            res = client.delete(
                "/api/admin/articles/a1",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert 200 <= res.status_code < 300, res.text
            assert res.json().get("ok") is True

        db = Session()
        try:
            assert db.get(m.Article, "a1") is None
            assert db.query(m.ArticleLink).filter(m.ArticleLink.article_id == "a1").count() == 0
            assert db.query(m.ArticlePrompt).filter(m.ArticlePrompt.article_id == "a1").count() == 0
            assert db.query(m.ArticleTag).filter(m.ArticleTag.article_id == "a1").count() == 0
            assert db.get(m.Article, "a2") is not None
            kept = db.get(m.ArticleLink, "l3")
            assert kept is not None and kept.article_id == "a2"
            assert db.get(m.Prompt, "p1") is not None
            assert db.get(m.PromptTag, "t1") is not None
        finally:
            db.close()
    finally:
        app.dependency_overrides.clear()
        TOKENS.clear()
        engine.dispose()
        try:
            os.remove(_APP_DB)
        except OSError:
            pass
