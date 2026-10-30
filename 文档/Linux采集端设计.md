# Linux 采集端设计（v1 · 2026-10-28）

> 对应 tasks.md §9.28。目标：让「API 通道」和「浏览器通道」成为两个**可分开报告、可互相校准**的口径，
> 而不是两套不可比的数字；并把浏览器采集迁移到 Linux 所需的环境/账号/生命周期规范定下来。

## 0. 本期范围与非目标

**做**：surface 维度落库、API/浏览器校准工具、失败分类与人工介入、patchright 持久 context、Linux 部署规范。

**不做**（含触发条件，满足才做）：

| 不做的事 | 触发条件 |
|---|---|
| nodriver 重写驱动层 | patchright + 环境治理后仍被稳定挑战（连续多日 captcha/403） |
| worker 拆分 + Redis/DB job store | 定时调度部署到 Linux、需要跨进程看任务进度时 |
| 浏览器网络响应拦截通道（`page.on("response")`） | DOM 卡片解析频繁失效、需要拿引用顺序时 |
| 按 provider 的引用结构 normalizer | 接入 OpenAI Responses / Gemini grounding 等嵌套引用结构时 |

## 1. 双通道与 surface 维度

| | API 通道 (collector_http) | 浏览器通道 (collector_browser) |
|---|---|---|
| surface | `api` | `browser` |
| 拿到 | 正文、提及、部分平台结构化引用 | 正文、信源卡、商品卡、渲染形态 |
| 定位 | 铺量（校准通过后） | 真值（用户实际看到的） |

**关键认知**：API 的回答 ≠ 消费端网页的回答（系统提示、联网工具、模型版本/路由、登录态个性化、A/B）。
API 的提及率是 **API surface 的独立指标**，不是浏览器真值的放大版。

方法论铁律：
1. API / browser **不混算**；合并口径必须显式声明并附校准结论。
2. 同一提问重复 N 次，**报分布不报单次**。
3. fresh（未登录）与 logged-in 是两个观测对象，分开跑、分开报。
4. 浏览器「用户看到的」依赖 profile/login/region/IP——持久 profile 是「某个登录用户」的视图，不是所有用户。

### 校准流程（app/calibrate.py，不写业务库）

```bash
cd backend
python -m app.calibrate --brand <brand_id> --platform qwen --limit 10 --runs 3
```

- 同一批提问，API/浏览器各跑 N 次，报告落 `data/calibration/<平台>-<时间戳>.json`
- 指标：品牌集合 Jaccard、目标品牌提及一致性 κ(Cohen)、正文相似度、信源域名 Jaccard
- **通过线：κ ≥ 0.6 且 品牌 Jaccard 均值 ≥ 0.5 且 提及一致率 ≥ 0.8** → API 可铺量（对外数字仍标注 surface）
- 未通过 → 两通道分开报；排查差异来源（联网开关 / 模型版本 / 个性化）
- 遇风控/登录失效立即整体中止（与采集同规则），绝不硬跑

## 2. 数据模型扩展（answer_records 新增 10 列，migrate 启动自动补）

| 列 | 含义 | 写入方 |
|---|---|---|
| surface | api / browser / demo / ''(历史数据) | 所有通道 |
| login_state | fresh / logged_in | browser |
| profile_id | 浏览器 profile 目录名（账号隔离） | browser |
| proxy_id | 出口代理标识（sticky） | 规划 |
| model_version | API 模型名 | http |
| region | 采集地区 | 规划 |
| run_id | 一次采集任务的标识 | 所有入口 |
| parser_version | 解析器版本（离线重解析依据） | 所有通道 |
| raw_html_path / screenshot_path | 原始物料落盘路径 | browser（截图已接，HTML 规划） |

`metrics._apply_filters` 已支持 `surface` 过滤；`/api/records?surface=browser` 可按通道查明细。

## 3. 原始物料与 parser 契约（规划）

- 落盘：`data/raw/<brand_id>/<date>/<record_id>/{answer.html, response.json, shot.png}`
- `parser_version` 常量在 `collector.PARSER_VERSION`；解析逻辑升级时递增，支持对 raw 物料离线重解析
- 信源解析与隐身引擎解耦：换 patchright/nodriver 不改信源解析代码

## 4. 失败分类与人工介入（app/failures.py）

| code | 含义 | 处置 |
|---|---|---|
| captcha | 滑块/选图/语义验证 | **HARD_STOP**：停止本轮 + Issue 告警 |
| login_expired | 登录态失效 | **HARD_STOP**：停止本轮 + Issue 告警 |
| selector | 选择器/页面结构漂移 | 计数，继续下一条 |
| timeout / network / http_403 / http_auth / http_5xx / empty / unknown | 传输与环境类 | 计数，继续 |

- `run_collection` / `run_single_prompt` 统计 `errors_by_type`，日志行带分类标签
- **绝不盲目重试 HARD_STOP 类**——重试只会加重风控、加速账号报废
- 告警落 `issues` 表（severity=critical, issue_type=collection），管理台可见

## 5. 浏览器通道规范（patchright 持久 context）

- **patchright 优先**（Playwright 反检测分支，同 API），未安装自动退回 playwright
- **真实 Chrome**：`channel="chrome"`（系统 Chrome，真 TLS 指纹），启动失败退回内置 chromium
- **持久 profile**：`execution_config.profile_dir` → `launch_persistent_context(user_data_dir=…, no_viewport=True)`，
  登录态/IndexedDB/设备缓存跨重启保留；旧 `storage_state` 路径保留兼容
- **headless 默认 false**（配置可覆盖）；不自定义 viewport/UA（patchright 官方建议，避免不一致暴露）
- **context 跨回答复用**：一次 run 只启停一次浏览器（旧实现每条回答启停一次，成本高且丢 cookie）；
  适配器新增 `close()`，`run_collection` / `run_single_prompt` / 探针 / 校准的 finally 统一释放
- 平台切换（不同 profile/chat_url）自动重建 context；串行使用，不并发共享

## 6. Linux 部署规范

依赖（Debian/Ubuntu）：

```bash
apt install -y google-chrome-stable xvfb fonts-noto-cjk tzdata
pip install patchright && patchright install chromium   # chromium 仅作兜底
```

启动：

```bash
Xvfb :99 -screen 0 1920x1080x24 &
DISPLAY=:99 TZ=Asia/Shanghai LANG=zh_CN.UTF-8 python -m uvicorn app.main:app --host 0.0.0.0 --port 8088
# 或 xvfb-run -a -s "-screen 0 1920x1080x24" python -m app.collector_browser run --platform qwen ...
```

要点：
- **非 root 运行**；尽量不用 `--no-sandbox`。Docker 里 Chrome sandbox 需额外配置
  （`--cap-add=SYS_ADMIN` 或自定义 seccomp），二选一，不要图省事全关
- **中文字体必须装**（fonts-noto-cjk）：不装则 canvas 渲染异常——既是指纹不一致也会坏页
- TZ/locale 必须 `Asia/Shanghai` / `zh_CN.UTF-8`（容器默认 UTC 是明显不一致信号）
- Xvfb 是**软件渲染**：canvas/WebGL 指纹与真机可能不同，上线前先实测 canvas hash 与目标页可读性
- profile 目录挂**持久卷**（不要 tmpfs）

## 7. 账号 / profile / 代理

- **每账号每平台一个 profile，串行使用**；复用 context，不并发共享
- **首次登录必须在 Linux worker 内、走同一代理同一地区完成**；
  禁止把 Windows 生成的 storage_state/profile 直接搬过去（设备/IP/指纹不一致会立即失效）
- 代理用**静态住宅/ISP，同账号 sticky 固定出口**；不要频繁轮换（换 IP 本身是风控信号）
- 准备 **kill switch**：风控连续触发时一键停采（当前=停止触发采集任务；接调度后加总开关）
- 合规：消费端浏览器自动化有账号/ToS 风险——账号隔离、低频串行、仅限授权监测范围

## 8. 迁移路径

1. **本期**：surface + 校准 + 失败分类 + patchright 持久 context（Windows 本机即可跑）
2. **下一步**：按校准结论决定各平台 API 可否铺量；信源/商品卡解析按平台补选择器
3. **部署 Linux**：按 §6 建容器/服务，worker 内完成首次登录，试采 → 小流量 → 全量
4. **定时调度上线前**：先落 Redis/DB job store（替换内存 job dict，带 run_id/进度/取消/重试/幂等），再拆独立 worker
