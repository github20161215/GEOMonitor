@echo off
rem Answerbit backend service entry (called by scheduled task Answerbit8088)
rem ASCII only + CRLF line endings: cmd reads this file as GBK, UTF-8 Chinese would break parsing
setlocal
cd /d D:/htdocs/Agent-Ai/Ai-answerbit/backend
set "PY=D:/installation program\Python310\python.exe"
set "LOG=D:/htdocs/Agent-Ai/Ai-answerbit/backend/service.log"
:loop
echo [%date% %time%] starting uvicorn >> "%LOG%"
"%PY%" -m uvicorn app.main:app --host 127.0.0.1 --port 8088 >> "%LOG%" 2>&1
echo [%date% %time%] uvicorn exited, restart in 5s >> "%LOG%"
timeout /t 5 /nobreak >nul
goto loop
