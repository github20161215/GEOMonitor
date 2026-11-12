# Appium 设备农场 Phase 0 现场检查清单

日期：2026-11-11

## 1. 环境准备

- [ ] 一台安卓手机已连接采集主机
- [ ] 已开启开发者选项和 USB 调试
- [ ] USB 调试授权已永久确认
- [ ] `adb devices -l` 能看到唯一 `device`
- [ ] Node.js 20+ 已安装
- [ ] Appium 2 已安装
- [ ] UiAutomator2 Driver 已安装
- [ ] 手机网络稳定
- [ ] USB 供电稳定

命令：

```powershell
adb devices -l
adb shell getprop ro.product.model
adb shell getprop ro.build.version.release
adb shell getprop persist.sys.locale
adb shell getprop persist.sys.timezone
appium -v
appium driver list --installed
```

预期：

```text
设备状态为 device
UiAutomator2 已安装
语言 zh-CN
时区 Asia/Shanghai
```

## 2. 设备标准化

- [ ] 关闭 DeepSeek、豆包、千问、Kimi、元宝自动更新
- [ ] animation scale 全部设为 0
- [ ] 屏幕常亮
- [ ] 固定语言 zh-CN
- [ ] 固定时区 Asia/Shanghai
- [ ] 设备网络出口固定
- [ ] 每个平台使用独立、长期正常使用的账号
- [ ] 不允许多台手机同时登录同一账号
- [ ] Helper App 通知、悬浮窗和后台权限已配置

命令：

```powershell
adb shell settings put global window_animation_scale 0
adb shell settings put global transition_animation_scale 0
adb shell settings put global animator_duration_scale 0
adb shell svc power stayon usb
```

## 3. 每平台 App 信息

对五个平台分别记录：

| 字段 | 填写 |
|---|---|
| 平台 | |
| App 名称 | |
| 包名 | |
| App 版本 | |
| Android 版本 | |
| ROM/厂商 | |
| 登录状态 | |
| 新对话入口 | |
| 输入框定位 | |
| 发送按钮定位 | |
| 停止生成定位 | |
| 回答容器定位 | |
| 回答正文可读性（page_source/无障碍树） | |
| 分享按钮定位 | |
| 复制链接按钮定位 | |

获取包名：

```powershell
adb shell pm list packages | Select-String "doubao|deepseek|qianwen|kimi|tencent"
```

## 4. Appium 单平台冒烟

每个平台执行：

- [ ] 创建 Appium Session
- [ ] 打开目标 App
- [ ] 确认登录态
- [ ] 新建会话
- [ ] 定位输入框并点击
- [ ] Unicode 中文输入成功
- [ ] 读取输入框内容并核对一致
- [ ] 点击发送
- [ ] 检测停止生成控件
- [ ] 判断回答完成
- [ ] 点击分享
- [ ] 点击复制链接
- [ ] 启动 Helper 并确认前台焦点
- [ ] Helper 读取剪贴板成功
- [ ] 服务端收到合法公开 URL

任一步失败，保存：

```text
截图
page_source XML
Appium 步骤日志
App 包名和版本
错误时间
```

## 4.1 剪贴板 canary 与回答指纹（D1/D5 新增）

每个平台必须完成以下检查，否则分享回传和归属校验不成立：

- [ ] Helper 启动后确认 `hasWindowFocus()` 为真
- [ ] Helper 生成随机 nonce 并写入剪贴板，记录 `canary_hash`
- [ ] Appium 点击“复制链接”
- [ ] Helper 再次前台读取剪贴板
- [ ] 剪贴板内容不等于 nonce
- [ ] 提取出合法公开 URL，且平台匹配当前 job
- [ ] `captured_at` 在 job 时间窗内
- [ ] 旧 URL（上一任务）被拒绝
- [ ] 跨平台 URL 被拒绝
- [ ] 复制失败/超时时降级系统 Sharesheet
- [ ] Sharesheet 也失败时进入 `NEEDS_MANUAL_FIX`
- [ ] 回答正文能从 `page_source` 或无障碍树读取
- [ ] 规范化回答正文，生成 `answer_sha256`
- [ ] 生成 8 个等距 20 字 `answer_probe` 和 `answer_chars`
- [ ] 服务端要求 ≥5 个 probe 子串命中、长度差 < 20%
- [ ] 读不到回答正文时进入弱归属（`attribution=weak`），不得当作强归属

记录模板：

```text
canary 写入：PASS / FAIL
剪贴板 hash 变化：PASS / FAIL
旧 URL 拒绝：PASS / FAIL
跨平台 URL 拒绝：PASS / FAIL
Sharesheet 降级：PASS / FAIL / 不适用
回答正文可读：PASS / FAIL
answer_sha256：
answer_chars：
answer_probe 命中数：__ / 8
强归属：PASS / WEAK / FAIL
```

## 5. 验证码与风控记录

- [ ] 记录验证码类型：滑块/选图/语义/短信/其他
- [ ] 记录出现阶段：打开/登录/发送前/等待回答/分享
- [ ] 出现验证码立即停止自动化
- [ ] 不自动拖动滑块
- [ ] 不调用打码服务
- [ ] 由现场人员手动处理后记录持续时间
- [ ] 连续触发则暂停该设备

## 6. 持续跑量门禁

每平台建议执行 50–100 条低风险问题，连续观察 3–5 天。

记录指标：

| 指标 | 结果 |
|---|---:|
| 总任务数 | |
| 成功数 | |
| 失败数 | |
| 验证码命中数 | |
| 验证码率 | |
| 登录失效数 | |
| 限流数 | |
| 账号封禁数 | |
| 平均单条耗时 | |
| 分享链接成功数 | |
| 服务端正文解析成功数 | |
| 服务端截图成功数 | |

门禁：

```text
验证码率 > 5% → G3 FAIL
任何账号封禁 → G3 FAIL
任何账号限流 → G3 FAIL
```

## 7. 结果记录模板

```text
日期：
设备 ID：
手机型号：
Android 版本：
ROM：
采集主机：
Appium 版本：
UiAutomator2 版本：

平台：
App 版本：
登录账号标签：
新对话：PASS / FAIL
输入：PASS / FAIL
中文输入：PASS / FAIL
发送：PASS / FAIL
完成判定：PASS / FAIL
分享：PASS / FAIL
复制链接：PASS / FAIL
Helper 回传：PASS / FAIL
服务端解析：PASS / FAIL
截图：PASS / FAIL
验证码：无 / 有
错误截图：
page_source：
步骤日志：
结论：PASS / FAIL / PENDING
```

## 8. 通过标准

- 五平台均有单次真实成功记录。
- Helper 能在 10 秒内回传合法分享 URL。
- canary 校验通过，旧 URL 和跨平台 URL 会被拒绝。
- 服务端能解析正文、信源和整页截图。
- 回答指纹可生成并通过强归属校验（≥5/8 probe）。
- 强归属校验失败会转人工，不静默入库；弱归属必须标记。
- 每平台持续跑量门禁未被突破。
- 出现验证码、登录失效或限流时自动化能停止。
