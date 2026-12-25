<#
.SYNOPSIS
Builds the PerfCattle Android Vulkan and GLES/EGL capture artifacts for
arm64-v8a and armeabi-v7a (override with -Abis arm64-v8a,armeabi-v7a):
  - native/build/android/lib/<abi>/libVkLayer_perfcattle_capture.so
  - native/build/android/lib/<abi>/libGLESLayer_perfcattle_capture.so
  - native/build/android/lib/<abi>/libgputest.so / libgltest.so
  - native/build/android/VkLayer_perfcattle_capture.so, libVkLayer_perfcattle_capture.so,
    libGLESLayer_perfcattle_capture.so, libgputest.so, libgltest.so
    (stable-name copies of the arm64-v8a artifacts)
  - native/build/android/perfcattle-gpulayer.apk            (Vulkan layer APK, com.perfcattle.gpulayer, multi-ABI)
  - native/build/android/perfcattle-vulkantest.apk          (NativeActivity Vulkan test app, com.perfcattle.vulkantest, multi-ABI)
  - native/build/android/perfcattle-gleslayer.apk           (GLES layer APK, com.perfcattle.gleslayer, multi-ABI)
  - native/build/android/perfcattle-gltest.apk              (NativeActivity GLES test app, com.perfcattle.gltest, multi-ABI)

Each APK contains lib/arm64-v8a/<name>.so and lib/armeabi-v7a/<name>.so.

Requires the Android NDK r23+ (clang, native_app_glue, libvulkan, EGL/GLESv2) and Android
SDK build-tools (aapt2, zipalign, apksigner) plus Java/keytool. On a Unity
installation both are auto-detected under the AndroidPlayer playback engine.

Usage (Windows PowerShell 5.1+):
  powershell -ExecutionPolicy Bypass -File native/gpu_engine/android/build_android.ps1
#>
param(
    [string]$Configuration = "Release",
    [string]$NdkPath = "",
    [string]$SdkPath = "",
    [string]$BuildRoot = "",
    [string[]]$Abis = @("arm64-v8a", "armeabi-v7a")
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$GpuEngineDir = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$RepoRoot = (Resolve-Path (Join-Path $GpuEngineDir '..\..')).Path

if ([string]::IsNullOrWhiteSpace($BuildRoot)) {
    $BuildRoot = Join-Path $RepoRoot 'native\build'
}
$TestAppSourceDir = Join-Path $ScriptDir 'testapp'
$GlesTestAppSourceDir = Join-Path $ScriptDir 'gles_testapp'
$GlesLayerSourceDir = Join-Path $ScriptDir 'gleslayer'
$ApkOutDir = Join-Path $BuildRoot 'android'
$AndroidJar = $null
$BuildToolsVersion = '35.0.0'

function Fail {
    param([string]$Message)
    Write-Host "ERROR: $Message" -ForegroundColor Red
    exit 1
}

function Invoke-Capture {
    param([string]$FilePath, [string[]]$Arguments)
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

function Invoke-Checked {
    param([string]$FilePath, [string[]]$Arguments, [string]$Label)
    $result = Invoke-Capture -FilePath $FilePath -Arguments $Arguments
    if ($result.ExitCode -ne 0) {
        Fail "$Label failed (exit $($result.ExitCode))`n$($result.Text)"
    }
    if (-not [string]::IsNullOrWhiteSpace($result.Text)) {
        Write-Host $result.Text
    }
    return $result
}

function Resolve-FirstExisting {
    param([string[]]$Candidates)
    foreach ($candidate in $Candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (Test-Path -LiteralPath $candidate) {
            return (Resolve-Path -LiteralPath $candidate).Path
        }
    }
    return $null
}

function Find-CMake {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:PC_CMAKE) { [void]$candidates.Add($env:PC_CMAKE) }
    $cmds = @(Get-Command -Name 'cmake.exe' -CommandType Application -All -ErrorAction SilentlyContinue)
    foreach ($cmd in $cmds) { if ($cmd.Source) { [void]$candidates.Add($cmd.Source) } }
    [void]$candidates.Add('D:\tools\pypi_tools\cmake\data\bin\cmake.exe')
    foreach ($candidate in $candidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Leaf)) { continue }
        $probe = Invoke-Capture -FilePath $candidate -Arguments @('--version')
        if ($probe.ExitCode -eq 0) { return (Resolve-Path -LiteralPath $candidate).Path }
    }
    Fail 'CMake not found (set PC_CMAKE or install CMake >= 3.25)'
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
        $probe = Invoke-Capture -FilePath $candidate -Arguments @('--version')
        if ($probe.ExitCode -eq 0) { return (Resolve-Path -LiteralPath $candidate).Path }
    }
    return $null
}

function Find-Tool {
    param([string]$Name, [string[]]$Candidates)
    $found = Resolve-FirstExisting -Candidates $Candidates
    if ($found) { return $found }
    $cmd = Get-Command -Name $Name -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($cmd -and $cmd.Source) { return $cmd.Source }
    return $null
}

function Find-UnityAndroidPlayer {
    $candidates = New-Object System.Collections.Generic.List[string]
    if ($env:UNITY_ANDROID_PLAYER) { [void]$candidates.Add($env:UNITY_ANDROID_PLAYER) }
    if ($env:UNITY_HUB_EDITORS) { [void]$candidates.Add($env:UNITY_HUB_EDITORS) }
    [void]$candidates.Add('F:\Program Files\Unity\Hub\Editor\2022.3.62f1\Editor\Data\PlaybackEngines\AndroidPlayer')
    $direct = Resolve-FirstExisting -Candidates $candidates
    if ($direct -and (Test-Path -LiteralPath (Join-Path $direct 'NDK'))) {
        return $direct
    }
    $roots = @('C:\Program Files\Unity\Hub\Editor', 'D:\Program Files\Unity\Hub\Editor', 'F:\Program Files\Unity\Hub\Editor', 'C:\Program Files\Unity\Editor', 'D:\Program Files\Unity\Editor')
    foreach ($root in $roots) {
        if (-not (Test-Path -LiteralPath $root -PathType Container)) { continue }
        $editors = @(Get-ChildItem -LiteralPath $root -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending)
        foreach ($editor in $editors) {
            $player = Join-Path $editor.FullName 'Editor\Data\PlaybackEngines\AndroidPlayer'
            if (Test-Path -LiteralPath (Join-Path $player 'NDK\build\cmake\android.toolchain.cmake')) {
                return $player
            }
        }
    }
    return $null
}

function Add-ZipEntryFromFile {
    param([string]$ZipPath, [string]$EntryPath, [string]$SourceFile)
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::Open($ZipPath, [System.IO.Compression.ZipArchiveMode]::Update)
    try {
        $entry = $zip.CreateEntry($EntryPath, [System.IO.Compression.CompressionLevel]::NoCompression)
        $outStream = $entry.Open()
        try {
            $inStream = [System.IO.File]::OpenRead($SourceFile)
            try {
                $inStream.CopyTo($outStream)
            }
            finally {
                $inStream.Dispose()
            }
        }
        finally {
            $outStream.Dispose()
        }
    }
    finally {
        $zip.Dispose()
    }
}

function Test-ZipEntry {
    param([string]$ZipPath, [string]$EntryPath)
    Add-Type -AssemblyName System.IO.Compression
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    $zip = [System.IO.Compression.ZipFile]::OpenRead($ZipPath)
    try {
        foreach ($entry in $zip.Entries) {
            if ($entry.FullName -eq $EntryPath) { return $true }
        }
        return $false
    }
    finally {
        $zip.Dispose()
    }
}

function New-DebugKeystore {
    param([string]$KeystorePath, [string]$KeytoolPath)
    if (Test-Path -LiteralPath $KeystorePath -PathType Leaf) {
        return
    }
    $parent = Split-Path -Parent $KeystorePath
    New-Item -ItemType Directory -Force -Path $parent | Out-Null
    $keyToolCandidates = @()
    if ($KeytoolPath) { $keyToolCandidates += $KeytoolPath }
    if ($env:JAVA_HOME) { $keyToolCandidates += (Join-Path $env:JAVA_HOME 'bin\keytool.exe') }
    $keyTool = Find-Tool -Name 'keytool.exe' -Candidates $keyToolCandidates
    if (-not $keyTool) { Fail 'keytool.exe not found (install a JDK and/or set JAVA_HOME)' }
    Write-Host "-- Generating debug keystore: $KeystorePath"
    $keyArgs = @(
        '-genkeypair', '-noprompt',
        '-keystore', $KeystorePath,
        '-alias', 'androiddebugkey',
        '-storepass', 'android',
        '-keypass', 'android',
        '-keyalg', 'RSA',
        '-keysize', '2048',
        '-validity', '10000',
        '-dname', 'CN=Android Debug,O=Android,C=US'
    )
    Invoke-Checked -FilePath $keyTool -Arguments $keyArgs -Label 'keytool' | Out-Null
}

function New-SignedApk {
    param(
        [string]$Manifest,
        [string]$OutputApk,
        [hashtable]$ZipEntries,
        [string]$KeystorePath
    )
    $workDir = Join-Path $ApkOutDir '_work'
    New-Item -ItemType Directory -Force -Path $workDir | Out-Null
    $baseName = [System.IO.Path]::GetFileNameWithoutExtension($OutputApk)
    $unsigned = Join-Path $workDir ($baseName + '.unsigned.apk')
    $aligned = Join-Path $workDir ($baseName + '.aligned.apk')
    foreach ($path in @($unsigned, $aligned, $OutputApk)) {
        if (Test-Path -LiteralPath $path) { Remove-Item -LiteralPath $path -Force }
    }

    Write-Host "-- aapt2 link: $baseName"
    $linkArgs = @(
        'link',
        '-o', $unsigned,
        '--manifest', $Manifest,
        '-I', $AndroidJar,
        '--min-sdk-version', '24',
        '--target-sdk-version', '35'
    )
    Invoke-Checked -FilePath $Aapt2 -Arguments $linkArgs -Label 'aapt2 link' | Out-Null

    foreach ($entryPath in $ZipEntries.Keys) {
        $sourceFile = $ZipEntries[$entryPath]
        if (-not (Test-Path -LiteralPath $sourceFile -PathType Leaf)) {
            Fail "library not found for APK entry ${entryPath}: $sourceFile"
        }
        Add-ZipEntryFromFile -ZipPath $unsigned -EntryPath $entryPath -SourceFile $sourceFile
    }

    Write-Host "-- zipalign: $baseName"
    Invoke-Checked -FilePath $Zipalign -Arguments @('-f', '-p', '4', $unsigned, $aligned) -Label 'zipalign' | Out-Null

    Write-Host "-- apksigner sign: $baseName"
    $signArgs = @(
        'sign',
        '--ks', $KeystorePath,
        '--ks-key-alias', 'androiddebugkey',
        '--ks-pass', 'pass:android',
        '--key-pass', 'pass:android',
        '--out', $OutputApk,
        $aligned
    )
    Invoke-Checked -FilePath $ApkSigner -Arguments $signArgs -Label 'apksigner sign' | Out-Null
    Invoke-Checked -FilePath $ApkSigner -Arguments @('verify', '--verbose', $OutputApk) -Label 'apksigner verify' | Out-Null

    foreach ($entryPath in $ZipEntries.Keys) {
        if (-not (Test-ZipEntry -ZipPath $OutputApk -EntryPath $entryPath)) {
            Fail "APK is missing expected entry ${entryPath}: $OutputApk"
        }
    }
    if (-not (Test-Path -LiteralPath $OutputApk -PathType Leaf)) {
        Fail "APK was not created: $OutputApk"
    }
    $sizeKb = [math]::Round(((Get-Item -LiteralPath $OutputApk).Length / 1KB), 1)
    Write-Host "-- Built $OutputApk ($sizeKb KB)"
}

Push-Location $RepoRoot
try {
    Write-Host "== PerfCattle Android Vulkan + GLES build =="

    # ------------------------------------------------------------ toolchain
    $player = Find-UnityAndroidPlayer
    $ndkCandidates = @()
    if ($NdkPath) { $ndkCandidates += $NdkPath }
    if ($env:PC_ANDROID_NDK) { $ndkCandidates += $env:PC_ANDROID_NDK }
    if ($env:ANDROID_NDK_HOME) { $ndkCandidates += $env:ANDROID_NDK_HOME }
    if ($env:ANDROID_NDK_ROOT) { $ndkCandidates += $env:ANDROID_NDK_ROOT }
    if ($env:ANDROID_NDK) { $ndkCandidates += $env:ANDROID_NDK }
    if ($player) { $ndkCandidates += (Join-Path $player 'NDK') }
    $Ndk = Resolve-FirstExisting -Candidates $ndkCandidates
    if (-not $Ndk) {
        Fail 'Android NDK not found (set -NdkPath or ANDROID_NDK_HOME)'
    }
    $toolchain = Join-Path $Ndk 'build\cmake\android.toolchain.cmake'
    if (-not (Test-Path -LiteralPath $toolchain -PathType Leaf)) {
        Fail "NDK CMake toolchain not found: $toolchain"
    }

    $sdkCandidates = @()
    if ($SdkPath) { $sdkCandidates += $SdkPath }
    if ($env:PC_ANDROID_SDK) { $sdkCandidates += $env:PC_ANDROID_SDK }
    if ($env:ANDROID_HOME) { $sdkCandidates += $env:ANDROID_HOME }
    if ($env:ANDROID_SDK_ROOT) { $sdkCandidates += $env:ANDROID_SDK_ROOT }
    if ($player) { $sdkCandidates += (Join-Path $player 'SDK') }
    $Sdk = $null
    foreach ($candidate in $sdkCandidates) {
        if ([string]::IsNullOrWhiteSpace($candidate)) { continue }
        if (-not (Test-Path -LiteralPath $candidate -PathType Container)) { continue }
        $resolved = (Resolve-Path -LiteralPath $candidate).Path
        if ((Test-Path -LiteralPath (Join-Path $resolved 'platforms') -PathType Container) -and
            (Test-Path -LiteralPath (Join-Path $resolved 'build-tools') -PathType Container)) {
            $Sdk = $resolved
            break
        }
        # Some environments set ANDROID_HOME to a build-tools directory.
        if (Test-Path -LiteralPath (Join-Path $resolved 'aapt2.exe') -PathType Leaf) {
            $sdkParent = Split-Path -Parent (Split-Path -Parent $resolved)
            if (Test-Path -LiteralPath (Join-Path $sdkParent 'platforms') -PathType Container) {
                $Sdk = $sdkParent
                break
            }
        }
    }
    if (-not $Sdk) {
        Fail 'Android SDK not found (set -SdkPath, PC_ANDROID_SDK or ANDROID_HOME)'
    }

    $buildToolsDir = Join-Path $Sdk ("build-tools\$BuildToolsVersion")
    if (-not (Test-Path -LiteralPath $buildToolsDir -PathType Container)) {
        $btRoot = Join-Path $Sdk 'build-tools'
        if (Test-Path -LiteralPath $btRoot -PathType Container) {
            $versions = @(Get-ChildItem -LiteralPath $btRoot -Directory | Sort-Object Name -Descending)
            if ($versions.Count -gt 0) {
                $buildToolsDir = $versions[0].FullName
                $BuildToolsVersion = $versions[0].Name
            }
        }
    }
    $Aapt2 = Join-Path $buildToolsDir 'aapt2.exe'
    $Zipalign = Join-Path $buildToolsDir 'zipalign.exe'
    $ApkSigner = Join-Path $buildToolsDir 'apksigner.bat'
    foreach ($tool in @($Aapt2, $Zipalign, $ApkSigner)) {
        if (-not (Test-Path -LiteralPath $tool -PathType Leaf)) {
            Fail "Android build-tool not found: $tool"
        }
    }
    $platformsDir = Join-Path $Sdk 'platforms'
    $AndroidJar = $null
    $preferred = Join-Path $platformsDir 'android-35\android.jar'
    if (Test-Path -LiteralPath $preferred -PathType Leaf) {
        $AndroidJar = $preferred
    }
    else {
        $platforms = @(Get-ChildItem -LiteralPath $platformsDir -Directory -ErrorAction SilentlyContinue | Sort-Object Name -Descending)
        foreach ($platform in $platforms) {
            $jar = Join-Path $platform.FullName 'android.jar'
            if (Test-Path -LiteralPath $jar -PathType Leaf) {
                $AndroidJar = $jar
                break
            }
        }
    }
    if (-not $AndroidJar) { Fail "android.jar not found under $platformsDir" }

    $cmake = Find-CMake
    $ninja = Find-Ninja
    Write-Host "NDK:      $Ndk"
    Write-Host "SDK:      $Sdk (build-tools $BuildToolsVersion)"
    Write-Host "android.jar: $AndroidJar"
    Write-Host "CMake:    $cmake"

    New-Item -ItemType Directory -Force -Path $ApkOutDir | Out-Null

    # ------------------------------------------------- multi-ABI native builds
    $abisToBuild = @()
    foreach ($abi in $Abis) {
        if ([string]::IsNullOrWhiteSpace($abi)) { continue }
        if ($abi -notin @('arm64-v8a', 'armeabi-v7a')) {
            Fail "unsupported Android ABI: $abi (expected arm64-v8a or armeabi-v7a)"
        }
        if ($abisToBuild -notcontains $abi) { $abisToBuild += $abi }
    }
    if ($abisToBuild.Count -eq 0) { Fail 'no Android ABIs to build' }
    Write-Host "ABIs:     $($abisToBuild -join ', ')"

    $strip = Join-Path $Ndk 'toolchains\llvm\prebuilt\windows-x86_64\bin\llvm-strip.exe'
    $libOutRoot = Join-Path $ApkOutDir 'lib'
    if (Test-Path -LiteralPath $libOutRoot) {
        Remove-Item -LiteralPath $libOutRoot -Recurse -Force
    }

    function Copy-AndStrip {
        param([string]$Source, [string]$Destination, [string]$Label)
        Copy-Item -LiteralPath $Source -Destination $Destination -Force
        if (Test-Path -LiteralPath $strip -PathType Leaf) {
            $stripResult = Invoke-Capture -FilePath $strip -Arguments @('--strip-unneeded', $Destination)
            if ($stripResult.ExitCode -ne 0) {
                Write-Warning "llvm-strip failed for ${Label}: $($stripResult.Text)"
            }
        }
        if (-not (Test-Path -LiteralPath $Destination -PathType Leaf)) {
            Fail "stripped artifact missing: $Destination"
        }
    }

    $soByAbi = @{}
    foreach ($abi in $abisToBuild) {
        $layerBuildDir = Join-Path $RepoRoot "native\build-android-$abi"
        $testAppBuildDir = Join-Path $layerBuildDir 'testapp'
        $glesTestAppBuildDir = Join-Path $layerBuildDir 'gles_testapp'
        Write-Host "`n== ABI: $abi =="

        # ------------------------------------------------------- layer build
        Write-Host "-- Configuring Android Vulkan + GLES layers ($abi)"
        $layerConfigure = @(
            '-S', $GpuEngineDir,
            '-B', $layerBuildDir,
            '-G', 'Ninja',
            "-DCMAKE_TOOLCHAIN_FILE=$toolchain",
            "-DANDROID_ABI=$abi",
            '-DANDROID_PLATFORM=android-24',
            '-DBUILD_TESTING=OFF',
            "-DCMAKE_BUILD_TYPE=$Configuration"
        )
        if ($ninja) { $layerConfigure += "-DCMAKE_MAKE_PROGRAM=$ninja" }
        Invoke-Checked -FilePath $cmake -Arguments $layerConfigure -Label "CMake configure (Android layer, $abi)" | Out-Null
        Write-Host "-- Building Android Vulkan + GLES layers ($abi)"
        Invoke-Checked -FilePath $cmake -Arguments @('--build', $layerBuildDir, '--config', $Configuration) -Label "CMake build (Android layer, $abi)" | Out-Null

        $layerSo = Join-Path $layerBuildDir 'libVkLayer_perfcattle_capture.so'
        if (-not (Test-Path -LiteralPath $layerSo -PathType Leaf)) {
            Fail "layer library missing ($abi): $layerSo"
        }
        $glesLayerSo = Join-Path $layerBuildDir 'libGLESLayer_perfcattle_capture.so'
        if (-not (Test-Path -LiteralPath $glesLayerSo -PathType Leaf)) {
            Fail "GLES layer library missing ($abi): $glesLayerSo"
        }

        # --------------------------------------------------- Vulkan testapp
        Write-Host "-- Configuring Android Vulkan test app ($abi)"
        $testConfigure = @(
            '-S', $TestAppSourceDir,
            '-B', $testAppBuildDir,
            '-G', 'Ninja',
            "-DCMAKE_TOOLCHAIN_FILE=$toolchain",
            "-DANDROID_ABI=$abi",
            '-DANDROID_PLATFORM=android-24',
            "-DCMAKE_BUILD_TYPE=$Configuration"
        )
        if ($ninja) { $testConfigure += "-DCMAKE_MAKE_PROGRAM=$ninja" }
        Invoke-Checked -FilePath $cmake -Arguments $testConfigure -Label "CMake configure (Android testapp, $abi)" | Out-Null
        Write-Host "-- Building Android Vulkan test app ($abi)"
        Invoke-Checked -FilePath $cmake -Arguments @('--build', $testAppBuildDir, '--config', $Configuration) -Label "CMake build (Android testapp, $abi)" | Out-Null

        $testSo = Join-Path $testAppBuildDir 'libgputest.so'
        if (-not (Test-Path -LiteralPath $testSo -PathType Leaf)) {
            Fail "test app library missing ($abi): $testSo"
        }

        # --------------------------------------------------- GLES testapp
        Write-Host "-- Configuring Android GLES test app ($abi)"
        $glesTestConfigure = @(
            '-S', $GlesTestAppSourceDir,
            '-B', $glesTestAppBuildDir,
            '-G', 'Ninja',
            "-DCMAKE_TOOLCHAIN_FILE=$toolchain",
            "-DANDROID_ABI=$abi",
            '-DANDROID_PLATFORM=android-24',
            "-DCMAKE_BUILD_TYPE=$Configuration"
        )
        if ($ninja) { $glesTestConfigure += "-DCMAKE_MAKE_PROGRAM=$ninja" }
        Invoke-Checked -FilePath $cmake -Arguments $glesTestConfigure -Label "CMake configure (Android GLES testapp, $abi)" | Out-Null
        Write-Host "-- Building Android GLES test app ($abi)"
        Invoke-Checked -FilePath $cmake -Arguments @('--build', $glesTestAppBuildDir, '--config', $Configuration) -Label "CMake build (Android GLES testapp, $abi)" | Out-Null

        $glesTestSo = Join-Path $glesTestAppBuildDir 'libgltest.so'
        if (-not (Test-Path -LiteralPath $glesTestSo -PathType Leaf)) {
            Fail "GLES test app library missing ($abi): $glesTestSo"
        }

        # Optional strip to reduce APK size; failure to find llvm-strip is non-fatal.
        $abiLibDir = Join-Path $libOutRoot $abi
        New-Item -ItemType Directory -Force -Path $abiLibDir | Out-Null
        $layerSoStripped = Join-Path $abiLibDir 'libVkLayer_perfcattle_capture.so'
        $testSoStripped = Join-Path $abiLibDir 'libgputest.so'
        $glesLayerSoStripped = Join-Path $abiLibDir 'libGLESLayer_perfcattle_capture.so'
        $glesTestSoStripped = Join-Path $abiLibDir 'libgltest.so'
        Copy-AndStrip -Source $layerSo -Destination $layerSoStripped -Label "Vulkan layer ($abi)"
        Copy-AndStrip -Source $testSo -Destination $testSoStripped -Label "Vulkan testapp ($abi)"
        Copy-AndStrip -Source $glesLayerSo -Destination $glesLayerSoStripped -Label "GLES layer ($abi)"
        Copy-AndStrip -Source $glesTestSo -Destination $glesTestSoStripped -Label "GLES testapp ($abi)"

        $soByAbi[$abi] = @{
            vulkan_layer = $layerSoStripped
            vulkan_test  = $testSoStripped
            gles_layer   = $glesLayerSoStripped
            gles_test    = $glesTestSoStripped
        }
    }

    # Stable-name copies beside the APKs (arm64-v8a when available, else the
    # first requested ABI) for host tooling and packaging compatibility. Every
    # ABI's stripped libraries are kept under native/build/android/lib/<abi>/.
    $primaryAbi = $abisToBuild[0]
    if ($abisToBuild -contains 'arm64-v8a') { $primaryAbi = 'arm64-v8a' }
    $primarySo = $soByAbi[$primaryAbi]
    Copy-Item -LiteralPath $primarySo['vulkan_layer'] -Destination (Join-Path $ApkOutDir 'VkLayer_perfcattle_capture.so') -Force
    Copy-Item -LiteralPath $primarySo['vulkan_layer'] -Destination (Join-Path $ApkOutDir 'libVkLayer_perfcattle_capture.so') -Force
    Copy-Item -LiteralPath $primarySo['vulkan_test'] -Destination (Join-Path $ApkOutDir 'libgputest.so') -Force
    Copy-Item -LiteralPath $primarySo['gles_layer'] -Destination (Join-Path $ApkOutDir 'libGLESLayer_perfcattle_capture.so') -Force
    Copy-Item -LiteralPath $primarySo['gles_test'] -Destination (Join-Path $ApkOutDir 'libgltest.so') -Force
    Write-Host "Stable-name .so copies use ABI: $primaryAbi"

    # ------------------------------------------------------------ APK signing
    $keystore = Join-Path $ApkOutDir 'debug.keystore'
    New-DebugKeystore -KeystorePath $keystore -KeytoolPath ''

    $layerManifest = Join-Path $ScriptDir 'AndroidManifest.xml'
    $testManifest = Join-Path $TestAppSourceDir 'AndroidManifest.xml'
    $glesLayerManifest = Join-Path $GlesLayerSourceDir 'AndroidManifest.xml'
    $glesTestManifest = Join-Path $GlesTestAppSourceDir 'AndroidManifest.xml'
    if (-not (Test-Path -LiteralPath $layerManifest)) { Fail "missing layer manifest: $layerManifest" }
    if (-not (Test-Path -LiteralPath $testManifest)) { Fail "missing testapp manifest: $testManifest" }
    if (-not (Test-Path -LiteralPath $glesLayerManifest)) { Fail "missing GLES layer manifest: $glesLayerManifest" }
    if (-not (Test-Path -LiteralPath $glesTestManifest)) { Fail "missing GLES testapp manifest: $glesTestManifest" }

    $layerEntries = @{}
    $testEntries = @{}
    $glesLayerEntries = @{}
    $glesTestEntries = @{}
    foreach ($abi in $abisToBuild) {
        $so = $soByAbi[$abi]
        $layerEntries["lib/$abi/libVkLayer_perfcattle_capture.so"] = $so['vulkan_layer']
        $testEntries["lib/$abi/libgputest.so"] = $so['vulkan_test']
        $glesLayerEntries["lib/$abi/libGLESLayer_perfcattle_capture.so"] = $so['gles_layer']
        $glesTestEntries["lib/$abi/libgltest.so"] = $so['gles_test']
    }

    $layerApk = Join-Path $ApkOutDir 'perfcattle-gpulayer.apk'
    $testApk = Join-Path $ApkOutDir 'perfcattle-vulkantest.apk'
    $glesLayerApk = Join-Path $ApkOutDir 'perfcattle-gleslayer.apk'
    $glesTestApk = Join-Path $ApkOutDir 'perfcattle-gltest.apk'

    Write-Host "`n-- Packaging Vulkan layer APK"
    New-SignedApk -Manifest $layerManifest -OutputApk $layerApk -ZipEntries $layerEntries -KeystorePath $keystore

    Write-Host "`n-- Packaging Vulkan test app APK"
    New-SignedApk -Manifest $testManifest -OutputApk $testApk -ZipEntries $testEntries -KeystorePath $keystore

    Write-Host "`n-- Packaging GLES layer APK"
    New-SignedApk -Manifest $glesLayerManifest -OutputApk $glesLayerApk -ZipEntries $glesLayerEntries -KeystorePath $keystore

    Write-Host "`n-- Packaging GLES test app APK"
    New-SignedApk -Manifest $glesTestManifest -OutputApk $glesTestApk -ZipEntries $glesTestEntries -KeystorePath $keystore

    # Explicit multi-ABI packaging verification: every APK carries each built
    # ABI's native library under lib/<abi>/.
    $apkAbiChecks = @(
        @{ Apk = $layerApk; Name = 'libVkLayer_perfcattle_capture.so' },
        @{ Apk = $testApk; Name = 'libgputest.so' },
        @{ Apk = $glesLayerApk; Name = 'libGLESLayer_perfcattle_capture.so' },
        @{ Apk = $glesTestApk; Name = 'libgltest.so' }
    )
    foreach ($check in $apkAbiChecks) {
        foreach ($abi in $abisToBuild) {
            $entry = "lib/$abi/$($check.Name)"
            if (-not (Test-ZipEntry -ZipPath $check.Apk -EntryPath $entry)) {
                Fail "APK is missing ABI entry ${entry}: $($check.Apk)"
            }
        }
    }
    Write-Host "-- Verified ABI entries in all APKs: $($abisToBuild -join ', ')"

    # Clean package intermediates except keystore.
    $workDir = Join-Path $ApkOutDir '_work'
    if (Test-Path -LiteralPath $workDir) { Remove-Item -LiteralPath $workDir -Recurse -Force }

    $required = @(
        (Join-Path $ApkOutDir 'perfcattle-gpulayer.apk'),
        (Join-Path $ApkOutDir 'perfcattle-vulkantest.apk'),
        (Join-Path $ApkOutDir 'VkLayer_perfcattle_capture.so'),
        (Join-Path $ApkOutDir 'libVkLayer_perfcattle_capture.so'),
        (Join-Path $ApkOutDir 'libgputest.so'),
        (Join-Path $ApkOutDir 'perfcattle-gleslayer.apk'),
        (Join-Path $ApkOutDir 'perfcattle-gltest.apk'),
        (Join-Path $ApkOutDir 'libGLESLayer_perfcattle_capture.so'),
        (Join-Path $ApkOutDir 'libgltest.so')
    )
    foreach ($abi in $abisToBuild) {
        foreach ($name in @('libVkLayer_perfcattle_capture.so', 'libgputest.so', 'libGLESLayer_perfcattle_capture.so', 'libgltest.so')) {
            $required += (Join-Path $ApkOutDir "lib\$abi\$name")
        }
    }
    foreach ($artifact in $required) {
        if (-not (Test-Path -LiteralPath $artifact -PathType Leaf)) {
            Fail "Android artifact missing: $artifact"
        }
    }

    Write-Host "`n== Android build complete =="
    Write-Host "Artifacts: $ApkOutDir"
    foreach ($artifact in $required) {
        $mb = [math]::Round(((Get-Item -LiteralPath $artifact).Length / 1MB), 2)
        $label = $artifact.Substring($ApkOutDir.Length + 1)
        Write-Host ("  {0} ({1} MB)" -f $label, $mb)
    }
    exit 0
}
finally {
    Pop-Location
}
