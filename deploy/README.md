# GEOMonitor 生产部署

线上入口：

- 产品页：`https://geo.zs-sy.com/`
- 管理后台：`https://geo.zs-sy.com/admin/`

服务器目录：`/geomonitor`

```bash
cd /geomonitor
./deploy/bootstrap.sh
```

`bootstrap.sh` 会重新构建应用镜像、启动 MySQL/API 容器并同步 Nginx 路由。
数据库使用 Docker 卷 `geomonitor_mysql_data`，重复执行不会覆盖已有数据。

管理员首次随机密码保存在服务器 `/geomonitor/.admin_initial_password`（权限
`0600`），首次登录后应立即修改。

健康检查：

```bash
curl -fsS https://geo.zs-sy.com/api/health
```

## 服务器浏览器采集（网页版）

生产 Docker 镜像会安装 Playwright、Chromium 及其系统依赖，服务器端一键试采
使用无头 Chromium。分配采集页通过 `GET /api/collect-share/capabilities` 检测
运行时；可用时保留网页版入口，运行时损坏或显式关闭时只展示桌面组件入口。

`capabilities` 返回示例：

```json
{
  "server_browser": {
    "available": true,
    "enabled": true,
    "driver": "playwright",
    "reason": ""
  },
  "desktop": { "available": true }
}
```

浏览器和系统依赖已固化在镜像中，容器重建后仍可用。服务器端试采是无头模式；
访客首次登录应使用 Windows 桌面小组件或已有的持久 profile，不能依赖服务器容器
弹出可见登录窗口。

临时关闭入口可设置 `SERVER_BROWSER_ENABLED=0`（即使运行时装好了也不展示网页版）。

## 管理端「分配采集设置」

Windows 管理端登录后，侧边栏「分配采集设置」可维护采集小助手使用的 AI 平台：

- 平台列表含内置 10 个平台和自定义平台；内置平台代码不可修改。
- 新增/编辑写入 `platforms` + 当前品牌的 `brand_platform_configs`，不新增表。
- `chat_url`、`DOM 选择器`、`timeout`、`desktop_interval` 存在
  `execution_config`；试采成功后写入 `execution_config.verified_at`。
- 新增平台默认只在手动选择时生效；勾选「加入当前品牌默认采集平台」才会更新
  `brands.collect_platforms`。
- 停用平台只关品牌配置，不删除平台和历史回答；小助手重新连接时不再下发该平台。
- 一键试采在 **API 服务端** 用 Playwright 无头 Chromium 执行（不是 Windows
  客户端本地）；Docker 镜像已包含浏览器运行时。桌面组件采集不受影响。
- 权限：`/api/admin/collector/browser`、`/collector/platforms`、`/collector/try`
  映射到 `browser` 权限；新增平台额外要求超级管理员。

## 桌面采集小组件（本机采集）

分配采集工作台会提示参与者下载「AnswerBit 采集小组件」。安装包不随镜像构建
（需要 Windows 打包），请在本机构建后上传：

```powershell
# Windows 开发机，仓库根目录
powershell -ExecutionPolicy Bypass -File desktop\build.ps1
```

把生成的 `AnswerBitCollector.exe` 放到服务器：

- Docker 部署：`/geomonitor/data/downloads/AnswerBitCollector.exe`
  （compose 把宿主机 `./data` 挂到容器 `/app/backend/data`）
- 非 Docker 本地运行：`backend/data/downloads/AnswerBitCollector.exe`

也可以用环境变量指定绝对路径：`GEO_DESKTOP_INSTALLER=/geomonitor/data/downloads/AnswerBitCollector.exe`。

验证：`curl -fsS https://geo.zs-sy.com/api/collect-share/download/collector/info`
返回 `{"available": true, "version": "0.1.11", "sha256": "...", ...}` 即表示下载入口可用。
上传后可对比服务器文件与接口返回的 SHA-256：

```bash
sha256sum /geomonitor/data/downloads/AnswerBitCollector.exe
```
