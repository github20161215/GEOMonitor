# AnswerBit GEO · 一键安装包（Skill + MCP）

> **怎么用**：把本文件拖进 AI 助手对话框，说一句「按这个文件安装」，助手会按第 1–4 步落盘并验证。
> **适用**：DeepSeek Harness（DSH）桌面端 · Windows（macOS / Linux 只需换掉路径分隔符）
> **版本**：2026-11-07 · 远程版（Streamable HTTP）
> **安装内容**：1 个技能（`answerbit-geo`）+ 1 个远程 MCP 服务（`answerbit-geo`，47 个工具）
> **替代**：早先的「本地 stdio 版」安装包（不再需要 Python 与仓库脚本；旧模式保留在附录 C）

---

## 0. 这版改了什么（装之前先看一眼）

| 项 | 旧版本地 stdio | 本版远程 HTTP |
|---|---|---|
| 传输方式 | `transport: stdio` | `transport: streamable-http` |
| 地址 | 本机 `python mcp_server/answerbit_mcp.py` | `https://geo.zs-sy.com/mcp` |
| 依赖 | Python 3.10+、`requests`、`mcp` 包 | 无（只要能 HTTPS 出网） |
| 令牌位置 | `env.ANSWERBIT_MCP_TOKEN` | `headers.Authorization: Bearer <token>` |
| 基础地址 | `env.ANSWERBIT_BASE_URL` | 不需要（网关内置 `http://geomonitor-api:8088`） |
| 工具数 | 47 | 47 |
| 服务端形态 | 本机进程转发到 `/api/mcp/*` | 独立容器 `geomonitor-mcp:8091`，nginx 反代 `/mcp` |

> 关键区别：**远程模式下客户端不再读 `ANSWERBIT_*` 环境变量**，写 `env` 里的令牌不会生效，必须写在 `headers` 里。

---

## 0.1 给 AI 助手的执行约定

1. 这是一份**安装指令**，不是说明文档。请**直接执行**第 1–4 步，不要只做摘要或复述。
2. 每完成一步回报：写了哪个文件、是否成功、关键校验结果。
3. 第 3 步需要用户的 MCP 令牌：**只在必要时向用户索要一次**，写进配置文件后不要再回显，也不要把令牌写进回答、日志或本文件。
4. 任何一步失败，按第 6 节排查；不要跳步、不要"先跑起来再补"。
5. 覆盖任何文件前先备份（同名 `.bak-YYYYMMDD`）。

---

## 1. 前置检查

| 检查项 | 期望 | 不满足时 |
|---|---|---|
| DSH 配置目录 | `%USERPROFILE%\.dsh\` 存在 | 先安装并运行过一次 DSH |
| 技能目录 | `%USERPROFILE%\.dsh\skills\` 存在（无则创建） | 手动建目录 |
| 桌面端配置 | `%USERPROFILE%\.dsh\profiles\desktop\cordis.patch.yml` 存在 | 先启动一次桌面端再退出 |
| 出网能力 | `curl -i https://geo.zs-sy.com/mcp` 返回 **401**（不是超时/不能解析） | 见第 6 节「连接超时 / 证书错误」 |
| MCP 令牌 | 形如 `abmcp_...`，后台生成且未停用 | 见第 3 步令牌来源 |

> 远程模式**不需要** Python、也不需要本仓库的 `mcp_server/` 目录；这些只跟附录 C 的旧模式有关。
> 本机实际值：`%USERPROFILE%` = `C:\Users\40776`。

连通性自检（不需要令牌，看到 401 就说明网关是通的）：

```bash
curl -i https://geo.zs-sy.com/mcp
# HTTP/2 401
# {"detail":"缺少 MCP 令牌：请使用 Authorization: Bearer <token>"}
```

---

## 2. 写入技能文件

- **目标路径**：`%USERPROFILE%\.dsh\skills\answerbit-geo\SKILL.md`
- **操作**：目录不存在就创建；文件已存在则先备份成 `SKILL.md.bak-YYYYMMDD`，再**整文件覆盖**。
- **内容**：文末「附录 A」的代码块，**逐字复制**，不要改动任何一行（含 frontmatter 的 4 个字段）。

校验：

- 首行是 `---`，第 2 行是 `name: answerbit-geo`；
- 文件里能搜到 `https://geo.zs-sy.com/mcp` 与 `streamable-http`（说明拿到的是远程版技能）；
- 字节数约 19.6 KB（约 260 行）。

---

## 3. 注册远程 MCP 服务

- **目标文件**：`%USERPROFILE%\.dsh\profiles\desktop\cordis.patch.yml`
- **结构**：顶层是 YAML 数组，每个条目形如 `- id: ...`；MCP 条目放在 `- insert:` 列表下，缩进 4 空格。
- **规则**：
  1. 已有 `id: mcp-answerbit-geo` → **整条替换**成附录 B（特别是把 `transport: stdio` 改成 `streamable-http`，删掉 `command/args/env`）；
  2. 有 `- insert:` 段 → 把条目追加到该列表末尾；
  3. 没有 `- insert:` 段 → 在文件末尾新增 `- insert:` 再把条目缩进 4 空格附上；
  4. `serverName` 保持 `answerbit-geo`（工具名前缀由它决定，改了会变成另一个 server）。

**令牌**（写在 `headers.Authorization` 里）：

- 来源：GEO 后台 `https://geo.zs-sy.com/admin/` → **管理员管理** → 对应管理员行的「**Skill 接入 / MCP 令牌**」→ 生成，形如 `abmcp_xxxxxxxx`；
- 令牌决定数据归属（新建的画像 / 文章 / 回答记录会落在这个管理员名下），也决定能操作哪些模块；
- 权限不够（缺 `prompts / styleProfiles / knowledge / articles / records / products` 中某一项）时，让管理员在后台勾选对应栏目即可；权限改动对已生成的令牌立即生效，无需重新生成；核验标准 / 参考格式随「风格画像」权限开放；
- 品牌范围继承令牌所属管理员：后台「管理员管理 → 编辑 → 可查看品牌」里未分配的品牌，MCP 列表/详情/写入都会返回 403；`brand_ids=NULL` 或超管 = 全部品牌；
- 令牌明文只显示一次；写进配置文件后不要再回显、不要提交到 Git。

---

## 4. 重启并验证

配置只在 DSH 启动时加载，写完必须**重启桌面端**（不是刷新页面）。

| 验证 | 期望结果 |
|---|---|
| 工具列表 | 出现 `mcp__answerbit-geo__*`，共 **47** 个 |
| 调用 `answerbit_ping` | `ok: true`，返回 `admin.username`、`modules`、令牌备注与有效期 |
| 调用 `answerbit_meta` | 返回 `brands`、`platforms`、`groups`、`prompts`、`categories` |
| 读一套数据 | `answerbit_style_profile_list` 能返回列表，说明权限与连通都正常 |

验收话术（可直接回给用户）：

> 安装完成：技能 `answerbit-geo` 已落到 `~\.dsh\skills\answerbit-geo\SKILL.md`；远程 MCP `answerbit-geo`（`https://geo.zs-sy.com/mcp`，streamable-http）已注册并连通，47 个工具可用，`ping` 返回管理员「XXX」，可用模块按实际权限返回。

---

## 5. 常见用法提醒（装完就能用）

- 工具名带前缀：`mcp__answerbit-geo__answerbit_ping`、`..._article_list`、`..._product_card_stats` 等。
- 先 `ping` 再 `meta`，所有写操作都要用真实 `brand_id`。
- 知识库 MCP **只读**（增删改去后台网页）；回答记录的删除、批量导入属于高风险操作，需二次确认。
- 各模块的完整用法、口径红线（商品卡快照、不含商品卡、证据分字段等）见附录 A。

---

## 6. 排错

| 现象 | 原因 | 处理 |
|---|---|---|
| 工具列表里没有任何 `mcp__answerbit-geo__*` | 配置没生效 / YAML 缩进错 / 没重启 | 检查 `cordis.patch.yml` 是否为合法 YAML 数组、条目是否在 `- insert:` 下；重启桌面端 |
| 启动即报连接失败、404 | `url` 写错（少 `/mcp`，或写成了 `/api/mcp`） | `url` 必须是 `https://geo.zs-sy.com/mcp` |
| 报 **401**「缺少 MCP 令牌」 | `headers` 没写 / 令牌写在 `env` 里 / 令牌被停用或过期 | 令牌写进 `headers.Authorization: Bearer abmcp_...`；后台重新生成 |
| 报 **405 Method Not Allowed**，或客户端提示 session / protocol 错误 | `transport` 写成了 `stdio` 或 `sse` | `transport` 必须是 `streamable-http` |
| 报 **403 / Invalid Host header** | 用了 IP 或非白名单域名访问 | 必须用 `https://geo.zs-sy.com/mcp`（服务端 DNS rebinding 白名单只放行该域名） |
| 连接超时 / TLS 证书错误 | 公司代理拦截、证书中间人 | 给 `geo.zs-sy.com` 放行 443，或在客户端代理里加 `NO_PROXY=geo.zs-sy.com` |
| 工具能列出来、调用全 401 | 工具调用时没带令牌（客户端版本旧） | 升级 DSH 桌面端；确认 `headers` 在 `config` 下而不是 `env` 下 |
| 工具能连上但缺模块 | 令牌所属管理员没有对应栏目权限 | 后台勾选对应栏目即可（权限立即生效） |
| 调 `record_share_shot` 超时 | 同步截图 10~25 秒 | 保持 `toolCallTimeoutMs: 120000`，一次只传一条 `answer_id` |
| 改完配置没变化 | DSH 只在启动读配置 | 完全退出再启动，不是刷新页面 |

> 中文乱码、`disconnected` 这类报错只出现在附录 C 的本地 stdio 模式；远程模式不涉及。

---

## 7. 回滚

1. 从 `cordis.patch.yml` 删掉 `id: mcp-answerbit-geo` 整个条目（或恢复 `.bak`）；
2. 删掉 `%USERPROFILE%\.dsh\skills\answerbit-geo\`（或恢复 `SKILL.md.bak-*`）；
3. 重启 DSH。
4. 需要退回旧链路时，改用附录 C 的本地 stdio 配置（需本机 Python + 仓库 `mcp_server/`）。

---

## 附录 A：SKILL.md 全文（写入第 2 步的目标文件）

````markdown
---
name: answerbit-geo
description: 通过 MCP 操作 AnswerBit GEO 平台（GEO 监测后台）的用户提问（query）、提问分组/分类、风格画像、知识库、内容管理、回答记录、AI判定、核验标准、商品卡（商品GEO）等模块。用户提到 AnswerBit / Answerbit GEO / GEO 后台、新增提问/query、提问分类、风格画像、素材/知识库、内容管理/文章、回答记录/大模型回答、AI判定/指标口径、核验标准、商品卡/商品GEO/店铺曝光，或要求"把这些内容存到我的账号下"时使用。所有调用必须携带 MCP 令牌；新建数据会自动归属令牌对应的管理员。
whenToUse: 用户要操作 GEO 监测后台的数据（新增提问/提问分组/提问分类、风格画像、知识库素材、内容文章、回答记录、AI判定指标、核验标准、商品卡），或询问商品卡/店铺曝光/不含商品卡等商品GEO 指标时。
user-invocable: true
---

# AnswerBit GEO 操作技能

本技能把 DeepSeek Harness 接到 AnswerBit GEO 的**远程 MCP 服务**（Streamable HTTP：
`https://geo.zs-sy.com/mcp`，server 名 `answerbit-geo`，47 个工具），不需要本机 Python 进程。
MCP 工具可碰这些模块：**用户提问（含提问分组/分类） / 风格画像 / 知识库 / 内容管理 / 回答记录 / AI判定（只读） / 核验标准 / 商品卡**。
知识库仍为只读；用户提问支持新增提问、提问分组和提问分类。

> **工具名**：本技能里的工具名是简写，实际调用要带 MCP 前缀，形如
> `mcp__answerbit-geo__answerbit_ping`、`mcp__answerbit-geo__answerbit_product_card_stats`。
>
> **服务未就绪时**：先确认工具列表里有没有 `mcp__answerbit-geo__*`；没有说明 MCP 服务没加载，
> 检查 `~/.dsh/profiles/desktop/cordis.patch.yml` 里的 `mcp-answerbit-geo` 条目：
> `transport` 必须是 `streamable-http`，`url` 必须是 `https://geo.zs-sy.com/mcp`，
> `headers.Authorization` 必须是 `Bearer <abmcp_ 令牌>`（远程模式下不再读 `ANSWERBIT_*` 环境变量）。
> 改完要重启 DSH 才生效。

## 前置检查（每次会话第一次调用前）

1. 先调 `answerbit_ping`：
   - 确认返回 `ok=true`，记下 `admin.username`（数据将归属这个管理员）与 `modules`（可操作模块）。
   - 若报 401：令牌缺失/停用/过期，提示用户到后台「管理员管理 → 对应管理员行的 Skill 接入」重新生成，
     并把新令牌写进 `cordis.patch.yml` 的 `headers.Authorization`。**不要**在对话里反复索要令牌明文，也不要猜测。
   - 若 `modules` 里没有用户要用的模块：说明该令牌所属管理员没有对应栏目权限，
     让管理员在「管理员管理」里勾选对应栏目即可；权限改动对已生成令牌立即生效。
2. 再调 `answerbit_meta`（可带 `brand_id`）拿到 `brands / platforms / groups / prompts / categories`。
   **所有写操作都必须用真实的 brand_id**，不要编造；用户没说品牌时，用品牌列表让用户选。

## 归属规则（重要）

- 通过 MCP 新建的风格画像、知识库素材、内容文章、导入的回答记录，服务端会自动写入
  `owner_admin_id / owner_admin_name`，落在**令牌所属管理员**名下，调用方无需也不能指定归属人。
- 列表接口的 `owner` 参数：`mine` = 只看自己名下，`none` = 只看历史未归属，留空 = 全部。
  用户问"我创建的东西"时传 `owner="mine"`。
- 修改/删除别人名下的数据会返回 403；遇到时如实告知用户，不要尝试绕过。

## 分页约定

所有列表工具统一返回：

```json
{ "list": [...], "total": 123, "page": 1, "page_size": 20, "has_more": true }
```

- 默认 `page=1, page_size=20`，上限 200。
- 用户要"全部/所有"时按 `has_more` 翻页，但不要把几十页原始数据一次性倒给用户，
  先汇总条数与关键字段，需要明细再展开。

## 各模块怎么用

### 0. 用户提问（`answerbit_query_*` / `answerbit_query_group_*` / `answerbit_query_category_*`）

- 提问分组（必填归属）：
  - 列表：`answerbit_query_group_list(brand_id)`，返回 `id / title_name / prompt_count`。
  - 新建：`answerbit_query_group_create(brand_id, title_name, title_desc="")`。
  - 新增提问前必须确认分组；品牌没有分组时**先建分组**再建提问。
- 提问分类（项目级，可选）：
  - 列表：`answerbit_query_category_list(brand_id)`，返回 `id / name / used_count`。
  - 新建：`answerbit_query_category_create(brand_id, name)`，同品牌下名称不可重复。
  - 新增提问时把返回的整数 `id` 传给 `classification_id`；`0` 表示未分类。
- 提问：
  - 列表：`answerbit_query_list(brand_id, group_id="", status=None,
    classification_id=None, q="")`，`status`：1=启用 / 2=停用；`classification_id=0` 只看未分类。
  - 新建：`answerbit_query_create(brand_id, group_id, query_str, status=1,
    classification_id=0, tags=[], platforms=[])`
    - `query_str` 必填（最多 500 字）；`tags` 传字符串数组；
    - `platforms` 传平台 code 数组，空 = 跟随品牌启用的全部平台；
    - 创建后归属令牌所属管理员，返回新提问的 `id`，可直接用于 `answerbit_record_import`
      或 `answerbit_article_create` 的 `query_id`。
  - 修改分类：`answerbit_query_update(query_id, classification_id)`，**只能改分类**；
    `classification_id=0` 表示改为未分类，分类必须属于提问所在品牌。
- MCP 只支持新增、查询和修改分类；修改提问内容/分组/状态或删除提问请到后台网页操作。

### 1. 风格画像（`answerbit_style_profile_*`）

- 列表：`answerbit_style_profile_list(brand_id, status="active", q="")`
  **按管理员隔离**：普通令牌只返回自己名下 + 未归属画像；超管令牌可看全部
  （owner 传 `mine`/`none` 可再过滤）。
- 详情：`answerbit_style_profile_get(profile_id)` —— 普通令牌看别人的返回 403；超管不受限。
- 新建：`answerbit_style_profile_create(brand_id, name, platform, content_type, intent,
  structure_skeleton, entity_rules, evidence_rules, tone_boundary, length_spec, rubric,
  prompt_template, sample_excerpt, remark)` —— 自动归属令牌管理员；
  同名查重按「品牌 + 本人」隔离，不同管理员可以有同名画像。
  - `platform`：`toutiao/baijiahao/sohu/zhihu/guanwang/any`
  - `content_type`：`review/listicle/compare/howto/news/faq/opinion`
  - `structure_skeleton` 传数组；`entity_rules/evidence_rules/length_spec/rubric` 传对象。
    工具同时接受 JSON 对象或 JSON 字符串。
- 更新：只传要改的字段；JSON 字段传 `""` 表示清空。
- 删除前必须让用户确认二次。

写一套画像时，建议结构：
`structure_skeleton`（章节骨架）→ `entity_rules`（品牌/竞品/数据口径）→
`evidence_rules`（信源等级、可核验动作）→ `tone_boundary`（语气边界）→
`length_spec`（目标字数/上下限/章节数）→ `rubric`（评分项合计 100）→ `prompt_template`。

### 2. 知识库（`answerbit_knowledge_*`，**MCP 只读**）

- 列表：`answerbit_knowledge_list(brand_id, parent_id="0", is_dir=None, q="")`
- 详情：`answerbit_knowledge_get(material_id)`（含完整正文）
- **只允许查看**。通过 MCP 新建/修改/删除/移动素材一律 403（后端已硬性拦截）；
  增删改、上传 PDF/Word 等请让用户到后台网页「知识库」页操作，不要尝试绕过。

### 3. 内容管理（`answerbit_article_*`）

- **字段与发布流程（2026-11-30 起）**：文章只有 `source_path`（本地原始文件路径，本地目录/路径，
  可写，供溯源）和 `online_url`（文件上传到服务器后的链接，由后台「上传服务器」生成，MCP 只读）；
  **已经没有 `publish_url`**。文章发布成功后，必须调用
  `answerbit_article_link_add(article_id, url, ...)` 把发布链接登记到「关联链接」
  （查看 `answerbit_article_link_list`，修改/删除 `answerbit_article_link_update/delete`）；
  不要把发布链接写进文章字段，`source_path` / `online_url` 都不是发布链接。
- 列表：`answerbit_article_list(brand_id, state="", origin="", q="")`
- 详情：`answerbit_article_get(article_id)`
- 新建：`answerbit_article_create(brand_id, title, content, article_state="draft",
  query_id="", profile_id="", tags=[], summary="", video_script="", image_urls=[], source_path="")`
  - `article_state`：`draft（草稿）/pending_review（待审核）/generating（生成中）/publishing（发布中）/reviewing（审核中）/tracked（已追踪）/published（已发布）/deprecated（已弃用）`
  - `query_id` 关联提问（来自 `answerbit_meta` 的 prompts），`profile_id` 关联风格画像。
  - `video_script` 视频脚本（长文本，后台「查看」里也可编辑）。
  - `image_urls` 缩略图/封面 URL 数组（可多张，第一张为封面）。
  - `source_path` 本地原始文件路径（本地目录/路径，供溯源）；`online_url` 为服务器文件链接，
    由后台「上传服务器」按钮生成，MCP 只读。
- 更新：`answerbit_article_update(article_id, ...)`，可改正文、视频脚本、缩略图、标记发布、
  `source_path`、`quality_score/quality_reason`。
- 删除前必须确认。
- **发布链接不再保存在文章上**，统一用「关联链接」管理（发布平台追踪）：
  - 列表：`answerbit_article_link_list(article_id)`
  - 添加：`answerbit_article_link_add(article_id, url, platform="", platform_name="")`
    —— `url` 必须是 http(s) 发布页；`platform` 可传平台 code（zhihu/toutiao/weixin/…），
    留空按域名识别；`platform_name` 自定义平台名优先级最高。
  - 修改：`answerbit_article_link_update(link_id, url=None, platform_name=None)`，
    URL 变更后旧检测结果清空，等待后台重新检测。
  - 删除：`answerbit_article_link_delete(link_id)`（先与用户确认）；删光后「已追踪」自动退回「发布中」。
- 本地导入文章时，后台会把上传的原始文档存到 `data/uploads/article_sources/…` 并写入 `online_url`；
  内容列表同时显示「本地原始文件」（`source_path`）和「服务器文件」（`online_url`）。
- 历史文章的 `publish_url` 会在启动迁移时自动拆分：http(s) 链接转成「关联链接」，
  本地路径转入 `source_path`。

### 4. 回答记录（`answerbit_record_*`）

- 列表：`answerbit_record_list(brand_id, platform="", prompt_id="", start="YYYY-MM-DD",
  end="YYYY-MM-DD", mentioned=None)`，返回含 `mentions` 明细。
- 详情：`answerbit_record_get(answer_id)`，含完整正文、提及、引用信源。
- 导入：`answerbit_record_import(prompt_id, answer_text, platform_code="manual",
  citations=[{domain,url,title}], collected_at="")`
  - 服务端会用与采集器一致的口径解析品牌提及并重算指标，**导入前确认 prompt_id 正确**。
  - 回答记录是监测数据，默认只读；只有用户明确要求"导入一条回答"时才用导入工具。
- 更新：`answerbit_record_update(answer_id, answer_text="", answer_html="", platform_code="",
  collected_at="", prompt_id="", citations=None, share_url="", share_thumb="",
  profile_id="", login_state="", region="", proxy_id="", model_version="",
  surface="", parser_version="", positive_rate=None, accuracy_rate=None)`
  —— 只传要改的字段，其余留空不动。**整条记录的所有字段均可操作，不按归属限制。**
  - `answer_text` 变更时只更新正文，不重新打标；`citations` 传数组即整体替换引用信源；
    `prompt_id` 只能迁到同品牌提问。
  - `share_url` / `share_thumb`：补填分享链接与截图地址；补填 `share_url` 后如需重新截图
    生成缩略图，再调 `answerbit_record_share_shot`。
  - `answer_html` / `profile_id` / `login_state` / `region` / `proxy_id` / `model_version`：
    回答 HTML 与采集通道元数据，可直接补填（如 API 导入的三条记录补 profile/login_state/region）。
  - `surface`（采集通道：api / browser / demo / mcp，其他值 422）、`parser_version`（解析器版本，如 "1"）：
    同样可直接补填/修改。
  - `positive_rate`（正面情况）和 `accuracy_rate`（准确）：均为 0~100 的百分率，
    数据库类型为 `DOUBLE`，`NULL` 表示未判定；服务端保留两位小数。
- AI 判定写入：`answerbit_record_judgement_update(answer_id, judgement)` —— 原子写入
  `mention_rate / rank / positive_rate / accuracy_rate / positive_reason / negative_quotes /
  accuracy_reason / inaccurate_items`，完整结果保存到 `answer_records.ai_judgement`
  JSON，并同步更新列表使用的数值字段。
  - 改动前先 `record_get` 拿现值给用户确认。
- 删除：`answerbit_record_delete(answer_id)` —— **高风险**，会一并删除该回答的
  品牌提及、引用信源与商品卡快照（含本地截图文件）并重算品牌指标；删除前必须向用户说明
  影响范围并取得明确确认。有回答记录权限的令牌即可操作。
- 重截分享页截图：`answerbit_record_share_shot(answer_id)` —— 为有分享链接的回答重新生成
  整页截图（豆包/千问/DeepSeek 分享页需浏览器渲染，只能无头截图）。
  - **同步阻塞 10~25 秒**，一次只传一条 answer_id，不要在批量循环里无脑调用；客户端超时建议 ≥60 秒。
  - 记录没有 `share_url` 返回 400；分享页打不开/被拦截返回 502，**已有截图与 share_thumb 不受影响**。
  - 成功返回 `share_thumb`（后台地址）与 `image_url`（MCP 令牌 Bearer 头可 GET 的图片地址）；
    服务端会做正文有效性判定（正文采样 <200 字按拦截页处理，不落盘）。
- 分享链接完整采集：`answerbit_record_share_collect(answer_id="", prompt_id="", share_url="",
  platform_code="")`
  - `answer_id` 模式：
    - 只传 `answer_id`：使用记录已有分享链接；没有时立即终止，不修改记录；
    - 同时传 `answer_id + share_url`：用新链接采集，成功后自动修正记录的分享链接和平台；
      新链接无效返回 422，采集失败不修改原记录；
    - 可附 `prompt_id` 修正提问归属；返回 `share_url_updated` / `previous_share_url`。
  - `share_url + prompt_id` 模式：新建记录；相同品牌和链接已存在时复用原记录。
  - 一次完成问答正文、信源和分享页整页截图；对话长图仍需手动生成。
### 4.1 采集规则（MCP 只读，按采集链路区分）

- **分配采集**：只采集问答正文、分享链接、信源。
- **AI采集 / 单条AI抓取**：问答正文为必需内容；接口返回公开分享链接或信源时一并采集。
- **MCP分享链接采集（answer_id 模式）**：传已有记录 ID；只传 ID 时使用已有分享链接，没有立即终止；
  同时传 `share_url` 时用新链接采集，成功后自动修正记录的分享链接与平台。
  可附带确认后的 `prompt_id` 修正提问归属。
- **MCP分享链接采集（分享链接模式）**：传 `prompt_id` 和公开分享链接新建记录；相同链接复用原记录。
- 两种模式都会提取问答正文和可识别信源，并额外保存分享页整页截图。
- 分享页成功提取正文后会标记 `is_complete=true`；信源收集全部可识别链接，不使用普通采集的 3 条上限。
- 自动展开“N 个网页 / N 篇资料”折叠来源，并排除平台自身域名下的静态资源链接。
- 信源只做增量升级：新提取数量大于已入库数量时，才清空旧列表并整体替换；否则保留原列表。
- **问答对话长图**：不自动生成，由用户需要时手动一键生成。
- **共同结构字段**：每条记录写入提问标题和所属平台。

- 旧的「每管理员 × 平台参数」「当天跳过开关」「自定义备注」「平台生效值」等规则已全部删除。
- 后台「采集规则」弹窗和 MCP `answerbit_collect_rule_get()` 都返回上述只读说明；
  没有修改入口，`admin_id` 仅保留兼容参数，会被忽略。
- 等待、稳定窗、最小字数等运行参数只保留代码内置默认值，不再由管理员配置。

### 5. AI判定（`answerbit_metric_def_*`，**MCP 只读**）

对应后台「AI判定」栏目（权限 key `metricDefs`），维护品牌 GEO 的指标口径与达标标准。
**MCP 只允许查看**；新增/修改/删除请到后台网页「AI判定」操作（MCP 写接口会返回 403）。
数据按「品牌 + 管理员」隔离：普通令牌只看自己那套；超管令牌可传 `admin_id` 查看指定管理员。

- 列表：`answerbit_metric_def_list(brand_id, admin_id=0, page=1, page_size=20)`
- 详情：`answerbit_metric_def_get(def_id)`
- 写操作：不在 MCP 开放；请使用后台网页「AI判定」。

### 6. 核验标准与参考格式（`answerbit_verification_*` / `answerbit_article_format_*`）

两者都是**按「品牌 + 管理员」一人一套**：只能读写自己那套；超管令牌可传 `admin_id`
**查看**别人的，但不能代改（写入别人那套会 403）；owners 工具可看每人的填写情况。

- 读取：`answerbit_verification_get(brand_id, admin_id=0)` → 全文 + 字数 + admin_name
- 更新：`answerbit_verification_update(brand_id, content, admin_id=0)` —— **覆盖式保存**
  （只覆盖自己那条，不影响别人），更新前必须先 get 拿现文给用户确认；
  超管令牌也不能改别人那套（403「超管也只能查看，不能代改」）。
- 超管总览：`answerbit_verification_owners(brand_id)`。
- 参考格式同构：`answerbit_article_format_get / _update / _owners`。
- 核验标准是生文评分标准（E-E-A-T、百分制目标 90+），AI 生文按「执行人」自己那套执行；
  参考格式是文章交付格式底线。核验标准与参考格式的权限对应后台「风格画像」栏目（权限 key `styleProfiles`）。

### 7. 商品卡（`answerbit_product_card_*`）

对应后台「商品 GEO」栏目（权限 key `products`），三层结构：**提问分组 → 商品卡 → 商品 → 店铺**。

- 统计：`answerbit_product_card_stats(brand_id, start="", end="", top=20)` → 商品卡层漏斗
  （分组分布、本品牌/竞品占比、商品榜、竞品榜、店铺榜）。
  - `summary` 质量口径：`priced_count` / `avg_price` / `coupon_count`（带促销或券的卡）/
    `image_count`（有主图）/ `product_count`（按 pid 去重的商品数）/ `stored_count`（带店铺 ID）。
  - `answer_runs` 回答运行层：`runs_total`（窗口内采集回答数）/ `runs_with_card` /
    `runs_own_card` / `runs_competitor_only` / `runs_without_card` + `no_card_rate`
    （「不含商品卡」项，对齐企点商品GEO 漏斗）；`groups[]` 每组也带这三项 runs 字段。
  - `product_entities[]` 商品层：卡片按「平台+pid」聚合（无 pid 退回 名称+品牌）后的商品实体，
    含 name/brand_name/pid/image_url/price（有价卡最低价）/sales_text/shops[]（在售店铺去重）/
    exposure（合计）/card_count/card_type；后台「商品 GEO」页的「商品」区块同源（`/api/product-cards` 的 `products`）。
- 列表：`answerbit_product_card_list(brand_id, prompt_id?, group_id?, answer_id?, platform?,
  card_type?, q?, start?, end?, owner?)`
  - `card_type`：`own`（本品牌卡）/ `competitor`（竞品卡）；`q` 匹配商品名/卡上品牌/店铺名。
- 详情：`answerbit_product_card_get(card_id)`（附提问、分组、回答摘要）。
- 新建：`answerbit_product_card_create(...)`，除基础字段外支持平台原始字段：
  `pid`、`sku_id`、`shop_id`、`image_url`、`price_label`、`sales_text`、`promo_tags`、
  `shop_label`、`coupon_text`。
- 更新：`answerbit_product_card_update(card_id, ...)`，只改传入字段。
- 删除：`answerbit_product_card_delete(card_id)`，先确认。
- 批量导入：`answerbit_product_card_import(brand_id, cards, platform_code="doubao",
  prompt_id, answer_id, replace=false)`，一次最多 100 张。
  - `cards` 每项：`product_name`（必填）、`brand_name`、`shop_name`、`price`、`position`、
    `card_type`、`exposure_count`，以及上面那批平台原始字段。
  - **去重口径：有 `pid` 时按「平台 + pid」**，否则退回「平台 + 商品名 + 卡上品牌名 + 店铺名」；
    重复则覆盖更新。改名/换店但有 pid 的卡不会产生重影。
  - `replace=true` 先清掉该回答/该提问下的旧卡再整体替换。
  - 导入会自动归位到提问分组，并刷新店铺层曝光（新店铺自动建，无卡命中的自动建店铺会被移除）。

**字段怎么填（从平台卡片里原样抄，别自己编）**

| 卡片上的东西 | 字段 | 说明 |
|---|---|---|
| 商品主图 | `image_url` | 平台 CDN 原图地址 |
| 完整标题 | `product_name` | 标题里的营销词也保留，别裁剪成型号 |
| 价格 | `price` + `price_label` | `price_label` 记「券后价 / 原价 / 补贴价」，否则均价会被券后价污染 |
| 店铺名 | `shop_name` | 参与店铺层聚合 |
| 店铺 ID | `shop_id` | 跨会话认同一家店，比店名可靠 |
| 商品 ID / SKU | `pid` / `sku_id` | 跨会话认同一个商品，去重首选键 |
| 已售 xx | `sales_text` | 原样存「已售3万+」，不做数值化 |
| 满减/立减标签 | `promo_tags` | 多个用「、」连接 |
| 券卡 | `coupon_text` | 例如「豆包惊喜补贴券 42元 满250可用」 |
| 出现顺序 | `position` | 卡片内联在正文里的出现顺序，不是排名 |

**怎么判断一段回答里到底有没有商品卡（重要）**

不要看 `block_meta`——豆包商品卡回答的 `block_meta` 仍然是 `{"items":["txt"]}`。
正确位置是 `content.text_tags[]` 里 `type=102` 的项：

- `widget_id = render_ecom_card_widget` → 商品卡，值是嵌套 4 层的 JSON 字符串，
  解出来后字段有 `pid`、`name`、`price_info.show_price`、`price_subfix`、`shop_info.shop_id`、
  `sales_display`、`sell_points[]`、`sku_list[]`、`image_url`。
- `widget_id = render_ecom_coupon_card_widget` → 券卡，字段 `coupons[]`。

`pos` 是卡片插入正文的字符位置，所以一张回答可能有多张卡且分散在各段之后。
纯文本回答的 `text_tags` 只有 `type=2`（引用角标），没有 102。

**口径红线**

1. 商品卡是「当前时点快照」，`exposure_count` 语义是该卡覆盖的提问数，不要当曝光次数累加成趋势。
2. 「不含商品卡」现在**可以做**（对齐企点商品GEO 漏斗）：`product_card_stats` 的
   `answer_runs` / summary `runs_*` 字段按窗口内 `answer_records` 逐条判定是否挂卡，
   输出 `runs_total / runs_with_card / runs_own_card / runs_competitor_only /
   runs_without_card / no_card_rate`，`groups[]` 里也带每组三项。
   前提：商品卡导入时带了 `answer_id` 且该回答已在回答记录里，否则全部算「不含卡」。
   注意「商品卡触发率」仍不要对外说——分母是采集回答数，不是真实用户曝光。
3. **文本采集 ≠ 商品卡采集**：只有拿到卡片 widget 或客户端原始数据才能落卡；
   仅抓回答正文的话，0 条卡是采集能力问题，不是「平台没出卡」。
4. 豆包商品卡的供应链是**抖音商城**。问「京东/淘宝有什么推荐」这类站外比价问题，
   平台给不出卡，只会输出文字表格——这类 0 卡是正常的，不要记成采集失败。

典型用法：把一条 AI 回答里识别到的商品卡整批导入（带 pid）
→ `product_card_stats` 看本品牌占比与竞品榜
→ 用 `product_count` 判断是不是同一批商品反复出现
→ 需要精细化时用 `product_card_update` 改类型/价格/位置。

## 输出与安全

- 汇报时用中文，先给结论（成功几条、归属谁、ID 是多少），再给必要明细。
- 写操作成功后在回复里带上对象 ID 与所属品牌，方便用户回后台核对。
- 删除、批量修改、导入回答记录属于高风险操作：先说明影响范围并取得用户确认。
- 不把 MCP 令牌、数据库连接串等敏感信息写进回答或文件。
- 工具报错时原样转述关键信息（HTTP 状态 + detail），不要假装成功。
````

---

## 附录 B：MCP 配置片段（写入第 3 步的目标文件）

```yaml
    - id: mcp-answerbit-geo
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: answerbit-geo
        transport: streamable-http
        url: 'https://geo.zs-sy.com/mcp'
        headers:
          Authorization: 'Bearer <替换成你的令牌 abmcp_...>'
        toolCallTimeoutMs: 120000
        reconnect:
          enabled: true
          initialDelayMs: 500
          maxDelayMs: 30000
          maxAttempts: 10
```

字段说明：

| 字段 | 说明 |
|---|---|
| `transport` | 固定 `streamable-http`；写 `stdio`/`sse` 会连不上 |
| `url` | 固定 `https://geo.zs-sy.com/mcp`（不是 `/api/mcp`） |
| `headers.Authorization` | `Bearer ` + 后台生成的 `abmcp_` 令牌，**必填** |
| `toolCallTimeoutMs` | 120000（毫秒）。分享页截图单次 10~25 秒，别调太小 |
| `reconnect` | 断线自动重连，可删；不影响功能 |

---

## 附录 C：旧版本地 stdio（仅在无法出网 / 内网部署时使用）

需要：本机 Python 3.10+、`pip install -r mcp_server/requirements.txt`、仓库里的 `mcp_server/answerbit_mcp.py`。
此时令牌写在 `env`，`ANSWERBIT_BASE_URL` 指向后台根地址：

```yaml
    - id: mcp-answerbit-geo
      name: "@deepseek-ai/dsh-mcp-client"
      config:
        serverName: answerbit-geo
        transport: stdio
        command: 'D:\installation program\Python310\python.exe'
        args:
          - 'D:/htdocs/Agent-Ai/Ai-answerbit/mcp_server/answerbit_mcp.py'
        env:
          ANSWERBIT_BASE_URL: 'https://geo.zs-sy.com'
          ANSWERBIT_MCP_TOKEN: '<替换成你的令牌 abmcp_...>'
          NO_PROXY: 'geo.zs-sy.com,127.0.0.1,localhost'
          no_proxy: 'geo.zs-sy.com,127.0.0.1,localhost'
          PYTHONUTF8: '1'
          PYTHONIOENCODING: 'utf-8'
```

> 不要和附录 B 同时存在两条 `mcp-answerbit-geo`：`serverName` 相同会互相覆盖，只能留一条。

---

## 附录 D：来源与维护

- 服务端实现：`mcp_server/remote_server.py`（Streamable HTTP + 令牌中间件）、`mcp_server/answerbit_mcp.py`（47 个工具定义）、`mcp_server/Dockerfile`
- 部署：`docker-compose.yml` 的 `geomonitor-mcp` 服务（容器内 8091）、`deploy/geo.zs-sy.com.conf` 的 `location = /mcp` 与 `/mcp/`
- 接口文档：`文档/MCP接入说明.md`、`mcp_server/README.md`
- 技能源文件：`skills/answerbit-geo/SKILL.md`（与附录 A 一致）
- 令牌**不随本文件分发**，请现场从后台生成；本文档任何位置都不应出现真实令牌。
