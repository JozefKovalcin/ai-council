$CouncilRoot = Split-Path -Parent $PSScriptRoot
$CouncilStore = Join-Path $CouncilRoot '.council-local'
$CouncilRuntime = Join-Path $CouncilStore 'windows'
$CouncilVenvPython = Join-Path $CouncilRoot '.venv\Scripts\python.exe'
$CouncilLaunchFile = Join-Path $CouncilRuntime 'launch.json'
$CouncilWebUrl = 'http://127.0.0.1:8765/'

function Assert-CouncilOrdinaryPath([string] $Path) {
    $item = Get-Item -LiteralPath $Path -Force -ErrorAction SilentlyContinue
    if ($null -ne $item -and ($item.Attributes -band [IO.FileAttributes]::ReparsePoint)) {
        throw "AI Council requires an ordinary local path: $Path"
    }
}

function Get-CouncilCommand([string] $Name) {
    $command = Get-Command $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $command) { throw "Required command $Name was not found on PATH." }
    return $command.Source
}

function Invoke-CouncilCommand([string] $Program, [string[]] $Arguments, [string] $Description) {
    & $Program @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Description failed (exit code $LASTEXITCODE)." }
}

function Get-CouncilPython {
    if (!(Test-Path -LiteralPath $CouncilVenvPython -PathType Leaf)) {
        throw 'Project Python is missing. Run scripts/setup.ps1 first.'
    }
    return $CouncilVenvPython
}

function Enter-CouncilLifecycle {
    Assert-CouncilOrdinaryPath $CouncilStore
    [void] [IO.Directory]::CreateDirectory($CouncilStore)
    Assert-CouncilOrdinaryPath $CouncilRuntime
    [void] [IO.Directory]::CreateDirectory($CouncilRuntime)
    $lock = Join-Path $CouncilRuntime 'lifecycle.lock'
    Assert-CouncilOrdinaryPath $lock
    try { return [IO.File]::Open($lock, 'OpenOrCreate', 'ReadWrite', 'None') }
    catch [IO.IOException] { throw 'Another AI Council lifecycle command is using this checkout.' }
}

function Enter-CouncilWorkload {
    $path = Join-Path $CouncilStore 'council.lock'
    Assert-CouncilOrdinaryPath $path
    $stream = [IO.File]::Open($path, 'OpenOrCreate', 'ReadWrite', 'ReadWrite')
    try { $stream.Lock(0, 1) }
    catch {
        $stream.Dispose()
        throw 'The AI Council inference lock is in use. Wait for the workload to finish.'
    }
    return $stream
}

function Get-CouncilLaunch {
    Assert-CouncilOrdinaryPath $CouncilLaunchFile
    if (!(Test-Path -LiteralPath $CouncilLaunchFile -PathType Leaf)) { return }
    $launch = Get-Content -LiteralPath $CouncilLaunchFile -Raw | ConvertFrom-Json
    if ($launch.token -cnotmatch '^[0-9a-f]{32}$' -or
        $launch.process_id -isnot [ValueType] -or $launch.started_ticks -isnot [ValueType]) {
        throw 'The AI Council web launcher record is invalid.'
    }
    return $launch
}

function Get-CouncilLauncherProcess($Launch) {
    if ($null -eq $Launch) { return }
    $process = Get-Process -Id $Launch.process_id -ErrorAction SilentlyContinue
    if ($null -ne $process -and $process.StartTime.ToUniversalTime().Ticks -eq $Launch.started_ticks) {
        return $process
    }
}

function Get-CouncilRunFile([string] $Token, [string] $Suffix) {
    if ($Token -cnotmatch '^[0-9a-f]{32}$') { throw 'Invalid AI Council launch token.' }
    $path = Join-Path $CouncilRuntime "$Token.$Suffix"
    Assert-CouncilOrdinaryPath $path
    return $path
}

function Test-CouncilPort([int] $Port) {
    $client = [Net.Sockets.TcpClient]::new()
    try {
        $pending = $client.ConnectAsync('127.0.0.1', $Port)
        if (!$pending.Wait(1200)) { return $false }
        return $client.Connected
    }
    catch [AggregateException] { return $false }
    finally { $client.Dispose() }
}
