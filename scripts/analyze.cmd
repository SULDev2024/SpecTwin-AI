@echo off
setlocal
set "PYTHONPATH=%~dp0..\backend"
"%~dp0..\.venv\Scripts\python.exe" -m app.submission %*
exit /b %errorlevel%
