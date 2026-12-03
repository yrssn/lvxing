param([string]$Python = "python", [string]$BrowserPath = "", [switch]$ShowBrowser)
$ErrorActionPreference = "Stop"
$workerDir = Join-Path $PSScriptRoot "browser-worker"
$venvDir = Join-Path $workerDir ".venv"
$localPython = Join-Path $venvDir "Scripts/python.exe"
if (!(Test-Path -LiteralPath $localPython)) {
    & $Python -m venv $venvDir
    if ($LASTEXITCODE -ne 0) { throw "Failed to create environment. Python 3.11 or newer is required." }
}
& $localPython -m pip install -r (Join-Path $workerDir "requirements-local.txt")
if ($LASTEXITCODE -ne 0) { throw "Failed to install dependencies." }
if (!$BrowserPath) {
    $candidates = @()
    foreach ($root in @($env:ProgramFiles, ${env:ProgramFiles(x86)}, $env:LOCALAPPDATA)) {
        if ($root) {
            $candidates += Join-Path $root "Google/Chrome/Application/chrome.exe"
        }
    }
    foreach ($root in @(${env:ProgramFiles(x86)}, $env:ProgramFiles, $env:LOCALAPPDATA)) {
        if ($root) {
            $candidates += Join-Path $root "Microsoft/Edge/Application/msedge.exe"
        }
    }
    $BrowserPath = $candidates | Where-Object { Test-Path -LiteralPath $_ -PathType Leaf } | Select-Object -First 1
}
if ($BrowserPath) {
    if (!(Test-Path -LiteralPath $BrowserPath -PathType Leaf)) { throw "Browser executable not found: $BrowserPath" }
    $env:BROWSER_EXECUTABLE_PATH = (Resolve-Path -LiteralPath $BrowserPath).Path
    Write-Host "Using installed browser: $env:BROWSER_EXECUTABLE_PATH"
} else {
    Remove-Item Env:BROWSER_EXECUTABLE_PATH -ErrorAction SilentlyContinue
    Write-Host "Chrome/Edge not found. Installing Chromium."
    & $localPython -m playwright install chromium
    if ($LASTEXITCODE -ne 0) { throw "Failed to install Chromium." }
}
$env:BROWSER_HEADLESS = if ($ShowBrowser) { "0" } else { "1" }
Write-Host $(if ($ShowBrowser) { "Browser window enabled for manual login." } else { "Background browser enabled. Use -ShowBrowser for manual login." })
& $localPython (Join-Path $workerDir "local_client.py")
