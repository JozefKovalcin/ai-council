[CmdletBinding()]
param(
    [Parameter(Mandatory)] [ValidatePattern('^[0-9a-fA-F]{40}$')] [string] $Revision,
    [switch] $Apply
)

$ErrorActionPreference = 'Stop'
Set-StrictMode -Version Latest
. (Join-Path $PSScriptRoot '_windows.ps1')

$git = Get-CouncilCommand 'git.exe'
$python = Get-CouncilPython

function Read-UpdateGit([string[]] $Arguments, [string] $Description) {
    $result = & $git -C $CouncilRoot @Arguments
    if ($LASTEXITCODE -ne 0) { throw "$Description failed (exit code $LASTEXITCODE)." }
    return $result
}

function Assert-CleanCheckout {
    if (@(Read-UpdateGit @('status', '--porcelain', '--untracked-files=normal') 'Git status').Count -ne 0) {
        throw 'Commit or move current working changes before applying an update.'
    }
}

function Remove-UpdateStage([string] $Path) {
    $resolved = (Resolve-Path -LiteralPath $Path).Path
    $runtimePath = (Resolve-Path -LiteralPath $CouncilRuntime).Path
    if ((Split-Path -Parent $resolved) -ne $runtimePath -or
        (Split-Path -Leaf $resolved) -cnotmatch '^candidate-[0-9a-f]{32}$') {
        throw "Unexpected update staging path: $resolved"
    }
    Assert-CouncilOrdinaryPath $resolved
    Remove-Item -LiteralPath $resolved -Recurse -Force
}

$lock = Enter-CouncilLifecycle
$workload = $null
$stage = $null
$preserveStage = $false
try {
    $gitRoot = Read-UpdateGit @('rev-parse', '--show-toplevel') 'Git checkout lookup'
    if ((Resolve-Path -LiteralPath $gitRoot).Path -ne (Resolve-Path -LiteralPath $CouncilRoot).Path) {
        throw 'Run this script from its own AI Council Git checkout.'
    }
    $original = Read-UpdateGit @('rev-parse', '--verify', 'HEAD') 'Current revision lookup'
    $candidate = Read-UpdateGit @('rev-parse', '--verify', "$Revision^{commit}") 'Local candidate lookup'
    if ($candidate -ne $Revision) { throw 'Supply the full hash of a commit already present in this checkout.' }

    & $git -C $CouncilRoot merge-base --is-ancestor $original $candidate
    if ($LASTEXITCODE -ne 0) { throw 'The candidate does not fast-forward the current revision.' }
    if ($candidate -eq $original -and $Apply) {
        Write-Output "AI Council is already at $candidate."
        return
    }
    if ($Apply) {
        $workload = Enter-CouncilWorkload
        Assert-CleanCheckout
        if ($null -ne (Get-CouncilLauncherProcess (Get-CouncilLaunch)) -or (Test-CouncilPort 8765)) {
            throw 'Stop the AI Council web service before applying an update.'
        }
        $manifests = @('requirements-web.txt', 'pyproject.toml', 'web/package.json', 'web/package-lock.json')
        $dependencyChanges = Read-UpdateGit (@('diff', '--name-only', $original, $candidate, '--') + $manifests) 'Dependency comparison'
        if ($null -ne $dependencyChanges) {
            throw 'This commit changes dependency manifests. Prepare and test it in a separate checkout with setup.ps1.'
        }
    }

    $stage = Join-Path $CouncilRuntime ('candidate-' + [Guid]::NewGuid().ToString('N'))
    $source = Join-Path $stage 'source'
    [void] [IO.Directory]::CreateDirectory($stage)
    $archive = Join-Path $stage 'candidate.zip'
    Invoke-CouncilCommand $git @('-C', $CouncilRoot, 'archive', '--format=zip', "--output=$archive", $candidate) 'Candidate archive'
    Expand-Archive -LiteralPath $archive -DestinationPath $source
    Push-Location -LiteralPath $source
    try {
        Invoke-CouncilCommand $python @('-m', 'unittest', 'discover', '-s', 'tests', '-v') 'Candidate core tests'
        Invoke-CouncilCommand $python @('-m', 'unittest', 'discover', '-s', 'tests/web', '-v') 'Candidate web API tests'
        Invoke-CouncilCommand $python @('-m', 'compileall', '-q', 'ai_council', 'tests') 'Candidate compilation'
    }
    finally { Pop-Location }
    if (!$Apply) {
        Write-Output "Validated local candidate $candidate. The current checkout was not changed."
        return
    }

    $headNow = Read-UpdateGit @('rev-parse', '--verify', 'HEAD') 'Current revision check'
    if ($headNow -ne $original) { throw 'The checkout moved during validation. Select the candidate again.' }
    Assert-CleanCheckout
    $npm = Get-CouncilCommand 'npm.cmd'
    $dist = Join-Path $CouncilRoot 'web\dist'
    $savedDist = Join-Path $stage 'previous-dist'
    $failedDist = Join-Path $stage 'failed-dist'
    foreach ($path in @((Join-Path $CouncilRoot 'web'), $dist, $savedDist, $failedDist)) {
        Assert-CouncilOrdinaryPath $path
        $absolutePath = [IO.Path]::GetFullPath($path)
        if (!$absolutePath.StartsWith($CouncilRoot + [IO.Path]::DirectorySeparatorChar, [StringComparison]::OrdinalIgnoreCase)) {
            throw "Unexpected frontend build path: $path"
        }
    }
    if (Test-Path -LiteralPath $dist) { Move-Item -LiteralPath $dist -Destination $savedDist }
    try {
        Invoke-CouncilCommand $git @('-C', $CouncilRoot, 'merge', '--ff-only', $candidate) 'Fast-forward update'
        Push-Location -LiteralPath $CouncilRoot
        try { Invoke-CouncilCommand $npm @('--prefix', 'web', 'run', 'build') 'Updated frontend build' }
        finally { Pop-Location }
    }
    catch {
        $updateError = $_
        try {
            $headNow = Read-UpdateGit @('rev-parse', '--verify', 'HEAD') 'Rollback revision check'
            if ($headNow -eq $candidate) {
                Assert-CleanCheckout
                Invoke-CouncilCommand $git @('-C', $CouncilRoot, 'reset', '--keep', $original) 'Restore previous revision'
            } elseif ($headNow -ne $original) {
                throw 'Git HEAD changed to an unexpected revision during update.'
            }
            if (Test-Path -LiteralPath $dist) {
                Assert-CouncilOrdinaryPath $dist
                Move-Item -LiteralPath $dist -Destination $failedDist
            }
            if (Test-Path -LiteralPath $savedDist) { Move-Item -LiteralPath $savedDist -Destination $dist }
        }
        catch {
            $preserveStage = $true
            throw "Update failed. Automatic rollback could not finish. Preserve $stage and inspect the checkout. $($_.Exception.Message)"
        }
        throw "Update failed and the previous revision was restored. $($updateError.Exception.Message)"
    }
    Write-Output "Updated AI Council to $candidate."
}
finally {
    try {
        if (!$preserveStage -and $null -ne $stage -and (Test-Path -LiteralPath $stage)) {
            Remove-UpdateStage $stage
        }
    }
    finally {
        if ($null -ne $workload) { $workload.Dispose() }
        $lock.Dispose()
    }
}
