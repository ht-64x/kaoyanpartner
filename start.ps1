$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
$env:PYTHONIOENCODING = "utf-8"

Set-Location -Path $PSScriptRoot

$venvPython = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $venvPython)) {
    Write-Host "[错误] 未找到虚拟环境 .venv，请先运行 uv venv .venv && uv pip install -r requirements.txt" -ForegroundColor Red
    exit 1
}

Write-Host "[1/2] 初始化并检查 SQLite 数据库..." -ForegroundColor Cyan
& $venvPython -m backend.importer --init-all
if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$port = 8000
$bindHost = "127.0.0.1"
if (Test-Path ".env") {
    Get-Content ".env" | ForEach-Object {
        if ($_ -match '^APP_PORT=(\d+)') { $port = $matches[1] }
        if ($_ -match '^APP_HOST=(.+)') { $bindHost = $matches[1].Trim() }
    }
}

Write-Host "[2/2] 启动 研数 AI 服务: http://${bindHost}:${port}" -ForegroundColor Green
& $venvPython -m uvicorn backend.main:app --host $bindHost --port $port
