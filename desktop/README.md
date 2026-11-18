# AnswerBit 采集小组件（本机采集 + 安卓一键采集）

当前版本：`0.1.53`

一个 Windows 小窗口程序，提供两种采集模式：

- **网页采集**：访客粘贴分享链接，用**自己的电脑、自己的网络、自己的账号**完成浏览器采集；
- **安卓 App 采集**：粘贴分享链接，点一次「一键启动安卓采集」，程序自动启动 Appium、
  显示绑定二维码；手机扫码后，Host Agent 自动操作手机完成采集。

分享页（`/app/collect.html`）只负责「下载桌面助手 + 复制链接 + 使用说明」，
不再提供二维码或一键启动；这些都在桌面助手里完成。

与网页版「服务器浏览器采集」的区别：

| | 网页版 | 桌面小组件 |
|---|---|---|
| 浏览器运行位置 | 采集服务器 | 访客本机 |
| 出口 IP | 服务器机房 IP | 访客家庭/办公网络 |
| 账号登录态 | 存在服务器 `data/browser_profiles` | 只存在访客本机 `%APPDATA%\AnswerBitCollector\profiles` |
| 风控概率 | 高（多账号同 IP） | 低（真实设备/网络/账号） |

> 生产 Docker 部署默认不带服务器浏览器运行时，分享页会自动隐藏「继续用网页版」，
> 桌面组件是唯一开箱即用的采集方式。详见 `deploy/README.md`。

## 使用流程

1. 管理员在后台创建「分配采集」，把分享链接发给访客。
2. 访客打开链接 → 选择「下载桌面组件」。
3. 打开小组件，粘贴分享链接 → 连接任务。
4. 逐个平台点「去登录」，在弹出的 Chrome/Edge 窗口里登录自己的账号，回到小组件点
   「我已登录，保存」。
5. 点「开始采集」。程序会串行打开各平台对话页、逐字输入问题、等待回答、抓取正文与引用，
   每条完成后回传服务端；服务端统一做品牌提及解析、写库和指标重算。

关闭小组件窗口即停止采集。

## 安卓 App 采集（0.1.53+ 多手机，含直接回传校验）

前置条件（采集主机上装一次）：

- Appium 2 + UiAutomator2 Driver
- adb（Android Platform Tools）
- 手机开启 USB 调试并授权

使用流程：

1. 打开桌面助手，切到「安卓 App 采集」。
2. 助手枚举全部 `adb devices`，每台手机一张独立设备卡片。
3. 粘贴分配采集分享链接。
4. 逐台点「开始采集」，或点「全部开始」。
5. 每台手机显示自己的二维码；用对应手机上的 AnswerBit Helper 扫码。
6. 每台手机独立检测 adb 串号、共享 Appium Server、各自拉起 Host Agent。
7. Host 上报环境 READY 后，服务端自动开始任务；手机上不需要再点「开始采集」。

说明：

- 不需要安装 Windows 服务、不需要注册协议、不需要双击 bat。
- 分享 token 直接作为 Host 凭据（和网页采集同一套权限）。
- 每台手机 3 条 query、独立批次、独立进度/日志/停止按钮，互不影响。
- 刷新或重绑某台手机的二维码，不会让其他手机的码失效。
- 手机扫码后如果 PC 没检测到 adb 设备，会提示检查该串号的 USB/调试授权。
- 回答已完成但页面没有分享入口时，Host 会直接回传当前可见正文、可见信源 URL
  和手机截图；只有三者都取不到才标记 `skipped_no_share`。

## 本地开发运行

```bash
# 在仓库根目录
python -m pip install -r desktop/requirements.txt

# 只起本地服务（不弹窗口），浏览器打开打印出的地址
python -m desktop.main --no-window

# 或直接弹出小组件窗口（需要本机有 Chrome/Edge）
python desktop/main.py
```

本机调试服务端时，把分享链接里的域名换成 `http://127.0.0.1:8088` 即可。

## 构建 Windows 安装包

```powershell
powershell -ExecutionPolicy Bypass -File desktop\build.ps1
```

产物：`backend/data/downloads/AnswerBitCollector.exe`（本地运行时下载接口读取这里）。

Docker 部署时，`docker-compose.yml` 把宿主机 `./data` 挂到容器 `/app/backend/data`，
所以请把 exe 放到**服务器上的仓库根目录** `data/downloads/AnswerBitCollector.exe`，
或设置环境变量 `GEO_DESKTOP_INSTALLER=/绝对路径/AnswerBitCollector.exe`。

> exe 未做代码签名，首次运行 Windows SmartScreen 会提示「更多信息 → 仍要运行」。

## 服务端接口

新增的公开接口（凭分享 token，无需管理员登录）：

- `GET  /api/collect-share/{token}/desktop/config?fp=<device_id>`
  领取/续用批次，返回提问、平台 `chat_url`、选择器、拟人间隔。
- `POST /api/collect-share/{token}/desktop/start`
- `POST /api/collect-share/{token}/desktop/result`
  回传某条提问在各平台的结果（正文 + 外链），服务端解析提及、写 `answer_records`。
- `POST /api/collect-share/{token}/desktop/finish`
- `POST /api/collect-share/{token}/desktop/log`
- `GET  /api/collect-share/download/collector`（安装包下载）

## 安全与隐私

- 本地服务只监听 `127.0.0.1`，随机端口。
- 分享 token 与本机设备 ID 保存在 `%APPDATA%\AnswerBitCollector\config.json`。
- 各平台登录态只保存在本机 profile 目录，**不上传服务器**。
- 服务端仍会记录采集结果、设备指纹（`profile_id`）和运行日志。

## 回答识别与失败诊断（0.1.1）

- 发送前记录回答节点数量/最后一条文本；发送后只认**新增节点或文本变化**，
  不会再读取上一轮回答。
- 发送后 12 秒内没有新消息/新回答时立即中止，提示“问题可能未发送，或登录态已失效”，
  不再空等 120 秒。
- `answerbit_login.flag` 仅作为 UI 提示；采集前会在页面上重新验证未登录标记和输入框，
  失效时清除标记并中止后续提问。
- 失败时在 `%APPDATA%\AnswerBitCollector\failures\<时间>-<平台>\` 保存
  `screenshot.png`、`page.html`、`body.txt`、`meta.json`（URL、选择器命中数、耗时、
  浏览器版本、错误类型）；UI 显示路径，日志每 10–15 秒同步到服务端。
- 元宝新增专用选择器与 `login_indicator`（见 `collector.py` 的 `PLATFORM_SELECTORS`），
  最终仍建议用真实登录后的 DOM 复核类名。

## 页面就绪检测（0.1.3）

- 千问统一使用 `https://www.qianwen.com/`；服务端启动迁移会把旧
  `tongyi.com/qianwen`、`chat.qwen.ai`、`/qianwen/` 地址改为该入口。
- 登录和提问都不再依赖固定 `sleep`：`wait_ready()` 轮询输入框可见/可用，
  默认 20 秒；千问额外记录是否命中「向千问提问」。
- 千问 20 秒未就绪会自动 `reload` 一次再等 20 秒；仍失败则保存截图 + HTML +
  `meta.json` 诊断包并报「千问页面初始化超时」，不会删除 Cookie 或 profile。
- 日志包含初始/最终 URL、DOMContentLoaded 耗时、输入框等待耗时、锚点命中、
  重试次数与截图路径。
- `launch_context()` 在 Windows 默认开启 Chromium 沙箱，不再出现 `--no-sandbox`。

## 元宝弹窗、额度与输出卡住处理（0.1.13）

- 自动关闭元宝“无水印保存功能”等不承载业务数据的引导/广告弹窗，避免透明遮罩拦截输入和发送。
- 输入后会再次确认输入框确实包含问题文本，不再把“逐字输入失败后整段输入仍为空”当成已输入。
- 点击发送后检查输入框是否清空；未清空时自动关闭弹窗并尝试 Enter，再失败会明确报告“发送未生效”。
- `SendNotDetectedError` 不再等同于登录失效，不会清除有效登录标记；只有页面真正出现未登录标记才会判为登录过期。
- 豆包出现“额度紧张 / 余额不足 / 开通订阅”等可见提示时立即识别为额度问题，本批跳过该平台，不再反复等待和重试。
- 用户提问节点不再被误判为“回答已开始”；平台生成状态存在但正文持续为空时，按 `answer_start_timeout` 明确超时。
- 等待回答期间每 10 秒输出一次已等待时长；元宝默认最多等待 75 秒开始输出。

## 渠道状态展示（0.1.14）

- 桌面小组件按每条提问显示“成功渠道”和“未成功/待采渠道”，成功为绿色、失败为红色、待采为灰色。
- 服务端批次保存每个提问、每个平台的最近一次采集状态；重新连接或刷新页面后状态仍保留。
- 分享工作台同步展示相同的渠道状态和配色。

## 未完成批次保持原位（0.1.15）

- 桌面端结束一次执行后，只要仍有失败或未采渠道，批次保持 `incomplete`，不再提前改为 `released`。
- 同一指纹重新连接会恢复到原批次和原 query，只补采未成功渠道。
- 只有整批全部成功才标记 `done`；只有管理员点击“释放指纹锁”才标记 `released`。
- 桌面端状态同步显示“本批未完成”，按钮显示“补采未完成项”。

## 登录校验与国内平台直连（0.1.16）

- Kimi 新增登录弹窗/手机号登录表单检测；保存登录态后会在真实页面上复核，避免把“登录已保存”误报成“登录有效”。
- 普通登录页里的“发送验证码”不再被宽泛关键词误判为平台风控；豆包、千问等真实验证码仍会立即停止。
- Kimi 旧地址 `kimi.moonshot.cn` 统一转到 `https://www.kimi.com/`。
- 豆包、Kimi、千问采集浏览器增加国内 AI 域名代理绕过，减少本机代理出口造成的异常风控。
- 首次风控冷却 10 分钟，连续触发依次延长到 1 小时、4 小时；重新完成登录会清除冷却。
- 输入前增加短暂停留和鼠标移动，保持账号持久浏览器会话，避免连续机械操作。

## 更多平台的网络层完成判定（0.1.21）

- 豆包：监听 `www.doubao.com/chat/completion`（实测 2026-11-06，`text/event-stream`）。
  正文分散在 `CHUNK_DELTA` 与 `STREAM_CHUNK` 的 `text_block` 两种事件里，解析器按事件顺序
  合并；`search_query_result_block.results[].text_card.url` 作为引用。
- 千问：监听 `chat2.qianwen.com/api/v2/chat`。每帧 `messages[].content` 是累计正文，
  取最长快照；`meta_data` 里的来源 URL 作为引用。
- 元宝：监听 `yuanbao.tencent.com/api/chat/<id>`。`deepSearchAgent.contents` 按 `cmpid`
  分组增量，短组是思考、长组是正文；`searchGuid.docs` 作为引用。
- 修复 Chromium 无 charset 时的双重编码：豆包/元宝的 SSE 会出现 `•` 和未定义的 C1 字节，
  旧版整体 `cp1252` 回环会失败并放弃修复，导致正文乱码；现在逐字符还原。
- 网络流正文明显比 DOM 长（≥2 倍且 ≥200 字）时改用网络流正文；否则仍以 DOM 为主。
- Kimi：监听 `www.kimi.com/apiv2/kimi.gateway.chat.v1.ChatService/Chat`
  （`application/connect+json`，Connect 5 字节帧头）。正文走 `block.text.content` 增量，
  `block.think.content` 是思考；`MESSAGE_STATUS_COMPLETED` + `done` + trailer 结束。
- 命中完成接口的流仍在生成时，DOM 判稳不再提前判完成（Kimi 思考区先稳定会把英文思考
  当成正文）。
- 平台没配置 `stream_urls` 时行为与 0.1.20 一致。

## 网络层完成判定（0.1.20）

- 发送前监听平台的完成接口（DeepSeek：`/api/v0/chat/completion`、
  `/api/v0/chat/resume_stream`、`/api/v0/chat/continue`），流结束即判定生成完成，
  不再依赖「正文 2.5 秒不变」。
- 请求生命周期只做完成判据；`response.body()` 解析是增强（可拿到完整正文、思考区、
  引用、`finish_reason`），解析失败自动回退 DOM 提取。
- 修复 Chromium 在 SSE 响应头缺少 charset 时的双重编码（中文变成 `ç¬¬ä¸€æ®µ`）。
- 失败诊断包 `meta.json` 增加 `completion_source` 与 `stream_capture`（命中的 URL、
  状态、content-type、body 大小、错误），便于定位平台改版。
- 平台没有配置 `stream_urls` 时行为与 0.1.19 完全一致。

## 回答完整性修复（0.1.19）

- 桌面引擎补齐服务端已有的三个等待参数：`min_wait_secs`（发送后最短等待）、
  `stable_secs`（正文稳定窗，默认仍是 2.5 秒）、`min_answer_chars`（正文最少字数）。
  管理端「AI 采集规则」现在对桌面组件同样生效。
- 新增 DeepSeek 预设：正文选择 `.ds-assistant-message-main-content`（不含思考区），
  最短等待 20 秒、稳定窗 10 秒、最少 300 字、开始输出超时 240 秒。
- 豆包新版工作台 UI：正文候选限定在 `receive_message` 内，加入停止按钮
  `[data-testid="chat_input_local_break_button"]:visible`，开始输出超时放宽到 180 秒。
- 停止按钮判定同时支持「数量增加」和「常驻 DOM 但变为可见」两种形态。
- 采集器返回 `complete` 标记：等到总超时按当前内容返回时为 `false`，服务端据此标记
  「疑似截断」并自动补采。
- 千问验证码支持人工过码窗口（`captcha_grace_secs`，默认 120 秒）：检测到验证后
  先等待人工处理，超时才按风控中止并冷却。

## 渠道状态修复（0.1.18）

- “已有成功回答，补采略过”现在显示为绿色成功渠道，不再误标红色失败。
- 单条提问整体状态仍按所有目标渠道结算，不会掩盖其他渠道的失败。

## 0.1.11 功能对齐（按 0.1.10 exe 行为重新实现）

- 登录优先拉起**无 CDP 的系统 Chrome/Edge**（同一 `user-data-dir`），避免阿里系在自动化窗口里禁用「获取验证码」；找不到系统浏览器时回退 stock Playwright + `for_login` 启动参数。
- 新增「取消登录」：UI 按钮 → `POST /api/login_cancel` → 结束登录线程并静默关闭本组件浏览器；重新登录会先自动取消上一次流程。
- 开跑前 `preflight_login` 逐个平台做 12 秒轻量校验；失败清登录标记并列出平台，不再带着失效登录空跑。
- 单条提问按服务端下发的 `prompt_needed_platforms` 只补缺失平台；已有成功回答的平台直接回传 `skipped`（“已有成功回答，补采略过”），全部平台都有答案时整条跳过。
- 风控/登录失效不再中止整批：踢掉/跳过该平台，继续其他平台；页面初始化超时仍会中止本批。
- 千问骨架屏改为导航到 `https://www.qianwen.com/` 重试最多 2 次，并记录诊断包。
- PowerShell 辅助命令全部静默执行，不再闪控制台窗口。

## 当前 MVP 的边界

- 仅 Windows；依赖本机 Chrome 或 Edge（没有时退回 Playwright 自带 Chromium，需要额外安装）。
- 驱动优先用 patchright（Playwright 反检测分支），未安装时自动退回原版 Playwright；
  同时清理 `navigator.webdriver`，并使用真实 Chrome/Edge + 持久 profile。
- 暂不支持代理、截图上传、自动更新、断点续采（未完成项会回池，可重新领取）。
- 采集节奏取各平台 `execution_config.desktop_interval/interval` 的最大值，默认 45–120 秒；
  千问 120–300 秒、豆包 90–240 秒。
