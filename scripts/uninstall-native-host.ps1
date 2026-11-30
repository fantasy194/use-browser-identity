param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'UseBrowserIdentity\NativeHost')
)

$ErrorActionPreference = 'Stop'
$hostName = 'com.codex.browser_identity'
$registryPath = "Software\Google\Chrome\NativeMessagingHosts\$hostName"
$installPath = [System.IO.Path]::GetFullPath($InstallDir)
$manifestPath = Join-Path $installPath "$hostName.json"
$launcherPath = Join-Path $installPath 'browser_identity_host.cmd'
$markerPath = Join-Path $installPath 'browser_identity_install.json'

if (-not (Test-Path -LiteralPath $markerPath)) {
    Write-Output "No installation marker found in $installPath; nothing removed."
    return
}
$marker = Get-Content -LiteralPath $markerPath -Encoding UTF8 -Raw | ConvertFrom-Json
if ($marker.name -ne $hostName -or -not $marker.bridge) {
    throw "The installation marker is not recognized: $markerPath"
}

$views = @([Microsoft.Win32.RegistryView]::Registry32, [Microsoft.Win32.RegistryView]::Registry64)
foreach ($view in $views) {
    $root = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::CurrentUser, $view)
    try {
        $key = $root.OpenSubKey($registryPath, $true)
        if ($null -ne $key) {
            $removeEmptyKey = $false
            try {
                if ($key.GetValue('') -eq $manifestPath) {
                    $key.DeleteValue('', $false)
                    $removeEmptyKey = $key.ValueCount -eq 0 -and $key.SubKeyCount -eq 0
                }
            } finally {
                $key.Dispose()
            }
            if ($removeEmptyKey) {
                $root.DeleteSubKey($registryPath, $false)
            }
        }
    } finally {
        $root.Dispose()
    }
}

foreach ($file in @($manifestPath, $launcherPath, $markerPath)) {
    if (Test-Path -LiteralPath $file) {
        Remove-Item -LiteralPath $file
    }
}
if ((Test-Path -LiteralPath $installPath) -and @(Get-ChildItem -LiteralPath $installPath -Force).Count -eq 0) {
    Remove-Item -LiteralPath $installPath
}
Write-Output "Native host removed from the current user: $manifestPath"
