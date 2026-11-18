# 2026-11-17 桌面助手多手机监控与独立任务 — 执行结果（待 Codex 验收）

需求来源：`docs/tasks_claude.md`
实现版本：桌面助手 `0.1.51`（已打包，`backend/data/downloads/AnswerBitCollector.exe`）；服务端启动时自动迁移
状态：代码完成，模拟 3 台设备全链路与服务端并发测试通过；**真机 3 台现场验收未执行**（当前真机为 2 台，见「已知边界」）。

---

## 1. 修改文件清单

### 服务端

| 文件 | 改动 |
|---|---|
| `backend/app/models.py` | `FarmDevice.slot_id`、`FarmEnrollmentCode.slot_id`（稳定设备槽位，按 ADB 串号派生） |
| `backend/app/migrate.py` | 幂等补列 `slot_id` + 索引（SQLite/MySQL 都走同一入口） |
| `backend/app/farm_service.py` | 槽位工具、设备上限（`FARM_MAX_DEVICES_PER_SHARE`，默认 4）、按槽位兑换/复用设备、按槽位替换旧设备、兑换后把 FarmJob 绑定到 device_id |
| `backend/app/routers/collect_share.py` | 按槽位领取批次、二维码槽位隔离、`/android/status` 返回 `devices`/`slots`/`device_count`/`device_limit`、管理端分享列表返回设备占用、同进程领取锁 |
| `backend/app/routers/farm.py` | 兑换失败返回中文提示：`slot_mismatch`、`device_limit_reached` 等 |
| `admin/index.html` | 分享统计行展示「手机 当前/上限」 |

### 桌面助手

| 文件 | 改动 |
|---|---|
| `desktop/android_host.py` | 新增 `AndroidHostManager`：枚举全部 `adb devices`、按串号稳定复用卡片、离线保留卡片；`AndroidHost` 改为每台手机一个实例（独立线程/日志/停止事件/preflight/二维码）；同一 Appium Server 全局锁；按串号派生 `systemPort/mjpegServerPort/webkitDebugProxyPort`；扫码后校验串号与目标卡片一致；**0.1.48 新增无需扫码：通过 ADB 深链 `answerbit://enroll` 自动唤起 Helper 绑定，失败自动回退二维码** |
| `desktop/env_check.py` | `check_all/install_missing` 增加 `serial` 参数：只检测/安装指定手机；多台在线不再报「请只保留一台在线」 |
| `desktop/main.py` | 本地 HTTP 接口支持 `serial`；新增 `/api/android/scan`、`/api/android/start_all`、`/api/android/stop_all`；退出时关闭全部手机；启动 5 秒 ADB 发现线程 |
| `desktop/ui/index.html` | 安卓 Tab 改为设备卡片列表 + 全局开始/停止/扫描 |
| `desktop/ui/app.js` | 每台卡片展示型号/串号/在线/环境缺失/二维码/当前问题/进度/平台/心跳/独立日志；按设备独立操作 |
| `desktop/ui/style.css` | 多设备卡片样式 |
| `desktop/version.py`、`desktop/version_info.txt`、`desktop/README.md` | 版本升到 `0.1.51` |
| `backend/data/downloads/AnswerBitCollector.exe` | 0.1.51（104,387,878 字节，md5 `f610ee68…`，sha256 `95174287…`）；下载接口版本同步 |
| `scripts/farm_host_agent.py` | Host Agent 支持 `systemPort/mjpegServerPort/webkitDebugProxyPort`（CLI 与环境变量均可配置），默认按串号派生；同一 Appium 下多 Session 端口隔离 |

### 测试与文档

| 文件 | 说明 |
|---|---|
| `backend/scripts/test_multi_device_assignment.py` | 新增：3 槽位二维码、9 条 query 不重复、15 job/台、槽位不匹配、一次性码、上限、4 条分 3+1、无剩余、并发两台 |
| `backend/scripts/test_multi_device_migration.py` | 新增：模拟老库删列后 `upgrade()` 补列，再跑一次为空 |
| `backend/scripts/test_desktop_multi_device_discovery.py` | 新增：3 台发现、同串号复用、离线保留、环境隔离、端口唯一、停 A 不影响 B/C |
| `backend/scripts/test_desktop_multi_device_environment_isolation.py` | 新增：按串号检测/安装、多台在线不再报错、A/B/C 结果互不覆盖 |
| `backend/scripts/test_desktop_multi_device_ui.py` | 新增：3 卡片 UI、独立按钮、单台/全局操作、输出截图 |
| `backend/scripts/test_desktop_auto_enroll.py` | 新增：桌面通过 ADB 深链自动绑定 Helper；Helper 未安装时回退二维码 |
| `backend/scripts/test_desktop_android_ui.py` | 改为单手机兼容 UI 回归（原断言已不符合新界面） |
| `docs/desktop_android_mode.md` | 更新为多手机操作/排错说明 |
| `docs/multi_device_ui.png` | 多设备 UI 截图 |
| `docs/multi_device_evidence.json` | 3 台模拟设备的 query/FarmJob/进度证据 |
| `docs/multi_device_test_log.txt` | 全量回归命令输出 |

---

## 2. 数据库迁移说明

新增 2 列、2 个索引，全部幂等，启动时 `upgrade_safely()` 自动执行：

```sql
ALTER TABLE farm_devices ADD COLUMN slot_id VARCHAR(200) DEFAULT '';
ALTER TABLE farm_enrollment_codes ADD COLUMN slot_id VARCHAR(200) DEFAULT '';
CREATE INDEX ix_farm_devices_slot_id ON farm_devices (slot_id);
CREATE INDEX ix_farm_enrollment_codes_slot_id ON farm_enrollment_codes (slot_id);
```

- `slot_id` 规则：`serial:<ADB 串号>`，桌面端与服务端同算法；重绑/重连不变。
- 不删除、不改写任何历史 `FarmDevice`、`FarmEnrollmentCode`、`FarmJob`、`AnswerRecord`、`Citation` 或截图。
- 老数据兼容：旧设备的 `slot_id` 为空；重新扫码时服务端按 `adb_serial` 认领同一槽位（`same_slot_devices` / `retire_replaced_devices`）。
- 证据：`python backend/scripts/test_multi_device_migration.py` → `multi device migration: OK`（先删列再升级，二次升级无语句）。

**回滚**：旧代码不读取新列，可直接回退代码而保留列；如需删列，先备份并确认无多设备绑定，再执行 `DROP INDEX` + `ALTER TABLE ... DROP COLUMN`。

---

## 3. 无需扫码：桌面助手直接触发手机绑定（0.1.48）

- 桌面生成绑定码后，如果该串号手机已安装 `com.answerbit.helper`，自动执行：
  ```text
  adb -s <serial> shell am start -W -a android.intent.action.VIEW \
      -d 'answerbit://enroll?code=<code>&server=<分享服务器>'
  ```
- Helper `MainActivity` 收到深链后立即调用 `/api/farm/enroll`，不需要用户在手机上扫码或点击；
- 绑定成功后桌面直接启动 Appium/Host Agent；后续 AI App 的打开/输入/发送/分享仍由 Host Agent 自动完成；
- Helper 未安装、深链失败或手机未唤醒时**保留二维码兜底**，不影响原有流程；
- 实测：对 `ABUNVB6611006529` 执行深链后 Helper 自动打开并请求 enroll（未使用扫码），返回 `Status: ok` / `Activity: com.answerbit.helper/.MainActivity`；
- 回归：`python backend/scripts/test_desktop_auto_enroll.py`。

## 4. 多设备 UI 截图

- 文件：`docs/multi_device_ui.png`
- 内容：3 张设备卡片（在线/等待扫码/已停止/环境缺失）、每台独立二维码与日志、独立「重新检测/安装缺失/开始/停止/重新绑定」、全局「全部开始/全部停止」。
- 生成：`python backend/scripts/test_desktop_multi_device_ui.py`

---

## 5. 3 台设备（模拟环境）领取结果

证据文件：`docs/multi_device_evidence.json`（不包含分享 token / 绑定码明文）。

| 槽位 | device_id | 批次 | 领取 query | FarmJob |
|---|---|---|---|---|
| `serial:SER-A` | `abdev_…` | 独立批次 A | multi-p0/p1/p2 | 15（5 平台 × 3） |
| `serial:SER-B` | `abdev_…` | 独立批次 B | multi-p4/p8/p7 | 15 |
| `serial:SER-C` | `abdev_…` | 独立批次 C | multi-p5/p6/p3 | 15 |

- 3 个批次互不相同，9 条 query 并集 = 全部 9 条，无重复。
- 每台设备 3 条 query × 5 个启用平台 = 15 个 FarmJob，全部 `device_id` 指向本设备。
- 每台 `progress = {completed: 0, total: 15}`（模拟领取后尚未执行）。
- 状态接口：`/android/status` 返回 3 个 `devices`、3 个 `slots`；`?slot_id=serial:SER-A` 返回该设备自己的批次。

## 6. 并发 / 异常测试结果

来自 `test_multi_device_assignment.py`：

| 场景 | 结果 |
|---|---|
| 两台手机并发申请二维码 | 2 个请求均 200；2 个独立批次 `[3, 3]`；6 条 query 唯一；重复 0 |
| 两台手机并发兑换绑定码 | B/C 两个线程同时 enroll，均 200；设备上限/同槽位判断未穿透 |
| 3 台手机领取 | 3 个批次，各 3 条，9 条唯一 |
| 刷新 A 槽位二维码 | A 新码 active；B/C 的码仍 active（槽位隔离） |
| B 的码拿到 SER-X 兑换 | `400 slot_mismatch`，码未消耗；换回 SER-B 成功 |
| 同一绑定码二次兑换 | `410 code_already_used` |
| 第 4 台手机（上限 3） | `400` 明确提示「已绑定 3 台手机（上限 3 台）」 |
| 4 条 query 分两台 | 批次大小 `[3, 1]`，并集 4 条 |
| 1 条 query 分两台 | 第二台 `400 本分享今天没有可分配的提问了`，无空批次 |
| 停止 A 手机 | A 线程停止；B/C 继续 running（桌面测试） |
| A 断线后重连 | 卡片保留、`online` 置 false；其他手机状态不变；同串号重连复用原卡片 |
| 助手关闭后重开 | 重新枚举 3 台手机；槽位 `serial:*` 保持不变 |
| A/B/C 环境检测 | A/C 就绪、B 缺 Kimi/Settings，各自结果独立保存 |

> 并发口径：`_claim_batch` 同进程按分享 token 串行（`threading.Lock`）+ MySQL `SELECT ... FOR UPDATE` 行锁；单进程/单容器内不会重复分配，多进程部署仍由 MySQL 行锁兜底。

---

## 7. 单手机模式回归

全部通过（完整输出见 `docs/multi_device_test_log.txt`）：

```text
PASS test_collect_share_batch_size
PASS test_android_daily_batch
PASS test_batch_summary_fallback
PASS test_farm_oneclick
PASS test_farm_api
PASS test_farm_state_machine
PASS test_farm_job_lock
PASS test_desktop_android_host
PASS test_desktop_preflight
PASS test_farm_share_host_auth
PASS test_multi_device_assignment
PASS test_multi_device_migration
PASS test_farm_enroll_foreign_keys
PASS test_desktop_multi_device_discovery
PASS test_desktop_multi_device_environment_isolation
PASS test_desktop_android_ui
PASS test_desktop_multi_device_ui
PASS test_desktop_auto_enroll
PASS test_host_agent_direct_adb
PASS test_host_agent_ime_and_direct
=== RESULT: ALL_PASS ===
```

复跑：

```bash
python backend/scripts/test_multi_device_assignment.py
python backend/scripts/test_multi_device_migration.py
python backend/scripts/test_desktop_multi_device_discovery.py
python backend/scripts/test_desktop_multi_device_environment_isolation.py
python backend/scripts/test_desktop_android_ui.py
python backend/scripts/test_desktop_multi_device_ui.py
python backend/scripts/test_desktop_auto_enroll.py
python backend/scripts/test_farm_enroll_foreign_keys.py
python backend/scripts/test_host_agent_direct_adb.py
python backend/scripts/test_host_agent_ime_and_direct.py
```

### 假数据清理（2026-11-17 15:29，227）

用户逐条确认后删除 6 条无效回答并修正任务/批次状态：

- DeepSeek 封禁提示 `17948971291546707277`
- Kimi 纯 UI `17948971055175334888`、`17948976649945453112`
- 千问 纯 UI `17948972610023979136`
- 元宝 纯 UI `17948974147679061502`、`17948978181568947823`
- 保留豆包真实回答 `17948974981968861476`
- 对应 FarmJob 置 failed（`deepseek_account_banned` / `invalid_direct_answer`）、`answer_id=NULL`；批次 `cs17948939276996e4030`、`cs17948969418474a2eab` 的平台/提问状态改为 failed
- 备份：`/geosys/backups/fake_direct_cleanup_20261117.sql`、`fake_direct_shots/`
- 已重算品牌 `1794470484125637280` 指标

---

## 8. 部署步骤

1. **备份数据库**（至少 3 张表）：
   ```bash
   mysqldump -u root -p answerbit_geo \
     farm_devices farm_enrollment_codes farm_jobs collect_share_batches > backup_20261117.sql
   ```
2. **部署服务端**（启动自动补列）：
   ```bash
   python scripts/deploy_geo.py deploy
   python scripts/deploy_geo.py exec "curl -s http://127.0.0.1:8088/api/health"
   ```
   可选环境变量：`FARM_MAX_DEVICES_PER_SHARE=4`（默认 4，范围 1–64）。
3. **桌面助手 0.1.47 已打包完成**：
   - 本地产物：`desktop/dist/AnswerBitCollector.exe`（102,757,642 字节，版本 0.1.47）
   - 已复制到：`backend/data/downloads/AnswerBitCollector.exe`
   - 已备份旧版：`backend/data/downloads/AnswerBitCollector-0.1.46.exe`
   - `--selftest`：`OK`（Host Agent / Appium 客户端已打进 EXE）
   - 打包版实测：`--no-window` 启动后 `/api/state` 返回 2 张设备卡片（两台 BSN-AN00，online=True）
   - **2026-11-17 已发布到 `geo.zs-sy.com` 和 `geo.zs-kjhn.cn`**（详见下方发布记录）。
4. **现场验证**：
   - Windows 连 3 台手机，打开助手 → 应出现 3 张卡片、各自环境检测；
   - 粘贴同一分享链接，逐台/全部开始 → 3 个不同二维码；
   - 分别扫码 → 每台 3 条 query、15 个 FarmJob、互不重复；
   - 点某台「停止」→ 其他两台继续；
   - 第 4 台扫码 → 提示已达上限（默认 4，可用环境变量调整）。
5. Helper 0.2.8 无需升级；旧的单手机流程、分享页、`/android/status` 无 `slot_id` 调用保持兼容。

### 本次生产发布记录（2026-11-17，两台服务器）

**12:10 · geo.zs-sy.com（geo.zs-sy.com）**

- 数据库备份：`/geomonitor/backup_multi_device_20261117.sql`（289K，farm_devices/farm_enrollment_codes/farm_jobs/collect_share_batches）
- EXE 备份：`/geomonitor/data/downloads/AnswerBitCollector-0.1.46.exe`（102,750,963 字节）
- 新 EXE：`/geomonitor/data/downloads/AnswerBitCollector.exe`（102,757,642 字节，md5 `2ecd19220a67f82a7061488b5878fa6d`，sha256 `7ec6992d4c54920e945b3b34d43f2f22cfc1f7eccad340ae8e61c5f35c76da82`）
- 代码部署：6 个文件（admin/index.html、farm_service.py、migrate.py、models.py、collect_share.py、farm.py），镜像重建成功
- 启动迁移：`schema upgrade: 4 条语句`；已确认 `farm_devices.slot_id`、`farm_enrollment_codes.slot_id` 及两个索引存在
- 验证：`/api/health` 200、`/admin/` 200、下载信息 `version=0.1.47 size=102757642`，容器日志无 error/traceback
- Git Bash 上传注意：`deploy_geo.py put` 必须加 `MSYS_NO_PATHCONV=1`，否则 `/geomonitor/...` 会被改写成 Windows 路径导致 ENOENT

**12:38 · geo.zs-kjhn.cn（119.29.191.227，/geosys）**

- 数据库备份：`/geosys/backups/multi_device_20261117.sql`（36K）
- EXE 备份：`/geosys/data/downloads/AnswerBitCollector.exe.bak.20261117-multi`（旧 0.1.45）
- 新 EXE 与主站同一个包（102,757,642 字节，md5 `2ecd…`，sha256 `7ec6992d…`）
- 定向部署 7 项：6 个后端/管理端文件 + EXE；镜像 `geosys-api:latest` 重建成功
- 启动迁移：`schema upgrade: 4 条语句`；slot_id 列和索引已确认
- 验证：health 200；download-info `version=0.1.47`；分享页仍有「桌面助手一键启动」、无「生成绑定二维码」
- 部署方式：`MSYS_NO_PATHCONV=1 GEO_HOST=119.29.191.227 GEO_REMOTE_ROOT=/geosys CENTERINFO_DIR=G:/centerInfo/119.29.191.227 GEO_VERIFY_BASE=https://geo.zs-kjhn.cn GEO_COLLECT_PATH=/app/collect.html python scripts/deploy_android_mode.py --apply --force --stamp 20261117-multi`
- 远程文件与本地 HEAD 已逐文件核对：227 生产文件除版本号外与 HEAD 一致，未覆盖任何 227 独有改动

**15:30 · 0.1.50 LIVE（输入法自动化 + 发送校验 + 直接回传过滤）**

- EXE：104,383,408 字节，md5 `e8be490fff4bf565d64e8d4bd3cf450f`，sha256 `c635168f…55abb50`
- 主站 15:30、227 15:40 均已发布；两台 download-info 均为 0.1.50，health 200
- 备份：主站 `AnswerBitCollector-0.1.49.exe`；227 `.bak.20261117-ime`；无数据库迁移
- 真机验证：两台手机均已实测「百度输入法 → Appium UnicodeIME → 采集结束恢复百度输入法」切换成功

- Host Agent 启动时自动切到无可见键盘的 `io.appium.settings/.UnicodeIME`（回退 ADBKeyboard），停止时恢复原输入法；解决百度/搜狗键盘弹出导致页面位移、输入框 stale、发送坐标失效
- 输入问题后校验输入框内容；发送后校验输入框清空/消失，未发送立即报错，不再空等超时
- 发送按钮动态查找（文本/资源 ID/右下角图标），最后才收键盘点坐标兜底
- `send_keys` stale 自动重取输入框并重试 3 次
- 直接回传过滤 UI 文案/登录页/封禁提示，纯 UI 文本不再写入假回答
- 环境检测新增「手机自动化输入法」检查项
- 新增测试：`test_host_agent_ime_and_direct.py`、`test_farm_enroll_foreign_keys.py`、`test_host_agent_direct_adb.py`

**14:07 / 14:19 · 0.1.49（历史）**

- EXE：104,377,666 字节，md5 `fd2524932afd55a3e4cb010e623b9ae6`，sha256 `43cd7b80…13e9a8ac`
- 主站 14:07、227 14:19；两台 download-info 均返回 `version=0.1.49`，health 200
- UI：全部停止/单台停止/重新绑定/退出等改用 300px 自定义确认框，不再使用原生 `confirm()`（原生弹窗在小窗口里过宽）
- Host Agent：修复 ADB 兜底 `_direct_payload_from_adb` 把 `run()` 的 2 个返回值解包成 3 个导致的 `not enough values to unpack (expected 3, got 2)`；新增 `test_host_agent_direct_adb.py`
- 后端 `farm_service.py` 热修复（13:5x）：先 `db.flush()` 落库 farm_devices 再更新 farm_jobs.device_id，解决 MySQL 外键 1452 导致 `/api/farm/enroll` 500；新增 `test_farm_enroll_foreign_keys.py`
- 备份：主站 `AnswerBitCollector-0.1.48.exe`；227 `.bak.20261117-ui`；无数据库迁移

**13:21 / 13:29 · 0.1.48「无需扫码」版（两台）**

- EXE：104,376,704 字节，md5 `c1507ff22111ed06bc708a08b7e9370d`，sha256 `13c908f4…577afedc`
- 主站 13:21 上传 + 部署；227 13:29 用 `deploy_android_mode.py --stamp 20261117-auto` 部署
- 后端仅 `collect_share.py` 版本号 0.1.47→0.1.48；**无数据库迁移**
- 两台 download-info 均返回 `version=0.1.48 size=104376704`；health 200；分享页正常
- 备份：主站 `/geomonitor/data/downloads/AnswerBitCollector-0.1.47.exe`；227 `.bak.20261117-auto`
- 功能：桌面通过 ADB 深链自动唤起 Helper 绑定；Helper 未安装/失败时回退二维码

**16:13 / 16:14 · 0.1.50 重跑结果 + Kimi 额度兜底（服务端 hotfix，无 EXE 版本变化）**

- 第一台 `ABUN6R6611023182` 重跑（只重置第一台，第二台未动）：Qwen 3/3、豆包 3/3、元宝 3/3 成功；DeepSeek 3 条仍失败（账号禁言至 2026-11-25 10:40）；Kimi 3 条按额度用尽标记 `quota_exhausted` 待补采（12-11 重置）。
- 0.1.50 的输入法切换/发送校验已验证：Question 均实际发出，Qwen/元宝无分享入口时直接回传正文（147/151/199 字等）。
- 发现 Kimi 额度页被当作回答入库（34 字「开启新会话 额度已用尽 去升级 尽管问，带图也行 内容由 AI 生成」，answer `17949024367029461681`、`17949027769298863330`）。经用户确认后：
  - 备份 `/geosys/data/backups/kimi_quota_cleanup_20261117.json`；
  - 删除 2 条假回答及其信源/提及/商品卡关联/截图；
  - 3 个 Kimi job 置 `failed`，`error_code=quota_exhausted`，批次 `platform_results[prompt].kimi` 同步为 failed；
  - 品牌 `1794470484125637280` 指标已重算。
- 服务端兜底：`backend/app/farm_service.py` 新增 `direct_answer_invalid()`（登录/封禁/额度文案或 <10 字正文直接拒绝，返回 400 `invalid_answer_text`）；已热更到 227（16:13）与主站（16:14），容器内验证 `额度已用尽 → True`、正常回答 → `False`。
- 客户端同步：`scripts/farm_host_agent.py` 新增 `QUOTA_MARKERS` 和 Kimi 额度噪声词；`test_host_agent_ime_and_direct.py` 与 `test_farm_direct_result.py` 已补回归并通过。该客户端改动**未重新打包**，当前生产 0.1.50 EXE 依赖服务端兜底。

**17:14 · 0.1.51 LIVE（直接回传防界面垃圾）**

- EXE：104,387,878 字节，md5 `f610ee687e62ff932059ff5fcc481cb8`，sha256 `95174287933ea89d833709c1bce3fab42e1c804875655d25ad6370ae97bc5943`；FileVersion/ProductVersion 0.1.51，`--selftest` OK。
- 主站 17:17、227 17:19 发布；两台 download-info 均返回 `version=0.1.51`、size/sha256 一致；`/api/health` 200。
- 新增直接回传校验：
  - 前台包名校验：回答期间被桌面/其它 App 抢走时先尝试拉回，仍不在目标 App 则停止，不抓桌面文字；
  - 千问 AI 生图模板库/手机桌面噪声词；
  - 问题相关性：正文需命中问题里的 2-4 字片段（两个以上，或一个四字片段）；
  - 千问检测到生图模板库时先返回聊天页再输入；
  - 服务端 `direct_answer_invalid()` / `direct_answer_relevant()` 同步兜底，旧客户端回传界面垃圾返回 400 `invalid_answer_text`。
- 清理 5 条界面垃圾“成功”记录（千问 3 条生图模板库、元宝 2 条手机桌面），备份 `/geosys/data/backups/qwen_yuanbao_junk_cleanup_20261117.json`；5 个 job 重置为 `assigned`，保留元宝 1 条真实回答（2558 字），品牌指标已重算。
- 17:23 起用 0.1.51 重跑这 5 条（千问 3 + 元宝 2）；第二台手机未参与。
- 回归：`test_host_agent_ime_and_direct.py`、`test_farm_direct_result.py`、`test_farm_host_no_share.py`、`test_desktop_android_ui.py`、`test_desktop_multi_device_ui/discovery/environment_isolation.py` 均通过。

## 9. 回滚步骤

1. 停止桌面助手 0.1.49，换回 0.1.48（或 0.1.47）：主站 `/geomonitor/data/downloads/AnswerBitCollector-0.1.48.exe`、227 `.bak.20261117-ui`；本地 `backend/data/downloads/AnswerBitCollector-0.1.48.exe`。
2. 回退服务端代码到上一提交；**不需要删列**（旧代码忽略 `slot_id`）。数据库如需恢复，用 `/geomonitor/backup_multi_device_20261117.sql`。
3. 如需彻底回滚数据库：
   ```sql
   -- 先确认没有多设备活动绑定
   UPDATE farm_devices SET status='replaced' WHERE status='active';
   DROP INDEX ix_farm_devices_slot_id ON farm_devices;
   DROP INDEX ix_farm_enrollment_codes_slot_id ON farm_enrollment_codes;
   ALTER TABLE farm_devices DROP COLUMN slot_id;
   ALTER TABLE farm_enrollment_codes DROP COLUMN slot_id;
   ```
4. 回滚前已验证：本次改动未物理删除任何历史回答/信源/截图/FarmJob。

---

## 10. 已知边界（验收请重点关注）

1. **真机 3 台未实际验证**：当前已连接 2 台真机（`ABUN6R6611023182`、`ABUNVB6611006529`，均为 BSN-AN00），打包版 0.1.48 已确认显示 2 张在线卡片；第 3 台、完整自动绑定/采集/独立停止仍需现场按第 8 节复验。
2. **槽位不匹配的判定**：0.1.48 桌面用 `adb -s <目标串号>` 发深链，天然只会触发目标手机，不存在扫错码问题；手工二维码兜底时，Helper 会上报 `adb_serial` 则服务端校验，未上报则由 Host Agent 上报环境后比对。Helper 的 `runEnrollment` 本身不传 adb_serial。
3. **同一天 3 条规则**：生成绑定码时即按槽位预留当天 3 条 query；若绑定码过期且从未完成绑定，这 3 条会一直保留给该槽位到跨日释放（与旧版单设备语义一致）。
4. **设备上限**：默认 4 台，可用 `FARM_MAX_DEVICES_PER_SHARE` 配置；上限检查在分享行锁内完成。
5. **端口隔离**：默认单一 Appium Server + 每串号派生端口（`systemPort/Mjpeg/Webkit`）；同机最多 500 个不同槽位端口组合，默认上限 4 台，实际不会冲突。
6. **WebSocket/相关监听端口**：UiAutomator2 使用 `systemPort` 承载其 HTTP/WebSocket；Chromedriver 使用 `webkitDebugProxyPort`。未使用独立 instrumentation 包名（Appium 不支持按设备自定义），Session 之间由 `udid + 独立端口` 隔离。
7. **第二台真机安装问题已解决**：`ABUNVB6611006529`（荣耀 X80 Pro Max）的拦截项实际叫 **「应用安全模式」**（不是纯净模式），路径：设置 → 隐私和安全 → 应用安全模式（或在设置搜索「安全模式」）。关闭后安装流程为：继续 → 知道了 → 勾选「已了解未经荣耀应用市场检测」→ 继续安装。
   - 2026-11-17 已关闭该开关，并成功安装 `io.appium.settings`、`io.appium.uiautomator2.server`、`io.appium.uiautomator2.server.test`；
   - 五个 AI App 均已安装；环境预检 **ready=True**；
   - 电量约 16%，采集前建议继续充电；
   - 截图：关闭前拦截页 `docs/phone2_install_blocked.png`，应用安全模式页 `docs/phone2_app_safe_mode.png`。
   第一台 `ABUN6R6611023182` 已全部就绪。

---

## 11. 需要 Codex 复核的点

- `redeem_enrollment_code` 同槽位复用 `FarmDevice` 时，旧 `device_token` 是否在所有路径都失效（当前每次兑换轮换 `token_sha256`）。
- `_claim_batch` 的同进程锁 + MySQL 行锁，在多 worker 部署下是否仍满足「不重复领取」。
- 多设备状态接口的 `devices`/`slots` 结构是否满足后台后续扩展（设备日志/截图入口暂未做）。
- 管理端目前只展示占用数/上限，没有单独的多设备管理页（需求 4.5 只要求可查看）。
