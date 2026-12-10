# Only call on the private worker copy. Keep the frozen project source intact.
# Windows PowerShell 5.1 reads UTF-8 without a BOM as the legacy ANSI code page.
function Set-MastaScriptEncoding([string]$ScriptPath) {
    $bytes = [IO.File]::ReadAllBytes($ScriptPath)
    if ($bytes.Length -ge 3 -and $bytes[0] -eq 0xEF -and $bytes[1] -eq 0xBB -and $bytes[2] -eq 0xBF) { return }
    if ($bytes.Length -ge 2 -and (($bytes[0] -eq 0xFF -and $bytes[1] -eq 0xFE) -or
        ($bytes[0] -eq 0xFE -and $bytes[1] -eq 0xFF))) { return }
    $encoding = New-Object Text.UTF8Encoding ($true, $true)
    try { $text = $encoding.GetString($bytes) }
    catch { throw 'The builder must be UTF-8, or UTF-16 with a BOM. The frozen source was not modified.' }
    [IO.File]::WriteAllText($ScriptPath, $text, $encoding)
}

function Initialize-Masta([string[]]$Modules) {
    $registry = @(
        'HKLM:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
        'HKLM:\SOFTWARE\WOW6432Node\Microsoft\Windows\CurrentVersion\Uninstall\*'
        'HKCU:\SOFTWARE\Microsoft\Windows\CurrentVersion\Uninstall\*'
    )
    $installation = Get-ItemProperty -Path $registry -ErrorAction SilentlyContinue |
        Where-Object { $_.DisplayName -match '^MASTA\s+14\b' -and $_.InstallLocation } |
        ForEach-Object { Get-Item -LiteralPath (Join-Path $_.InstallLocation 'Masta.exe') -ErrorAction SilentlyContinue } |
        Sort-Object { $_.VersionInfo.FileBuildPart }, { $_.VersionInfo.FilePrivatePart } -Descending |
        Select-Object -First 1
    if (!$installation) { throw 'MASTA 14 was not found.' }
    $version = $installation.VersionInfo.FileVersion
    $api = Get-ChildItem -LiteralPath $installation.DirectoryName -Filter 'SMT.MastaAPI.*.dll' -File |
        Where-Object { $_.Name -match '^SMT\.MastaAPI\.[\d.]+\.dll$' -and $_.VersionInfo.FileVersion -eq $version } |
        Select-Object -First 1
    if (!$api) { throw 'The installed MASTA API does not match Masta.exe.' }
    [Environment]::CurrentDirectory = $installation.DirectoryName
    $env:PATH = $installation.DirectoryName + ';' + $env:PATH
    $null = [Reflection.Assembly]::LoadFrom($api.FullName)
    [SMT.MastaAPI.UtilityMethods]::InitialiseApiAccess($installation.DirectoryName)
    foreach ($module in $Modules) {
        if (![SMT.MastaAPI.Licensing.LicenceServer]::RequestModuleAndPrerequisites($module)) {
            throw "MASTA declined the $module licence request."
        }
    }
    $version
}

# Preserve native status at every level. Design.Status alone can be empty while
# RootAssembly / gear-set status contains real errors or warnings.
function Get-MastaNativeStatus($Design, $Parts) {
    function Read-NativeStatus($Object, [string]$Name) {
        $status = $Object.Status
        if ($null -eq $status) { throw "Native status unavailable: $Name" }
        [ordered]@{ object=$Name; errors=[int]$status.ErrorCount; warnings=[int]$status.WarningCount
            errorMessages=@($status.Errors | ForEach-Object { [Net.WebUtility]::HtmlDecode($_.Description) })
            warningMessages=@($status.Warnings | ForEach-Object { [Net.WebUtility]::HtmlDecode($_.Description) }) }
    }
    $components = @(foreach ($part in $Parts) { Read-NativeStatus $part $part.FullNameWithoutRootName })
    $root = Read-NativeStatus $Design.RootAssembly 'RootAssembly'
    $designStatus = Read-NativeStatus $Design 'Design'
    $errors = [Math]::Max($root.errors, $designStatus.errors)
    $warnings = [Math]::Max($root.warnings, $designStatus.warnings)
    # Hierarchical counts overlap; retain each count, do not add them together.
    if (!$errors) { foreach ($s in $components) { $errors=[Math]::Max($errors,$s.errors) } }
    if (!$warnings) { foreach ($s in $components) { $warnings=[Math]::Max($warnings,$s.warnings) } }
    @{ errors=$errors; warnings=$warnings; design=$designStatus; root=$root; components=$components
       countMethod='Maximum of design/root counts; component maximum if both are zero. Hierarchical counts are not additive.' }
}

# Straight involute reference geometry only. A REF pin reading selects a nominal
# profile, never certifies manufacturing tolerances or effective tooth thickness.
function Get-MastaStraightSplineReferenceThickness {
    param([bool]$Internal,[int]$Teeth,[double]$ModuleMm,[double]$PressureDeg,
          [double]$PinDiameterMm,[double]$MeasurementMm)
    foreach ($value in @($ModuleMm,$PressureDeg,$PinDiameterMm,$MeasurementMm)) {
        if ([double]::IsNaN($value) -or [double]::IsInfinity($value)) { throw 'Spline reference inputs must be finite.' }
    }
    if ($Teeth -lt 3 -or $ModuleMm -le 0 -or $PressureDeg -le 0 -or $PressureDeg -ge 90 -or $PinDiameterMm -le 0) {
        throw 'Invalid straight spline reference inputs.'
    }
    $alpha=$PressureDeg*[Math]::PI/180
    $pitch=$Teeth*$ModuleMm
    $base=$pitch*[Math]::Cos($alpha)
    $factor=if($Teeth % 2){[Math]::Cos([Math]::PI/(2*$Teeth))}else{1.0}
    $centreDiameter=if($Internal){$MeasurementMm+$PinDiameterMm}else{$MeasurementMm-$PinDiameterMm}
    if ($centreDiameter -le 0 -or $base*$factor/$centreDiameter -gt 1) { throw 'Pin measurement is incompatible with the base circle.' }
    $phi=[Math]::Acos($base*$factor/$centreDiameter)
    $invPhi=[Math]::Tan($phi)-$phi
    $invAlpha=[Math]::Tan($alpha)-$alpha
    $thickness=if($Internal){[Math]::PI*$ModuleMm-$pitch*($invPhi+$PinDiameterMm/$base-$invAlpha)}
        else{$pitch*($invPhi-$PinDiameterMm/$base-$invAlpha+[Math]::PI/$Teeth)}
    if ($thickness -le 0 -or $thickness -ge [Math]::PI*$ModuleMm) { throw 'Pin measurement gives nonphysical nominal tooth thickness.' }
    $thickness
}

# Native visible straight involute geometry, mounted integrally on one shaft.
# This is a geometry reference, not a DetailedSpline load/rating connection.
# The caller must already have initialized MASTA and requested its modules.
function Add-MastaStraightSplineGeometry {
    param(
        [Parameter(Mandatory=$true)]$Design,
        [Parameter(Mandatory=$true)]$Shaft,
        [Parameter(Mandatory=$true)][string]$Name,
        [Parameter(Mandatory=$true)][bool]$Internal,
        [Parameter(Mandatory=$true)][ValidateRange(3,10000)][int]$Teeth,
        [Parameter(Mandatory=$true)][double]$ModuleMm,
        [Parameter(Mandatory=$true)][double]$PressureDeg,
        [Parameter(Mandatory=$true)][double]$StartMm,
        [Parameter(Mandatory=$true)][double]$EndMm,
        [Parameter(Mandatory=$true)][double]$TipDiameterMm,
        [Parameter(Mandatory=$true)][double]$RootDiameterMm,
        [Parameter(Mandatory=$true)][double]$NormalToothThicknessMm,
        [double]$PinDiameterMm = 0
    )
    foreach ($value in @($ModuleMm,$PressureDeg,$StartMm,$EndMm,$TipDiameterMm,$RootDiameterMm,$NormalToothThicknessMm)) {
        if ([double]::IsNaN($value) -or [double]::IsInfinity($value)) { throw 'Spline geometry inputs must be finite.' }
    }
    if (!$Name.Trim() -or $ModuleMm -le 0 -or $PressureDeg -le 0 -or $PressureDeg -ge 90 -or
        $StartMm -lt 0 -or $EndMm -le $StartMm -or $EndMm -gt ($Shaft.Length * 1000 + 1e-7) -or
        $TipDiameterMm -le 0 -or $RootDiameterMm -le 0 -or $NormalToothThicknessMm -le 0 -or
        ($Internal -and $RootDiameterMm -le $TipDiameterMm) -or
        (!$Internal -and $TipDiameterMm -le $RootDiameterMm)) { throw 'Invalid native straight spline geometry or shaft interval.' }
    $set = $Design.RootAssembly.AddCylindricalGearSet(($Name + '_GEOMETRY'),
        ($PressureDeg * [Math]::PI / 180), 0, ($ModuleMm / 1000), [SMT.MastaAPI.Gears.Hand]::Right, [double[]]@())
    $gear = if ($set.CylindricalGears.Count) { $set.CylindricalGears[0] } else { $set.AddGear() }
    if (!$gear) { throw 'Native gear creation returned no geometry.' }
    $gear.EditableName = $Name
    $geometry = $gear.CylindricalGearDesign
    $geometry.InternalExternal = if ($Internal) { [SMT.MastaAPI.Geometry.TwoD.InternalExternalType]::Internal }
        else { [SMT.MastaAPI.Geometry.TwoD.InternalExternalType]::External }
    $gear.NumberOfTeeth = $Teeth
    $gear.FaceWidth = ($EndMm - $StartMm) / 1000
    $gear.MinimumRimThicknessNormalModule = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' (0.0, $true)
    $null = $gear.MountOn($Shaft, (($StartMm + $EndMm) / 2000))
    $geometry.FinishedToothThicknessSpecification.NormalThickness.NominalZeroBacklash =
        New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' (($NormalToothThicknessMm / 1000), $true)
    if ($PSBoundParameters.ContainsKey('PinDiameterMm')) {
        if ([double]::IsNaN($PinDiameterMm) -or [double]::IsInfinity($PinDiameterMm) -or $PinDiameterMm -le 0) {
            throw 'Pin diameter must be positive and finite.'
        }
        $geometry.FinishedToothThicknessSpecification.BallDiameter =
            New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' (($PinDiameterMm / 1000), $true)
    }
    $geometry.TipDiameter = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' (($TipDiameterMm / 1000), $true)
    $geometry.RootDiameter = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' (($RootDiameterMm / 1000), $true)
    $gear.Comment = 'Native unmeshed involute geometry reference; not a DetailedSpline load/rating connection.'
    if ($gear.Status.ErrorCount -gt 0 -or $set.Status.ErrorCount -gt 0) {
        $messages=@($gear.Status.Errors)+@($set.Status.Errors) | ForEach-Object { [Net.WebUtility]::HtmlDecode($_.Description) }
        throw ('Invalid native spline geometry '+$Name+': '+($messages -join ' | '))
    }
    $gear
}
