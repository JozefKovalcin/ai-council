[CmdletBinding()]
param([ValidateRange(1, 120)] [int] $TimeoutSeconds = 20)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

$lock = Enter-CouncilLifecycle
try {
    $launch = Get-CouncilLaunch
    $process = Get-CouncilLauncherProcess $launch
    if ($null -ne $process) {
        $ready = Get-CouncilRunFile $launch.token 'ready'
        $stop = Get-CouncilRunFile $launch.token 'stop'
        if ((Test-Path -LiteralPath $ready) -and !(Test-Path -LiteralPath $stop)) {
            Write-Output $CouncilWebUrl
            return
        }
        throw 'This checkout already has a web launch in progress or shutting down.'
    }
    $python = Get-CouncilPython
    if (!(Test-Path -LiteralPath (Join-Path $CouncilRoot 'web\dist\index.html') -PathType Leaf)) {
        throw 'The web client has not been built. Run scripts/setup.ps1 first.'
    }
    if (Test-CouncilPort 8765) { throw 'Port 8765 is already in use. Stop that service explicitly before starting AI Council.' }

    $token = [Guid]::NewGuid().ToString('N')
    $ready = Get-CouncilRunFile $token 'ready'
    $stop = Get-CouncilRunFile $token 'stop'
    $stderr = Get-CouncilRunFile $token 'stderr.log'
    $process = Start-Process -FilePath $python -ArgumentList @('-m', 'scripts._serve_owned', $token) `
        -WorkingDirectory $CouncilRoot -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Get-CouncilRunFile $token 'stdout.log') -RedirectStandardError $stderr
    try {
        if (!$process.HasExited) {
            $launch = @{ token = $token; process_id = $process.Id; started_ticks = $process.StartTime.ToUniversalTime().Ticks }
            $pending = Get-CouncilRunFile $token 'launch.json'
            [IO.File]::WriteAllText($pending, ($launch | ConvertTo-Json -Compress))
            Move-Item -LiteralPath $pending -Destination $CouncilLaunchFile -Force
        }
        $timer = [Diagnostics.Stopwatch]::StartNew()
        while ($timer.Elapsed.TotalSeconds -lt $TimeoutSeconds) {
            if ($process.HasExited) { throw "AI Council exited during startup. See $stderr" }
            if (Test-Path -LiteralPath $ready -PathType Leaf) {
                Write-Output $CouncilWebUrl
                return
            }
            Start-Sleep -Milliseconds 150
        }
        throw "AI Council did not finish starting in $TimeoutSeconds seconds. See $stderr"
    }
    catch {
        [IO.File]::WriteAllText($stop, '')
        throw
    }
}
finally { $lock.Dispose() }
