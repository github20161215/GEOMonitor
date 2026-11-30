"""回归：内置平台缺 chat_url 时回退默认对话页，避免小助手「开始采集」被锁死。

背景：新建品牌和老品牌的 BrandPlatformConfig 里可能只有 model 没有 chat_url，
采集端过去直接判为「未配置对话页」，桌面小助手不显示登录按钮，开始采集变灰。
"""
from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_TMP = tempfile.mkdtemp(prefix="chat_url_defaults_")
os.environ["DATABASE_URL"] = f"sqlite:///{(Path(_TMP) / 'chat_url.db').as_posix()}"

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "backend"))

from app import models as m  # noqa: E402
from app.collect_batch import required_platforms  # noqa: E402
from app.collector_browser import BrowserAdapter  # noqa: E402
from app.database import Base, SessionLocal, engine  # noqa: E402
from app.platforms import default_chat_url  # noqa: E402

Base.metadata.create_all(bind=engine)

db = SessionLocal()
try:
    db.add(m.Brand(id="brand-1", brand_name="默认对话页测试"))
    db.add_all([
        m.Platform(code="doubao", name="豆包", enabled=True),
        m.Platform(code="deepseek", name="DeepSeek", enabled=True),
        m.Platform(code="customx", name="自定义平台", enabled=True),
    ])
    db.add(m.Prompt(
        id="prompt-1", brand_id="brand-1", query_str="测试问题",
        platforms=["doubao", "deepseek", "customx"],
    ))
    db.add_all([
        # 只有 model，没有 chat_url —— 真实新品牌就是这个形态
        m.BrandPlatformConfig(
            brand_id="brand-1", platform_code="doubao", enabled=True,
            execution_config={"model": "doubao"},
        ),
        # 显式配置优先于默认值
        m.BrandPlatformConfig(
            brand_id="brand-1", platform_code="deepseek", enabled=True,
            execution_config={
                "model": "deepseek-chat",
                "chat_url": "https://chat.deepseek.com/custom",
            },
        ),
        # 自定义平台没有内置默认值
        m.BrandPlatformConfig(
            brand_id="brand-1", platform_code="customx", enabled=True,
            execution_config={},
        ),
    ])
    db.commit()

    rows = {r["code"]: r for r in required_platforms(db, "brand-1", ["prompt-1"])}
    assert rows["doubao"]["chat_url"] == "https://www.doubao.com/chat/", rows
    assert rows["deepseek"]["chat_url"] == "https://chat.deepseek.com/custom", rows
    assert rows["customx"]["chat_url"] == "", rows

    # 品牌默认采集平台（提问未单独勾选）同样回退默认对话页
    brand = db.get(m.Brand, "brand-1")
    brand.collect_platforms = ["doubao"]
    db.commit()
    rows = required_platforms(db, "brand-1", [])
    assert [r["code"] for r in rows] == ["doubao"], rows
    assert rows[0]["chat_url"] == "https://www.doubao.com/chat/", rows

    # 停用的平台不进入必需平台
    config = db.query(m.BrandPlatformConfig).filter_by(
        brand_id="brand-1", platform_code="doubao").first()
    config.enabled = False
    db.commit()
    assert required_platforms(db, "brand-1", []) == []

    # 服务器侧浏览器采集同样回退（BrowserAdapter.prepare 不要求显式 chat_url）
    brand.collect_platforms = ["doubao"]
    config.enabled = True
    db.commit()
    adapter = BrowserAdapter()
    adapter.prepare(db, brand, "doubao")
    assert adapter.cfg["chat_url"] == "https://www.doubao.com/chat/", adapter.cfg

    assert default_chat_url("customx") == ""
    print("platform chat_url defaults: OK")
finally:
    db.close()
