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
# and exits non-zero with clear MISSING: diagnostics when a requirement fails.
#
# Supported compiler setups:
#   * MSVC (cl.exe + link.exe, discovered on PATH or via vswhere)
#   * clang++ / g++ fallback (for example zig c++ invoked directly)
#   * zig (portable ziglang at D:\tools\pypi_tools\ziglang\zig.exe or on PATH)
#
# When a non-MSVC compiler is used, cl.exe/link.exe are NOT required, but the
# Windows SDK headers/libs (d3d11.h + d3d11.lib) are still required.

$ErrorActionPreference = 'Continue'

function Add-Failure {
    param([string]$Message)
    [void]$script:Failures.Add($Message)
}

function Get-ProgramFilesX86 {
    $p = [Environment]::GetFolderPath([Environment+SpecialFolder]::ProgramFilesX86)
    if ([string]::IsNullOrEmpty($p)) { $p = ${env:ProgramFiles(x86)} }
    if ([string]::IsNullOrEmpty($p)) { $p = 'C:\Program Files (x86)' }
    return $p
}

function Find-OnPath {
    param([string]$Name)
    $cmd = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -eq $cmd) { return $null }
    return $cmd.Source
}

function Invoke-ToolCapture {
    param(
        [string]$Path,
        [string[]]$Arguments
    )
    try {
        if ($null -eq $Arguments) { $Arguments = @() }
        $output = & $Path @Arguments 2>&1
        $text = ($output | Out-String)
        if ($null -eq $text) { return '' }
        return $text
    } catch {
        return ''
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

function Resolve-CMake {
    $candidates = New-Object System.Collections.Generic.List[string]
    $onPath = Find-OnPath 'cmake.exe'
    if ($null -ne $onPath) { [void]$candidates.Add($onPath) }
    [void]$candidates.Add('D:\tools\pypi_tools\cmake\data\bin\cmake.exe')
    [void]$candidates.Add('D:\tools\dist\cmake\bin\cmake.exe')
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

function Resolve-Ninja {
    $candidates = New-Object System.Collections.Generic.List[string]
    $onPath = Find-OnPath 'ninja.exe'
    if ($null -ne $onPath) { [void]$candidates.Add($onPath) }
    [void]$candidates.Add('D:\tools\pypi_tools\bin\ninja.exe')
    [void]$candidates.Add('D:\tools\dist\ninja\ninja.exe')
    foreach ($candidate in $candidates) {
        if (Test-Path -LiteralPath $candidate -PathType Leaf) { return $candidate }
    }
    return $null
}

function Find-Msvc {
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
                $candidates = @(Get-ChildItem -LiteralPath $vcTools -Filter 'cl.exe' -Recurse -File -ErrorAction SilentlyContinue |
                    Where-Object { $_.DirectoryName -match 'Hostx64\\x64$' } |
                    Sort-Object FullName -Descending)
                if ($candidates.Count -gt 0) {
                    $clPath = $candidates[0].FullName
                    break
                }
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
    $clOutput = Invoke-ToolCapture -Path $clPath -Arguments @()
    $version = Get-VersionString -Text $clOutput -Pattern 'Version\s+(\d+\.\d+(?:\.\d+)?)'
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
    $clang = Find-OnPath 'clang++.exe'
    if ($null -ne $clang) {
        $out = Invoke-ToolCapture -Path $clang -Arguments @('--version')
        $ver = Get-VersionString -Text $out -Pattern 'clang version\s+(\d+\.\d+(?:\.\d+)?)'
        if ($null -eq $ver) { $ver = Get-VersionString -Text $out -Pattern '(\d+\.\d+(?:\.\d+)?)' }
        if ($null -eq $ver) { $ver = 'unknown' }
        return [pscustomobject]@{ Kind = 'clang++'; Label = "clang++ $ver"; Version = $ver; Path = $clang }
    }

    $gpp = Find-OnPath 'g++.exe'
    if ($null -ne $gpp) {
        $out = Invoke-ToolCapture -Path $gpp -Arguments @('--version')
        $ver = Get-VersionString -Text $out -Pattern '(\d+\.\d+(?:\.\d+)?)'
        if ($null -eq $ver) { $ver = 'unknown' }
        return [pscustomobject]@{ Kind = 'g++'; Label = "g++ $ver"; Version = $ver; Path = $gpp }
    }

    return $null
}

function Find-Zig {
    $zigPath = $null
    $defaultZig = 'D:\tools\pypi_tools\ziglang\zig.exe'
    if (Test-Path -LiteralPath $defaultZig -PathType Leaf) {
        $zigPath = $defaultZig
    } else {
        $zigPath = Find-OnPath 'zig.exe'
    }
    if ($null -eq $zigPath) { return $null }

    $out = Invoke-ToolCapture -Path $zigPath -Arguments @('version')
    $ver = Get-VersionString -Text $out -Pattern '(\d+\.\d+(?:\.\d+)?)'
    if ($null -eq $ver) { $ver = 'unknown' }
    return [pscustomobject]@{ Kind = 'zig'; Label = "zig c++ $ver"; Version = $ver; Path = $zigPath }
}

function Find-WindowsSdk {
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

# ---------------------------------------------------------------------------
# Checks
# ---------------------------------------------------------------------------

$script:Failures = New-Object System.Collections.Generic.List[string]

# CMake >= 3.25
$cmakePath = Resolve-CMake
$cmakeVersion = $null
if ($null -eq $cmakePath) {
    Add-Failure 'MISSING: CMake >= 3.25 (not on PATH, and not found at D:\tools\pypi_tools\cmake\data\bin\cmake.exe or D:\tools\dist\cmake\bin\cmake.exe)'
} else {
    $cmakeOutput = Invoke-ToolCapture -Path $cmakePath -Arguments @('--version')
    $cmakeVersion = Get-VersionString -Text $cmakeOutput -Pattern '(?m)cmake version\s+(\d+\.\d+(?:\.\d+)?)'
    if ($null -eq $cmakeVersion) {
        Add-Failure "MISSING: CMake >= 3.25 (could not read version from $cmakePath)"
    } elseif (-not (Test-MinimumVersion -Actual $cmakeVersion -Minimum '3.25')) {
        Add-Failure "MISSING: CMake >= 3.25 (found $cmakeVersion at $cmakePath)"
    }
}

# Ninja >= 1.11
$ninjaPath = Resolve-Ninja
$ninjaVersion = $null
if ($null -eq $ninjaPath) {
    Add-Failure 'MISSING: Ninja >= 1.11 (not on PATH, and not found at D:\tools\pypi_tools\bin\ninja.exe or D:\tools\dist\ninja\ninja.exe)'
} else {
    $ninjaOutput = Invoke-ToolCapture -Path $ninjaPath -Arguments @('--version')
    $ninjaVersion = Get-VersionString -Text $ninjaOutput -Pattern '(\d+\.\d+(?:\.\d+)?)'
    if ($null -eq $ninjaVersion) {
        Add-Failure "MISSING: Ninja >= 1.11 (could not read version from $ninjaPath)"
    } elseif (-not (Test-MinimumVersion -Actual $ninjaVersion -Minimum '1.11')) {
        Add-Failure "MISSING: Ninja >= 1.11 (found $ninjaVersion at $ninjaPath)"
    }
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

if ($script:Failures.Count -gt 0) {
    foreach ($failure in $script:Failures) {
        Write-Output $failure
    }
    Write-Output 'Toolchain: FAIL'
    exit 1
}

Write-Output 'Toolchain: PASS'
exit 0
