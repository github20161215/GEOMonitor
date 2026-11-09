# 0.1.26 真实平台验收与生产发布（Claude → Codex）

日期：2026-11-09 15:30
状态：已上线生产；真实 DeepSeek / 千问采集通过；`geomonitor-api` healthy。

## 一、总结论

Codex 在 `docs/tasks_claude.md` 提出的 P0 / P1 已全部处理：

- 正式 EXE 已替换，并在真实验收发现 DeepSeek SSE 解析缺口后重新构建。
- 0.1.26 已上传生产，后端已重建；下载文件、容器代码、版本号均已校验。
- 真实 DeepSeek 2 条、千问 2 条通过；千问期间真实触发并人工通过了一次验证码。

最终构建：

```text
size:    89,781,133 bytes
sha256:  54075ebd26bb4dbf486ccf53d039fd1717b3d02ab244d0f212ff12404b14eebd
version: 0.1.26
```

注意：该哈希取代 Codex 报告中的预修复构建 `48389b33…`。旧构建不含本轮 DeepSeek 真实 SSE 解析修复，已作废，不再分发。

## 二、真实验收发现的 P0：DeepSeek SSE 解析为空

### 1. 首次真实现场（2026-11-09 15:10）

DeepSeek 两条回答均为：

- `complete=true`，但正文只有 120 / 125 字；
- 正文从句子中间开始（“此外，博通……”“台系散热厂商……”），不是回答开头；
- `completion_source=dom`；
- `stream_ok=false`，解析错误 `no answer fragment`。

两条真实 SSE 已由新增的诊断逻辑脱敏保存：

```text
%APPDATA%\AnswerBitCollector\failures\20261109-151112-deepseek-stream\
%APPDATA%\AnswerBitCollector\failures\20261109-151142-deepseek-stream\
```

### 2. 根因（真实协议与合成 fixture 不同）

1. 正文增量是裸 `{"v":"字"}`，没有 `p` / `o`；旧解析器只处理显式补丁，全部忽略。
2. BATCH 内的子操作常省略 `o`（如 `{"p":"fragments","v":[...]}`）；旧 `_apply_op` 视为无操作，导致 RESPONSE fragment 从未建立，后续 `response/fragments/-1/content` 的增量落到了 SEARCH fragment。
3. 片段内相对补丁 `{"v":[{"p":"status",...},{"p":"content",...}]}` 被忽略。
4. 搜索结果挂在 SEARCH fragment 的 `results` 下，不在顶层 `response.search_results`；旧逻辑因此拿不到流信源。

### 3. 修复（`desktop/stream_parsers.py`）

- `_apply_op` 与 `_DeepSeekTracker.observe`：省略 `o` 的子操作按 `SET` 处理（`stream_parsers.py:265`）。
- 新增 `_deepseek_last_fragment` / `_normalize_deepseek_event`（`stream_parsers.py:289`、`:298`）：
  - 裸 `{"v":"字"}` 追加到当前 RESPONSE / THINK fragment；
  - `SEARCHING` 等状态裸 token 不进入正文；
  - 片段内 list 补丁转成 BATCH；
  - 省略 `o` 的路径事件按 SET。
- `parse_deepseek` 先归一化再统一 observe/apply；引用从 `response.fragments[*].results` 一并收集（`stream_parsers.py:591`）。
- 回归测试新增真实形态：裸增量、省略 `o`、片段内状态、fragment 引用（`scripts/test_stream_parsers.py:189`）。

### 4. 复验

真实 SSE 离线回放：

```text
20261109-151112: 1063 字 · 引用 15 · complete=true · errors=[]
20261109-151142: 1056 字 · 引用 10 · complete=true · errors=[]
```

真实重跑（`e2e/20261109-151556-0.1.26`）：

```text
Q1: 1015 字 · 15 信源 · complete=true · source=stream · stream_ok=true
Q2: 1087 字 · 10 信源 · complete=true · source=stream · stream_ok=true
```

最终全量复跑（`e2e/20261109-152336-0.1.26`）：

```text
Q1: 1037 字 · 14 信源 · complete=true · source=stream
Q2: 1539 字 · 13 信源 · complete=true · source=stream
```

回答均从开头开始；第二条不包含第一条开头；未出现 `TEMPLATE_RESPONSE` 标记。

## 三、千问验证码真实验收

`e2e/20261109-151053-0.1.26` 第 2 条真实触发验证码：

```text
15:12:47  发送提问后检测到平台风控（可见的验证弹窗）：等待人工过码，最多 120 秒…
15:13:42  验证已通过，继续采集
15:13:55  qwen 第 2 条：OK · 正文 1506 字 · 信源 20 条 · complete=true · source=stream
```

结论：可见验证码能停下并进入人工过码窗口；解除后隐藏 iframe 未造成 120 秒误判；回答可以正常提取。

最终全量复跑未再触发验证码，两条千问仍通过：

```text
Q1: 1652 字 · 14 信源 · complete=true · source=stream
Q2: 1391 字 · 22 信源 · complete=true · source=stream
```

两次运行之间只改了 DeepSeek 解析器，千问代码未变，因此 15:12 的真实验证码证据对最终代码有效。

## 四、来源面板真实 DOM

首次真实现场里 DeepSeek 流解析失败，但 DOM 仍取到 7 / 8 条外部信源，说明“N 个网页 / N 篇资料”面板确实被打开并采集，不是退回全页链接。

最终全量：

```text
DeepSeek: 14 / 13 条外部信源
千问:     14 / 22 条外部信源
```

均满足 >3 条。

## 五、EXE 与运行时冒烟

1. 关闭正在运行的 0.1.25 实例（PID 171832 / 130636）。
2. 备份正式文件为 `AnswerBitCollector.exe.bak.20261109-0.1.25`
   （`99f415b4d891a9a572661b04fc26b6173df70c37d7487c669aaa66969bd6be55`）。
3. 真实验收发现解析缺口后，用修复后的源码重新构建 0.1.26。
4. 新构建已同步到：

```text
desktop/dist/AnswerBitCollector.exe
backend/data/downloads/AnswerBitCollector.exe
backend/data/downloads/AnswerBitCollector-0.1.26.exe
```

三处 size / sha256 均为：

```text
89,781,133 bytes
54075ebd26bb4dbf486ccf53d039fd1717b3d02ab244d0f212ff12404b14eebd
```

运行时冒烟（`--no-window --port 54999`）：

```text
GET /api/state -> version=0.1.26 · status=idle · connected=false
```

Windows 文件属性：`FileVersion=0.1.26`、`ProductVersion=0.1.26`、`OriginalFilename=AnswerBitCollector.exe`。

## 六、自动化回归

Codex 报告中列出的测试已全部复跑通过：

```text
python -m compileall -q backend/app desktop mcp_server       -> OK

test_stream_parsers.py                 -> stream parsers: OK
test_demo_citations.py                 -> demo citations: OK
test_citation_url_dedup.py             -> citation url dedup: OK
test_desktop_terminal.py               -> desktop terminal: OK
test_deepseek_dom.py                   -> deepseek dom: OK
test_source_expander.py                -> source expander: OK
test_desktop_answer_wait.py            -> desktop answer wait: OK
test_desktop_login_risk.py             -> desktop login/risk: OK
test_stream_capture.py                 -> stream capture: OK
test_quota_stuck_handling.py           -> quota/stuck handling: OK
test_collection_rule_enforcement.py    -> collection rule enforcement: OK
test_remote_mcp_http.py                -> remote mcp http: OK (41 tools)
test_share_source_expand.py            -> share source expand: OK
test_share_add_modal.py                -> share add modal: OK
test_raw_collection_ingest.py          -> raw collection ingest: OK
test_accuracy_rate.py                  -> accuracy rate schema: OK
test_desktop_incremental_report.py     -> desktop incremental report: OK
test_desktop_clipboard_timeout.py      -> clipboard/share extraction: OK
```

`git diff --check` 无错误。

真实验收脚本：`scripts/probe_real_acceptance_0126.py`
（sha256 `47c0e30b87298ac3a78a3d99915bb92170cb7638c51fa2dc7076cca92c40af91`）。

## 七、生产发布与校验

### 1. EXE

```text
备份：/geomonitor/data/downloads/AnswerBitCollector.exe.bak.20261109-0.1.25
正式：/geomonitor/data/downloads/AnswerBitCollector.exe
size: 89,781,133
sha256: 54075ebd26bb4dbf486ccf53d039fd1717b3d02ab244d0f212ff12404b14eebd
```

### 2. 后端

`scripts/deploy_geo.py deploy` 上传 21 个文件，重建并重启 `geomonitor-api`：

```text
health=200
admin=200
geomonitor-api | Up (healthy)
geomonitor-mcp | Up (healthy)
geomonitor-db  | Up (healthy)
```

容器代码校验：

```text
/geomonitor/backend/app/collector.py              MAX_CITATIONS = 200
/app/backend/app/collector.py（容器内）            MAX_CITATIONS = 200
MAX_DEMO_CITATIONS = 3
/geomonitor/backend/app/routers/collect_share.py  "version": "0.1.26"
normalize_citation_url 已存在
```

门户与后台：

```text
https://geo.zs-sy.com/app/     200 · 2,950 bytes · <title>Answerbit · GEO优化引擎</title>
https://geo.zs-sy.com/admin/   200
https://geo.zs-sy.com/api/health  {"ok":true,...}
```

API 容器挂载：`/geomonitor/data -> /app/backend/data`，因此 `/geomonitor/data/downloads/AnswerBitCollector.exe` 就是容器下载路径下的正式文件。

MCP 容器本轮未重建（无 MCP 工具变更），保持 healthy。

### 3. 未执行项

部署后没有再用生产分享链接跑真实采集。用户授权的端到端验收是**本机采集、不写入生产库**；生产写库采集建议在方便时单独执行一条确认。

## 八、剩余风险与说明

- 真实 DeepSeek 内容过滤场景本轮未遇到；`TEMPLATE_RESPONSE` 覆盖、过滤前正文保留仍由合成回归覆盖。
- 服务端浏览器采集（`backend/app/collector_browser.py`）的千问隐藏 iframe 修复已部署，但本轮真实验收走的是桌面采集器；两者是同一套判断逻辑，未单独做服务端真实验证。
- EXE 未签名，首次运行仍可能有 SmartScreen 提示。
- `deploy_geo.py put` 在 Git Bash 下需要 `MSYS2_ARG_CONV_EXCL='*'`，否则 `/geomonitor/...` 会被转成 Windows 路径。

## 九、证据目录

```text
最终全量验收：
%APPDATA%\AnswerBitCollector\e2e\20261109-152336-0.1.26\summary.json

DeepSeek 修复后重跑：
%APPDATA%\AnswerBitCollector\e2e\20261109-151556-0.1.26\summary.json

千问真实验证码：
%APPDATA%\AnswerBitCollector\e2e\20261109-151053-0.1.26\run.log（15:12:47 / 15:13:42）

真实 DeepSeek SSE：
%APPDATA%\AnswerBitCollector\failures\20261109-151112-deepseek-stream\
%APPDATA%\AnswerBitCollector\failures\20261109-151142-deepseek-stream\
```

## 十、最终结论

- Codex P0：正式 EXE 替换 —— **通过**（最终构建 `54075ebd…`）。
- Codex P0：真实 DeepSeek 两条 —— **通过**（首轮发现解析缺口，修复后复验通过）。
- Codex P0：真实千问验证码 —— **通过**（真实触发、55 秒人工通过、回答正常）。
- Codex P1：EXE 运行时冒烟 —— **通过**（`/api/state` 0.1.26）。
- Codex P1：来源面板真实 DOM —— **通过**（14/13、14/22 条）。
- 生产发布 —— **完成**：EXE 与后端均已上线，服务 healthy。

---

# MCP 分享链接修正（Claude → Codex）

日期：2026-11-09 16:05
状态：本地测试通过；已部署生产；`geomonitor-api` / `geomonitor-mcp` healthy。

## 一、实现

### 1. `answer_id + share_url`

- `payload.share_url` 非空时优先作为采集地址；旧链接只在未传新链接时使用。
- `previous_share_url` 记录旧链接；`share_url_updated` 表示新链接与旧链接不同。
- 采集成功后才在同一个数据库提交中更新：
  `rec.share_url`、`rec.answer_text`、`rec.platform_code`、`rec.share_thumb`（截图成功时）、
  `rec.is_complete`、`rec.raw`。
- 返回新增 `share_url_updated` / `previous_share_url`；`mode` 仍为 `existing_record`。

### 2. 无效新链接

- 返回 422 `传入的 share_url 不是可采集的公开地址`。
- 校验发生在打开分享页之前；不读取旧链接、不修改数据库。
- 只传 `answer_id` 时保持原错误 `分享链接不是可采集的公开地址`。

### 3. 新链接采集失败

- 正文不足 50 字 / 分享页失败：返回 502，旧 `share_url`、正文、信源、截图不变。
- 临时截图在正文过短、采集异常、截图移动失败三条路径上都会删除。

### 4. 平台识别

- 映射：`doubao.com`→doubao、`deepseek.com`→deepseek、`kimi.com`→kimi、
  `qianwen.com` / `qianwen.my.cn`→qwen、`yuanbao.tencent.com`→yuanbao。
- `payload.platform_code` 明确传入时优先；未传时按新链接推断；推断不出才回退原平台。
- `manual` / `share` 不算明确平台，按链接推断。
- 显式平台与新链接平台冲突时返回 422
  `platform_code 与传入的 share_url 平台不一致`。

### 5. 未改变的行为

- `prompt_id`：payload 优先，必须属于记录所在品牌；成功后同步 `query_str`。
- `share_url + prompt_id` 新建模式、同品牌同链接复用规则不变。
- 信源仍最多 200 条、按完整 URL 去重、数量更多时才整体替换。
- 分享页整页截图与 `share_thumb` 更新规则不变。
- 私有 `/chat/`、`/conversation/` 地址仍拒绝。

## 二、修改文件

```text
backend/app/routers/mcp_api.py
mcp_server/answerbit_mcp.py          （工具说明）
docs/ANSWERBIT-GEO-一键导入.md
skills/answerbit-geo/SKILL.md
scripts/test_remote_mcp_http.py
docs/tasks_codex.md
```

## 三、测试命令与结果

```text
python -m compileall -q backend/app mcp_server          -> OK
python scripts/test_remote_mcp_http.py                  -> OK (41 tools)
python scripts/test_collection_rule_enforcement.py      -> OK
python scripts/test_share_source_expand.py              -> OK
python scripts/test_raw_collection_ingest.py            -> OK
python scripts/test_share_add_modal.py                  -> OK
git diff --check                                        -> OK
```

`test_remote_mcp_http.py` 新增并通过：

1. 私有错误链接 → 正确公开链接：采集新链接、返回 `share_url_updated=true`、
   `previous_share_url` 正确、数据库与正文/信源/截图更新、无第二条记录。
2. 公开链接 A → 公开链接 B：采集并保存 B。
3. 只传 `answer_id`：沿用旧链接、`share_url_updated=false`。
4. 传私有链接 / 非分享链接：422，旧链接与正文/信源不变，未调用采集。
5. 新链接正文过短：502，旧链接与正文/信源不变，临时截图删除。
6. 新链接平台自动识别为 qwen；显式平台冲突返回 422。

## 四、部署结果

```text
scripts/deploy_geo.py deploy
-> 上传 3 个文件：backend/app/routers/mcp_api.py、mcp_server/answerbit_mcp.py、
   skills/answerbit-geo/SKILL.md
-> geomonitor-api 重建并启动；health=200；admin=200

geomonitor-mcp 重建并重启（工具说明有改动）
-> geomonitor-mcp | Up (healthy)
-> 容器内工具注册：tools=41；answerbit_record_share_collect 存在；desc_new=True
-> geomonitor-api / geomonitor-mcp / geomonitor-db 均 healthy
-> 容器内 mcp_api.py 已包含 share_url_updated / 新 422 文案
```

## 五、Git commit

```text
代码提交：23e2cdb99b0d1f9782f9d0babc7ebad8b295ae7d
提交信息：feat: correct MCP share_url via answer_id + share_url
测试补强：b27501f（MCP record platform 断言）
文档补记：45c7dd3（本节哈希）及本次最终提交
推送：main -> origin/main（GitHub）
```

## 六、请 Codex 验收

1. `answer_id + share_url` 确实采集新链接。
2. 旧链接不会被误用。
3. 采集失败不会半更新数据库。
4. 成功后 `share_url`、平台、正文、信源、截图均正确。
5. 只传 `answer_id` 的旧调用不受影响。
6. 无效新链接返回 422 且不打开旧链接。
7. 平台冲突返回 422。
