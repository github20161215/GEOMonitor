# GEOMonitor / AnswerBit GEO

AnswerBit GEO 监测平台：采集各 AI 大模型对品牌相关提问的回答，管理品牌、竞品、引用、内容与商品卡，输出 GEO（生成式引擎优化）洞察。

线上环境：<https://geo.zs-sy.com>

## 功能

- **品牌与竞品**：品牌空间、品牌分类、竞品管理、品牌级平台配置
- **用户提问**：提问分组、提问库、标签、每日采集批次
- **AI 平台采集**：内置 ChatGPT、Claude、DeepSeek、豆包、Gemini、Kimi、Perplexity、通义千问、文心一言、腾讯元宝、百度 AI+，支持自定义平台
- **回答记录**：正文、分享链接、引用信源、品牌提及、分享快照与截图、JSON 导出
- **洞察分析**：概览 KPI、域名排行、趋势、文章 / 引用 URL 排名、商品卡曝光流向
- **内容管理**：文章、发布链接与引用校验、素材库、风格画像、核验标准 / 参考格式、AI 生成配置
- **商品 GEO**：商品卡、店铺、同框竞品
- **运营**：问题中心、报告、计费、操作审计
- **采集分享**：分配采集、分享批次、访客本机采集
- **管理后台**：管理员与品牌权限、采集平台设置、MCP 令牌

## 技术栈

| 层 | 技术 |
| --- | --- |
| 后端 | Python 3.10、FastAPI、SQLAlchemy 2、MySQL 8、PyMySQL |
| 前端 | 原生 HTML / CSS / JavaScript（无构建步骤） |
| 采集 | Playwright（服务器无头 Chromium）、Windows 桌面组件、Appium 2 + UiAutomator2（安卓） |
| 部署 | Docker Compose、Nginx 反向代理 |

## 目录结构

```text
.
├── backend/
│   ├── app/                  # FastAPI 应用（main.py 入口、models.py、routers/）
│   ├── scripts/              # 回归测试与数据维护脚本
│   ├── sql/schema.sql        # MySQL 建表 DDL
│   ├── .env.example
│   └── requirements.txt
├── frontend/                 # 运营前端（/app/）
├── admin/index.html          # 管理后台（/admin/）
├── desktop/                  # Windows 采集小组件（AnswerBitCollector）
├── android/helper/           # 安卓 AnswerBit Helper App（Kotlin）
├── android/releases/         # Helper APK 发布包
├── shared/                   # 前后端共用的分享链接 / 抓取规则
├── scripts/                  # 部署、导出、Host Agent 等运维脚本
├── deploy/                   # Docker / Nginx 部署
├── docs/                     # 设计与排障文档
├── Dockerfile
├── docker-compose.yml
└── start.bat                 # Windows 本地一键启动
```

## 快速开始

### Docker（推荐）

```bash
cd deploy
./bootstrap.sh
```

`bootstrap.sh` 会生成 `.env`（随机数据库密码）、构建并启动 MySQL / API 容器、初始化管理员密码并同步 Nginx 路由。首次管理员随机密码保存在 `/geomonitor/.admin_initial_password`（权限 `0600`），首次登录后应立即修改。

> 注意：`docker-compose.yml` 中的 `geomonitor-mcp` 服务依赖 `mcp_server/` 目录，该目录不在本分支（生产分支排除）。仅部署主站时可只启动数据库与 API：
>
> ```bash
> docker compose up -d --build geomonitor-db geomonitor-api
> ```

### 本地开发

```powershell
cd backend
python -m pip install -r requirements.txt
python -m app.seed --reset
python -m uvicorn app.main:app --host 127.0.0.1 --port 8088
```

或在仓库根目录运行 `start.bat`（自动检查依赖、释放 8088 端口并打开前端）。

- 运营前端：<http://127.0.0.1:8088/app/>
- 管理后台：<http://127.0.0.1:8088/admin/>
- 接口文档：<http://127.0.0.1:8088/docs>

数据库配置：复制 `backend/.env.example` 为 `backend/.env` 后按本机环境填写。`python -m app.seed --reset` 会先删表再建表，仅用于本地开发库。

## 采集模式

| 模式 | 运行位置 | 账号登录态 | 适用场景 |
| --- | --- | --- | --- |
| 服务器浏览器采集 | 采集服务器（无头 Chromium） | 服务器 `data/browser_profiles` | 快速试采、无桌面环境 |
| Windows 桌面小组件 | 访客本机 Chrome / Edge | 仅访客本机 | 分享链接采集，真实网络与账号 |
| 安卓 App 一键采集 | 采集主机 + 多台真机 | 手机 App 内 | 多手机并发采集，风控最低 |

页面入口：

- `/app/collect.html`：分享采集页（下载桌面助手、复制链接、使用说明）
- `/app/helper-enroll.html`：安卓 Helper 绑定页

### Windows 桌面小组件

```powershell
powershell -ExecutionPolicy Bypass -File desktop\build.ps1
```

- 源码在 `desktop/`，版本号见 `desktop/version.py`
- 构建产物 `AnswerBitCollector.exe` 不提交 Git；部署时上传到服务器 `data/downloads/AnswerBitCollector.exe`，也可用环境变量 `GEO_DESKTOP_INSTALLER` 指定绝对路径
- 下载信息接口：`GET /api/collect-share/download/collector/info`

### 安卓 Helper App

- 源码：`android/helper/`（Kotlin + Gradle），发布包在 `android/releases/`
- 采集主机需安装 Appium 2 + UiAutomator2 Driver、adb；手机开启 USB 调试并授权
- 桌面助手会枚举 `adb devices`，每台手机独立二维码、独立批次、独立进度，互不影响

## 核心 API

| 方法 | 路径 | 说明 |
| --- | --- | --- |
| GET | `/api/health` | 健康检查 |
| GET | `/api/meta` | 团队、品牌、平台、套餐等元数据 |
| GET | `/api/dashboard/overview?brand_id=...` | 概览 KPI、竞品、趋势 |
| GET | `/api/analytics/overview?brand_id=...` | 洞察分析 |
| GET | `/api/prompts?brand_id=...` | 用户提问 |
| GET | `/api/records?brand_id=...` | 回答记录 |
| GET | `/api/records/export?brand_id=...` | 回答记录 JSON 导出 |
| GET | `/api/share-snapshots/{record_id}` | 分享快照 |
| GET | `/api/articles?brand_id=...` | 内容管理 |
| GET | `/api/product-cards?brand_id=...` | 商品 GEO |
| GET | `/api/issues?brand_id=...` | 问题中心 |
| GET | `/api/reports?brand_id=...` | 报告 |
| GET | `/api/collect-share/...` | 分配采集（分享批次、任务、回传） |
| POST | `/api/admin/...` | 管理后台写接口（Bearer 鉴权） |

完整接口见 `/docs`（Swagger UI）或 `/openapi.json`。

## 数据模型

MySQL，共 53 张表（定义见 `backend/app/models.py`，DDL 见 `backend/sql/schema.sql`）：

- 组织与账号：`teams`（团队）、`users`（用户）、`team_members`（成员）、`admin_users`（管理员）、`portal_users`（门户用户）
- 品牌：`brands`（品牌）、`brand_categories`（品牌分类）、`competitors`（竞品）
- 平台配置：`platforms`（AI 平台）、`brand_platform_configs`（品牌平台配置）、`ai_gen_configs`（AI 生成配置）、`sentiment_configs`（情感配置）
- 提问：`prompt_groups`（提问分组）、`prompts`（提问）、`prompt_tags`（标签）、`prompt_tag_rel`（标签关系）
- 采集：`collect_shares`（分配采集分享）、`collect_share_batches`（分享批次）、`prompt_collect_batches`（提问采集批次）、`collection_runs`（采集运行）
- 回答：`answer_records`（回答记录）、`answer_mentions`（品牌提及）、`citations`（引用信源）、`domain_ranks`（域名排行）
- 内容：`articles`（文章）、`article_prompts`（文章-提问）、`article_tags`（文章标签）、`article_links`（发布链接）、`materials`（素材）、`style_profiles`（风格画像）、`verification_standards`（核验标准）、`article_formats`（参考格式）、`article_rule_configs`（文章规则）
- 指标：`metric_defs`（指标定义）、`metric_daily`（每日指标）
- 商品：`products`（商品）、`stores`（店铺）、`product_cards`（商品卡）、`product_card_answers`（商品卡-回答）
- 运营：`issues`（问题）、`reports`（报告）、`curiosity_questions`（好奇问题）
- 计费与审计：`billing_plans`（套餐）、`subscriptions`（订阅）、`credit_ledger`（积分流水）、`audit_logs`（审计日志）
- 安卓采集集群：`farm_devices`（设备）、`farm_host_tokens`（Host 令牌）、`farm_jobs`（任务）、`farm_enrollment_codes`（绑定码）、`farm_share_events`（分享事件）
- MCP：`mcp_tokens`（令牌）、`mcp_operation_logs`（调用日志）

## 配置

核心环境变量：

| 变量 | 说明 |
| --- | --- |
| `DATABASE_URL` | MySQL 连接串，本地开发必填 |
| `APP_HOST` / `APP_PORT` | 监听地址与端口，默认 `0.0.0.0:8088` |
| `APP_ROOT_PATH` | 反向代理子路径（生产为 `/geomonitor`） |
| `GEO_DATA_DIR` | 运行数据目录（分享快照、截图、浏览器 profile），Docker 挂载为 `/app/backend/data` |
| `SERVER_BROWSER_ENABLED` | 设为 `0` 时隐藏网页版服务器采集入口 |
| `GEO_DESKTOP_INSTALLER` | 桌面组件安装包的绝对路径 |

`.env`、数据库转储、API Key、登录态、诊断包与安装包均已加入 `.gitignore`，不要提交。

## 部署

生产环境为 `geo.zs-sy.com`（geo.zs-sy.com），服务器目录 `/geomonitor`，Docker Compose + Nginx。

```bash
python scripts/deploy_geo.py deploy --dry-run   # 预检：查看哪些文件不一致
python scripts/deploy_geo.py deploy             # 上传 + 重建镜像 + 重启 + 健康检查
python scripts/deploy_geo.py status             # 容器 / HTTP / 库表概览
python scripts/deploy_geo.py exec '<命令>'       # 在服务器执行命令
python scripts/deploy_geo.py put <本地> <远端>    # 上传单个文件
python scripts/deploy_geo.py putdir <本地> <远端> # 上传目录
```

凭据从 `E:/centerInfo/geo.zs-sy.com/` 读取（私钥 + 口令），不写入仓库。部署细节见 `deploy/README.md`。

## 测试

回归测试脚本可独立运行（多数使用临时 SQLite，不依赖本地 MySQL）：

```bash
python backend/scripts/test_records_export.py
python backend/scripts/test_share_snapshot.py
python scripts/test_qwen_share_citations.py
```

## 安全说明

- 生产环境务必修改默认数据库密码与管理员密码，并限制 `/admin` 访问
- 管理接口需要管理员 Bearer 令牌；平台凭据只在服务端使用
- 生产数据库转储、`.env`、私钥和登录态均不纳入版本管理

## 相关文档

- `deploy/README.md`：生产部署、服务器浏览器采集、桌面组件下载入口
- `desktop/README.md`：桌面小组件与安卓一键采集使用说明
- `docs/`：安卓采集系统、farm host、多设备方案等技术文档
