[CmdletBinding()]
param(
    [Parameter(Mandatory)] [string] $RunDirectory,
    [ValidateSet(8192, 16384)] [int] $Context = 16384,
    [ValidateSet('gemma4:12b', 'gpt-oss:20b')] [string] $Model = 'gemma4:12b',
    [switch] $SampleDedicatedVram
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

if ((Get-Process ollama* -ErrorAction SilentlyContinue) -or (Test-CouncilPort 11434)) {
    throw 'Close the existing Ollama process or listener on port 11434 before running the benchmark.'
}
if (Test-Path -LiteralPath $RunDirectory) { throw 'Choose a new report directory.' }

$ollama = Get-CouncilCommand 'ollama'
$python = Get-CouncilCommand 'python'
$directory = (New-Item -ItemType Directory -Path $RunDirectory).FullName
$report = Join-Path $directory 'pilot.json'
$adapterSamples = Join-Path $directory 'hardware-samples.json'
$adapterReady = Join-Path $directory 'pdh.ready'
$adapterStop = Join-Path $directory 'pdh.stop'
$previousHost = $env:OLLAMA_HOST
try {
    $env:OLLAMA_HOST = '127.0.0.1:11434'
    $daemon = Start-Process -FilePath $ollama -ArgumentList 'serve' -WindowStyle Hidden -PassThru `
        -RedirectStandardOutput (Join-Path $directory 'ollama.stdout') `
        -RedirectStandardError (Join-Path $directory 'ollama.stderr')
} finally {
    $env:OLLAMA_HOST = $previousHost
}

try {
    $ready = $false
    for ($probe = 0; $probe -lt 20; $probe++) {
        if ($daemon.HasExited) { throw "Ollama exited during startup. See $directory." }
        try {
            $version = Invoke-RestMethod 'http://127.0.0.1:11434/api/version' -TimeoutSec 2
        } catch {
            Start-Sleep -Seconds 1
            continue
        }
        if ($daemon.HasExited) { throw "Ollama exited during startup. See $directory." }
        if ($version.version -ne '0.40.21') { throw 'This benchmark requires Ollama 0.40.21.' }
        $ready = $true
        break
    }
    if (!$ready) { throw "Ollama startup timed out. See $directory." }

    $sampler = $null
    if ($SampleDedicatedVram) {
        try {
            $samplerScript = Join-Path $PSScriptRoot 'pdh_adapter_memory.py'
            $sampler = Start-Process -FilePath $python -WindowStyle Hidden -PassThru `
                -ArgumentList "`"$samplerScript`" --output `"$adapterSamples`" --ready-file `"$adapterReady`" --stop-file `"$adapterStop`"" `
                -RedirectStandardError (Join-Path $directory 'pdh.stderr')
            for ($probe = 0; $probe -lt 80 -and !(Test-Path -LiteralPath $adapterReady); $probe++) {
                if ($sampler.HasExited) { break }
                Start-Sleep -Milliseconds 125
            }
        } catch {
            Write-Warning "Unable to start the dedicated GPU memory sampler. See $directory."
        }
    }

    Push-Location -LiteralPath $CouncilRoot
    try {
        try {
            Invoke-CouncilCommand $python @(
                '-m', 'scripts.near_capacity_benchmark', '--report', $report, '--context', $Context, '--model', $Model
            ) 'Near-capacity benchmark'
        } finally {
            if ($SampleDedicatedVram) {
                $measured = $false
                if ($null -ne $sampler) {
                    try {
                        if (!$sampler.HasExited) {
                            New-Item -ItemType File -Path $adapterStop | Out-Null
                            if (!$sampler.WaitForExit(5000)) { Stop-Process -InputObject $sampler }
                        }
                        $measured = $sampler.HasExited -and $sampler.ExitCode -eq 0 -and
                            (Test-Path -LiteralPath $adapterSamples)
                    } finally { $sampler.Dispose() }
                }
                if (!$measured) {
                    Write-Warning "Dedicated GPU memory readings were unavailable. See $directory/pdh.stderr."
                    @{
                        counter = '\GPU Adapter Memory(*)\Dedicated Usage'
                        idle = @()
                        samples = @()
                    } | ConvertTo-Json | Set-Content -Encoding utf8 -LiteralPath $adapterSamples
                }
                if (Test-Path -LiteralPath $report) {
                    Invoke-CouncilCommand $python @(
                        '-m', 'scripts.near_capacity_benchmark', '--report', $report,
                        '--adapter-samples', $adapterSamples
                    ) 'Near-capacity GPU telemetry join'
                }
            }
        }
    } finally { Pop-Location }
    Write-Output $report
} finally {
    try {
        if (!$daemon.HasExited) {
            Stop-Process -InputObject $daemon
            if (!$daemon.WaitForExit(5000)) { Write-Warning 'The temporary Ollama daemon is still exiting.' }
        }
        for ($probe = 0; $probe -lt 20; $probe++) {
            if (!(Get-Process ollama* -ErrorAction SilentlyContinue) -and !(Test-CouncilPort 11434)) { break }
            Start-Sleep -Milliseconds 250
        }
    } finally { $daemon.Dispose() }
}
