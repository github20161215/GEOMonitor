# 2026-11-15 P2 返工最终验收报告

- 验收方：Codex
- 交付方：Claude
- 总体结论：**通过。上一轮唯一的 P2 测试可复现性问题已修复，未发现新的代码或回归问题。**

## 一、验收结果

| 项目 | 结论 | 说明 |
|---|---|---|
| 浏览器启动公共模块 | PASS | `launch_chromium()` 优先使用 Playwright Chromium，缺失时回退系统 Chrome |
| Android Tab UI 原命令 | PASS | 未注入 `executable_path`，直接运行通过 |
| 回退逻辑单测 | PASS | 覆盖主路径、候选顺序、`headless` 透传和全部缺失时的失败提示 |
| P1-1 信源链接安全 | PASS | 公共启动模块接入后安全测试仍通过 |
| Helper 发布文档 | PASS | 控制字符检查通过 |
| P0-2 / 桌面回归 | PASS | 关联测试无回归 |

## 二、实测输出

按要求在未注入 `executable_path` 的情况下直接执行：

```text
collect android tab ui: OK
```

其余实测：

```text
browser launch fallback: OK
admin answer link safety: OK
release docs clean: OK (36 files)
batch summary fallback: OK
desktop android host: OK
desktop preflight: OK
admin inline JS syntax: OK
```

## 三、代码复核

### 1. 公共回退

`scripts/browser_launch.py` 的行为符合要求：

1. 先调用 Playwright 自带 Chromium；
2. 失败后按 Program Files、Program Files (x86)、LocalAppData 顺序查找系统 Chrome；
3. 保持传入的 `headless` 参数；
4. 全部不可用时抛 `RuntimeError`，包含 Playwright 安装命令和原始异常。

### 2. 测试接入

以下两个脚本已统一复用公共入口：

- `backend/scripts/test_collect_android_tab_ui.py`；
- `scripts/test_admin_answer_link_safety.py`。

`test_collect_android_tab_ui.py` 保留全部页面断言，没有跳过 UI 验证。

### 3. APK

本轮未重新构建 APK，产物保持不变：

```text
size:    2,840,473 bytes
sha256:  9d70eaef3ccfa8828800abd665f97e8128f32bdb406adde7ad9e28a62ea68cb5
```

与既有 `.sha256` 和发布说明一致。

## 四、后续事项

没有新的 Claude 开发需求。

以下事项仍需用户明确决定或授权：

- 227 旧 41 批次下 205 个 `assigned` FarmJob 的物理删除；
- 本地代码提交 Git；
- 两台生产服务器部署本轮修复。

## 五、最终结论

本轮 P2 返工可以关闭。
