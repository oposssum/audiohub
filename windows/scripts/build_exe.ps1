<#
.SYNOPSIS
    Builds a standalone single-file Windows executable (windows/dist/AudioHub.exe) via PyInstaller.

.DESCRIPTION
    Resolves the Windows project directory, verifies Python and PyInstaller availability
    (installing dev dependencies if needed), runs pre-build verification checks, and
    packages the Tkinter GUI application into a windowed single-file binary.

.PARAMETER SkipTests
    Skip running `python -m compileall` and `python -m pytest` before packaging.

.PARAMETER Clean
    Remove previous PyInstaller `build/`, `dist/`, and `.spec` artifacts before building.
#>
[CmdletBinding()]
param(
    [switch]$SkipTests,
    [switch]$Clean
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$WindowsDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$RepoRoot = (Resolve-Path (Join-Path $WindowsDir "..")).Path

function Resolve-PythonExecutable {
    $candidates = @(
        (Join-Path $WindowsDir ".venv\Scripts\python.exe"),
        (Join-Path $RepoRoot ".venv\Scripts\python.exe")
    )

    foreach ($candidate in $candidates) {
        if (Test-Path $candidate) {
            return $candidate
        }
    }

    $pythonCmd = Get-Command python -ErrorAction SilentlyContinue
    if ($null -ne $pythonCmd) {
        return $pythonCmd.Source
    }

    throw "Python 3.12+ was not found. Create a virtual environment or add Python to PATH."
}

$PythonExe = Resolve-PythonExecutable
Write-Host "[AudioHub] Using Python: $PythonExe" -ForegroundColor Cyan

Push-Location $WindowsDir
try {
    # Verify Python version >= 3.12
    & $PythonExe -c "import sys; assert sys.version_info >= (3, 12), f'Python 3.12+ required, got {sys.version}'"
    if ($LASTEXITCODE -ne 0) {
        throw "Python 3.12 or newer is required to build AudioHub."
    }

    # Ensure package and PyInstaller are installed
    $hasPyInstaller = $true
    & $PythonExe -c "import audio_hub, sounddevice, pyaudiowpatch, PyInstaller" 2>$null
    if ($LASTEXITCODE -ne 0) {
        $hasPyInstaller = $false
    }

    if (-not $hasPyInstaller) {
        Write-Host "[AudioHub] Installing project and dev dependencies (including PyInstaller)..." -ForegroundColor Yellow
        & $PythonExe -m pip install -e ".[dev]"
        if ($LASTEXITCODE -ne 0) {
            throw "Failed to install AudioHub dependencies via pip."
        }
    }

    if (-not $SkipTests) {
        Write-Host "[AudioHub] Running syntax check and unit tests..." -ForegroundColor Cyan
        & $PythonExe -m compileall src tests
        if ($LASTEXITCODE -ne 0) {
            throw "Syntax check failed."
        }

        & $PythonExe -m pytest
        if ($LASTEXITCODE -ne 0) {
            throw "Unit tests failed. Aborting executable build."
        }
    }

    $DistDir = Join-Path $WindowsDir "dist"
    $BuildDir = Join-Path $WindowsDir "build"
    $SpecFile = Join-Path $WindowsDir "AudioHub.spec"
    $EntryPoint = Join-Path $WindowsDir "src\audio_hub\__main__.py"

    if ($Clean) {
        Write-Host "[AudioHub] Cleaning previous PyInstaller build artifacts..." -ForegroundColor Yellow
        if (Test-Path $DistDir) { Remove-Item -Recurse -Force $DistDir }
        if (Test-Path $BuildDir) { Remove-Item -Recurse -Force $BuildDir }
        if (Test-Path $SpecFile) { Remove-Item -Force $SpecFile }
    }

    Write-Host "[AudioHub] Packaging standalone AudioHub.exe..." -ForegroundColor Cyan
    $pyInstallerArgs = @(
        "-m", "PyInstaller",
        "--noconfirm",
        "--clean",
        "--onefile",
        "--windowed",
        "--name", "AudioHub",
        "--paths", "src",
        "--distpath", $DistDir,
        "--workpath", $BuildDir,
        "--specpath", $WindowsDir,
        "--collect-all", "sounddevice",
        "--collect-all", "pyaudiowpatch",
        "--hidden-import", "tkinter",
        "--hidden-import", "tkinter.ttk",
        $EntryPoint
    )

    & $PythonExe @pyInstallerArgs
    if ($LASTEXITCODE -ne 0) {
        throw "PyInstaller packaging failed with exit code $LASTEXITCODE."
    }

    $OutputExe = Join-Path $DistDir "AudioHub.exe"
    if (-not (Test-Path $OutputExe)) {
        throw "Expected output binary was not produced at $OutputExe"
    }

    $SizeMb = [Math]::Round((Get-Item $OutputExe).Length / 1MB, 2)
    Write-Host "[AudioHub] Build succeeded: $OutputExe ($SizeMb MB)" -ForegroundColor Green
}
finally {
    Pop-Location
}