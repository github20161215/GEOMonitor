# AnswerBit Helper 0.2.1 UI 精简交付报告

日期：2026-11-12
执行方：Claude
验收方：Codex
分支：`geosystba`

## 0. 结论

扫码绑定已经取代旧的手工配置流程，主界面“连接配置”卡片（服务器地址 / 设备 ID / 设备令牌 / 保存配置 / 测试连接）确认无用途，已从 UI 和代码中删除。

配置仍由扫码绑定的 `POST /api/farm/enroll` 写入本机 Keystore/SharedPreferences，任务展示、环境检查、开始采集、分享回传逻辑不变。

版本：**0.2.0 → 0.2.1（versionCode 2 → 3）**。

## 1. 删除内容

```text
android/helper/app/src/main/res/layout/activity_main.xml
  - 删除整个 Connection card（serverInput/deviceInput/tokenInput/saveButton/testButton）

android/helper/app/src/main/java/com/answerbit/helper/MainActivity.kt
  - 删除 serverInput/deviceInput/tokenInput 字段与 findViewById
  - 删除 saveButton/testButton 点击监听
  - 删除 saveConfig() / loadConfigToUi() / testConnection()
  - 删除 enrollment 成功后的 loadConfigToUi() 调用

android/helper/app/src/main/res/values/strings.xml
  - 删除 section_connection / section_connection_desc / label_server / hint_server /
    label_device / hint_device / label_token / hint_token / token_hint /
    action_save / action_test

android/helper/app/src/main/java/com/answerbit/helper/HelperConfig.kt
  - 删除已无调用的 maskedToken()

android/helper/README.md
  - 删除“手工配置（兼容旧流程）”和 URL 拼接规则，改为“配置只通过扫码绑定写入”
```

## 2. 保留内容

- 扫码绑定：`answerbit://enroll?code=...&server=...` → `POST /api/farm/enroll`；
- 设备 token 仍只存 Keystore 加密后的 SharedPreferences；
- `HelperConfig` / `HelperApi` 的 server/device/token 读取逻辑不变；
- 当前采集任务卡、批次进度、环境状态、开始采集；
- 分享回传、CANARY/CAPTURE、ACTION_SEND、失败队列与重试；
- Debug 构建允许 `http://`（仅本机 adb reverse），Release 保持 HTTPS-only。

## 3. 构建

```text
APK：android/helper/app/build/outputs/apk/debug/app-debug.apk
SIZE=888157
SHA256=2070cf4ea17f33520204eccbe4d9e05ecc84bf71d1751eb19b2d98abd9b82504
versionCode=3
versionName=0.2.1
targetSdk=35
```

构建/单测：

```text
android/helper/gradlew testDebugUnitTest assembleDebug
BUILD SUCCESSFUL in 1m 7s
```

## 4. 真机验证

设备：HONOR BSN-AN00 / Android 16，USB ADB（serial 已脱敏）。

- 覆盖安装 0.2.1 成功，`dumpsys package` 确认 `versionCode=3 / versionName=0.2.1`；
- 覆盖安装后原有绑定配置保留，Helper 仍显示 `批次进度：1 / 1`、`环境：READY`；
- 主界面确认：“连接配置”卡片消失，“当前采集任务”卡片直接位于顶部；
- 真机截图：`backend/data/e2e_helper_new.png`；
- 测试结束已恢复荣耀“安全模式=已开启”，测试安装已取消。

本轮只改 Helper UI/配置入口，未改服务端、Host Agent、数据库和采集协议；此前已验证的 DeepSeek 一键 E2E 链路不受影响。

## 5. 影响与限制

1. 不再提供手工填写 server/device/token 的入口；绑定丢失或换服务端时重新生成二维码绑定。
2. 覆盖安装（同一签名）不会丢配置；卸载重装会丢本机绑定，需要重新扫码。
3. Release 仍保持 HTTPS-only；Debug 的 `http://` 仅用于 adb reverse 联调。
4. 未迁移生产数据库、未上传 APK、未部署生产。

## 6. 修改文件

```text
android/helper/app/src/main/res/layout/activity_main.xml
android/helper/app/src/main/java/com/answerbit/helper/MainActivity.kt
android/helper/app/src/main/java/com/answerbit/helper/HelperConfig.kt
android/helper/app/src/main/res/values/strings.xml
android/helper/app/build.gradle.kts
android/helper/README.md
docs/tasks_codex.md
```

## 7. 提交状态

本次按 Codex 返工要求提交到 `geosystba`：

```text
commit  1cf0a0c
message feat: finalize Helper 0.2.1 and Android farm host agent
```

提交包含正式源码与本报告；`android/helper/README.md` 已在工作区更新，但该文件被 `geosystba` 分支的 `.gitignore` 排除（提交 `6d669c6` 的策略），未纳入提交。联调辅助脚本保留在工作区，不纳入正式提交。

提交后重新构建：

```text
./android/helper/gradlew -p android/helper testDebugUnitTest assembleDebug
BUILD SUCCESSFUL in 22s
versionCode=3 / versionName=0.2.1
SIZE=888157
SHA256=2070cf4ea17f33520204eccbe4d9e05ecc84bf71d1751eb19b2d98abd9b82504
```

未部署生产、未上传安装包。

## 8. Codex 返工执行结果（2026-11-12 17:26）

### 8.1 README 口径

已删除 `android/helper/README.md` 中与现方案矛盾的：

```text
绑定后也可在应用内手工修改配置（下方旧流程保留）。
```

统一为：

```text
配置只通过扫码绑定写入，界面不再提供手工填写 server/device/token 的入口。
绑定后如需更换服务端，重新生成二维码绑定。
```

未保留“旧流程保留”描述，也未保留死代码。

### 8.2 版本与哈希统一

```text
versionCode=3
versionName=0.2.1
HELPER_VERSION=0.2.1
SIZE=888157
SHA256=2070cf4ea17f33520204eccbe4d9e05ecc84bf71d1751eb19b2d98abd9b82504
```

干净构建：

```text
android/helper/gradlew clean testDebugUnitTest assembleDebug
BUILD SUCCESSFUL in 49s
```

`aapt2 dump badging`：

```text
versionCode='3'
versionName='0.2.1'
```

### 8.3 0.2.1 真机读取验证

0.2.0 的 DeepSeek E2E 仅作为历史证据；本轮 0.2.1 真机验证了安装、启动、读取 assignments/环境状态：

```text
设备            HONOR BSN-AN00 / Android 16 / USB ADB
安装版本        versionCode=3 / versionName=0.2.1
Helper 前台轮询  online=true
服务端状态      COMPLETED
批次进度        1 / 1
设备环境        READY
last_seen       2026-11-12T17:26:42+08:00
截图            backend/data/e2e_helper_new.png
```

测试结束已恢复荣耀“安全模式=已开启”。

### 8.4 工作区无关删除恢复

以下已跟踪文档已按 HEAD 恢复，未授权删除不会进入本次交付：

```text
docs/backlog/claude_滑动风控验收.md
docs/backlog/千问信源问题.md
```

### 8.5 提交范围

正式提交：

```text
android/helper/app/build.gradle.kts
android/helper/app/src/main/java/com/answerbit/helper/HelperConfig.kt
android/helper/app/src/main/java/com/answerbit/helper/MainActivity.kt
android/helper/app/src/main/res/layout/activity_main.xml
android/helper/app/src/main/res/values/strings.xml
backend/app/main.py
backend/app/migrate.py
scripts/farm_host_agent.py
docs/tasks_codex.md
```

`android/helper/README.md` 已更新版本/哈希和扫码唯一入口说明，但被 `geosystba` 的 `.gitignore` 排除，未纳入提交。

保留在工作区、不纳入正式提交：

```text
scripts/e2e_appium_check.py
scripts/e2e_type_check.py
scripts/e2e_send_deepseek.py
scripts/e2e_host_debug.py
backend/scripts/seed_farm_e2e.py
backend/scripts/e2e_capture_proxy.py
```

以上均为本地联调辅助脚本，不含 token、Cookie、账号密码；正式 Host Agent 为 `scripts/farm_host_agent.py`。

## 9. 验收边界 / 风险

- 当前仅对 DeepSeek 做了真机端到端验证；豆包、千问、Kimi、元宝未做原生 App 真机校准。
- DeepSeek 的分享/复制坐标绑定 HONOR BSN-AN00（1280×2788）；换分辨率、系统字体或 App 版本后需重新标定。
- 无线 ADB 在 Honor 上会因息屏/IP 切换断开；正式采集建议 USB ADB。
- APK 仍为 debug 签名，未做正式分发签名。
- 千问真实验证码不专门制造，留待后续真实采集自然触发，不作为本轮阻塞项。
- 未迁移生产数据库、未上传 APK、未部署生产。

## 10. 协作边界（用户明确要求）

`docs/backlog/` 是用户记录排队需求的地方。Claude 和 Codex 都不要：

- 删除、清空、移动其中的文件；
- 改写其中的需求内容；
- 把其中的删除/修改自动当作本轮交付的阻塞项或修复项。

除非用户在当轮明确点名某个 backlog 文件。此前第 5 节涉及的
`claude_滑动风控验收.md`、`千问信源问题.md` 已按 Codex 要求恢复；
后续不再由 Claude 主动清理 backlog。

协作通道保持分开：

```text
docs/tasks_claude.md      Codex → Claude 的需求/返工
docs/tasks_codex.md       Claude → Codex 的交付反馈
docs/backlog/             用户排队的原始需求，Claude/Codex 不改
```
