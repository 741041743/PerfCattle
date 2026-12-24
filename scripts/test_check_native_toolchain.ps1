# test_check_native_toolchain.ps1
#
# Smoke tests for check_native_toolchain.ps1 (Windows PowerShell 5.1 compatible).
#
# Cases:
#   1. Normal run on this machine: exits 0 and prints "Toolchain: PASS".
#   2. Broken candidates earlier on PATH (fake cmake.exe / ninja.exe that exist
#      but do not run as the real tools): the check must still find working
#      tools and PASS instead of selecting the broken candidates.
#   3. PC_TOOLCHAIN_FORCE_MISSING=1: every lookup reports missing, the check
#      exits non-zero and prints MISSING: diagnostics for all requirements.
#
# The PC_TOOLCHAIN_FORCE_MISSING hook can only force a FAIL; it never skips a
# check or turns a failure into a pass.

$ErrorActionPreference = 'Continue'

$scriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$checkScript = Join-Path $scriptDir 'check_native_toolchain.ps1'
if (-not (Test-Path -LiteralPath $checkScript -PathType Leaf)) {
    Write-Output "ERROR: check script not found: $checkScript"
    exit 1
}

$psExe = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
if (-not (Test-Path -LiteralPath $psExe -PathType Leaf)) { $psExe = 'powershell.exe' }

function Invoke-CheckScript {
    param(
        [string]$ForceMissing,
        [string]$PrependPath
    )
    $hadForce = -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable('PC_TOOLCHAIN_FORCE_MISSING', 'Process'))
    $previousForce = [Environment]::GetEnvironmentVariable('PC_TOOLCHAIN_FORCE_MISSING', 'Process')
    $previousPath = $env:PATH

    if (-not [string]::IsNullOrEmpty($ForceMissing)) {
        [Environment]::SetEnvironmentVariable('PC_TOOLCHAIN_FORCE_MISSING', $ForceMissing, 'Process')
    } else {
        [Environment]::SetEnvironmentVariable('PC_TOOLCHAIN_FORCE_MISSING', $null, 'Process')
    }
    if (-not [string]::IsNullOrEmpty($PrependPath)) {
        $env:PATH = $PrependPath + ';' + $previousPath
    }

    $output = New-Object System.Collections.Generic.List[string]
    $code = -1
    try {
        & $psExe -NoProfile -ExecutionPolicy Bypass -File $checkScript 2>&1 | ForEach-Object {
            if ($null -ne $_) { [void]$output.Add($_.ToString()) }
        }
        $code = $LASTEXITCODE
    } finally {
        if ($hadForce) {
            [Environment]::SetEnvironmentVariable('PC_TOOLCHAIN_FORCE_MISSING', $previousForce, 'Process')
        } else {
            [Environment]::SetEnvironmentVariable('PC_TOOLCHAIN_FORCE_MISSING', $null, 'Process')
        }
        $env:PATH = $previousPath
    }

    return [pscustomobject]@{
        ExitCode = $code
        Output   = $output.ToArray()
        Text     = ($output -join "`n")
    }
}

$script:TestFailures = New-Object System.Collections.Generic.List[string]

function Add-TestFailure {
    param([string]$Message)
    [void]$script:TestFailures.Add($Message)
    Write-Output "FAIL: $Message"
}

function Write-CaseOutput {
    param([string]$Label, $Result)
    Write-Output "--- $Label (exit $($Result.ExitCode)) ---"
    foreach ($line in $Result.Output) { Write-Output "  $line" }
}

# Case 1: normal run must pass.
$normal = Invoke-CheckScript
Write-CaseOutput 'normal check' $normal
if ($normal.ExitCode -ne 0) { Add-TestFailure "normal check exited $($normal.ExitCode), expected 0" }
if ($normal.Text -notmatch '(?m)^Toolchain: PASS\s*$') { Add-TestFailure 'normal check did not print Toolchain: PASS' }

# Case 2: broken candidates earlier on PATH must not shadow working tools.
$tempDir = Join-Path ([System.IO.Path]::GetTempPath()) ('perfcattle-toolchain-test-' + [Guid]::NewGuid().ToString('N'))
$whoami = Join-Path $env:SystemRoot 'System32\whoami.exe'
try {
    [void](New-Item -ItemType Directory -Path $tempDir -Force)
    if (Test-Path -LiteralPath $whoami -PathType Leaf) {
        Copy-Item -LiteralPath $whoami -Destination (Join-Path $tempDir 'cmake.exe') -Force
        Copy-Item -LiteralPath $whoami -Destination (Join-Path $tempDir 'ninja.exe') -Force
        $shadowed = Invoke-CheckScript -PrependPath $tempDir
        Write-CaseOutput 'broken PATH candidates' $shadowed
        if ($shadowed.ExitCode -ne 0) { Add-TestFailure "broken-candidate check exited $($shadowed.ExitCode), expected 0" }
        if ($shadowed.Text -notmatch '(?m)^Toolchain: PASS\s*$') { Add-TestFailure 'broken-candidate check did not print Toolchain: PASS' }
    } else {
        Write-Output 'SKIP: whoami.exe not found; skipping broken-candidate case'
    }
} finally {
    if (Test-Path -LiteralPath $tempDir) {
        Remove-Item -LiteralPath $tempDir -Recurse -Force -ErrorAction SilentlyContinue
    }
}

# Case 3: forced-missing environment must fail with MISSING: diagnostics.
$missing = Invoke-CheckScript -ForceMissing '1'
Write-CaseOutput 'forced missing' $missing
if ($missing.ExitCode -eq 0) { Add-TestFailure 'forced-missing check exited 0, expected non-zero' }
$expectedPatterns = @(
    'MISSING: CMake',
    'MISSING: Ninja',
    'MISSING: C\+\+ compiler',
    'MISSING: Windows SDK',
    'MISSING: Python',
    'Toolchain: FAIL'
)
foreach ($pattern in $expectedPatterns) {
    if ($missing.Text -notmatch $pattern) { Add-TestFailure "forced-missing output missing pattern: $pattern" }
}

if ($script:TestFailures.Count -gt 0) {
    Write-Output ("toolchain check tests: FAIL ({0} problem(s))" -f $script:TestFailures.Count)
    exit 1
}

Write-Output 'toolchain check tests: PASS'
exit 0
