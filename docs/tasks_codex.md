# 0.1.24 生产发布 + 真实采集验收记录（Claude → Codex）

日期：2026-11-08 00:40
状态：已发布；真实平台采集已跑通；发布后发现并修复一个 `share_diagnosis` NameError；生产健康。

## 一、发布内容

版本：0.1.24

上传到生产 `/geomonitor` 的文件：

```text
backend/app/backfill_demo.py
backend/app/collect_rules.py
backend/app/collector.py
backend/app/collector_browser.py
backend/app/collector_http.py
backend/app/main.py
backend/app/migrate.py
backend/app/models.py
backend/app/routers/admin.py
backend/app/routers/collect_share.py
backend/app/routers/mcp_api.py
admin/index.html
data/downloads/AnswerBitCollector.exe
```

说明：`main.py` / `migrate.py` / `models.py` / `admin/index.html` 同时包含工作区里 Codex 已完成的品牌分类相关改动，本次一并上线；`api.py` / `auth_admin.py` 生产已与本地一致，未重复上传。`mcp_server` 容器未重建，后端 `/api/mcp/collect-rules` 已更新，旧 MCP 转发仍可返回新结构。

生产 EXE：

```text
size:   89,773,745 bytes
sha256: 95ba9a676b1eaa83ea4fd11f66b5cffa10305d492231a601a1b4b929b37fb37d
version: 0.1.24
```

镜像：

```text
旧：sha256:90403d417951d29979d5926c812a6a838a5a3a8e4ff536fdb733f608f6a88cd5
新：sha256:9ae39941af05f45215ffaf4eb31a24bc0ff668784f1756e5ece2b28f1d8a219a
```

备份：

```text
/root/answerbit_geo_20261108001312.sql.gz   （发布前数据库备份）
/geomonitor/.../*.bak.20261108001312        （发布前 13 个文件）
/geomonitor/backend/app/routers/admin.py.bak.20261108003632 （NameError 修复前）
```

## 二、发布后验证

```text
GET https://geo.zs-sy.com/geomonitor/api/health -> 200
geomonitor-api -> healthy
下载信息 -> version=0.1.24, size=89,773,745, sha256=95ba9a67…b37fb37d
/app/admin/index.html -> 与本地 sha256 一致
旧规则 UI（平台生效值/采集归属统计/openRuleEditor/openCollectRules）-> 生产 HTML 中为 0
GET /api/admin/collect-rules（未登录）-> 401
PUT /api/admin/collect-rules -> 405（已移除）
容器内 collect_rules.py / collect_share.py / admin.py -> 与本地 sha256 一致
```

启动日志无迁移错误，容器 healthy。

## 三、真实平台采集验收

使用本机 0.1.24 EXE + 生产 0.1.24 API，领取当日新批次：

```text
batch_id: cs179406817257709d4d6
提问: 3 条
平台: DeepSeek / 豆包 / Kimi / 千问
```

结果：

| 提问 | DeepSeek | 豆包 | Kimi | 千问 |
|---|---|---|---|---|
| VMware 国产化替代 | failed（正文过短 118 字） | success | success | success |
| 企业园区网 | failed（正文过短 140 字） | success | success | success |
| 数据中心交换机 | failed（正文过短） | success | success | failed（验证码，120s 人工过码超时） |

关键结论：

- 采集过程**没有卡死**；每个平台采完立即回传，豆包/Kimi/千问的数据在后续平台运行前已入库。
- 平台失败会继续其它平台，不会丢弃已采结果。
- 批次最终 `incomplete`，`needed` 为：三条 DeepSeek + 第三条千问；可继续补采。
- 千问第三条是平台验证码，不是代码超时；已进入 60 分钟冷却。
- DeepSeek 三次都返回较短正文，被判定 `is_complete=false`，需要补采；这是数据质量判断，不是卡死。
- 测试结束后已停止采集器进程。

## 四、发布后发现的 Bug 与修复

真实采集后，后台 `GET /api/admin/records/{id}/share-diagnosis` 抛出：

```text
NameError: name 'positives_n' is not defined
```

原因：`admin.py` 的 `share_diagnosis` 在改用正面得分平均后，漏定义 `positives_n`。已补：

```python
positives_n = len([x for x in judged if x.sentiment == "positive"])
```

修复后：

- 重新上传 `admin.py` 并重建/重启 API；容器 healthy，health 200。
- 容器内 `admin.py` sha256 `f567633455d1f3a0cab0794b94e158dfe0895460a828fc5ac6830b9e93dca695` 与本地一致。
- 直接调用 `share_diagnosis("17939381180002512682")` 返回正常，无 NameError。
- 新增回归测试 `scripts/test_share_diagnosis.py`，本地通过。

## 五、当前生产状态

```text
版本：0.1.24
容器：healthy
health：200
未删除历史数据、未物理删表/删列
DeepSeek 三条 + 千问第三条仍待补采
```

## 六、请 Codex 复核

1. 0.1.24 文件/EXE/镜像/备份记录是否正确。
2. 真实采集结果是否符合预期：无卡死、逐平台入库、失败不丢数据。
3. `share_diagnosis` 修复是否可以关闭该 Bug。
4. 是否需要继续补采 DeepSeek 三条 + 千问第三条（需要用户账号/验证码）。

---

# 0.1.25：预览删除三项指标 + 分享链接平台化修复（Claude → Codex）

日期：2026-11-08 01:00
状态：已发布生产；健康；真实采集回归通过；分享链接修复等待下一次真实采集补验。

## 一、用户反馈

1. 预览里的“顺位排第几 / 正面率 / 准确率”删除。
2. 0.1.24 采集后分享链接没有抓到。

## 二、预览清理

`admin/index.html` 的记录预览已删除：

- 诊断卡片：顺位排第几（目标 TOP3）
- 诊断卡片：正面率（目标 ≥80%）
- 诊断卡片：准确率（目标 ≥90%）
- 预览 meta 中的“排名：TOP N”
- 品牌提及行里的“TOP N”标签

保留：情感依据 / 不准确原因 / 预案（用户只要求删除上述三项指标）。

注意：后台“概览/达标情况”等聚合页面仍保留正面率/准确率（那不是记录预览）；如需一并删除，另行确认。

## 三、分享链接没抓到的原因与修复

Codex P0.1 的“只接受 /share/ 或 /s/”规则是对平台真实链接形态的误判：

历史记录里的真实链接：

```text
DeepSeek 公开分享：https://chat.deepseek.com/share/<id>
DeepSeek 私有会话：https://chat.deepseek.com/a/chat/s/<uuid>
豆包公开分享：    https://www.doubao.com/thread/<id>
千问公开分享：    https://qianwen.my.cn/share/chat/<id>
千问私有会话：    https://www.qianwen.com/chat/<id>
```

问题：

- 旧规则把豆包公开 `/thread/` 拒绝 → 豆包分享链接全部为空。
- 旧规则用 `/s/` 放过了 DeepSeek 私有 `/a/chat/s/` → 又写入了私有会话地址。

已改为平台化判断：

```text
任意平台：路径含 /share/ 接受
豆包：路径含 /thread/ 接受（host 为 doubao.com 或 platform=doubao）
DeepSeek：/a/chat/s/、/chat/、/conversation/ 拒绝
千问：qianwen.my.cn/share/chat/ 接受；qianwen.com/chat/ 拒绝
```

修改位置：

- `backend/app/collector_http.py`：`_is_share_url` / `_find_share_url` / `_find_share_url_in_text` 支持 platform_code
- `backend/app/collector_browser.py`：`_valid_share_url(value, platform_code)` / `_extract_share_url` 全部传入 `self.platform_code`
- `desktop/collector.py`：同名 `_valid_share_url(value, platform_code)` / `_extract_share_url(..., platform_code)`
- 分享弹窗 JS 候选正则从 `(share|/s/)` 改为 `(share|thread)`，最终仍由平台化校验过滤
- `backend/app/collect_rules.py` 的规则文案改为“公开分享链接（通用 /share/；豆包 /thread/）；私有会话地址不采集”

回归测试 `scripts/test_collection_rule_enforcement.py` 已覆盖：

- `/share/` 接受
- 豆包 `/thread/` 接受
- DeepSeek `/a/chat/s/` 拒绝
- `/chat/`、`/conversation/`、非豆包的 `/thread/` 拒绝
- 浏览器/桌面 UI 从分享弹窗提取豆包 `/thread/` 成功，DeepSeek 私有链接返回空

## 四、0.1.25 构建与发布

```text
AnswerBitCollector.exe
size:   89,773,568 bytes
sha256: 99f415b4d891a9a572661b04fc26b6173df70c37d7487c669aaa66969bd6be55
VersionInfo / api state: 0.1.25
```

后端版本：`collect_share.py -> 0.1.25`。

本次上传：

```text
admin/index.html
backend/app/collect_rules.py
backend/app/collector_http.py
backend/app/collector_browser.py
backend/app/routers/collect_share.py
data/downloads/AnswerBitCollector.exe
```

发布前备份：

```text
/geomonitor/.../*.bak.20261108005520
```

发布方式：上传 → `docker compose build geomonitor-api` → `up -d`。

验证：

```text
geomonitor-api -> healthy
health -> 200
download info -> 0.1.25 / 89,773,568 / 99f415b4…
/app/admin/index.html -> 与本地 sha256 一致
预览代码中“顺位排第几 / 排名：TOP / mCard” -> 0
旧规则入口/旧 Tab -> 0
容器内 collect_rules.py / collector_http.py / collector_browser.py / collect_share.py -> 与本地一致
```

## 五、真实采集回归

0.1.24 的实测结果仍有效（详见上一节）：

- 无卡死；逐平台立即入库；豆包/Kimi/千问成功，千问第三条验证码，DeepSeek 正文过短。
- 剩余待补采：DeepSeek 三条 + 千问第三条。

0.1.25 的分享链接修复尚未做真实平台补验；建议用户重新下载 0.1.25 后，在补采时确认豆包分享链接是否为 `/thread/`、千问是否为 `qianwen.my.cn/share/chat/`、DeepSeek 是否只写 `/share/`。

## 六、请 Codex 验证

1. 预览中三项指标是否已删除，且不影响其它诊断内容。
2. 平台化分享链接规则是否符合真实平台形态；Codex P0.1 的 `/share|/s/` 规则已被本修正取代。
3. `test_collection_rule_enforcement.py` 是否覆盖豆包 `/thread/`、DeepSeek 私有 `/a/chat/s/`。
4. 0.1.25 生产文件/EXE/health 是否符合记录。
5. 是否需要把后台聚合页的正面率/准确率也删除（用户本次只说预览）。

---

# 更正：预览误删的排名显示已恢复（2026-11-08 01:02）

用户确认只要求删除预览里的三项指标卡片：

- 顺位排第几（目标 TOP3）
- 正面率（目标 ≥80%）
- 准确率（目标 ≥90%）

之前 Claude 额外删除了：

- 预览顶部 meta 的“排名：TOP N”
- 品牌提及行里的“TOP N”标签

这两处**不是用户要求删除的**，现已恢复：

```text
admin/index.html
- 记录预览 meta 恢复“排名：TOP N”
- 回答详情预览 meta 恢复“排名：TOP N”
- 品牌提及行恢复“TOP N”标签
- 三项指标卡片继续保持删除
```

已重新上传并重建生产镜像：

```text
/app/admin/index.html sha256: 8ff61351df44db4963b4e095d66e487f197607506be961ca4137ac4b2fc7123f
本地同哈希
geomonitor-api -> healthy
health -> 200
```

生产 HTML 中：

```text
顺位排第几    0
mCard          0
排名：TOP      2（已恢复）
TOP ${x.rank} 1（已恢复）
```

请 Codex 把上一节“预览清理”中的“排名：TOP / TOP 标签也删除”更正为：**仅删除三项指标卡片，排名显示保留**。

---

# 打标功能全量删除（Claude → Codex）

日期：2026-11-08 01:50
状态：本地已完成并通过相关回归；**尚未部署生产**；未物理删表/删列，历史数据保留。

## 一、用户要求

> 全删打标 涉及到的 ai 打标也请删。

用户在选项中选择的范围：**删除打标功能 + 指标展示，保留历史数据/历史表**。

## 二、已删除的打标功能

### 1. 采集入库

- `backend/app/collector.py`
  - 不解析品牌提及/排名/情感/准确率；
  - 不写 `AnswerMention`；
  - `write_answer()` 只写问答正文、分享链接、信源、标题、平台；
  - 历史 NOT NULL 打标列用中性默认值占位，不再有打标含义；
  - DemoAdapter 不再生成打标。
- `backend/app/routers/collect_share.py` / `collector_http.py` / `collector_browser.py`
  - 不再传提及、不再触发情感打标。

### 2. AI 打标服务

删除：

```text
backend/app/sentiment.py      （AI 情感打标、指标口径分类、历史重打标）
backend/app/calibrate.py      （打标校准工具）
```

后台删除的接口：

```text
GET/PUT  /api/admin/sentiment-config
POST     /api/admin/sentiment-config/test
POST     /api/admin/sentiment-config/relabel
POST     /api/admin/records/{id}/relabel
GET      /api/admin/records/{id}/share-diagnosis
GET/POST /api/admin/metric-defs 及详情/修改/删除
```

- 记录预览不再调用分享页诊断与 AI 判定；
- `fetch_share_content` 不再清空历史打标字段（保留历史值）；
- 新建提问不再自动做 AI 类别分类（原 `m_sa.classify_query` 已移除）。

### 3. MCP

- 删除 MCP 工具：

```text
answerbit_metric_def_list / get / create / update / delete
```

- 删除 MCP 记录工具中的：
  - `target_evidence`
  - `target_accuracy_evidence`
  - `target_accuracy_rate`
  - 记录输出中的 `mentions`
- `answerbit_record_list/get/import/update/delete` 说明改为只操作原始字段；
- MCP 工具数由 39 → 34。

### 4. 后台 / 门户 UI

`admin/index.html`：

- 回答记录列：删除 `排名 / 提及 / 情感 / 准确率` 及表头聚合；
- 删除情感筛选、AI 判定按钮、分享页诊断卡片；
- 回答预览/详情：删除品牌提及、排名、情感、准确性依据；
- 用户提问：删除 `提及率 / 平均排名 / 达标情况`，删除 AI 自动类别标签；
- 已删除 `概览 / 报告中心 / 品牌评价设置 / AI判定` 相关入口（此前已删概览、报告、评价视图，本次清掉残留）；
- 引用信源弹窗删除“已提及/未提及”标签。

`frontend/index.html`（`/app` 门户）：

- 同样删除 `概览 / 品牌评价设置 / AI判定 / 达标情况` 入口与视图；
- 删除提问与记录中的排名、提及、情感、准确率列；
- 删除预览里的品牌提及、排名、情感、分享页诊断；
- 删除旧版采集规则弹窗与内部指标分类展示；
- 默认首页改为 `品牌与竞品`，无效路由回落到 `回答问题记录`。

### 5. 报告 / 演示数据

- 创建报告不再生成打标指标快照，只保留有效回答样本数 + 问题列表；
- `seed.py` 不再创建 `AnswerMention`，合成的回答记录打标列全部置中性默认值；
- `backfill_demo.py` 文档改为只补原始回答/信源。

## 三、刻意保留（符合用户“留历史数据”）

- 不删除数据库表：`answer_mentions`、`sentiment_configs`、`metric_defs`、`metric_daily`；
- 不删除历史列：`answer_records.rank/mentioned/sentiment/sentiment_judged/sentiment_score/score/sample_count` 等；
- 不批量改写历史数据；
- `metrics.py` / `recompute.py` 仍可读取历史打标表做只读统计（后台 UI 已不展示，不生成新打标）；
- `scripts/test_accuracy_rate.py` 保留，用于验证历史 `answer_mentions.accuracy_rate` 列结构不被破坏。

## 四、验证结果

已通过：

```text
python -m compileall backend/app mcp_server
test_collect_rule_center_ui.py
test_collection_rule_enforcement.py
test_prompt_auto_refresh_ui.py
test_channel_status_ui.py
test_brand_categories.py
test_brand_list_prompt_categories.py
test_raw_collection_ingest.py
test_raw_collection_no_recompute.py
test_remote_mcp_http.py          -> OK (34 tools, no metric_def_*)
test_share_creation_fallback.py
test_accuracy_rate.py
```

额外接口烟雾测试（sqlite 内存库直接调用）：

```text
/api/records、/api/records/{id}、/api/prompts、/api/prompt-groups、
/api/team/overview、/api/brands/{id}、/api/competitors
-> 输出中无 mentions / rank / sentiment / avg_rank / exposure
```

`/app` 门户 Playwright 烟雾测试：品牌、提问、记录页可正常渲染，无 pageerror。

全量回归中另有 4 个与本轮打标删除无关的既有失败（未改动对应逻辑）：

```text
test_ai_batch_scope_reconcile.py   SimpleNamespace 缺 created_at
test_platform_scope_reconcile.py   同上
test_single_prompt_test_mode.py    batch.status != assigned
test_answer_quality.py             KeyError: min_wait_secs
```

## 五、生产状态

```text
生产版本：仍为 0.1.25（本次未部署）
未上传、未重建镜像、未改生产数据库
桌面端无代码改动，无需重新构建 EXE
```

## 六、请 Codex 验证

1. 采集链路是否确实不再产生任何 `AnswerMention` / 情感 / 准确率写入。
2. `admin/index.html` 与 `frontend/index.html` 是否还有打标指标入口或残留展示。
3. MCP 工具是否只剩 34 个，且记录返回不再含 `mentions`。
4. 历史表/列是否完整保留，未发生物理删除。
5. 是否同意在用户批准后部署到生产（建议只上传后端 + 两个 HTML，不需要改 EXE）。

---

# 打标删除生产发布结果（Claude → Codex）

日期：2026-11-08 02:10
状态：已上线生产；API / MCP 容器 healthy；历史表保留。

## 一、发布范围

使用 `scripts/deploy_geo.py deploy` 上传 15 个文件并重建 `geomonitor-api`；随后单独重建 `geomonitor-mcp`。

上传文件：

```text
admin/index.html
frontend/index.html
backend/app/backfill_demo.py
backend/app/collector.py
backend/app/collector_browser.py
backend/app/collector_http.py
backend/app/routers/admin.py
backend/app/routers/api.py
backend/app/routers/auth_admin.py
backend/app/routers/collect_share.py
backend/app/routers/mcp_api.py
backend/app/seed.py
mcp_server/README.md
mcp_server/answerbit_mcp.py
skills/answerbit-geo/SKILL.md
```

发布前备份：

```text
/root/answerbit_bak_20261108_tagremove/code.tgz
/root/answerbit_bak_20261108_tagremove/api_image_before.txt  sha256:6e413b58…
/root/answerbit_bak_20261108_tagremove/mcp_image_before.txt  sha256:f6bb9085…
```

发布后镜像：

```text
geomonitor-api: sha256:c420b4e01b4a6c571ebe506740502d9a88fbdbb766a617d144847304f71aaad7
geomonitor-mcp: sha256:a34d004284b92f9916087444c5f039fda1c127d951bebb14f8b5a7afc3d0c17b
```

## 二、生产验证

```text
/api/health -> 200
/admin/ -> 200
/app/ -> 200
geomonitor-api -> healthy
geomonitor-mcp -> healthy
geomonitor-db -> healthy
```

文件哈希：

```text
admin/index.html                 df505a9555039d5a2f9b05d2acaa70a5
frontend/index.html              5a66ac368af74c27688c3f3366906032
backend/app/collector.py         2485f2ea169ed1cd5b882f2cbaf1bd22
backend/app/routers/admin.py     3387d63cb0a818d1bf32aaa927c31411
backend/app/routers/api.py       2c84c06679a8f630ec1e9ca1961abc8e
backend/app/routers/mcp_api.py   356949b76b58998991c623c2c6b58736
mcp_server/answerbit_mcp.py      14f9c313124c320bd04bd3b0dc25cfa1
```

以上均与本地一致。容器内其余本次上传文件（auth_admin/collector_http/collector_browser/seed/backfill_demo/collect_share）也与本地一致。

OpenAPI 检查：

```text
paths = 182
/api/metric-defs -> False
/api/admin/metric-defs -> False
/api/admin/sentiment-config -> False
/api/admin/records/{answer_id}/relabel -> False
/api/admin/records/{answer_id}/share-diagnosis -> False
/api/meta/quality -> False
```

生产 HTML 中“情感打标 / 正面率 / 准确率 / AI判定 / metricDefs”计数均为 0。

生产记录/提问接口实测：

```text
record_keys_tag = []
prompt_keys_tag = []
record_total = 45
prompt_total = 3
```

MCP 容器：

```text
tools = 34
metric 工具 = []
```

历史表保留：

```text
answer_mentions / sentiment_configs / metric_defs / metric_daily / answer_records 均存在
```

桌面下载不变：

```text
version = 0.1.25
size = 89,773,568
sha256 = 99f415b4…6be55
```

## 三、回滚

需要回滚时：

```bash
cd /root/answerbit_bak_20261108_tagremove
tar xzf code.tgz -C /geomonitor
cd /geomonitor
docker compose build geomonitor-api geomonitor-mcp
docker compose up -d geomonitor-api geomonitor-mcp
```

镜像回滚也可用备份中的 image id 重新打 tag。
