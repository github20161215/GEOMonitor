@echo off
setlocal EnableExtensions EnableDelayedExpansion
title AnswerBit Android App Automation Environment

set "SCRIPT_FILE=%~f0"
set "RUN_MODE=%~1"
set "PAUSE_MODE=%~2"
if /I "%RUN_MODE%"=="--no-pause" (
    set "PAUSE_MODE=--no-pause"
    set "RUN_MODE="
)

set "DOC_DIR=%~dp0"
set "LOG_FILE=%DOC_DIR%app_environment_install.log"
set "INSTALL_ERRORS=0"
set "UIA2_VERSION=4.2.9"

>>"%LOG_FILE%" echo.
>>"%LOG_FILE%" echo [%date% %time%] start mode=%RUN_MODE%

echo ============================================================
echo AnswerBit Android App Automation Environment Installer
echo ============================================================
echo.
echo Required components:
echo   1. Node.js 20+
echo   2. JDK 17+
echo   3. Android Platform Tools adb
echo   4. Appium 2
echo   5. UiAutomator2 Driver %UIA2_VERSION% ^(Appium 2 compatible^)
echo.
echo Notes:
echo   - Appium and adb are installed on this Windows computer.
echo   - They are not installed on the Android phone.
echo   - No production database is modified.
echo   - No collection task is started.
echo.

if /I "%RUN_MODE%"=="--check" goto CHECK_ONLY
if /I "%RUN_MODE%"=="--install" goto START_ELEVATION
if /I "%RUN_MODE%"=="--elevated" goto INSTALL
goto PRE_CHECK

:PRE_CHECK
call :REFRESH_PATH
echo ============================================================
echo Environment check only - nothing has been installed yet
echo ============================================================
call :SHOW_ENV_STATUS
echo.

if "!MISSING_COUNT!"=="0" (
    echo [OK] All required components are installed.
    goto PRE_CHECK_DONE
)

echo [ACTION REQUIRED] !MISSING_COUNT! component^(s^) missing or incompatible.
choice /C YN /N /M "Continue installation? [Y=yes, N=no] "
if errorlevel 2 goto PRE_CHECK_CANCELLED

echo.
echo Requesting administrator permission...
goto START_ELEVATION

:PRE_CHECK_CANCELLED
echo.
echo Cancelled. Nothing was installed or changed.
>>"%LOG_FILE%" echo [%date% %time%] cancelled by user
if /I not "%PAUSE_MODE%"=="--no-pause" pause
exit /b 0

:PRE_CHECK_DONE
if /I not "%PAUSE_MODE%"=="--no-pause" pause
exit /b 0

:CHECK_ONLY
call :REFRESH_PATH
echo ============================================================
echo Environment check only - nothing will be installed
echo ============================================================
call :SHOW_ENV_STATUS
echo.
if "!MISSING_COUNT!"=="0" (
    echo [RESULT] READY
    set "CHECK_RESULT=0"
) else (
    echo [RESULT] !MISSING_COUNT! component^(s^) missing or incompatible.
    set "CHECK_RESULT=1"
)
>>"%LOG_FILE%" echo [%date% %time%] check complete missing=!MISSING_COUNT!
if /I not "%PAUSE_MODE%"=="--no-pause" pause
exit /b !CHECK_RESULT!

:START_ELEVATION
fltmc >nul 2>&1
if not errorlevel 1 goto INSTALL

echo Requesting administrator permission. Choose Yes in the Windows prompt.
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "try { Start-Process -FilePath $env:SCRIPT_FILE -ArgumentList '--elevated' -Verb RunAs -ErrorAction Stop; exit 0 } catch { Write-Host ('Cannot elevate: ' + $_.Exception.Message); exit 1 }"
if errorlevel 1 (
    echo [ERROR] Administrator permission was not granted.
    echo Right-click this file and select Run as administrator.
    goto END_FAIL
)
exit /b 0

:INSTALL
call :REFRESH_PATH

where winget >nul 2>&1
if errorlevel 1 (
    echo [ERROR] winget was not found.
    echo Install or update App Installer from Microsoft Store, then retry.
    set "INSTALL_ERRORS=1"
    goto POST_INSTALL_CHECK
)

echo.
echo [1/5] Check Node.js 20+
set "NODE_OK=0"
where node >nul 2>&1
if not errorlevel 1 (
    set "NODE_MAJOR="
    for /f "tokens=1 delims=." %%V in ('node -v 2^>nul') do set "NODE_MAJOR=%%V"
    if defined NODE_MAJOR set "NODE_MAJOR=!NODE_MAJOR:v=!"
    if defined NODE_MAJOR if !NODE_MAJOR! GEQ 20 set "NODE_OK=1"
)
if "!NODE_OK!"=="1" (
    for /f "delims=" %%V in ('node -v') do echo [OK] Node.js %%V already installed. Skipped.
) else (
    echo [INSTALL] Node.js LTS
    winget install --id OpenJS.NodeJS.LTS --exact --source winget --silent ^
      --accept-package-agreements --accept-source-agreements
    if errorlevel 1 set "INSTALL_ERRORS=1"
    call :REFRESH_PATH
)

echo.
echo [2/5] Check JDK 17+
set "JDK_OK=0"
where javac >nul 2>&1
if not errorlevel 1 (
    set "JDK_MAJOR="
    for /f "tokens=2 delims= " %%V in ('javac -version 2^>^&1') do (
        for /f "tokens=1 delims=." %%M in ("%%V") do set "JDK_MAJOR=%%M"
    )
    if defined JDK_MAJOR if !JDK_MAJOR! GEQ 17 set "JDK_OK=1"
)
if "!JDK_OK!"=="1" (
    echo [OK] JDK already installed. Skipped.
) else (
    echo [INSTALL] Eclipse Temurin JDK 17
    winget install --id EclipseAdoptium.Temurin.17.JDK --exact --source winget --silent ^
      --accept-package-agreements --accept-source-agreements
    if errorlevel 1 set "INSTALL_ERRORS=1"
    call :REFRESH_PATH
)

if not defined JAVA_HOME (
    for /d %%J in ("%ProgramFiles%\Eclipse Adoptium\jdk-17*") do set "JAVA_HOME=%%~fJ"
)
if defined JAVA_HOME (
    set "PATH=!JAVA_HOME!\bin;!PATH!"
    setx JAVA_HOME "!JAVA_HOME!" >nul
    echo [ENV] JAVA_HOME=!JAVA_HOME!
)

echo.
echo [3/5] Check Android Platform Tools adb
where adb >nul 2>&1
if not errorlevel 1 (
    echo [OK] adb already installed. Installation skipped.
    call :PREPARE_ANDROID_SDK
) else (
    echo [INSTALL] Android SDK Platform Tools
    winget install --id Google.PlatformTools --exact --source winget --silent ^
      --accept-package-agreements --accept-source-agreements
    if errorlevel 1 set "INSTALL_ERRORS=1"
    call :REFRESH_PATH
    where adb >nul 2>&1
    if errorlevel 1 (
        echo [ERROR] adb is still unavailable after installation.
        set "INSTALL_ERRORS=1"
    ) else (
        call :PREPARE_ANDROID_SDK
    )
)

echo.
echo [4/5] Check Appium 2
where npm >nul 2>&1
if errorlevel 1 (
    echo [ERROR] npm was not found. Appium cannot be installed.
    set "INSTALL_ERRORS=1"
    goto POST_INSTALL_CHECK
)

set "APPIUM_OK=0"
where appium >nul 2>&1
if not errorlevel 1 (
    set "APPIUM_MAJOR="
    for /f "tokens=1 delims=." %%V in ('appium -v 2^>nul') do set "APPIUM_MAJOR=%%V"
    if "!APPIUM_MAJOR!"=="2" set "APPIUM_OK=1"
)
if "!APPIUM_OK!"=="1" (
    for /f "delims=" %%V in ('appium -v') do echo [OK] Appium %%V already installed. Skipped.
) else (
    echo [INSTALL] Appium 2
    call npm install -g appium@2 --no-audit --no-fund
    if errorlevel 1 (
        echo [ERROR] Appium installation failed.
        set "INSTALL_ERRORS=1"
    ) else (
        echo [OK] Appium installation completed.
    )
)

set "NPM_PREFIX="
for /f "usebackq delims=" %%N in (`npm config get prefix 2^>nul`) do set "NPM_PREFIX=%%N"
if defined NPM_PREFIX (
    set "PATH=!NPM_PREFIX!;!PATH!"
    call :ADD_USER_PATH "!NPM_PREFIX!"
)

echo.
echo [5/5] Check UiAutomator2 Driver %UIA2_VERSION%
where appium >nul 2>&1
if errorlevel 1 (
    echo [ERROR] appium command is unavailable.
    set "INSTALL_ERRORS=1"
    goto POST_INSTALL_CHECK
)

call :GET_DRIVER_VERSION
if /I not "!DRIVER_VERSION!"=="%UIA2_VERSION%" (
    if defined DRIVER_VERSION (
        echo [REMOVE] Incompatible UiAutomator2 Driver !DRIVER_VERSION!
        call appium driver uninstall uiautomator2
    )
    echo [INSTALL] UiAutomator2 Driver %UIA2_VERSION%
    call appium driver install uiautomator2@%UIA2_VERSION%
    if errorlevel 1 (
        echo [ERROR] UiAutomator2 Driver installation failed.
        set "INSTALL_ERRORS=1"
    ) else (
        echo [OK] UiAutomator2 Driver installed.
    )
) else (
    echo [OK] UiAutomator2 Driver %UIA2_VERSION% already installed. Skipped.
)

:POST_INSTALL_CHECK
call :REFRESH_PATH
if defined NPM_PREFIX set "PATH=!NPM_PREFIX!;!PATH!"
if defined JAVA_HOME set "PATH=!JAVA_HOME!\bin;!PATH!"
if defined ANDROID_HOME set "PATH=!ANDROID_HOME!\platform-tools;!PATH!"

echo.
echo ============================================================
echo Final environment status
echo ============================================================
call :SHOW_ENV_STATUS

echo.
where appium >nul 2>&1
if not errorlevel 1 (
    echo Appium Doctor:
    call appium driver doctor uiautomator2
    echo.
    echo [INFO] For USB physical-device automation, adb + JDK + UiAutomator2 are required.
    echo [INFO] emulator, apkanalyzer, ffmpeg and gstreamer warnings are optional.
)

echo.
echo Android devices:
where adb >nul 2>&1
if not errorlevel 1 (
    adb devices -l
) else (
    echo [MISSING] adb
)

echo.
echo Log file: %LOG_FILE%
echo.
echo Next steps:
echo   1. Enable Developer options and USB debugging on the phone.
echo   2. Connect the phone by USB and approve the debugging prompt.
echo   3. Run: adb devices -l
echo   4. Install the AnswerBit Helper APK.
echo   5. Complete docs\farm-phase0-checklist.md.

set "FINAL_CODE=1"
if "!INSTALL_ERRORS!"=="0" if "!MISSING_COUNT!"=="0" set "FINAL_CODE=0"
>>"%LOG_FILE%" echo [%date% %time%] finished install_errors=!INSTALL_ERRORS! missing=!MISSING_COUNT!

if /I not "%PAUSE_MODE%"=="--no-pause" pause
exit /b !FINAL_CODE!

:REFRESH_PATH
for /f "usebackq delims=" %%P in (`powershell -NoProfile -Command "$m=[Environment]::GetEnvironmentVariable('Path','Machine');$u=[Environment]::GetEnvironmentVariable('Path','User');$p=$m+';'+$u; Write-Output $p.TrimStart(';')"`) do set "PATH=%%P"
exit /b 0

:GET_DRIVER_VERSION
set "DRIVER_VERSION="
set "DRIVER_JSON=%TEMP%\answerbit_uia2_driver.json"
set "DRIVER_VER_FILE=%TEMP%\answerbit_uia2_driver_version.txt"
call appium driver list --installed --json > "%DRIVER_JSON%" 2>nul
if errorlevel 1 exit /b 1
powershell -NoProfile -Command "$j=Get-Content -Raw $env:DRIVER_JSON | ConvertFrom-Json; [IO.File]::WriteAllText($env:DRIVER_VER_FILE, [string]$j.uiautomator2.version)"
if exist "%DRIVER_VER_FILE%" set /p DRIVER_VERSION=<"%DRIVER_VER_FILE%"
del /q "%DRIVER_JSON%" "%DRIVER_VER_FILE%" >nul 2>&1
exit /b 0

:PREPARE_ANDROID_SDK
set "ANDROID_HOME=%LOCALAPPDATA%\Android\Sdk"
set "ANDROID_SDK_ROOT=%LOCALAPPDATA%\Android\Sdk"
set "ADB_EXE="
for /f "usebackq delims=" %%A in (`powershell -NoProfile -Command "$a=Get-Command adb.exe; $i=Get-Item $a.Source; $t=$i.LinkTarget; if($t){Write-Output $t}else{Write-Output $a.Source}"`) do set "ADB_EXE=%%A"
if not defined ADB_EXE exit /b 0

for %%A in ("!ADB_EXE!") do set "ADB_SRC=%%~dpA"
if not exist "%LOCALAPPDATA%\Android\Sdk\platform-tools" mkdir "%LOCALAPPDATA%\Android\Sdk\platform-tools" >nul 2>&1
xcopy "!ADB_SRC!*" "%LOCALAPPDATA%\Android\Sdk\platform-tools\" /D /E /I /Y >nul
if errorlevel 1 exit /b 0

set "PATH=%LOCALAPPDATA%\Android\Sdk\platform-tools;!PATH!"
setx ANDROID_HOME "%LOCALAPPDATA%\Android\Sdk" >nul
setx ANDROID_SDK_ROOT "%LOCALAPPDATA%\Android\Sdk" >nul
call :ADD_USER_PATH "%LOCALAPPDATA%\Android\Sdk\platform-tools"
echo [ENV] ANDROID_HOME=%LOCALAPPDATA%\Android\Sdk
exit /b 0

:ADD_USER_PATH
set "ADD_PATH=%~1"
if not defined ADD_PATH exit /b 0
powershell -NoProfile -ExecutionPolicy Bypass -Command ^
  "$d=$env:ADD_PATH; $p=[Environment]::GetEnvironmentVariable('Path','User'); if(-not $p){$p=''}; $a=$p.Split(';'); if($a -notcontains $d){if($p){$p=$p+';'+$d}else{$p=$d}; [Environment]::SetEnvironmentVariable('Path',$p,'User')}"
exit /b 0

:SHOW_ENV_STATUS
set "MISSING_COUNT=0"
call :STATUS_NODE
call :STATUS_NPM
call :STATUS_JDK
call :STATUS_ADB
call :STATUS_APPIUM
call :STATUS_DRIVER
exit /b 0

:STATUS_NODE
set "V="
set "MAJOR="
where node >nul 2>&1
if errorlevel 1 (
    echo [MISSING] Node.js 20+
    set /a MISSING_COUNT+=1
    exit /b 0
)
for /f "delims=" %%V in ('node -v 2^>nul') do set "V=%%V"
for /f "tokens=1 delims=." %%V in ("!V!") do set "MAJOR=%%V"
if defined MAJOR set "MAJOR=!MAJOR:v=!"
if defined MAJOR if !MAJOR! GEQ 20 (
    echo [INSTALLED] Node.js !V!
) else (
    echo [INCOMPATIBLE] Node.js !V! - requires 20+
    set /a MISSING_COUNT+=1
)
exit /b 0

:STATUS_NPM
where npm >nul 2>&1
if errorlevel 1 (
    echo [MISSING] npm
    set /a MISSING_COUNT+=1
    exit /b 0
)
for /f "delims=" %%V in ('npm -v 2^>nul') do echo [INSTALLED] npm %%V
exit /b 0

:STATUS_JDK
set "V="
set "MAJOR="
where javac >nul 2>&1
if errorlevel 1 (
    echo [MISSING] JDK 17+
    set /a MISSING_COUNT+=1
    exit /b 0
)
for /f "tokens=2 delims= " %%V in ('javac -version 2^>^&1') do set "V=%%V"
for /f "tokens=1 delims=." %%V in ("!V!") do set "MAJOR=%%V"
if defined MAJOR if !MAJOR! GEQ 17 (
    echo [INSTALLED] JDK !V!
) else (
    echo [INCOMPATIBLE] JDK !V! - requires 17+
    set /a MISSING_COUNT+=1
)
exit /b 0

:STATUS_ADB
set "V="
where adb >nul 2>&1
if errorlevel 1 (
    echo [MISSING] Android Platform Tools adb
    set /a MISSING_COUNT+=1
    exit /b 0
)
for /f "tokens=5" %%V in ('adb version 2^>nul ^| findstr /B /C:"Android Debug Bridge"') do set "V=%%V"
if defined V (
    echo [INSTALLED] adb !V!
) else (
    echo [INSTALLED] adb
)
exit /b 0

:STATUS_APPIUM
set "V="
set "MAJOR="
where appium >nul 2>&1
if errorlevel 1 (
    echo [MISSING] Appium 2
    set /a MISSING_COUNT+=1
    exit /b 0
)
for /f "delims=" %%V in ('appium -v 2^>nul') do set "V=%%V"
for /f "tokens=1 delims=." %%V in ("!V!") do set "MAJOR=%%V"
if "!MAJOR!"=="2" (
    echo [INSTALLED] Appium !V!
) else (
    echo [INCOMPATIBLE] Appium !V! - requires 2.x
    set /a MISSING_COUNT+=1
)
exit /b 0

:STATUS_DRIVER
where appium >nul 2>&1
if errorlevel 1 (
    echo [MISSING] UiAutomator2 Driver
    set /a MISSING_COUNT+=1
    exit /b 0
)
call :GET_DRIVER_VERSION
if /I "!DRIVER_VERSION!"=="%UIA2_VERSION%" (
    echo [INSTALLED] UiAutomator2 Driver %UIA2_VERSION%
) else (
    if defined DRIVER_VERSION (
        echo [INCOMPATIBLE] UiAutomator2 Driver !DRIVER_VERSION! - requires %UIA2_VERSION%
    ) else (
        echo [MISSING] UiAutomator2 Driver %UIA2_VERSION% ^(Appium 2 compatible^)
    )
    set /a MISSING_COUNT+=1
)
exit /b 0

:END_FAIL
echo.
echo Installation did not finish. Log file: %LOG_FILE%
if /I not "%PAUSE_MODE%"=="--no-pause" pause
exit /b 1
