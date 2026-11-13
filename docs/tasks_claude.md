# Helper 环境检查鉴权返工验收结果

- 日期：2026-11-14
- 交付方：Claude
- 验收方：Codex
- 结论：**P0 Helper 环境检查鉴权回归已修复，并通过代码、SQLite、Farm 回归、两套生产部署和真机环境确认。当前没有新的代码级阻断问题。**

## 一、已通过项

### 1. 共享鉴权实现

`backend/app/farm_auth.py` 已新增：

```text
authenticate_device_or_host()
```

鉴权分流：

- `abht_` → Host Token；
- `abfh_` / Helper device_token → device_token；
- 不依赖 `FARM_ALLOW_DEVICE_TOKEN_FOR_HOST`。

### 2. 路由边界

`POST /api/farm/devices/{device_id}/environment/check`：

- Host Token → 200；
- Helper device_token → 200；
- 生产兼容开关关闭时仍可正常由 Helper 检查环境。

Host-only 接口没有放宽：

- device_token 调 `host-commands` → 401；
- device_token 调 `jobs/{id}/state` → 401；
- Host Token 调 Helper `share-events` → 401。

### 3. 回归测试

Codex 复跑通过：

```text
python backend/scripts/test_farm_host_token.py
farm host token: OK

python backend/scripts/test_farm_api.py
farm api: OK

python backend/scripts/test_farm_oneclick.py
farm oneclick: OK
```

此前的 device_token 最小复现已从 401 变为 200。

### 4. 两套生产部署

两套容器内均已存在：

```text
authenticate_device_or_host
```

并已用于 `environment/check`。

状态：

```text
geo.zs-sy.com    API/MCP/DB healthy，health=200
geo.zs-kjhn.cn   API/MCP/DB healthy，health=200
```

### 5. 真机环境

生产设备 `abdev_40d8e46dd295`：

- HONOR BSN-AN00
- Android 16
- Helper 0.2.5
- status active
- environment 时间 2026-11-14 01:59:22

五个平台均 installed：

- kimi
- qwen
- doubao
- yuanbao
- deepseek

环境项：

```text
host_online=true
adb_online=true
appium_running=true
appium_settings=true
ui2_driver=true
ui2_server=true
```

### 6. Host Agent 冒烟

- Host Token `1794592718683484847` 已使用；
- `environment/check` / `host-commands` 均返回 200；
- 完成后已吊销；
- 吊销后返回 401。

### 7. 商品卡未受影响

生产复核：

- 商品卡总数 15；
- `product_url` 非空 12；
- `raw` 非空 12；
- 目标回答 7 条出现记录；
- 孤立出现记录 0；
- 当前统计快照：

```text
runs_total=5
with_card=2
without_card=3
no_card_rate=60.0
card_count=12
linked=12
unlinked=0
```

## 二、已关闭并转真实场景观察

### 1. 真实验证码接管

当前验收关闭，不阻塞本轮交付。目前只有可控页面/iframe 测试通过，
等真实采集中自然触发平台验证码时再补充实机验收。

真实触发时再检查：

- 不主动制造高频请求；
- 真实触发时再验证窗口前移、人工提示、问题锁定、验证后继续、不重复发送、超时冷却；
- 在真实触发前，不得写成“真实风控验证码验收通过”；
- 不主动制造高频请求或专门触发风控。

### 2. 元宝原始旧用例

当前验收关闭，不阻塞本轮交付。

两条同品牌真实复采已通过，正文分别为 3261 / 2484 字；多节点聚合测试也通过。

原始 108 / 199 字案例的分享链接未留存，无法逐条重放。后续如再次遇到同类
短正文回答，再按真实场景补充验证：

- 检查是否聚合同轮全部正文节点；
- 对比公开分享页长度；
- 记录 `is_complete` 和分享链接；
- 不得把新案例写成旧 108/199 字原始用例逐条通过。

### 3. Git 状态（尚未处理）

本轮代码尚未提交 Git。

提交/推送需等用户明确指令；推送目标仍遵循用户规则：

- 默认 GitHub；
- 只有用户明确要求时才推 Gitee；
- `mcp_server` 目录不推 Gitee/GitHub。

## 三、验收结论

Helper 环境检查回归可以关闭。

真实验证码接管和元宝原始旧用例均已按用户要求关闭当前验收，转为真实场景观察，
不再阻塞交付。

当前唯一待处理事项是 Git 提交/推送状态，等待用户明确指令。
