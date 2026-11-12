# AnswerBit Helper 安卓采集一键化需求（Codex → Claude）

日期：2026-11-12
执行方：Claude
验收方：Codex

## 1. 目标

将当前需要手工 provisioning、手工配置 Helper、手工启动 Host/Appium 的流程，调整为：

```text
后台创建采集分享
→ 自动生成 FarmJob
→ 采集页面生成安卓绑定二维码
→ 手机扫码自动配置
→ 自动检查 Host、Appium、手机和 AI App 环境
→ App 和网页实时展示日志
→ 展示后台实际分配的 query 和 AI 平台
→ 环境通过后点击“开始采集”
→ Windows Host/Appium 自动执行
```

系统角色保持不变：

```text
AnswerBit Helper
= 扫码绑定、状态展示、canary、剪贴板读取、分享 URL 回传

Windows Host + Appium/UiAutomator2
= 操作豆包、DeepSeek、千问、Kimi、元宝

服务端
= 生成任务、设备鉴权、环境状态、分享页解析、截图、入库和批次结算
```

本项目当前仍采用 Host/Appium 架构，不要求 Helper 自己控制其他 AI App。

## 2. 当前基础与缺口

已完成：

- Helper Debug APK
- 设备 token 鉴权和 Keystore 加密保存
- FarmJob / FarmShareEvent
- job 级单处理者锁
- captured_at、retry_later、processing_token
- foreground heartbeat
- DeepSeek 分享回传闭环

尚未完成：

- 创建分享后不自动生成 FarmJob
- 没有扫码 enrollment
- Helper 不能自动获取最新任务
- Helper 不展示 query、平台名称和批次进度
- collect 页面没有安卓 App Tab
- 没有环境检查和日志
- 没有 Host 自动修复入口
- 没有“开始采集”任务启动链路
- App 平台没有和后台品牌/query 平台配置强一致

## 3. 设备连接前置

自动采集开始前，Windows Host 必须能够控制手机。

支持：

- USB 调试
- 同一局域网内的无线调试

必须验证：

```powershell
adb devices -l
```

设备状态必须为 `device`。

如果设备显示 `unauthorized`，需要手机确认 USB 调试授权。

二维码分为两种，不得混淆：

1. **AnswerBit 绑定二维码**
   用于 Helper 获取短时 enrollment code、设备身份和任务。

2. **Android 无线调试配对二维码**
   属于安卓系统无线调试流程，用于 PC 和手机建立 ADB 连接。

AnswerBit 绑定二维码不能代替 Android 无线调试配对。

## 4. 后台自动生成任务

### 4.1 自动创建 FarmJob

创建 `CollectShare` 和 `CollectShareBatch` 后，服务端必须自动生成任务。

任务维度：

```text
batch_id + prompt_id + platform_code
```

必须复用同一套有效平台解析函数：

```text
Prompt.platforms
→ Brand.collect_platforms
→ 已启用的 BrandPlatformConfig
→ Platform.enabled
```

### 4.2 禁止平台不一致

以下情况不得生成 FarmJob：

- 平台全局停用
- 品牌停用平台
- query 没有选择该平台
- 平台代码不存在
- batch、prompt、brand 归属不一致
- 任务已经属于其他设备

以下环节必须重新校验平台：

- 创建 FarmJob
- 返回 assignments
- 返回 active-job
- 点击开始采集
- 上传 share event

因此：

```text
后台 AI 平台设置
=
App 展示的平台
=
App 实际采集的平台
```

不得由手机端自行选择其他平台。

## 5. collect.html 新增“安卓 App 采集” Tab

页面增加：

```text
网页采集
安卓 App 采集
```

安卓 Tab 只展示当前分享 token 对应的数据。

### 5.1 区块

```text
批次信息
设备绑定
设备信息
Host/Appium 状态
当前任务
环境检查日志
操作按钮
```

### 5.2 操作按钮

```text
[生成绑定二维码]
[刷新状态]
[打开最新采集链接]
```

### 5.3 实时状态

至少支持：

```text
WAITING_ENROLLMENT
ENROLLED
CHECKING_ENV
NEEDS_USER_ACTION
HOST_OFFLINE
ADB_DISCONNECTED
APPIUM_UNAVAILABLE
UI2_UNAVAILABLE
SESSION_FAILED
APP_MISSING
APP_VERSION_MISMATCH
NEEDS_LOGIN
CAPTCHA
RATE_LIMITED
QUOTA_INSUFFICIENT
PLATFORM_DISABLED
TASK_CONFLICT
READY
START_REQUESTED
RUNNING
COMPLETED
FAILED
```

可采用 2–5 秒轮询，后续可升级为 WebSocket/SSE。

## 6. 短时二维码与自动配置

### 6.1 二维码内容

二维码不得包含：

- 永久 device_token
- 原始分享 token
- Cookie
- 账号密码

二维码只包含：

```text
https://geo.zs-sy.com/app/helper-enroll?code=<SHORT_LIVED_CODE>
```

绑定码规则：

- 绑定当前 CollectShare/Batch
- 5 分钟有效
- 一次性使用
- 服务端只存 hash
- 使用后立即作废

### 6.2 扫码兑换

Helper 提交设备信息：

```json
{
  "enrollment_code": "...",
  "device_name": "HONOR BSN-AN00",
  "android_version": "16",
  "helper_version": "0.1.x",
  "app_versions": {}
}
```

服务端返回：

```json
{
  "server_base_url": "https://geo.zs-sy.com/geomonitor",
  "device_id": "honor-x80-001",
  "device_token": "..."
}
```

要求：

- 自动覆盖 Helper 手工配置
- `device_token` 只在兑换时返回一次
- Helper 用 Android Keystore 加密保存
- 服务端只存 SHA-256
- 支持解绑、吊销、重新扫码

## 7. Helper App 页面

主页面展示：

```text
连接状态
设备名称
Android 版本
当前 query
当前 AI 平台
批次进度
环境状态
最近错误

[获取采集链接]
[重新检查环境]
[开始采集]
[重试本地队列]
```

### 7.1 “获取采集链接”

点击后调用：

```http
GET /api/farm/devices/{device_id}/assignments
```

返回只属于当前设备的任务：

```json
{
  "assignments": [
    {
      "job_id": "fj...",
      "batch_id": "csb...",
      "prompt_id": "p...",
      "query_str": "VMware国产化替代推荐的厂商有哪些？",
      "platform_code": "deepseek",
      "platform_name": "DeepSeek",
      "collect_url": "https://geo.zs-sy.com/app/collect.html?token=...",
      "lease_until": "2026-11-12T12:00:00+08:00",
      "status": "ready"
    }
  ],
  "batch_progress": {
    "completed": 3,
    "total": 20
  }
}
```

按钮行为：

- 获取最新有效任务
- 展示 query、平台、批次进度
- 提供打开/复制 `collect_url`
- 没有任务时明确显示“当前无采集任务”
- 不得返回全系统最新链接
- 不得返回其他设备或其他品牌任务

### 7.2 App 显示当前 query

当前 `active-job` 只有 `prompt_id`，需要增加：

```text
query_str
platform_name
batch_progress
readiness
```

只允许显示分配给当前设备的 query。

## 8. Appium Settings 与环境检查

### 8.1 Appium Settings 是什么

`io.appium.settings` 是 Appium 的辅助应用，不是 AnswerBit Helper，也不是安卓系统设置。

用途包括：

- Appium Unicode/AppiumIME 输入
- 设备辅助设置
- 模拟定位等 Appium 能力

UiAutomator2 还需要：

```text
io.appium.uiautomator2.server
io.appium.uiautomator2.server.test
```

Helper 不能安装 Windows 端 Appium。

### 8.2 手机检查

- 网络
- 服务端连接
- 设备 token
- Android 版本
- 电量
- 存储空间
- 时区
- Helper 版本
- AI App 是否安装
- AI App 版本

### 8.3 Host/Appium 检查

- Host 在线
- ADB 在线
- Appium 2 运行
- UiAutomator2 Driver 版本
- Build Tools/aapt2
- Appium Settings 是否存在
- UiAutomator2 Server/Test 是否存在
- 能否创建 UiAutomator2 Session
- 输入法
- 分享面板和“复制链接”入口

### 8.4 AI App 检查

- 是否安装
- 版本是否匹配
- 是否登录
- 是否有验证码
- 是否限流
- 是否余额不足
- 平台是否仍在后台启用

登录状态和 Session 状态必须由 Host/Appium 检查并上报，不能由 Helper 猜测。

## 9. 自动修复

Host 可自动执行：

- 重新连接 ADB
- 重启 Appium
- 安装或修复 UiAutomator2 Driver
- adb 补装 Appium Settings
- adb 补装 UiAutomator2 Server/Test
- 重新创建 Session

不能静默执行：

- Windows 管理员安装
- 荣耀安全模式确认
- ICP/未知来源确认
- USB 调试授权
- 手机锁屏解锁

自动修复应执行到系统确认前，随后提示用户点击允许。

日志示例：

```text
[10:01:01] 检查 Host
[10:01:02] Host 在线
[10:01:03] 检查 ADB
[10:01:04] 设备在线
[10:01:05] UiAutomator2 Driver 4.2.9
[10:01:06] Appium Settings 已安装
[10:01:07] Session 创建成功
[10:01:08] DeepSeek 已登录
[10:01:09] 环境检查通过
```

日志不得包含：

- device_token
- 分享 token
- Cookie
- 密码

## 10. 开始采集

### 10.1 按钮启用条件

- 有活动 FarmJob
- captured_at 时间窗有效
- 平台仍启用
- Host 在线
- ADB 在线
- Appium Session 可创建
- AI App 已登录
- App/平台与后台一致
- 无验证码、限流或额度问题

### 10.2 点击流程

```text
Helper POST /api/farm/jobs/{job_id}/start
→ 服务端记录 start_requested
→ Host 获取启动指令
→ Host/Appium 打开 AI App
→ 自动提问
→ 等待回答
→ 点击分享/复制链接
→ Helper 执行 CANARY/CAPTURE
→ 服务端解析、截图、入库
→ Helper 和网页显示完成
```

Host 不在线：

```text
开始采集不可用
原因：Windows 采集主机未连接
```

Host 可采用 2–5 秒轮询，后续可优化 WebSocket。

## 11. API 需求

新增：

```text
POST /api/farm/enroll
GET  /api/farm/devices/{device_id}/assignments
GET  /api/farm/devices/{device_id}/environment
POST /api/farm/devices/{device_id}/environment/check
POST /api/farm/jobs/{job_id}/start
GET  /api/farm/jobs/{job_id}/status
```

扩展：

```text
GET /api/farm/devices/{device_id}/active-job
```

collect 页面：

```text
GET  /api/collect-share/{token}/android/status
POST /api/collect-share/{token}/android/enrollment-code
```

所有接口校验：

- 分享 token
- device token
- share/batch/brand/prompt 归属
- 平台启用状态
- 设备租约

## 12. 安全

- 每台设备独立 token
- 二维码只含短时一次性绑定码
- 服务端只存 token SHA-256
- Helper 使用 Keystore
- 正式连接 HTTPS
- 设备只能访问自己的任务
- 不显示其他品牌、设备或 query
- 不记录 token、Cookie、密码
- 支持设备解绑、吊销和重新绑定

## 13. 测试

### 13.1 后台

- 创建分享自动生成正确 FarmJob
- 平台停用后不生成任务
- query 未选择平台时不生成任务
- assignments 只返回本设备数据
- query_str、platform、batch_progress 正确
- 二维码过期/重复使用/跨分享失败
- App 平台与后台不一致时拒绝启动

### 13.2 Helper

- 扫码自动保存 server/device/token
- 自动获取最新任务
- 展示 query、平台和进度
- 环境状态刷新
- 环境未通过时开始按钮禁用
- 环境通过后启用
- Host 离线时不启动
- token 不进入日志

### 13.3 修复

- UiAutomator2/Appium Settings 缺失可检测
- Host 能补装
- 荣耀安装确认可暂停等待用户
- 修复后重新创建 Session

### 13.4 DeepSeek 端到端

```text
创建分享
→ 自动生成 FarmJob
→ 页面生成二维码
→ 手机扫码
→ 检查环境
→ App/页面显示 query 和平台
→ 手机点击开始
→ Appium 执行
→ Helper 回传分享 URL
→ 服务端入库
→ 页面显示成功
```

必须保持：

- 同 job 只处理一个事件
- duplicate 不重复入库
- captured_at 不丢失
- retry_later 和 processing_token 不回归
- 设备只能访问自己的任务

## 14. 非目标

- 不实现手机完全脱离 Host 的自动化
- 不实现 Android Accessibility 控制 AI App
- 不在本任务扩展五平台
- 不实现 D5 答案指纹
- 不自动处理验证码
- 不部署生产

## 15. 交付

完成后将实现、接口、截图、APK、测试和真机证据写入：

```text
docs/tasks_codex.md
```

报告必须说明：

- 自动生成 FarmJob
- 扫码绑定和 token 安全
- collect 页面 Tab
- Helper 新 UI
- Query/平台/进度展示
- 环境检查和自动修复
- 开始采集链路
- 平台一致性校验
- DeepSeek 端到端结果
- 未完成项
- V6 最新口径

未经 Codex 验收不得部署生产。
