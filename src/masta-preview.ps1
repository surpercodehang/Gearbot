$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
. (Join-Path $PSScriptRoot 'masta-runtime.ps1')

function Vector($v) { @([double]$v.X,[double]$v.Y,[double]$v.Z) }
function NativeNumber($obj,[string]$key) {
    if (!$obj) { return }
    $v=$obj.PSObject.Properties[$key]
    if (!$v) { return }
    try {
        $n=$v.Value
        if($null -eq $n){return}
        if($n.PSObject.Properties['Value']){$n=$n.Value}
        if($null -ne $n -and ![double]::IsNaN([double]$n) -and ![double]::IsInfinity([double]$n)){[double]$n}
    } catch { return }
}
function MeshOptions($part) {
    $g = $part.CreateGeometryExportOptions()
    $g.CreateSolid = $true
    $g.DrawFillets = $true
    $g.DrawGearTeeth = $true
    $g.IncludeBearingCage = $true
    $g.IncludeBearingElements = $true
    $g.IncludeBearingInnerRace = $true
    $g.IncludeBearingOuterRace = $true
    $g.IncludePlanetaryDuplicates = $true
    $g.IncludeVirtualComponents = ($part.GetType().Name -eq 'MassDisc')
    $g
}

function PartData($part) {
    $meta = [ordered]@{
        id=$part.FullNameWithoutRootName; name=$part.EditableName; type=$part.GetType().Name
        position=@(Vector $part.Position); x=@(Vector $part.XAxisVector)
        y=@(Vector $part.YAxisVector); z=@(Vector $part.ZAxisVector)
    }
    if ($meta.type -eq 'Shaft') {
        $meta.kind='shaft'
        $meta.length=$part.Length
        $meta.material=$part.ActiveDefinition.Material.SelectedItemName
        $meta.sections=@(foreach($s in $part.ActiveDefinition.DesignShaftSections) {
            [ordered]@{start=$s.Left.Offset;end=$s.Right.Offset;odStart=$s.Left.OuterDiameter;odEnd=$s.Right.OuterDiameter;idStart=$s.Left.InnerDiameter;idEnd=$s.Right.InnerDiameter}
        })
    } elseif ($meta.type -eq 'Bearing') {
        $meta.kind='bearing'
        $detail=$part.Detail
        if($detail){$meta.designation=$detail.Designation;$meta.bore=$detail.Bore;$meta.outer=$detail.OuterDiameter;$meta.width=$detail.Width}
        if($detail){
            $meta.catalogue=[string]$detail.Catalogue
            $meta.bearingType=$detail.GetType().Name
            $meta.elementDiameter=NativeNumber $detail 'ElementDiameter'
            $meta.dynamicRating=NativeNumber $detail 'BasicDynamicLoadRating'
            $meta.ratingSource=[string]$detail.BasicDynamicLoadRatingSource
        }
        $meta.orientation=[string]$part.Orientation
        if($part.InnerConnection){$meta.shaft=$part.InnerConnection.OtherOwner($part).FullNameWithoutRootName}
        if($part.OuterConnection){$meta.housing=$part.OuterConnection.OtherOwner($part).FullNameWithoutRootName}
    } elseif ($meta.type -eq 'MassDisc') {
        $meta.kind='disc'
        $meta.bore=$part.InnerDiameter; $meta.outer=$part.OuterDiameter; $meta.width=$part.Width
        $meta.comment=$part.Comment
        if($part.InnerComponent){$meta.shaft=$part.InnerComponent.FullNameWithoutRootName}
    } else {
        $meta.kind='gear'
        $meta.teeth=$part.NumberOfTeeth
        $meta.width=$part.FaceWidth
        $meta.modulus=$part.ActiveGearDesign.NormalModule
        $meta.pair=$part.GearSet.FullNameWithoutRootName
        if($part.GetType().Name -eq 'CylindricalGear'){$meta.toothing=[string]$part.CylindricalGearDesign.InternalExternal}
        $meta.hand=[string]$part.ActiveGearDesign.Hand
        $meta.helix=$part.ActiveGearDesign.HelixAngle
        $meta.pressure=$part.ActiveGearDesign.BothFlanks.NormalPressureAngle
        $meta.shaft=$part.InnerComponent.FullNameWithoutRootName
    }
    $meta
}
function ExportPart($item,$meta,$index) {
    $stl=(MeshOptions $item).ToSTLCode()
    if (!$stl -or $stl.IndexOf('vertex ',[StringComparison]::Ordinal) -lt 0) { throw 'No geometry in native STL' }
    $meta.file=([string]$index)+'.stl'
    [IO.File]::WriteAllText((Join-Path $env:GEARBOT_PREVIEW_TEMP $meta.file),$stl)
    $meta
}

try {
    $version = Initialize-Masta @('MC101')
    $design = New-Object SMT.MastaAPI.SystemModel.Design ($env:GEARBOT_PREVIEW_MODEL)
    try {
        $root=$design.RootAssembly
        $method=$root.GetType().GetMethods() | Where-Object { $_.Name -eq 'AllParts' -and $_.IsGenericMethodDefinition } | Select-Object -First 1
        $parts=@($method.MakeGenericMethod([SMT.MastaAPI.SystemModel.PartModel.Part]).Invoke($root,@()))
        $individual=@('Shaft','Bearing','CylindricalGear','MassDisc')
        $containers=@('RootAssembly','CylindricalGearSet','PowerLoad','Datum')
        $unknown=@($parts|Where-Object { $_.GetType().Name -notin ($individual+$containers) })
        $records=@()
        $wholeReason=($unknown|ForEach-Object {$_.GetType().Name}) -join ', '
        if (!$unknown.Count) {
            try {
                foreach($p in $parts) {
                    if($p.GetType().Name -in $individual){
                        $records+=ExportPart $p (PartData $p) $records.Count
                    }
                }
            } catch { $wholeReason=$_.Exception.Message; $records=@() }
        }
        if(!$records.Count){
            # For other topologies keep MASTA's assembled geometry and placement.
            $meta=[ordered]@{id='assembly';name=$root.EditableName;kind='assembly';type='Assembly';position=@(0,0,0);x=@(1,0,0);y=@(0,1,0);z=@(0,0,1)}
            $records=@(ExportPart $root $meta 0)
        }
        $pairs=@(foreach($set in $parts){
            if ($set.GetType().Name -ne 'CylindricalGearSet') {continue}
            $gears=@($set.CylindricalGears|ForEach-Object {$_.FullNameWithoutRootName})
            $distances=@($set.CylindricalMeshes|ForEach-Object {$_.CentreDistance})
            [ordered]@{id=$set.FullNameWithoutRootName;name=$set.EditableName;gears=$gears;distances=$distances}
        })
        $manifest=[ordered]@{api=$version;parts=$records;wholeReason=$wholeReason;pairs=$pairs}
        [IO.File]::WriteAllText((Join-Path $env:GEARBOT_PREVIEW_TEMP 'parts.json'),($manifest|ConvertTo-Json -Depth 8 -Compress))
    } finally { $design.Dispose() }
    @{ok=$true}|ConvertTo-Json -Compress
} catch { @{error=$_.Exception.Message}|ConvertTo-Json -Compress }
