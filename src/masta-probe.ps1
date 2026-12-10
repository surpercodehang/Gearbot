$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

$registry = @(
    'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
    'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
    'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
)

$installations = Get-ItemProperty -Path $registry -ErrorAction SilentlyContinue |
    Where-Object { $_.DisplayName -match '^MASTA\s+\d' -and $_.InstallLocation } |
    ForEach-Object { Get-Item -LiteralPath (Join-Path $_.InstallLocation 'Masta.exe') -ErrorAction SilentlyContinue } |
    Sort-Object { $_.VersionInfo.FileMajorPart }, { $_.VersionInfo.FileMinorPart }, { $_.VersionInfo.FileBuildPart }, { $_.VersionInfo.FilePrivatePart } -Descending
$installation = $installations | Select-Object -First 1
if (!$installation) {
    @{ state = 'notDetected' } | ConvertTo-Json -Compress
    return
}

$version = $installation.VersionInfo.FileVersion
$api = Get-ChildItem -LiteralPath $installation.DirectoryName -Filter 'SMT.MastaAPI.*.dll' -File |
    Where-Object { $_.Name -match '^SMT\.MastaAPI\.[\d.]+\.dll$' -and $_.VersionInfo.FileVersion -eq $version } |
    Select-Object -First 1
if (!$api) {
    @{ state = 'apiMissing'; version = $version } | ConvertTo-Json -Compress
    return
}

$env:PATH = $installation.DirectoryName + ';' + $env:PATH
try {
    [Environment]::CurrentDirectory = $installation.DirectoryName
    $assembly = [Reflection.Assembly]::LoadFrom($api.FullName)
    [SMT.MastaAPI.UtilityMethods]::InitialiseApiAccess($installation.DirectoryName)
    @{ state = 'initialized'; version = $version } | ConvertTo-Json -Compress
} catch {
    $failure = $_.Exception
    $blocked = $false
    $detail = ''
    while ($null -ne $failure) {
        $blocked = $blocked -or ('{0:X8}' -f $failure.HResult) -eq '800711C7'
        $detail = $failure.Message
        $failure = $failure.InnerException
    }
    $component = [regex]::Match($detail, '(?i)(?<![\w.-])[\w.-]+\.dll\b').Value
    $state = if ($blocked) { 'policyBlocked' } else { 'initFailed' }
    if ($blocked) {
        # The event can be committed after the PowerShell process exits.
        $smartAppControl = Get-ItemPropertyValue -LiteralPath 'HKLM:\SYSTEM\CurrentControlSet\Control\CI\Policy' -Name VerifiedAndReputablePolicyState -ErrorAction SilentlyContinue
        if ($smartAppControl -eq 1) { $state = 'smartAppControlOn' }
    }
    @{ state = $state; version = $version; component = $component } | ConvertTo-Json -Compress
}
