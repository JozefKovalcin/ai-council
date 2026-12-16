[CmdletBinding()]
param([switch] $SkipNetworkChecks)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

Write-Output "Checkout $CouncilRoot"
$checksPassed = $true
try {
    & (Join-Path $PSScriptRoot 'setup.ps1') -CheckOnly
}
catch {
    Write-Warning $_.Exception.Message
    $checksPassed = $false
}

if (!$SkipNetworkChecks) {
    foreach ($service in @(@{ Name = 'Web'; Port = 8765 }, @{ Name = 'Ollama'; Port = 11434 })) {
        if (Test-CouncilPort $service.Port) {
            Write-Output "$($service.Name) loopback port $($service.Port) accepted a connection."
        } else {
            Write-Warning "$($service.Name) loopback port $($service.Port) is unavailable. Inference requires a running Ollama daemon."
        }
    }
}
if (!$checksPassed) { throw 'AI Council setup diagnostics found required work.' }
