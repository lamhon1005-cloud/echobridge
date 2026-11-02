@echo off
rem 日常启动：用 pythonw 起界面，不留控制台。
rem 想看到输出请用 run-debug.bat；想完全不出黑框请双击 run.vbs。
setlocal
set PYTHONPATH=%~dp0src
start "" "%~dp0.venv\Scripts\pythonw.exe" -m echobridge %*
