@echo off
chcp 936 >nul
title AnswerBit GEO 数据后台 - 接口服务
cd /d "%~dp0"

set "PY=D:\installation program\Python310\python.exe"
set "PORT=8088"
set "URL=http://127.0.0.1:8088/app/"
set "ADMIN_URL=http://127.0.0.1:8088/admin/"

if not exist "%PY%" set "PY=python"

echo ============================================================
echo   AnswerBit GEO 数据后台 (answerbit_geo) - 接口服务
echo ------------------------------------------------------------
echo   数据库 : 本地 MySQL84 端口 127.0.0.1:3306   库 answerbit_geo
echo   页面   : http://127.0.0.1:8088/app/
echo   后台   : http://127.0.0.1:8088/admin/
echo   文档   : http://127.0.0.1:8088/docs
echo   健康   : http://127.0.0.1:8088/api/health
echo ------------------------------------------------------------
echo   重启机制 : 启动前自动结束占用 8088 的旧进程，确保加载最新代码
echo   关闭本窗口 = 停止服务
echo ============================================================
echo.

if not exist "backend\app\main.py" (
    echo [错误] 当前目录下没有 backend\app\main.py
    echo        请把本脚本放在 Ai-answerbit 项目根目录后运行。
    echo.
    pause
    exit /b 1
)

echo [1/4] 检查 Python 与依赖 ...
"%PY%" --version >nul 2>&1
if errorlevel 1 (
    echo [错误] 找不到可用的 Python: %PY%
    echo        请安装 Python 3.10+ 或修改本脚本顶部的 PY 路径。
    echo.
    pause
    exit /b 1
)
"%PY%" -c "import fastapi,uvicorn,sqlalchemy,pymysql,dotenv" >nul 2>&1
if errorlevel 1 (
    echo       缺少依赖, 现在按 backend\requirements.txt 安装 ...
    echo.
    "%PY%" -m pip install -r "backend\requirements.txt"
    "%PY%" -c "import fastapi,uvicorn,sqlalchemy,pymysql,dotenv" >nul 2>&1
    if errorlevel 1 (
        echo.
        echo [错误] 依赖安装失败, 请手动执行:
        echo        "%PY%" -m pip install -r "backend\requirements.txt"
        echo.
        pause
        exit /b 1
    )
)
echo       依赖 OK
echo.

echo [2/4] 检查 MySQL84 服务 (127.0.0.1:3306) ...
netstat -ano | findstr /C:":3306 " | findstr /C:"LISTENING" >nul
if errorlevel 1 (
    echo [警告] 3306 端口没有监听, 本地 MySQL84 服务可能未启动
    echo        请先启动 MySQL84 服务, 或检查 backend\.env 里的连接配置
    echo        仍会尝试启动接口服务, 但数据库相关操作会失败
) else (
    echo       MySQL 端口正常
)
echo.

echo [3/4] 结束占用 8088 端口的旧进程 ...
set "KILLED="
for /f "tokens=5" %%a in ('netstat -ano ^| findstr /C:":8088 " ^| findstr /C:"LISTENING"') do (
    if not "%%a"=="0" (
        echo       停止旧进程 PID=%%a
        taskkill /F /PID %%a >nul 2>&1
        set "KILLED=1"
    )
)
if not defined KILLED echo       没有旧进程占用 8088

set /a TRIES=0
:waitport
netstat -ano | findstr /C:":8088 " | findstr /C:"LISTENING" >nul
if errorlevel 1 goto portfree
set /a TRIES+=1
if %TRIES% GEQ 12 (
    echo.
    echo [错误] 8088 端口仍被占用, 无法启动
    echo        请手动结束占用该端口的进程后重试, 当前占用情况:
    netstat -ano ^| findstr /C:":8088 " ^| findstr /C:"LISTENING"
    echo.
    pause
    exit /b 1
)
ping -n 1 -w 500 127.0.0.1 >nul
goto waitport
:portfree
echo       端口 8088 已释放
echo.

echo [4/4] 启动接口服务 ...
for /f "delims=" %%F in ('dir /b /o-d /s "backend\app\*.py" 2^>nul') do (
    echo       最近改动的后端文件: %%~nxF  ^(%%~tF^)
    goto :serverstart
)
:serverstart
echo.
cd /d "%~dp0backend"
start "" /b "%PY%" -c "import time,webbrowser;time.sleep(3);webbrowser.open(r'%URL%')"
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 8088

echo.
echo 服务已停止。
pause
