from pathlib import Path

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, Response
from fastapi.staticfiles import StaticFiles

from .config import APP_NAME, cors_middleware_kwargs
from .database import Base, engine, SessionLocal
from .routers import router, admin_router, auth_router, managers_router, audit_router
from .routers import collect_share_router, collect_share_admin_router

app = FastAPI(title=APP_NAME, version="1.0.0")
# 白名单来自 GEO_CORS_ORIGINS（有默认生产/本地源）。禁止 ["*"]：和 credentials 一起会反射任意 Origin。
app.add_middleware(CORSMiddleware, **cors_middleware_kwargs())
# audit_router 必须先于 api 路由注册：/api/audit 走带权限守卫的版本
app.include_router(audit_router)
app.include_router(router)
app.include_router(admin_router)
app.include_router(auth_router)
app.include_router(managers_router)
# 分配采集：公开分享接口 + 带守卫的管理端接口（先于 /app /admin 静态挂载注册）
app.include_router(collect_share_router)
app.include_router(collect_share_admin_router)


class SafeStaticFiles(StaticFiles):
    async def get_response(self, path, scope):
        try:
            response = await super().get_response(path, scope)
        except OSError:
            return Response("Not found", status_code=404)
        # 单文件前端迭代频繁，禁用缓存保证改完即生效（本地局域网服务，无需缓存）
        response.headers["Cache-Control"] = "no-store"
        return response


ADMIN_DIR = Path(__file__).resolve().parent.parent.parent / "admin"
if ADMIN_DIR.exists():
    app.mount("/admin", SafeStaticFiles(directory=str(ADMIN_DIR), html=True), name="admin")
FRONTEND_DIR = Path(__file__).resolve().parent.parent.parent / "frontend"
if FRONTEND_DIR.exists():
    app.mount("/app", SafeStaticFiles(directory=str(FRONTEND_DIR), html=True), name="app")
ORIGINAL_DIR = FRONTEND_DIR / "original"
if ORIGINAL_DIR.exists():
    app.mount("/original", SafeStaticFiles(directory=str(ORIGINAL_DIR), html=True), name="original")


@app.on_event("startup")
def on_startup():
    # create_all 只建缺失的表，不会给已有表加列，所以必须先跑迁移
    from .migrate import upgrade_safely

    upgrade_safely()
    Base.metadata.create_all(engine)
    # 空库种入超管。DEBUG/dev 才是 admin/admin；生产环境写随机口令并只打印一次。
    from .routers.auth_admin import ensure_super_admin

    db = SessionLocal()
    try:
        ensure_super_admin(db)
    finally:
        db.close()


@app.get("/")
def root():
    return RedirectResponse("/app/")
