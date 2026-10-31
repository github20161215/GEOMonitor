"""路由聚合。

按名字懒加载，这样 `import app.routers.auth_admin` 不会顺带执行 api/admin
（那些模块依赖 requests、python-multipart 等，单测不必装齐）。
`from app.routers import router` 的行为与原先一致。
"""

__all__ = [
    "router",
    "admin_router",
    "auth_router",
    "managers_router",
    "audit_router",
    "collect_share_router",
    "collect_share_admin_router",
]


def __getattr__(name: str):
    if name == "router":
        from .api import router as value
    elif name == "admin_router":
        from .admin import router as value
    elif name in {"auth_router", "managers_router", "audit_router"}:
        from . import auth_admin
        value = getattr(auth_admin, name)
    elif name in {"collect_share_router", "collect_share_admin_router"}:
        from .collect_share import admin_router as collect_share_admin_router
        from .collect_share import router as collect_share_router
        value = {
            "collect_share_router": collect_share_router,
            "collect_share_admin_router": collect_share_admin_router,
        }[name]
    else:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    globals()[name] = value
    return value
