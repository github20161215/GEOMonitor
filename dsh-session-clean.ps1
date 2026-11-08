<#
.SYNOPSIS
  清理 DeepSeek Harness 本地会话文件（sessions 事件日志 + projcache 列表缓存 + workspace.json 索引）。

.DESCRIPTION
  DSH 的会话日志后端没有删除接口，sessions 目录只增不减；UI 侧只有「归档」。
  因此要真正删干净，必须：
    1) 先完全退出 DeepSeek Harness（进程持有写锁，没退出删了也会被立刻重建）；
    2) 删 sessions\<项目>\session-* 事件日志；
    3) 删 storages\session_projcache\sessions\session-*.json 列表缓存；
    4) 从 storages\workspace.json 里摘掉对应 sessionId，否则重启后仍会出现在列表里。

  本脚本默认先打包备份，再删除，再修 workspace.json。

.PARAMETER SessionId
  只处理指定会话，例如 -SessionId session-33bcfa84-3598-4998-9d9d-15d4cc1a3ce0。
  不传 = 处理范围内全部会话。

.PARAMETER WorkspacePath
  只处理某个工作区（按 workspace.json 里的 path 精确匹配）。不传 = 全部工作区。

.PARAMETER BackupDir
  备份输出目录，默认 桌面\dsh-session-backup。

.PARAMETER StopApp
  检测到 DeepSeek Harness 仍在运行时就地结束进程（默认拒绝执行，避免删到一半被进程写回）。

.PARAMETER NoBackup
  跳过备份（不建议）。

.EXAMPLE
  # 先看会发生什么，不实际改动
  .\dsh-session-clean.ps1 -WhatIf

.EXAMPLE
  # 退出 DSH 后，清空所有工作区的全部会话
  .\dsh-session-clean.ps1

.EXAMPLE
  # 只删一个会话
  .\dsh-session-clean.ps1 -SessionId session-c4b0c662-d4c7-472e-b791-f97e06947168

.NOTES
  删除不可恢复（除非有备份）。当前正在对话的这个会话只能退出应用后删。
#>
[CmdletBinding(SupportsShouldProcess = $true, ConfirmImpact = 'High')]
param(
  [string[]]$SessionId = @(),
  [string]$WorkspacePath = '',
  [string]$BackupDir = (Join-Path ([Environment]::GetFolderPath('Desktop')) 'dsh-session-backup'),
  [switch]$StopApp,
  [switch]$NoBackup
)

$ErrorActionPreference = 'Stop'
$root        = Join-Path $env:USERPROFILE '.dsh'
$sessionsDir = Join-Path $root 'sessions'
$cacheDir    = Join-Path $root 'storages\session_projcache\sessions'
$wsFile      = Join-Path $root 'storages\workspace.json'

function Write-Step($msg) { Write-Host "  $msg" }
function Write-Head($msg) { Write-Host ""; Write-Host $msg -ForegroundColor Cyan }

# ---------- 0. 前置检查 ----------
Write-Head '[0] 环境检查'
if (-not (Test-Path $root))        { throw "找不到 DSH 数据目录：$root" }
if (-not (Test-Path $wsFile))      { throw "找不到 workspace.json：$wsFile" }

$app = @(Get-Process -Name 'DeepSeek Harness' -ErrorAction SilentlyContinue)
if ($app.Count -gt 0) {
  if ($StopApp) {
    if ($PSCmdlet.ShouldProcess("DeepSeek Harness（$($app.Count) 个进程）", '结束进程')) {
      $app | Stop-Process -Force
      Start-Sleep -Seconds 2
      Write-Step "已结束 $($app.Count) 个 DeepSeek Harness 进程"
    }
  } else {
    throw "DeepSeek Harness 仍在运行（$($app.Count) 个进程）。请先完全退出（托盘图标 → 退出），或加 -StopApp。"
  }
} else {
  Write-Step '未检测到运行中的 DeepSeek Harness'
}

# ---------- 1. 读索引，定范围 ----------
Write-Head '[1] 读取 workspace.json'
$ws = Get-Content $wsFile -Raw -Encoding UTF8 | ConvertFrom-Json
$model = $ws.tables.workspaces
if (-not $model) { throw 'workspace.json 结构异常：缺少 tables.workspaces' }

$targets = @()
foreach ($wsId in @($model.PSObject.Properties.Name)) {
  $w = $model.$wsId
  if ($WorkspacePath -and ($w.path -ne $WorkspacePath)) { continue }
  $ids = @($w.sessionIds)
  foreach ($id in $ids) {
    if ($SessionId.Count -gt 0 -and ($SessionId -notcontains $id)) { continue }
    $targets += [pscustomobject]@{ WorkspaceId = $wsId; WorkspacePath = $w.path; SessionId = $id }
  }
}

if ($targets.Count -eq 0) {
  Write-Step '范围内没有可处理的会话，退出。'
  return
}
Write-Step "待处理会话 $($targets.Count) 个："
$targets | ForEach-Object { Write-Step ("  - {0}  ({1})" -f $_.SessionId, $_.WorkspacePath) }

# 找磁盘上实际存在的目录
$found = @()
foreach ($t in $targets) {
  $dir = Get-ChildItem $sessionsDir -Directory -ErrorAction SilentlyContinue |
         ForEach-Object { Get-ChildItem $_.FullName -Directory -ErrorAction SilentlyContinue } |
         Where-Object { $_.Name -eq $t.SessionId } | Select-Object -First 1
  $found += [pscustomobject]@{
    SessionId = $t.SessionId
    WorkspacePath = $t.WorkspacePath
    Dir = $dir
    Cache = Join-Path $cacheDir ($t.SessionId + '.json')
  }
}

# ---------- 2. 备份 ----------
if (-not $NoBackup) {
  Write-Head '[2] 备份'
  $stamp = Get-Date -Format 'yyyyMMdd-HHmmss'
  $dest  = Join-Path $BackupDir $stamp
  if ($PSCmdlet.ShouldProcess($dest, '创建备份')) {
    New-Item -ItemType Directory -Path $dest -Force | Out-Null
    foreach ($f in $found) {
      if ($f.Dir)   { Copy-Item $f.Dir.FullName   -Destination $dest -Recurse -Force }
      if (Test-Path $f.Cache) { Copy-Item $f.Cache -Destination $dest -Force }
    }
    Copy-Item $wsFile -Destination (Join-Path $dest 'workspace.json') -Force
    Write-Step "备份已存到：$dest"
  }
}

# ---------- 3. 删除事件日志与缓存 ----------
Write-Head '[3] 删除会话文件'
foreach ($f in $found) {
  if ($f.Dir) {
    if ($PSCmdlet.ShouldProcess($f.Dir.FullName, '删除会话事件日志')) {
      $size = (Get-ChildItem $f.Dir.FullName -Recurse -File -ErrorAction SilentlyContinue |
               Measure-Object Length -Sum).Sum
      Remove-Item $f.Dir.FullName -Recurse -Force
      Write-Step ("删除 {0}  ({1:N0} bytes)" -f $f.Dir.Name, $size)
    }
  } else {
    Write-Step ("跳过 {0}：磁盘上没有对应目录" -f $f.SessionId)
  }

  if (Test-Path $f.Cache) {
    if ($PSCmdlet.ShouldProcess($f.Cache, '删除列表缓存')) {
      Remove-Item $f.Cache -Force
      Write-Step ("删除缓存 {0}" -f (Split-Path $f.Cache -Leaf))
    }
  }
}

# ---------- 4. 修 workspace.json ----------
Write-Head '[4] 修 workspace.json 索引'
$remove = @($found | ForEach-Object { $_.SessionId })
$changed = $false
foreach ($wsId in @($model.PSObject.Properties.Name)) {
  $w = $model.$wsId
  foreach ($prop in @('sessionIds', 'archivedSessionIds', 'pinnedSessionIds')) {
    if (-not $w.PSObject.Properties.Name.Contains($prop)) { continue }
    $before = @($w.$prop)
    if ($prop -eq 'sessionIds') {
      $after = @($before | Where-Object { $remove -notcontains $_ })
    } else {
      $after = @($before | Where-Object { $remove -notcontains $_ })
    }
    if (($before -join '|') -ne ($after -join '|')) {
      $w.$prop = $after
      $changed = $true
    }
  }
  if ($w.PSObject.Properties.Name.Contains('updatedAt')) {
    $w.updatedAt = (Get-Date).ToUniversalTime().ToString('yyyy-MM-ddTHH:mm:ss.fffZ')
  }
}

$global = $ws.global
if ($global) {
  foreach ($prop in @('archivedSessionIds', 'pinnedSessionIds')) {
    if (-not $global.PSObject.Properties.Name.Contains($prop)) { continue }
    $before = @($global.$prop)
    $after  = @($before | Where-Object { $remove -notcontains $_ })
    if (($before -join '|') -ne ($after -join '|')) { $global.$prop = $after; $changed = $true }
  }
}

if ($changed) {
  if ($PSCmdlet.ShouldProcess($wsFile, '写回 workspace.json')) {
    $json = $ws | ConvertTo-Json -Depth 20
    [System.IO.File]::WriteAllText($wsFile, $json, (New-Object System.Text.UTF8Encoding($false)))
    Write-Step 'workspace.json 已更新'
  }
} else {
  Write-Step 'workspace.json 无需改动'
}

# ---------- 5. 汇总 ----------
Write-Head '[5] 完成'
$left = @(Get-ChildItem $sessionsDir -Directory -ErrorAction SilentlyContinue |
          ForEach-Object { Get-ChildItem $_.FullName -Directory -ErrorAction SilentlyContinue })
Write-Step ("剩余会话目录 {0} 个" -f $left.Count)
if (-not $NoBackup -and (Test-Path $BackupDir)) {
  $latest = Get-ChildItem $BackupDir -Directory | Sort-Object LastWriteTime -Descending | Select-Object -First 1
  if ($latest) { Write-Step "如需回滚，把备份目录内容拷回：$($latest.FullName)" }
}
