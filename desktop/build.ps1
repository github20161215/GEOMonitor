# 构建「AnswerBit 采集小组件」Windows 便携版
# 用法：在仓库根目录执行  powershell -ExecutionPolicy Bypass -File desktop\build.ps1
$ErrorActionPreference = "Stop"

$desktop = Split-Path -Parent $MyInvocation.MyCommand.Path
$repo = Split-Path -Parent $desktop
Set-Location $desktop

Write-Host "[1/3] 安装依赖 …"
# 国内网络直连 PyPI 可能很慢；如不在国内可去掉 --index-url/--trusted-host
python -m pip install -r requirements.txt pyinstaller `
  --index-url https://mirrors.aliyun.com/pypi/simple/ `
  --trusted-host mirrors.aliyun.com

Write-Host "[2/3] PyInstaller 打包 …"
if (Test-Path "build") { Remove-Item "build" -Recurse -Force }
if (Test-Path "dist") { Remove-Item "dist" -Recurse -Force }
if (Test-Path "AnswerBitCollector.spec") { Remove-Item "AnswerBitCollector.spec" -Force }

python -m PyInstaller `
  --noconfirm --clean --onefile --windowed `
  --name AnswerBitCollector `
  --version-file "version_info.txt" `
  --add-data "ui;ui" `
  --add-data "../shared;shared" `
  --add-data "../scripts/farm_host_agent.py;scripts" `
  --paths ".." `
  --collect-all playwright `
  --collect-all patchright `
  --collect-all appium `
  --copy-metadata Appium-Python-Client `
  --copy-metadata selenium `
  --hidden-import playwright.sync_api `
  --hidden-import patchright.sync_api `
  --hidden-import greenlet `
  --hidden-import appium `
  --hidden-import appium.webdriver `
  --hidden-import appium.options.android `
  --hidden-import appium.webdriver.common.appiumby `
  main.py

Write-Host "[3/3] 复制到下载目录 …"
$outDir = Join-Path $repo "backend\data\downloads"
New-Item -ItemType Directory -Force -Path $outDir | Out-Null
Copy-Item "dist\AnswerBitCollector.exe" (Join-Path $outDir "AnswerBitCollector.exe") -Force

Write-Host ""
Write-Host "构建完成：$outDir\AnswerBitCollector.exe"
Write-Host "网页版工作台「下载桌面组件」即可直接下载。"
Write-Host "提示：首次运行 Windows SmartScreen 可能拦截，属于未签名程序的正常提示。"
