$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$pythonExe = Join-Path $projectRoot '.venv\Scripts\python.exe'
$viteEntry = Join-Path $projectRoot 'frontend\node_modules\vite\bin\vite.js'
if (!(Test-Path -LiteralPath $pythonExe) -or !(Test-Path -LiteralPath $viteEntry)) {
    throw 'Existing .venv and frontend/node_modules required. See README setup; nothing was installed.'
}
$nodeExe = (Get-Command node -ErrorAction Stop).Source
foreach ($port in @(8000, 5173)) {
    if (Get-NetTCPConnection -LocalPort $port -State Listen -ErrorAction SilentlyContinue) {
        throw "Port $port is occupied. No existing process was stopped."
    }
}
$logRoot = Join-Path $projectRoot ('tmp\final-server-' + (Get-Date -Format 'yyyyMMdd-HHmmss'))
New-Item -ItemType Directory -Path $logRoot | Out-Null
$env:PYTHONPATH = Join-Path $projectRoot 'backend'
$startupClock = [System.Diagnostics.Stopwatch]::StartNew()
$backendReadySeconds = $null
$frontendReadySeconds = $null
$backendProcess = Start-Process -WindowStyle Hidden -FilePath $pythonExe -ArgumentList @('-m','uvicorn','app.workbench_final:app','--host','127.0.0.1','--port','8000') -WorkingDirectory $projectRoot -RedirectStandardOutput (Join-Path $logRoot 'backend.log') -RedirectStandardError (Join-Path $logRoot 'backend.err') -PassThru
$frontendProcess = Start-Process -WindowStyle Hidden -FilePath $nodeExe -ArgumentList @(('"' + $viteEntry + '"'),'--host','127.0.0.1','--port','5173','--strictPort') -WorkingDirectory (Join-Path $projectRoot 'frontend') -RedirectStandardOutput (Join-Path $logRoot 'frontend.log') -RedirectStandardError (Join-Path $logRoot 'frontend.err') -PassThru
$ready = $false
for ($attempt = 0; $attempt -lt 40; $attempt++) {
    try {
        $backendResponse = Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:8000/health' -TimeoutSec 1
        if ($null -eq $backendReadySeconds) { $backendReadySeconds = $startupClock.Elapsed.TotalSeconds }
        $frontendResponse = Invoke-WebRequest -UseBasicParsing 'http://127.0.0.1:5173' -TimeoutSec 1
        if ($null -eq $frontendReadySeconds) { $frontendReadySeconds = $startupClock.Elapsed.TotalSeconds }
        if ($backendResponse.StatusCode -eq 200 -and $frontendResponse.StatusCode -eq 200) { $ready = $true; break }
    } catch { Start-Sleep -Milliseconds 500 }
}
@{backend_pid=$backendProcess.Id; frontend_pid=$frontendProcess.Id; ready=$ready; log_directory=$logRoot; backend_ready_seconds=$backendReadySeconds; frontend_ready_seconds=$frontendReadySeconds; timing_method='Time from launch sequence to first successful polled HTTP response; sequential polling upper bounds'} | ConvertTo-Json | Set-Content -LiteralPath (Join-Path $projectRoot 'tmp\final-server-pids.json')
if (!$ready) { throw "Startup incomplete. Inspect $logRoot. Only task-owned PIDs are recorded." }
Write-Output 'Ready: http://127.0.0.1:5173 (offline only). PIDs: tmp/final-server-pids.json'
