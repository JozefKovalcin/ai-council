[CmdletBinding()]
param([switch] $CoreOnly, [switch] $SkipBrowser)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

$python = if ($CoreOnly -and !(Test-Path -LiteralPath $CouncilVenvPython -PathType Leaf)) {
    Get-CouncilCommand 'python.exe'
} else { Get-CouncilPython }

Push-Location -LiteralPath $CouncilRoot
try {
    Invoke-CouncilCommand $python @('-m', 'unittest', 'discover', '-s', 'tests', '-v') 'Core tests'
    if (!$CoreOnly) {
        Invoke-CouncilCommand $python @('-m', 'unittest', 'discover', '-s', 'tests/web', '-v') 'Web API tests'
    }
    Invoke-CouncilCommand $python @('-m', 'compileall', '-q', 'ai_council', 'tests') 'Python compilation'
    if (!$CoreOnly) {
        $npm = Get-CouncilCommand 'npm.cmd'
        Invoke-CouncilCommand $npm @('--prefix', 'web', 'run', 'build') 'Frontend build'
        if (!$SkipBrowser) {
            $oldPath = $env:PATH
            $oldProxy = $env:NO_PROXY
            try {
                $env:PATH = (Split-Path -Parent $python) + [IO.Path]::PathSeparator + $oldPath
                $env:NO_PROXY = (@('127.0.0.1', 'localhost', $oldProxy) | Where-Object { $_ }) -join ','
                Invoke-CouncilCommand $npm @('--prefix', 'web', 'test') 'Chrome Playwright tests'
            }
            finally {
                $env:PATH = $oldPath
                $env:NO_PROXY = $oldProxy
            }
        }
    }
}
finally { Pop-Location }
