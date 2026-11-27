@echo off
powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0start-website.ps1"
exit /b %errorlevel%
