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
