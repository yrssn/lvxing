param([string]$Python = "python")
$ErrorActionPreference = "Stop"
$workerDir = Join-Path $PSScriptRoot "browser-worker"
$venvDir = Join-Path $workerDir ".venv"
$localPython = Join-Path $venvDir "Scripts/python.exe"
if (!(Test-Path -LiteralPath $localPython)) {
    & $Python -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "创建环境失败，请安装 Python 3.11 或更新版本" }
}
& $localPython -m pip install -r (Join-Path $workerDir "requirements-local.txt")
if ($LASTEXITCODE -ne 0) { throw "安装依赖失败" }
& $localPython -m playwright install chromium
if ($LASTEXITCODE -ne 0) { throw "安装浏览器失败" }
& $localPython (Join-Path $workerDir "local_client.py")
