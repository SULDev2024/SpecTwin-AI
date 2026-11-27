$ErrorActionPreference = 'Stop'
$projectRoot = Split-Path -Parent $PSScriptRoot
$receipt = Get-Content -Raw -LiteralPath (Join-Path $projectRoot 'tmp\final-server-pids.json') | ConvertFrom-Json
foreach ($entry in @(@{id=$receipt.backend_pid; marker='app.workbench_final:app'}, @{id=$receipt.frontend_pid; marker=(Join-Path $projectRoot 'frontend\node_modules\vite\bin\vite.js')})) {
    $ownedProcess = Get-CimInstance Win32_Process -Filter ("ProcessId=" + [int]$entry.id)
    if ($ownedProcess) {
        if (!$ownedProcess.CommandLine.Contains($entry.marker)) { throw 'PID ownership check failed; no unrelated process stopped.' }
        Stop-Process -Id $entry.id
    }
}
Write-Output 'Stopped only the recorded final-validation servers.'
