# AnswerBit Appium 多设备采集系统技术方案

日期：2026-11-11

## 1. 目标

建设一套公司内部使用的安卓多设备采集系统：

- 服务端统一分配问题、平台和采集批次。
- 多台安卓手机通过 ADB 连接到采集主机。
- Appium + UiAutomator2 自动打开 AI 平台 App、输入问题、发送并等待回答。
- 自动点击平台分享入口。
- Android Helper App 接收公开分享链接并回传服务端。
- 服务端负责公开页解析、回答入库、信源提取和整页截图。
- 支持设备心跳、任务锁、超时、失败重试和跨设备重新分配。

该方案面向内部固定设备和专用账号，不是普通用户手机安装后即可全自动运行的消费者 App。

## 2. 与半自动安卓 App 的区别

### 半自动 Android App

- 用户自己打开 AI App。
- 用户自己输入和发送问题。
- Helper 只负责接收分享链接。
- 风险低，但需要人操作。

### Appium 设备农场

- 服务器调度问题和手机。
- Appium 自动打开、输入、发送、等待回答和点击分享。
- 手机仍保留真人登录态。
- 登录失效、验证码、额度异常等转人工。
- 自动化程度高，但需要固定设备、账号和运维。

## 3. 总体架构

```text
                        ┌────────────────────────┐
                        │ AnswerBit Web 管理后台  │
                        │ 批次、设备、任务、规则  │
                        └───────────┬────────────┘
                                    │ HTTPS
                        ┌───────────▼────────────┐
                        │ Farm Orchestrator API  │
                        │ 调度、租约、状态、重试  │
                        └───────┬────────┬───────┘
                                │        │
                 任务领取/回传   │        │ 分享 URL / 截图
                                │        │
        ┌───────────────────────▼─┐   ┌──▼────────────────────┐
        │ Collector Host Agent    │   │ AnswerBit Helper App  │
        │ Appium / ADB / 设备管理 │   │ 接收 Android 分享      │
        └──────┬───────┬──────────┘   └──┬────────────────────┘
               │ ADB   │ ADB               │ HTTPS
        ┌──────▼──┐ ┌──▼──────┐      ┌────▼────────────────┐
        │ Phone A │ │ Phone B │ ...  │ AnswerBit 服务端     │
        │ AI Apps │ │ AI Apps │      │ 解析、截图、入库      │
        └─────────┘ └─────────┘      └─────────────────────┘
```

## 4. 系统组成

### 4.1 Web 管理后台

新增“设备采集”管理页：

- 设备列表、在线状态、系统版本、型号。
- 已登录平台和账号标签。
- 当前任务、最近成功/失败、风险冷却。
- 一键暂停、恢复、释放设备。
- 手动试采单条问题。
- 查看 Appium 日志、步骤日志、错误截图。
- 平台自动化规则和版本适配状态。

### 4.2 Farm Orchestrator API

负责：

- 设备注册和心跳。
- 平台能力匹配。
- 分配任务并加租约锁。
- Appium Session 生命周期。
- 超时检测、失败重试和重新分配。
- 接收 Helper App 的分享链接。
- 对接现有分配采集批次和回答入库。

### 4.3 Collector Host Agent

每台采集主机运行一个 Agent：

- 管理 USB 连接的安卓设备。
- 启动 Appium 2 Server 和 UiAutomator2 Driver。
- 为每台设备创建独立 Session。
- 执行任务状态机。
- 上传步骤日志和错误截图。
- 与 Orchestrator 保持心跳。

一台主机建议先连接 4–8 台手机，根据 CPU、USB 带宽和平台并发情况扩容。

### 4.4 Android Helper App

Helper 不是完整采集 App，只负责设备端辅助：

- 注册为系统分享目标。
- 接收 `ACTION_SEND` 的文本 URL 和图片。
- 将分享事件可靠上传服务端。
- 提供设备状态心跳。
- 支持前台打开后读取剪贴板，作为“复制链接”兜底。
- 显示当前采集任务和设备 ID，方便现场排查。

Helper 建议使用设备绑定令牌，不直接保存批次分享 token。

### 4.5 现有 AnswerBit 服务端

复用现有能力：

- 分配采集批次与问题状态。
- `shared/share_url.py` 公开链接规则。
- `backend/app/share_shot.py` 公开页正文、信源和整页截图。
- `collector.write_answer()` 回答和信源入库。
- AI 判定和指标重算。
- MCP 分享链接采集模式。

## 5. 设备与账号模型

每台物理设备需要独立分配：

- 专用平台账号。
- 固定网络出口或独立 SIM/Wi-Fi 出口。
- 固定时区和语言。
- 持久登录态。
- 每日任务额度。

建议字段：

```text
device_id
adb_serial
model
android_version
helper_version
network_group
timezone
platform_accounts
enabled_platforms
daily_quota
status
last_seen
```

设备状态：

```text
OFFLINE
IDLE
BUSY
NEEDS_LOGIN
RISK_COOLDOWN
ERROR
DISABLED
```

不要多台手机共用一个平台账号。不要把同一个账号同时登录到多台手机。

## 6. 任务状态机

```text
PENDING
  → RESERVED
  → RUNNING
  → SHARE_RECEIVED
  → VERIFYING
  → SUCCESS

失败分支：
  → RETRYABLE
  → NEEDS_LOGIN
  → RISK_COOLDOWN
  → NEEDS_MANUAL_FIX
  → FAILED
```

任务必须有租约：

```text
lease_owner_device
lease_until
heartbeat_at
attempt_count
idempotency_key
```

设备失联超过 30–60 秒，服务端释放租约，任务可派给其他设备。

## 7. 端到端采集流程

### 7.1 创建批次

管理员在现有“分配采集”中创建批次和分享 token。

Farm 系统引用该批次，不另建一套问题来源。

### 7.2 调度任务

Orchestrator 按以下条件选设备：

- 设备在线且空闲。
- 已登录目标平台。
- 平台已启用。
- 当前无风险冷却。
- 未超过每日额度。
- 网络分组和时间匹配。

### 7.3 Appium 自动操作

Collector Host 执行：

1. 启动目标 AI App。
2. 创建新对话。
3. 检查登录态。
4. 检查验证码和额度提示。
5. 定位输入框。
6. 输入问题。
7. 点击发送。
8. 等待回答完成。
9. 点击分享按钮。
10. 在 Android Sharesheet 中选择 AnswerBit Helper。

### 7.4 接收分享链接

Helper App 从：

```text
Intent.EXTRA_TEXT
```

解析公开 URL。

上传：

```json
{
  "device_id": "farm-device-001",
  "farm_job_id": "job-...",
  "share_url": "https://www.doubao.com/thread/...",
  "captured_at": "2026-11-11T10:00:00+08:00",
  "source": "share_sheet",
  "idempotency_key": "uuid"
}
```

### 7.5 服务端处理

服务端：

1. 校验设备、任务、租约和平台。
2. 校验公开链接路径和域名。
3. 打开公开分享页。
4. 提取回答正文、标题和信源。
5. 生成分享页整页截图。
6. 写入 `answer_records` 和 `citations`。
7. 更新批次渠道状态。
8. 通知 Collector Host 任务成功。

## 8. Appium 输入问题

### 8.1 输入策略

优先：

```text
定位输入框
→ 点击并确认焦点
→ UiAutomator2 setValue / clear
→ Unicode IME 输入
→ 校验输入框内容
→ 点击发送按钮
```

中文输入不依赖：

```text
adb shell input text
```

如果 UiAutomator2 的 Unicode IME 不稳定，可继续安装 ADBKeyboard，由 Appium 触发广播输入。Appium 仍负责控件定位、焦点校验和发送。

### 8.2 输入后校验

发送前必须确认：

- 输入框中的文字与问题一致；
- 发送按钮可见且启用；
- 页面没有验证码；
- 平台没有额度不足提示。

校验失败不点击发送。

## 9. 回答完成判定

不建议仅固定等待。

建议组合判定：

1. 点击发送后出现“停止生成”控件。
2. “停止生成”消失。
3. 分享/复制工具栏出现。
4. 回答正文区域文本连续两次采样稳定。
5. 设置平台级最大等待时间。

平台规则独立配置，例如：

```yaml
doubao:
  max_wait_seconds: 180
  stop_selector:
    content_desc: "停止生成"
  answer_selector:
    resource_id: "..."
  share_selector:
    content_desc: "分享"
```

## 10. 分享链接获取策略

按优先级：

1. Appium 点击平台分享按钮。
2. Sharesheet 中选择 AnswerBit Helper。
3. Helper 直接从分享 Intent 读取 URL。

兜底：

1. Appium 点击“复制链接”。
2. Appium 前台启动 Helper。
3. Helper 在用户授权条件下读取剪贴板。
4. 解析公开 URL。

再兜底：

```text
NEEDS_MANUAL_FIX
```

系统通知现场人员手动处理，不无限重试。

## 11. 平台规则管理

每个平台需要一份自动化规则：

```json
{
  "platform_code": "doubao",
  "app_package": "com.larus.nova",
  "app_version_range": ">=x.y",
  "new_chat": {},
  "input": {},
  "send": {},
  "login_check": {},
  "captcha_check": {},
  "quota_check": {},
  "answer_wait": {},
  "share": {},
  "share_sheet_helper_text": "AnswerBit Helper",
  "timeout": 180
}
```

选择器优先级：

```text
resource-id
→ accessibility id
→ content-desc
→ 文本
→ 相对布局
→ 坐标（仅最后兜底）
```

坐标规则必须绑定屏幕分辨率和 App 版本。

## 12. 服务端接口建议

### 设备管理

```text
POST /api/farm/devices/register
POST /api/farm/devices/{id}/heartbeat
GET  /api/admin/farm/devices
POST /api/admin/farm/devices/{id}/pause
POST /api/admin/farm/devices/{id}/resume
POST /api/admin/farm/devices/{id}/release
```

### 任务调度

```text
POST /api/farm/jobs/reserve
POST /api/farm/jobs/{id}/start
POST /api/farm/jobs/{id}/state
POST /api/farm/jobs/{id}/fail
POST /api/farm/jobs/{id}/complete
```

### Helper 回传

```text
POST /api/farm/share-events
POST /api/farm/screenshots
POST /api/farm/devices/{id}/helper-heartbeat
```

### 后台查询

```text
GET /api/admin/farm/jobs
GET /api/admin/farm/devices
GET /api/admin/farm/errors
GET /api/admin/farm/logs
```

## 13. 数据表建议

```text
farm_devices
  id, adb_serial, name, model, android_version, helper_version,
  network_group, enabled_platforms, status, last_seen, remark

farm_jobs
  id, batch_id, prompt_id, platform_code, device_id,
  state, lease_until, attempt_count, idempotency_key,
  answer_id, error_code, error_message, created_at, finished_at

farm_sessions
  id, job_id, appium_session_id, run_id, app_version,
  started_at, finished_at, result

farm_share_events
  id, device_id, job_id, share_url, source, status,
  idempotency_key, created_at, processed_at

farm_device_events
  id, device_id, event_type, detail, created_at
```

也可以使用 Redis 承担租约锁和心跳，MySQL 保存最终任务记录。

## 14. 多设备调度

### 14.1 设备亲和

任务只分配给：

- 支持目标平台；
- 已登录目标账号；
- 当前平台无冷却；
- 满足网络和配额条件的设备。

### 14.2 防重复

- 每条任务同时只能有一个设备持有租约。
- Helper 分享事件带 `farm_job_id + idempotency_key`。
- 服务端以幂等键去重。
- 设备失联后先终止旧 Appium Session，再重新分配。

### 14.3 失败重分配

```text
Appium 异常 / 设备掉线 / 超时
→ 记录失败步骤
→ 释放租约
→ 清理 Appium Session
→ 检查设备状态
→ 重新排队或换设备
```

登录失效和验证码不换设备盲目重试，应进入人工处理。

## 15. 风控与节奏

- 每台设备同一时间只运行一个 Appium Session。
- 单设备单平台设置每日上限。
- 仅在合理时间段执行。
- 任务间保留随机停顿。
- 每 15–25 条插入长休息。
- 网络出口和设备账号稳定，不要频繁切换。
- 出现验证码立即停下。
- 连续风险命中则暂停设备。
- 不自动处理验证码，不绕过平台安全验证。

## 16. 分享页解析与截图

Appium 不负责解析回答正文，避免依赖手机 UI。

Helper 收到分享 URL 后，服务端：

- 检查 URL 是否为公开分享地址；
- 拒绝 `/chat/` 等私有路径；
- 无登录打开分享页；
- 提取正文与信源；
- 校验正文属于当前问题；
- 保存整页截图；
- 写回答记录。

这样可以和桌面、MCP 采集共用同一入库规则。

## 17. 安全要求

- ADB 仅监听采集主机私有网络，不直接暴露公网。
- Wi-Fi ADB 使用专用 VPN 或隔离 VLAN。
- 设备必须由管理员授权和登记。
- Helper 使用设备级令牌，不保存用户密码。
- 服务端记录设备、任务和操作审计日志。
- Appium 日志禁止输出问题之外的账号敏感信息。
- 手机屏幕锁、USB 调试授权和账号登录由现场人员维护。
- 截图和回答数据按现有权限模型保存。

## 18. 部署方式

### 采集主机

建议 Linux 或 Windows 主机：

```text
ADB
Python 3.10+
Appium 2
UiAutomator2 Driver
Collector Host Agent
USB Hub
```

Agent 使用 systemd/Windows Service 常驻。

### 服务端

Orchestrator 与现有 API 同机部署，使用数据库和 Redis。

### Helper App

- 独立签名 APK；
- 开机自启可选；
- 由设备农场统一安装；
- 通过二维码或设备注册码绑定 `device_id`。

## 19. 开发阶段

### 阶段 0：单设备技术验证，3–5 天

- 一台手机。
- 一个平台。
- Appium 自动输入问题。
- 自动点击分享并收到 Helper 事件。
- 服务端抓到正文和截图。

### 阶段 1：单设备五平台，7–10 个工作日

- 五个平台选择器和完成判定。
- 登录、验证码、额度检测。
- Helper 分享回传。
- 批次状态更新。

### 阶段 2：多设备调度，10–15 个工作日

- Host Agent。
- 设备注册和心跳。
- 任务租约和重新分配。
- 多 Session 管理。
- 管理页面和日志。

### 阶段 3：稳定性与扩容，5–10 个工作日

- 失败诊断。
- 平台版本适配。
- 配额和风险冷却。
- 压测、断网、掉设备恢复。

本方案首版预计 4–6 周，实际取决于平台 App 版本稳定性和现场设备数量。

## 20. 验收标准

1. 服务端可自动选择符合条件的空闲手机。
2. Appium 能打开 AI App、输入中文问题并发送。
3. 发送前能确认输入内容和登录状态。
4. 回答完成后能自动点击分享。
5. Helper 能在 10 秒内回传分享 URL。
6. 服务端能提取正文、信源和整页截图。
7. 分享 URL 属于当前问题，不串上一条回答。
8. 验证码、登录失效、额度不足会停止并通知人工。
9. 手机断开后任务不会丢失，可重新分配。
10. 同一任务不会被两台手机重复入库。
11. 管理后台能查看设备、任务、步骤、错误和截图。
12. 单台设备异常不影响其他设备继续运行。

## 21. 结论

正式多设备方案应采用：

```text
Appium/UiAutomator2 负责设备 UI 操作
Helper App 负责接收并回传分享链接
Orchestrator 负责任务分配、租约和重试
AnswerBit 服务端负责公开页解析、截图和入库
```

这套架构适合公司内部固定设备农场，不建议作为普通用户版安卓 App 发布。
