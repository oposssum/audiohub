<#
.SYNOPSIS
    Builds the Android APK for AudioHub and copies the artifact to android/dist/.

.DESCRIPTION
    Runs Gradle unit tests and APK assembly (`assembleDebug` by default, or `assembleRelease`
    when -Release is specified). If -KeystorePath is provided for a release build, signs the
    unsigned release APK using Android SDK `apksigner`.

.PARAMETER Release
    Build the release variant (`assembleRelease`) instead of debug (`assembleDebug`).

.PARAMETER SkipTests
    Skip running `testDebugUnitTest` before assembling the APK.

.PARAMETER KeystorePath
    Optional path to a `.jks` or `.keystore` file used to sign the release APK.

.PARAMETER KeyAlias
    Key alias inside the keystore (required when -KeystorePath is specified).

.PARAMETER KeystorePassword
    Keystore password (defaults to $env:AUDIOHUB_KEYSTORE_PASSWORD if omitted).

.PARAMETER KeyPassword
    Key password (defaults to $env:AUDIOHUB_KEY_PASSWORD or -KeystorePassword if omitted).
#>
[CmdletBinding()]
param(
    [switch]$Release,
    [switch]$SkipTests,
    [string]$KeystorePath = "",
    [string]$KeyAlias = "",
    [string]$KeystorePassword = "",
    [string]$KeyPassword = ""
)

$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$AndroidDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$GradleWrapper = Join-Path $AndroidDir "gradlew.bat"
$AppBuildGradle = Join-Path $AndroidDir "app\build.gradle.kts"

if (-not (Test-Path $GradleWrapper)) {
    throw "Gradle wrapper not found at $GradleWrapper. Open android/ in Android Studio or run 'gradle wrapper' first."
}

# Read versionName from android/app/build.gradle.kts (fallback to 1.0.0)
$VersionName = "1.0.0"
if (Test-Path $AppBuildGradle) {
    $gradleText = Get-Content -Raw $AppBuildGradle
    if ($gradleText -match 'versionName\s*=\s*"([^"]+)"') {
        $VersionName = $Matches[1]
    }
}

function Resolve-ApkSigner {
    $sdkRoots = @($env:ANDROID_HOME, $env:ANDROID_SDK_ROOT, (Join-Path $env:LOCALAPPDATA "Android\Sdk")) |
        Where-Object { -not [string]::IsNullOrWhiteSpace($_) -and (Test-Path $_) }

    foreach ($root in $sdkRoots) {
        $buildToolsDir = Join-Path $root "build-tools"
        if (Test-Path $buildToolsDir) {
            $latestTools = Get-ChildItem -Directory $buildToolsDir | Sort-Object Name -Descending | Select-Object -First 1
            if ($null -ne $latestTools) {
                $signer = Join-Path $latestTools.FullName "apksigner.bat"
                if (Test-Path $signer) {
                    return $signer
                }
            }
        }
    }
    return $null
}

Push-Location $AndroidDir
try {
    $gradleTasks = @()
    if (-not $SkipTests) {
        $gradleTasks += "testDebugUnitTest"
    }

    if ($Release) {
        $gradleTasks += "assembleRelease"
    }
    else {
        $gradleTasks += "assembleDebug"
    }

    Write-Host "[AudioHub] Running Gradle tasks: $($gradleTasks -join ' ')" -ForegroundColor Cyan
    & $GradleWrapper @gradleTasks
    if ($LASTEXITCODE -ne 0) {
        throw "Gradle build failed with exit code $LASTEXITCODE."
    }

    $DistDir = Join-Path $AndroidDir "dist"
    if (-not (Test-Path $DistDir)) {
        New-Item -ItemType Directory -Path $DistDir | Out-Null
    }

    if (-not $Release) {
        $DebugApk = Join-Path $AndroidDir "app\build\outputs\apk\debug\app-debug.apk"
        if (-not (Test-Path $DebugApk)) {
            throw "Expected debug APK was not found at $DebugApk"
        }

        $TargetApk = Join-Path $DistDir "AudioHub-v$VersionName-debug.apk"
        Copy-Item -Force $DebugApk $TargetApk
        $SizeMb = [Math]::Round((Get-Item $TargetApk).Length / 1MB, 2)
        Write-Host "[AudioHub] Debug APK ready: $TargetApk ($SizeMb MB)" -ForegroundColor Green
    }
    else {
        $ReleaseOutputDir = Join-Path $AndroidDir "app\build\outputs\apk\release"
        $SignedReleaseApk = Join-Path $ReleaseOutputDir "app-release.apk"
        $UnsignedReleaseApk = Join-Path $ReleaseOutputDir "app-release-unsigned.apk"

        if (Test-Path $SignedReleaseApk) {
            $TargetApk = Join-Path $DistDir "AudioHub-v$VersionName-release.apk"
            Copy-Item -Force $SignedReleaseApk $TargetApk
            $SizeMb = [Math]::Round((Get-Item $TargetApk).Length / 1MB, 2)
            Write-Host "[AudioHub] Signed release APK ready: $TargetApk ($SizeMb MB)" -ForegroundColor Green
        }
        elseif (Test-Path $UnsignedReleaseApk) {
            if (-not [string]::IsNullOrWhiteSpace($KeystorePath)) {
                if (-not (Test-Path $KeystorePath)) {
                    throw "Keystore file not found at $KeystorePath"
                }
                if ([string]::IsNullOrWhiteSpace($KeyAlias)) {
                    throw "-KeyAlias is required when -KeystorePath is provided."
                }

                $ksPass = if ($KeystorePassword) { $KeystorePassword } else { $env:AUDIOHUB_KEYSTORE_PASSWORD }
                $kPass = if ($KeyPassword) { $KeyPassword } elseif ($env:AUDIOHUB_KEY_PASSWORD) { $env:AUDIOHUB_KEY_PASSWORD } else { $ksPass }

                if ([string]::IsNullOrWhiteSpace($ksPass)) {
                    throw "Provide -KeystorePassword or set AUDIOHUB_KEYSTORE_PASSWORD environment variable."
                }

                $ApkSigner = Resolve-ApkSigner
                if ($null -eq $ApkSigner) {
                    throw "apksigner.bat not found in Android SDK build-tools. Set ANDROID_HOME."
                }

                $TargetApk = Join-Path $DistDir "AudioHub-v$VersionName-release.apk"
                Write-Host "[AudioHub] Signing release APK with $ApkSigner..." -ForegroundColor Cyan
                & $ApkSigner sign `
                    --ks $KeystorePath `
                    --ks-key-alias $KeyAlias `
                    --ks-pass "pass:$ksPass" `
                    --key-pass "pass:$kPass" `
                    --out $TargetApk `
                    $UnsignedReleaseApk

                if ($LASTEXITCODE -ne 0) {
                    throw "apksigner failed with exit code $LASTEXITCODE."
                }

                $SizeMb = [Math]::Round((Get-Item $TargetApk).Length / 1MB, 2)
                Write-Host "[AudioHub] Signed release APK ready: $TargetApk ($SizeMb MB)" -ForegroundColor Green
            }
            else {
                $TargetApk = Join-Path $DistDir "AudioHub-v$VersionName-release-unsigned.apk"
                Copy-Item -Force $UnsignedReleaseApk $TargetApk
                Write-Warning "No keystore provided; copied unsigned APK to $TargetApk (cannot be installed on Android without signing)."
            }
        }
        else {
            throw "No release APK artifact found in $ReleaseOutputDir"
        }
    }
}
finally {
    Pop-Location
}