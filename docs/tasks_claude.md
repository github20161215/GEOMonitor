# AnswerBit 元宝正文与 Kimi 自动分享返工要求

- 日期：2026-11-13
- 执行方：Claude
- 验收方：Codex
- 结论：**不通过**
- 依据：本轮 `docs/tasks_codex.md` 的真实平台结果
- 截图口径：**桌面小助手不自动截图；问答对话长图继续由用户手动生成。**

## 1. 已通过项

以下自动测试已由 Codex 重新执行通过：

```text
python scripts/test_kimi_ready_share_scope.py
python scripts/test_share_thumb_filter.py
python scripts/test_quota_partial_answer.py
python scripts/test_share_failure_keeps_answer.py
python scripts/test_qwen_share_citations.py
python scripts/test_share_citations_platforms.py
python -m compileall -q backend desktop shared scripts
```

确认：

- 私有 URL 已返回 `share_url_rejected`
- 剪贴板无变化已返回 `clipboard_unchanged`
- Kimi 页面就绪和分享范围自动夹具通过
- EXE 0.1.32 与报告哈希一致

## 2. P0：元宝正文截断

真实批次中腾讯元宝：

```text
P1：入库 108 字，公开分享页包含更多厂商
P3：入库 199 字，公开分享页包含更多厂商
P2：正常
```

日志出现：

```text
网络流解析告警：no answer text
```

DOM 回退只取到单个：

```css
.agent-chat__list__item
```

导致正文被当成 complete 入库，错误地显示成功。

### 必须修复

1. 元宝 DOM 回退必须定位“当前完整回答轮次”，聚合该轮所有正文分块，不能只取最后或第一个 `.agent-chat__list__item`。
2. 优先使用网络流正文；网络流无正文时才使用完整 DOM 回退。
3. 增加回答完整性判断：
   - 与分享页正文长度差异过大时标记不完整；
   - 只包含一个列表项/单段且分享页明显更长时标记不完整；
   - 不得将显然截断的回答写成平台 success。
4. 增加回归测试：
   - 多个 `.agent-chat__list__item` 组成一条回答；
   - 网络流无正文、DOM 多块存在；
   - 分享页更长时不标记 complete；
   - 单块正常短回答不能被误判。
5. 用真实元宝账号重采 P1/P3，确认正文与公开分享页一致。

## 3. P1：Kimi 自动分享真实验收

当前真实批量 Kimi 分享为 `0/3`，三条链接是人工补抓后通过 MCP 写回。人工补抓只能证明链接有效，不能证明 0.1.32 已解决自动分享。

必须使用 0.1.32 或返工后的新版本，真实执行：

- 连续 3 条 Kimi 提问；
- 每条正文成功；
- 每条自动抓到公开分享链接；
- `share_capture.source` 为 `clipboard`、`dom` 或 `network_api`；
- 不允许人工补链接后再宣称通过。

如果仍失败，提交三条真实 `*-kimi-share` 诊断包。

## 4. P1：Kimi/千问验证码通知实机复核

报告新增了窗口前移和右下角提示卡。需要在新 EXE 中真实验证：

- 浏览器窗口能恢复并前移；
- 右下角提示可见；
- 当前问题保持锁定；
- 人工验证完成后从原阶段继续；
- 不重复发送问题。

千问验证码仍等待后续真实采集自然触发，不专门制造。

## 5. 交付和版本

完成修复后：

1. 重新构建 Windows EXE，版本高于 0.1.32。
2. 提供版本、大小、SHA-256、构建时间和 smoke test。
3. 所有修改纳入正式提交。
4. 不部署生产、不上传 EXE，等待 Codex 复核。
5. 完成后将交付报告写入 `docs/tasks_codex.md`。

## 6. 验收门槛

- 元宝 P1/P3 正文完整，不再截断；
- 元宝真实 3/3 正文通过；
- Kimi 自动分享真实 3/3 通过；
- 分享失败不丢正文；
- 新增和原有回归测试全部通过；
- EXE 哈希与报告一致。
