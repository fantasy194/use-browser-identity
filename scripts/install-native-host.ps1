param(
    [string]$InstallDir = (Join-Path $env:LOCALAPPDATA 'UseBrowserIdentity\NativeHost'),
    [string]$PythonPath = ''
)

$ErrorActionPreference = 'Stop'
$hostName = 'com.codex.browser_identity'
$registryPath = "Software\Google\Chrome\NativeMessagingHosts\$hostName"
$extensionOrigin = 'chrome-extension://kkallcifnenhhilainncnomcnlgakdfk/'
$bridgeScript = (Resolve-Path -LiteralPath (Join-Path $PSScriptRoot '..\plugins\browser-identity\bridge\native_host.py')).Path
$installPath = [System.IO.Path]::GetFullPath($InstallDir)
$manifestPath = Join-Path $installPath "$hostName.json"
$launcherPath = Join-Path $installPath 'browser_identity_host.cmd'
$markerPath = Join-Path $installPath 'browser_identity_install.json'

if (-not $PythonPath) {
    $pythonCommand = Get-Command python.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    if (-not $pythonCommand) {
        $pythonCommand = Get-Command py.exe -CommandType Application -ErrorAction SilentlyContinue | Select-Object -First 1
    }
    if (-not $pythonCommand) {
        throw 'Python 3.10 or newer is required. Install Python or pass -PythonPath with the path to python.exe.'
    }
    $PythonPath = $pythonCommand.Source
}
$pythonExecutable = (Resolve-Path -LiteralPath $PythonPath).Path
if ($pythonExecutable -match '[\r\n"]' -or $bridgeScript -match '[\r\n"]') {
    throw 'Python and bridge paths cannot contain newlines or quotation marks.'
}
& $pythonExecutable -c 'import sys; sys.exit(0 if sys.version_info >= (3, 10) else 1)'
if ($LASTEXITCODE -ne 0) {
    throw 'Python 3.10 or newer is required.'
}

# Only replace files previously created by this install in the same source tree.
$ownedFiles = @($manifestPath, $launcherPath, $markerPath)
if (Test-Path -LiteralPath $markerPath) {
    $marker = Get-Content -LiteralPath $markerPath -Encoding UTF8 -Raw | ConvertFrom-Json
    if ($marker.name -ne $hostName -or $marker.bridge -ne $bridgeScript) {
        throw "The install directory belongs to a different installation: $installPath"
    }
} elseif (@($ownedFiles | Where-Object { Test-Path -LiteralPath $_ }).Count -gt 0) {
    throw "The install directory contains an existing host file: $installPath"
}

$views = @([Microsoft.Win32.RegistryView]::Registry32, [Microsoft.Win32.RegistryView]::Registry64)
foreach ($view in $views) {
    $root = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::CurrentUser, $view)
    try {
        $existing = $root.OpenSubKey($registryPath)
        if ($null -ne $existing) {
            try {
                $registeredPath = $existing.GetValue('')
                if (-not $registeredPath -or $registeredPath -ne $manifestPath) {
                    throw "A different native host is already registered in the $view view: $registeredPath"
                }
            } finally {
                $existing.Dispose()
            }
        }
    } finally {
        $root.Dispose()
    }
}

New-Item -ItemType Directory -Path $installPath -Force | Out-Null
$utf8 = New-Object System.Text.UTF8Encoding($false)
$marker = @{ name = $hostName; bridge = $bridgeScript } | ConvertTo-Json
[System.IO.File]::WriteAllText($markerPath, $marker, $utf8)

# Chrome launches this batch file with binary stdin/stdout for native messaging.
# Code page 65001 allows paths containing Unicode characters, and doubling percent
# signs keeps CMD from expanding path components as environment variables.
$quotedPython = $pythonExecutable.Replace('%', '%%')
$quotedBridge = $bridgeScript.Replace('%', '%%')
$launcher = "@echo off`r`nchcp 65001 >nul`r`nsetlocal DisableDelayedExpansion`r`n`"$quotedPython`" -B `"$quotedBridge`"`r`n"
[System.IO.File]::WriteAllText($launcherPath, $launcher, $utf8)
$manifest = @{
    name = $hostName
    description = 'Use Browser Identity native messaging host'
    path = $launcherPath
    type = 'stdio'
    allowed_origins = @($extensionOrigin)
} | ConvertTo-Json
[System.IO.File]::WriteAllText($manifestPath, $manifest, $utf8)

foreach ($view in $views) {
    $root = [Microsoft.Win32.RegistryKey]::OpenBaseKey([Microsoft.Win32.RegistryHive]::CurrentUser, $view)
    try {
        $key = $root.CreateSubKey($registryPath)
        try {
            $key.SetValue('', $manifestPath, [Microsoft.Win32.RegistryValueKind]::String)
        } finally {
            $key.Dispose()
        }
    } finally {
        $root.Dispose()
    }
}
Write-Output "Native host registered for the current user: $manifestPath"
