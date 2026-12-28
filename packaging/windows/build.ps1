# build.ps1
#
# Builds the portable Windows PerfCattle desktop application:
#   1. (optional) checks the native toolchain and builds native/gpu_engine
#   2. runs PyInstaller with packaging/windows/perfcattle.spec
#   3. verifies the portable layout (exe, _internal native engine, Qt plugin)
#   4. runs the packaged --self-test smoke (writable runtime dirs + D3D11 probe)
#   5. creates dist/PerfCattle-<version>-windows-x64.zip
#
# Usage (Windows PowerShell 5.1+):
#   powershell -ExecutionPolicy Bypass -File packaging/windows/build.ps1
#
# Parameters:
#   -SkipNativeBuild   Reuse existing native/build binaries
#   -SkipSmoke         Skip launching the packaged --self-test
#   -BuildAndroidLayer Build Android Vulkan + GLES/EGL layer/test APKs via the
#                      NDK/SDK and copy them into dist/android (requires NDK + SDK)
#   -Configuration     CMake build type (default: Release)
#
# This script never signs the executable. Signing with signtool is a release
# prerequisite documented in packaging/windows/README.md.

param(
    [switch]$SkipNativeBuild,
    [switch]$SkipSmoke,
    [switch]$BuildAndroidLayer,
    [string]$Configuration = "Release"
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$RepoRoot = (Resolve-Path (Join-Path $ScriptDir '..\..')).Path
$DistDir = Join-Path $RepoRoot 'dist'
$WorkDir = Join-Path $ScriptDir 'build'
$NativeBuildDir = Join-Path $RepoRoot 'native\build'
$NativeBinaries = @(
    'perfcattle_gpu.dll',
    'perfcattle_gpu_hook.dll',
    'gpu_capture.exe',
    'gpu_replay.exe',
    'gpu_android.exe'
)

function Fail {
    param([string]$Message)
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

function Resolve-CommandPath {
    param([string[]]$Candidates, [string]$Label)
    foreach ($candidate in $Candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    Fail "$Label not found. Tried: $($Candidates -join ', ')"
}

function Invoke-NativeCapture {
    # Capture stdout/stderr without turning stderr into a terminating
    # NativeCommandError under Windows PowerShell 5.1, so callers can inspect
    # the exit code and print their intended Fail message.
    param(
        [string]$FilePath,
        [string[]]$Arguments
    )
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $output = & $FilePath @Arguments 2>&1
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
    $text = (($output | ForEach-Object { $_.ToString() }) -join "`n").Trim()
    return [pscustomobject]@{ ExitCode = $exitCode; Text = $text }
}

function Find-CMake {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:PC_CMAKE) { [void]$candidates.Add($env:PC_CMAKE) }
    $cmds = @(Get-Command -Name 'cmake.exe' -CommandType Application -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) { if ($cmd.Source) { [void]$candidates.Add($cmd.Source) } }
    [void]$candidates.Add('D:\tools\pypi_tools\cmake\data\bin\cmake.exe')
    if ($env:ProgramFiles) { [void]$candidates.Add((Join-Path $env:ProgramFiles 'CMake\bin\cmake.exe')) }
    if (${env:ProgramFiles(x86)}) { [void]$candidates.Add((Join-Path ${env:ProgramFiles(x86)} 'CMake\bin\cmake.exe')) }
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        $probe = Invoke-NativeCapture -FilePath $candidate -Arguments @('--version')
        if ($probe.ExitCode -eq 0) { return (Resolve-Path -LiteralPath $candidate).Path }
    }
    Fail 'CMake not found (install CMake >= 3.25 or set PC_CMAKE)'
}

function Find-Ninja {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:PC_NINJA) { [void]$candidates.Add($env:PC_NINJA) }
    $cmds = @(Get-Command -Name 'ninja.exe' -CommandType Application -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) { if ($cmd.Source) { [void]$candidates.Add($cmd.Source) } }
    [void]$candidates.Add('D:\tools\pypi_tools\bin\ninja.exe')
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        $probe = Invoke-NativeCapture -FilePath $candidate -Arguments @('--version')
        if ($probe.ExitCode -eq 0) { return (Resolve-Path -LiteralPath $candidate).Path }
    }
    return $null
}

function Find-MsvcVcvars {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:PC_VCVARS) { [void]$candidates.Add($env:PC_VCVARS) }
    if (${env:ProgramFiles(x86)}) {
        $vswhere = Join-Path ${env:ProgramFiles(x86)} 'Microsoft Visual Studio\Installer\vswhere.exe'
        if (Test-Path -LiteralPath $vswhere -PathType Leaf) {
            $previous = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                $installations = @(& $vswhere -latest -products * -requires 'Microsoft.VisualStudio.Component.VC.Tools.x86.x64' -property installationPath 2>$null)
            }
            finally {
                $ErrorActionPreference = $previous
            }
            foreach ($installation in $installations) {
                $text = ([string]$installation).Trim()
                if ([string]::IsNullOrWhiteSpace($text)) { continue }
                [void]$candidates.Add((Join-Path $text 'VC\Auxiliary\Build\vcvars64.bat'))
            }
        }
    }
    foreach ($version in @('2022', '2019')) {
        foreach ($edition in @('BuildTools', 'Community', 'Professional', 'Enterprise')) {
            foreach ($root in @($env:ProgramFiles, ${env:ProgramFiles(x86)})) {
                if ([string]::IsNullOrWhiteSpace($root)) { continue }
                [void]$candidates.Add((Join-Path $root "Microsoft Visual Studio\$version\$edition\VC\Auxiliary\Build\vcvars64.bat"))
            }
        }
    }
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (Test-Path -LiteralPath $candidate -PathType Leaf) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    return $null
}

function Import-VcvarsEnvironment {
    param([string]$VcvarsPath)
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        $lines = @(& cmd.exe /c "`"$VcvarsPath`" >nul && set" 2>$null)
        $exitCode = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
    if ($exitCode -ne 0) { return $false }
    foreach ($line in $lines) {
        $text = [string]$line
        if ($text -match '^([A-Za-z_][A-Za-z0-9_]*)=(.*)$') {
            [System.Environment]::SetEnvironmentVariable($matches[1], $matches[2], 'Process')
        }
    }
    return [bool](Get-Command -Name 'cl.exe' -CommandType Application -ErrorAction SilentlyContinue)
}

function Test-MsvcBuildCache {
    param([string]$BuildDir)
    $cacheFile = Join-Path $BuildDir 'CMakeCache.txt'
    if (-not (Test-Path -LiteralPath $cacheFile -PathType Leaf)) { return $true }
    try {
        $cacheText = Get-Content -LiteralPath $cacheFile -Raw -ErrorAction Stop
    }
    catch {
        return $false
    }
    return ($cacheText -match '(?m)^CMAKE_CXX_COMPILER:[^=]*=.*cl\.exe\s*$')
}

function Test-ZigBuildCache {
    param([string]$BuildDir)
    $cacheFile = Join-Path $BuildDir 'CMakeCache.txt'
    if (-not (Test-Path -LiteralPath $cacheFile -PathType Leaf)) { return $true }
    try {
        $cacheText = Get-Content -LiteralPath $cacheFile -Raw -ErrorAction Stop
    }
    catch {
        return $false
    }
    return ($cacheText -match '(?m)^CMAKE_CXX_COMPILER:[^=]*=.*zig-cxx')
}

function Find-Python {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:PC_PYTHON) { [void]$candidates.Add($env:PC_PYTHON) }
    $cmds = @(Get-Command -Name 'python.exe' -CommandType Application -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) { if ($cmd.Source) { [void]$candidates.Add($cmd.Source) } }
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        $probe = Invoke-NativeCapture -FilePath $candidate -Arguments @('--version')
        if ($probe.ExitCode -eq 0) { return (Resolve-Path -LiteralPath $candidate).Path }
    }
    Fail 'Python not found (install Python 3.13 or set PC_PYTHON)'
}

Push-Location $RepoRoot
try {
    Write-Host "== PerfCattle Windows package build =="
    Write-Host "Repository: $RepoRoot"

    # --------------------------------------------------------- native engine
    if (-not $SkipNativeBuild) {
        $toolchainCheck = Join-Path $RepoRoot 'scripts\check_native_toolchain.ps1'
        if (Test-Path -LiteralPath $toolchainCheck -PathType Leaf) {
            Write-Host "`n-- Checking native toolchain"
            $previous = $ErrorActionPreference
            $ErrorActionPreference = 'Continue'
            try {
                & powershell -NoProfile -ExecutionPolicy Bypass -File $toolchainCheck
                $toolchainExit = $LASTEXITCODE
            }
            finally {
                $ErrorActionPreference = $previous
            }
            if ($toolchainExit -ne 0) {
                Fail "native toolchain check failed (exit $toolchainExit)"
            }
        }

        $cmake = Find-CMake
        $ninja = Find-Ninja
        $zigCxx = Join-Path $RepoRoot 'scripts\zig-cxx.cmd'
        $nativeSource = Join-Path $RepoRoot 'native\gpu_engine'

        $vcvars = Find-MsvcVcvars
        $useMsvc = $false
        if ($vcvars) {
            $useMsvc = Import-VcvarsEnvironment -VcvarsPath $vcvars
        }
        if ($useMsvc) {
            Write-Host "`n-- Native toolchain: MSVC (via $vcvars)"
            if (-not (Test-MsvcBuildCache -BuildDir $NativeBuildDir)) {
                Write-Host '   cleaning stale non-MSVC CMake cache'
                Remove-Item -LiteralPath $NativeBuildDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }
        else {
            Write-Host "`n-- Native toolchain: portable zig c++ fallback (MSVC unavailable)"
            if (-not (Test-ZigBuildCache -BuildDir $NativeBuildDir)) {
                Write-Host '   cleaning stale non-zig CMake cache'
                Remove-Item -LiteralPath $NativeBuildDir -Recurse -Force -ErrorAction SilentlyContinue
            }
        }

        New-Item -ItemType Directory -Force -Path $NativeBuildDir | Out-Null
        Write-Host "`n-- Configuring native GPU engine ($Configuration)"
        $configureArgs = @(
            '-S', $nativeSource,
            '-B', $NativeBuildDir,
            '-G', 'Ninja',
            "-DCMAKE_BUILD_TYPE=$Configuration",
            # Packaging only needs the engine binaries; disabling tests keeps
            # clean/offline native builds independent of GoogleTest downloads.
            '-DBUILD_TESTING=OFF'
        )
        if ($useMsvc) {
            $configureArgs += '-DCMAKE_CXX_COMPILER=cl'
            $configureArgs += '-DCMAKE_C_COMPILER=cl'
        }
        elseif (Test-Path -LiteralPath $zigCxx -PathType Leaf) {
            $configureArgs += "-DCMAKE_CXX_COMPILER=$zigCxx"
        }
        if ($ninja) {
            $configureArgs += "-DCMAKE_MAKE_PROGRAM=$ninja"
        }
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $cmake @configureArgs
            $configureExit = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $previous
        }
        if ($configureExit -ne 0) { Fail "CMake configure failed (exit $configureExit)" }

        Write-Host "`n-- Building native GPU engine"
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & $cmake --build $NativeBuildDir --config $Configuration
            $buildExit = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $previous
        }
        if ($buildExit -ne 0) { Fail "CMake build failed (exit $buildExit)" }
    }
    else {
        Write-Host "`n-- Skipping native build (-SkipNativeBuild)"
    }

    foreach ($binary in $NativeBinaries) {
        $path = Join-Path $NativeBuildDir $binary
        if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
            Fail "native binary missing: $path (run without -SkipNativeBuild)"
        }
    }

    # ------------------------------------------------------- Android artifacts
    $androidScript = Join-Path $RepoRoot 'native\gpu_engine\android\build_android.ps1'
    $androidOut = Join-Path $NativeBuildDir 'android'
    $requiredAndroidLayers = @('perfcattle-gpulayer.apk', 'perfcattle-gleslayer.apk')
    $missingAndroidLayers = @(
        $requiredAndroidLayers | Where-Object {
            -not (Test-Path -LiteralPath (Join-Path $androidOut $_) -PathType Leaf)
        }
    )
    if ($BuildAndroidLayer -or $missingAndroidLayers.Count -gt 0) {
        if (-not (Test-Path -LiteralPath $androidScript -PathType Leaf)) {
            Fail "Android build script missing: $androidScript"
        }
        $reason = if ($BuildAndroidLayer) { 'requested' } else { 'layer APKs missing' }
        Write-Host "`n-- Building Android Vulkan + GLES layer artifacts ($reason)"
        $previous = $ErrorActionPreference
        $ErrorActionPreference = 'Continue'
        try {
            & powershell -NoProfile -ExecutionPolicy Bypass -File $androidScript -Configuration $Configuration
            $androidExit = $LASTEXITCODE
        }
        finally {
            $ErrorActionPreference = $previous
        }
        if ($androidExit -ne 0) { Fail "Android layer build failed (exit $androidExit)" }
        $androidDist = Join-Path $DistDir 'android'
        New-Item -ItemType Directory -Force -Path $androidDist | Out-Null
        foreach ($artifact in @(
            'perfcattle-gpulayer.apk',
            'perfcattle-vulkantest.apk',
            'VkLayer_perfcattle_capture.so',
            'perfcattle-gleslayer.apk',
            'perfcattle-gltest.apk',
            'libGLESLayer_perfcattle_capture.so'
        )) {
            $source = Join-Path $androidOut $artifact
            if (-not (Test-Path -LiteralPath $source -PathType Leaf)) {
                Fail "Android artifact missing: $source"
            }
            Copy-Item -LiteralPath $source -Destination (Join-Path $androidDist $artifact) -Force
        }
        Write-Host "-- Android artifacts copied to $androidDist"
    }
    else {
        Write-Host "`n-- Reusing existing Android layer APKs in $androidOut (pass -BuildAndroidLayer to rebuild)"
    }
    foreach ($layer in $requiredAndroidLayers) {
        $layerPath = Join-Path $androidOut $layer
        if (-not (Test-Path -LiteralPath $layerPath -PathType Leaf)) {
            Fail "Android layer APK missing: $layerPath"
        }
    }

    # ---------------------------------------------------------- Python / PyInstaller
    $python = Find-Python
    $pyInstallerProbe = Invoke-NativeCapture -FilePath $python -Arguments @('-m', 'PyInstaller', '--version')
    if ($pyInstallerProbe.ExitCode -ne 0) {
        Fail "PyInstaller is not installed for $python (pip install 'pyinstaller>=6')"
    }
    $pyInstallerVersion = $pyInstallerProbe.Text
    Write-Host "`n-- Python: $python"
    Write-Host "-- PyInstaller: $pyInstallerVersion"

    New-Item -ItemType Directory -Force -Path $WorkDir | Out-Null
    $specPath = Join-Path $ScriptDir 'perfcattle.spec'
    if (-not (Test-Path -LiteralPath $specPath -PathType Leaf)) {
        Fail "spec file missing: $specPath"
    }

    Write-Host "`n-- Running PyInstaller"
    $previous = $ErrorActionPreference
    $ErrorActionPreference = 'Continue'
    try {
        & $python -m PyInstaller $specPath --noconfirm --clean --distpath $DistDir --workpath $WorkDir
        $pyInstallerExit = $LASTEXITCODE
    }
    finally {
        $ErrorActionPreference = $previous
    }
    if ($pyInstallerExit -ne 0) { Fail "PyInstaller failed (exit $pyInstallerExit)" }

    # ---------------------------------------------------------- layout verification
    $appDir = Join-Path $DistDir 'PerfCattle'
    $appExe = Join-Path $appDir 'PerfCattle.exe'
    $internalDir = Join-Path $appDir '_internal'
    $requiredFiles = @(
        $appExe,
        (Join-Path $internalDir 'native\gpu_engine\perfcattle_gpu.dll'),
        (Join-Path $internalDir 'native\gpu_engine\perfcattle_gpu_hook.dll'),
        (Join-Path $internalDir 'native\gpu_engine\gpu_capture.exe'),
        (Join-Path $internalDir 'native\gpu_engine\gpu_replay.exe'),
        (Join-Path $internalDir 'native\gpu_engine\gpu_android.exe'),
        (Join-Path $internalDir 'assets\android\gpu\perfcattle-gpulayer.apk'),
        (Join-Path $internalDir 'assets\android\gpu\perfcattle-gleslayer.apk'),
        (Join-Path $internalDir 'perfcattle\assets\adb\windows\adb.exe'),
        (Join-Path $internalDir 'perfcattle\assets\unity\PerfCattleCapture.cs'),
        (Join-Path $internalDir 'perfcattle\assets\report_template\android.html'),
        (Join-Path $internalDir 'perfcattle\core\config.json'),
        (Join-Path $internalDir 'assets\adb\windows\adb.exe'),
        (Join-Path $internalDir 'assets\unity\PerfCattleCapture.cs')
    )
    $missing = New-Object System.Collections.Generic.List[string]
    foreach ($file in $requiredFiles) {
        if (-not (Test-Path -LiteralPath $file -PathType Leaf)) {
            [void]$missing.Add($file)
        }
    }
    $qtPlatforms = @(Get-ChildItem -LiteralPath $internalDir -Recurse -Filter 'qwindows.dll' -File -ErrorAction SilentlyContinue)
    if ($qtPlatforms.Count -eq 0) {
        [void]$missing.Add("$internalDir\...\platforms\qwindows.dll (Qt Windows platform plugin)")
    }
    if ($missing.Count -gt 0) {
        Fail ("packaged layout is incomplete; missing:`n  " + ($missing -join "`n  "))
    }
    Write-Host "`n-- Layout verified: $appDir"

    # ---------------------------------------------------------------- smoke test
    $smokeOutput = Join-Path $WorkDir 'smoke-result.json'
    if (-not $SkipSmoke) {
        Write-Host "`n-- Running packaged self-test"
        if (Test-Path -LiteralPath $smokeOutput) { Remove-Item -LiteralPath $smokeOutput -Force }
        # PerfCattle.exe is a GUI-subsystem executable; PowerShell's call
        # operator does not wait for GUI processes, so use Start-Process -Wait.
        $smokeArgs = @('--self-test', '--self-test-output', ('"' + $smokeOutput + '"'))
        $smokeProcess = Start-Process -FilePath $appExe -ArgumentList $smokeArgs -Wait -PassThru -NoNewWindow
        $smokeExit = $smokeProcess.ExitCode
        if ($smokeExit -ne 0) {
            if (Test-Path -LiteralPath $smokeOutput) {
                Write-Host (Get-Content -LiteralPath $smokeOutput -Raw)
            }
            Fail "packaged self-test failed (exit $smokeExit)"
        }
        if (-not (Test-Path -LiteralPath $smokeOutput -PathType Leaf)) {
            Fail "packaged self-test did not write $smokeOutput"
        }
        $smoke = Get-Content -LiteralPath $smokeOutput -Raw | ConvertFrom-Json
        if (-not $smoke.ok) {
            Fail "packaged self-test reported ok=false: $(Get-Content -LiteralPath $smokeOutput -Raw)"
        }
        if ($smoke.gpu_probe.available -eq $true) {
            Write-Host "-- GPU probe: D3D11 available"
        }
        else {
            Write-Warning "GPU probe reported available=false on this machine: $($smoke.gpu_probe.error)"
        }
        Write-Host "-- Self-test result: $(Get-Content -LiteralPath $smokeOutput -Raw)"
    }
    else {
        Write-Host "`n-- Skipping packaged self-test (-SkipSmoke)"
    }

    # ------------------------------------------------------------- portable zip
    $versionProbe = Invoke-NativeCapture -FilePath $python -Arguments @('-c', 'from perfcattle import __version__; print(__version__)')
    if ($versionProbe.ExitCode -ne 0) { Fail "could not read perfcattle version: $($versionProbe.Text)" }
    $version = ([string]$versionProbe.Text).Trim()
    if ([string]::IsNullOrWhiteSpace($version)) { Fail 'perfcattle version is empty' }

    $zipPath = Join-Path $DistDir ("PerfCattle-{0}-windows-x64.zip" -f $version)
    if (Test-Path -LiteralPath $zipPath) { Remove-Item -LiteralPath $zipPath -Force }
    $stage = Join-Path $WorkDir 'zip-stage'
    if (Test-Path -LiteralPath $stage) { Remove-Item -LiteralPath $stage -Recurse -Force }
    New-Item -ItemType Directory -Force -Path $stage | Out-Null
    Copy-Item -LiteralPath $appDir -Destination $stage -Recurse -Force
    Write-Host "`n-- Creating portable zip"
    Compress-Archive -Path (Join-Path $stage 'PerfCattle') -DestinationPath $zipPath -CompressionLevel Optimal -Force
    if (-not (Test-Path -LiteralPath $zipPath -PathType Leaf)) {
        Fail "zip artifact was not created: $zipPath"
    }

    $zipSize = [math]::Round(((Get-Item -LiteralPath $zipPath).Length / 1MB), 1)
    Write-Host ""
    Write-Host "== Build complete =="
    Write-Host "App:  $appExe"
    Write-Host "Zip:  $zipPath ($zipSize MB)"
    Write-Host "Smoke: $(if ($SkipSmoke) { 'skipped' } else { $smokeOutput })"
    Write-Host "Note:  unsigned development artifact; Authenticode signing is a release prerequisite."
    exit 0
}
finally {
    Pop-Location
}
