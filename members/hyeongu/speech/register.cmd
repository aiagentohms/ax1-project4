@echo off
start "Dispatch speech" powershell -NoExit -ExecutionPolicy Bypass -File "%~dp0start.ps1" -Register %*
