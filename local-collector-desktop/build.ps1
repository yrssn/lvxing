param([string]$Python = "python", [string]$OutputDir = "dist")
$ErrorActionPreference = "Stop"

Push-Location -LiteralPath $PSScriptRoot
$originalPath = $env:Path
try {
    $builder = Join-Path $PSScriptRoot ".venv/Scripts/python.exe"
    if (!(Test-Path -LiteralPath $builder -PathType Leaf)) {
        & $Python -c "import struct,sys; sys.exit(0 if sys.version_info >= (3,11) and struct.calcsize('P') == 8 else 'Use 64-bit Python 3.11 or newer.')"
        if ($LASTEXITCODE -ne 0) { throw "Unsupported build interpreter" }
        & $Python -m venv .venv
        if ($LASTEXITCODE -ne 0) { throw "Failed to create build environment" }
    }
    # A venv created from Conda depends on native DLLs shipped in that base.
    $basePrefix = & $builder -c "import sys; print(sys.base_prefix)"
    if ($LASTEXITCODE -ne 0) { throw "Cannot run build interpreter" }
    $dllDirectory = Join-Path $basePrefix "Library/bin"
    if (Test-Path -LiteralPath $dllDirectory -PathType Container) {
        $env:Path = "$dllDirectory;$originalPath"
    }
    & $builder -m pip install --disable-pip-version-check -r requirements-build.txt
    if ($LASTEXITCODE -ne 0) { throw "Failed to install build dependencies" }
    & $builder -m PyInstaller --noconfirm --distpath $OutputDir collector.spec
    if ($LASTEXITCODE -ne 0) { throw "PyInstaller build failed" }
    $artifact = Resolve-Path -LiteralPath (Join-Path $OutputDir "XiamenLocalCollector.exe")
    Write-Host "Ready: $artifact"
}
finally {
    $env:Path = $originalPath
    Pop-Location
}
