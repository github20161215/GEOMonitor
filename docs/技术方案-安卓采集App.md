# AnswerBit 安卓采集 App 技术方案

日期：2026-11-11

## 1. 目标

开发安卓端采集助手，让领取到分配采集任务的成员在手机上：

1. 领取和查看当前批次任务。
2. 打开 DeepSeek、豆包、千问、Kimi、腾讯元宝等平台。
3. 使用自己的账号完成登录和提问。
4. 通过平台“分享”动作，把公开分享链接发送给采集 App。
5. 由 App 回传分享链接和必要元数据，服务端统一提取问答、信源和分享页截图。
6. 正确结算批次、平台渠道状态和失败重试。

## 2. 关键限制

安卓端不能直接复用桌面采集器的 Playwright/Patchright 方案：

- 安卓 App 运行在沙箱中，不能直接控制其他 App。
- Playwright 不支持直接控制安卓原生 App。
- 内置 WebView 登录容易被第三方登录、Cookie 和平台风控拦截。
- 使用 AccessibilityService 自动点击其他 App，维护成本高，商店审核风险高，不建议作为默认方案。
- 必须先由真人在手机上完成登录、提问和验证码。

## 3. 方案比较

| 方案 | 自动化程度 | 风险 | 建议 |
|---|---|---|---|
| 安卓任务助手 + 原生分享回传 | 半自动 | 低 | 推荐 MVP |
| 安卓 WebView/网页自动化 | 中等 | 高，登录和风控不稳定 | 不推荐 |
| AccessibilityService 驱动其他 App | 高 | 很高，审核和平台风险大 | 仅企业专用时可评估 |
| Appium/UIAutomator 设备农场 | 全自动 | 设备和脚本运维成本高 | 内部固定手机群使用 |

推荐第一版采用“安卓任务助手 + 原生分享回传”，不把自动控制其他 App 作为前置条件。

## 4. 总体架构

```text
后台分配批次
    ↓ share token + device_id
安卓 App 领取任务
    ↓
启动目标 AI App / Chrome Custom Tabs
    ↓
用户登录并发送问题
    ↓
在 AI App 中点击“分享”
    ↓ Android Share Sheet
AnswerBit 采集 App 接收分享链接
    ↓
POST /mobile/result
    ↓
服务端打开公开分享页
    ├─ 提取回答正文
    ├─ 提取信源
    ├─ 提取分享链接
    ├─ 生成分享页整页截图
    └─ 写 answer_records / citations / batch 状态
```

## 5. 推荐技术栈

- 客户端：Kotlin + Jetpack Compose
- 架构：MVVM + Repository + 单向数据流
- 网络：OkHttp + Retrofit
- 本地状态：Room
- 配置存储：DataStore
- 凭证安全：Android Keystore + EncryptedSharedPreferences
- 后台任务：WorkManager；采集会话仍由前台页面操作
- 分享接收：`ACTION_SEND`、`text/plain`、`image/*`
- 二维码：Google ML Kit Barcode Scanning，可选
- 图片接收：ContentResolver + FileProvider
- 可选悬浮截图：MediaProjection + Foreground Service + Overlay

首发建议最低 Android 9，targetSdk 35。

## 6. 核心业务流程

### 6.1 领取任务

用户粘贴分配采集链接或扫码。

App 从 URL 中解析：

```text
https://geo.zs-sy.com/app/collect.html?token=...
```

调用：

```http
GET /api/collect-share/{token}/mobile/config?fp={device_id}
```

服务端返回：

```json
{
  "batch": {
    "id": "cs...",
    "status": "assigned",
    "prompt_ids": ["p1", "p2"]
  },
  "prompts": {
    "p1": "问题内容"
  },
  "platforms": [
    {
      "code": "doubao",
      "name": "豆包",
      "android_package": "com.larus.nova",
      "web_url": "https://www.doubao.com/chat/",
      "share_hosts": ["doubao.com"],
      "enabled": true
    }
  ]
}
```

### 6.2 启动采集会话

用户点击“去采集”：

1. App 创建本地会话：
   - `run_id`
   - `prompt_id`
   - `platform_code`
   - `started_at`
2. 将问题复制到剪贴板。
3. 优先打开已安装的平台原生 App。
4. 如果 App 未安装，则用 Chrome Custom Tabs 打开网页。
5. 提示用户：
   - 登录自己的账号
   - 粘贴问题并发送
   - 等待回答完成
   - 点击平台“分享”并选择 AnswerBit 采集 App

### 6.3 接收平台分享

App 注册系统分享目标，接收：

```text
Intent.ACTION_SEND
  type = text/plain
  EXTRA_TEXT = 分享标题和公开 URL

Intent.ACTION_SEND
  type = image/*
  EXTRA_STREAM = 用户系统截图
```

App 解析文本中的 URL：

```text
https://chat.deepseek.com/share/...
https://www.doubao.com/thread/...
https://qianwen.my.cn/share/chat/...
https://www.kimi.com/share/...
https://yb.tencent.com/s/...
```

如果当前有活跃采集会话，自动关联 `prompt_id + platform_code`。

如果没有活跃会话：

- 展示当前未完成问题列表；
- 让用户选择这条分享属于哪个问题和平台；
- 不自动猜测，避免串回答。

### 6.4 上传结果

建议新增统一移动端接口：

```http
POST /api/collect-share/{token}/mobile/result
```

请求：

```json
{
  "fp": "device-id",
  "run_id": "uuid",
  "prompt_id": "p1",
  "platform_code": "doubao",
  "share_url": "https://www.doubao.com/thread/...",
  "answer_text": "",
  "client_version": "1.0.0",
  "idempotency_key": "uuid"
}
```

服务端处理：

1. 校验设备、批次和问题归属。
2. 校验分享 URL 是允许的公开地址。
3. 用无登录 Chromium 打开公开分享页。
4. 提取回答正文、信源和标题。
5. 生成分享页整页截图。
6. 更新 `answer_records` 和 `citations`。
7. 更新批次平台状态。
8. 返回：

```json
{
  "ok": true,
  "answer_id": "...",
  "screenshot_ok": true,
  "citation_count": 12,
  "answer_chars": 1830
}
```

如果分享页解析失败：

- 不修改原回答正文；
- 返回明确错误；
- 保留分享 URL；
- App 允许重试或人工补填。

### 6.5 完成批次

所有问题 × 启用平台都处理结束后：

```http
POST /api/collect-share/{token}/mobile/finish
```

请求字段：

```json
{
  "fp": "device-id",
  "run_id": "uuid",
  "aborted": false,
  "reason": ""
}
```

服务端沿用现有分配采集结算规则：

- 成功渠道释放；
- 失败渠道保留可重试；
- 批次未完成时不解锁下一批；
- 验证码/风控进入冷却。

## 7. Android 模块设计

```text
app/
  data/
    remote/         Retrofit API
    local/          Room 队列与任务缓存
    repository/     任务、会话、上传仓库
  domain/
    model/
    usecase/
  ui/
    claim/          粘贴链接、扫码
    tasks/          问题 × 平台矩阵
    session/        当前采集步骤
    share/          分享接收确认
    history/        最近结果与失败原因
  service/
    UploadWorker
    ScreenshotService  可选
  security/
    DeviceIdentity
    SecureTokenStore
  share/
    ShareReceiverActivity
    ShareUrlParser
```

## 8. 本地状态机

```text
UNCLAIMED
  → CLAIMED
  → IN_PROGRESS
  → SHARE_RECEIVED
  → UPLOADING
  → VERIFIED
  → DONE

失败分支：
  → RETRYABLE
  → NEEDS_MANUAL_FIX
  → BLOCKED_BY_CAPTCHA
```

状态要求：

- 分享接收和上传采用幂等键，断网重试不产生重复回答。
- App 重启后能从 Room 恢复未完成会话。
- 服务端返回成功后才把本地状态改为 `DONE`。
- 上传中超时不能直接判失败，应查询结果确认。

## 9. 截图方案

### 首选：服务端分享页截图

App 只上传分享 URL，服务端打开公开页面并截整页图。

优点：

- 图片尺寸统一；
- 不依赖手机分辨率；
- 能复用现有 `share_shot`；
- 回答正文和信源可与截图一起校验。

### 备选：Android 系统截图分享

用户在 AI App 当前回答页面截屏，通过分享面板把图片发送给采集 App。

App 上传：

```text
prompt_id + platform_code + screenshot
```

### 可选：MediaProjection 悬浮截图

App 启动前台截图服务，用户在 AI 回答页点击悬浮按钮截屏。

实施要求：

- 每次录屏需要用户授权；
- 使用前台服务类型 `mediaProjection`；
- 不后台静默录屏；
- 截图与当前会话绑定后上传。

第一版建议不需要悬浮截图，先使用服务端分享页截图。

## 10. 服务端改造

### 10.1 增加移动端能力配置

`_desktop_platforms()` 扩展为客户端无关的平台配置，并增加：

```json
{
  "android_package": "com.larus.nova",
  "android_deeplink": "",
  "share_hosts": ["doubao.com"],
  "mobile_supported": true
}
```

管理后台的“分配采集设置 → 采集平台配置”增加移动端字段。

### 10.2 新增移动端路由

```text
GET  /api/collect-share/{token}/mobile/config
POST /api/collect-share/{token}/mobile/start
POST /api/collect-share/{token}/mobile/result
POST /api/collect-share/{token}/mobile/screenshot
POST /api/collect-share/{token}/mobile/finish
POST /api/collect-share/{token}/mobile/log
```

可复用现有：

- 批次领取逻辑；
- 设备指纹；
- 分享 URL 校验；
- `share_shot.py`；
- `collector.write_answer`；
- 信源去重；
- 批次完成闸门。

### 10.3 数据字段

`answer_records.surface` 增加：

```text
mobile
```

`raw` 增加：

```json
{
  "client": "android",
  "client_version": "1.0.0",
  "capture_mode": "share_intent",
  "idempotency_key": "uuid"
}
```

## 11. 安全要求

- 分享 token 只在领取时有效，并与设备 ID 绑定。
- token 使用 Android Keystore 加密保存。
- 不在日志中打印 token、分享链接正文或回答内容。
- 不自动读取全系统剪贴板。
- 不自动处理验证码。
- 不默认申请无障碍权限。
- 分享 URL 只允许白名单平台公开路径。
- 服务端校验问题和批次归属，防止跨批次写回答。
- 上传接口限制频率和内容大小。

## 12. 风控与稳定性

- 每个平台一次只保持一个活跃会话。
- 登录、验证码和异常验证必须由真人处理。
- 出现验证码立即停止当前平台，不在后台循环重试。
- 风险冷却由服务端下发，手机本地同步展示。
- 平台分享失败允许用户手动粘贴分享链接。
- 分享链接解析失败不回写“成功”状态。
- 同一 `idempotency_key` 只处理一次。

## 13. 发布方式

第一版作为内部工具，不依赖 Google Play：

- 公司内网下载 APK；
- 使用固定签名证书；
- 通过企业 MDM 或受控链接分发；
- App 内提供版本号和最低支持版本；
- 支持强制升级。

签名密钥必须独立备份，不能提交 Git。

## 14. 开发阶段

### 阶段 0：技术验证，2–4 天

- 逐平台确认 Android 原生 App 的分享格式；
- 确认是否能通过 Share Sheet 收到公开 URL；
- 确认分享 URL 能在无登录浏览器打开；
- 验证 DeepSeek、豆包、千问、Kimi、元宝的移动端链接格式。

### 阶段 1：MVP，约 7–10 个工作日

- 领取任务；
- 问题和平台矩阵；
- 打开原生 App；
- 复制问题；
- 接收分享链接；
- 上传服务端；
- 服务端解析正文、信源和截图；
- 批次状态同步。

### 阶段 2：稳定性，约 5–7 个工作日

- Room 离线队列；
- 幂等重试；
- 进程恢复；
- 分享归属确认；
- 风控冷却；
- 日志和诊断包；
- APK 自动构建与下载页。

### 阶段 3：可选增强

- MediaProjection 悬浮截图；
- 二维码领任务；
- 多设备管理；
- 企业 MDM 配置；
- Appium 设备农场。

## 15. 验收标准

1. 安卓领取批次后，服务端显示的 `device_id`、问题和平台与 App 一致。
2. 在五个平台中至少各成功分享一条公开链接。
3. 分享链接能正确关联到当前 `prompt_id + platform_code`。
4. 服务端能从分享页提取回答、信源和截图。
5. 分享页面不包含上一条回答。
6. 断网后恢复，重试不会产生重复回答。
7. App 重启后能恢复未完成任务。
8. 验证码出现后停止且不自动重试。
9. 批次未完成时不能解锁下一批。
10. token 不出现在日志、截图或崩溃信息中。

## 16. 结论

第一版应做“半自动安卓任务助手”：

- 真人在 AI App 中登录和提问；
- App 接收平台分享链接；
- 服务端完成正文、信源和截图采集。

这条路线开发周期最短，账号风险最低，并可最大限度复用现有批次、分享页解析和截图能力。
