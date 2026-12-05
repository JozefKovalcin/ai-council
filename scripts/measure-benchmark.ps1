param(
    [Parameter(Mandatory)]
    [string[]] $Model,
    [int[]] $Context = @(4096, 8192, 16384),
    [long] $VramCapacityBytes = 0,
    [ValidateRange(1, 900)]
    [int] $Timeout = 180,
    [string] $OutputDirectory = '.council-local'
)

$ErrorActionPreference = 'Stop'
$directory = New-Item -ItemType Directory -Force -Path $OutputDirectory
$reportPath = Join-Path $directory.FullName 'benchmark.json'
$samplesPath = Join-Path $directory.FullName 'hardware-samples.json'
$visibleMemory = [long](Get-CimInstance Win32_OperatingSystem).TotalVisibleMemorySize * 1024
$counters = @(
    '\GPU Adapter Memory(*)\Dedicated Usage'
    '\GPU Engine(*)\Utilization Percentage'
    '\Memory\Available Bytes'
)

# Resolve the counters first so unavailable telemetry cannot be mistaken for zeros.
$availableCounters = @(
    foreach ($counter in $counters) {
        try {
            $null = Get-Counter -Counter $counter -MaxSamples 1
            $counter
        } catch {
            Write-Warning "Unavailable counter: $counter"
        }
    }
)
$sampler = Start-ThreadJob -ArgumentList $visibleMemory,$availableCounters -ScriptBlock {
    param([long] $VisibleMemory, [string[]] $Paths)
    if (!$Paths.Count) { return }
    while ($true) {
        # Refresh the wildcard instances to include inference processes created after startup.
        $counterSet = Get-Counter -Counter $Paths -MaxSamples 1 -ErrorAction SilentlyContinue
        if ($null -eq $counterSet) { Start-Sleep -Seconds 1; continue }
        $processes = @(Get-Process -Name 'ollama*','llama-server*' -ErrorAction SilentlyContinue |
            Select-Object -ExpandProperty Id)
        $dedicated = @{}
        $ollamaUtilization = @{}
        $usedMemory = $null
        foreach ($sample in $counterSet.CounterSamples) {
            if ($sample.Status -ne 0) { continue }
            if ($sample.Path -like '*\dedicated usage') {
                $dedicated[$sample.InstanceName] = [long]$sample.CookedValue
            } elseif ($sample.Path -like '*\memory\available bytes') {
                $usedMemory = $VisibleMemory - [long]$sample.CookedValue
            } elseif ($sample.InstanceName -match '^pid_(\d+)_(luid_0x[0-9a-f]+_0x[0-9a-f]+_phys_\d+)_eng_') {
                if ($processes -contains [int]$Matches[1]) {
                    $adapter = $Matches[2]
                    $ollamaUtilization[$adapter] = [math]::Max(
                        [double]$ollamaUtilization[$adapter], [math]::Round($sample.CookedValue, 2)
                    )
                }
            }
        }
        if ($null -eq $usedMemory) {
            $freeMemory = (Get-CimInstance Win32_OperatingSystem -ErrorAction SilentlyContinue).FreePhysicalMemory
            if ($null -ne $freeMemory) { $usedMemory = $VisibleMemory - [long]$freeMemory * 1024 }
        }
        [pscustomobject]@{
            unix_ms = ([datetimeoffset]$counterSet.Timestamp).ToUnixTimeMilliseconds()
            dedicated_bytes_by_adapter = $dedicated
            ollama_busiest_engine_percent_by_adapter = $ollamaUtilization
            system_ram_used_bytes = $usedMemory
        }
    }
}

$arguments = @('-m', 'ai_council', 'benchmark', '--timeout', $Timeout)
foreach ($tag in $Model) { $arguments += @('--model', $tag) }
foreach ($tokens in $Context) { $arguments += @('--context', $tokens) }
if ($VramCapacityBytes -gt 0) { $arguments += @('--vram-capacity-bytes', $VramCapacityBytes) }

$exitCode = 1
try {
    & python @arguments > $reportPath
    $exitCode = $LASTEXITCODE
} finally {
    Stop-Job -Job $sampler
    $samples = @(Receive-Job -Job $sampler -ErrorAction Continue)
    Remove-Job -Job $sampler
    ConvertTo-Json -Depth 5 -InputObject $samples | Set-Content -Encoding utf8 -LiteralPath $samplesPath
}

exit $exitCode
