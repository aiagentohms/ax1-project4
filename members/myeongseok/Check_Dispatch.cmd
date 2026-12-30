@echo off
chcp 65001 >nul
pushd "%~dp0..\.."
".venv\Scripts\python.exe" -X utf8 -m members.myeongseok.tools.check_dispatch
set "dispatchExit=%errorlevel%"
popd
pause
exit /b %dispatchExit%
