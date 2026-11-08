# AnswerBit GEO · MCP Server

把 AnswerBit 后台的 **风格画像 / 知识库 / 内容管理 / 回答记录 / 核验标准 / 商品卡**
六个模块暴露为 MCP 工具，
供 WorkBuddy 等 Agent 调用。所有请求都必须携带管理员在后台生成的 MCP 令牌。

## 线上连接（推荐）

生产环境已经部署独立的 `geomonitor-mcp` 服务，客户端直接使用 Streamable HTTP，不需要本机 Python 转发：

```text
URL:     https://geo.zs-sy.com/mcp
Transport: streamable-http
Header:  Authorization: Bearer <后台生成的 abmcp_ 令牌>
```

DeepSeek Harness 配置示例：

```yaml
- id: mcp-answerbit-geo
  name: '@deepseek-ai/dsh-mcp-client'
  config:
    serverName: answerbit-geo
    transport: streamable-http
    url: 'https://geo.zs-sy.com/mcp'
    headers:
      Authorization: 'Bearer <MCP_TOKEN>'
    toolCallTimeoutMs: 120000
```

线上服务通过 Docker 内网调用 `geomonitor-api`，不会与 API 主进程争用同一个事件循环。

## 1. 生成令牌

登录后台（`http://127.0.0.1:8088/admin/`）→ 左侧「MCP 接入」→「＋ 生成令牌」：

- 选择有效期（7 / 30 / 90 / 365 天 / 永久）
- 超级管理员可以指定归属管理员；普通管理员只能给自己生成
- 明文令牌**只显示一次**，复制后填到下面的 `ANSWERBIT_MCP_TOKEN`

令牌权限 = 归属管理员已有的栏目权限。MCP 会按令牌所有者的权限开放风格画像、知识库、
内容管理、回答记录、核验标准和商品卡等模块；没有对应栏目权限的模块会返回 403。

## 2. 本地 stdio 模式（兼容旧客户端）

```bash
"D:/installation program/Python310/python.exe" -m pip install -r mcp_server/requirements.txt
```

需要 Python 3.10+。线上 Streamable HTTP 服务由 `mcp_server/Dockerfile` 独立打包，不依赖 API 容器安装 `mcp`。

## 3. 自检

```bash
set ANSWERBIT_BASE_URL=http://127.0.0.1:8088
set ANSWERBIT_MCP_TOKEN=abmcp_xxxxxxxx
"D:/installation program/Python310/python.exe" mcp_server/answerbit_mcp.py --selftest
```

成功会打印管理员身份、令牌有效期和可用模块。

## 4. 在 WorkBuddy 中注册

编辑 `C:\Users\<你>\.workbuddy\mcp.json`，在 `mcpServers` 里加一条（不要覆盖已有条目）：

```json
{
  "mcpServers": {
    "answerbit-geo": {
      "command": "D:/installation program/Python310/python.exe",
      "args": ["D:/htdocs/Agent-Ai/Ai-answerbit/mcp_server/answerbit_mcp.py"],
      "env": {
        "ANSWERBIT_BASE_URL": "http://127.0.0.1:8088",
        "ANSWERBIT_MCP_TOKEN": "abmcp_替换成你的令牌",
        "PYTHONIOENCODING": "utf-8"
      }
    }
  }
}
```

> 路径含空格时按上面的写法把可执行文件和参数分开即可。
> 线上部署带子路径时，`ANSWERBIT_BASE_URL` 要写成 `https://geo.zs-sy.com/geomonitor`。

保存后到「连接器管理」右上角的自定义连接器入口，对新 server 点「信任」启用。

## 5. 工具清单（41 个）

| 模块 | 工具 |
|---|---|
| 身份 | `answerbit_ping`、`answerbit_meta` |
| 风格画像 | `answerbit_style_profile_list/get/create/update/delete` |
| 知识库 | `answerbit_knowledge_list/get/create/create_folder/update/delete` |
| 内容管理 | `answerbit_article_list/get/create/update/delete` |
| 回答记录 | `answerbit_record_list/get/import/update/judgement_update/delete/share_collect/share_shot` |
| 核验标准 | `answerbit_verification_get/update` |
| 参考格式 | `answerbit_article_format_get/update` |
| 商品卡 | `answerbit_product_card_list/get/stats/create/update/delete/import` |

所有列表工具都分页：`page`（从 1 开始）、`page_size`（默认 20，上限 200），
返回 `{list,total,page,page_size,has_more}`。

## 6. 归属与审计

- MCP 新建的数据自动写入 `owner_admin_id / owner_admin_name`，落在令牌所属管理员名下。
- 每次调用都会写 `mcp_operation_logs`：工具、模块、动作、参数摘要、状态、耗时、结果数、IP。
- 后台「MCP 接入」页可按管理员 / 模块 / 状态 / 关键词分页查看，也能点某个令牌只看它的记录。
- 令牌停用、过期，或所属管理员被停用，都会立即失效（401）。

## 7. 安全建议

- 令牌等同于该管理员的栏目权限，按人发放，不要共用。
- 明文只显示一次；遗失请删除后重新生成。
- 生产环境建议给 MCP 单独建一个权限最小化的管理员账号（只勾选需要的模块）。
- `mcp.json` 里是明文令牌，注意本机权限，不要提交到 Git。
