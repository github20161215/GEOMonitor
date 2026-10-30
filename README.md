# AnswerBit GEO 数据后台

本项目包含两部分：

1. **前端抓取快照**：`crawl/`，来自腾讯企点 AnswerBit GEO 工作空间（北京特比昂科技有限公司 / 蒙牛品牌）。
2. **Python + MySQL 后台**：`backend/` + `admin/`，按前端接口的数据模型建表、灌入数据并提供 API 与管理界面。

## 目录

```text
Ai-answerbit/
├── crawl/
│   ├── api/            # 抓取到的接口 JSON（品牌、提问、回答、文章、素材、指标等）
│   ├── html/           # 页面 HTML / 纯文本快照
│   ├── screenshots/    # 页面截图
│   └── README.md
├── backend/
│   ├── app/
│   │   ├── main.py     # FastAPI 入口
│   │   ├── models.py   # 29 张业务表
│   │   ├── seed.py     # 建表 + 演示数据
│   │   └── routers/    # API 路由
│   ├── sql/schema.sql  # MySQL DDL
│   ├── .env            # 本地数据库配置
│   └── requirements.txt
├── admin/index.html    # 管理后台（原生 HTML/CSS/JS）
└── README.md
```

## 快速启动

```powershell
cd D:\htdocs\Agent-Ai\Ai-answerbit\backend
python -m app.seed --reset
python -m uvicorn app.main:app --host 127.0.0.1 --port 8088
```

打开：<http://127.0.0.1:8088/admin/>

接口文档：<http://127.0.0.1:8088/docs>

管理后台截图：`screenshots/admin_dashboard.png`

## 前端复刻页面

按 AnswerBit 原版结构复刻的运营前端：

**<http://127.0.0.1:8088/app/>**

包含：

- 品牌概览：提及率 / 平均排名 / 曝光分数、品牌趋势、竞品对比、分组表现、引用域名与文章
- 用户提问：分组卡片、模型标签、提及率/排名/趋势、提问详情抽屉
- 洞察分析：核心表现、交叉诊断（平台 × 时间热力图）、信源与内容、回答证据
- 大模型回答记录：平台筛选、回答卡片、完整回答/品牌提及/引用信源抽屉
- 内容管理：文章统计、筛选、详情、新建/编辑文章
- 素材库：文件列表、解析状态
- 商品 GEO：商品卡触发率、本品牌占比、曝光流向（提问分组 → 商品卡 → 商品 → 店铺）、同框竞品
- 团队视图、计量中心、品牌管理、大模型监控配置、团队日志
- Answerbit agent：基于当前 MySQL 数据的对话分析

前端文件：

- `frontend/index.html`
- `frontend/assets/style.css`
- `frontend/assets/app.js`

截图：`screenshots/frontend_overview.png`、`frontend_analytics.png`、`frontend_products.png`

## MySQL 配置

默认连接（本机 MySQL 8.4，3306）：

```text
mysql+pymysql://root:your_password@127.0.0.1:3306/answerbit_geo?charset=utf8mb4
```

数据库已创建：

```sql
CREATE DATABASE IF NOT EXISTS answerbit_geo
  CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci;
```

如需重建表结构：

```powershell
mysql -u root -p -P 3306 -h 127.0.0.1 --default-character-set=utf8mb4 < backend\sql\schema.sql
```

完整数据导出：`backend/sql/answerbit_geo_dump.sql`（建表 + 种子数据，可直接导入）。

> `python -m app.seed --reset` 会先删表再建表，只用于本地开发库。

## 核心 API

| 方法    | 路径                                     | 说明                     |
| ----- | -------------------------------------- | ---------------------- |
| GET   | `/api/health`                          | 健康检查                   |
| GET   | `/api/meta`                            | 团队、品牌、平台、套餐            |
| GET   | `/api/dashboard/overview?brand_id=...` | 概览 KPI、竞品、趋势、域名、文章、商品卡 |
| GET   | `/api/brands`                          | 品牌列表（含竞品）              |
| GET   | `/api/brands/{id}`                     | 品牌详情                   |
| GET   | `/api/prompt-groups?brand_id=...`      | 提问分组                   |
| GET   | `/api/prompts?brand_id=...`            | 用户提问（含标签）              |
| GET   | `/api/records?brand_id=...`            | 大模型回答记录（含提及与引用）        |
| GET   | `/api/articles?brand_id=...`           | 内容管理                   |
| GET   | `/api/materials?brand_id=...`          | 素材库                    |
| GET   | `/api/product-cards?brand_id=...`      | 商品 GEO                 |
| GET   | `/api/issues?brand_id=...`             | 问题中心                   |
| PATCH | `/api/issues/{id}`                     | 更新问题状态/负责人             |
| GET   | `/api/reports?brand_id=...`            | 报告列表                   |
| POST  | `/api/reports`                         | 生成报告快照                 |
| GET   | `/api/billing`                         | 套餐、订阅、积分               |
| GET   | `/api/audit`                           | 操作审计                   |

## 数据模型

核心表：

- 组织：`teams`、`users`、`team_members`
- 品牌：`brands`、`competitors`、`brand_platform_configs`
- 提问：`prompt_groups`、`prompts`、`prompt_tags`、`prompt_tag_rel`
- 监测：`answer_records`、`answer_mentions`、`citations`
- 指标：`metric_daily`、`domain_ranks`
- 内容：`articles`、`article_prompts`、`article_tags`、`materials`
- 商品：`products`、`stores`、`product_cards`
- 交付：`issues`、`reports`
- 治理：`audit_logs`、`billing_plans`、`subscriptions`、`credit_ledger`

字段命名与前端接口保持一致（如 `exposure`、`avg_rank`、`score`、`ref_count`、`query_str`、`title_name` 等），便于前端直接对接。

## 说明

- 抓取数据来自已登录的企点 AnswerBit 工作空间；接口 JSON 保留在 `crawl/api/`，可用于对照字段。
- 前端工作空间当前积分余量为 0，部分页面（商品 GEO、洞察分析）会回到概览或显示空态；后台用同结构数据补齐演示。
- `admin/index.html` 不依赖构建工具，直接由 FastAPI 静态托管。
- 生产环境请修改 `.env` 中的数据库密码，并限制 `/admin` 访问。
