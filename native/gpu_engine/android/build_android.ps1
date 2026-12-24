<#
.SYNOPSIS
Builds the PerfCattle Android Vulkan and GLES/EGL capture artifacts:
  - native/build/android/VkLayer_perfcattle_capture.so       (also libVkLayer_perfcattle_capture.so)
  - native/build/android/perfcattle-gpulayer.apk            (Vulkan layer APK, com.perfcattle.gpulayer)
  - native/build/android/perfcattle-vulkantest.apk          (NativeActivity Vulkan test app, com.perfcattle.vulkantest)
  - native/build/android/libGLESLayer_perfcattle_capture.so (also libgltest.so)
  - native/build/android/perfcattle-gleslayer.apk           (GLES layer APK, com.perfcattle.gleslayer)
  - native/build/android/perfcattle-gltest.apk              (NativeActivity GLES test app, com.perfcattle.gltest)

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
    [string]$BuildRoot = ""
)

$ErrorActionPreference = 'Stop'

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$GpuEngineDir = (Resolve-Path (Join-Path $ScriptDir '..')).Path
$RepoRoot = (Resolve-Path (Join-Path $GpuEngineDir '..\..')).Path

if ([string]::IsNullOrWhiteSpace($BuildRoot)) {
    $BuildRoot = Join-Path $RepoRoot 'native\build'
}
$LayerBuildDir = Join-Path $RepoRoot 'native\build-android'
$TestAppSourceDir = Join-Path $ScriptDir 'testapp'
$TestAppBuildDir = Join-Path $LayerBuildDir 'testapp'
$GlesTestAppSourceDir = Join-Path $ScriptDir 'gles_testapp'
$GlesTestAppBuildDir = Join-Path $LayerBuildDir 'gles_testapp'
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

    # ------------------------------------------------------------ layer build
    Write-Host "`n-- Configuring Android Vulkan + GLES layers"
    $layerConfigure = @(
        '-S', $GpuEngineDir,
        '-B', $LayerBuildDir,
        '-G', 'Ninja',
        "-DCMAKE_TOOLCHAIN_FILE=$toolchain",
        '-DANDROID_ABI=arm64-v8a',
        '-DANDROID_PLATFORM=android-24',
        '-DBUILD_TESTING=OFF',
        "-DCMAKE_BUILD_TYPE=$Configuration"
    )
    if ($ninja) { $layerConfigure += "-DCMAKE_MAKE_PROGRAM=$ninja" }
    Invoke-Checked -FilePath $cmake -Arguments $layerConfigure -Label 'CMake configure (Android layer)' | Out-Null
    Write-Host "-- Building Android Vulkan + GLES layers"
    Invoke-Checked -FilePath $cmake -Arguments @('--build', $LayerBuildDir, '--config', $Configuration) -Label 'CMake build (Android layer)' | Out-Null

    $layerSo = Join-Path $LayerBuildDir 'libVkLayer_perfcattle_capture.so'
    if (-not (Test-Path -LiteralPath $layerSo -PathType Leaf)) {
        Fail "layer library missing: $layerSo"
    }
    $glesLayerSo = Join-Path $LayerBuildDir 'libGLESLayer_perfcattle_capture.so'
    if (-not (Test-Path -LiteralPath $glesLayerSo -PathType Leaf)) {
        Fail "GLES layer library missing: $glesLayerSo"
    }

    # ---------------------------------------------------------- testapp build
    Write-Host "`n-- Configuring Android Vulkan test app"
    $testConfigure = @(
        '-S', $TestAppSourceDir,
        '-B', $TestAppBuildDir,
        '-G', 'Ninja',
        "-DCMAKE_TOOLCHAIN_FILE=$toolchain",
        '-DANDROID_ABI=arm64-v8a',
        '-DANDROID_PLATFORM=android-24',
        "-DCMAKE_BUILD_TYPE=$Configuration"
    )
    if ($ninja) { $testConfigure += "-DCMAKE_MAKE_PROGRAM=$ninja" }
    Invoke-Checked -FilePath $cmake -Arguments $testConfigure -Label 'CMake configure (Android testapp)' | Out-Null
    Write-Host "-- Building Android Vulkan test app"
    Invoke-Checked -FilePath $cmake -Arguments @('--build', $TestAppBuildDir, '--config', $Configuration) -Label 'CMake build (Android testapp)' | Out-Null

    $testSo = Join-Path $TestAppBuildDir 'libgputest.so'
    if (-not (Test-Path -LiteralPath $testSo -PathType Leaf)) {
        Fail "test app library missing: $testSo"
    }

    # ---------------------------------------------------- GLES testapp build
    Write-Host "`n-- Configuring Android GLES test app"
    $glesTestConfigure = @(
        '-S', $GlesTestAppSourceDir,
        '-B', $GlesTestAppBuildDir,
        '-G', 'Ninja',
        "-DCMAKE_TOOLCHAIN_FILE=$toolchain",
        '-DANDROID_ABI=arm64-v8a',
        '-DANDROID_PLATFORM=android-24',
        "-DCMAKE_BUILD_TYPE=$Configuration"
    )
    if ($ninja) { $glesTestConfigure += "-DCMAKE_MAKE_PROGRAM=$ninja" }
    Invoke-Checked -FilePath $cmake -Arguments $glesTestConfigure -Label 'CMake configure (Android GLES testapp)' | Out-Null
    Write-Host "-- Building Android GLES test app"
    Invoke-Checked -FilePath $cmake -Arguments @('--build', $GlesTestAppBuildDir, '--config', $Configuration) -Label 'CMake build (Android GLES testapp)' | Out-Null

    $glesTestSo = Join-Path $GlesTestAppBuildDir 'libgltest.so'
    if (-not (Test-Path -LiteralPath $glesTestSo -PathType Leaf)) {
        Fail "GLES test app library missing: $glesTestSo"
    }

    # Optional strip to reduce APK size; failure to find llvm-strip is non-fatal.
    $strip = Join-Path $Ndk 'toolchains\llvm\prebuilt\windows-x86_64\bin\llvm-strip.exe'
    $layerSoStripped = Join-Path $ApkOutDir 'libVkLayer_perfcattle_capture.so'
    $testSoStripped = Join-Path $ApkOutDir 'libgputest.so'
    $glesLayerSoStripped = Join-Path $ApkOutDir 'libGLESLayer_perfcattle_capture.so'
    $glesTestSoStripped = Join-Path $ApkOutDir 'libgltest.so'
    Copy-Item -LiteralPath $layerSo -Destination $layerSoStripped -Force
    Copy-Item -LiteralPath $testSo -Destination $testSoStripped -Force
    Copy-Item -LiteralPath $glesLayerSo -Destination $glesLayerSoStripped -Force
    Copy-Item -LiteralPath $glesTestSo -Destination $glesTestSoStripped -Force
    if (Test-Path -LiteralPath $strip -PathType Leaf) {
        $stripResult = Invoke-Capture -FilePath $strip -Arguments @('--strip-unneeded', $layerSoStripped)
        if ($stripResult.ExitCode -ne 0) { Write-Warning "llvm-strip failed for layer: $($stripResult.Text)" }
        $stripResult = Invoke-Capture -FilePath $strip -Arguments @('--strip-unneeded', $testSoStripped)
        if ($stripResult.ExitCode -ne 0) { Write-Warning "llvm-strip failed for testapp: $($stripResult.Text)" }
        $stripResult = Invoke-Capture -FilePath $strip -Arguments @('--strip-unneeded', $glesLayerSoStripped)
        if ($stripResult.ExitCode -ne 0) { Write-Warning "llvm-strip failed for GLES layer: $($stripResult.Text)" }
        $stripResult = Invoke-Capture -FilePath $strip -Arguments @('--strip-unneeded', $glesTestSoStripped)
        if ($stripResult.ExitCode -ne 0) { Write-Warning "llvm-strip failed for GLES testapp: $($stripResult.Text)" }
    }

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

    Write-Host "`n-- Packaging Vulkan layer APK"
    $layerEntries = @{ 'lib/arm64-v8a/libVkLayer_perfcattle_capture.so' = $layerSoStripped }
    New-SignedApk -Manifest $layerManifest -OutputApk (Join-Path $ApkOutDir 'perfcattle-gpulayer.apk') -ZipEntries $layerEntries -KeystorePath $keystore

    Write-Host "`n-- Packaging Vulkan test app APK"
    $testEntries = @{ 'lib/arm64-v8a/libgputest.so' = $testSoStripped }
    New-SignedApk -Manifest $testManifest -OutputApk (Join-Path $ApkOutDir 'perfcattle-vulkantest.apk') -ZipEntries $testEntries -KeystorePath $keystore

    Write-Host "`n-- Packaging GLES layer APK"
    $glesLayerEntries = @{ 'lib/arm64-v8a/libGLESLayer_perfcattle_capture.so' = $glesLayerSoStripped }
    New-SignedApk -Manifest $glesLayerManifest -OutputApk (Join-Path $ApkOutDir 'perfcattle-gleslayer.apk') -ZipEntries $glesLayerEntries -KeystorePath $keystore

    Write-Host "`n-- Packaging GLES test app APK"
    $glesTestEntries = @{ 'lib/arm64-v8a/libgltest.so' = $glesTestSoStripped }
    New-SignedApk -Manifest $glesTestManifest -OutputApk (Join-Path $ApkOutDir 'perfcattle-gltest.apk') -ZipEntries $glesTestEntries -KeystorePath $keystore

    # Keep a stable-name copy of the layer .so beside the APKs.
    Copy-Item -LiteralPath $layerSoStripped -Destination (Join-Path $ApkOutDir 'VkLayer_perfcattle_capture.so') -Force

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
    foreach ($artifact in $required) {
        if (-not (Test-Path -LiteralPath $artifact -PathType Leaf)) {
            Fail "Android artifact missing: $artifact"
        }
    }

    Write-Host "`n== Android build complete =="
    Write-Host "Artifacts: $ApkOutDir"
    foreach ($artifact in $required) {
        $mb = [math]::Round(((Get-Item -LiteralPath $artifact).Length / 1MB), 2)
        Write-Host ("  {0} ({1} MB)" -f (Split-Path -Leaf $artifact), $mb)
    }
    exit 0
}
finally {
    Pop-Location
}
