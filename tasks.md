# tasks.md · Ai-answerbit 项目交接文档

> 给协助开发的 AI / 新成员看的一页式说明。更新时间：2026-10-26（本轮迭代见第八节）

## 一、项目是什么

**Answerbit（GEO 监测平台本地版）**：监测品牌在各大 AI 平台（豆包/元宝/DeepSeek/千问/Kimi/文心/ChatGPT…）回答中的**曝光（提及率）、排名、引用信源、商品卡**表现，并提供内容优化闭环（素材库 → 文章 → 追踪引用）。

- 形态：FastAPI 后端 + 两个纯静态前端（前台 `/app/`、管理台 `/admin/`）
- 数据库：MySQL 8.4（本地 127.0.0.1:3306，库 `answerbit_geo`，SQLAlchemy 2.0 + pymysql）
- 启动：`backend/run.ps1` 或 `cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8088`
- 访问：前台 `http://127.0.0.1:8088/app/`，管理台 `http://127.0.0.1:8088/admin/`，接口文档 `/docs`（FastAPI 默认路径，非 `/api/docs`）

## 二、目录与关键文件

```
backend/app/
├── main.py            # FastAPI 入口；挂 /api(routers/api.py) 与 /api/admin(routers/admin.py) 两组路由
├── models.py          # SQLAlchemy 模型（Brand/Competitor/PromptGroup/Prompt/AnswerRecord/AnswerMention/Citation/MetricDaily/BrandPlatformConfig/AuditLog…）
├── database.py        # SessionLocal；读 backend/.env 的 DATABASE_URL
├── metrics.py         # ★ 唯一指标计算入口：exposure=mention/sample×100、avg_rank 仅被提及样本、score=0.6×exposure+0.4×rank_score、fluctuation=绝对差
├── recompute.py       # 重算命令（写库后必须触发，前端数字才会更新）
├── collector.py       # 采集框架：PlatformAdapter ABC + DemoAdapter + write_answer() 唯一写库入口 + run_collection()
├── collector_http.py  # API 直连适配器（OpenAI 兼容协议，读 brand_platform_configs.execution_config 的 endpoint/api_key/model/params）
├── collector_browser.py # 浏览器模拟适配器（Playwright，选择器配置化，截图归档 data/shots/）
├── migrate.py         # 可重入加列迁移
└── seed.py            # 演示数据（蒙牛品牌，含已知历史数据问题见下）
frontend/              # 前台（assets/app.js 是全部逻辑）
admin/index.html       # 管理台（单文件，内嵌 JS，含 AI采集设置/浏览器模拟/品牌管理/手动采集/试采）
文档/                  # 分析与使用文档（前后端数据对应分析、指标口径改造、采集使用说明）
data/                  # 运行时数据：states/（登录态）、profiles/、shots/（回答截图）
```

## 三、核心设计约定（改代码前必读）

1. **双源自洽**：`answer_records.mentioned/rank/sentiment` 一律从 `answer_mentions` 明细**推导**写库（`write_answer()` 内完成），禁止两处分开造数据——历史教训：seed 时代造出 432 条两表矛盾。
2. **指标只从 metrics.py 算**：任何页面数字变化都要走 `recompute`，不要在接口里现算聚合。
3. **采集三通道同口径**：demo / http / browser 都输出 `RawAnswer`，品牌命中统一用 `collector.parse_mentions()`（名称+别名、长别名优先、按首次出现位置定 rank）。
4. **平台配置按品牌隔离**：`brand_platform_configs.execution_config` = `{model, endpoint, api_key, params, chat_url, selectors, storage_state…}`，API 通道和浏览器通道都从这读。
5. **所有后台写操作记 audit_log**（操作人暂取唯一用户 yinfan）。
6. **前端是单文件内嵌 JS**，改完刷新即可，无需构建；后端改完要重启 uvicorn。
7. **本机开发习惯**：curl 本地必须加 `--noproxy '*'`（系统代理会 502）；Python 用 `"D:/installation program/Python310/python.exe"`；MySQL 里 `rank` 是保留字，SQL 要反引号。
8. **静态资源禁用缓存**：`main.py` 的 `SafeStaticFiles` 已加 `Cache-Control: no-store`。改前端仍建议 Ctrl+F5；"改了没生效"先怀疑后端旧进程，而不是缓存。
9. **交互统一走自建组件**：原生 `confirm()` / `prompt()` 位置固定在浏览器左上角、样式不可控，已全部替换为居中 `uiConfirm(message, {title, okText, cancelText})`（支持多行）和居中弹窗（`openBrandModal` / `openPromptModal` / `openGroupModal` / `openMaterialModal` / `openCollectLogModal`）。新增交互不要再引入原生 confirm/prompt。
10. **弹窗防叠加**：关闭遮罩必须 `document.querySelectorAll("#xxMask").forEach(m => m.remove())`，只删第一个会导致 `getElementById` 命中旧弹窗的旧字段（曾因此出现 status/tags 提交错值）。
11. **8088 只能有一个实例**：`start.bat` 会先 `taskkill` 端口占用者再启动。多实例会互相抢端口，并出现"改了不生效"的假象。

## 四、当前状态（2026-10-26）

已完成：
- 指标口径统一（三处入口收敛到 metrics.py）+ 幂等重算 `python -m app.recompute`
- /admin 全模块增删改（分组/提问/竞品/商品卡/素材/文章/报告/问题/品牌）+ 审计日志
- 多品牌：新增/切换/编辑/软删除（至少保留一个），选中品牌存 localStorage，全站数据按品牌联动
- 监测平台按品牌启停（PATCH /api/admin/brands/{id}/platform-configs/{code}，缺配置自动补建）
- 采集三通道：demo（本地模拟）、API 直连（OpenAI 兼容，Kimi 实测跑通）、浏览器模拟（Playwright，选择器已加固）
- 管理台「AI 采集设置」「浏览器模拟」运维页（doctor 自检、一键安装、登录态快捷生成）
- **试采（单平台 3 条验证）**：后台任务 + 日志滚动弹窗，自动跳过 test/测试类提问
- **单条提问抓取**：提问行「AI抓取 / 浏览器抓取」按钮，后台任务 + 同款日志弹窗，每平台采完即入库
- **素材库**：支持上传文档（txt/md/csv/pdf/docx/xlsx 自动提取正文）与登记网址 + 手动「网站抓取」
- **后台侧边栏重构**为四组（概览 / 品牌 / 数据与优化 / 交付与治理），删除计费与额度、清理死代码
- **全部删除类操作改为居中确认框**；提问删除带"关联采集记录数 + 提及/引用明细"预检与级联物理删除
- **2026-10-27 全库业务数据已清空**（用户决定）：19 张业务表归零，只保留 2 个品牌（蒙牛 / 新华三）+ 15 条平台配置 + 平台字典 + 用户/团队/套餐。清空前全量备份在 `文档/备份/清空前全量备份_20261027.json`（30 表 / 6118 行，可按表还原）。当前系统处于"空库可采集"状态。

## 五、待办（按优先级）

- ~~**P0 竞品趋势线口径 bug**~~ **已于 2026-10-27 修复**：`metrics.py` 新增 `_brand_name_metric()`，`mention_stats()` 检测到 `competitor_name` 时改走该函数——分母仍是同一批回答记录（可横向比较），分子取 `answer_mentions.brand_name` 的**去重记录数**，排名取明细 rank 均值。`competitor_metrics()` 一并改为复用该函数（顺带修掉重复行未去重的隐患）。修复后蒙牛/伊利/光明三条线已分离（例：10-26 蒙牛 71.43 / 伊利 78.57 / 光明 71.43；10-23 蒙牛 78.95 / 伊利 100 / 光明 84.21）。
- ~~**P0 历史 322 条双源矛盾**~~ **已于 2026-10-27 随清库消解**：旧数据已整体删除，不再存在双源不一致问题。`GET /api/meta/quality` 现在返回 `total=0, ok=true`；之后只要坚持"采集写库只走 `write_answer()`"，就不会再产生矛盾。
- **P1 演示数据同质（已随清库作废，但 seed.py 仍在）**：`seed.py` 会给每条回答塞伊利(第2名)/光明(第3名)。库已清空，**不要再次执行 `python -m app.seed`**，否则这批假数据会重新灌入。需要演示数据时应改为从真实采集结果取样，或重写 seed 的分布逻辑。
- **P1 采集定时调度**：目前手动触发。建议加每日定时（Windows 计划任务或 APScheduler），按 `brand_platform_configs` 频率调度，失败记 issues。
- **P1 真实平台适配校准**：浏览器适配器已加多级兜底（textarea → contenteditable、按钮 6 秒未命中自动回车、失败自动截图到 `data/shots`），但豆包等真实 DOM 仍需按截图校准 selectors。
- **P2 素材全文预览**：列表只显示"已提取正文（N 字）"，无查看入口；建议加「查看」弹窗展示 `content`。
- **P2 删除类提示统一**：提问已做"关联数量 + 明细"预检，竞品/素材/商品卡/文章/报告仍是简单确认，可按需对齐。
- ~~**P2 剩余原生 prompt()**~~ **已于 2026-10-27 完成**：两文件各新增通用 `uiForm(fields, opts)` 居中表单弹窗（必填校验、Enter 提交、点遮罩取消），前台另加 `uiConfirm`。替换完毕：后台新增竞品/新增商品卡/修改价格，前台新增品牌（3 连问并 1 个表单）/删除品牌（红色危险按钮）/编辑品牌。两个文件已无任何原生 prompt/confirm/alert。
- **P2 前端 5 个筛选器是 toast 占位**（状态/分组/平台等），需实装。
- **P2 API Key 明文存库**：execution_config 里的 api_key 未加密，多团队使用前需加密存储或环境变量引用。
- **P1 分享链接补填记录的情感未判定**（2026-11-04 发现，详见 9.106-1）：分享链接补填链路不走 AI 自动打标，列表「情感」列永远「未判定」。三条新华三记录（1793762823782578346 / 1793762790880111003 / 1793762770119023073）待后台补跑 `POST /api/admin/records/{id}/relabel`。长期方案：collect_share / mcp_api 写完正文后自动触发一次打标。
- **P1 分享页截图不全**（详见 9.106-2）：`admin.py::_capture_share_screenshot()` 固定 1280×720 视口且非 full_page，长回答下半截被裁掉。待改 `full_page=True`（或按内容加高视口）+ 渲染完成判据替代固定 4.5s，然后对存量记录重截。
- **P2 分享页抓取清理规则固化**（详见 9.106-3~5）：豆包 insert_text 不拼正文、DeepSeek [-N](url) 碎片转 citations、千问 UI 尾巴/乱码剔除、prompt_id 自动匹配同品牌提问——目前这些全靠人工用 MCP 逐条修，应收进 collect_share 采集器。
- **P3 issues/reports/competitors 前台无页面入口**；商品卡缺时间序列（触发率无法算）。

## 六、密钥与凭证

| 项 | 值 |
|---|---|
| 私钥地址（ED25519，项目专用，**不在 git 内**，.keys/ 已 gitignore） | `D:\htdocs\Agent-Ai\Ai-answerbit\.keys\id_ed25519` |
| 公钥 | `ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIKx3S3xmPY399LHjBjQWwOIS5RgToaNjP8pMSJiAk/Vl ai-answerbit-dev` |
| 指纹 | `SHA256:5fpNdb8EBYRzPabvPTnv2VP9GXZl+uUbqOQbn511VsU` |
| 数据库凭证 | `backend/.env` 的 `DATABASE_URL`（值不入库，.env 不提交） |
| AI 平台 API Key | 存于数据库 `brand_platform_configs.execution_config`（后台「AI 采集设置」填写），未入库文件 |

> 安全规则：私钥内容**永远不写进任何文档/代码/提交**，只引用路径；把公钥加到目标服务器 `~/.ssh/authorized_keys` 后即可用 `ssh -i <私钥地址> user@host` 免密访问。密钥当前无 passphrase。

## 七、给协作 AI 的快速上手

1. 读本文 → 起：`cd backend && python -m uvicorn app.main:app --host 127.0.0.1 --port 8088`
2. 改指标逻辑 → 只动 `metrics.py`，跑 `python -m app.recompute` 验证
3. 加采集平台 → 实现 `PlatformAdapter` 子类 + `register_adapter()`，不要绕过 `write_answer()`
4. 改管理台 → `admin/index.html` 单文件，注意 JS 语法用 `node -e "new Function(...)"` 自检
5. 数据问题先跑 `GET /api/meta/quality` 看 consistency

## 八、本轮迭代明细（2026-10-25 ~ 10-26）

### 8.1 后端改动

| 文件 | 改动 |
|---|---|
| `collector.py` | 新增 `TEST_PROMPT_HINTS` / `is_test_prompt()` / `split_test_prompts()`：试采与带 limit 的采集优先取正式提问，日志写明跳过了哪些 test/测试/勿删类提问；`run_collection()` 按 `Prompt.platforms` 过滤并优取正式提问；`run_single_prompt(prompt_id, adapter, log_fn)` 支持日志回调，逐平台"抓取 → 命中 → 已入库" |
| `collector_browser.py` | 输入框多级兜底（配置选择器 → `textarea` → `[contenteditable=true]`，5 秒内报清晰错误）、发送按钮 6 秒未命中自动改回车、失败自动截图到 `data/shots/` |
| `routers/admin.py` | 见 8.2 接口清单；`update_platform_config` 改为**合并写入**（空值不覆盖已存 api_key） |
| `metrics.py` | 新增 `prompt_batch_stats()` / `prompt_batch_trend()` 批量算指标与 7 天趋势（消除 N+1） |
| `routers/api.py` | `/prompts` 改为批量预取指标/趋势/标签/分组名，实测 1.1s → 37ms |
| `main.py` | `SafeStaticFiles` 加 `Cache-Control: no-store` |
| `migrate.py` | 声明 `("prompts", "platforms", "JSON NULL")`，启动自动加列 |

### 8.2 新增/变更接口（均在 `/api/admin` 下）

| 接口 | 作用 |
|---|---|
| `POST /collector/prompt/run` + `GET /collector/prompt/run/status` | 单条提问抓取（adapter=http/browser），后台任务 + 轮询，防并发重复跑 |
| `POST /collector/try/start` + `GET /collector/try/status` | 试采：最多 10 条、逐行日志、跳过测试类提问 |
| `GET /prompts/{id}/deletion-impact` | 删除预检：返回 answers/mentions/citations 计数 + `mention_names` / `cite_domains` 明细 |
| `DELETE /prompts/{id}` | **物理删除**并级联清理 `answer_records` / `answer_mentions` / `citations` / `prompt_tag_rel`，返回各表删除数 |
| `POST /materials/upload` | multipart 上传，txt/md/csv/pdf/docx/xlsx 自动提取正文（≤20MB；解析失败按"仅文件"存，`parse_status=0`） |
| `POST /materials/url` | **只登记网址**（`content` 空、`parse_status=0`），不抓取 |
| `POST /materials/{id}/fetch` | 按登记网址抓取正文并**覆盖** `content`（`parse_status=2`，失败=3） |

> 依赖变化：为解析 PDF 新装 `pypdf`（6.21.2）到 `D:/installation program/Python310`。`python-docx` / `openpyxl` 为原有依赖。网页抓取用标准库 `urllib.request` + 自写 `HTMLParser`（`_TextExtractor`），**未引入 requests/bs4/Playwright**；urllib 严格校验 HTTPS 证书，裸域名证书不匹配（如 `mengniu.com`）会直接失败，属预期行为。

### 8.3 前端（admin/index.html，单文件）

- 侧边栏重构为四组：**概览** / **品牌**（品牌和竞品、用户提问、回答记录）/ **数据与优化**（内容管理、素材库、商品GEO）/ **交付与治理**（问题中心、报告中心、操作日志），删除"计费与额度"及配套死代码。
- 品牌 / 提问 / 分组 / 素材 / 采集日志全部改为**居中弹窗**；`uiConfirm` 支持 `{title, okText, cancelText}` 与多行文本。
- 提问明细表：删「标签」列 → 加「**模型配置**」列（蓝色 chip 显示所选平台，空=全部平台）；编辑弹窗删标签输入，改「模型配置」联动展示区，提交不再传 tags。
- 提问行新增「AI抓取 / 浏览器抓取」，与试采共用 `openCollectLogModal()` 日志弹窗（深色终端风、逐行滚动、结束提示"完成 · 入库 N 条回答"）。
- 补 `multiLineTrend()` + `bindMultiLineHover()`：后台多品牌趋势折线 + 悬停 tooltip/十字线；自家线固定蓝 `#4f6ef7`，竞品配色与前台 `frontend/assets/app.js` 对齐。
- 「AI 采集设置」内置 `PLATFORM_DEFAULTS`（10 平台正式 endpoint/model/params），新增「模型」列可编辑；保存时留空自动填默认并回显。
- 素材库：新增弹窗两个选项卡「上传文档 / 添加网站」；行内新增「网站抓取」按钮（仅网站类素材），执行前提示"将覆盖现有正文 N 字，不可恢复"；解析状态显示修正为 已解析=绿 / 解析失败=红 / 待解析=黄，内容列显示正文长度。
- 顶栏品牌切换箭头 `▾` → `▼`（14px 主色加粗，展开旋转 180°）；切换品牌时同步更新 `state.brand` 与顶栏名称/头像。
- 浏览器模拟采集页移除了"选择平台多选 + 开始执行"整块及死代码，浏览器采集改走「单条抓取」与「一键测试采集」。

### 8.4 数据操作记录（可回溯）

- 删除蒙牛 6 条跨品类提问（筋膜枪 / 骑行装备 / 健身餐 / 瑜伽垫 / 家用跑步机 / 运动手表），连带 190 条回答、567 条提及、369 条引用、6 条 `prompt_tag_rel`。
  - 备份：`文档/备份/删除跨品类提问_20261026.json`（含完整回答原文，可还原）
  - 结果：提问 35→29，样本 1098→908，曝光 63.48%→**64.65%**，均排名 2.39→2.48
  - 保留「健身人群喝什么蛋白粉比较好」（蒙牛有运动营养产品线）
- 修正 `brand_platform_configs` 中「蒙牛 × kimi」过期模型：`moonshot-v1-8k` → `kimi-k2.6`，并清空 `params`（新模型**只允许 temperature=1**，传 0.7 直接 400）。
  - ⚠️ SQLAlchemy JSON 列**原地改 dict 再 commit 不生效**，必须 `copy.deepcopy` 后整体重新赋值。

### 8.5 踩过的坑（省下后来者的时间）

| 现象 | 根因 / 解法 |
|---|---|
| 页面提示"已删除"但记录还在 | 旧逻辑：有采集记录只转停用；现已改物理删除 + 级联清理 |
| `POST /materials/upload` 返回 **405** | 后端仍是旧进程；FastAPI 把 `/materials/upload` 路径匹配到 `DELETE /materials/{material_id}` 上。重启即可 |
| 改了前端没变化 | 多为后端旧进程 / 浏览器缓存；已加 `no-store`，重启用 `start.bat`（会先杀端口） |
| `start.bat` 重启无效 | 旧版检测到端口占用就 `exit`；已重写为 4 步：检查 Python 与依赖 → 检查 MySQL → 杀 8088 并轮询端口释放 → 启动并打印最近改动文件 |
| 弹窗关闭后仍能 `getElementById` 拿到旧字段 | 遮罩只 `remove()` 了第一个；统一改 `querySelectorAll(...).forEach` |
| Kimi 报 `model not found` / `invalid temperature` | 模型名过期（现用 `kimi-k2.6`）；新模型禁传 temperature |
| 试采日志报 `x.name` 不存在 | `Mention` 字段是 `brand_name`，日志拼接笔误已修 |
| 浏览器抓取 90 秒超时 | 默认 `button[type=submit]` 在豆包不存在；已加兜底与失败截图 |

### 8.6 建议下一步（按性价比）

1. 修 §五 的 **P0 竞品趋势口径**（`mention_stats` 按 `brand_name` 从 `answer_mentions` 统计），配 §五 P1 的演示数据打散，后台三条线即刻可分。
2. 素材「查看全文」弹窗（数据已全在 `materials.content`，改动很小）。
3. 剩余原生 `prompt()`（竞品/商品卡/价格）换居中弹窗，保持交互一致。
4. 定时调度（P1），让数据自动积累，趋势图才有意义。

## 九、2026-10-27 迭代（管理台）

### 9.1 风格画像
- 新表 `style_profiles`（按品牌隔离）：名称/适配平台/内容类型/意图/结构骨架/实体口径/证据规则/语言边界/篇幅/评分表/提示词模板/状态。
- 接口 `/api/admin/style-profiles`：列表/新建/详情/更新/删除，同品牌内名称去重，写操作记审计。
- 前端：侧边栏「内容画像」→「风格画像」，列表/详情/编辑三视图；品牌页原素材卡片同步替换为画像摘要。
- 原素材功能入口撤下，`/api/admin/materials` 与前端函数保留，需要时把 `views` 映射改回即可。

### 9.2 内容管理（文章）
- `articles` 新增 `article_state`（draft/publishing/adjusted/generating/failed/published/user_created…）与 `publish_url` 等列，旧 `status` 保留不动。
- 接口：`/articles/import-local`、`/articles/import-published`、`/articles/domain-ranking`、`/articles/generate`（后台任务 + `/articles/generate/status` 轮询）。
- 前端：状态 Tab + 标题搜索 + 文章卡片流 + 右栏（标签/引用域名 Top10）+ 新建文章三入口弹窗（AI 生成 / 导入本地 / 导入已发布）。

### 9.3 AI 生文设置（本轮新增）
- 新表 `ai_gen_configs`（按品牌），与采集配置 `brand_platform_configs` **分开**：采集关心"平台答了什么"，生文关心"用哪个模型写稿"。
- 平台目录内置在 `routers/admin.py` 的 `GEN_PROVIDERS`（13 个）：接口地址/模型/参数全部预置，用户只填 API Key。
  - 国内：DeepSeek、通义千问、豆包（方舟）、Kimi、智谱 GLM、腾讯混元、文心千帆、MiniMax、阶跃星辰
  - 海外：OpenAI、Gemini、Claude（经 OpenRouter 兼容网关）＋ 自定义（任意 OpenAI 兼容网关）
- 接口：`GET /api/admin/ai-gen-configs?brand_id=`（目录默认值 + 已存值合并）、`PUT .../{code}`（留空字段用预置值；`api_key` 留空=不清除，`clear_key=true` 才清）、`POST .../{code}/test`（真实发一次极短请求校验连通性）、`DELETE .../{code}`（重置为预置值）。
- 生成链路：`_resolve_llm_config()` 优先取 `ai_gen_configs`，回退 `brand_platform_configs`；`/articles/generate` 未指定平台时先选"启用且已填 Key"的生文平台（按 `updated_at` 倒序）。
- 前端：侧边栏「设置」组新增「AI 生文」，表格逐行预填接口/模型/参数，API Key 只留空待填，行尾「保存 / 测试 / 重置」；生成文章弹窗新增「生文模型」下拉。
- 踩坑提醒：Kimi 现行模型只允许 `temperature=1`，故其预置 `params` 为空；MiniMax 预置参数不含 `top_p`；豆包可填推理接入点 `ep-xxx` 当模型名。

### 9.4 品牌级核验标准 + 批量提问导入（本轮新增）
- `brands` 新增 `verification_standard`（TEXT）列；接口 `GET/PUT /api/admin/verification-standard?brand_id=`，保存记审计。
- 内容管理页头新增「核验标准」按钮：居中弹框预览/编辑（空值时预填 E-E-A-T v2.1 默认模板），保存后注入 AI 生成提示词（【核验标准（品牌级）】逐项自检，目标 90+；画像评分表作为兜底）。
- 已为新华三导入 17 条 AI 基础设施选型提问（新分组「AI基础设施选型」），提问总数 3→20。

### 9.5 发布平台追踪（已追踪 / 已发布平台监控，本轮新增）
- 新表 `article_links`：文章发布链接登记（brand_id / article_id / platform / platform_name / url / status / brand_mention / check_count / last_checked_at / last_message）。
- 「已追踪」的定义：把文章发布到各平台后，通过「关联文章链接」把 URL 登记进来；登记第一条链接后文章状态自动 draft/publishing → tracked。
- 平台自动识别：按 URL 域名映射 13+ 平台（知乎/微信公众号/头条/百家号/搜狐/CSDN/掘金/简书/网易/新浪/腾讯新闻/51CTO/电子发烧友）；命中 `brands.website` 配置的域名识别为「官网」（已为新华三配置 h3c.com）。
- 监控实现：`POST /articles/links/{id}/check` 真实抓取页面（UA 模拟浏览器，12s 超时，读 400KB）：HTTP 200 → ok，并检查正文是否包含品牌名（brand_mention）；403/412/418/429 → blocked（反爬拦截，提示人工核验）；其他 → unreachable。`POST /articles/{id}/links/check-all` 批量检测。
- 接口：`GET/POST /articles/{id}/links`、`DELETE /articles/links/{id}`、`POST /articles/links/{id}/check`、`POST /articles/{id}/links/check-all`；`/api/articles` 列表附带 `track` 摘要（platforms 去重合并 published_platforms、link_count、ok_count、mention_count、last_checked_at）。
- 前端：状态映射新增「已追踪」(绿) + 独立 Tab；卡片右侧新增区块（近30天引用数字 / 已发布平台 (N) / 平台标签 / 「关联文章链接」「+ 关联链接」按钮）；弹窗内可登记 URL、单条/全部检测、查看检测结果与次数、删除链接；卡片左下显示「监控 x/y 可达 · n 命中品牌」。
- 实测：官网 h3c.com → ok + 命中「新华三」；知乎 → blocked (HTTP 403) 优雅降级提示。

### 9.6 文章评分（本轮新增）
- `articles` 新增 `quality_score`（INT NULL）/ `quality_reason`（VARCHAR 500），migrate.py 补列。
- 评分逻辑 `_score_article()`：按品牌核验标准（空则用 E-E-A-T v2.1 兜底）让 AI 输出 {"score": 0-100, "reason": "≤80字依据"}，正则+JSON 双重解析。
- 平台选择：显式指定优先；否则按候选列表（AI 生文启用有 Key 按最近配置 → 采集配置）**逐个尝试**，坏 Key（如新华三失效的 qwen 401）自动换下一个，全部失败返回可读 400。
- 接口 `POST /articles/{id}/score`；AI 生成完成后自动评分并写入生成日志（失败不阻断）。
- 前端：卡片标题行评分徽章（≥90 绿 / ≥80 蓝 / ≥70 黄 / 其余红，悬停显示依据）+ 操作行「评分」按钮；详情弹窗显示评分与依据。
- 实测：deepseek 给「新华三云网安一体化实践」评 88 分，依据含扣分点（IDC 数据无法核实等）。

### 9.7 生成评分闭环（目标 90 分）+ 追踪文案澄清（本轮新增）
- 闭环：生成 → 评分 → <90 分时把上一稿 + 扣分依据 + 核验标准喂回 LLM 修订，最多 3 稿，取最高分入库；评分链路故障时保底入库当前稿。门槛常量 `ARTICLE_TARGET_SCORE = 90`。
- 生成日志逐轮输出：每稿字数、评分、扣分依据；3 稿仍不达标时提示人工润色后重评。
- 修复：session 关闭后访问 art.content 触发 DetachedInstanceError（收尾日志移入 with 块，先取 final_chars）。
- 实测（deepseek，无素材）：3 稿分别 88/88/88，每轮扣分点逐轮不同（IDC 数据无出处 → 标题关键词弱 → SLA 未溯源），最终取最高 88 分入库。结论：纯靠模型自评到 90+ 不稳定，90+ 通常需要真实素材支撑（把知识库素材勾上再生成）。
- 追踪弹窗文案改为回答「自己生成的文章为什么还要监控」：监控对象是发布链接在第三方平台的存活状态（拒审/折叠/限流/删除），品牌命中是页面真实渲染的辅助信号。

### 9.8 关联 Query 自绘下拉（本轮新增）
- 问题：创建/详情弹窗的关联 Query 用原生 select，20 条 query 时下拉超出屏幕底边，最后几条选不到。
- 方案：`mountQueryDropdown()` 自绘组件——值存隐藏 input（外部 .value 取值逻辑不变）；列表 max-height 260px 内部滚动；顶部搜索框（按提问/分组过滤）；下方空间 <320px 自动向上弹；点击外部收起，弹窗关闭时自动解绑 document 监听。
- 应用两处：新建文章弹窗 #ac_query（必选门控逻辑不变，onSelect 回调触发）、文章详情弹窗 #art_query（支持「不关联」空选项、回显已关联值）。

### 9.9 本地上传导入 + 链接自动抓取（本轮新增）
- 「导入本地文章」改为上传界面：拖拽/点选文件（txt/md/csv/pdf/docx/xlsx，≤20 个），`POST /articles/import-files`（multipart）逐个解析入库（复用 _extract_doc_text），文件名去扩展名作标题，摘要取正文前 120 字，状态待发布、强制关联 Query；解析失败的单文件报出不挡其他。
- 「导入已发布文章」加「🔄 抓取链接信息」：`POST /articles/fetch-url` 真实抓取页面，回填页面标题（去平台后缀）与正文纯文本（过滤 <8 字碎屑行，≤2 万字），并按域名自动选中发布平台（含 brands.website → 官网）；标题/正文回填后仍可编辑。反爬/JS 渲染提取不到正文时给可读提示。
- 坑：后台启动命令末尾不能加 `&`（shell 退出进程被回收）。

### 9.10 发布平台全量渠道 + 自定义平台（本轮新增）
- 问题：导入已发布弹窗的发布平台下拉只硬编码 5 项（头条号/百家号/搜狐号/知乎/官网），其他渠道（微信公众号/CSDN/掘金/网易号/雪球等）无法选择。
- 方案：下拉改为与追踪识别一致的 14 个平台（微信公众号/今日头条/百家号/知乎/搜狐号/网易号/新浪看点/腾讯新闻/CSDN/掘金/简书/51CTO/电子发烧友/官网）+「其他平台（手动填写）」；选「其他」显示文本框自由输入平台名（如 雪球/36氪/虎嗅），空则存「其他平台」。
- 共享清单：新增 backend/app/platforms.py（LINK_PLATFORMS + PLATFORM_LABEL + platform_label()），admin.py 识别与 api.py 展示共用；import-published 存中文名（code 翻译/自定义名原样）；api.py 合并 published_platforms 时翻译历史 code（卡片上 guanwang→官网）。
- 抓取联动：fetch-url 识别为 other 且平台名非「其他平台」时，自动切到「其他」并回填名称。
- 实测：publish_platform="雪球" 入库原样保存、卡片显示「雪球」；历史 guanwald→官网 翻译生效；测试数据已清理。

### 9.11 侧栏卡片改名（本轮新增）
- 内容管理右侧「文章引用域名排行」→「AI 引用域名排行」，避免误读为“发布文章被引用”；标题加悬停说明（数据来源：AI 采集时各 AI 引擎回答本品牌提问所引用的信源域名）。
- 数据链路说明：citations 表 ← collector.py 采集 AI 回答时抽取的引用（域名/URL/标题）← AI 采集任务；与文章发布无直接关系。

### 9.12 品牌级默认采集平台（本轮新增）
- 用户提问页「提问明细」标题栏，「＋ 新增提问」左侧新增「采集平台」按钮：弹窗勾选渠道（ChatGPT/Claude/DeepSeek/豆包/Gemini/Kimi/Perplexity/千问/文心一言/腾讯元宝，来自 platforms 表）保存。
- 存储：brands.collect_platforms（JSON，空 = 跟随「AI 采集设置」启用的全部平台），PUT/GET /collect-platforms（过滤未知 code、去重保序）。
- 采集优先级（collector.py 两处）：提问勾选 platforms > 品牌默认 collect_platforms > 品牌启用全部平台。
- 提问概览「覆盖平台」由硬编码改为真实数据（有默认显示默认渠道名，否则显示「全部启用平台」）。
- 实测：保存 [deepseek,doubao,qwen] 回读一致；清空恢复跟随全部。

### 9.13 采集平台「同时应用到全部提问」（本轮新增）
- PUT /collect-platforms 新增 apply_all：为 true 时清空该品牌全部提问的 platforms（让所有提问统一跟随品牌默认），返回 cleared_prompts 条数。
- 弹窗新增勾选「同时应用到全部提问」（默认勾选），保存后 toast 提示统一了多少条。
- 一次性数据统一：新华三品牌默认设为 [deepseek, doubao, qwen]，并 apply_all 清空 4 条提问的单独配置 → 20 条提问全部一致。
- 说明：「模型配置」列优先级 = 提问单独勾选 > 品牌默认 > 全部平台；统一后每行显示同一组渠道。

### 9.14 采集日志卡死排查与修复（本轮新增）
- 现象：浏览器抓取日志停在「[deepseek] 采集中…」36 分钟不更新。
- 根因：后台重启把内存里的 PROMPT_RUN_JOB 连同执行线程一起杀掉（日志 22:26:18 正逢本轮 apply_all 改动重启）；前端轮询请求失败只 clearInterval 不改状态，徽章永远停在「采集中…」。deepseek 浏览器配置本身齐全（chat_url/登录态/选择器）。
- 修复：pollPromptRun 增加 idle 分支（提示「任务已中断（后台服务重启过）」）与请求失败分支（「连接中断」标红）；生文日志弹窗同步加 idle 分支。纯前端改动。
- 提醒：采集/生文任务状态都在内存，重启后端=中断在跑的任务；重启前确认没有任务在跑。

### 9.15 移除提问弹窗内的单条采集平台配置（本轮新增）
- 编辑/新增提问弹窗删掉「采集平台」勾选区与联动的「模型配置」展示区；采集渠道统一由提问明细标题栏的「采集平台」按钮管理。
- 保存提问时 platforms 恒为空数组（清空单条覆盖，全部跟随品牌默认）；弹窗内加提示文案说明渠道统一在「采集平台」设置。

### 9.16 提问批量采集（勾选 + AI采集/浏览器采集按钮）（本轮新增）
- 提问明细表首列加勾选框（表头全选），标题栏新增「AI采集」「浏览器采集」按钮（位于采集平台左侧）。
- 后端 PromptCollectRequest 支持 prompt_ids 批量：_bg_prompt_run 逐条调用 run_single_prompt，单条失败不中断整批，汇总 records/citations/failed；校验空选与无效 ID。
- 前端 collectSelected(adapter)：取勾选 id → 打开既有采集日志弹窗 → POST prompt_ids → pollPromptRun 轮询，日志逐条输出「[i/n] 提问内容」。

### 9.17 提问明细表头调整（本轮新增）
- 表头「提问」文字去掉；「AI采集」「浏览器采集」按钮从卡片标题栏挪到表头原「提问」位置（紧邻勾选框列），勾选后顺手点击采集。标题栏只保留「采集平台」「＋ 新增提问」。

### 9.18 十万个为什么题库 + 采集随机探针（本轮新增）
- 新表 `curiosity_questions`（id/question/category/enabled/used_count/last_used_at/created_at），启动时 create_all 自动建表；首次访问题库接口或首次抽题时自动导入内置 156 条种子（8 类：天文宇宙/地球气象/动物植物/人体健康/生活饮食/科技物理/历史人文/社会常识），幂等。
- 抽题策略：只在 enabled 中抽，取 used_count 最小的一批再随机 → 全库轮完才重复，不会老抽同一道。
- 探针采集 `collector.run_curiosity_probe(brand_id, adapter)`：用与正式采集同一条通道（AI 接口/浏览器）问一次，日志记录字数与品牌命中；**不调用 write_answer、不写 citations、不触发 metrics 重算**，只回写题目的 used_count。
- 触发：批量采集（`POST /collector/prompt/run`）提交条数 ≥3（即「超过2个」）时，整批跑完自动插一道随机题，日志以「🎲 随机探针提问（不入库）」开头；探针失败不影响整批结果。
- 接口：`GET/POST /curiosity-questions`、`DELETE /curiosity-questions/{id}`、`POST /collector/curiosity/probe?adapter=&brand_id=`（手动试跑）。
- 实测：题库 156 条导入成功；探针抽到「为什么手机能定位？」→ deepseek 回答 958 字、未提及品牌；answer_records 5→5、citations 9→9（未入库）；题目 used_count=1。doubao/qwen 因未配接口地址被跳过（探针同样只告警不中断）。

### 9.19 混淆提问改为「每 3 个 query 插一道」+ 题库扩充迷惑向（本轮修正）
- 触发点调整：不再是整批结束后补一道，而是**每采完 3 个 query 立刻插一道随机「十万个为什么」**（循环内 idx % CURIOSITY_PROBE_EVERY == 0，常量 CURIOSITY_PROBE_EVERY=3；原 CURIOSITY_PROBE_MIN 废弃）。尾部不足 3 条不插。
- 统计输出：完成汇总新增「混淆提问 N 道（不入库）」，stats 增加 probes / probe_questions。
- 题库扩充：新增「奇趣冷知识」「迷惑行为」两类共 60 条（方便面为什么是弯的、手机为什么只剩1%还能撑、为什么总在出门后才发现没带钥匙…），总数 156 → 216。
- ensure_curiosity_library 改为增量同步：题库为空全量导入，已有数据只补 WHY_SEED 里新增的题（后续加题无需手写迁移）。
- 管理接口补充：`PATCH /curiosity-questions/{id}`（改题/启停）、`PATCH /curiosity-questions?enabled=&category=`（按分类批量启停，可整类停掉正经科普题让抽题更迷惑）。
- 验证：7 条 query 桩测试 → 第 3、6 条后各插一道，第 7 条后不插；题库 216 条（新增 60）；分类批量启停返回 updated=16。

### 9.20 浏览器采集正文提取修复（豆包抓到侧边栏导航）（本轮新增）
- 现象：回答详情里「AI 回答原文」是「提问 + 今天 23:56 + 对话 / 图像生成 / PPT 生成 / 帮我写作 / 视频生成…」，即豆包侧边栏导航被当回答入库。
- 根因两条：① 豆包聊天区在 `/chat/local_xxx` iframe 内，外层 `main` 只有侧边栏，而配置 answer="main"、兜底链也含 main，直接 inner_text 就拿到整站导航；② 采集时弹出了**语义验证**（"请选择所有符合上述描述的图片，并拖拽到下方"），旧关键词没覆盖，于是不报错、空变等到超时后把侧边栏落库。
- 修复（collector_browser.py）：
  1. 跨 frame 抓取：`_answer_scopes()` 把 page 与 `/chat/` 子 frame 都纳入候选；`_extract_answer(page, query)`、`_wait_answer`（新增 `_answer_len`）改为跨 frame。
  2. 正文清洗 `_clean_answer()`：剔除 UI_CHROME_LABELS（对话/新对话/图像生成/PPT 生成/帮我写作/视频生成/录音转写/音乐生成/更多/专家…）、时间戳正则（今天 23:56、23:56、2026-10-27）、以及回显的提问行，返回 (正文, 剔除行数)。
  3. 选择器打分：多选择器 × 末尾 3 个节点，score = 长度/(1+剔除行数*0.8) + 后位加权；泛容器（main/body/div）排最后且必须靠清洗胜出；清洗后 <20 字直接跳过；全空才报错。
  4. 风控增强：关键词补「请选择所有符合/拖拽到下方/请按住滑块/语义推理/验证码…」；新增可见验证 iframe 判定（JS 取可见 iframe 的 src，命中 verifycenter/captcha、verify.zijieapi.com、captcha/v2、geetest 等）。注意：只认**可见** iframe，否则页面预加载的隐藏验证 iframe 会误杀正常采集（千问曾因此被误判）。
- 数据清理：删除 2 条豆包导航垃圾记录（含 mentions/citations）并重算指标；清理后剩 15 条均为 700–2200 字真实回答。
- 实测：千问浏览器采集 → 397 字干净正文；豆包打开历史会话 → 1228 字正文（"已完成思考，参考 12 篇资料…"）提取正确；豆包新发问当前仍触发语义验证 → 立即报「触发了平台风控」不再入库（该账号风控期，需等冷却或换登录态）。
- 遗留：`backend/diag_doubao.py` 为诊断脚本（列出 iframe 与候选容器、检测验证弹窗），后续平台适配可复用。

### 9.21 AI 采集不插「十万个为什么」探针（本轮修正）
- 需求：混淆探针只在浏览器采集时使用（拟人化、降低风控），AI 接口采集走直连 API，不需要混淆。
- 改动（`routers/admin.py`）：条件由 `idx % CURIOSITY_PROBE_EVERY == 0` 改为 `job["adapter"] == "browser" and idx % CURIOSITY_PROBE_EVERY == 0`。
- 启动日志区分：浏览器采集提示「每 3 条插入一道十万个为什么混淆提问（不入库）」，AI 采集提示「AI 采集不做十万个为什么混淆提问」。
- 浏览器采集行为不变：仍是每采完 3 个 query 插一道，尾部不足 3 条不插，探针回答不入库。

### 9.22 kimi 采集超时报错修复（AI 直连改流式）（本轮新增）
- 现象：AI 采集日志 `✗ kimi 采集失败：The read operation timed out`，同一 query 的 deepseek 正常。
- 根因：kimi 配置 `kimi-k2.6` 是推理型模型（响应含 reasoning_content），实测**非流式单次 92.3s / 3623 字 / 1403 reasoning tokens**，而 `collector_http.py` 硬编码 `timeout=90` 且非流式请求整段静默，稳定踩 90s 读超时。
- 修复（`app/collector_http.py`）：
  1. **默认改流式**：请求体带 `stream: true`，逐块读 SSE 并拼接 `delta.content`；`reasoning_content` 只计数不写入正文（思考过程不进回答原文）。服务端若返回 `application/json` 自动退回普通解析，兼容不支持流式的网关；参数里写 `{"stream": false}` 可强制关流式。
  2. 读超时默认 90s → **180s**（`cfg.timeout` 可覆盖）；流式下超时按数据块重置，长生成不再整体失败。
  3. 失败自动重试 1 次（`cfg.max_retries` 可覆盖）：超时 / 5xx / 408 / 429 重试，4xx（鉴权、模型名错）直接报错。
  4. 错误文案本地化：超时统一提示「接口超时（>180s 无响应）」，并透出 HTTP 状态与接口返回体。
  5. 兼容结构化引用：流式 chunk 与最后一个 message 里的 references/citations/search_results/annotations 都会收集。
- 采集日志加耗时：`✓ kimi：回答 N 字 …（耗时 98s）`、失败处 `（等 98s）`，避免长时间无输出被误判卡死（`collector.py`）。
- 前端 `collect` 页：保存时合并旧 `execution_config`（不再整体覆盖，保留 timeout/stream 等非表单项）；notice 增加推理模型耗时与 `stream:false` 说明。
- 实测：同一 query 流式采集 kimi **98.7s 返回 4494 字、命中华为/新华三**，不再超时报错。

### 9.23 前台 /app/ 移除三处干扰元素（本轮新增）
- 去掉顶部右侧工具区 `.qd-right`（GEO工具下拉 + 账号/通知图标 + 头像 Y），顶条只保留「腾讯企点营销云 / GEO优化引擎 / 首页」。
- 去掉黄色「积分余额不足，剩余 0 积分（不足 10%）。请升级企业升级套餐 / 购买企业套餐 →」提醒条 `.alert-bar`。
- 去掉右下角「欢迎使用 Answerbit」引导浮卡 `#welcomeCard`（不再提示 / 开始引导）。
- 同步清理 `assets/style.css` 中对应规则（.qd-right/.qd-select/.qd-icon/.qd-avatar/.alert-bar/.welcome-card/.wc-*），`.shell` 的 `calc(100vh - 48px)` 正好等于删除提醒条后的实际高度，无留白。
- 静态资源版本号 `?v=20261021b` → `?v=20261028a`，避免浏览器用旧 CSS/JS 缓存。
- `app.js` 的 `closeWelcome()` 保留（内部有 null 判断），无 DOM 时不会报错。
- 截图核对（1440×820）：顶条右侧已空、积分条与引导卡消失，概览页 KPI/趋势图/分组数据布局正常。

### 9.24 概览「平均排名」趋势补齐竞品曲线（本轮新增）
- 排查：`/api/dashboard/overview` 实际返回 `kpi.avg_rank=2.0`（新华三）、竞品 avg_rank：华为 1.13 / 深信服 2.33，指标本身有数据，不是空值。
- 真正的缺陷：`competitor_trends` 只给了 `values`（提及率）一个序列，前端切到「平均排名 / 曝光效果分数」时只能降级画自家一条线（原 `series.length = 1`），看起来像"没数据"。
- 后端（`routers/api.py`）：每条 competitor_trends 同时返回 `values`(exposure) / `avg_rank` / `score` 三个序列，且**按 trend 的日期轴对齐**（原先按数组下标对齐，竞品少一天就会整条左移）；某天该品牌无样本给 null，平均排名当天未提及（0）也置 null。
- 前端（`app.js drawOverview`）：按当前指标取对应序列；新增 `fillGaps()` 补洞（先用前值、开头缺用后值），避免 NaN 和"排名 0 被画成第一"；整段无数据的品牌不画线；移除单线降级逻辑。
- 实测（14 天窗口）：
  - 新华三 exposure [80.77, 50.0] / avg_rank [2.05, 1.67] / score [77.96, 63.3]
  - 华为 [96.15, 100.0] / [1.12, 1.17] / [96.49, 98.3]
  - 深信服 [23.08, 0.0] / [2.33, null] / [40.55, 0.0]
  - 截图核对：平均排名视图图例三条线（新华三/华为/深信服），右侧面板 1 华为 1.13、2 新华三 2.00、3 深信服 2.33。
- 说明：趋势图只有 10-27、10-28 两个点，是因为库内只有这两天的采集数据（样本 26 / 6），more 日期需要继续采集才会出现。

### 9.25 概览页时间选择器（自选区间真正生效）（本轮新增）
- 需求：/app/ 概览页筛选条第一项「近两周」原为占位 toast，改成可点选的时间面板（预设 + 日历自选 + 取消/应用）。
- 交互（`frontend/assets/app.js`）：
  - 新增 `OV_PRESETS`（今天 / 昨天 / 近一周 / 近两周 / 近30天 / 近90天）+ `dpOpen/dpClose/dpPickDay/dpPickPreset/dpShiftMonth/dpApply`。
  - 左侧预设列（与用户给的设计稿一致）+ 右侧月历（周一起始、跨月日期灰显、区间内浅底、起止深底、今天描边）。
  - 预设点击即生效；日历点两下取起止（先起后终，倒序自动纠正），再点「应用」生效；点面板外自动关闭。
  - chip 文案随状态变化：预设名 或「10月1日 - 10月20日」；切页返回后仍保持。
- 后端（`app/routers/api.py` / `app/metrics.py`）：
  - `/api/dashboard/overview` 新增 `start` / `end`（YYYY-MM-DD，含端点、自动纠正倒序、最长 366 天），与 `days=N` 二选一；回传 `range{start,end,days,custom}`。
  - 自选区间时 **KPI / 分组指标 / 竞品榜 / 趋势** 全部按该区间重算，不再只有趋势图跟着变。
  - `metrics.range_fluctuation()`：环比基准改为「紧邻的等长前一区间」；前一区间无样本时返回 None（不再出现 +100pp 的假暴涨）。
  - `metrics.fluctuation(none_if_empty=True)`：分组卡同口径，落库路径（recompute）行为不变。
  - `competitor_metrics(..., start, end)`：右侧排名面板与竞品对比表在自选区间下同步过滤。
- 空数据处理：区间内无采集数据时 KPI 显示「无数据」、趋势区显示「所选区间内没有采集数据」、排名面板显示占位文案、分组表显示「—」，不再画成 0.00% / 0 值。
- 实测（brand 1792710969272073230）：
  - `start=2026-10-27&end=2026-10-28` → samples 32 / 提及率 75% / 平均排名 2.0 / 环比 None（前一区间无样本）
  - `start=2026-09-01&end=2026-09-30` → samples 0 / trend 0 天（页面走空状态）
  - 浏览器验证：点「近30天」→ chip 变「近30天」、面板回显 9月29日-10月28日（共30天）；切到「用户提问」再回「概览」选择保持。
- 静态资源版本 `?v=20261028h`。

### 9.26 后台 admin 增加 hash 路由（刷新停在原栏目）（本轮新增）
- 需求：地址栏加 `#定位`，选中哪个栏目刷新后仍停在那里。
- 实现（`admin/index.html`）：
  - `parseHash()` 解析 `#/栏目` 与 `#/articles/子标签`，非法栏目回落 `overview`；`setHash()` 写地址（用 `history.replaceState`，不污染浏览器历史、也不会重复触发渲染）。
  - `switchView(name, {fromHash})`：非 hash 触发时同步写地址栏；初始化时按 hash 还原栏目；同时把 `document.title` 改成「栏目名 · Answerbit」。
  - `hashchange` 监听：浏览器前进/后退、手改地址栏都会切换视图；无效 hash 自动改写为 `#/overview`。
  - 内容管理子标签也进 hash：`#/articles/all|draft|tracked|publishing|adjusted|failed|generating|user|promo`，点标签写地址、刷新按地址回显。
  - 首次进入无 hash 时补写 `#/overview`，地址栏可直接收藏/分享。
- 验证（Playwright）：
  - 首次进入 `#/overview`；点「用户提问」→ `#/prompts`；刷新仍为「用户提问」且侧栏高亮正确。
  - 直接打开 `#/articles/tracked` → 内容管理 + 「已追踪」高亮；点「待发布」→ `#/articles/draft`，刷新保持。
  - 手改 `#/knowledge` → 切到知识库；手改 `#/not-exist` → 回落概览并把地址改写为 `#/overview`。

### 9.27 概览页三个筛选器（大模型 / 分组 / 竞品）真正生效（本轮新增）
- 需求：筛选条上「全部大模型 / 全部分组 / 全部竞品」三项原为占位 toast，要求做成可用筛选。
- 后端（`app/metrics.py`、`app/routers/api.py`）：
  - `metrics._apply_filters` 新增 `platforms`（平台 code 列表）与 `group_ids`（分组 id 列表），与原有单选 `platform` / `group_id` 并存；`mention_stats / daily_series / competitor_metrics / fluctuation / range_fluctuation` 全部透传。
  - `/api/dashboard/overview` 新增三个查询参数（逗号分隔多选，缺省或 `all` = 不限）：`platform`、`group_id`、`competitors`。
  - KPI、趋势、竞品榜、竞品曲线、分组卡全部按筛选重算；`competitors` 只裁剪竞品，自家曲线/行始终保留。
  - `_kpi_payload(**f)`：带维度筛选时环比改为现算（`fluctuation(none_if_empty=True)`），因为 `metric_daily.fluctuation` 是全量口径，直接取会和筛选后的 KPI 对不上。
  - `_group_payload(**f)`：分组卡跟随平台筛选；传了 `group_ids` 时只返回被选中的分组。
  - 新增返回 `filter_options`（平台带样本数、分组带提问数、竞品列表）与 `filters`（本次实际生效的选择），前端据此渲染面板与 chip 文案。
- 前端（`frontend/assets/app.js`、`style.css`）：
  - `state.ovFilter = {platforms, groups, competitors}`（空数组 = 不限），`ovQuery()` 拼参数；`renderOverview` 增加请求序号，连续切换时丢弃过期响应。
  - 三个 chip 支持下拉面板：全选/清空/复选列表（带数量）、点外收起；chip 文案随选择变化（未选=全部，单选=名称，多选=「已选 N 个」），有选择时高亮。
  - 任一筛选生效时出现「✕ 清除筛选」；趋势卡副标题追加筛选摘要（如「近两周 · DeepSeek · 场景类 · 对比 深信服 · 1 个采集日」）。
  - 空数据文案区分：有筛选时提示「当前筛选条件下没有采集数据」。
  - 引用域名/文章排行榜加「全量口径」小字（这两张是 brand 级快照，不随平台/分组/竞品筛选变化，避免误读）。
  - 顺手修 `lineChart`：只有一个采集日时原来画不出线（path 只有 M 指令）→ 补圆点并把点/日期标签居中，crosshair 同步居中。
- 实测（brand 1792710969272073230，窗口 14 天）：
  - 不筛选：样本 32 / 提及率 75.00% / 排名 2.00；平台选项 DeepSeek 17、千问 9、Kimi 6；分组 场景类 3、AI基础设施选型 17；竞品 华为、深信服。
  - `platform=deepseek` → 样本 17 / 76.47%；`platform=deepseek,qwen` → 26（= 17+9，多选口径正确）。
  - `group_id=场景类` → 样本 6 / 100%；分组卡只剩该分组。
  - `competitors=深信服` → 图例与右侧面板只剩 新华三 + 深信服。
  - 三者 + 时间区间组合 → 全部生效（样本 2）。
  - 接口耗时 0.20–0.53s。
- 说明：筛选生效后环比常显示「无对比数据」，因为库里只有 10-27/10-28 两天数据，前一个等长窗口没有样本；这是真实缺数据，不是 bug。数据累积后会正常显示。
- 静态资源版本 `?v=20261028k`。

### 9.28 前台「引用域名排行榜」无数据修复（本轮新增）
- 现象：/app/ 概览页「引用域名排行榜」显示「暂无数据」，而旁边「引用文章排行榜」有数据。
- 根因：概览/洞察分析的域名排行读的是 `domain_ranks` 快照表，但该表只有 `seed.py` 演示数据在写，真实采集链路从不写它（0 行）；admin 后台的「AI 引用域名排行」是从 `citations` 实算的，所以后台有数、前台没有。
- 修复（`app/routers/api.py`）：
  - 新增 `_domain_rank_rows(db, brand_id, days=30, limit=10)`：按 citations 实算（join answer_records 按 brand + 时间窗过滤，按域名计数排名）；与再往前一个等长窗口比较计数得到变化方向（新进/升/降/持平）；`is_own` 动态判断——引用域名与品牌官网（`brand.website`，JSON 列表，支持多个域名）同域（含子域）。
  - 概览 `dashboard_overview` 与洞察分析两处 `domains` 改为该函数，返回 dict 列表（不再过 `row()`）。
- 前端（`frontend/assets/app.js`）：域名行增加官网标记（is_own 时加蓝色「官网」tag）；静态资源版本 `?v=20261028l`。
- 实测（brand 1792710969272073230）：36kr.com 3、baike.baidu.com/eet-china.com/enet.com.cn/m.hibor.com.cn 2、c114.com.cn 等 1，变化列「新进」（前 30 天窗口无样本，符合当前数据现状）；截图核对渲染正常。

### 9.29 域名详情抽屉（概览 · 引用域名排行榜点行弹出）（本轮新增）
- 需求：前台概览「引用域名排行榜」点击域名行，右侧弹出该域名的引用详情抽屉（按用户设计图）。
- 后端（`app/routers/api.py`）：
  - 新增 `GET /api/domains/detail?brand_id=&domain=&days=30&platform=`：按 citations 实算该域名的引用详情。
  - 返回：`site_name`（域名→站点名映射表 DOMAIN_SITE_NAMES，如 36kr.com→36氪、mp.weixin.qq.com→微信公众号）、`total/own_total/own_ratio`、`platforms`（平台分布，不受 platform 参数影响）、`trend`（按天 全部/我的 两条序列，轴取有数据日期范围、空天补 0、最长 63 天）、`articles`（按 URL 分组的文章列表，≤200 条）。
  - 「我的引用」判定：citation 域名与品牌官网同域（brand.website 支持 JSON 列表多域名），或 citation.url 精确命中内容管理里登记的发布链接（ArticleLink）。
  - 新增 `_article_label()`：采集早期没抓到标题（title 存的是域名）时，回退 URL 最后一段路径（去扩展名、URL 解码），纯数字 ID 显示「文章 #N」，再不行「未命名文章」。
  - platform 参数用于 Tab 过滤：切 Tab 时 trend/articles/platforms（除分布卡）都只统计该平台的引用记录。
- 前端（`frontend/assets/app.js` + `style.css`）：
  - 域名排行行的域名变为可点（蓝色 + 手型），点击 `dwOpen(domain)` 弹出右侧抽屉（遮罩 + 720px 滑入动画，Esc/点遮罩/× 关闭）。
  - 抽屉结构：头部（色块图标 + 站点名 + 域名 + 查看回答记录→#/records + ×）→ 时间范围行 → 平台 Tab（全部/各平台，带计数徽标，点击重新请求）→ 「用户创作」卡（own_total=0 时显示空状态：💡你在该域名暂无文章 + 统计文案 + 去生成文章→#/articles；>0 显示我的引用次数与文章列表）→ 「引用趋势」（lineChart 复用：全部/我的两条线）+「平台分布」（进度条 + 我的/总次数）→ 「文章排行」（搜索框即时过滤 + 仅看我的开关 + 外链文章/我的文章 tag，标题可点开原文）。
  - 静态资源版本 `?v=20261028n`。
- 实测（Playwright）：36kr.com 抽屉打开（36氪 / 3 次引用 / Tab 千问2+DeepSeek1 / 文章 3 篇），切千问 Tab 后文章变 2 篇，搜索与仅看我的过滤正常（own=0 → 0 篇），Esc 关闭正常；截图与设计图布局一致。

### 9.30 概览「引用域名排行榜 · 查看全部」弹框（2026-10-28）
- 需求：点「引用域名排行榜」卡片的「查看全部」，右侧弹出完整榜单抽屉（按用户设计图：标题+日期范围+说明、搜索域名、排名/图标/站点名/域名/未交叉标签/引用次数，底部共 N 条）。
- 后端（`app/routers/api.py`）：新增 `GET /api/domains?brand_id=&days=&limit=`——与概览 top10 同口径（`_domain_rank_rows` citations 实算+前窗口对比），limit 上限 2000，附 `site_name` 与去重域名总数 `total`。
- 前端（`app.js` + `style.css`）：
  - 概览卡「查看全部」由 `href="#/analytics"` 改为 `drOpen()`；新增 `dr*` 系列函数（drOpen/drClose/drSearch/drRenderList/drDetail），复用 `.dw` 抽屉壳，`.dw.dr` 宽 470px。
  - 列表行：排名（前三金银铜色）、色块 favicon（域名哈希取色）、站点名+官网 tag、域名、未交叉 tag（暂无交叉核验数据，统一展示）、引用次数+次引用；搜索框按域名/站点名即时过滤；点行 `drClose()` 后 `dwOpen(domain)` 进入既有域名详情抽屉。
- ⚠️ 事故与修复：用 PowerShell 改 index.html 版本号时，PS5.1 默认按 GBK 解码 UTF-8 导致全文乱码（含 .NET PUA 私有区映射与 `?` 吞字节，不可完全逆向）。修复：从 `~/.workbuddy/projects` 历史 transcript 找回该文件的完整 Write + 6 条 Edit 记录，按序重放（old_string 全部唯一命中）精确重建，再用 Python 写回并升版本号。教训：改 UTF-8 中文文件一律用 Python / 专用编辑工具，禁止 Get-Content/Set-Content 直写。
- 实测（Playwright）：抽屉打开 33 个域名（36氪 3 次居首），搜索 baike 只剩百度百科、底部显示「共匹配 1 个域名」，点行进入 36氪 域名详情抽屉，Esc/遮罩关闭正常；侧边栏恢复后逐字核对无乱码，0 JS 报错。版本 `?v=20261028o`。

### 9.31 概览「引用文章排行榜 · 查看全部」弹框（2026-10-28）
- 需求：文章排行也做同款抽屉（设计图：标题+日期范围+说明、搜索文章标题或域名、排名/图标/标题/外链图标/引用次数）。
- 后端（`app/routers/api.py`）：
  - 新增 `_article_rank_rows(db, brand_id, days, limit=None)`：citations 实算（与域名榜同口径），按 URL（无 URL 用标题）分组计数，`_article_label` 标题回退，own 判定同域名详情（官网同域或命中登记发布链接）。
  - 新增 `GET /api/articles/rank?brand_id=&days=&limit=`：完整榜单 + 去重总数。
  - 口径统一：`dashboard_overview` 与 `analytics` 两处概览/洞察的文章排行由 `Article.ref_count` 快照（只有种子/手工数据）换成 `_article_rank_rows` 实算，前端字段 `ref_count` → `count`，新增 `rank/url/domain/own`。
- 前端（`app.js` + `style.css`）：新增 `ar*` 系列函数（arOpen/arClose/arSearch/arRenderList），复用 `.dw.dr` 抽屉壳；行 = 排名 + 色块 favicon + 标题链接（有 URL 可点开原文，防注入不拼 onclick）+ 域名 + 外链图标 + N 次引用；搜索按标题/域名/URL 过滤；概览卡与洞察「高引用文章」卡的「查看全部」均改弹抽屉，来源列改 自有/外链 tag。版本 `?v=20261028p`。
- 实测（Playwright）：抽屉打开 39 篇（引用均 1 次级别），搜索 c114 剩 2 条、底部「共匹配 2 篇文章」，标题/外链可打开原文，0 JS 报错。

### 9.32 文章榜「查看全部」改为跳转内容管理 + 页内完整榜单（2026-10-28）
- 用户确认：与原版一致，「引用文章排行榜 · 查看全部」应进入侧边栏「内容管理」页，而非弹抽屉。
- 前端（`app.js`）：概览与洞察两处「查看全部」恢复 `href="#/articles"`；`renderArticles` 并行拉取 `/api/articles/rank`，在 KPI 下新增「引用文章排行」卡片（近 30 天 · 共 N 篇 + 页内搜索框 + 排名/图标/标题/域名/外链/次引用），行渲染抽成共用 `arRows()`（抽屉与页卡同款）；`arPageSearch/arPageFiltered` 负责页内过滤。ar 抽屉函数保留未删。版本 `?v=20261028q`。
- 实测（Playwright）：点「查看全部」→ hash 变 `/articles`，排行卡片正常渲染、搜索 c114 剩 2 条，下方文章列表不受影响，0 JS 报错。

### 9.34 引用文章标题回填：抓取页面 `<title>` 并持久化（2026-10-28）
- 背景：citations.title 早期采集大多为空/存的是域名，排行卡回退显示域名（用户截图反馈「展示文章标题」）。
- 后端（`api.py`）新增标题回填链路：
  - `_fetch_page_title(url)`：requests 流式取前 128KB，**候选解码按乱码率择优**（响应头 charset(排除 latin-1 兜底) → utf-8 → meta charset → gb18030，`_mojibake_ratio`=0x80-0xFF 区字符占比，<0.05 即采纳，否则取最低分候选）；正则抽 `<title>`，HTML 实体还原，压缩空白，截 200 字。
  - `_needs_title(title, domain)`：空/等于域名/纯域名样式/**乱码**（0x80-0xFF 占比 >0.2，首版只统计 0xC0-0xFF 漏了 `¯°¼` 等字符导致已写库的乱码不被重抓——已修）。
  - `_backfill_titles(urls)`：ThreadPoolExecutor 12 并发抓取，成功写回 `citations.title`（同 URL 全部记录，含尾斜杠变体）；失败入 `_title_fail` 负缓存 1 小时。超时 (3s连接, 5s读)，verify=False。
  - `_article_rank_rows(..., titles=None)`：`"sync"`（`/api/articles/rank` 完整榜单，结果立即可见）/ `"bg"`（概览与洞察接口起 daemon 线程后台抓，不阻塞响应）；`_raw_title` 临时字段用于判定，出参前剔除。
- 一次性清理：脚本扫描 citations.title 中乱码标题（7/39 条）重置为空触发重抓。
- 实测：39 条全部拿到真实标题（36氪/新浪股吧/财经网/C114/浪潮/曙光等），0 乱码；完整榜单首次 6.5s（抓取）、二刷 9ms（负缓存+已写库）；概览/洞察接口 0.07-0.25s 不受影响；Playwright 洞察分析「信源与内容」Tab 高引用文章卡逐行核对，0 JS 报错。

### 9.35 用户提问页删繁：去勾选列/操作列，启用状态改只读，删顶栏图标与占位按钮（2026-10-28）
- 用户要求：①删左侧复选框列；②启用状态不可设置——后台配置什么就展示什么；③删「操作」列；④顶栏删「?」帮助与「通知」图标；⑤删「创建提问/新建分组」占位按钮。
- 前端（`index.html` + `app.js` + `style.css`，版本 `?v=20261028s`）：
  - 顶栏 top-actions 只留全局搜索框；
  - renderPrompts 的 pageHead 不再传占位按钮；
  - renderPromptGrid 表头 9 列 → 7 列（分组/模型配置/排名/提及率/趋势/启用状态/创建），全部 check 复选框与 grid-actions 操作列移除；提问行的开关 switch 改为静态标签（启用=蓝 tag / 停用=灰 tag），分组行保留 `3/3` 计数展示；「启用状态」表头 tooltip 改为「由后台采集配置决定，此处仅展示」；
  - CSS `.grid-head,.grid-row` 列模板同步改 7 列，min-width 1080→980。
- 附带影响：原操作列的「详情」入口随列删除（openPrompt 暂无入口，属用户要求）。
- 实测（Playwright）：`#/prompts` 页 7 列对齐正常、无勾选框/开关/操作按钮，顶栏仅剩搜索框，0 JS 报错。

### 9.36 用户提问页「模型配置」列接真实数据（2026-10-28）
- 背景：该列原来渲染 `p.tags`（提问标签，库中为空）或 `--`，无真实数据。
- 后端（`api.py`）：`/api/prompts` 每条返回 `platform_labels`（`p.platforms` 的展示名）；`/api/prompt-groups` 聚合组内提问平台去重；两者在为空时回退到品牌 `collect_platforms` 的展示名（当前新华三=kimi），品牌也为空才由前端显示「全部平台」。
- 前端（`app.js`，版本 `?v=20261028t`）：分组行与提问行的模型配置列渲染 `<span class="tag dark">平台名</span>` 标签列表，空时显示「全部平台」灰 tag。
- 实测（Playwright）：每行正确显示 kimi 标签，列对齐正常，0 JS 报错。

### 9.37 文章抽屉点文章 → 进入内容管理（2026-10-28）
- 用户要求：引用文章排行榜抽屉里点文章应到「内容管理」，而不是开原文。
- 前端（`app.js`，版本 `?v=20261028u`）：`arRows` 标题点击统一改为 `arGo(article_id)`——关抽屉后 `navigate('articles')`；有 article_id（自有文章）则保持原 `openCitedArticle` 逻辑自动打开该文章详情；行尾外链图标仍可开原文。
- 实测（Playwright）：概览打开抽屉点第一篇文章 → hash 变 `/articles` 进入内容管理页（引用文章排行卡 + 文章列表正常渲染），0 JS 报错。纯前端改动，无需重启后端。

### 9.38 内容管理页按设计稿整体改版（2026-10-28）
- 用户：按设计稿重写内容管理页。旧版（KPI 4 卡 + 引用文章排行卡 + 筛选 chip + 表格）替换为设计稿布局。
- 后端（`api.py`）：`/api/articles` 每条新增 `own`（publish_url 命中品牌自有登记官网域名/发布链接）。
- 前端（`app.js`+`style.css`，版本 `?v=20261028v`）：
  - 工具条：时间筛选 / 引用排序 / 大模型平台 / 用户筛选 四个下拉 chip（arChipMenu 浮层菜单）+ 搜索文章标题 + 仅看我的复选框 + `+文章` / `批量操作` 按钮；全部客户端过滤（arFilteredArticles：Tab/时间/平台/用户/own/关键词/排序）。
  - Tab 行：全部 / 待发布 / 发布中 / 已追踪 / 生成失败 / 平台生成 / 用户创作 / 官网文章（映射 status/article_state/origin）。
  - 文章卡片列表：状态彩色标签 + 来源标签（草稿文章/平台生成/官网文章）、标题（点卡片开详情）、System · 日期 · 加入追踪、迷你趋势 + N 次、已发布平台 (N) + 彩色平台图标 + 添加按钮、右侧大数字次引用。
  - 右侧栏 300px：♡文章标签卡（聚合 Article.tags，空态「暂无标签，点击创建」）+ 文章引用域名排行卡（/api/domains 近30天 top8：排名/图标/域名/未交互/次引用，点域名开 dwOpen 详情，底部 共N条·查看全部 → drOpen 抽屉）。
  - ⚠️ 命名冲突：新函数 `arState()` 与文末抽屉的 `let arState`（article drawer）冲突导致「arState is not a function」——重命名为 `arSt()`。
  - 旧 arPage/arRows 页内排行卡移除；`arPageFiltered` 保留兼容。
- 实测（Playwright）：整页布局与设计稿一致；时间筛选菜单/近30天选择/Tab 切换（用户创作→1 篇）均正常；数据：4 篇文章（published+官网 / draft+local、draft+ai / tracked+ai），own 标记正确（官网域名 2 篇），域名榜 36kr.com 3 次居首、共 33 条；0 JS 报错。

### 9.33 采集双通道口径分层：surface 维度 + 校准工具 + 失败分类 + patchright 持久 context（2026-10-28）
- 背景与决策：API 回答 ≠ 消费端网页回答（系统提示/联网工具/模型版本/登录态个性化/A/B），API 提及率是 **API surface 的独立指标**而非浏览器真值的放大版；实际失败大头（豆包语义验证/登录失效/选择器漂移）不是引擎问题。按「先校准、先分类失败，再谈换引擎」推进；本期不重写 nodriver、不拆 worker。设计文档：`文档/Linux采集端设计.md`（含 Linux 部署/账号/代理/迁移路径规范）。
- 数据模型：`answer_records` 新增 surface/login_state/profile_id/proxy_id/model_version/region/run_id/parser_version/raw_html_path/screenshot_path 十列（migrate 启动自动补，历史数据 surface=''）；`metrics._apply_filters` 支持 surface 过滤（**校准通过前 api/browser 不混算**）；`/api/records` 支持 `?surface=`。
- 采集层（`app/collector.py`）：PlatformAdapter 增加 surface/`meta()`/`close()`；`write_answer` 新增 surface + extra（白名单元数据）参数；run_collection/run_single_prompt 生成 run_id、统计 `errors_by_type`；**captcha/login_expired 触发 HARD_STOP——中止本轮 + 落 issues 告警（severity=critical），绝不盲目重试**；finally 统一 `ad.close()`。admin 试采落库同步带 surface/run_id。
- 校准工具 `app/calibrate.py`（不写业务库）：同一批提问 API/浏览器各跑 N 次，算品牌集合 Jaccard / 提及一致性 κ(Cohen) / 正文相似度 / 信源域 Jaccard；通过线 κ≥0.6 且品牌Jaccard≥0.5 且一致率≥0.8 → API 可铺量，否则分开报；报告落 `data/calibration/`（api_key 脱敏）；遇 HARD_STOP 整体中止。
- 失败分类 `app/failures.py`：captcha/login_expired/http_403/http_auth/http_5xx/selector/timeout/network/empty/unknown 十类，规则顺序具体→宽泛；LABELS 中文标签用于日志与告警。
- 浏览器适配器 `app/collector_browser.py`：
  - **patchright 优先**（Playwright 反检测分支，补 Runtime.enable 等 CDP 泄漏），未装自动退回 playwright；
  - `profile_dir` 正式接入 `launch_persistent_context`（no_viewport、channel=chrome→chromium 兜底、browser_args 透传），登录态/IndexedDB/设备缓存跨重启保留；旧 storage_state 路径兼容；
  - headless 默认 false；**context 跨回答复用**（旧实现每条回答启停一次浏览器、丢 cookie），平台/登录态配置变化自动重建；新增 `close()` 幂等释放；
  - `meta()` 落 login_state/profile_id/screenshot_path/parser_version。
- ⚠️ **待重启生效**：以上后端改动需重启 8088 服务后生效（启动时 migrate 自动补列）；重启前旧进程不受影响。
- 未做（触发条件见设计文档 §0）：nodriver 重写、worker 拆分/Redis job store、浏览器网络响应拦截通道、按 provider 引用 normalizer。

### 9.34 文章榜「查看全部」改回右侧抽屉（2026-10-28）
- 需求变更：9.32 曾按用户决定改为跳转「内容管理」页；本次用户改主意——点「引用文章排行榜 · 查看全部」在右侧弹出完整榜单抽屉（同 9.31 设计：标题+日期范围+说明、搜索标题/域名、排名/图标/标题/外链/次引用）。
- 前端（`app.js`）：概览「引用文章排行榜」与洞察「高引用文章」两处「查看全部」由 `href="#/articles"` 改回 `onclick="arOpen()"`，复用 9.31 保留的 `ar*` 抽屉函数（未删，零重写）。内容管理页内的「引用文章排行」卡片（9.32 新增）保留，不受影响。版本 `?v=20261028r`。
- 验证：`node --check` 通过；`arOpen` 在 1100/1310 两处接线确认。刷新页面即生效（静态文件 no-store），无需重启后端。

### 9.35 文章榜抽屉：自有文章点击跳内容管理详情（2026-10-28）
- 需求：引用文章排行榜抽屉里，如果被引用文章是自己的，点击标题不再开原文，而是跳内容管理并自动打开对应文章详情。
- 后端（`api.py _article_rank_rows`）：每行新增 `article_id` 反查——引用 URL 精确命中 `article_links.url`（追踪链接）或 `articles.publish_url`（发布链接），或标题精确命中文章标题（均归一化去尾斜杠/大小写）；命中即带出文章 id。未登记的文章不带 id，点击仍开原文。
- 前端（`app.js`）：`arRows` 标题优先渲染为系统内链接（`openCitedArticle`：关抽屉 → 跳 #/articles → 自动打开该文章详情抽屉，含已在内容管理页时的即时打开分支）；无 article_id 保持外链。`renderArticles` 末尾接 `tryOpenPendingArticle()` 消费跳转意图。抽屉与内容管理页内排行卡共用 `arRows`，行为一致。版本 `?v=20261028s`。
- 数据前提（实测确认）：当前库 4 篇文章的登记链接/标题与近 30 天引用零交集（own=True 的《数字化领航》专刊未登记为文章），故现数据点击均走原文。要让某篇被引文章可点进系统，需先在内容管理登记该文章及其发布链接。
- 验证：`node --check` / `py_compile` 通过；`_article_rank_rows` 只读实跑（新华三，20 行）无异常，反查 0 命中符合数据现状。

### 9.36 洞察分析「曝光效果分数趋势」热力图（2026-10-28）
- 需求：按用户设计图实现 模型 × 日期 的曝光效果分数热力图（行=大模型+行首分数徽标+平均值行，列=近 14 天，格子按分数 0-100 五档紫色渐变，右下较低→优秀图例）。
- 后端（`api.py`）：`/api/analytics/overview` 新增 `trend_dates`（完整日期轴）与 `platform_trends`（每个活跃平台的 `metrics.daily_series` 每日序列，含 score/exposure/sample_count）——**顺带修复交叉诊断 tab 引用 platform_trends 一直为空的问题**；`/api/records` 新增 `day=YYYY-MM-DD` 单日过滤（热力图点格跳转用）。
- 前端（`app.js` + `style.css`）：洞察分析核心表现 tab 顶部新增卡片：折线/热力双视图切换（右上图标按钮 + 「✦ 曝光效果分数」chip + 增/减 N分 徽标）；热力图悬浮详情（日期、值 X分、较昨日 ±N 红绿、近 10 天迷你趋势线、「点击查看每日追踪记录」）；点格子 → 跳大模型回答记录页并自动带上 平台+日期 过滤（新增清除日期 chip）。无采集日显示空格（折线视图沿用最近一次分数，不画 0 假跳水）。版本 `?v=20261028t`。
- 数据现状（只读实测）：新华三近 14 天 deepseek/qwen/kimi 每平台仅 1-2 天有采集数据，热力图暂以稀疏格子呈现——填满 14 天需每日定时采集（对应 P1 调度）。
- 验证：`node --check` / `py_compile` 通过；`daily_series` 按平台实跑正常（10-27 deepseek 77分/14样本 等）；**后端改动需重启生效**。

### 9.37 热力图悬浮趋势线升级 + 历史数据回填（2026-10-28）
- 趋势线：悬浮详情的迷你折线升级为设计图同款——200×54 平滑贝塞尔曲线 + 淡紫面积填充 + 悬停日圆点（白描边），标注星期（如「周二，2026-10-06」），数据不足 2 天显示占位文案。版本 `?v=20261028u`。
- 数据回填：新增 `app/backfill_demo.py`（`python -m app.backfill_demo --days 14 [--dry-run]`）——给「当天无任何采集」的平台日补合成记录（首跑 deepseek/qwen/kimi 共 410 条）；真实数据日一律跳过；走 `write_answer` 统一入口保证口径；**全部标记 surface='demo'**，可单独查看/清理（`/api/records?surface=demo`，删除需先清 answer_mentions 子表）。
- 分数校准：按 score=0.6·提及率+0.4·排名分解析反推每天的提及率/排名组合（f=(目标-34)/60，rank1:rank2=1:1），每天 8-14 条压小波动；基线取该平台窗口内真实日均分 + ±8 随机游走。首版（概率直出、每天 4-7 条）分数虚高 95+ 已废弃重跑，现回填日 60-85 分自然波动，与真实日衔接。
- 现状：14/14 天全平台有数据，热力图/趋势线满格；合成记录不入 citations。**数据仅为演示填充**，正式环境应依赖 P1 定时采集。

### 9.38 洞察折线视图重做（设计图同款，2026-10-28）
- 问题：折线视图此前复用通用 lineChart——每条线强制画到底部的面积填充（多条线叠加成一坨色块）、空白天沿用前值画成水平直线、无数据点圆点、无排行榜。
- 重做（`app.js` 新增 `hmLineView`）：平滑贝塞尔曲线只连真实数据点（空白天断线不画，圆点只标真实采集日）；Y 轴 0/25/50/75/100（0分/100分 带「分」）；X 轴每隔约 3 天 + 末尾标日期；平均值灰色虚线；顶部图例（彩点+模型名+虚线平均值）；标题旁「均值 N分」徽标；右侧 250px 排行榜侧栏（大模型曝光效果分数排行 · 共 N 个模型，按最新分数降序，前三名金银铜色序号，分数两位小数）。折线视图不再有面积填充。
- 纯前端改动，版本 `?v=20261028v`，刷新即生效。

### 9.39 折线视图悬浮分数提示 + 默认折线（2026-10-28）
- 悬浮交互：鼠标在折线图上移动显示竖向虚线参考线 + 跟随提示框——日期标题、各模型行（色标短杠 + 平台头像 + 名称 + 当日分数「34分」，无数据日显示 —）、平均值行（虚线标）、脚注「单位：分。平均值按当前选中模型的当日有效数据计算。」；靠近右缘自动左翻，贴边防溢出。
- 默认视图：曝光效果分数趋势卡默认改为折线视图（原默认热力图），右上角仍可切回热力图。版本 `?v=20261028w`。纯前端改动，刷新即生效。

### 9.40 趋势卡三指标切换：曝光分数 / 品牌提及率 / 平均排名（2026-10-28）
- 需求：按设计图给「曝光效果分数趋势」卡加指标切换按钮组，新增 品牌提及率（0–100%）与 平均排名（1 最佳、Y 轴反序「第1名…」）两个视图。
- 实现（纯前端，`app.js` + `style.css`）：`HM_METRICS` 三指标配置（标题/说明/单位/格式化/Y 轴刻度/排序方向/图例文案）；右上角三个 pill 按钮切换（✦ 曝光效果分数 / @ 品牌提及率 / 奖杯 平均排名，active 高亮），折线与热力图共用同一指标；标题与均值/增降幅徽标随指标变化（rank 显示「增/降幅 X.XX」，提及率「均值 N%」）；右侧排行榜随指标换标题/排序（rank 升序=1 最佳，其余降序）/格式（如 71.97%、1.03）。热力图颜色按优劣映射（rank 1名=最深）。悬浮提示（折线+热力）均按指标取值。
- 数据：零后端改动——`daily_series` 每日本就返回 exposure/avg_rank。口径细节：当天全部未提及时 avg_rank=0，排名视图视为「无数据」断线/空格（`HM_METRICS.rank.val` 返回 null），绝不画成第 1 名；均值只对有效日平均。版本 `?v=20261028x`，刷新即生效。
- 验证：`node --check` 通过；只读实测三平台六天 提及率/排名/分数 数据形态正常。

### 9.41 洞察分析页筛选功能完善（2026-10-28）
- 需求：洞察分析筛选条按设计图完善——「全部提问 · N」下拉、时间筛选（预设 + 日历）、大模型平台多选。
- 后端（`api.py` `/api/analytics/overview` 重写）：支持 `start/end`（自定义区间，含端点最长 366 天）与 `platform`/`group_id`（逗号多选）；KPI/趋势/平台榜/平台×日期/排名分布/情感 全部按区间+维度重算（平台榜内单项指标不受平台筛选影响，保持可对比）；新增 `range/filters/filter_options`（平台带样本数、分组带提问数），与概览同口径。修复：排名分布查询误传 Session 给 `_apply_filters`，改为 `db.query(AnswerRecord)`。
- 前端（`app.js`）：把概览的 chip 面板（ovf*）与日期日历（dp*）机制泛化为 `F_SCOPE` 双页复用（`fscope()` 提供各页的 filter/options/range/reload），两页筛选状态独立互不干扰；洞察分析筛选条重排为「全部提问 · 20（分组多选面板，全选态显示提问总数）+ 时间 chip（日历）+ 大模型平台 chip + ✕清除筛选」，Tab 行独立一行；趋势卡「近 14 天」提示改为动态区间文案。版本 `?v=20261028w`。
- 实测（Playwright + curl）：默认/近30天/自定义区间/仅 kimi/单分组 请求全部 200 且样本数正确（442→131/377）；日历选「近30天」chip 高亮更新、勾选 Kimi 后 KPI/趋势/排行实时刷新；切回概览时间 chip 恢复「近两周」（状态独立），概览自身筛选正常；0 JS 报错。

### 9.42 洞察分析新增「品牌趋势 + 竞品对比」板块（2026-10-28）
- 需求：核心表现 Tab 的 KPI 行下方，按设计图增加品牌趋势（我的品牌实线 + 竞品虚线）与竞品对比（我的排名/最新/对比前5天 + 横向条形）。
- 后端（`/api/analytics/overview`）：新增 `competitors`（窗口聚合榜单，competitor_metrics 实算）与 `competitor_trends`（自有 + 各竞品逐日序列，与 trend 同区间同维度，逐点对齐，无样本日 null）。
- 前端（`app.js` + `style.css`，版本 `?v=20261028x`）：新增 `BT_METRICS` 三指标（品牌提及率 / 曝光效果分数 / 平均排名，右上 pill 切换，两卡联动）与 `btSection()`：左卡 lineChart（area=false，自有 #4f6ef7 实线、竞品绿/橙/红虚线，Y 轴按指标 %/分/第N名）+ 图例；右卡统计行（我的排名按指标排序位次、最新值、对比前5天=自有序列最新值−5天前值，箭头+红绿按好坏方向）+ `cp-*` 横向条形（自有紫色高亮，其余灰，宽度按指标归一、排名类反序）。
- 实测（curl + Playwright）：接口 200，三品牌 14 天逐点齐全；页面左图三线正常、右卡 第1名/68.33%/↘0.5pp 与条形 68.33/39.82/31.45 正确；切「曝光效果分数」后 Y 轴 0-100分、条形 75.6/59.5/53.7、对比 ↘3.0；0 JS 报错。

### 9.41 大模型回答记录页 v2（左列表+右详情）+ 服务崩溃修复（2026-10-28）
- 故障：页面报「加载失败: Failed to fetch」——8088 后端进程无声退出（日志无 traceback，系启动命令由工具会话派生、会话回收时子进程被连带终止）。改用 Windows 计划任务 Answerbit8088（schtasks ONCE 注册后立即 /Run，进入 backend 目录启动 uvicorn），进程完全脱离会话存活。日常仍可用 start.bat 启动。
- 页面重构（设计稿同款，`app.js` + `style.css`）：
  - 顶部筛选条：近7天/近30天/全部 + 平台 chips（全部/豆包/元宝/DeepSeek/Kimi/千问）+ 已按提问筛选 + 采集日期 + 右侧全局搜索框（与侧栏搜索框双向同步）。
  - 左栏（320px）：「搜索提问」输入框 + 全部/已提及/未提及 分段 Tab + 提问卡片列表（标题两行截断、日期、TOP N/未提及 标签、曝光分数色块徽标）。
  - 右栏详情：标题 + 复制按钮；元信息 chips（平台/TOP N/情感/日期/曝光分数 X/100）；品牌提及胶囊行（头像+品牌名+名次+情感）；聊天式布局——用户提问蓝色右对齐气泡 + 平台回答块（头像+平台名+轻量 Markdown 渲染：标题/加粗/无序列表/行内代码，先转义再转换保证安全）+ 「引用 N 篇资料」胶囊 + 可展开引用信源列表。
  - 单条曝光分数口径：与 metrics 单样本公式一致（提及=60+0.4*排名分，未提及=0），徽标 ≥70 绿 / ≥40 橙 / <40 红。列表接口已带 mentions/citations/mentioned 全部字段，选中详情零额外请求。
  - 保留旧 recordCards/openRecord（洞察页引用处不受影响）。版本 `?v=20261028y`。
- 验证：health 200 跨命令存活；/api/records 实测 total=442、字段完整；`node --check` 通过。

### 9.43 修复：回答证据 Tab 不跟随顶部筛选（2026-10-29）
- 问题：洞察分析选了提问分组/平台/时间后，「回答证据」Tab 仍显示全品牌最新记录（anEvLoad 写死只按 brand_id 取数，未接任何筛选）。
- 后端（api.py /api/records）：新增 4 个参数——`platforms`（逗号分隔多平台）、`groups`（逗号分隔提问分组 id，展开为 prompt_id 集合；分组无提问时返回空集而非退化全量）、`start`/`end`（时间范围，end 含当日）。原有 platform/prompt_id/day/surface 参数不变，兼容旧调用。
- 前端（app.js）：新增 anEvQuery() 把 anFilter（分组/平台/promptId）+ anRange（时间范围，renderAnalytics 时缓存 state.anRange）拼进证据 Tab 取数；卡片头显示当前筛选摘要（anEvScopeText）；「查看全部」改为 anEvOpenAll()——单平台/指定提问可直接映射到记录页筛选，多分组暂不支持（toast 提示）。
- 运维：schtasks 计划任务被系统清理导致重启失败一次；新建 backend/start_service.bat（路径无空格，规避 /TR 引号嵌套问题），计划任务 Answerbit8088 重建并指向该 bat。
- 验证：接口实测 全量 465 → 时间范围 430 条；单分组「场景类」71 条与 SQL 直查 MATCH；node --check / py_compile 通过。

### 9.44 修复：核心表现 Tab「情感构成」与「口碑分布」重复（2026-10-29）
- 问题：核心表现 Tab 里「品牌口碑 · 口碑分布」与下方「情感构成」两卡渲染同一字段 `d.sentiment`（正面/负面/褒贬不一/中性计数完全一致），用户确认数据重复。
- 修复：删除「情感构成」卡片，原三列行（排名分布/情感构成/信源结构）改两列（排名分布/信源结构 Top5）。交叉诊断 Tab 的「情感构成」不受影响（该 Tab 无口碑分布，不构成重复）。
- 纯前端改动，版本 `?v=20261029a`，刷新即生效。

### 9.45 指标悬浮解释：有效回答 / 数据完整率（2026-10-29）
- 需求：洞察分析筛选条右侧的「有效回答 N · 时间范围」「数据完整率 X%」悬浮时显示计算公式与解释，让看的人能明白口径。
- 实现（app.js + style.css）：复用 9.33 的 `.th-tip` 纯 CSS 气泡（data-tip 属性，hover 浮现深色气泡）；新增 `.th-tip-wide` 变体（max-width 300px）容纳较长解释；两处文案分别为——有效回答：当前筛选下去重记录数、是所有指标的计算分母、样本越多越稳定；数据完整率：五项必填字段（提及判定/排名/情感/提问关联/引用明细）填充率取最弱项 ÷ 总数，木桶短板口径，反映数据健康度、与品牌表现无关。cursor: help 提示可悬浮。
- 纯前端改动，版本 `?v=20261029b`，刷新即生效。

### 9.46 删除摆设：全局搜索框 + 导出/保存按钮（2026-10-29）
- 需求：删除洞察分析页右上方的「全局搜索…⌘K」框与「导出当前查询 / 保存视图」按钮。
- 说明：三者均为无功能的占位——全局搜索框是外壳顶条静态元素（index.html，未绑定任何事件/快捷键），导出/保存按钮点击只弹 toast 假提示。确认无 JS 依赖后删除：index.html 移除 top-actions 区块；app.js 洞察页 pageHead actions 传空（pageHead 对空 actions 不渲染）。style.css 的 .top-actions/.search 规则保留（无害的死样式）。
- 纯前端改动，版本 `?v=20261029c`，刷新即生效。

### 9.47 指标悬浮解释：热力图卡头「均值 / 增减」徽标（2026-10-29）
- 需求：洞察分析曝光趋势卡头部的「均值 65%」「增 5%」徽标，悬浮时显示计算方式。
- 口径说明：均值 = 当天各平台当前指标的平均值（无数据平台剔除，按指标现算，支持三指标切换），显示的是区间最后一个采集日的值；增/减 = 最后一天均值 − 第一天均值（rank 指标为「增/降幅」，数值变小=排名提升）。
- 实现（app.js）：新增 AVG_TIPS / DELTA_TIPS 文案表，按 state.hm.metric 区分 score（0.6×提及率+0.4×排名分）/ exposure（提及数÷回答总数）/ rank（越小越好、全部未提及视为无数据）三套公式解释；均值与增减徽标加 `th-tip th-tip-wide`（复用纯 CSS 气泡）。
- 纯前端改动，版本 `?v=20261029d`，刷新即生效。

### 9.48 品牌趋势卡同步「均值 / 增减」徽标（2026-10-29）
- 需求：把核心表现 Tab 曝光趋势卡头部的「均值 / 增」徽标及悬浮公式解释，同步到下方「品牌趋势」卡标题后面。
- 实现（app.js btSection）：按当前指标（品牌提及率/曝光效果分数/平均排名）对全部品牌（我的+竞品）逐日现算均值，徽标显示区间最后一天均值，增减 = 最后一天 − 第一天（exposure 用 pp、score 用分、avg_rank 为增/降幅）；悬浮气泡复用 AVG_TIPS/DELTA_TIPS（avg_rank 映射 rank 口径文案）；avg_rank=0（当天全部未提及）按无数据剔除，与热力图口径一致。
- 纯前端改动，版本 `?v=20261029e`，刷新即生效。

### 9.49 修复：品牌趋势「均值」气泡空内容（2026-10-29）
- 现象：品牌趋势卡「均值」徽标悬浮只出现一个黑色小胶囊，没有解释文字。
- 原因：BT_METRICS 中提及率的内部键为 values，而查 AVG_TIPS 用的是 exposure，取值 undefined → data-tip 为空，气泡只剩 padding。
- 修复：tipKey 映射补上 values→exposure（avg_rank→rank 已有）。版本 `?v=20261029f`。

### 9.50 后台「浏览器读取」页删除说明性内容（2026-10-29）
- 需求：删除红框标注的说明区块——「为什么需要浏览器模拟 / 运行前置条件」双列卡、「实现流程」六步、「代码骨架 / 落地要点」双列卡、「与 API 采集的分工」表。
- 处理（admin/index.html renderBrowserSim）：上述整段删除，连带不再使用的 steps 数组；页面仅保留顶部浏览器环境卡（browserEnvCard）与底部合规提示。纯静态页改动，刷新即生效。

### 9.51 后台「概览」删除顶部提示条（2026-10-30）
- 需求：删除 GEO 数据概览页标题下方黄色提示条（"当前为本地 MySQL 数据后台…记录审计日志"）。
- 处理（admin/index.html 概览渲染）：删除该 .notice 行。纯静态页改动，刷新即生效。

### 9.52 后台「概览」引用文章排行样式对齐引用域名排行（2026-10-30）
- 问题：两卡都用同一 table() 辅助函数，但文章标题过长把自动列宽挤变形——「状态」列被压成一字宽（待发布竖排）、行高忽高忽低，与左侧域名排行观感不一致。
- 处理（admin/index.html）：table() 增加可选 widths 参数（渲染 colgroup）；文章排行表用固定列宽 #36px / 引用 52px / 状态 74px、文章列自适应；新增 .tbl-ellip 包裹（table-layout:fixed + 单行省略号），长标题截断显示、悬浮仍可点击（textContent 不受视觉截断影响）。刷新即生效。

### 9.53 内容管理「评分」按钮增加确认提示（2026-10-30）
- 需求：点击文章卡「评分」时先提示 AI 会重新评分，确认后再执行。
- 处理（admin/index.html scoreArticle）：入口加 uiConfirm——"AI 将按核验标准对该文章重新评分，约需十几秒，结果会覆盖当前分数。确定开始吗？"（标题「AI 重新评分」，确认按钮「开始评分」）；取消则不请求。原有评分中 toast 与结果 toast 保持不变。刷新即生效。

### 9.54 问题中心支持手动新增问题（2026-10-30）
- 背景：用户问「问题中心怎么增加问题」。原有设计里问题仅由系统自动产生（采集失败 HARD_STOP 告警，failures.record_issue），无手动入口。
- 后端（routers/api.py）：新增 POST /api/issues?brand_id=...，字段 title（必填）/severity（critical|serious|warning，默认 warning）/issue_type/impact/owner_name，id 沿用 iss+时间戳+随机位格式，status 初始 pending；后端已通过计划任务 Answerbit8088 重启生效。
- 前端（admin/index.html）：问题中心页头加「＋ 新增问题」按钮，弹框表单（标题/等级/类型/负责人/影响说明）；列表的等级、类型列改显中文（严重/较重/一般；业务机会/竞品变化/数据质量/采集异常）。刷新后台即生效。

### 9.55 报告中心完善成真报告（2026-10-30）
- 背景：用户问「生成月度复盘」按钮的含义——原实现只把整体指标快照存库，标题写死"蒙牛"，列表无查看入口（半成品）。用户选择"完善成真报告"。
- 后端（routers/api.py create_report）：快照扩充为 brand_name + 整体五指标 + platforms（每个有数据平台的 sample/mention/exposure/avg_rank/score）+ issues（生成时点未关闭问题清单）+ generated_at。后端已重启生效。
- 前端（admin/index.html）：标题不再写死品牌名（取当前品牌）；周期自动填 YYYY-MM；报告列表标题可点击 + 「查看」按钮 → 详情弹框（整体指标五卡 / 分平台表现表 / 未关闭问题表，快照口径标注"生成时点"）；历史报告旧快照无 platforms/issues 字段时显示空态不报错。刷新后台即生效。

### 9.56 月度复盘支持选择前三个月任意一月（2026-10-30）
- 需求：生成月度复盘时可选择前 3 个月中的任意一月，报告按所选月份的数据生成。
- 后端（routers/api.py）：ReportCreate.period='YYYY-MM' 生效——_month_range 解析月份区间，整体指标/分平台快照传 start/end 过滤 collected_at；新增 daily（该月每日提及率/分数走势，复用 metrics.daily_series，无数据日跳过）；问题快照分口径：指定月份=当月新增问题（issues_scope=month），未指定=未关闭问题（open，兼容旧调用）。冒烟验证通过（此前 500 系测试用不存在 brand_id 触发外键，非代码问题），测试数据已清理。
- 前端（admin/index.html）：点「生成月度复盘」先弹月份选择框（上月/上上月/上上上月，默认上月）；报告详情弹框新增「该月每日提及率走势」sparkline，问题区标题按 issues_scope 显示「当月问题」或「未关闭问题（生成时点）」。后端已重启生效，刷新后台即用。

### 9.57 新增「采集批次」台账：失败也有账可查（2026-10-30）
- 背景：用户问「无效回答有记录吗」——此前普通采集失败只写运行日志不入库，页面无法回答"计划 N 条实际成功多少"。用户确认补上。
- 后端：models.py 新增 collection_runs 表（run_id/brand/platform/adapter/planned/success/failed/skipped/citations/errors_by_type/hard_stop/dry_run/started_at/finished_at，create_all 自动建表）；collector.py run_collection 与 run_single_prompt 均落批次行（run_collection 在 finally 落一条平台级汇总，dry-run 不记；单条试采每平台一行）；admin.py 新增 GET /api/admin/collection-runs。
- 前端（admin/index.html）：侧边栏「数据与优化」组新增「采集批次」页——汇总 KPI（采集成功率=成功÷实际执行、计划/成功/失败跳过）+ 批次明细表（时间/平台/通道/计划/成功/失败/跳过/引用/失败类型中文/状态：成功·部分失败·硬阻断·试运行）。
- 验证：demo 适配器实跑一轮批次落库正确；表已建、接口已挂鉴权。后端已重启生效。

### 9.58 采集批次新增「采集详情」弹框（2026-10-30）
- 需求：批次明细每行加「详情」按钮，弹框展示该批次采集了哪些问题、每条成功/失败、采集时间。
- 后端：models.py collection_runs 加 details JSON 列（[{prompt, prompt_id, status: success|failed|skipped, error, time, cost}]，migrate.py 幂等补列）；collector.py 两处采集入口落明细——run_collection 每条提问 fetch 前记时间戳，成功/失败（含失败分类中文）各记一条，品牌配置不可用记 skipped；run_single_prompt 的 _run_row 每平台一行带单条明细；admin.py collection-runs 接口返回 details。
- 前端（admin/index.html）：批次明细表加「操作」列「详情」按钮；弹框（760px）显示批次头信息（平台/通道/时间/成功失败跳过合计）+ 明细表（提问/结果标签/采集时间/耗时/失败原因，失败原因走 RUN_FAIL_LABELS 中文映射）；功能上线前的旧批次显示空态。
- 验证：打桩适配器实跑，成功与失败分支明细均正确落库；测试数据（打桩回答、demo 批次、被改的提问 platforms）已全部清理。后端已重启生效，刷新后台即用。

### 9.59 采集批次页加分页（2026-10-30）
- 需求：批次明细列表加分页。
- 后端（admin.py collection-runs）：改为 page/page_size 分页返回（默认每页 15、上限 100），并新增 total 与 sums（该品牌全部批次 planned/success/failed/skipped 的 SQL 汇总）。
- 前端（admin/index.html）：每页 15 条；底部「共 N 条 · 第 x/y 页 + 上一页/页码/下一页」，页码显示当前页 ±2（首尾恒显、中间省略，pagerNums 辅助函数）；KPI 四卡改用后端 sums 全量汇总，不随翻页变化；详情弹框基于当前页数据不受影响。后端已重启生效，直连验证分页与汇总正确。

### 9.60 「详情」按钮上直接展示成功/失败数（2026-10-30）
- 需求：详情按钮上展示该批次采集成功和失败的数据，用 / 区分，绿色成功、红色失败。
- 处理（admin/index.html renderCollectRuns）：操作列按钮改为「详情 N/M」——N=成功（.up 绿色）、M=失败（.down 红色），斜杠浅灰；点击行为不变（打开采集详情弹框）。纯前端改动，刷新即生效。

### 9.61 采集批次时间戳修正为本地时区（2026-10-30）
- 问题：批次列表显示 03:13 而实际是 11:13——库里用 utcnow 落 UTC，接口原样返回、前端直接显示，比北京时间慢 8 小时。
- 处理（admin.py collection-runs）：返回前把 started_at/finished_at 及 details[].time 从 UTC 转服务器本地时区（replace(tzinfo=utc).astimezone()，部署在任意时区都正确）。已验证返回 11:13。后端已重启生效。
- 备注：系统全局时间戳约定仍是「库里存 UTC」，回答记录等其他页面的显示时间也是 UTC；如需统一改成北京时间显示，属后续全局改造（涉及按日统计口径，需单独评估）。

### 9.62 全局时区改造：全系统改为北京时间落库（2026-10-30）
- 背景：全系统此前用 utcnow 落 UTC，前端显示慢 8 小时，且按"天"统计是 UTC 天（北京时间 0-8 点数据记到前一天）。用户确认整体改成北京时区。
- 代码：新增 app/timeutil.py（now_cn() = 北京时间 naive datetime）；11 个文件 127 处 datetime.utcnow() 全部替换为 now_cn()（含 models 的列 default），自动补 import；collection-runs 接口撤掉 9.61 的临时时区转换（数据源已是北京时间）。
- 数据：停服状态下一次性平移全部 DATETIME 列 +8h（652 行，含 answer_records/issues/reports/prompts/articles 等），app_meta 表加标记 tz_shift_cn_2026_10_30 防重复执行；按天预聚合的 metric_daily 清空后由 recompute 重建（日期分布 10-03~10-30 正常）。
- 验证：批次/回答时间已是北京时间；now_cn() 输出正确；服务重启正常。前端无需改动（naive ISO 直接显示即为北京时间）。注意：改造前签发的管理员 token 有效期会提前最多 8 小时过期，重新登录即可。

### 9.63 分配采集：上个批次未完成时禁止创建新分配（2026-10-30）
- 需求：上一个分配采集批次没完成时，不能创建新的分配，并做好提醒。
- 后端（collect_share.py create_share）：创建分享前查该品牌下 status != done 的批次（等待领取 assigned / 采集中 running），存在则 400 拒绝，提示"还有 N 个批次未完成……请等批次完成或删除对应分享"。
- 前端（admin/index.html assignSelected）：点「分配采集」先查 /collect-assign，当前品牌存在 active>0 的分享时直接 toast 提醒（含 已完成/总数 进度），不打开创建弹框；接口异常时放行走后端兜底校验。后端已重启生效。

### 9.64 分配采集提醒改为不阻断进入（2026-10-30）
- 反馈：点「分配采集」被提醒挡住进不了界面。改为：toast 提醒照常显示，但放行打开分配采集弹框（可查看进度/删除旧分享）；真正点「生成分享链接」时由后端 400 拦截并提示原因。刷新即生效。

### 9.65 修复：分配采集拦截失效——改为分享级进度判断（2026-10-30）
- 现象：用户连建 3 条分享全部成功（截图 0/0 批、待分配 20），上一轮"未完成禁止新建"没拦住。另：此前审计日志里的"删除"记录实为排查时自建自删的测试分享（_test_share_/拦截自测），误判为人为删除，已向用户澄清。
- 根因：9.63 的拦截按「未完成的 CollectShareBatch」计数，但批次是分享页领取提问时才创建的——从未被领取的分享 0 批次，拦截条件恒不成立。
- 修复（collect_share.py create_share）：改为遍历该品牌全部分享，按批次汇总 done 提问数，done < total 即拦截（含 0 批次的全新分享）；提示带分享备注与创建时间。前端提醒条件同步改为 done < total（显示待分配/采集中明细）。验证：存在未完成分享时创建被 400 拦截，提示正确。后端已重启生效。
- 现状：当前品牌下有 3 条未完成分享（11:49/11:52/11:55 各 20 条），新建需先删除或等完成。

### 9.66 修复：分享页登录流程互斥——点 Kimi 误连 DeepSeek（2026-10-30）
- 现象：访客先点 DeepSeek「去登录」（窗口未关），再点 Kimi「去登录」，页面日志仍显示"准备打开 chat.deepseek.com"，且出现「我已登录，保存（Kimi）」按钮——把 DeepSeek 的流程误标成了 Kimi。
- 根因：share_login 对同指纹已有进行中登录任务时直接幂等返回 running（不分平台），前端随后轮询展示的是旧任务的日志和保存按钮。另 Kimi 本身缺 chat_url（后台未配置对话页地址）。
- 修复（collect_share.py share_login）：同平台重复点击仍幂等；不同平台在旧流程未结束时返回 400，提示"平台 X 的登录窗口还没关闭……每个平台的登录要分别保存，不能共用一个窗口"（前端 alert 展示）。顺带删除重复的 os.makedirs。
- 口径确认：每个平台都要各自完成一次「去登录 → 我已登录，保存」，登录态按 平台×指纹 分别落标记（login_{platform}.flag）；Kimi 需管理员先在 AI 采集设置补 chat_url。

### 9.67 分享页极简：用户只做登录保存，参数由系统配好（2026-10-30）
- 需求：分享页用户只需登录并保存状态，其余参数由管理员/系统设置好。
- 配置补齐：该品牌 Kimi 平台此前缺 chat_url，直接在 BrandPlatformConfig.execution_config 里设为 https://kimi.moonshot.cn（flag_modified 持久化，接口回读验证通过）——用户侧不再需要管理员补配。
- 页面简化（frontend/collect.html）：删除「你的浏览器指纹」卡片（十六进制串对用户无意义，指纹机制仍在 localStorage/服务端照常工作）；「缺 chat_url」改为用户可懂的「管理员配置中」；第一步标题改为「登录各平台 · 用你自己的账号」，提示语聚焦用户动作（逐平台：去登录→窗口内登录→我已登录，保存→✔），去掉服务器/档案目录等技术描述。刷新分享页即生效。

### 9.68 修复：登录后保存报「Target page, context or browser has been closed」（2026-10-30）
- 现象：访客在弹出窗口完成 Kimi 登录后（可能已手动关窗），点「我已登录，保存」报错 Target page, context or browser has been closed，平台未标记已配置，需重来。
- 根因：_bg_share_login 在 evt 置位后无条件调用 ctx.close()；若用户已手动关闭浏览器窗口，close 抛异常被 except 捕获 → 整个任务标记 failed，登录标记没落。
- 修复：ctx.close() 包 try/except 吞掉关闭失败（持久化档案目录里登录态已在）；窗口被关闭未点保存仍在轮询里报「浏览器窗口被关闭」；超时提示恢复为独立的 10 分钟文案。后端已重启生效，用户重新走一次 Kimi 登录即可。

### 9.69 提问明细勾选逻辑调整：未成功采集的默认勾选，≥1 可开分配，≥4 移到生成链接时校验（2026-10-30）
- 需求：①没成功采集（含未采集/采集失败）的提问在勾选列默认打勾；②只要有一个勾就能点开「分配采集」；③「至少 4 条」的限制移到生成分享链接时校验。
- 实现（admin/index.html）：提问明细复选框按 sample_count（全周期成功采集回答数，接口已有）判断——sample_count=0 的行默认勾选，title 提示"尚未成功采集过"；assignSelected 删除 ASSIGN_MIN≥4 的入口拦截（≥1 即可打开弹框）；「生成分享链接」按钮点击时前端校验 ≥4（弹框内也常显橙字提示），后端 MIN_SHARE=4 兜底不变。刷新后台即生效。

### 9.70 勾选规则补全：上批未完成的提问也默认勾选（2026-10-30）
- 反馈：上批分配采集没跑完，提问明细却一个勾都没有。原因：这些提问都有历史回答（含 demo 回填与早期 API 采集），按"无记录=未采集"判断全不勾。
- 修正：①api.py /prompts 新增 real_sample_count（剔除 surface='demo' 的真实采集记录数，coalesce 空串，批量一次分组查询）；②collect_share.py list_shares 新增 done_pids（已完成提问明细）；③前端 renderPrompts 并行拉 /collect-assign，未完成分享里"在单不在完成明细"的提问视为待采集，与"从未真实采集"任一命中即默认勾选；悬浮提示区分两种来源（上批未完成待采集 / 尚未真实采集过）。后端已重启生效。

### 9.71 勾选规则第三条：最近一次采集失败也默认勾选（2026-10-30）
- 背景：用户指出两条提问本轮执行失败（风控/验证码），但因有历史真实记录（API 通道）未被勾选。失败明细在采集批次 details 里可查（13:01/13:03 qwen、11:48-49 deepseek，均为风控/验证码）。
- 实现：api.py /prompts 新增 last_failed——取近 3 天采集批次 details，按提问取最近一次尝试状态，failed 即标记；前端勾选规则扩为 上批未完成 ∨ 从未真实采集 ∨ 最近一次失败，悬浮提示区分三种来源。后端已重启生效。

### 9.72 分配采集登录加确认框 + 明确「登录后不关窗、保存才关」（2026-10-30）
- 需求：打开分配采集工作台点「去登录」时先弹确认框说明流程；弹出的浏览器登录成功后不要关，点下方「保存」后再自动关。
- 后端核实无需改动：_bg_share_login 本就循环等待 evt（点「我已登录，保存」）才 ctx.close()，登录成功不会自动关窗口，行为已符合。
- 前端（frontend/collect.html）：①新增 confirmLogin 确认弹框（样式 mask/modal），说明三步：窗口内登录 → 登录成功不要关窗口 → 回本页点保存后浏览器自动关闭；确认后才调 startLogin 弹浏览器，取消则不动。②「去登录」按钮 onclick 改为 confirmLogin。③第一步提示语同步更新（登录成功后不要关闭窗口→保存后自动关闭）。前端静态文件刷新即生效。

### 9.73 分配采集工作台加「启用无头浏览器」勾选，默认有头（2026-10-30）
- 需求：第一步提示右边加可勾选的「启用无头浏览器」选项；分配采集工作台默认有头浏览器。
- 后端（collect_share.py）：FpPlatformBody 新增 headless: bool = False，share_login 透传给 _bg_share_login，launch_persistent_context 的 headless 用该参数（两处分支都改）；日志加「无头运行」标注。默认 False = 有头，与原行为一致。
- 前端（frontend/collect.html）：第一步标题右侧加复选框（默认不勾=有头，悬浮说明适用场景）；startLogin 读取勾选状态随 login 接口提交；确认弹框按有无头显示不同文案（有头=三步登录说明；无头=不弹可见窗口、后台用已存登录态配置），按钮文案对应「弹出浏览器登录/开始无头登录」。
- py_compile 通过，后端已重启生效；前端刷新即生效。

### 9.74 勾选框覆盖采集浏览器：不勾=有头采集（2026-10-30）
- 反馈（截图）：工作台「启用无头浏览器」没勾，但开始采集后浏览器还是无头跑。原因：勾选框只影响登录窗口，采集的 headless 读的是平台 execution_config（浏览器模拟页保存值，qwen 为 true），两者不通。
- 修复：勾选框状态贯穿登录+采集全链路——collect_share.py StartBody 新增 headless（默认 False），_run_batch 接收并透传 collector.run_single_prompt(headless=…)；collector_browser.prepare 新增 headless 覆盖参数（None=用平台配置），_ctx_key 加入 headless 防止复用旧无头上下文；批次启动日志标注「有头/无头」。前端 startCollect 读取 headlessChk 随 /start 提交，startHint 说明默认有头会弹采集窗口。三个后端文件 py_compile 通过，后端已重启生效。

### 9.75 风控冷却期间锁定「开始采集」按钮（2026-10-30）
- 反馈：风控中止提示"等 10 分钟再采集"，但立刻点开始仍能采集。需求：冷却期间按钮不可点。
- 后端（collect_share.py）：_run_batch 风控中止分支补记 b.done_at（冷却起点）；新增 COOLDOWN=10 分钟常量；start_batch 校验 failed 批次 done_at+10min 内拒绝重启（400 报剩余分秒），防止绕过页面直接调接口。
- 前端（collect.html）：新增 COOLDOWN 状态与倒计时——renderWorkbench 依 b.done_at 算冷却截止；updateStartState 在配置就绪但冷却未结束时锁定按钮并每秒显示「风控冷却中，MM:SS 后可重试」，倒计时结束自动恢复；风控提示卡文案同步改为"按钮已锁定 10 分钟"。py_compile 通过，后端已重启生效，前端刷新即生效。

### 9.76 工作台加「清除指纹数据」按钮：清本人登录档案重新登录（2026-10-30）
- 需求（截图红框）：第一步标题右侧加按钮，清除本人指纹记录、重新登录。
- 后端（collect_share.py）：新增 POST /{token}/reset——校验指纹格式（仅十六进制/-/_，防路径越权），拒绝在登录流程进行中或批次采集中清除；删除 data/browser_profiles/{fp} 整个档案目录（含各平台 login_*.flag 标记），返回 removed。
- 前端（collect.html）：第一步标题行右侧新增红色「清除指纹数据」按钮（位于无头勾选框左侧）；点击弹确认框（说明删全部平台登录档案、已采集数据不受影响），确定后调 reset 接口并刷新平台清单（全部回到未配置状态）。py_compile 通过，后端已重启生效。

### 9.77 清除数据改为按平台（9.76 的调整）（2026-10-30）
- 需求：不要把清除放标题栏，放到每个渠道后面——已配置显示「✔ 已配置 + 清除数据」，未配置显示原「去登录」。
- 后端（collect_share.py）：新增 POST /{token}/reset-platform（fp+platform）——校验指纹格式、拒绝登录/采集进行中；删该平台 login_{platform}.flag，并尽力用无头持久上下文清掉该平台域及其父域 Cookie（共享档案下只摘该平台，其他平台不受影响）。原 /reset 整指纹清理接口保留备用。
- 前端（collect.html）：移除标题栏「清除指纹数据」按钮；已配置行右侧加红色「清除数据」小按钮；resetPlatform() 弹确认框（仅清该平台、需重新登录）→ 调接口 → 刷新清单。py_compile 通过，后端已重启生效。

### 9.78 采集批次状态标签修正：全跳过的批次不再显示「成功」（2026-10-30）
- 反馈（截图）：qwen API 采集因配置不可用整批跳过（成功 0/失败 0/跳过 1），状态列却标绿色「成功」。
- 原因：状态标签只判了 hard_stop/dry_run/failed，failed=0 就兜底「成功」，没考虑 success=0 且 skipped>0 的情况。
- 修复（admin/index.html renderCollectRuns）：状态判定改为 硬阻断 > 试运行 > 部分失败（success&failed）> 失败（仅 failed）> 成功（仅 success）> 跳过（兜底，success=failed=0）。纯前端改动，刷新后台即生效。

### 9.79 停止采集卡「停止中…」：15 秒后升级「强制停止」，后端杀浏览器进程（2026-10-30）
- 反馈（截图）：点停止采集后一直卡在「停止中…」。原因：停止是协作式（等当前这条采完才生效），当前提问卡住（如 qwen 弹滑块验证码/页面无响应）就永远停不下来。
- 后端（collect_share.py）：StopBody 新增 force；新增 _kill_profile_browsers(fp)——按指纹档案目录匹配进程命令行（Windows 用 PowerShell Get-CimInstance 查 PID + taskkill /T /F 杀进程树，Linux 用 pgrep/pkill），杀掉后 Playwright 立即报 TargetClosed 退出，循环检测 stop_evt 收尾为 assigned；force 时批次日志记「已执行强制停止」。
- 前端（collect.html）：点停止 → 按钮「停止中…（等当前这条结束）」；15 秒仍未停 → 按钮变红色「强制停止」可再点 → 调 /stop?force=true；弹窗内 mStop 绑定改为显式 () => stopCollect(false)（防 MouseEvent 误当 force）。
- 附：本次后端重启导致采集线程丢失，用户当前卡住的批次点「停止采集」即会走孤儿批次复位（assigned），可直接重新开始。py_compile 通过，后端已重启生效。

### 9.80 提问明细默认勾选修正：API 采集成功后不再默认勾（2026-10-30）
- 反馈（截图）：API 采集成功了，分配采集待续分的提问仍然默认勾着。
- 原因：当时口径是「上批分配采集没跑完的待采集提问」一律默认勾（9.70），没看中途是否已用 API 通道成功采集。
- 修正（admin/index.html renderPrompts）：默认勾条件改为 上批待采集 且（从未真实采集 real_sample_count=0 ∨ 最近一次采集失败 last_failed）。API/浏览器成功过（最近一次尝试为成功）就不再默认勾；悬浮提示分四种情形说明。纯前端，刷新后台生效。

### 9.81 勾选口径定为「批次固定制」（2026-10-30）
- 背景：9.80 改成"最近成功就不勾"后用户发现全空了——期间又跑了一轮 API 采集全部成功，17 条待续分全不勾；用户明确口径：分配采集选中名单要固定住，这一批全部采集完成（勾清零）才能进行下一批。
- 实现（admin/index.html renderPrompts）：有进行中分享 → 批次名单（done_pids 之外的 prompt_ids）固定默认勾选，AI 采集成功也不解锁；无进行中分享 → 恢复建议勾选（从未真实采集 ∨ 最近一次未成功，含 failed/skipped）。悬浮提示区分两种状态。
- 附：后端 api.py last_failed 判定已扩为 st != "success"（skipped 也算未成功，9.80 后半段修复保留）。刷新后台生效。

### 9.82 批次完成闸门：任一勾选项未成功都不进入下一批（2026-10-30）
- 需求：AI 接口采集和分配采集统一遵守同一闸门；勾选名单中只要还有 1 项未完成，就必须停在当前批，不能继续后面的 query，也不能换模式抢跑下一批。
- 后端（admin.py）：新增 prompt_collect_batches 持久化 AI 批次；逐项执行，首个失败/跳过/半平台成功即停止；任务状态改为 incomplete，返回 completed/pending_prompt_ids，重试必须保留全部 pending 项并优先补采。服务重启后由数据库恢复待办；同品牌存在未完成分配分享时，AI 采集返回 409。
- 后端（collect_share.py + models/migrate）：分配批次新增 prompt_results 逐 query 结果并逐条落盘；只有每项所有目标平台均成功才将批次标 done。任一项失败/跳过即停、保留名额；重试跳过已成功项。create_share 也会拦截同品牌未完成的 AI 批次。
- 前端（admin/index.html + frontend/collect.html）：固定锁定未完成勾选项，AI 状态显示 incomplete；分配工作台逐项展示完成/失败/跳过，按钮改为「继续采集未完成项」，全部成功后才释放并允许领取下一批。
- 验证：py_compile、页面内嵌 JS 语法检查通过；打桩模拟「p1 成功、p2 失败」时两链路均未调用 p3，AI/分配状态均为 incomplete；数据库迁移已补 prompt_results，新表 prompt_collect_batches 可由重启恢复待办；后端已重启。

### 9.83 修复分配采集分享级闸门：另一指纹不能提前领下一批（2026-10-30）
- 背景：9.82 独立验收发现，同一分享第一批 incomplete 时，第二个指纹仍能领取 p4–p6；原 open_share 只检查“同一指纹”的未完成批次。
- 修复（collect_share.py open_share）：领取前对 collect_shares 主记录 with_for_update() 加行锁；同指纹优先返回当前批，否则只要 share_id 下存在任一 status != done 的批次即返回 409，禁止领取下一批。全部成功 done 后才正常分配下一组 3 条。
- 复验：`python _shot/accept_982/accept_982.py` → 51/51 PASS；额外两指纹并发领取测试得到一个 200、一个 409，DB 只创建 1 个批次。验收报告已更新为 PASS。

### 9.84 新增「统计指标定义」管理页 + 发布上线服务器（2026-11-02）
- 需求（截图）：侧栏「采集批次」上方增加「统计指标定义」，列出 提及率/正面率/信息准确率/提及·正面·准确达标天数/执行亮点 等，可增可改。
- 后端（models.py + routers/admin.py）：新增 MetricDef 表（brand_id/name/definition/target/sort_order/时间戳，按品牌隔离）；新增 /api/admin/metric-defs 五接口（list/create/get/put/delete），同品牌同名查重 + audit_log，写法对齐 style-profiles。新表由 create_all 启动自动建。
- 前端（admin/index.html）：导航项置于「采集批次」上方；views 注册 renderMetricDefs；列表/新增/编辑/删除复用 viewHead/table/rowBtn/uiConfirm；空库自动幂等载入 7 项默认指标（提及达标天数按去重保留 1 条）。
- **部署（geo.zs-sy.com）**：代码打进镜像（无代码卷挂载），流程 = 备份服务器旧文件至 /root/geo_bak_20261102_metricdefs → scp 上传 3 个改动文件 → `docker compose build geomonitor-api && up -d`。验收：容器 healthy、容器内与公网 https://geo.zs-sy.com/geomonitor/api/health 均 ok、metric_defs 表已建、/api/admin/metric-defs 未带鉴权返回 401（路由已挂、鉴权正常）。
- 环境备注：本地 backend/.env 缺失，回退占位密码连不上本地 MySQL（1045），本地跑后端需补真实 DATABASE_URL；线上为容器 geomonitor-db，不受影响。

### 9.85 修复顶栏刷新闪现已删除品牌「蒙牛」（2026-11-02）
- 反馈（截图）：蒙牛已删除，每次刷新后台顶栏先显示「蒙牛」。
- 排查：DB 与 /api/meta 均正常（软删 deleted_at 置位、接口只返回存活品牌 新华三/KEEP）；根因是前端静态模板硬编码——admin/index.html 顶栏 `<span id="brandName">蒙牛</span>`、frontend/index.html 侧栏 `蒙/蒙牛`、app.js 数据摘要「品牌 蒙牛」与 AI 快捷问答回复「当前蒙牛品牌提及率」均写死。
- 修复：admin 顶栏与前台侧栏占位改为「…」（meta 加载后由 JS 动态替换）；app.js 数据摘要与问答回复改为动态取 `state.meta.brand.brand_name`。admin 中其余「蒙牛」为输入框示例 placeholder，保留。app.js 语法检查通过。
- 部署：备份至 /root/geo_bak_20261102_brandfix → scp 3 文件 → build + up -d → 线上 grep 验证顶栏已是「…」、app.js 零残留。

### 9.86 解除分配采集「至少 4 条」限制（1 条即可）+ 修复 root_path 导致的权限越权（2026-11-02）
- 需求：生成分享链接最低 1 条即可；0 条时提示「最少选择一个query」。先出技术方案 v1→v2 两轮评审后实施。
- 后端（collect_share.py）：MIN_SHARE 4→1；400 文案统一「最少选择一个query」；`GET /collect-assign` 响应增加 `min_share`（含既有 brand_id 参数，未覆盖丢失）。
- 前端（admin/index.html）：`openAssignModal(ids, minShare=1)` / `renderAssignShare(body, ids, minShare=1)` 参数贯通；生成校验 `ids.length < minShare`（阈值来自接口，兜底 1）；0 条提示与说明文案改写为「每位协作者最多领取 3 条；不足 3 条时按实际剩余数量分配」。
- **实施中发现既有越权漏洞（与本次需求无因果）**：`auth_admin.guard()` 用 `request.url.path` 比对 PERM_MAP，线上 root_path=/geomonitor 使路径恒带前缀 → 所有栏目权限校验被跳过。实测非超管可无 prompts 权限创建分享（200）、无 audit 权限读日志（200）。修复：guard 先剥离 root_path 前缀再比对（+4 行）。回滚点 /root/geo_bak_20261102_minshare/backend/auth_admin.py。
- 验收（线上隔离数据，KEEP 品牌，测后清理）：**16/16 PASS** —— P1-P5 权限回归（两种 URL 形态 GET/POST/audit 全 403、403 不产生记录）+ M0-M9 主链路（min_share=1 契约、空数组 400 且无记录、重复 ID 去重 total=1、1 条可领取、第二指纹 exhausted=true 非 409、统计 total=1 无负数、数据清理干净）。
- 备注：测试中一次越权 POST 残留的空说明分享会触发「上一个分享未完成」拦截，验证时需先清理；已在验收脚本中处理。

### 9.87 平台列表排序：国内渠道置顶（2026-11-02）
- 需求：采集设置等处的平台列表把国内渠道排在海外渠道前面。
- 实现（platforms.py）：新增 `PLATFORM_DISPLAY_ORDER`（国内 deepseek/doubao/yuanbao/kimi/qwen/wenxin → 海外 chatgpt/gemini/claude/perplexity → 未知平台最后）与 `platform_sort_key()`。
- 应用：`/api/meta`（api.py）与 `/collector/adapters`（admin.py）两处列表按该键排序——采集设置、分配采集、提问渠道勾选、前台监测表全部统一生效。
- 验证：本地 py_compile + 排序单测通过；发布后线上 `/api/meta` 实测顺序为 deepseek, doubao, yuanbao, kimi, qwen, wenxin, chatgpt, gemini, claude, perplexity。备份 /root/geo_bak_20261102_platformorder。

### 9.88 引用标题抓取修复（采集侧 + 显示兜底 + 存量回填）（2026-11-02）
- 现象：引用文章排行出现「文章 #2048057191324819853」「play.google.com」这类坏标题。
- 根因：①浏览器通道 `_harvest_links` 只取 href，`_citations` 直接 `title=host`，从不抓页面/链接标题；②显示层 `_article_label` 的可读段分支被 `not looks_like_domain` 门控（该场景恒为 False），实际永远走不到，只能落到域名或「文章 #ID」。
- 采集侧（collector_browser.py）：`_harvest_links` / `_expand_citations` 改为返回 `{href, text}`（链接可见文本）；新增 `_clean_link_text()` 过滤空/纯域名/「链接」「查看」等按钮文案；`_citations` 兼容字符串与 dict，标题优先用链接文本、失败回退域名。
- 显示层（api.py `_article_label`）：重写兜底顺序 —— 商店 `?id=` 应用包名（Google Play · com.xxx）→ 末段可读 slug → 次末段 slug（仅当含连字符/中文/较长，避免 aibrief 这类栏目名）→ 「域名 · #ID」；新增 `_GENERIC_SEGMENTS` 与 `_readable_segment()`，过滤 details/article/answer 等通用段与 A2026…、1363571_961592_0 这类 ID 串。
- 存量回填（新增 backend/scripts/fix_cite_titles.py）：对 title 为空/等于域名的引用，先实测抓 og:title/<title>（含验证页文案过滤），失败再用 URL 兜底；`trim_site_suffix()` 去掉「| 站点名」后缀。线上 20/20 条全部改善，复跑 0 条残留。例：`文章 #952694580` → `Keep - AI 运动教练`；`play.google.com` → `Google Play · com.bpmhealth.boostcamp`。
- 验证：本地 py_compile + 10 类真实 URL 单测；线上 `/api/dashboard/overview` 排行 8 条全部可读。备份 /root/geo_bak_20261102_citationtitle。

### 9.89 清空「新华三」今天之前的业务数据（2026-11-02）
- 需求：把新华三今天以前的数据全部清空，只保留设置里的东西。
- 盘点（brand_id=1792710969272073230，全部 519 条回答都在 2026-11-02 之前，今天 0 条）：answer_records 519 / answer_mentions 775 / citations 81 / metric_daily 180 / collection_runs 84 / issues 17 / reports 2 / articles 4 / article_links 6 / materials 3 / prompt_collect_batches 1 / collect_shares 1 / collect_share_batches 8（无 brand_id，按 share_id 关联）= **1701 行**。
- 顺序：先整库备份 `mysqldump → /root/geo_dump_before_purge_20261102.sql`（1.4M，34 段 INSERT，dump completed 校验）→ 临时表标记待删 answer/articles → 动态扫 information_schema 找所有 answer_id / article_id 子表先删 → 再删父表 → 按 brand_id+时间删其余 → 最后重置聚合字段。
- 保留（设置类）：brands、prompts 20 条、prompt_groups 2、metric_defs 7、brand_platform_configs 10、ai_gen_configs 2、sentiment_configs 1、competitors 2、style_profiles 1、platforms 10，以及全局 audit_logs。
- 关键点：光删明细不够——`prompts` 的 exposure/score/sample_count/daily_avg_score/fluctuation/trace_article_cnt 是冗余聚合，不归零前端仍显示旧指标；`brands.task_count` 同理。两者已一并重置。
- 脚本（新增，可复用）：`backend/scripts/purge_brand_data.py`（默认 dry-run，`--apply` 才写库，单事务）、`verify_purge.py`（清零/保留/聚合/跨品牌隔离四项校验）、`inspect_purge_scope.py`（品牌盘点）。
- 复验：12 项清零 **ALL PASS**、9 项设置保留完好、prompts 聚合全 0、KEEP 品牌 5 条回答未受影响、`/api/meta` 200 正常。
- 回滚：`docker exec -i geomonitor-db mysql -uanswerbit -p*** answerbit_geo < /root/geo_dump_before_purge_20261102.sql`。

### 9.90 删除「新华三」全部用户提问（2026-11-02）
- 需求：把新华三的用户提问也删除（9.89 保留了 prompts，本次一并清）。
- 删除：prompts **20 条** + prompt_groups **2 个**（场景类 3 条 / AI基础设施选型 17 条）。子表 prompt_tag_rel、article_prompts 经动态扫描 prompt_id 列确认无关联残留（0 行）。
- 说明：分组一并删除——提问清空后空分组只剩空壳；分组名已记入本文件，需要可原样重建。
- 脚本（新增，可复用）：`backend/scripts/purge_prompts.py`（默认 dry-run，`--apply` 写库，`--keep-groups` 可只删提问保留分组）。
- 复验：12 项业务数据仍全 0，prompts/prompt_groups 归 0，metric_defs 7、平台配置 10、竞品 2、AI 生文 2、情感 1 全部保留，KEEP 品牌 5 条回答未受影响，`/api/meta` 200。
- 回滚：`/root/geo_dump_before_purge_20261102.sql`（17:07 全库备份，含这 20 条提问与 2 个分组）。

### 9.91 输入框示例默认跟品牌名走（2026-11-02）
- 需求（截图）：新增分组弹窗的分组名称示例写死「如：蒙牛GEO、蒙牛吃的」，要默认跟当前品牌。
- 修改（admin/index.html）：openGroupModal / openMaterialModal 内取 `state.meta?.brand?.brand_name`，两处 placeholder 动态化——分组名称「如：新华三GEO、新华三相关的提问」、素材标题「如：新华三2026年中报道」。品牌新建表单的两处蒙牛示例保留（新建场景没有当前品牌可引用）。
- 部署：备份 /root/geo_bak_20261102_brandname → scp admin/index.html → build + up -d，容器 healthy、线上 /admin/ 200，镜像内确认 2 处已动态化、残留「蒙牛」仅剩品牌表单 2 处。

### 9.92 文章编辑：来源可编辑（2026-11-02）
- 需求（截图）：文章管理编辑弹窗的「来源」是只读文本，要能改。
- 后端（admin.py）：ArticleStateUpdate 增加 origin 字段，PATCH /articles/{id}/meta 校验取值 ai/local/published（非法值 400），改动计入 audit changed。
- 前端（admin/index.html）：编辑弹窗「来源」只读 div 改为下拉（AI 生成 / 本地导入 / 外部发布，选项由 ART_ORIGIN_MAP 生成），保存时随 meta PATCH 提交；保存后列表刷新。
- 提醒：origin 变更会影响内容管理页 Tab 归类（user Tab 过滤 origin!=ai），属编辑预期行为。
- 验证：py_compile + 内嵌 JS node --check 通过；部署后容器 healthy、线上 /admin/ 200、镜像内确认新代码生效。备份 /root/geo_bak_20261102_artorigin。

### 9.93 修复概览「引用文章排行」状态列恒显示「待发布」（2026-11-02）
- 反馈（截图）：排行里知乎、Google Play 等站外引用全挂「待发布」徽章。
- 根因：`_article_rank_rows` 返回的行根本没有 status 字段，前端 `x.status === 3 ? "已追踪" : "待发布"` 恒走 else → 所有行永远「待发布」；站外引用本无状态可言，系统内已发布文章也被错标。
- 修复：①后端（api.py）文章反查时同时取 `article_state`，命中登记文章的行回填 article_id + article_state，未命中为 null；②前端（admin/index.html）状态列改为——命中文章按 ART_STATE_MAP 显示真实状态（待发布/生成中/已发布/已调整…），未命中显示灰色「站外内容」。
- 验证：py_compile + 内嵌 JS node --check 通过；容器内直连 `_article_rank_rows`（KEEP 品牌）8 条全部正确输出 article_state=None（均为站外引用）；部署后容器 healthy。备份 /root/geo_bak_20261102_rankstatus。
- 备注：前台 frontend/assets/app.js 的状态逻辑基于文章自身字段，无此 bug，未改。

### 9.94 概览「引用文章排行」默认只看自家文章 + 自家/全部信源切换（2026-11-02）
- 讨论：站外信源该不该出现在这个榜。结论——站外是 GEO 的核心观察对象（AI 提到你时引用了谁），但原形态全是应用商店下载页、且域名排行已覆盖域名维度，属于重复且不可行动。
- 改法（admin/index.html）：卡片抽出 `artRankCardInner()`；右上角两个 chip「自家 / 全部信源」，默认 `ovArtScope="own"` 只列 `article_id` 非空的系统内登记文章（带真实状态、可点进详情）；切「全部信源」才混入站外 URL（灰色「站外内容」tag）。空态文案区分两种范围。
- 实现：`ovArticles` 缓存当前概览数据，`setOverviewArtScope()` 只重绘该卡 `#cardArtRank` 的 innerHTML，不重新请求接口。
- 验证：内嵌 JS node --check 通过；部署后容器 healthy、线上 /admin/ 200、镜像内确认函数已生效。备份 /root/geo_bak_20261102_artscope。

### 9.95 设置 → 用户管理 + 前台 /app 强制登录（2026-11-03）
- 需求：后台「设置」里增加用户管理；前台 app 页面必须这些用户登录后才能查看。
- 决策（已确认）：用户按「可查看品牌」分配，越权品牌 403；入口仅超级管理员可见；前台账号只读（写操作仍走后台）。
- 后端模型：`models.PortalUser`（portal_users：username/password_hash/display_name/brand_ids JSON/enabled/expires_at/remark/last_login_at），`create_all` 自动建表，与 admin_users 完全隔离。
- 后端路由：
  - `routers/portal_auth.py`：`POST /api/portal/auth/login|logout`、`GET /api/portal/auth/me`；会话用 HttpOnly Cookie `ab_portal`（30 天，SameSite=Lax，按 X-Forwarded-Proto 决定 Secure）——前台有 `<img src>` 类资源请求，只能靠 Cookie 带凭证。
  - `portal_gate` HTTP 中间件（main.py 里先注册、CORS 后注册成外层）：`/api/*` 默认必须登录；公开白名单 = `/api/health`、`/api/portal/auth/*`、`/api/collect-share*`、`/api/mcp*`、`/api/admin*`、`/api/audit*`（后两者由各自 guard 鉴权）；后台管理员令牌直接放行；前台会话非 GET 一律 403「只读账号」；`brand_id` 必须在授权列表，缺参数 403。
  - `routers/portal_admin.py`：`/api/admin/portal-users` 增删改查（super_guard，仅超管），品牌 id 落库前按真实品牌清洗。
  - `api.py`：`_scoped_brands()` 让 `/api/meta`、`/api/brands`、`/api/team/overview` 三个聚合接口按会话品牌过滤（否则列表能绕过单条校验看到别家品牌）。
- 会话失效：停用、改密、改品牌范围、改到期日都会把该用户所有 token 踢掉；中间件用登录时写入内存的身份快照（含 brand_ids/expires_at），每请求不查库。
- 前端（frontend）：index.html 加登录层（`#portalLogin`）+ 顶条用户名/退出；app.js 统一在 `/api/*` 请求补 `brand_id`、401 回登录层、`adminApi` 前台直接拦成「只读视图」；文章新增/编辑、品牌新增/编辑/删除、平台启停入口在 portal 模式隐藏；截图 img 带 brand_id。
- 后台（admin/index.html）：设置分组新增「用户管理」（超管可见），列表显示可看品牌/状态/有效期/最近登录，弹窗支持用户名、密码、显示名、品牌多选、到期日、备注、启用；未分配品牌时二次确认。
- 部署：备份 `/root/geo_bak_20261103_portal/`（src_backup.tgz 2.7M + geo_before_portal.sql 552K）→ scp 10 个文件 → build + up -d。
- 验收：本地 29/29 PASS（未登录 401、越权品牌 403、缺 brand_id 403、写操作 403、前台会话进后台 401、停用/到期/改密即时失效、health/collect-share 公开）；生产实测登录 200、meta/brands 只剩「新华三」、KEEP 403、POST 403；临时验收账号已删除，portal_users 现为 0 条（需在后台创建首个用户）。
- 回滚：`cd /geomonitor && tar xzf /root/geo_bak_20261103_portal/src_backup.tgz && docker compose build geomonitor-api && docker compose up -d geomonitor-api`；库回滚用 geo_before_portal.sql。
- 注意：登录态存内存，容器重启后前台用户需重新登录（与后台管理员一致）。

### 9.96 新增 /dl/ 静态下载目录（auto-upload.zip）（2026-11-03）
- 需求：把 `D:/htdocs/Agent-Ai/auto-upload.zip`（148M）放到服务器，给一个下载链接。
- 做法：复用 cr-nginx 已有的 bind 挂载 `/opt/zssy/www -> /www`，在其下建 `dl/`，上传 `auto-upload.zip`；geo.zs-sy.com 配置新增 `location ^~ /dl/ { alias /www/dl/; autoindex off; }`（关闭目录浏览，no-store）。
- 配置落两处：宿主机 `/opt/cashregister/deploy/docker/nginx/conf.d/geo.zs-sy.com.conf`（镜像 COPY 源，重建不丢）+ docker cp 进 cr-nginx 并 `nginx -s reload`（热重载，未重启容器，其他站点无影响）。
- 备份：`/root/geo_bak_20261103_dl/geo.zs-sy.com.conf.bak`。
- 链接：https://geo.zs-sy.com/dl/auto-upload.zip
- 校验：本地 md5 62983f2d57e700f6d0afe7f490cd04a0 = 服务器磁盘 md5 = HTTP 实际下载 md5；content-length 154239066；支持 Range（206）；/dl/ 目录 403；/app/ /admin/ /api/health 均 200 无回归。
- 备注：该目录公开可下载（无鉴权），换文件直接覆盖同名文件即可；删文件即链接失效。

### 9.97 文章编辑弹窗：标题点击复制 + 正文 HTML 预览 + 复制正文按钮（2026-11-04）
- 需求（截图）：内容管理编辑弹窗 ①标题点击可复制 ②正文按 HTML 展示 ③「保存修改」旁边加复制按钮。
- 实现（admin/index.html，showArticleDetail）：
  - 新增工具函数：`copyPlain()`（纯文本复制，execCommand 兜底）、`copyRichHtml()`（ClipboardItem 同时写 text/html + text/plain，兜底选区 execCommand，公众号/头条编辑器粘贴保留排版）、`mdToHtml()`（轻量 Markdown→HTML，支持 #/引用合并/有序无序列表/分割线/加粗/斜体/行内代码/链接，不引外部库）。
  - 标题加 id=artDetailTitle，点击复制标题并 toast。
  - 正文区加「编辑 / HTML 预览」分段切换，默认预览：预览用 mdToHtml 渲染当前编辑框内容（编辑后切回预览即时更新），带 scoped 样式（.artPrev）；切编辑回到 textarea，保存逻辑不变（始终读 textarea 值）。
  - 按钮行新增「复制正文」：把当前内容渲染成 HTML 后富文本复制，纯文本兜底为原始 Markdown。
- 验证：内嵌 JS node --check 通过；mdToHtml 用截图真实内容片段实测输出正确（blockquote/h3/ol/ul/b/a/code）；部署后容器 healthy、线上 /admin/ 200、镜像内新代码生效。备份 /root/geo_bak_20261104_artcopy。

### 9.98 文章编辑弹窗：新增「复制 HTML」按钮（2026-11-04）
- 需求（反馈）：HTML 预览没问题，但要能复制 HTML 全文。
- 实现：按钮行在「复制正文」（富文本）旁新增「复制 HTML」——把 mdToHtml 渲染结果当纯文本复制（copyPlain），供贴 HTML 源码的场景。
- 验证：node --check 通过；部署后容器 healthy、线上 /admin/ 200、镜像内确认生效。备份 /root/geo_bak_20261104_artcopy/index.html.v1。

### 9.99 用户提问点标题 → 内容管理按该提问过滤文章（2026-11-04）
- 需求（截图）：提问明细里点击 query，跳到内容管理，查看这个 query 下面的文章。
- 实现（admin/index.html，纯前端，无后端改动）：
  - 提问明细的提问标题改为蓝色可点击（悬停提示），onclick=goQueryArticles(promptId)。
  - goQueryArticles：从 state.prompts 取 query_str，置 artState.{tab=all,q="",queryId,queryStr} 后 switchView("articles")。
  - renderArticles：queryId 存在时按 a.query_id 过滤；搜索框旁显示「🔗 提问文本 ✕」蓝色标签，点 ✕（clearArticleQueryFilter）清除；空态文案区分「该提问下暂无关联文章」。
  - switchView 离开内容管理时连同 queryId/queryStr 一起清空（与 artState.q 同策略），避免残留过滤。
- 验证：node --check 通过；部署后容器 healthy、线上 /admin/ 200、镜像内确认生效。备份 /root/geo_bak_20261104_artcopy/index.html.v2。

### 9.100 评分锁定线：>93 分的文章禁止重新评分（2026-11-04）
- 反馈：用户记得「大于93分的文章要锁住不让评分」，但代码里找不到锁。核实结论：当前代码、tasks.md 全部历史（9.6 起）、git 全部提交里都没有过这条规则——**从未实现过，不是改丢的**。本次补上。
- 后端（admin.py）：新增 `SCORE_LOCK_THRESHOLD = 93`；`POST /articles/{id}/score` 在 `quality_score > 93` 且非「超管 + force=1」时返回 409，提示分数与解锁方式。生成流程的自动评分走 `_score_article()` 内部函数，不受影响。
- 前端（admin/index.html）：卡片操作区——锁定文章把「评分」按钮换成「🔒 N 分已锁定」徽章（半透明、悬停说明）；普通管理员点击 toast 提示；超管（ME.is_super）点击弹确认后走 `scoreArticle(id, true)` → `?force=1` 强制重评（scoreArticle 增加 force 参数，确认弹窗标题区分）。
- 验证：py_compile + 内嵌 JS node --check 通过；部署后容器 healthy、线上 /admin/ 200、镜像内确认生效。备份 /root/geo_bak_20261104_scorelock/。

### 9.101 风格画像 / 知识库删除权限：仅超管（2026-11-04）
- 需求：风格画像和知识库除了超管都不能删，删除按钮只有超管可见。
- 前端（admin/index.html）：风格画像列表行、知识库文件夹行、知识库素材行的「删除」按钮改为 `${ME.is_super ? ... : ""}`——普通管理员看不到删除入口（移动/预览/网站抓取/编辑不受影响）。
- 后端（admin.py）：`DELETE /materials/{id}`、`DELETE /style-profiles/{id}` 先 `get_current_admin()`，非超管直接 403「仅超级管理员可删除…」，绕前端调用也删不掉。
- MCP（mcp_api.py）：`DELETE /mcp/style-profiles/{id}`、`DELETE /mcp/materials/{id}` 在 ctx.ensure(模块) 后加 `if not ctx.is_super: 403`——外部 Agent 令牌所属管理员非超管时同样禁止删除（读/写/更新不受影响）。
- 验收（本地库，5 项 + MCP 2 项全过）：P1/P2 普通管理员删画像/素材 403；P3 超管建临时画像 200；P4/P5 超管删临时画像/素材 200；MCP 令牌（非超管）删画像/素材均 403。测试账号与令牌已清理，数据恢复原状（profiles 1 / materials 4）。
- 部署：备份 /root/geo_bak_20261104_delperm/ → scp 3 文件 → build + up -d，容器 healthy、线上 /admin/ 200、镜像内确认生效。

### 9.102 「统计指标定义」「采集批次」纳入栏目权限（2026-11-04）
- 反馈：管理员权限编辑里没有「统计指标定义」这一项，导致该栏目无法授权（顺带发现「采集批次」同样缺失）。
- 原因：前端 NAV_PERMS 与后端 PERM_ALL / PERM_MAP 都是白名单式枚举，新增栏目时漏登记 → 权限弹窗里没有勾选项；后端 PERM_MAP 未映射的路径按「放行」处理，所以这两个栏目此前对**所有已登录管理员**实际可访问（越权口子）。
- 前端（admin/index.html）：NAV_PERMS 增加 `["metricDefs","统计指标定义"]`、`["collectRuns","采集批次"]`（排在「回答记录」之后，与左侧导航顺序一致）；权限弹窗勾选框、"栏目权限"标签、左侧导航显隐、firstAllowed 兜底全部随 NAV_PERMS 自动生效。
- 后端（auth_admin.py）：PERM_ALL 增加 metricDefs / collectRuns；PERM_MAP 增加 `("/metric-defs","metricDefs")`、`("/collection-runs","collectRuns")`（前缀同时覆盖带 id 的详情/改/删路径）。
- 兼容性：未给存量普通管理员自动勾选——他们此前看不到这两个导航项，行为不变；需要谁用，超管在「管理员管理 → 编辑 → 可查看栏目」里勾上即可（线上现有 2 个普通管理员仍是原 15 项）。
- 验收（本地库，16 项全过）：未授权读/写指标、读指标详情、读采集批次均 403；已授权栏目 /audit 仍 200；勾选后读指标、读采集批次、新增/删除临时指标均 200；超管两项均 200；测试账号/临时指标/日志已清理。
- 部署：备份 /root/geo_bak_20261104_permmetric/ → scp admin/index.html + backend/app/routers/auth_admin.py → build + up -d；容器 healthy，线上 /admin/ 200、/api/health 200，镜像内 PERM_MAP 解析三条路径均命中新 key，未登录访问两接口 401。

### 9.103 统计指标定义：删除按钮/删除接口仅超管（2026-11-04）
- 需求：统计指标定义页面除超管外，其他管理员看不到删除按钮。
- 前端（admin/index.html，renderMetricDefs）：操作列的「删除」改为 `ME.is_super ? rowBtn(...) : ""`；页头说明文案同步（普通管理员显示「可按品牌新增、编辑（删除仅限超级管理员）」）。新增/编辑保持开放。
- 后端（admin.py，DELETE /metric-defs/{def_id}）：入口处 `get_current_admin()` 校验，非超管 403「仅超级管理员可删除统计指标定义」，绕前端直调也删不掉（与 9.101 画像/素材同一套三层一致做法；MCP 无指标模块，无需改）。
- 验收（本地库，8/8 PASS）：普通管理员（仅授权 metricDefs）读列表/新增/编辑 200、删除 403；超管删除 200；未登录删除 401；测试账号与临时指标已清理。
- 部署：备份 /root/geo_bak_20261104_metricdel/ → scp 2 文件 → build + up -d；容器 healthy、线上 /admin/ 200、镜像内 403 文案与前端 is_super 判断均生效。

### 9.104 用户提问：删除仅超管 + 新增「复制标题」列（2026-11-04）
- 需求：① 用户提问的删除按钮只有超管能看到 ② 提问明细增加一列，点击复制标题。
- 前端（admin/index.html）：
  - 提问分组行、提问明细行的「删除」改为 `ME.is_super ? ... : ""`（新增/编辑/启停/AI 抓取不受影响）。
  - 提问明细表头插入「复制标题」列（在「提问」后），单元格为可点的「复制」小标签，点击调用新增的 `copyPromptTitle(id)` → copyPlain 写剪贴板并 toast「标题已复制」（失败有兜底提示）。
  - 表头第 0/1 列仍由 JS 改成全选框与「分配采集」按钮，新列插在第 2 位不影响这两处索引。
- 后端（admin.py）：`DELETE /prompts/{id}`、`DELETE /prompt-groups/{id}` 入口加 `_require_super_only(...)`，非超管 403（复用线上既有辅助函数）。
- 验收：本地 12/12 PASS（普通管理员建/改 OK，删提问/删分组 403；超管删除 OK；未登录 401；静态检查列与 is_super 判断存在）；线上用临时普通管理员探测 8/8 PASS（三条删除均 403，已授权栏目可访问、未授权栏目 403、未登录 401），临时账号已删除。

### 9.105 事故与修复：本地后端代码落后线上，覆盖导致功能回退（2026-11-04）
- 现象：9.103 部署时把本地 `admin.py` 覆盖到线上后发现线上文件从 5231 行变 4836 行、体积 225KB→210KB，随即比对确认线上版本比本地仓库新。
- 影响：10:42 那次覆盖让线上短暂丢失「核验标准负责人 / 文章格式 / 分享记录与分享截图（share-shot 免头 token）/ 品牌级核验标准迁移」等线上独有功能（10:42–11:00 约 18 分钟）。
- 修复：从 `/root/geo_bak_20261104_metricdel/admin.py.bak`、`/root/geo_bak_20261104_permmetric/auth_admin.py.bak` 取回线上原件 → 用 `_patch_srv_perm.py` 在原件上重放本次改动（3 处删除超管校验 + 评分锁 93/force + 两个栏目权限）→ 重新构建部署。验证：`/api/admin/article-format`、`/verification-standard/owners`、`/records/*/share-shot.png` 由 404 恢复为 401（路由存在），容器 healthy。
- 根因治理：把线上 `/geomonitor/backend/app` 整目录同步回本地（本地旧版备份在 `_recovery/local_backend_20261104/`），30 个 py 文件 md5 已与线上完全一致；同步后本地 3 套验收全过（提问删除 12/12、指标删除 8/8、栏目权限 16/16）。
- 教训/约定：**以后改动后端前先 diff 线上文件**（线上为事实源），不要再默认本地仓库是最新；前端 admin/index.html 两侧已一致。

### 9.106 采集补填（分享链接）反复踩的坑清单（2026-11-04 实录）
> 背景：新华三品牌「企业园区网解决方案主流厂商有哪些？」三条分享链接记录（doubao `1793762823782578346` / qwen `1793762790880111003` / deepseek `1793762770119023073`），后台 11:26 自动抓过一次正文但质量不行，最终用 MCP `record_update` 逐条修复。以下错误在分享链接补填场景反复出现，做采集器 / 审查数据时逐条对照。

1. **情感判定缺失（本次用户反馈①）**：分享链接补填链路（collect_share / MCP record_update）**不走采集自动 AI 打标**；且 `mcp_api.py` 改正文时会 `sentiment_judged=False` 重置。表现：列表「情感」列一直「未判定」。
   修复路径：后台单条补跑 `POST /api/admin/records/{answer_id}/relabel`（admin.py:1914，需「AI 情感打标」已配置）；批量入口在 sentiment.py `label_answer_records(brand_id, [ids])`。
   **顺序纪律：先补正文、后 relabel**——relabel 完再改正文会白判一次。
2. **分享页截图不全（本次用户反馈②）**：`admin.py::_capture_share_screenshot()` 固定 `viewport 1280x720`、`page.screenshot()` 未开 `full_page`、固定 `wait_for_timeout(4500)`。长回答只截到首屏，用户看到「少截一部分」。待改：`full_page=True` + 等待正文渲染完成（如等对话容器出现/网络空闲），改完对存量记录调 `POST /records/{id}/share-shot` 重截。
3. **豆包：引用气泡污染正文**。豆包分享页数据里 `meta_info[].tag_info` 带 `insert_text`（如 `(华为企业业...)`）+ `pos` + `url`，抓取时把它直接拼进了正文句中（「双料冠军华为企业业...。」）。**正文本体是干净的**，insert_text 只是悬浮引用标注；引用应写进 `citations` 表（`meta_info` 的 url + `text_card` 的 title/url，实测一条回答 11 条来源）。另外豆包分享页是 JS 渲染，WebFetch/可读文本拿不到内容，要解析页面内嵌 JSON（`message_snapshot.message_list`，多层 `&quot;` 转义，正文换行是 4 反斜杠+n）。
4. **DeepSeek：引用被剥成孤立数字碎片**。正文里 `[-2](url)` 形态的行内引用被抓完后剩 `-\n2\n-\n7` 这类碎片行留在句尾。应：正则 `\s*-\n\d+(?:\n-\n\d+)*` 剔除（注意碎片紧跟句号，别要求前导换行），URL 写进 citations。分享页可直接 WebFetch，`[-N](url)` 可完整还原（本条 6 条引用）。
5. **千问：页面 UI 文字入库**。尾巴三行「10篇来源 / 继续向千问提问 / 内容由AI生成，可能不准确，请注意核实」、结尾乱码 `[[inline_action_reply_1][(video_note_list_1`、表格表头行重复两遍，都进了正文。另外千问分享页是 JS 渲染壳（HTML 仅 4KB），**拿不到来源 URL**——引用留空即可，不要编。清理点：去重表头、删 UI 尾巴与乱码。
6. **prompt_id / query_str 不落**。分享链接补填的记录提问列为空、`prompt_id=null`，指标按提问聚合时会漏。修复：MCP `record_update(prompt_id=...)`，注意**只能迁到同品牌下已存在的提问**（本例命中 `1793611114556348384`）。长期：collect_share 里按 query 文本自动匹配提问。
7. **归属提醒**：MCP 令牌补填的数据归属令牌所属管理员；record_update 仅本人或超管可调。本次三条归属刘鹤，用超管令牌改的，无 403。

### 9.106 验收 11-05 归属/结算修复：通过，另修两处（2026-11-05）
- 验收结论：collect_share.py 结算 `since=batch.created_at` 在镜像内生效；3 条误判分享已删（备份表 3 条，线上 0 残留）；29 条回答 + 9 条提问归属 owner_admin_id=18；备份文件/表齐全；前端追踪链接可点击 + 「复制」按钮已上线；归属写入（collector.py:292 取 query 创建人）与超管划归接口在位。
- 新发现①（数据）：19 条 answer_records.owner_admin_name 与 9 条 prompts.creator_name 存的是双重编码乱码（hex C3A5…，"刘鹤"被 latin1 转存，全库扫描其余 14 张表无乱码）。已用 UNHEX 字节级 UPDATE 修复为「刘鹤」，原值备份 _bak_mojibake_fix_20261105（28 行，含 src 标记）。
- 新发现②（代码）：admin.py `_reconcile_prompt_batch_scope`（AI 批次重启恢复结算）同样未传 since，历史成功可把批次瞬间结完。已在服务器版 admin.py（5671 行版）上补 `since=batch.created_at`（与 collect_share 口径一致），重建上线（备份 /root/geo_bak_20261105_reconcile/），容器 healthy。
- 再次同步：服务器 backend/app 全量同步回本地，md5 一致（今天另一会话的直接服务器改动曾造成本地又落后，5671 vs 5236 行）。

### 9.107 采集平台扩展：豆包/千问/元宝网络层完成判定（2026-11-06）
- 背景：0.1.20 只给 DeepSeek 配了 SSE 完成判定；豆包/千问/元宝仍靠 DOM 判稳，截断和误判风险仍在。
- 实测取样（本机已登录档案）：
  - 豆包：`www.doubao.com/chat/completion` → text/event-stream。正文在 `CHUNK_DELTA.text` + `STREAM_CHUNK.patch_value.content_block[block_type=10000].text_block.text`，两者互补不重叠；`block_type=10025` 的 `search_query_result_block.results[].text_card.url` 是引用；`SSE_REPLY_END.msg_finish_attr.brief` 可裁掉正文前思考前缀（实测正文 1067 字、引用 18 条）。
  - 千问：`chat2.qianwen.com/api/v2/chat` → text/event-stream。每帧 `data.messages[].content` 是累计正文，最后一帧 status=complete；引用在 `meta_data`（实测正文 1493 字、引用 16 条）。
  - 元宝：`yuanbao.tencent.com/api/chat/<id>` → text/event-stream。`deepSearchAgent.contents[type=text]` 按 cmpid 分组增量，短组是思考、长组是正文；`searchGuid.docs` 是引用；`meta` + `[DONE]` 结束（实测正文 3236 字、引用 15 条）。
  - Kimi：`www.kimi.com/apiv2/kimi.gateway.chat.v1.ChatService/Chat` → `application/connect+json`（Connect 5 字节帧头）。`block.text.content` 增量是正文，`block.think.content` 是思考；`MESSAGE_STATUS_COMPLETED` + `done` + trailer 结束（实测正文 923 字、思考 490 字）。
- 实现：
  - `desktop/stream_parsers.py` 新增 `parse_doubao` / `parse_qwen` / `parse_yuanbao`；generic 支持 OpenAI choices / DashScope output / 累计快照。
  - `desktop/stream_capture.py` 修双重编码：豆包/元宝 SSE 含 `•` 和未定义 C1 字节，旧 cp1252 整体回环失败会放弃修复；改为逐字符还原。
  - `desktop/collector.py` / `backend/app/collector_browser.py` 预设新增 `stream_urls` / `stream_parser` / `stream_settle_secs`；元宝发送键补 `div[aria-label="发送"]`。
  - `_extract_answer`：网络流正文 ≥ DOM 2 倍且 ≥200 字时改用流正文（元宝 DOM 只抓到 114 字片段，流正文 3236 字）。
  - `scripts/probe_stream.py`：不再裁掉 event-stream、等 requestfinished 后再读、meta 记录 saved 清单、发送前关闭引导弹窗。
  - 版本 0.1.20 → 0.1.21（desktop/version.py、version_info.txt、collect_share 下载信息）。
- 验收：`scripts/test_stream_parsers.py`（真实协议样本断言 + 编码修复 + Connect 帧）通过；`scripts/test_stream_capture.py`、`scripts/test_desktop_answer_wait.py`、`scripts/test_answer_quality.py` 均通过。真实样本解析 豆包 1067 字/18 引用、千问 1493 字/16 引用、元宝 3236 字/15 引用、Kimi 923 字/思考 490 字，complete 均为 true。元宝 `ask()` 端到端（2026-11-06 17:34）：44 秒，`completion_source=stream`、`complete=true`，流正文 1938 字（DOM 仅 111 字）→ 回传 1922 字 + 20 条流引用。Kimi `ask()` 端到端（2026-11-06 17:5x，重新登录后）：48 秒，`completion_source=stream`、`complete=true`，流正文 1589 字/思考 323 字/23 引用。
- 额外修复：命中完成接口的流仍在生成（`in_flight`）时，DOM 判稳不再提前返回。Kimi 思考区先输出且会稳定 2.5 秒以上，旧逻辑会把英文思考当正文（首轮 E2E 复现）；修复后按流结束判完成。
- 待办：桌面 exe 需重新 build 并上传（否则下载页 0.1.21 与旧 0.1.20 二进制不一致）。

### 9.108 0.1.21 部署上线（2026-11-06 18:00）
- 构建：PyInstaller 6.22.3 直接打包（PowerShell 脚本因执行策略限制改为等价命令）；exe 89,769,420 bytes，sha256 `cff84038652e10f0a8af710bfa9cf11c7f74e28ad41616c668c290bad50de0f7`。
- 上线内容：`backend/app/collect_rules.py`、`collector_browser.py`、`routers/collect_share.py`（0.1.21 下载信息）上传；运行容器 `routers/admin.py` 仅有平台列表补 `kimi` 一行；0.1.21 exe 上传到 `/geomonitor/data/downloads/AnswerBitCollector.exe`。
- 验收：容器 healthy、`/api/health` 200、`/admin/` 200；`/api/collect-share/download/collector/info` 返回 0.1.21、size 89769420、sha256 一致；镜像内 collector_browser 五个平台均有 `stream_parser`（qwen/doubao/deepseek/kimi/yuanbao）。
- **线上并发情况（重要）**：17:58 另一会话直接向运行容器写入了更新的 `admin.py`/`models.py`/`sentiment.py`/`admin/index.html`（mtime 17:58:36，早于本次 0.1.20→0.1.21 部署的镜像构建）。本次保留这些文件，只在其 `admin.py` 上补 Kimi 行并 `docker restart`（不重建容器）。宿主机源码/镜像仍是较旧版本；**后续 `docker compose up -d --force-recreate` 或重建镜像前，需先把容器内这 4 个文件同步回宿主机**，否则另一会话的改动会丢。
- 备份：部署前线上 4 个后端文件 + 0.1.20 exe 在 `/root/geo_bak_20261106_platforms/`；本地 0.1.20 exe 备份 `backend/data/downloads/AnswerBitCollector.exe.bak.20261106-0.1.20`；同机另有 `_backup_20261106_1755/` 等历史快照。
