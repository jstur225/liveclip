[CmdletBinding()]
param(
    [Parameter(Position = 0, ValueFromRemainingArguments = $true)]
    [string[]] $WorkflowArgs
)

Set-StrictMode -Version Latest
$ErrorActionPreference = 'Stop'

$projectRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$python = Join-Path $projectRoot '.venv-sensevoice\Scripts\python.exe'
if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "缺少生产 Python 环境：$python。请按 requirements.txt 创建 .venv-sensevoice。"
}

Push-Location -LiteralPath $projectRoot
try {
    & $python -m pipeline.workflow @WorkflowArgs
    $workflowExitCode = $LASTEXITCODE
}
finally {
    Pop-Location
}
exit $workflowExitCode
