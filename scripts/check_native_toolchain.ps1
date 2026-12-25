# check_native_toolchain.ps1
#
# Verifies the Windows native C++ toolchain required to build PerfCattle's
# native GPU engine (native/gpu_engine).
#
# The script is compatible with Windows PowerShell 5.1 and prints:
#   MSVC / fallback compiler
#   Windows SDK version
#   CMake version (>= 3.25)
#   Ninja version (>= 1.11)
#   Python version (>= 3.10)
# and exits non-zero with clear MISSING: diagnostics when a requirement fails.
#
# Every candidate discovered for CMake / Ninja / Python / compiler is executed
# and version-checked before it is accepted; broken or too-old candidates (for
# example the pip cmake console-script stub) are skipped in favour of the next
# candidate instead of shadowing a working tool.
#
# Supported compiler setups:
#   * MSVC (cl.exe + link.exe, discovered on PATH or via vswhere)
#   * clang++ / g++ fallback (PATH or default LLVM install locations)
#   * zig (portable ziglang at D:\tools\pypi_tools\ziglang\zig.exe or on PATH)
#
# When a non-MSVC compiler is used, cl.exe/link.exe are NOT required, but the
# Windows SDK headers/libs (d3d11.h + d3d11.lib) are still required.
#
# GoogleTest is checked as an informational diagnostic: native test builds
# need a local source for offline configuration (FETCHCONTENT_SOURCE_DIR_GOOGLETEST
# or PC_GOOGLETEST_SOURCE); packaging builds pass -DBUILD_TESTING=OFF and do not
# require it.
#
# Test hook: setting PC_TOOLCHAIN_FORCE_MISSING=1 makes all tool lookups report
# missing (used by scripts/test_check_native_toolchain.ps1). It can only force
# a FAIL, never bypass a check or turn a failure into a pass.

$ErrorActionPreference = 'Continue'

function Add-Failure {
    param([string]$Message)
    [void]$script:Failures.Add($Message)
}

function Test-ForceMissingTools {
    return ($env:PC_TOOLCHAIN_FORCE_MISSING -eq '1')
}

function Get-ProgramFilesX86 {
    $p = [Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFilesX86)
    if ([string]::IsNullOrEmpty($p)) { $p = ${env:ProgramFiles(x86)} }
    if ([string]::IsNullOrEmpty($p)) { $p = 'C:\Program Files (x86)' }
    return $p
}

function Add-Candidate {
    param(
        [System.Collections.Generic.List[string]]$List,
        [string]$Path
    )
    if ([string]::IsNullOrWhiteSpace($Path)) { return }
    foreach ($existing in $List) {
        if ($existing.Equals($Path, [System.StringComparison]::OrdinalIgnoreCase)) { return }
    }
    [void]$List.Add($Path)
}

function Get-PathCandidates {
    param([string]$Name)
    $results = New-Object System.Collections.Generic.List[string]
    $commands = @(Get-Command -Name $Name -CommandType Application -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $commands) {
        if ($null -eq $cmd.Source) { continue }
        Add-Candidate -List $results -Path $cmd.Source
    }
    return $results.ToArray()
}

function Find-OnPath {
    param([string]$Name)
    $cmd = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $cmd) { return $null }
    return $cmd.Source
}

function Invoke-ToolProbe {
    param(
        [string]$Path,
        [string[]]$Arguments
    )
    try {
        if ($null -eq $Arguments) { $Arguments = @() }
        $output = & $Path @Arguments 2>&1
        $code = $LASTEXITCODE
        if ($null -eq $code) { $code = -1 }
        $text = ($output | Out-String)
        if ($null -eq $text) { $text = '' }
        return [pscustomobject]@{
            Text     = $text
            ExitCode = [int]$code
        }
    } catch {
        return [pscustomobject]@{
            Text     = ''
            ExitCode = -1
        }
    }
}

function Get-VersionString {
    param(
        [string]$Text,
        [string]$Pattern
    )
    if ([string]::IsNullOrEmpty($Text)) { return $null }
    $m = [regex]::Match($Text, $Pattern)
    if (-not $m.Success) { return $null }
    if ($m.Groups.Count -gt 1) { return $m.Groups[1].Value }
    return $m.Value
}

function Test-MinimumVersion {
    param(
        [string]$Actual,
        [string]$Minimum
    )
    try {
        $a = [version]$Actual
        $m = [version]$Minimum
        return ($a -ge $m)
    } catch {
        return $false
    }
}

function Format-TriedDetail {
    param($Tried)
    $items = @($Tried)
    if ($items.Count -eq 0) { return '' }
    return '; tried: ' + ($items -join '; ')
}

function Resolve-ToolCandidate {
    param(
        [string[]]$Candidates,
        [string[]]$Arguments,
        [string]$VersionPattern,
        [string]$MinimumVersion
    )
    $tried = New-Object System.Collections.Generic.List[string]
    if ($null -eq $Candidates) { $Candidates = @() }
    foreach ($candidate in $Candidates) {
        if ([string]::IsNullOrEmpty($candidate)) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) {
            [void]$tried.Add("$candidate (not found)")
            continue
        }
        $probe = Invoke-ToolProbe -Path $candidate -Arguments $Arguments
        if ($probe.ExitCode -ne 0) {
            [void]$tried.Add("$candidate (exited $($probe.ExitCode))")
            continue
        }
        $version = Get-VersionString -Text $probe.Text -Pattern $VersionPattern
        if ($null -eq $version) {
            [void]$tried.Add("$candidate (failed to run or no recognized version)")
            continue
        }
        if (-not [string]::IsNullOrEmpty($MinimumVersion)) {
            if (-not (Test-MinimumVersion -Actual $version -Minimum $MinimumVersion)) {
                [void]$tried.Add("$candidate (version $version < $MinimumVersion)")
                continue
            }
        }
        return [pscustomobject]@{
            Path    = $candidate
            Version = $version
            Tried   = $tried.ToArray()
        }
    }
    return [pscustomobject]@{
        Path    = $null
        Version = $null
        Tried   = $tried.ToArray()
    }
}

function Resolve-CMake {
    if (Test-ForceMissingTools) {
        return [pscustomobject]@{
            Path    = $null
            Version = $null
            Tried   = @('forced missing by PC_TOOLCHAIN_FORCE_MISSING')
        }
    }
    $candidates = New-Object System.Collections.Generic.List[string]
    # PATH candidates first, then known-good portable CMake paths. Every
    # candidate is executed and version-validated, so the broken pip
    # console-script stub D:\tools\pypi_tools\bin\cmake.exe (which fails to
    # run) is skipped even when its directory comes first on PATH.
    foreach ($p in @(Get-PathCandidates 'cmake.exe')) { Add-Candidate -List $candidates -Path $p }
    Add-Candidate -List $candidates -Path 'D:\tools\pypi_tools\cmake\data\bin\cmake.exe'
    Add-Candidate -List $candidates -Path 'D:\tools\dist\cmake\bin\cmake.exe'
    return Resolve-ToolCandidate -Candidates $candidates.ToArray() `
        -Arguments @('--version') `
        -VersionPattern '(?m)cmake version\s+(\d+\.\d+(?:\.\d+)?)' `
        -MinimumVersion '3.25'
}

function Resolve-Ninja {
    if (Test-ForceMissingTools) {
        return [pscustomobject]@{
            Path    = $null
            Version = $null
            Tried   = @('forced missing by PC_TOOLCHAIN_FORCE_MISSING')
        }
    }
    $candidates = New-Object System.Collections.Generic.List[string]
    # PATH candidates first, then known-good portable Ninja paths.
    foreach ($p in @(Get-PathCandidates 'ninja.exe')) { Add-Candidate -List $candidates -Path $p }
    Add-Candidate -List $candidates -Path 'D:\tools\pypi_tools\bin\ninja.exe'
    Add-Candidate -List $candidates -Path 'D:\tools\dist\ninja\ninja.exe'
    return Resolve-ToolCandidate -Candidates $candidates.ToArray() `
        -Arguments @('--version') `
        -VersionPattern '(?m)^\s*(\d+\.\d+(?:\.\d+)?)' `
        -MinimumVersion '1.11'
}

function Add-DefaultPythonCandidates {
    param([System.Collections.Generic.List[object]]$List)
    $roots = New-Object System.Collections.Generic.List[string]

    $localAppData = [Environment]::GetFolderPath([Environment+SpecialFolder]::LocalApplicationData)
    if (-not [string]::IsNullOrEmpty($localAppData)) {
        Add-Candidate -List $roots -Path (Join-Path $localAppData 'Programs\Python')
    } elseif (-not [string]::IsNullOrEmpty($env:LOCALAPPDATA)) {
        Add-Candidate -List $roots -Path (Join-Path $env:LOCALAPPDATA 'Programs\Python')
    }

    $programFiles = [Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFiles)
    if (-not [string]::IsNullOrEmpty($programFiles)) {
        Add-Candidate -List $roots -Path $programFiles
    }
    Add-Candidate -List $roots -Path (Get-ProgramFilesX86)

    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
        $dirs = New-Object System.Collections.Generic.List[object]
        foreach ($d in @(Get-ChildItem -LiteralPath $root -Directory -Filter 'Python*' -ErrorAction SilentlyContinue)) {
            $parsed = New-Object System.Version(0, 0)
            $m = [regex]::Match($d.Name, '^Python(\d)\.?(\d+)')
            if ($m.Success) {
                $candidateVersion = $m.Groups[1].Value + '.' + $m.Groups[2].Value
                [void][version]::TryParse($candidateVersion, [ref]$parsed)
            }
            [void]$dirs.Add([pscustomobject]@{
                FullName = $d.FullName
                Version  = $parsed
            })
        }
        foreach ($d in @($dirs | Sort-Object Version -Descending)) {
            $exe = Join-Path $d.FullName 'python.exe'
            if (Test-Path -LiteralPath $exe -PathType Leaf) {
                [void]$List.Add([pscustomobject]@{ Path = $exe; Arguments = @('--version') })
            }
        }
    }
}

function Find-Python {
    if (Test-ForceMissingTools) {
        return [pscustomobject]@{
            Path    = $null
            Version = $null
            Tried   = @('forced missing by PC_TOOLCHAIN_FORCE_MISSING')
        }
    }
    $candidates = New-Object System.Collections.Generic.List[object]
    foreach ($p in @(Get-PathCandidates 'python.exe')) {
        [void]$candidates.Add([pscustomobject]@{ Path = $p; Arguments = @('--version') })
    }
    foreach ($p in @(Get-PathCandidates 'python3.exe')) {
        [void]$candidates.Add([pscustomobject]@{ Path = $p; Arguments = @('--version') })
    }
    foreach ($p in @(Get-PathCandidates 'py.exe')) {
        [void]$candidates.Add([pscustomobject]@{ Path = $p; Arguments = @('-3', '--version') })
    }
    # Default install locations when Python is not on PATH / py.exe is absent.
    Add-DefaultPythonCandidates -List $candidates

    $tried = New-Object System.Collections.Generic.List[string]
    foreach ($candidate in $candidates) {
        if (-not (Test-Path -LiteralPath $candidate.Path -PathType Leaf)) {
            [void]$tried.Add("$($candidate.Path) (not found)")
            continue
        }
        $probe = Invoke-ToolProbe -Path $candidate.Path -Arguments $candidate.Arguments
        if ($probe.ExitCode -ne 0) {
            [void]$tried.Add("$($candidate.Path) (exited $($probe.ExitCode))")
            continue
        }
        $version = Get-VersionString -Text $probe.Text -Pattern 'Python\s+(\d+\.\d+(?:\.\d+)?)'
        if ($null -eq $version) {
            [void]$tried.Add("$($candidate.Path) (failed to run or no Python version)")
            continue
        }
        if (-not (Test-MinimumVersion -Actual $version -Minimum '3.10')) {
            [void]$tried.Add("$($candidate.Path) (Python $version < 3.10)")
            continue
        }
        return [pscustomobject]@{
            Path    = $candidate.Path
            Version = $version
            Tried   = $tried.ToArray()
        }
    }
    return [pscustomobject]@{
        Path    = $null
        Version = $null
        Tried   = $tried.ToArray()
    }
}

function Find-Msvc {
    if (Test-ForceMissingTools) { return $null }
    $clPath = Find-OnPath 'cl.exe'

    if ($null -eq $clPath) {
        $pf86 = Get-ProgramFilesX86
        $vswhere = Join-Path $pf86 'Microsoft Visual Studio\Installer\vswhere.exe'
        if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
            $vswhereArgs = @(
                '-latest',
                '-products', '*',
                '-requires', 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64',
                '-property', 'installationPath'
            )
            $installs = @(& $vswhere @vswhereArgs 2>$null)
            foreach ($install in $installs) {
                if ([string]::IsNullOrWhiteSpace($install)) { continue }
                $vcTools = Join-Path $install.Trim() 'VC\Tools\MSVC'
                if (-not (Test-Path -LiteralPath $vcTools -PathType Container)) { continue }
                $versionDirs = New-Object System.Collections.Generic.List[object]
                foreach ($d in @(Get-ChildItem -LiteralPath $vcTools -Directory -ErrorAction SilentlyContinue)) {
                    $parsed = New-Object System.Version(0, 0)
                    if (-not [version]::TryParse($d.Name, [ref]$parsed)) {
                        $parsed = New-Object System.Version(0, 0)
                    }
                    [void]$versionDirs.Add([pscustomobject]@{
                        Name     = $d.Name
                        FullName = $d.FullName
                        Version  = $parsed
                    })
                }
                foreach ($v in @($versionDirs | Sort-Object Version -Descending)) {
                    $direct = Join-Path $v.FullName 'bin\Hostx64\x64\cl.exe'
                    if (Test-Path -LiteralPath $direct -PathType Leaf) {
                        $clPath = $direct
                        break
                    }
                    $found = @(Get-ChildItem -LiteralPath $v.FullName -Filter 'cl.exe' -Recurse -File -ErrorAction SilentlyContinue |
                        Where-Object { $_.DirectoryName -match 'Hostx64\\x64$' } |
                        Select-Object -First 1)
                    if ($found.Count -gt 0) {
                        $clPath = $found[0].FullName
                        break
                    }
                }
                if ($null -ne $clPath) { break }
            }
        }
    }

    if ($null -eq $clPath) { return $null }

    $clDir = Split-Path -Parent $clPath
    $linkPath = $null
    $siblingLink = Join-Path $clDir 'link.exe'
    if (Test-Path -LiteralPath $siblingLink -PathType Leaf) {
        $linkPath = $siblingLink
    } else {
        $linkPath = Find-OnPath 'link.exe'
    }

    $version = $null
    # cl.exe without input files exits non-zero while printing its banner, so
    # the exit code is intentionally not required here.
    $clProbe = Invoke-ToolProbe -Path $clPath -Arguments @()
    $version = Get-VersionString -Text $clProbe.Text -Pattern 'Version\s+(\d+\.\d+(?:\.\d+)?)'
    if ($null -eq $version) {
        try {
            $info = (Get-Item -LiteralPath $clPath).VersionInfo
            if ($null -ne $info -and -not [string]::IsNullOrEmpty($info.ProductVersion)) {
                $version = Get-VersionString -Text $info.ProductVersion -Pattern '(\d+\.\d+(?:\.\d+)?)'
            }
        } catch {
            $version = $null
        }
    }
    if ($null -eq $version) { $version = 'unknown' }

    return [pscustomobject]@{
        ClPath   = $clPath
        LinkPath = $linkPath
        Version  = $version
    }
}

function Find-ClangOrGcc {
    if (Test-ForceMissingTools) { return $null }

    $clangCandidates = New-Object System.Collections.Generic.List[string]
    foreach ($p in @(Get-PathCandidates 'clang++.exe')) { Add-Candidate -List $clangCandidates -Path $p }
    Add-Candidate -List $clangCandidates -Path 'C:\Program Files\LLVM\bin\clang++.exe'
    Add-Candidate -List $clangCandidates -Path (Join-Path (Get-ProgramFilesX86) 'LLVM\bin\clang++.exe')
    foreach ($clang in $clangCandidates) {
        if (-not (Test-Path -LiteralPath $clang -PathType Leaf)) { continue }
        $probe = Invoke-ToolProbe -Path $clang -Arguments @('--version')
        if ($probe.ExitCode -ne 0) { continue }
        # Require a parsed clang banner version; anything else is skipped in
        # favour of the next candidate (same semantics as Find-Zig).
        $ver = Get-VersionString -Text $probe.Text -Pattern '(?i)clang version\s+(\d+\.\d+(?:\.\d+)?)'
        if ($null -eq $ver) { continue }
        return [pscustomobject]@{ Kind = 'clang++'; Label = "clang++ $ver"; Version = $ver; Path = $clang }
    }

    $gppCandidates = New-Object System.Collections.Generic.List[string]
    foreach ($p in @(Get-PathCandidates 'g++.exe')) { Add-Candidate -List $gppCandidates -Path $p }
    foreach ($gpp in $gppCandidates) {
        if (-not (Test-Path -LiteralPath $gpp -PathType Leaf)) { continue }
        $probe = Invoke-ToolProbe -Path $gpp -Arguments @('--version')
        if ($probe.ExitCode -ne 0) { continue }
        # Require a GCC banner line that names g++ and carries a version.
        $ver = Get-VersionString -Text $probe.Text -Pattern '(?im)^[^\r\n]*g\+\+(?:\.exe)?[^\r\n]*?(\d+\.\d+(?:\.\d+)?)'
        if ($null -eq $ver) { continue }
        return [pscustomobject]@{ Kind = 'g++'; Label = "g++ $ver"; Version = $ver; Path = $gpp }
    }

    return $null
}

function Find-Zig {
    if (Test-ForceMissingTools) { return $null }
    $candidates = New-Object System.Collections.Generic.List[string]
    foreach ($p in @(Get-PathCandidates 'zig.exe')) { Add-Candidate -List $candidates -Path $p }
    Add-Candidate -List $candidates -Path 'D:\tools\pypi_tools\ziglang\zig.exe'
    foreach ($candidate in $candidates) {
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        $probe = Invoke-ToolProbe -Path $candidate -Arguments @('version')
        if ($probe.ExitCode -ne 0) { continue }
        $ver = Get-VersionString -Text $probe.Text -Pattern '(?m)^\s*(\d+\.\d+(?:\.\d+)?)'
        if ($null -eq $ver) { continue }
        return [pscustomobject]@{ Kind = 'zig'; Label = "zig c++ $ver"; Version = $ver; Path = $candidate }
    }
    return $null
}

function Find-WindowsSdk {
    if (Test-ForceMissingTools) { return $null }
    $pf86 = Get-ProgramFilesX86
    $root = Join-Path $pf86 'Windows Kits\10'
    $includeRoot = Join-Path $root 'Include'
    $libRoot = Join-Path $root 'Lib'
    if (-not (Test-Path -LiteralPath $includeRoot -PathType Container)) { return $null }

    $versionDirs = New-Object System.Collections.Generic.List[object]
    $dirs = @(Get-ChildItem -LiteralPath $includeRoot -Directory -ErrorAction SilentlyContinue)
    foreach ($d in $dirs) {
        $parsed = New-Object System.Version(0, 0)
        if ([version]::TryParse($d.Name, [ref]$parsed)) {
            [void]$versionDirs.Add([pscustomobject]@{
                Name = $d.Name
                FullName = $d.FullName
                Version = $parsed
            })
        }
    }

    $sorted = @($versionDirs | Sort-Object Version -Descending)
    foreach ($v in $sorted) {
        $header = Join-Path $v.FullName 'um\d3d11.h'
        $lib = Join-Path (Join-Path $libRoot $v.Name) 'um\x64\d3d11.lib'
        if ((Test-Path -LiteralPath $header -PathType Leaf) -and (Test-Path -LiteralPath $lib -PathType Leaf)) {
            return $v.Name
        }
    }
    return $null
}

function Find-GoogleTestSource {
    $candidates = New-Object System.Collections.Generic.List[string]
    Add-Candidate -List $candidates -Path $env:FETCHCONTENT_SOURCE_DIR_GOOGLETEST
    Add-Candidate -List $candidates -Path $env:PC_GOOGLETEST_SOURCE
    if ($PSScriptRoot) {
        $repoRoot = Split-Path -Parent $PSScriptRoot
        Add-Candidate -List $candidates -Path (Join-Path $repoRoot 'third_party\googletest-1.15.2')
        Add-Candidate -List $candidates -Path (Join-Path $repoRoot 'native\third_party\googletest-1.15.2')
    }
    Add-Candidate -List $candidates -Path 'D:\tools\third_party\googletest-1.15.2'
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        $cmakeLists = Join-Path $candidate 'CMakeLists.txt'
        $gtestLists = Join-Path $candidate 'googletest\CMakeLists.txt'
        if ((Test-Path -LiteralPath $cmakeLists -PathType Leaf) -and
            (Test-Path -LiteralPath $gtestLists -PathType Leaf)) {
            return $candidate
        }
    }
    return $null
}

# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

$script:Failures = New-Object System.Collections.Generic.List[string]

# CMake >= 3.25
$cmakeResult = Resolve-CMake
$cmakeVersion = $null
if ($null -eq $cmakeResult.Path) {
    Add-Failure ('MISSING: CMake >= 3.25 (no usable candidate' + (Format-TriedDetail $cmakeResult.Tried) + ')')
} else {
    $cmakeVersion = $cmakeResult.Version
}

# Ninja >= 1.11
$ninjaResult = Resolve-Ninja
$ninjaVersion = $null
if ($null -eq $ninjaResult.Path) {
    Add-Failure ('MISSING: Ninja >= 1.11 (no usable candidate' + (Format-TriedDetail $ninjaResult.Tried) + ')')
} else {
    $ninjaVersion = $ninjaResult.Version
}

# C++ compiler: MSVC (cl.exe + link.exe), then clang++/g++, then zig.
$msvc = Find-Msvc
$msvcLine = $null
if ($null -ne $msvc -and -not [string]::IsNullOrEmpty($msvc.LinkPath)) {
    $msvcLine = "MSVC: available (cl $($msvc.Version))"
} else {
    $fallback = Find-ClangOrGcc
    if ($null -eq $fallback) { $fallback = Find-Zig }

    if ($null -ne $fallback) {
        $reason = 'not found'
        if ($null -ne $msvc) { $reason = 'link.exe missing' }
        $msvcLine = "MSVC: unavailable ($reason; fallback: $($fallback.Label))"
    } else {
        $msvcLine = 'MSVC: unavailable'
        if ($null -ne $msvc) {
            Add-Failure "MISSING: link.exe (MSVC cl.exe found at $($msvc.ClPath), but link.exe was not found)"
        }
        Add-Failure 'MISSING: C++ compiler (MSVC cl.exe + link.exe, clang++, g++, or zig)'
    }
}

# Windows SDK 10 (d3d11.h + d3d11.lib) -- required for every compiler option.
$sdkVersion = Find-WindowsSdk
if ($null -eq $sdkVersion) {
    $pf86 = Get-ProgramFilesX86
    $sdkRoot = Join-Path $pf86 'Windows Kits\10'
    Add-Failure "MISSING: Windows SDK 10 with D3D11 headers/libs (looked for $sdkRoot\Include\<ver>\um\d3d11.h and $sdkRoot\Lib\<ver>\um\x64\d3d11.lib)"
}

# Local GoogleTest source (informational; needed for offline test builds).
$googleTestSource = Find-GoogleTestSource

# Python >= 3.10 build environment.
$pythonResult = Find-Python
$pythonVersion = $null
if ($null -eq $pythonResult.Path) {
    Add-Failure ('MISSING: Python >= 3.10 (build environment; no usable candidate' + (Format-TriedDetail $pythonResult.Tried) + ')')
} else {
    $pythonVersion = $pythonResult.Version
}

# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------

Write-Output $msvcLine
if ($null -ne $sdkVersion) {
    Write-Output "Windows SDK: $sdkVersion"
} else {
    Write-Output 'Windows SDK: unavailable'
}
if ($null -ne $cmakeVersion) {
    Write-Output "CMake: $cmakeVersion"
} else {
    Write-Output 'CMake: unavailable'
}
if ($null -ne $ninjaVersion) {
    Write-Output "Ninja: $ninjaVersion"
} else {
    Write-Output 'Ninja: unavailable'
}
if ($null -ne $pythonVersion) {
    Write-Output "Python: $pythonVersion"
} else {
    Write-Output 'Python: unavailable'
}
if ($null -ne $googleTestSource) {
    Write-Output "GoogleTest: $googleTestSource"
} else {
    Write-Output 'GoogleTest: not found (set FETCHCONTENT_SOURCE_DIR_GOOGLETEST or PC_GOOGLETEST_SOURCE for offline test builds; packaging uses -DBUILD_TESTING=OFF)'
}

if ($script:Failures.Count -gt 0) {
    foreach ($failure in $script:Failures) {
        Write-Output $failure
    }
    Write-Output 'Toolchain: FAIL'
    exit 1
}

Write-Output 'Toolchain: PASS'
exit 0
