@echo off
rem 调试启动：保留控制台窗口，能看到 print / traceback。
rem 无控制台模式下这些输出会写进 logs\app.log。
setlocal
set PYTHONPATH=%~dp0src
"%~dp0.venv\Scripts\python.exe" -m echobridge %*
echo.
echo ---- exited ----
pause
