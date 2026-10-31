"""非法分页必须返回 422，不能把 page<1 / page_size<1 交给 SQL OFFSET/LIMIT。"""

import os

os.environ.setdefault("DATABASE_URL", "sqlite:///:memory:")

from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.routers.api import router

app = FastAPI()
app.include_router(router)
client = TestClient(app)

LIST_ENDPOINTS = (
    "/api/records",
    "/api/prompts",
    "/api/articles",
    "/api/materials",
)


def test_page_zero_is_422():
    for path in LIST_ENDPOINTS:
        res = client.get(path, params={"brand_id": "b", "page": 0})
        assert res.status_code == 422, path


def test_negative_page_is_422():
    res = client.get("/api/records", params={"brand_id": "b", "page": -1})
    assert res.status_code == 422


def test_page_size_below_one_is_422():
    for path in LIST_ENDPOINTS:
        for bad in (0, -1):
            res = client.get(path, params={"brand_id": "b", "page": 1, "page_size": bad})
            assert res.status_code == 422, (path, bad)
