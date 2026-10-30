from .api import router
from .admin import router as admin_router
from .auth_admin import auth_router, managers_router, audit_router
from .collect_share import router as collect_share_router, admin_router as collect_share_admin_router

__all__ = ["router", "admin_router", "auth_router", "managers_router", "audit_router",
           "collect_share_router", "collect_share_admin_router"]
