# Farm Host Token 安全交接设计

- 日期：2026-11-13
- 状态：设计已定，待随生产迁移一起实施
- 替代方案：不再使用本地 E2E 捕获代理读取 `device_token`

## 1. 目标

Host Agent（Windows/ADB/Appium）需要调用以下接口：

```text
GET  /api/farm/devices/{device_id}/host-commands
POST /api/farm/devices/{device_id}/environment/check
POST /api/farm/jobs/{job_id}/state
```

当前这三类接口与 Helper 共用 `device_token`。这会导致：

- Host 一旦拿到 token，就同时拥有 Helper 的全部设备权限；
- 为了把 token 交给 Host，只能从 enroll 响应/代理里截获，不符合安全交接要求；
- token 容易出现在命令行、日志或脚本里，长期有效且无法单独吊销。

目标是把 Host 凭据拆成**独立、短时、最小权限、可吊销**的 Host Token。

## 2. 令牌模型

新增表：

```sql
CREATE TABLE farm_host_tokens (
  id VARCHAR(32) NOT NULL,
  device_id VARCHAR(64) NOT NULL,
  token_sha256 CHAR(64) NOT NULL,
  scope VARCHAR(200) NOT NULL DEFAULT 'host',
  created_by VARCHAR(100) DEFAULT '',
  created_at DATETIME NULL,
  expires_at DATETIME NOT NULL,
  last_used_at DATETIME NULL,
  revoked_at DATETIME NULL,
  PRIMARY KEY (id),
  KEY ix_farm_host_tokens_device (device_id),
  UNIQUE KEY uq_farm_host_tokens_hash (token_sha256)
);
```

约定：

- 明文前缀 `abht_`，只在生成时返回一次；数据库只存 SHA-256。
- 默认 TTL 8 小时，最长 24 小时；`expires_at` 必须显式写入。
- `scope` 固定 `host`，只允许上面三个接口；不能调用 Helper 的 enroll/share-events/heartbeat。
- 生成入口：后台「设备管理」或采集页「Host 接入」，要求管理员登录态 + `farm` 权限。
- 生成后页面只显示一次，可复制到 Host 机器的环境变量：
  `ANSWERBIT_HOST_TOKEN`；Host Agent 新增 `--host-token` 参数并优先读环境变量。
- 支持按 token 吊销；设备停用/删除时同时吊销该设备全部 Host token。
- 每次使用更新 `last_used_at`，后台可审计。

### 2.1 一键采集：分享 token 直接作为 Host 凭据（2026-11-14）

为了像桌面小组件一样简单，Android 一键采集不再要求管理员生成 Host Token：

- 桌面助手「安卓 App 采集」把分享链接里的 `?token=xxxx` 交给内置 Host Agent；
- Agent 请求 Host 接口时带 `X-Share-Token: <分享 token>`；
- 服务端校验「设备属于该分享且设备 active」后放行；
- 分享 token 与桌面小组件是同一套权限：拿到分享链接即可采集这一批任务；
- Host 上报环境 READY 时，服务端自动把下一个 job 置为 `start_requested`，
  手机端不需要再点「开始采集」；
- `abht_` Host Token 保留给管理员手动启动/旧版工具，不再是一键模式的必需品。

## 3. 鉴权流程

```text
authenticate_host(db, device_id, authorization):
  token = Bearer ...
  if token starts with "abht_":
      row = farm_host_tokens where token_sha256 = sha256(token)
      require row.device_id == device_id
      require row.revoked_at is null and row.expires_at > now
      require device.status == "active"
      update row.last_used_at
      return device, row
  else:
      # 兼容期：仍接受原 device_token，仅限本地调试；生产默认关闭
      return authenticate_device(...)
```

- 生产环境通过 `FARM_ALLOW_DEVICE_TOKEN_FOR_HOST=0` 关闭兼容分支。
- Helper 的 enroll/share-events/heartbeat 继续只接受 `device_token`，不接受 `abht_`。
- 401 统一返回 `invalid host token`，不区分「不存在/过期/已吊销」。

## 4. 交接步骤（运维）

1. 管理员在后台为设备生成 Host Token，TTL 选择 8 小时；
2. 在 Host 机器上写入用户级环境变量（不要写进仓库/脚本）：

   ```powershell
   [Environment]::SetEnvironmentVariable(
     "ANSWERBIT_HOST_TOKEN", "<一次性 token>", "User")
   ```

3. 启动 Host Agent：

   ```powershell
   python scripts/farm_host_agent.py --server https://geo.zs-sy.com `
     --device-id <device_id> --serial <adb_serial> --execute
   ```

4. 任务结束后在后台吊销该 token；Host Agent 重启后重新生成。

## 5. 禁止事项

- 不允许扫描生产日志、代理拦截、抓包来获取长期 `device_token`；
- Host Token 不写入分享链接、二维码、前端页面源码、Git、日志；
- 不在命令行参数里传明文 token（`--token` 仅保留给本地调试，优先环境变量）；
- 不把 Host Token 复用为 Helper Token，反之亦然。

## 6. 验收

- 生成后数据库只出现 SHA-256，不出现明文；
- 过期/吊销后 host-commands 返回 401；
- Host Token 调 share-events 返回 401；
- 设备停用后 Host Token 立即失效；
- 后台审计能看到创建人、创建时间、最后使用时间、吊销时间。
