# GEOMonitor / AnswerBit GEO

AnswerBit GEO 的 Web 管理后台、采集调度服务和 Windows 桌面采集组件。

## 功能

- 品牌、竞品、提问、回答、引用和 GEO 指标管理
- 管理后台、运营前端和 FastAPI 接口
- AI 接口采集与浏览器采集配置
- 按分享批次分配采集任务，支持桌面小组件本机采集
- Docker Compose 部署与 Nginx 反向代理配置

## 目录

```text
Ai-answerbit/
├── backend/
│   ├── app/
│   │   ├── main.py
│   │   ├── models.py
│   │   ├── collector*.py
│   │   └── routers/
│   ├── sql/schema.sql
│   ├── .env.example
│   └── requirements.txt
├── frontend/           # 运营前端
├── admin/index.html    # 管理后台
├── desktop/            # Windows 采集小组件
├── mcp_server/         # MCP Server（stdio，供 WorkBuddy 调用）
├── skills/             # WorkBuddy Skill（answerbit-geo）
├── deploy/             # Docker/Nginx 部署
├── scripts/            # 验收与诊断脚本
├── Dockerfile
├── docker-compose.yml
└── README.md
```

## 快速启动

推荐使用 Docker：

```bash
cd /path/to/GEOMonitor
./deploy/bootstrap.sh
```

`bootstrap.sh` 会创建本地 `.env`、构建并启动 MySQL/API 容器。

本地开发：

```powershell
cd backend
python -m pip install -r requirements.txt
python -m app.seed --reset
python -m uvicorn app.main:app --host 127.0.0.1 --port 8088
```

打开：<http://127.0.0.1:8088/admin/>

接口文档：<http://127.0.0.1:8088/docs>

## 前端复刻页面

按 AnswerBit 原版结构复刻的运营前端：

**<http://127.0.0.1:8088/app/>**

包含：

- 品牌与竞品：品牌空间、竞品管理
- 用户提问：分组卡片、模型标签、提问详情
- 大模型回答记录：正文、分享链接、引用信源；不再展示提及/排名/情感/准确率等打标指标
- 内容管理：文章统计、筛选、详情、新建/编辑文章
- 素材库：文件列表、解析状态
- 商品 GEO：商品卡曝光流向（提问分组 → 商品卡 → 商品 → 店铺）、同框竞品
- 问题中心、报告中心、操作日志、采集设置
- Answerbit agent：基于当前 MySQL 数据的对话分析

前端文件：

- `frontend/index.html`
- `frontend/assets/style.css`
- `frontend/assets/app.js`

## MySQL 配置

复制 `backend/.env.example` 为 `backend/.env`，按本机环境填写数据库连接。
生产部署通过 Docker Compose 环境变量 `DB_PASSWORD`、`DB_ROOT_PASSWORD` 配置，
不要提交 `.env` 文件。

如需重建表结构：

```powershell
mysql -u root -p -P 3306 -h 127.0.0.1 --default-character-set=utf8mb4 < backend\sql\schema.sql
```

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
| GET   | `/api/prompts?brand_id=...`            | 用户提问（基础信息与标签）           |
| GET   | `/api/records?brand_id=...`            | 大模型回答记录（正文/分享链接/引用）     |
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
- 监测：`answer_records`、`citations`；`answer_mentions`、`metric_daily` 为历史打标/指标表，保留数据但不再写入新打标
- 引用：`domain_ranks`
- 内容：`articles`、`article_prompts`、`article_tags`、`materials`
- 商品：`products`、`stores`、`product_cards`
- 交付：`issues`、`reports`
- 治理：`audit_logs`、`billing_plans`、`subscriptions`、`credit_ledger`

字段命名与前端接口保持一致（如 `ref_count`、`query_str`、`title_name` 等）；历史打标列（`rank`、`mentioned`、`sentiment`、`exposure`、`avg_rank`、`score`）保留在库中，但不再对外展示或生成。

## 桌面采集组件

桌面组件源码位于 `desktop/`，构建方式：

```powershell
powershell -ExecutionPolicy Bypass -File desktop\build.ps1
```

构建产物不会提交到 Git；部署时单独上传到服务器的 `data/downloads/`。

## MCP / Skill 接入

后台「MCP 接入」页可为每个管理员生成访问令牌（可设有效期、可停用/删除），
WorkBuddy 通过 `mcp_server/answerbit_mcp.py` 调用，可按令牌权限操作以下模块：

- 风格画像 `style_profiles`
- 知识库（素材）`materials`
- 内容管理（文章）`articles`
- 回答记录 `answer_records`
- 核验标准 / 参考格式
- 商品卡（商品 GEO）

通过令牌新建的数据会写入 `owner_admin_id / owner_admin_name`，归属令牌对应的管理员；
每次调用写入 `mcp_operation_logs`，后台可按管理员/模块/状态分页查看。

快速上手见 `mcp_server/README.md`，完整设计与接口见 `文档/MCP接入说明.md`。
Skill 在 `skills/answerbit-geo/SKILL.md`，复制到 `~/.workbuddy/skills/` 即可使用。

## 生产环境

线上地址 <https://geo.zs-sy.com>（geo.zs-sy.com，Docker Compose + nginx 反代）。
发布/回滚流程见 `文档/geo.zs-sy.com部署说明.md`，也可直接用：

```bash
python scripts/deploy_geo.py deploy --dry-run   # 先看哪些文件不一致
python scripts/deploy_geo.py deploy            # 上传 + 重建镜像 + 重启 + 健康检查
python scripts/deploy_geo.py status            # 容器/HTTP/库表概览
```

凭据从 `E:/centerInfo/geo.zs-sy.com/` 读取（私钥 + 口令），不写在仓库里。

## 说明

- `admin/index.html` 不依赖构建工具，直接由 FastAPI 静态托管。
- 生产环境必须修改数据库密码，并限制 `/admin` 访问。
- 生产数据库转储、API Key、登录态、诊断包和安装包均已加入 `.gitignore`。
