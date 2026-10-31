import os
from pathlib import Path

from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent.parent
DATABASE_URL = os.getenv(
    "DATABASE_URL",
    "mysql+pymysql://root:your_password@127.0.0.1:3306/answerbit_geo?charset=utf8mb4",
)
APP_NAME = os.getenv("APP_NAME", "AnswerBit GEO Admin")
APP_HOST = os.getenv("APP_HOST", "0.0.0.0")
APP_PORT = int(os.getenv("APP_PORT", "8088"))

# 生产前台，以及 README 里本地管理台 / 前台（都挂在 8088，/admin 与 /app 同源）。
DEFAULT_CORS_ORIGINS = [
    "https://geo.zs-sy.com",
    "http://127.0.0.1:8088",
    "http://localhost:8088",
]

_DEV_TRUE = {"1", "true", "yes", "on"}
_DEV_ENVS = {"dev", "development", "debug"}


def is_dev_mode() -> bool:
    """已知默认口令只允许在显式 DEBUG/dev 下使用。未设置时按生产环境处理。"""
    for key in ("DEBUG", "GEO_DEBUG"):
        if os.getenv(key, "").strip().lower() in _DEV_TRUE:
            return True
    geo_env = os.getenv("GEO_ENV", "").strip().lower()
    app_env = os.getenv("APP_ENV", "").strip().lower()
    env = geo_env or app_env
    return env in _DEV_ENVS


def cors_origins() -> list[str]:
    """GEO_CORS_ORIGINS 逗号分隔白名单。`*` 会被丢掉，避免和 credentials 一起放开。"""
    raw = os.getenv("GEO_CORS_ORIGINS")
    if raw is None or not raw.strip():
        return list(DEFAULT_CORS_ORIGINS)
    origins: list[str] = []
    seen: set[str] = set()
    for part in raw.split(","):
        origin = part.strip().rstrip("/")
        if not origin or "*" in origin:
            continue
        if origin not in seen:
            seen.add(origin)
            origins.append(origin)
    return origins or list(DEFAULT_CORS_ORIGINS)


def cors_middleware_kwargs() -> dict:
    """显式 Origin 白名单，并且始终带 credentials。调用方不要再传入 `*`。"""
    origins = [o for o in cors_origins() if o and "*" not in o]
    if not origins:
        origins = list(DEFAULT_CORS_ORIGINS)
    return {
        "allow_origins": origins,
        "allow_credentials": True,
        "allow_methods": ["*"],
        "allow_headers": ["*"],
    }
