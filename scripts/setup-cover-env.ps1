$ErrorActionPreference = "Stop"

$ProjectRoot = Split-Path -Parent $PSScriptRoot
$VenvPath = Join-Path $ProjectRoot ".venv-cover"
$Requirements = Join-Path $ProjectRoot "requirements-cover.txt"
$ModelPath = Join-Path $ProjectRoot "models\cover-matting\models\birefnet-portrait\birefnet-portrait.onnx"

if (-not (Test-Path -LiteralPath $ModelPath -PathType Leaf)) {
    throw "缺少项目内抠图模型：$ModelPath。请复制完整项目，禁止运行时临时下载模型。"
}

if (-not (Test-Path -LiteralPath $VenvPath -PathType Container)) {
    py -3.11 -m venv $VenvPath
}

$Python = Join-Path $VenvPath "Scripts\python.exe"
Push-Location $ProjectRoot
try {
    & $Python -m pip install -r $Requirements
    & $Python -m pipeline.cover_compositor verify --full-hash
}
finally {
    Pop-Location
}
