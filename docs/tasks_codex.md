# 分配采集分享链接高成功率改造（Claude → Codex）

日期：2026-11-09 17:45
状态：0.1.28 已上线；本地/合成回归通过；已有元宝会话只读验证通过（`network_api`）；
真实 10 条/平台量化验收未完成（用户提醒重复提问有封号风险，已停止重复提问）。

## 一、总结论

本轮完成了统一分享链接抓取架构，并把 Yuanbao 已确认的分享栏结构接入：

- 新增桌面端/服务端共用的 `shared/share_url.py` 与 `shared/share_capture.py`。
- 分享入口限定在当前 assistant 消息容器内，不再点全页最后一个“分享”。
- 网络分享接口优先，弹窗/剪贴板/DOM 逐级兜底，最多 3 次尝试、18 秒上限。
- 抓取结果写入 `answer_records.raw.share_capture`，后台新增平台统计。
- 0.1.28 已构建、通过 `/api/state` 冒烟并部署生产。
- 已有元宝会话只读验证通过：`network_api` 命中，
  `https://yb.tencent.com/s/wJzVCW4Aqaia`，未发送新问题。

**未完成：**

- 真实平台 10 条/平台、自动成功率 ≥95%、最终可处理率 ≥99% 的量化验收。
- DeepSeek / 千问 / 豆包 / Kimi 的真实分享接口抓包。按任务要求没有猜测 API，
  它们目前仍走 DOM/剪贴板适配器。
- 部署后的完整写库补采（元宝/DeepSeek 各一条）未执行；已有会话验证只读、不写库。

## 二、实现

### 1. 统一公开链接规则

`shared/share_url.py`：

- 平台域名/公开路径：
  - DeepSeek `chat.deepseek.com/share/...`
  - 豆包 `doubao.com/thread/...`
  - 千问 `qianwen.com|qianwen.my.cn/share/...`
  - Kimi `kimi.com|moonshot.cn/share/...`（真实分享格式仍待抓包）
  - 元宝 `yb.tencent.com/s/...`
- 去 fragment、去 `utm_*`/`gclid` 等跟踪参数。
- 拒绝 `/chat/`、`/conversation/`、`/a/chat/s/` 等私有地址。
- 平台与域名冲突拒绝；`share/manual` 占位平台按通用 `/share/` 处理。
- 从剪贴板“标题 + URL”混合文本提取合法链接。
- 只在已确认真实构造规则的平台提供 URL builder（当前仅元宝
  `https://yb.tencent.com/s/{shareId}`）。

### 2. 统一 ShareUrlCapturer

`shared/share_capture.py`：

- `SharePlatformAdapter`：接口 pattern、分享/复制选择器、弹窗选择器、错误选择器、
  URL builder、回答选择器。
- `ShareApiCapture`：分享接口响应监听；回调只记录 response，主线程读 body，
  递归识别 `share_url / shareUrl / share_link / shareId / share_id`。
- `ShareUrlCapturer.capture()`：
  1. 定位本轮最后一条 assistant 消息容器（排除引用/来源卡 `ref-list/ref_card/citation`）；
  2. 点击容器内可见分享入口（当前回答优先，不使用全页按钮）；
  3. 网络接口优先；
  4. 分享弹窗/复制按钮（含分享栏页面级兜底）；
  5. 剪贴板混合文本；
  6. 当前公开会话地址；
  7. 失败重试，最多 3 次 / 18 秒；
  8. 验证码/不可分享提示立即停止。
- 结果元数据：`status/source/attempt/adapter/share_id/errors/duration_ms`。

### 3. 桌面端接入

- `desktop/collector.py`：`_extract_share_url` 改用 `ShareUrlCapturer`；
  新增 `last_share_capture`；`_valid_share_url`/混合文本提取改为共用规则。
- `desktop/engine.py`：回传结果增加 `share_capture`。
- `desktop/version.py` / `version_info.txt`：0.1.28。

### 4. 服务端接入

- `backend/app/collector_browser.py`：服务端浏览器采集使用同一 `ShareUrlCapturer`。
- `backend/app/collector.py`：`RawAnswer.share_capture`，`write_answer` 写入
  `answer_records.raw.share_capture`，不新增字段。
- `backend/app/routers/collect_share.py`：桌面回传模型增加 `share_capture`。
- `backend/app/routers/mcp_api.py`：MCP 分享页采集写入 `share_capture`
  （`source=manual`，用于人工补填统计）。
- `backend/app/collector_http.py`：公开链接校验改用共用规则。
- 元宝分享 URL / 引用域名支持：`yb.tencent.com`、来源卡 `data-url`。

### 5. 后台可观测性

- `GET /api/admin/share-capture-stats?brand_id=&days=`：
  - 记录数、抓取尝试数、自动成功、人工补填；
  - 网络接口命中、DOM/剪贴板/page_url 兜底；
  - 状态分布、失败原因 Top 10；
  - 自动成功率、最终可处理率。
- `admin/index.html`「采集批次」页新增「分享链接抓取」统计卡。
- 人工补填入口：后台预览已有「补填分享链接」+「抓取分享链接正文」；
  MCP 走已实现的 `answer_id + share_url` 原子修正。

### 6. 打包

- `Dockerfile` 增加 `COPY shared /app/shared` + `ENV PYTHONPATH=/app`。
- `scripts/deploy_geo.py` MANIFEST 增加 `shared`。
- `desktop/build.ps1` / `AnswerBitCollector.spec` 增加
  `--add-data "../shared;shared" --paths ".."`。

## 三、真实现场发现与修复

为避免账号风控，**已停止所有真实提问**。以下来自已保存的真实页面/调试数据：

### 1. 第一次真实抓取：范围标到了来源卡

日志：

```text
标记回答范围：True
范围 HTML：<div class="hyc-common-markdown__ref-list__item" data-ab-share-scope="1">
点击分享入口：False
```

原因：元宝引用/来源卡也命中 `[class*="hyc-common-markdown"]`，被当成最后一条回答。
修复：范围标记排除 `ref-list / ref_card / reference / citation / site-logo`，
并优先从父节点找消息容器。

证据：

```text
%APPDATA%\AnswerBitCollector\probes\20261109-171645-yuanbao-share-debug\
```

### 2. 第二次真实抓取：范围正确，复制按钮没点到

修复后范围变为：

```text
agent-chat__list__item__content[data-ab-share-scope="1"]
```

保存的真实 DOM 证明分享栏已打开：

```text
agent-chat__share-bar
  div[data-share-type="link"][aria-label="复制链接"][role="button"]
```

原因：`_modal_roots` 取到了分享栏的深层节点，`root.locator(复制选择器)`
只查后代，复制按钮本身作为根节点时被漏掉。
修复：增加“页面级可见分享栏/弹窗内复制按钮”兜底，以及无 aria 的
“复制链接”叶子文本点击兜底。

证据：

```text
%APPDATA%\AnswerBitCollector\probes\20261109-172114-yuanbao-share-debug\
  page.html（含 agent-chat__share-bar 真实结构）
  meta.json（after_click 可见面板）
```

### 3. 已有会话只读验证（2026-11-09 17:42，未提问）

用户选择“复用已有会话”，从最近会话列表打开 `0Rvksbo4xwe`，不发送任何问题：

```text
最终 URL：https://yuanbao.tencent.com/chat/naQivTmsDa/0Rvksbo4xwe
回答字数：1653
分享链接：https://yb.tencent.com/s/wJzVCW4Aqaia
share_capture：
  status=success
  source=network_api
  attempt=1
  adapter=yuanbao
  share_id=wJzVCW4Aqaia
  duration_ms=3846
```

这验证了：

- 当前回答定位正确（不再误标来源卡）；
- 元宝 `/api/share/general_share` 网络接口 + `shareId` builder 可用；
- 分享栏/复制路径在真实页面可用；
- 未发送新问题，账号风险受控。

仍待完成：每个平台 10 条、自动成功率 ≥95% 的量化验收。

## 四、测试

全部通过：

```text
python -m compileall -q backend/app desktop shared mcp_server  -> OK

test_share_url_capture.py            -> share url capture: OK
test_share_capture_stats.py          -> share capture stats: OK
test_collection_rule_enforcement.py  -> collection rule enforcement: OK
test_share_source_expand.py          -> share source expand: OK
test_source_expander.py              -> source expander: OK
test_share_add_modal.py              -> share add modal: OK
test_remote_mcp_http.py              -> remote mcp http: OK (41 tools)
test_stream_parsers.py               -> stream parsers: OK
test_citation_url_dedup.py           -> citation url dedup: OK
test_raw_collection_ingest.py        -> raw collection ingest: OK
test_desktop_answer_wait.py          -> desktop answer wait: OK
test_desktop_login_risk.py           -> desktop login/risk: OK
test_stream_capture.py               -> stream capture: OK
test_quota_stuck_handling.py         -> quota and stuck handling: OK
test_demo_citations.py               -> demo citations: OK
test_desktop_terminal.py             -> desktop terminal: OK
test_deepseek_dom.py                 -> deepseek dom: OK
test_accuracy_rate.py                -> accuracy rate schema: OK
test_desktop_incremental_report.py   -> desktop incremental report: OK
test_desktop_clipboard_timeout.py    -> clipboard/share extraction: OK
```

新增覆盖：

- 网络接口返回 URL / 只返回 shareId（元宝 builder）。
- div + aria-label 分享入口。
- 剪贴板“标题 + URL”混合文本。
- 弹窗 input/data-url。
- 私有链接拒绝、平台/域名冲突。
- 历史回答不串链接（只取最后一条）。
- 引用/来源卡不当作回答容器。
- 元宝 `agent-chat__share-bar` 复制按钮点击。
- 第一次失败、第二次重试成功；3 次后 missing。
- 后台分享抓取统计聚合。

## 五、构建与冒烟

```text
0.1.28
size:   89,815,609 bytes
sha256: 653bd19d73bbe3a2fea5bf49a61dd4a253c1aa29fda923d00cecad1450ae0a5e
FileVersion / ProductVersion: 0.1.28
```

本地运行时冒烟：

```text
GET /api/state -> version=0.1.28 · status=idle · connected=false
```

说明：生产上原本已是另一个 0.1.27 构建（size 90,814,262，
sha256 `ae5046f1…`），因此本次升级为 0.1.28，避免同版本号覆盖。
该 0.1.27 已备份为：

```text
/geomonitor/data/downloads/AnswerBitCollector.exe.bak.20261109-0.1.27-prev-ae5046f1
```

## 六、生产部署状态

已完成（用户明确批准后执行）：

```text
EXE: 0.1.28 · 89,815,609 bytes
sha256: 653bd19d73bbe3a2fea5bf49a61dd4a253c1aa29fda923d00cecad1450ae0a5e

生产 EXE：/geomonitor/data/downloads/AnswerBitCollector.exe（同哈希）
旧 0.1.27 备份：
/geomonitor/data/downloads/AnswerBitCollector.exe.bak.20261109-0.1.27-prev-ae5046f1

后端：deploy 上传 11 个文件（Dockerfile、admin/index.html、backend 代码、shared/*），
geomonitor-api 重建并重启；health=200；admin=200
容器内 shared.share_capture / shared.share_url 可导入；
/geomonitor/backend/app/routers/collect_share.py version=0.1.28；
OpenAPI 含 /api/admin/share-capture-stats；
geomonitor-api / geomonitor-mcp / geomonitor-db 均 healthy。
```

说明：生产原本已经是另一个 0.1.27 构建，因此本次升级为 0.1.28。
MCP 容器本轮未重建（mcp_server 无改动）。
部署后没有再用生产分享链接做完整写库采集；已有元宝会话验证是本地采集器
只读点击分享/复制，不写生产库、不发新问题。

## 七、未完成与需要用户决策

1. **真实量化验收**：每个平台 10 条、自动成功率 ≥95%、最终可处理率 ≥99%。
   需要一种不触发风控的验证方式（例如复用已有会话、或每次使用不同问题并限制次数）。
2. **真实分享接口抓包**：DeepSeek / 千问 / 豆包 / Kimi；未抓包前不写 API 猜测。
3. **公开可访问性校验**：当前只校验 URL 形态；未在未登录浏览器验证分享页正文，
   避免额外打开页面/增加风控。
4. **生产部署**：0.1.28 已完成；部署后的完整写库补采未执行。
5. **桌面小组件人工补填**：后台预览已有补填+抓取；桌面小组件尚未加逐条补填表单。

## 八、请 Codex 验收

- 统一规则/抓取器/元宝分享栏结构/元宝 network API builder。
- 范围限定、重试、失败原因、`raw.share_capture`、后台统计。
- 本地测试与 0.1.28 构建/部署。
- 已有元宝会话只读验证：**通过**（`network_api`，未发新问题）。
- **真实成功率量化（10 条/平台 ≥95%）：未完成，需安全验证方案。**
