$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
Set-Location -Path $PSScriptRoot

$pyinstaller = Join-Path $PSScriptRoot ".venv\Scripts\pyinstaller.exe"
if (-not (Test-Path $pyinstaller)) {
    Write-Host "[错误] 未找到 .venv\Scripts\pyinstaller.exe，请先安装 pyinstaller" -ForegroundColor Red
    exit 1
}

$iconPath = Join-Path $PSScriptRoot "assets\app.ico"
if (-not (Test-Path $iconPath)) {
    Write-Host "[错误] 未找到应用图标 assets\app.ico" -ForegroundColor Red
    exit 1
}

Write-Host "[1/3] 清理旧打包产物..." -ForegroundColor Cyan
foreach ($p in @("dist\研数AI", "dist\研数AI.exe", "build", "研数AI.spec")) {
    $full = Join-Path $PSScriptRoot $p
    if (Test-Path $full) {
        Remove-Item -Path $full -Recurse -Force
    }
}

Write-Host "[2/3] 正在打包单文件原生桌面 EXE（无控制台、独立 WebView2 窗口）..." -ForegroundColor Cyan
& $pyinstaller `
    --noconfirm `
    --clean `
    --onefile `
    --windowed `
    --name "研数AI" `
    --icon "assets\app.ico" `
    --add-data "frontend;frontend" `
    --add-data "data\notes;seed_data\notes" `
    --add-data "data\imports;seed_data\imports" `
    --collect-all webview `
    --collect-all clr_loader `
    --collect-all pythonnet `
    --collect-submodules uvicorn `
    --collect-submodules fastapi `
    --collect-submodules starlette `
    --collect-submodules pydantic `
    --hidden-import "bottle" `
    --hidden-import "proxy_tools" `
    --hidden-import "cffi" `
    --hidden-import "multipart" `
    --hidden-import "python_multipart" `
    --hidden-import "dotenv" `
    --hidden-import "PIL" `
    --hidden-import "fitz" `
    --hidden-import "pymupdf" `
    --hidden-import "httpx" `
    --hidden-import "anyio" `
    --hidden-import "h11" `
    --hidden-import "backend.main" `
    --hidden-import "backend.agent" `
    --hidden-import "backend.db" `
    --hidden-import "backend.importer" `
    --hidden-import "backend.notes_loader" `
    --hidden-import "backend.pdf_exporter" `
    --hidden-import "backend.material_importer" `
    --hidden-import "backend.user_settings" `
    --hidden-import "backend.llm_client" `
    --hidden-import "backend.prompts" `
    --hidden-import "backend.tiku_bridge" `
    launcher.py

if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$exePath = Join-Path $PSScriptRoot "dist\研数AI.exe"
$sizeMb = [math]::Round((Get-Item $exePath).Length / 1MB, 1)
Write-Host "[3/3] 打包完成！单文件独立桌面程序: $exePath ($sizeMb MB)" -ForegroundColor Green
