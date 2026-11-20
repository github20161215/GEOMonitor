import os
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import FileResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import APP_NAME, APP_ROOT_PATH
from .database import Base, engine, SessionLocal
from .routers import router, admin_router, auth_router, managers_router, audit_router
from .routers import collect_share_router, collect_share_admin_router
from .routers import farm_router
from .routers import mcp_router, mcp_admin_router
from .routers import portal_router, portal_admin_router, portal_gate

app = FastAPI(title=APP_NAME, version="1.0.0", root_path=APP_ROOT_PATH)
# 前台门户登录守卫：/api/* 必须带后台管理员令牌或前台用户 Cookie。
# 先注册（内层）再注册 CORS（外层），保证 401/403 响应也带跨域头。
app.middleware("http")(portal_gate)
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)
# audit_router 必须先于 api 路由注册：/api/audit 走带权限守卫的版本
app.include_router(audit_router)
app.include_router(router)
app.include_router(admin_router)
app.include_router(auth_router)
app.include_router(managers_router)
# 分配采集：公开分享接口 + 带守卫的管理端接口（先于 /app /admin 静态挂载注册）
app.include_router(collect_share_router)
app.include_router(collect_share_admin_router)
# Android Helper：设备令牌鉴权（/api/farm），不走后台/门户登录
app.include_router(farm_router)
# MCP / Skill 接入：令牌鉴权（/api/mcp）+ 后台令牌管理（/api/admin/mcp）
app.include_router(mcp_router)
app.include_router(mcp_admin_router)
# 前台门户：登录/会话 + 用户管理（仅超管）
app.include_router(portal_router)
app.include_router(portal_admin_router)


class SafeStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            response = await super().get_response(path, scope)
        except OSError:
            return Response("Not found", status_code=404)
        request_path = scope.get("path", "")
        lower_path = request_path.lower()
        if "/assets/" in lower_path or "/original/" in lower_path:
            # 带版本参数的静态资源允许浏览器复用；服务端仍会用 ETag 校验更新。
            response.headers["Cache-Control"] = "public, max-age=86400"
        elif "/admin/" in lower_path or lower_path.rstrip("/").endswith("/admin") or lower_path.endswith(".html"):
            # HTML 不直接复用旧内容，但允许保存 ETag，未变更时服务端返回 304 而非整页。
            response.headers["Cache-Control"] = "no-cache"
        else:
            response.headers["Cache-Control"] = "no-store"
        return response


ADMIN_DIR = Path(__file__).resolve().parent.parent.parent / "admin"
if ADMIN_DIR.exists():
    app.mount("/admin", SafeStaticFiles(directory=str(ADMIN_DIR), html=True), name="admin")
FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
if FRONTEND_DIR.exists():
    @app.get("/app/helper-enroll")
    def helper_enroll_page():
        """扫码绑定页使用无扩展名 URL（二维码固定格式）。"""
        return FileResponse(
            FRONTEND_DIR / "helper-enroll.html",
            media_type="text/html",
            headers={"Cache-Control": "no-store"},
        )

    app.mount("/app", SafeStaticFiles(directory=str(FRONTEND_DIR), html=True), name="app")
ORIGINAL_DIR = FRONTEND_DIR / "original"
if ORIGINAL_DIR.exists():
    app.mount("/original", SafeStaticFiles(directory=str(ORIGINAL_DIR), html=True), name="original")

# 文章图片上传目录：data/uploads（容器内已持久化挂载）。URL 走 /api/uploads/...，
# 这样两台服务器的 nginx 都能沿用现有 /api/ 反代，不需要额外加 location。
UPLOADS_DIR = (
    Path(os.getenv("GEO_DATA_DIR") or (Path(__file__).resolve().parent.parent / "data"))
    / "uploads"
).resolve()


@app.get("/api/uploads/{path:path}")
def serve_upload(path: str):
    target = (UPLOADS_DIR / path).resolve()
    if not target.is_relative_to(UPLOADS_DIR) or not target.is_file():
        raise HTTPException(status_code=404, detail="Not found")
    return FileResponse(
        target,
        headers={"Cache-Control": "public, max-age=31536000, immutable"},
    )


@app.on_event("startup")
def on_startup():
    # create_all 只建缺失的表，不会给已有表加列，所以必须先跑迁移
    from .migrate import upgrade_safely

    upgrade_safely()
    Base.metadata.create_all(engine)
    # 历史品牌级核验标准 → 按「品牌 + 管理员」各一条（幂等，表建好后才能跑）
    from .migrate import seed_verification_standards

    seed_verification_standards()
    # 管理员表为空时种入超管 admin/admin（id=1）
    from .routers.auth_admin import ensure_super_admin

    db = SessionLocal()
    try:
        ensure_super_admin(db)
    finally:
        db.close()
    # 表结构就绪后再启动分享页本地复刻线程（采集到分享链接后自动存档）。
    try:
        from .share_snapshot import start_worker
        start_worker()
    except Exception:  # noqa: BLE001 快照线程失败不影响服务启动
        pass


@app.get("/")
def root(request: Request):
    prefix = request.scope.get("root_path", "").rstrip("/")
    return RedirectResponse(f"{prefix}/app/")
