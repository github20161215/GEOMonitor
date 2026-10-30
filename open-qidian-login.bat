@echo off
title Qidian Login - AnswerBit
echo Opening Qidian login in a real browser window...
call "C:\Users\40776\.workbuddy\binaries\node\versions\22.22.2-6\agent-browser.cmd" --session-name qidian --headed open "https://tmc.qidian.qq.com/dataauth/dataauth/login?needLoginParam=false"
echo.
echo Browser opened. Wait for assistant to fill the form, then click login and drag slider.
pause
