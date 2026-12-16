[CmdletBinding()]
param([ValidateRange(1, 600)] [int] $TimeoutSeconds = 140)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

$lock = Enter-CouncilLifecycle
try {
    $launch = Get-CouncilLaunch
    $process = Get-CouncilLauncherProcess $launch
    if ($null -eq $process) {
        Write-Output 'No AI Council web process is running for this checkout.'
        return
    }
    # Only the launcher matching this checkout and token observes this file.
    $stop = Get-CouncilRunFile $launch.token 'stop'
    # Keep a process handle open so the exit code remains available after shutdown.
    $null = $process.SafeHandle
    [IO.File]::WriteAllText($stop, '')
    if (!$process.WaitForExit($TimeoutSeconds * 1000)) {
        throw 'The owned web process is still shutting down. Inspect its log and retry stop.'
    }
    Remove-Item -LiteralPath $CouncilLaunchFile
    if ($process.ExitCode -ne 0) { throw "The owned web process exited with code $($process.ExitCode)." }
    Write-Output 'AI Council stopped.'
}
finally { $lock.Dispose() }
