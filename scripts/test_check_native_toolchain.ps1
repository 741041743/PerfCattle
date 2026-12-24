# test_check_native_toolchain.ps1
#
# Smoke tests for check_native_toolchain.ps1 (Windows PowerShell 5.1 compatible).
#
# Cases:
#   1. Normal run on this machine: exits 0, prints "Toolchain: PASS" and a
#      "Python: <version>" line.
#   2. Broken candidates earlier on PATH (fake cmake.exe / ninja.exe that exist
#      but do not run as the real tools): PATH is tried before the portable
#      fallback paths, the fake candidates are rejected, and the check must
#      still PASS reporting the real installed tool versions.
#   3. PC_TOOLCHAIN_FORCE_MISSING=1: every lookup reports missing, the check
#      exits non-zero and prints MISSING: diagnostics for all requirements.
#   4. scripts/zig-cxx.cmd with PC_ZIG pointing at a temp directory that has no
#      zig.exe: the wrapper must fall through and compile a trivial .cpp file.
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

function Get-ReportedVersion {
    param([string]$Text, [string]$Label)
    $m = [regex]::Match($Text, '(?m)^' + [regex]::Escape($Label) + ': (\d+\.\d+(?:\.\d+)?)\s*$')
    if ($m.Success) { return $m.Groups[1].Value }
    return $null
}

function Get-RealToolVersion {
    param([string]$Exe, [string]$Pattern)
    if (-not (Test-Path -LiteralPath $Exe -PathType Leaf)) { return $null }
    try {
        $out = (& $Exe --version 2>&1 | Out-String)
        if ($LASTEXITCODE -ne 0) { return $null }
        $m = [regex]::Match($out, $Pattern)
        if ($m.Success) { return $m.Groups[1].Value }
    } catch {
        return $null
    }
    return $null
}

# Case 1: normal run must pass.
$normal = Invoke-CheckScript
Write-CaseOutput 'normal check' $normal
if ($normal.ExitCode -ne 0) { Add-TestFailure "normal check exited $($normal.ExitCode), expected 0" }
if ($normal.Text -notmatch '(?m)^Toolchain: PASS\s*$') { Add-TestFailure 'normal check did not print Toolchain: PASS' }
if ($normal.Text -notmatch '(?m)^Python: \d') { Add-TestFailure 'normal check did not print a Python: version line' }
if ($normal.Text -notmatch '(?m)^GoogleTest: ') { Add-TestFailure 'normal check did not print a GoogleTest: diagnostic line' }

# Expected versions of the real installed portable tools (fallback: the
# versions reported by the normal run, which already resolved the real tools).
$realCmake = Get-RealToolVersion 'D:\tools\pypi_tools\cmake\data\bin\cmake.exe' '(?m)cmake version\s+(\d+\.\d+(?:\.\d+)?)'
if ($null -eq $realCmake) { $realCmake = Get-ReportedVersion -Text $normal.Text -Label 'CMake' }
$realNinja = Get-RealToolVersion 'D:\tools\pypi_tools\bin\ninja.exe' '(?m)^\s*(\d+\.\d+(?:\.\d+)?)'
if ($null -eq $realNinja) { $realNinja = Get-ReportedVersion -Text $normal.Text -Label 'Ninja' }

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
        $shadowedCmake = Get-ReportedVersion -Text $shadowed.Text -Label 'CMake'
        $shadowedNinja = Get-ReportedVersion -Text $shadowed.Text -Label 'Ninja'
        if ([string]::IsNullOrEmpty($realCmake)) {
            Add-TestFailure 'could not determine the real installed CMake version'
        } elseif ($shadowedCmake -ne $realCmake) {
            Add-TestFailure "broken-candidate check reported CMake '$shadowedCmake', expected real tool version '$realCmake'"
        }
        if ([string]::IsNullOrEmpty($realNinja)) {
            Add-TestFailure 'could not determine the real installed Ninja version'
        } elseif ($shadowedNinja -ne $realNinja) {
            Add-TestFailure "broken-candidate check reported Ninja '$shadowedNinja', expected real tool version '$realNinja'"
        }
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

# Case 4: zig-cxx.cmd must fall through when PC_ZIG is a directory without zig.exe.
$wrapper = Join-Path $scriptDir 'zig-cxx.cmd'
if (-not (Test-Path -LiteralPath $wrapper -PathType Leaf)) {
    Add-TestFailure "zig-cxx wrapper not found: $wrapper"
} else {
    $zigTemp = Join-Path ([System.IO.Path]::GetTempPath()) ('perfcattle-zig-test-' + [Guid]::NewGuid().ToString('N'))
    $src = Join-Path $zigTemp 'hello.cpp'
    $exe = Join-Path $zigTemp 'hello.exe'
    $hadZig = -not [string]::IsNullOrEmpty([Environment]::GetEnvironmentVariable('PC_ZIG', 'Process'))
    $previousZig = [Environment]::GetEnvironmentVariable('PC_ZIG', 'Process')
    try {
        [void](New-Item -ItemType Directory -Path $zigTemp -Force)
        [System.IO.File]::WriteAllText($src, "int main() { return 0; }`r`n")
        [Environment]::SetEnvironmentVariable('PC_ZIG', $zigTemp, 'Process')
        $zigOut = New-Object System.Collections.Generic.List[string]
        $zigExit = -1
        $cmdLine = 'call "' + $wrapper + '" "' + $src + '" -o "' + $exe + '"'
        & cmd.exe /c $cmdLine 2>&1 | ForEach-Object {
            if ($null -ne $_) { [void]$zigOut.Add($_.ToString()) }
        }
        $zigExit = $LASTEXITCODE
        Write-Output "--- zig-cxx with PC_ZIG dir missing zig.exe (exit $zigExit) ---"
        foreach ($line in $zigOut) { Write-Output "  $line" }
        if ($zigExit -ne 0) { Add-TestFailure "zig-cxx compile exited $zigExit, expected 0" }
        if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) { Add-TestFailure "zig-cxx did not produce $exe" }
    } finally {
        if ($hadZig) {
            [Environment]::SetEnvironmentVariable('PC_ZIG', $previousZig, 'Process')
        } else {
            [Environment]::SetEnvironmentVariable('PC_ZIG', $null, 'Process')
        }
        if (Test-Path -LiteralPath $zigTemp) {
            Remove-Item -LiteralPath $zigTemp -Recurse -Force -ErrorAction SilentlyContinue
        }
    }
}

if ($script:TestFailures.Count -gt 0) {
    Write-Output ("toolchain check tests: FAIL ({0} problem(s))" -f $script:TestFailures.Count)
    exit 1
}

Write-Output 'toolchain check tests: PASS'
exit 0
