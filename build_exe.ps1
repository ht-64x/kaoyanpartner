$ErrorActionPreference = "Stop"
[Console]::OutputEncoding = [System.Text.Encoding]::UTF8
$OutputEncoding = [System.Text.Encoding]::UTF8
$env:PYTHONUTF8 = "1"
Set-Location -Path $PSScriptRoot

$pyinstaller = Join-Path $PSScriptRoot ".venv\Scripts\pyinstaller.exe"
$pythonExe = Join-Path $PSScriptRoot ".venv\Scripts\python.exe"
if (-not (Test-Path $pyinstaller)) {
    Write-Host "[错误] 未找到 .venv\Scripts\pyinstaller.exe，请先安装 pyinstaller" -ForegroundColor Red
    exit 1
}

$iconPath = Join-Path $PSScriptRoot "assets\app.ico"
if (-not (Test-Path $iconPath)) {
    Write-Host "[错误] 未找到应用图标 assets\app.ico" -ForegroundColor Red
    exit 1
}

Write-Host "[1/4] 清理旧打包产物..." -ForegroundColor Cyan
foreach ($p in @("dist\研数AI", "dist\研数AI.exe", "build", "研数AI.spec")) {
    $full = Join-Path $PSScriptRoot $p
    if (Test-Path $full) {
        Remove-Item -Path $full -Recurse -Force
    }
}

Write-Host "[2/4] 生成精简 Spec（剔除 ONNX 模型、numpy、mupdf-devel、AVIF、pytest 等无用大体积依赖，仅保留纯本地运行所需组件，绝不内置个人数据）..." -ForegroundColor Cyan
$specContent = @'
# -*- mode: python ; coding: utf-8 -*-
from PyInstaller.utils.hooks import collect_all, collect_submodules

datas = [('frontend', 'frontend')]
binaries = []
hiddenimports = [
    'bottle', 'proxy_tools', 'cffi', 'multipart', 'python_multipart',
    'dotenv', 'PIL', 'PIL.Image', 'PIL.JpegImagePlugin', 'PIL.PngImagePlugin',
    'fitz', 'pymupdf', 'httpx', 'anyio', 'h11',
    'backend.main', 'backend.agent', 'backend.db', 'backend.importer',
    'backend.notes_loader', 'backend.pdf_exporter', 'backend.material_importer',
    'backend.user_settings', 'backend.llm_client', 'backend.prompts', 'backend.tiku_bridge',
]
hiddenimports += collect_submodules('uvicorn')
hiddenimports += collect_submodules('fastapi')
hiddenimports += collect_submodules('starlette')

for pkg in ('webview', 'clr_loader', 'pythonnet'):
    tmp_ret = collect_all(pkg)
    datas += tmp_ret[0]
    binaries += tmp_ret[1]
    hiddenimports += tmp_ret[2]

excludes = [
    'numpy', 'scipy', 'pandas', 'matplotlib', 'cv2', 'onnxruntime',
    'pymupdf.layout', 'pymupdf4llm',
    'pytest', '_pytest', 'pluggy', 'hypothesis',
    'watchfiles', 'websockets', 'wsproto',
    'tkinter', 'unittest', 'pydoc', 'test', 'tests',
    'pydantic.v1',
]

a = Analysis(
    ['launcher.py'],
    pathex=[],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=excludes,
    noarchive=False,
    optimize=1,
)

# 剔除 PyMuPDF 未使用的 ONNX 布局模型 / C++ 开发头文件与库 / Pillow AVIF 编解码器 / numpy 残余
_DROP_SUBSTRINGS = (
    'pymupdf/layout/',
    'pymupdf/mupdf-devel/',
    'pymupdf\\layout\\',
    'pymupdf\\mupdf-devel\\',
    'numpy.libs',
    'numpy/',
    'numpy\\',
    '_avif',
    'libscipy_openblas',
    'onnx',
    'webview/platforms/android',
    'webview\\platforms\\android',
)

def _keep_entry(entry):
    name = str(entry[0]).lower()
    src = str(entry[1]).lower() if len(entry) > 1 else ''
    return not any(tok in name or tok in src for tok in _DROP_SUBSTRINGS)

a.binaries = [e for e in a.binaries if _keep_entry(e)]
a.datas = [e for e in a.datas if _keep_entry(e)]

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='研数AI',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=['assets/app.ico'],
)
'@
Set-Content -Path (Join-Path $PSScriptRoot "研数AI.spec") -Value $specContent -Encoding UTF8

Write-Host "[3/4] 正在打包精简版单文件独立桌面 EXE（无 UPX 解压拖慢、无内置数据）..." -ForegroundColor Cyan
& $pyinstaller --noconfirm --clean "研数AI.spec"

if ($LASTEXITCODE -ne 0) { exit $LASTEXITCODE }

$exePath = Join-Path $PSScriptRoot "dist\研数AI.exe"
$sizeMb = [math]::Round((Get-Item $exePath).Length / 1MB, 1)
Write-Host "[4/4] 打包完成！精简版单文件桌面程序: $exePath ($sizeMb MB)" -ForegroundColor Green
