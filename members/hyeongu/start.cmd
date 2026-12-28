@echo off
start "Dispatch server" powershell -NoExit -ExecutionPolicy Bypass -File "%~dp0start.ps1" %*
