# AnswerBit 验证码/滑块人工接管方案与验收要求

日期：2026-11-11
执行方：Claude
验收方：Codex

## 1. 目标

采集过程中检测到验证码、滑块或其他平台安全验证时：

1. 立即暂停当前自动化任务。
2. 不自动破解、拖动或识别验证码。
3. 保留当前浏览器、平台页面、登录态和采集上下文。
4. 明确提示真人接管。
5. 用户完成验证后，从当前问题继续采集。
6. 用户未处理或反复触发时，按风控策略冷却或暂停平台。

核心原则：

```text
检测到验证码 → 暂停 → 报警 → 真人验证 → 校验通过 → 继续当前问题
```

## 2. 独立状态

新增状态：

```text
NEEDS_VERIFICATION
```

该状态不是普通 `failed`，也不是 `risk_cooldown`。

状态至少包含：

```json
{
  "status": "needs_verification",
  "verification_platform": "qwen",
  "verification_platform_name": "千问",
  "verification_prompt_id": "...",
  "verification_query": "VMware国产化替代推荐的厂商有哪些？",
  "verification_type": "slider",
  "verification_reason": "检测到可见的滑块验证",
  "verification_phase": "waiting_answer",
  "verification_started_at": "2026-11-11T09:37:59+08:00",
  "verification_deadline_at": "2026-11-11T09:42:59+08:00",
  "verification_remaining_secs": 300,
  "verification_screenshot": "",
  "verification_attempt": 1
}
```

必须保留：

- 平台代码和名称；
- 当前 `prompt_id`；
- 当前问题；
- 当前批次；
- 当前文件或 run_id；
- 浏览器窗口和登录态；
- 验证码截图；
- 检测时间；
- 处理倒计时；
- 验证码出现时处于哪个阶段。

## 3. 验证码出现阶段

`verification_phase` 至少区分：

```text
before_send
after_send_before_answer
waiting_answer
before_share
sharing
```

验证通过后的恢复点必须与出现阶段一致：

| 出现阶段 | 验证通过后 |
|---|---|
| 发送前 | 重新校验输入内容后发送一次 |
| 已发送、等待回答 | 不重复发送，继续等待当前回答 |
| 回答完成、分享前 | 继续点击分享 |
| 分享过程中 | 重新执行分享链接获取 |

禁止验证通过后直接跳到下一条问题。

## 4. 检测到验证码后的行为

立即：

1. 停止自动输入、点击、翻页和分享操作。
2. 不关闭浏览器。
3. 不销毁 Playwright 页面和登录上下文。
4. 不重新创建采集器。
5. 不发送下一条问题。
6. 不解锁下一批。
7. 当前问题继续保持打勾和未完成状态。

只允许：

- 检测可见验证码；
- 截图保存现场；
- 提升浏览器到前台；
- 提示用户；
- 等待用户完成验证或主动暂停。

严禁：

- 自动拖动滑块；
- 自动选择验证码图片；
- 调用验证码识别或第三方打码；
- 静默重试发送问题；
- 在验证码仍存在时按普通网络错误重试。

## 5. 桌面小组件提示

顶部状态：

```text
⚠ 等待人工验证 · 千问
```

固定提示卡：

```text
千问需要人工验证

检测到滑块/验证码，采集已暂停。
请在打开的千问浏览器窗口完成验证。

当前问题：VMware国产化替代推荐的厂商有哪些？
开始时间：09:37:59
剩余处理时间：04:58

[打开验证窗口]
[我已验证完成]
[暂停该平台]
```

提示卡要求：

- 显示验证码截图或“打开验证窗口”；
- 显示平台、问题、开始时间和倒计时；
- “我已验证完成”按钮在验证码仍存在时也可以点击，由系统重新检测；
- “暂停该平台”立即保留未完成状态并停止等待；
- 不允许显示“自动过码中”。

## 6. Windows 提示

检测到验证码时：

1. 将验证码浏览器窗口置于前台；
2. 桌面小组件置顶并闪烁；
3. Windows 任务栏闪烁；
4. 播放一次短提示音；
5. 发送 Windows 系统通知。

通知：

```text
AnswerBit 需要人工验证
千问触发了滑块验证，采集已暂停。
请打开采集浏览器完成验证。
```

点击通知后回到桌面小组件。

通知失败不得影响：

- 暂停状态；
- 浏览器保持；
- 倒计时；
- 当前问题锁。

## 7. “打开验证窗口”

点击后：

1. 激活当前采集浏览器窗口；
2. 不新建浏览器；
3. 不重新登录；
4. 不清空 profile；
5. 允许用户查看并手动完成验证码。

如果浏览器窗口已经被系统关闭：

- 显示“验证窗口已关闭”；
- 保留 `NEEDS_VERIFICATION` 记录；
- 不自动重新发送问题；
- 允许用户重新打开该平台的登录/采集窗口，或暂停平台。

## 8. “我已验证完成”

点击后执行一次完整检查：

1. 可见验证码/滑块 iframe 是否消失；
2. 当前平台输入框是否恢复；
3. 当前回答区域是否恢复；
4. 用户是否仍处于登录状态；
5. 当前问题是否已经发送；
6. 是否存在平台限流或额度不足提示。

检查通过：

```text
NEEDS_VERIFICATION
→ 恢复到出现验证码前的 phase
→ 继续当前 prompt_id + platform
```

检查失败：

```text
仍未检测到验证完成，请重新操作。
连续失败将暂停千问平台并进入风控冷却。
```

不得直接判定回答成功，也不得直接跳到下一问题。

## 9. “暂停该平台”

用户点击后：

1. 当前平台进入 `manual_paused`；
2. 当前问题保持未完成；
3. 当前批次不解锁；
4. 不计为该回答成功；
5. 记录操作审计日志；
6. 按配置进入平台冷却。

是否继续采集其他平台由批次调度策略决定：

- 当前问题未完成期间，不生成下一批；
- 如批次支持逐平台执行，可继续其他平台；
- 最终批次结算必须把暂停平台计入 pending。

## 10. 超时

默认人工验证时间建议 5 分钟，可配置：

```text
verification_timeout_secs = 300
```

倒计时到零后：

1. 状态记录：
   ```text
   waiting_verification_timeout
   ```
2. 当前平台进入风控冷却；
3. 当前问题保留未完成；
4. 不自动发送下一条问题；
5. 不解锁下一批；
6. 保存验证码现场和日志。

冷却阶梯：

```text
第 1 次：10 分钟
第 2 次：2 小时
连续第 3 次：当天停止该平台
```

冷却状态持久化，程序重启后仍然有效。

## 11. 后台展示

“采集批次”或“设备采集”页面新增：

```text
设备：DESKTOP-001
平台：千问
状态：等待人工滑块验证
问题：VMware国产化替代推荐的厂商有哪些？
开始时间：09:37:59
剩余时间：03:45
```

管理员操作：

- 查看验证码截图；
- 标记“已人工处理”；
- 暂停该平台；
- 暂停设备；
- 取消当前批次；
- 查看浏览器状态和最近日志。

后台必须能区分：

```text
采集失败
等待人工验证
人工验证超时
风控冷却
人工暂停平台
登录失效
```

## 12. 远程通知

第一版桌面通知必须完成。

可选通知渠道：

- 企业微信机器人；
- 飞书机器人；
- 邮件；
- Webhook；
- 短信或手机推送。

通知去重：

- 同一设备、平台、问题只发送一次；
- 用户重新点击“重新通知”时再发送；
- 倒计时更新不重复通知。

通知内容：

```text
【AnswerBit】千问采集触发滑块验证

设备：DESKTOP-001
问题：VMware国产化替代推荐的厂商有哪些？
请在 5 分钟内打开采集浏览器完成验证。
```

通知不得包含：

- 密码；
- Cookie；
- 登录 token；
- 分享 token；
- 完整回答正文。

## 13. 推荐实现结构

### 13.1 采集器

在 `desktop/collector.py` 中增加可等待的接管回调，而不是只 `sleep`：

```python
captcha_wait(
    platform_code,
    prompt_id,
    query,
    phase,
    reason,
    page,
)
```

Collector 调用回调后阻塞等待：

```text
verified_event
pause_event
timeout
```

回调期间不得关闭 page、context 或 browser。

### 13.2 Engine

在 `desktop/engine.py` 中维护：

```text
_status
_verification
_verification_event
_verification_pause_event
_verification_started
_verification_deadline
_verification_thread
```

负责：

- 写入状态；
- 通知 UI；
- Windows 通知；
- 等待人工结果；
- 持久化冷却；
- 恢复当前问题。

### 13.3 本地接口

建议新增：

```text
POST /api/verification/focus
POST /api/verification/check
POST /api/verification/pause
POST /api/notification/repeat
```

接口：

```json
{
  "platform_code": "qwen",
  "prompt_id": "..."
}
```

返回当前验证状态。

### 13.4 前端

修改：

```text
desktop/ui/index.html
desktop/ui/app.js
desktop/ui/style.css
```

新增 `renderVerification()`：

- 顶部状态；
- 提示卡；
- 倒计时；
- 截图；
- 三个操作按钮；
- 失败提示。

### 13.5 后端

后端需要把设备验证状态与会话日志同步：

```text
backend/app/routers/collect_share.py
backend/app/models.py
admin/index.html
```

至少记录：

```text
event_type
device_id
batch_id
prompt_id
platform_code
verification_type
started_at
deadline_at
resolved_at
result
```

## 14. 状态持久化

风险状态建议写入：

```text
%APPDATA%/AnswerBitCollector/profiles/<platform>/risk_state.json
```

字段：

```json
{
  "strikes": 1,
  "last_hit": 1794361083.0,
  "blocked_until": 1794361683.0,
  "cooldown_seconds": 600,
  "last_verification_type": "slider"
}
```

程序重启后：

- 冷却未结束的仍不可采集；
- 当前验证中的任务转为 `waiting_verification_resume`，等待用户处理；
- 不自动发送下一条问题。

## 15. 现有失败案例

### 千问 2026-11-11

诊断目录：

```text
C:\Users\40776\AppData\Roaming\AnswerBitCollector\failures\20261111-093759-qwen
```

结果：

```text
error_type=CaptchaError
phase=waiting_answer
验证码=千问滑块
120 秒未完成
```

页面网络报告包含：

```text
nc_1_nocaptcha
按住滑块，拖动到最右边
```

说明不是选择器误判。当前实现直接等待 120 秒后抛错，用户没有持续可见的操作入口。

## 16. 测试要求

### 自动化测试

1. 可见验证码 iframe 出现 → `NEEDS_VERIFICATION`。
2. 隐藏的历史验证码 iframe 不触发。
3. 验证中浏览器和采集线程保持存活。
4. “我已验证完成”重新检测。
5. 验证未消失时不能恢复。
6. 验证消失后继续当前问题。
7. 回答已发送时不重复发送。
8. 回答未发送时按原问题发送一次。
9. “暂停该平台”进入 `manual_paused`。
10. 超时进入 `waiting_verification_timeout`。
11. 冷却阶梯正确：10 分钟、2 小时、当天暂停。
12. 程序重启后冷却仍有效。
13. Windows 通知失败不影响暂停。
14. 当前问题仍保持打勾，批次不解锁。
15. 其他平台可按调度策略继续。

### 真实页面验收

每个平台至少完成一次：

- 登录正常账号；
- 发送一条低风险测试问题；
- 人为制造或等待验证码提示；
- 系统暂停并提示；
- 手动完成验证；
- 系统从正确阶段继续；
- 不重复发送问题；
- 分享链接、回答和截图正常入库。

如果无法稳定制造验证码，使用可控测试页面模拟 iframe、滑块和隐藏旧 iframe。

## 17. 验收标准

1. 验证码出现后，桌面组件在 2 秒内显示“等待人工验证”。
2. 浏览器窗口自动前置，且保持登录态。
3. Windows 通知、任务栏闪烁和提示音至少成功一项。
4. 用户能通过提示卡重新打开验证窗口。
5. 用户完成验证后可继续当前问题。
6. 系统不会重复发送已经发送的问题。
7. 验证未完成时不会采集下一问题。
8. 当前批次和平台状态在后台可见。
9. 超时和连续触发正确升级冷却。
10. 全程没有自动过码、自动滑块或第三方打码调用。
11. 日志、截图、回答和分享链接的既有字段不丢失。
12. 程序重启后状态和冷却可恢复。

## 18. 实现顺序

### P0

1. 独立状态和状态字段。
2. Collector 验证码等待回调。
3. Engine 保持浏览器不关闭。
4. 桌面提示卡和倒计时。
5. 打开验证窗口、我已验证完成、暂停平台。
6. 验证通过后按 phase 恢复。
7. 超时冷却。

### P1

1. Windows 通知、任务栏闪烁和提示音。
2. 后台实时状态和截图。
3. 风险冷却持久化。
4. 远程 Webhook/飞书/企业微信通知。

### P2

1. 多设备验证码协同；
2. 验证码发生率统计；
3. 各平台验证码类型统计；
4. 人工接管耗时分析。

## 19. 交付要求

Claude 完成后需要提供：

- 修改文件列表；
- 自动化测试结果；
- 真实页面或模拟页面证据；
- 千问 120 秒失败场景复现结果；
- 验证通过后继续原问题的日志；
- 超时和冷却验证；
- 后台状态截图；
- 未完成限制说明。

完成后写入 `docs/tasks_codex.md`，交由 Codex 验收。
