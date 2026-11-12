from .api import router
from .admin import router as admin_router
from .auth_admin import auth_router, managers_router, audit_router
from .collect_share import router as collect_share_router, admin_router as collect_share_admin_router
from .farm import router as farm_router
from .mcp_api import mcp_router, mcp_admin_router
from .portal_auth import portal_router, portal_gate
from .portal_admin import router as portal_admin_router

__all__ = ["router", "admin_router", "auth_router", "managers_router", "audit_router",
           "collect_share_router", "collect_share_admin_router", "farm_router",
           "mcp_router", "mcp_admin_router",
           "portal_router", "portal_admin_router", "portal_gate"]
