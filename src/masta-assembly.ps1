. (Join-Path $PSScriptRoot 'masta-runtime.ps1')
$ErrorActionPreference = 'Stop'
$ProgressPreference = 'SilentlyContinue'
[Console]::OutputEncoding = [Text.Encoding]::UTF8

function Read-Property($object, [string]$path) {
    foreach ($field in $path.Split('.')) {
        if ($object -is [System.Collections.IList]) {
            if ($field -eq 'Count') { $object = $object.Count; continue }
            if ($field -notmatch '^\d+$' -or [int]$field -ge $object.Count) { return }
            $object = $object[[int]$field]
            continue
        }
        if ($null -eq $object -or $object.GetType().Namespace -notlike 'SMT.MastaAPI*') { return }
        $property = $object.PSObject.Properties[$field]
        if (!$property) { return }
        $object = $property.Value
    }
    if ($object -is [Enum]) { return $object.ToString() }
    if ($object -is [double] -and ([double]::IsNaN($object) -or [double]::IsInfinity($object))) { return }
    if ($object -is [ValueType] -or $object -is [string]) { return $object }
}

function Find-Object($items, [string]$name) {
    $matches = @($items | Where-Object { $_.FullNameWithoutRootName -ceq $name })
    if (!$matches.Count) {
        $matches = @($items | Where-Object { $_.EditableName -ceq $name -or $_.Name -ceq $name })
    }
    if ($matches.Count -eq 1) { return $matches[0] }
}

function Get-Parts($root) {
    $allParts = $root.GetType().GetMethods() | Where-Object { $_.Name -eq 'AllParts' -and $_.IsGenericMethodDefinition } | Select-Object -First 1
    $allParts.MakeGenericMethod([SMT.MastaAPI.SystemModel.PartModel.Part]).Invoke($root, @())
}

function Read-ShaftGeometry($parts) {
    ConvertTo-Json -InputObject @(foreach ($shaft in $parts) {
        if ($shaft -isnot [SMT.MastaAPI.SystemModel.PartModel.ShaftModel.Shaft]) { continue }
        [ordered]@{
            name = $shaft.FullNameWithoutRootName
            position = @($shaft.Position.X, $shaft.Position.Y, $shaft.Position.Z)
            sections = @(foreach ($section in $shaft.ActiveDefinition.DesignShaftSections) {
                [ordered]@{
                    start = $section.Left.Offset; end = $section.Right.Offset
                    outerStart = $section.Left.OuterDiameter; innerStart = $section.Left.InnerDiameter
                    outerEnd = $section.Right.OuterDiameter; innerEnd = $section.Right.InnerDiameter
                }
            })
        }
    }) -Depth 6 -Compress
}

function Get-DetailedSpline($connectors, [string]$name) {
    $connector = Find-Object $connectors $name
    if (!$connector -or [string]$connector.Type.SelectedValue -ne 'DetailedSpline') {
        throw "Missing, ambiguous or unsupported detailed spline: $name"
    }
    $connector
}

function Read-Check($check, $inventory) {
    $items = $inventory[$check.target]
    if ($check.field -eq 'count') { return $items.Count }
    $item = switch ($check.target) {
        'design' { $items[0] }
        'mesh' { $items[$check.object] }
        default { Find-Object $items $check.object }
    }
    if ($null -eq $item) { return }
    if ($check.field -eq 'exists') { return $true }
    try {
        if ($check.target -in 'gear','bearing' -and $check.field -in 'mountedShaft','station') {
            $owner = if ($check.target -eq 'bearing') {
                if ($item.InnerConnection) { $item.InnerConnection.OtherOwner($item) }
            } else { $item.InnerComponent }
            if (!$owner) { return }
            if ($check.field -eq 'mountedShaft') { return $owner.EditableName }
            $axis = $owner.ZAxisVector
            return (($item.Position.X - $owner.Position.X) * $axis.X + ($item.Position.Y - $owner.Position.Y) * $axis.Y +
                ($item.Position.Z - $owner.Position.Z) * $axis.Z)
        }
        Read-Property $item $check.field
    } catch { return }
}

function New-MastaAssembly($design, $layout, $shafts = @{}) {
    $root = $design.RootAssembly
    foreach ($plan in $layout.shafts) {
        $first = $plan.sections[0]
        $shaft = $root.AddShaft(($plan.lengthMm / 1000), ($first.outerStart / 1000), ($first.innerStart / 1000), $plan.name)
        $shaft.RemoveAllSections()
        foreach ($section in $plan.sections) {
            $shaft.AddSection(($section.start / 1000), ($section.end / 1000), ($section.outerStart / 1000),
                ($section.innerStart / 1000), ($section.outerEnd / 1000), ($section.innerEnd / 1000))
        }
        $shaft.Position = New-Object SMT.MastaAPI.MathUtility.Vector3D ($plan.xMm / 1000), ($plan.yMm / 1000), ($plan.zMm / 1000)
        $shafts[$plan.name] = $shaft
    }
    foreach ($plan in $layout.bearings) {
        $catalogue = [Enum]::Parse([SMT.MastaAPI.Bearings.BearingCatalog], $plan.catalogue, $true)
        $bearing = $root.AddRollingBearingFromCatalogue($catalogue, $plan.designation, $plan.name)
        if (!$bearing -or $bearing.Detail.Designation -ne $plan.designation -or [string]$bearing.Detail.Catalogue -ne [string]$catalogue) {
            throw "Exact bearing designation not found: $($plan.catalogue) $($plan.designation)"
        }
        $null = $bearing.MountOn($shafts[$plan.shaft], ($plan.stationMm / 1000))
        if ($plan.flipped) { $bearing.Orientation = [SMT.MastaAPI.Bearings.BearingResults.Orientations]::Flipped }
    }
    foreach ($plan in $layout.gearPairs) {
        $options = $design.NewCylindricalGearPairCreationOptions()
        $options.Name = $plan.name
        $options.DerivedParameter = [SMT.MastaAPI.Gears.GearDesigns.CreationOptions.CylindricalGearPairCreationOptions+DerivedParameterOption]::CentreDistance
        $options.PinionNumberOfTeeth = $plan.pinion.teeth
        $options.WheelNumberOfTeeth = $plan.wheel.teeth
        $options.NormalModule = $plan.normalModuleMm / 1000
        $options.NormalPressureAngle = $plan.pressureDeg * [Math]::PI / 180
        $options.HelixAngle = $plan.helixDeg * [Math]::PI / 180
        $options.PinionFaceWidth = $plan.pinion.widthMm / 1000
        $options.WheelFaceWidth = $plan.wheel.widthMm / 1000
        $pair = $root.AddCylindricalGearPair($options)
        $pair.EditableName = $plan.name
        $gears = @($plan.pinion, $plan.wheel)
        for ($i = 0; $i -lt $gears.Count; $i++) {
            $planGear = $gears[$i]
            $gear = $pair.CylindricalGears[$i]
            $gear.EditableName = $planGear.name
            $null = $gear.MountOn($shafts[$planGear.shaft], ($planGear.stationMm / 1000))
        }
    }
}

$stage = 'initialise'
try {
    $job = $env:GEARBOT_MASTA_JOB
    $plan = Get-Content -LiteralPath (Join-Path $job 'spec.json') -Encoding UTF8 -Raw | ConvertFrom-Json
    $version = Initialize-Masta $plan.modules
    $file = Join-Path $job 'verified.masta'
    $splineEdits = @()
    if ($plan.revision) {
        $stage = 'engineering-revision'
        $design = New-Object SMT.MastaAPI.SystemModel.Design (Join-Path $job 'input.masta')
        try {
            $op = $plan.revision
            $parts = @(Get-Parts $design.RootAssembly)
            $part = Find-Object $parts $op.part
            if (!$part) { throw 'Selected native component is missing.' }
            switch ($op.mode) {
                shaft {
                    $sections = $part.ActiveDefinition.DesignShaftSections
                    if ($sections.Count -ne $op.sections.Count) { throw 'Section count changed.' }
                    for ($i=0; $i -lt $sections.Count; $i++) {
                        $s = $op.sections[$i]
                        foreach ($side in 'Left','Right') {
                            $node = $sections[$i].$side
                            $suffix = if ($side -eq 'Left') {'Start'} else {'End'}
                            $offset = if ($side -eq 'Left') {$s.start} else {$s.end}
                            $od = $s.("od"+$suffix)
                            $id = $s.("id"+$suffix)
                            if ([Math]::Abs($node.Offset-$offset) -gt 1e-12) {$node.Offset=$offset}
                            if ($id -lt $node.InnerDiameter) {$node.InnerDiameter=$id}
                            if ($od -ne $node.OuterDiameter) {$node.OuterDiameter=$od}
                            if ($id -ne $node.InnerDiameter) {$node.InnerDiameter=$id}
                        }
                    }
                }
                bearing {
                    $catalogue = [Enum]::Parse([SMT.MastaAPI.Bearings.BearingCatalog], $op.catalogue, $true)
                    $part.SetDetailFromCatalogue($catalogue, $op.designation)
                }
                custom {
                    $db = $design.Databases.RollingBearingDatabase
                    $catalogue = [SMT.MastaAPI.Bearings.BearingCatalog]::Custom
                    if ($db.SearchForRollingBearing($op.designation,$catalogue)) { throw 'Custom designation already exists in the design.' }
                    $original = $part.Detail
                    if ($original.GetType().Name -ne 'DeepGrooveBallBearing') { throw 'This custom editor supports deep-groove ball bearings.' }
                    $detail = $db.CreateBearing($original.Type,$op.designation)
                    $detail.Bore = $original.Bore
                    $detail.OuterDiameter = $original.OuterDiameter
                    $detail.NumberOfRows = $original.NumberOfRows
                    foreach ($field in 'InnerRingWidth','OuterRingWidth','PitchCircleDiameter','InnerGrooveRadiusAsPercentageOfElementDiameter','OuterGrooveRadiusAsPercentageOfElementDiameter') {
                        if (!$detail.IsReadOnly($field)) {
                            $detail.$field = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' ([double]$original.$field.Value,$true)
                        }
                    }
                    $detail.NumberOfElements = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[int]' ([int]$original.NumberOfElements.Value,$true)
                    $detail.ElementDiameter = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' ([double]$op.elementDiameter, $true)
                    $part.SetDetailFromCatalogue($catalogue,$op.designation)
                }
                gear {
                    foreach ($g in $op.gears) {
                        $native = (Find-Object $parts $g.id).ActiveGearDesign
                        if ($native.NumberOfTeeth -ne $g.teeth) {$native.NumberOfTeethWithNormalModuleAdjustment = [int]$g.teeth}
                        if ($native.FaceWidth -ne $g.width) {$native.FaceWidth = $g.width}
                    }
                }
                newPair {
                    $owners = @{}
                    foreach ($g in $op.pair.pinion,$op.pair.wheel) {$owners[$g.shaft] = Find-Object $parts $g.shaft}
                    New-MastaAssembly $design ([PSCustomObject]@{gearPairs=@($op.pair)}) $owners
                }
                default { throw 'Unsupported revision type.' }
            }
            $save = $design.Save($file, $false)
            if (!$save -or $save.ErrorCount -ne 0 -or !(Test-Path -LiteralPath $file)) { throw 'Native revision save failed.' }
        } finally { $design.Dispose() }
    }
    if ($plan.edits.Count) {
        $stage = 'edit-splines'
        $design = New-Object SMT.MastaAPI.SystemModel.Design (Join-Path $job 'input.masta')
        try {
            $parts = @(Get-Parts $design.RootAssembly)
            $shaftGeometry = Read-ShaftGeometry $parts
            $connectors = @($parts | Where-Object { $_ -is [SMT.MastaAPI.SystemModel.PartModel.Couplings.ShaftHubConnection] })
            $edited = @{}
            foreach ($change in $plan.edits) {
                $connector = Get-DetailedSpline $connectors $change.object
                $key = "$($connector.ID)/$($change.half)"
                if ($edited.ContainsKey($key)) { throw "Duplicate spline half: $($change.object) $($change.half)" }
                $edited[$key] = $true
                $half = $connector.SplineJointDesign.($change.half)
                $splineEdits += @{
                    object = $change.object; half = $change.half
                    beforeMm = $half.NonContactingDiameter.Value * 1000
                    requestedMm = [double]$change.diameter * 1000
                }
                $half.NonContactingDiameter = New-Object 'SMT.MastaAPI.Utility.Property.Overridable[double]' ([double]$change.diameter, $true)
            }
            $stage = 'save-splines'
            $save = $design.Save($file, $false)
            if (!$save -or $save.ErrorCount -ne 0 -or !(Test-Path -LiteralPath $file)) { throw 'Native spline save failed.' }
        } finally { $design.Dispose() }
    }
    $stage = 'build'
    if ($plan.script) {
        $stage = 'custom-build'
        # Same process, installation and module grants as the built-in builders.
        Set-MastaScriptEncoding $plan.script
        & $plan.script -OutputModel $file -ProjectDirectory $plan.projectDirectory | Out-Null
        if (!(Test-Path -LiteralPath $file)) { throw 'The custom builder did not save the requested native model.' }
    }
    if ($plan.build) {
        $design = New-Object SMT.MastaAPI.SystemModel.Design
        try {
            $design.DesignName = $plan.name
            New-MastaAssembly $design $plan.build
            $save = $design.Save($file, $false)
            if (!$save -or $save.ErrorCount -ne 0) { throw 'Native save failed.' }
        } finally { $design.Dispose() }
    }
    $resultFile = Join-Path $job 'verified.mastaresults'
    if ($plan.solveCases.Count) {
        $stage = 'solve'
        $design = New-Object SMT.MastaAPI.SystemModel.Design ($file)
        try {
            foreach ($name in $plan.solveCases) {
                $case = Find-Object $design.StaticLoads $name
                if (!$case) { throw "Missing or ambiguous load case: $name" }
                $case.RunPowerFlow()
                if (!$case.PowerFlow.ResultsReady) { throw "Power flow not ready: $name" }
                $case.SystemDeflection.PerformAnalysis()
                if (!$case.SystemDeflection.ResultsReady) { throw "System deflection not ready: $name" }
            }
            $design.SaveResults($resultFile)
        } finally { $design.Dispose() }
    }
    $stage = 'reload'
    $design = New-Object SMT.MastaAPI.SystemModel.Design ($file)
    try {
        $resultsLoaded = $null
        if (Test-Path -LiteralPath $resultFile) {
            $results = $design.LoadResults($resultFile)
            if ($results.Item1 -lt 1) { throw ('No native results were reloaded: ' + $results.Item2) }
            $resultsLoaded = $results.Item1
        }
        $root = $design.RootAssembly
        $parts = @(Get-Parts $root)
        $gearSets = @($parts | Where-Object { $_ -is [SMT.MastaAPI.SystemModel.PartModel.Gears.GearSet] })
        $meshes = @{}
        foreach ($set in $gearSets) {
            $index = 0
            # Each gear family exposes its own mesh collection. Read one view of it.
            $setMeshes = $null
            foreach ($field in 'CylindricalMeshes','ConicalMeshes','HypoidMeshes','BevelMeshes','FaceMeshes','WormMeshes','Meshes','ConicalMesh','HypoidMesh','FaceMesh','WormMesh','Mesh') {
                $property = $set.PSObject.Properties[$field]
                if ($property) { $setMeshes = $property.Value; break }
            }
            foreach ($mesh in $setMeshes) {
                $index++
                $name = $set.FullNameWithoutRootName
                if (!$name) { $name = $set.EditableName }
                $meshes["$name/$index"] = $mesh
            }
        }
        $inventory = @{
            mesh = $meshes
            design = @($design)
            part = $parts
            shaft = @($parts | Where-Object { $_ -is [SMT.MastaAPI.SystemModel.PartModel.ShaftModel.Shaft] })
            bearing = @($parts | Where-Object { $_ -is [SMT.MastaAPI.SystemModel.PartModel.Bearing] })
            gearSet = $gearSets
            gear = @($parts | Where-Object { $_ -is [SMT.MastaAPI.SystemModel.PartModel.Gears.Gear] })
            connector = @($parts | Where-Object { $_ -is [SMT.MastaAPI.SystemModel.PartModel.Couplings.ShaftHubConnection] })
            loadCase = @($design.StaticLoads)
            dutyCycle = @($design.DutyCycles)
        }
        $actual = @(foreach ($check in $plan.checks) { @{value = Read-Check $check $inventory} })
        $names = @($plan.solveCases) + @($plan.verifyCases)
        $cases = @(foreach ($name in $names) {
            $case = Find-Object $design.StaticLoads $name
            if (!$case) { throw "Missing or ambiguous load case: $name" }
            $ready = $case.SystemDeflection.ResultsReady
            @{name=$name; powerFlow=[bool]$case.PowerFlow.ResultsReady; deflection=[bool]$ready;
                errors=$(if ($ready) { $case.SystemDeflection.ResultsFor($root).Status.ErrorCount })}
        })
        $counts = @{}
        foreach ($kind in $inventory.Keys) { $counts[$kind] = $inventory[$kind].Count }
        if ($splineEdits.Count) {
            $stage = 'verify-splines'
            if ((Read-ShaftGeometry $parts) -cne $shaftGeometry) { throw 'Shaft geometry changed after spline repair.' }
            for ($i = 0; $i -lt $splineEdits.Count; $i++) {
                $change = $splineEdits[$i]
                $connector = Get-DetailedSpline $inventory.connector $change.object
                $change.reloadedMm = $connector.SplineJointDesign.($change.half).NonContactingDiameter.Value * 1000
                if ([double]::IsNaN($change.reloadedMm) -or [Math]::Abs($change.reloadedMm - $change.requestedMm) -gt 1e-7) {
                    throw "Reloaded spline diameter differs from the request: $($change.object) $($change.half)"
                }
                $drawing = $connector.TwoDSplineDrawing.ToImage()
                if (!$drawing) { throw "Missing native spline drawing: $($change.object)" }
                try { $drawing.Save((Join-Path $job ('spline-profile-' + ($i + 1) + '.png')), [Drawing.Imaging.ImageFormat]::Png) }
                finally { $drawing.Dispose() }
            }
        }
        $bearingReadback = $null
        if ($plan.revision.mode -in 'bearing','custom') {
            $detail = (Find-Object $inventory.bearing $plan.revision.part).Detail
            $bearingReadback = @{catalogue=[string]$detail.Catalogue;designation=$detail.Designation;boreMm=$detail.Bore*1000;outerMm=$detail.OuterDiameter*1000;widthMm=$detail.Width*1000}
        }
        $nativeStatus = Get-MastaNativeStatus $design $parts
        @{state='reopened'; version=$version; licences=$plan.modules; checks=$actual; counts=$counts;
            resultsLoaded=$resultsLoaded; cases=$cases; errors=$nativeStatus.errors; warnings=$nativeStatus.warnings; nativeStatus=$nativeStatus;
            splineEdits=$splineEdits; bearingReadback=$bearingReadback; revisedGears=@(if($plan.revision.mode -in 'gear','newPair'){foreach($g in $inventory.gear){@{part=$g.FullNameWithoutRootName;moduleMm=$g.ActiveGearDesign.NormalModule*1000;teeth=$g.ActiveGearDesign.NumberOfTeeth;widthMm=$g.ActiveGearDesign.FaceWidth*1000}}})} |
            ConvertTo-Json -Depth 7 -Compress
    } finally { $design.Dispose() }
} catch {
    $errors = @()
    $failure = $_.Exception
    while ($failure) {
        $errors += @{code='0x{0:X8}' -f $failure.HResult; message=$failure.Message}
        $failure = $failure.InnerException
    }
    @{state='failed'; stage=$stage; errors=$errors; scriptStack=$_.ScriptStackTrace; position=$_.InvocationInfo.PositionMessage} | ConvertTo-Json -Depth 6 -Compress
}
