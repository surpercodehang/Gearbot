# Build the Windows desktop launcher with the .NET Framework x64 compiler.
$ErrorActionPreference = 'Stop'
Push-Location -LiteralPath $PSScriptRoot
try {
    $version = '1.0.3537.50'
    $sdkFiles = @(
        'lib/net462/Microsoft.Web.WebView2.Core.dll',
        'lib/net462/Microsoft.Web.WebView2.WinForms.dll',
        'runtimes/win-x64/native/WebView2Loader.dll',
        'LICENSE.txt',
        'NOTICE.txt'
    )
    $missing = @($sdkFiles | Where-Object { -not (Test-Path -LiteralPath ([IO.Path]::GetFileName($_)) -PathType Leaf) })
    if ($missing.Count -gt 0) {
        $package = Join-Path ([IO.Path]::GetTempPath()) ("gearbot-webview2-" + [Guid]::NewGuid().ToString('N') + ".nupkg")
        try {
            $url = "https://api.nuget.org/v3-flatcontainer/microsoft.web.webview2/$version/microsoft.web.webview2.$version.nupkg"
            Invoke-WebRequest -Uri $url -OutFile $package -UseBasicParsing
            Add-Type -AssemblyName System.IO.Compression.FileSystem
            $zip = [IO.Compression.ZipFile]::OpenRead($package)
            try {
                foreach ($path in $sdkFiles) {
                    $entry = $zip.GetEntry($path)
                    if ($null -eq $entry) { throw "Missing WebView2 SDK entry $path" }
                    $target = Join-Path $PSScriptRoot ([IO.Path]::GetFileName($path))
                    [IO.Compression.ZipFileExtensions]::ExtractToFile($entry, $target, $true)
                }
            } finally {
                $zip.Dispose()
            }
        } finally {
            if (Test-Path -LiteralPath $package) { Remove-Item -LiteralPath $package }
        }
    }
    $compiler = Join-Path $env:WINDIR 'Microsoft.NET\Framework64\v4.0.30319\csc.exe'
    & $compiler /nologo /target:winexe /platform:x64 /optimize+ /codepage:65001 /win32icon:..\GearBot.ico /out:GearBotWindow.exe /reference:System.Windows.Forms.dll /reference:System.Drawing.dll /reference:Microsoft.Web.WebView2.Core.dll /reference:Microsoft.Web.WebView2.WinForms.dll GearBotWindow.cs
    if ($LASTEXITCODE) { throw "GearBotWindow build failed ($LASTEXITCODE)." }
} finally {
    Pop-Location
}
