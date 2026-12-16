[CmdletBinding()]
param([switch] $CheckOnly)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

$node = Get-CouncilCommand 'node.exe'
$npm = Get-CouncilCommand 'npm.cmd'
$nodeVersion = (& $node --version).TrimStart('v')
if ($LASTEXITCODE -ne 0 -or $nodeVersion -notmatch '^\d+\.\d+\.\d+$' -or
    !(([version] $nodeVersion).Major -eq 20 -and [version] $nodeVersion -ge [version] '20.19' -or
      [version] $nodeVersion -ge [version] '22.12')) {
    throw 'Install Node.js 20.19+ in the 20.x series, or 22.12+.'
}

$checkRequirements = @'
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
import sys

if sys.version_info < (3, 12):
    raise SystemExit("Install Python 3.12 or newer.")
for line in Path("requirements-web.txt").read_text(encoding="utf-8").splitlines():
    if not line.strip() or line.lstrip().startswith("#"):
        continue
    name, expected = line.strip().split("==", 1)
    try:
        actual = version(name)
    except PackageNotFoundError:
        actual = "missing"
    if actual != expected:
        raise SystemExit(f"{name} requires {expected}. Found {actual}.")
'@

$lock = if (!$CheckOnly) { Enter-CouncilLifecycle }
Push-Location -LiteralPath $CouncilRoot
try {
    if (!$CheckOnly) {
        if ($null -ne (Get-CouncilLauncherProcess (Get-CouncilLaunch)) -or (Test-CouncilPort 8765)) {
            throw 'Stop the AI Council web service before building or changing dependencies.'
        }
        Assert-CouncilOrdinaryPath (Join-Path $CouncilRoot '.venv')
        Assert-CouncilOrdinaryPath (Join-Path $CouncilRoot 'web\node_modules')
        Assert-CouncilOrdinaryPath (Join-Path $CouncilRoot 'web\dist')
        if (!(Test-Path -LiteralPath $CouncilVenvPython -PathType Leaf)) {
            if (Test-Path -LiteralPath (Join-Path $CouncilRoot '.venv')) {
                throw 'An existing .venv lacks its Python executable. Repair or move it before setup.'
            }
            $systemPython = Get-CouncilCommand 'python.exe'
            Invoke-CouncilCommand $systemPython @('-c', 'import sys; sys.exit(sys.version_info < (3, 12))') 'Python version check'
            Invoke-CouncilCommand $systemPython @('-m', 'venv', '.venv') 'Project environment creation'
        }
    }

    $python = Get-CouncilPython
    $requirements = $checkRequirements | & $python -
    if ($LASTEXITCODE -ne 0) {
        if ($CheckOnly) { throw 'The project Python dependencies require setup.' }
        Invoke-CouncilCommand $python @('-m', 'ensurepip') 'Project pip setup'
        Invoke-CouncilCommand $python @('-m', 'pip', 'install', '-r', 'requirements-web.txt') 'Python dependencies'
        $checkRequirements | & $python -
        if ($LASTEXITCODE -ne 0) { throw 'Pinned Python dependency check failed after installation.' }
    }

    if ($CheckOnly) {
        Invoke-CouncilCommand $npm @('--prefix', 'web', 'ls', '--depth=0') 'Frontend dependency check'
        if (!(Test-Path -LiteralPath 'web\dist\index.html' -PathType Leaf)) { throw 'The web client requires a build.' }
    } else {
        $lockHash = (Get-FileHash -LiteralPath 'web\package-lock.json').Hash
        $dependencyStamp = Join-Path $CouncilRuntime 'npm-lock.sha256'
        Assert-CouncilOrdinaryPath $dependencyStamp
        $installedHash = if (Test-Path -LiteralPath $dependencyStamp) {
            (Get-Content -LiteralPath $dependencyStamp -Raw).Trim()
        }
        if ($installedHash -eq $lockHash) {
            & $npm --prefix web ls --depth=0 *> $null
            if ($LASTEXITCODE -ne 0) { $installedHash = $null }
        }
        if ($installedHash -ne $lockHash) {
            Invoke-CouncilCommand $npm @('--prefix', 'web', 'ci') 'Frontend dependencies'
            [IO.File]::WriteAllText($dependencyStamp, $lockHash)
        }
        Invoke-CouncilCommand $npm @('--prefix', 'web', 'run', 'build') 'Frontend build'
    }
    Write-Output 'AI Council setup checks passed.'
}
finally {
    Pop-Location
    if ($null -ne $lock) { $lock.Dispose() }
}
