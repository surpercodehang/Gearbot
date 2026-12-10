$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

function New-Override([double]$value) {
    New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' ($value, $true)
}

function Set-SplineHalf($half, $data, [bool]$internal, [double]$halfPitch, [double]$envelopeMm) {
    $half.MajorDiameterSpecified = New-Override ($data.majorMm / 1000)
    $half.MinorDiameterSpecified = New-Override ($data.minorMm / 1000)
    $half.BallOrPinDiameter = New-Override ($data.pinMm / 1000)
    $half.NonContactingDiameter = New-Override ($envelopeMm / 1000)
    # Only combined limits were supplied. Zero effective allowance allocates that
    # interval to actual width in MASTA without changing either drawing limit.
    $half.EffectiveToothThicknessOrSpaceWidthTolerance = New-Override 0
    if ($internal) {
        $half.MinimumSpaceWidthDeviation = $data.effectiveMm / 1000 - $halfPitch
        $half.MaximumSpaceWidthDeviation = $data.actualMm / 1000 - $halfPitch
    } else {
        $half.MinimumToothThicknessDeviation = $halfPitch - $data.effectiveMm / 1000
        $half.MaximumToothThicknessDeviation = $halfPitch - $data.actualMm / 1000
    }
}

function Add-NativeSpline($root, $shaft, $specification, $internalData, $externalData) {
    $component = $root.AddShaftHubConnection(('GearBot ' + $specification.kind))
    $type = [SMT.MastaAPI.SystemModel.PartModel.Couplings.RigidConnectorTypes]::DetailedSpline
    $component.Type = [Activator]::CreateInstance($component.Type.GetType(), [object[]]@($type))
    $component.SplineType = 'Custom'
    $spline = $component.SplineJointDesign
    $spline.NumberOfTeeth = $specification.teeth
    $spline.Module = $specification.moduleMm / 1000
    $spline.PressureAngle = $specification.pressureDeg * [Math]::PI / 180
    $spline.RootType = 'FilletRoot'
    $component.Length = $specification.lengthMm / 1000
    $center = ($specification.startMm + $specification.lengthMm / 2) / 1000
    $internal = $specification.kind -eq 'internalSpline'
    $halfPitch = $spline.CircularPitch / 2
    # MASTA computes the profile in a two-half connector even when only one
    # half is attached. The unmounted side is a calculation reference only.
    Set-SplineHalf $spline.InternalHalf $internalData $true $halfPitch $internalData.nonContactingDiameterMm
    Set-SplineHalf $spline.ExternalHalf $externalData $false $halfPitch $externalData.nonContactingDiameterMm
    if ($internal) {
        $null = $component.TryHouseIn($shaft, $center)
    } else {
        $null = $component.TryMountOn($shaft, $center)
    }
}

function Read-NativeSpline($root, $shaft, $specification, $directory) {
    $component = $root.ShaftHubConnections | Where-Object EditableName -EQ ('GearBot ' + $specification.kind) |
        Select-Object -First 1
    if (!$component -or [string]$component.Type.SelectedValue -ne 'DetailedSpline' -or
        [string]$component.SplineType -ne 'Custom') { throw 'Native detailed spline was not found after reopening.' }
    $spline = $component.SplineJointDesign
    $internal = $specification.kind -eq 'internalSpline'
    $half = if ($internal) { $spline.InternalHalf } else { $spline.ExternalHalf }
    if ([Math]::Abs($half.NonContactingDiameter.Value * 1000 - $specification.nonContactingDiameterMm) -gt 0.001) {
        throw 'Reloaded spline non-contacting diameter differs from the frozen geometry.'
    }
    $mountedShaft = if ($internal) { $component.OuterComponent } else { $component.InnerComponent }
    $opposite = if ($internal) { $component.InnerComponent } else { $component.OuterComponent }
    $delta = @(
        ($component.Position.X - $shaft.Position.X)
        ($component.Position.Y - $shaft.Position.Y)
        ($component.Position.Z - $shaft.Position.Z)
    )
    $axis = $shaft.ZAxisVector
    $center = $delta[0] * $axis.X + $delta[1] * $axis.Y + $delta[2] * $axis.Z
    $statusErrors = @($component.AllStatusErrors | ForEach-Object { [string]$_ })
    # The API draws both profiles together. Both connectors share the drawing data.
    if ($internal) {
        $drawing = $component.TwoDSplineDrawing.ToImage()
        if (!$drawing) { throw 'MASTA did not return a native spline drawing.' }
        try {
            $drawing.Save((Join-Path $directory 'spline-profile.png'), [System.Drawing.Imaging.ImageFormat]::Png)
        } finally {
            $drawing.Dispose()
        }
    }
    @{
        kind = $specification.kind; source = $specification.source; native = $true
        drawing = 'spline-profile.png'; status = [string]$component.Status; statusErrors = $statusErrors
        mounted = ($null -ne $mountedShaft -and $mountedShaft.ID -eq $shaft.ID -and $null -eq $opposite)
        startMm = ($center - $component.Length / 2) * 1000; lengthMm = $component.Length * 1000
        teeth = $spline.NumberOfTeeth; moduleMm = $spline.Module * 1000
        pressureDeg = $spline.PressureAngle * 180 / [Math]::PI
        pitchMm = $spline.PitchDiameter * 1000
        nonContactingDiameterMm = $half.NonContactingDiameter.Value * 1000
        majorMm = $half.MajorDiameter * 1000; minorMm = $half.MinorDiameter * 1000
        formMm = $half.FormDiameter * 1000; pinMm = $half.BallOrPinDiameter.Value * 1000
        gaugeMinMm = $half.MinimumDimensionOverBalls * 1000; gaugeMaxMm = $half.MaximumDimensionOverBalls * 1000
        effectiveMm = $(if ($internal) { $half.MinimumEffectiveSpaceWidth * 1000 } else { $half.MaximumEffectiveToothThickness * 1000 })
        actualMm = $(if ($internal) { $half.MaximumActualSpaceWidth * 1000 } else { $half.MinimumActualToothThickness * 1000 })
    }
}

$stage = 'installation'
try {
    $job = $env:GEARBOT_MASTA_JOB
    $spec = Get-Content -LiteralPath (Join-Path $job 'spec.json') -Encoding UTF8 -Raw | ConvertFrom-Json
    . (Join-Path $PSScriptRoot 'masta-runtime.ps1')
    $licences = @('MC101')
    if ($spec.splines.Count) { $licences += 'MC105' }
    $stage = 'initialise'
    $version = Initialize-Masta $licences

    $stage = 'build'
    $model = Join-Path $job 'verified.masta'
    $design = New-Object SMT.MastaAPI.SystemModel.Design
    try {
        $design.DesignName = [string]$spec.name
        $design.Comment = [string]$spec.notes
        $first = $spec.sections[0]
        $shaft = $design.RootAssembly.AddShaft(($spec.lengthMm / 1000), ($first.outerStart / 1000), ($first.innerStart / 1000), [string]$spec.name)
        $shaft.RemoveAllSections()
        foreach ($section in $spec.sections) {
            $shaft.AddSection(($section.start / 1000), ($section.end / 1000),
                ($section.outerStart / 1000), ($section.innerStart / 1000),
                ($section.outerEnd / 1000), ($section.innerEnd / 1000))
        }
        if ($spec.splines.Count) {
            $internalData = $spec.splines | Where-Object kind -EQ 'internalSpline'
            $externalData = $spec.splines | Where-Object kind -EQ 'externalSpline'
            foreach ($spline in $spec.splines) {
                Add-NativeSpline $design.RootAssembly $shaft $spline $internalData $externalData
            }
        }
        $stage = 'save'
        $save = $design.Save($model, $false)
        if ($null -eq $save -or $save.ErrorCount -ne 0 -or !(Test-Path -LiteralPath $model)) {
            throw 'MASTA did not report a successful native save.'
        }
    } finally {
        $design.Dispose()
    }

    $stage = 'reload'
    $reloaded = New-Object SMT.MastaAPI.SystemModel.Design ($model)
    try {
        $shafts = $reloaded.RootAssembly.Shafts
        if ($shafts.Count -ne 1) { throw 'Expected one shaft after reopening.' }
        $shaft = $shafts[0]
        $actual = @($shaft.ActiveDefinition.DesignShaftSections | ForEach-Object {
            @{
                start = $_.Left.Offset * 1000
                end = $_.Right.Offset * 1000
                outerStart = $_.Left.OuterDiameter * 1000
                innerStart = $_.Left.InnerDiameter * 1000
                outerEnd = $_.Right.OuterDiameter * 1000
                innerEnd = $_.Right.InnerDiameter * 1000
            }
        })
        if ([math]::Abs($shaft.Length * 1000 - $spec.lengthMm) -gt 0.001 -or $actual.Count -ne $spec.sections.Count) {
            throw ('Reloaded shaft length or section count differs from the input. Length: {0} mm, count: {1}.' -f ($shaft.Length * 1000), $actual.Count)
        }
        for ($i = 0; $i -lt $actual.Count; $i++) {
            foreach ($field in 'start','end','outerStart','innerStart','outerEnd','innerEnd') {
                $expected = $spec.sections[$i].$field
                $measured = $actual[$i][$field]
                if ([math]::Abs($measured - $expected) -gt 0.001) {
                    throw ('Reloaded section {0} {1} differs: expected {2} mm, read {3} mm.' -f ($i + 1), $field, $expected, $measured)
                }
            }
        }
        $splines = @(foreach ($spline in $spec.splines) { Read-NativeSpline $reloaded.RootAssembly $shaft $spline $job })
        @{
            state = 'verified'; version = $version; licence = 'MC101'
            licences = $licences; saveErrors = $save.ErrorCount; shaftCount = $shafts.Count
            lengthMm = $shaft.Length * 1000; sections = $actual; splines = $splines
        } | ConvertTo-Json -Depth 6 -Compress
    } finally {
        $reloaded.Dispose()
    }
} catch {
    $errorChain = @()
    $failure = $_.Exception
    while ($failure) {
        $errorChain += @{ code = '0x{0:X8}' -f $failure.HResult; message = $failure.Message }
        $failure = $failure.InnerException
    }
    @{ state = 'failed'; stage = $stage; errors = $errorChain; scriptStack = $_.ScriptStackTrace; position = $_.InvocationInfo.PositionMessage } | ConvertTo-Json -Depth 6 -Compress
}
