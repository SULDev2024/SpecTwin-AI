@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0stop-website.ps1"
exit /b %errorlevel%
