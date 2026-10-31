# Backend

FastAPI + SQLAlchemy + MySQL 8.4。

```powershell
python -m app.seed --reset
python -m uvicorn app.main:app --host 127.0.0.1 --port 8088
```

- `app/models.py`：29 张表
- `app/seed.py`：品牌、竞品、提问、回答、文章、素材、指标、商品卡、问题、报告、计费
- `app/routers/api.py`：全部 REST API
- `sql/schema.sql`：MySQL DDL

环境变量见 `.env.example`。

## 安全配置

- `GEO_CORS_ORIGINS`：逗号分隔的浏览器 Origin 白名单，改完需要重启进程。默认是生产前台 `https://geo.zs-sy.com`，以及本 README 的本地管理台/前台源 `http://127.0.0.1:8088` 和 `http://localhost:8088`（`/admin` 与 `/app` 同端口）。服务带 `allow_credentials`，因此**不会**再使用 `*`。
- 管理员密码使用 bcrypt。旧的静态盐 `sha256("answerbit:" + password)` 仍能登录，成功后自动升级成 bcrypt。
- 生产环境（没有 `DEBUG=1` / `GEO_DEBUG=1` / `GEO_ENV=dev`）不会种入 `admin/admin`。空库会生成随机初始密码，并在启动日志里打印一次（搜 `INITIAL_ADMIN_PASSWORD=`）。如果库里的 `admin` 仍是默认口令，启动时会重置并同样只打印一次。本地开发要继续用 `admin/admin`，在 `.env` 里设置 `DEBUG=1`。

安全相关单测：`pip install -r requirements-dev.txt && python -m pytest tests`。
