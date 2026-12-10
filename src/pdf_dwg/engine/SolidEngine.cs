using System;
using System.Collections.Generic;
using System.Globalization;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices.Core;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.Runtime;

public partial class ParametricEngine
{
    private static void FrameSolid(Database target, Transaction t, Extents3d bounds)
    {
        var viewports = (ViewportTable)t.GetObject(target.ViewportTableId, OpenMode.ForRead);
        var view = (ViewportTableRecord)t.GetObject(viewports["*Active"], OpenMode.ForWrite);
        var diagonal = bounds.MaxPoint - bounds.MinPoint;
        view.Target = bounds.MinPoint + diagonal * 0.5;
        view.ViewDirection = new Vector3d(1,-1,1);
        view.CenterPoint = Point2d.Origin;
        view.Height = Math.Max(1,diagonal.Length*1.08);
        view.Width = view.Height * 1.35;
    }

    [CommandMethod("GEARBOTCHECKSOLID")]
    public void CheckSolid()
    {
        Database source = HostApplicationServices.WorkingDatabase;
        var editor = Application.DocumentManager.MdiActiveDocument.Editor;
        using (var t = source.TransactionManager.StartTransaction())
        {
            var blocks = (BlockTable)t.GetObject(source.BlockTableId, OpenMode.ForRead);
            var model = (BlockTableRecord)t.GetObject(blocks[BlockTableRecord.ModelSpace], OpenMode.ForRead);
            foreach (ObjectId id in model)
            {
                var solid = t.GetObject(id, OpenMode.ForRead) as Solid3d;
                if (solid == null) continue;
                var bounds = solid.GeometricExtents;
                editor.WriteMessage(string.Format(CultureInfo.InvariantCulture,
                    "\nGBSOLID {0} {1:R} {2:R} {3:R} {4:R} {5:R} {6:R} {7:R}\n",
                    (int)source.Insunits,solid.MassProperties.Volume,
                    bounds.MinPoint.X,bounds.MinPoint.Y,bounds.MinPoint.Z,
                    bounds.MaxPoint.X,bounds.MaxPoint.Y,bounds.MaxPoint.Z));
            }
        }
    }

    private static Solid3d ExtrudeProfile(Database src, Transaction t, string handle, double ox, double oy, double scale, double height)
    {
        var id = src.GetObjectId(false, new Handle(Convert.ToInt64(handle,16)), 0);
        var profile = t.GetObject(id,OpenMode.ForRead) as Curve;
        if (profile == null || !profile.Closed || !(profile is Polyline || profile is Circle))
            throw new InvalidOperationException("Extrusion requires a closed polyline or circle");
        using (var curve = (Curve)profile.Clone())
        {
            curve.TransformBy(Matrix3d.Displacement(new Vector3d(-ox,-oy,0)));
            curve.TransformBy(Matrix3d.Scaling(1.0/scale,Point3d.Origin));
            var curves = new DBObjectCollection();
            curves.Add(curve);
            var regions = Region.CreateFromCurves(curves);
            try
            {
                if (regions.Count != 1) throw new InvalidOperationException("Profile is not one planar region");
                var solid = new Solid3d();
                try { solid.CreateExtrudedSolid((Region)regions[0], new Vector3d(0,0,height), new SweepOptions()); }
                catch { solid.Dispose(); throw; }
                return solid;
            }
            finally { foreach (DBObject region in regions) region.Dispose(); }
        }
    }

    private static void BuildExtrusion(Database src, Transaction t, JsonElement recipe, double ox, double oy, double scale, string path)
    {
        double height = recipe.GetProperty("height").GetDouble();
        using (var target = new Database(true,true))
        {
            HostApplicationServices.WorkingDatabase = target;
            try
            {
                target.Insunits = UnitsValue.Millimeters;
                using (var body = ExtrudeProfile(src,t,recipe.GetProperty("extrude_handle").GetString(),ox,oy,scale,height))
                {
                    foreach (var hole in recipe.GetProperty("cutout_handles").EnumerateArray())
                    using (var cutter = ExtrudeProfile(src,t,hole.GetString(),ox,oy,scale,height))
                    {
                        double expected = body.MassProperties.Volume - cutter.MassProperties.Volume;
                        body.BooleanOperation(BooleanOperationType.BoolSubtract,cutter);
                        if (expected <= 0 || Math.Abs(body.MassProperties.Volume-expected) > Math.Max(1e-6,Math.Abs(expected)*1e-8))
                            throw new InvalidOperationException("Cutout is not fully inside the remaining profile");
                    }
                    using (var write = target.TransactionManager.StartTransaction())
                    {
                        var blocks = (BlockTable)write.GetObject(target.BlockTableId,OpenMode.ForRead);
                        var model = (BlockTableRecord)write.GetObject(blocks[BlockTableRecord.ModelSpace],OpenMode.ForWrite);
                        model.AppendEntity(body);
                        write.AddNewlyCreatedDBObject(body,true);
                        FrameSolid(target,write,body.GeometricExtents);
                        write.Commit();
                    }
                    target.SaveAs(path,DwgVersion.Current);
                    Application.DocumentManager.MdiActiveDocument.Editor.WriteMessage(
                        string.Format(CultureInfo.InvariantCulture,"\nBUILD3D_OK extrude vol_final={0:R}\n",body.MassProperties.Volume));
                }
            }
            finally { HostApplicationServices.WorkingDatabase = src; }
        }
    }
    private static Polyline BuildCleanPartPolyline(List<Point2d> rawPts)
    {
        List<Point2d> clean = new List<Point2d>();
        for (int i = 0; i < rawPts.Count; i++)
        {
            Point2d p = rawPts[i];
            double y = (Math.Abs(p.Y) < 1e-4) ? 0.0 : p.Y;
            Point2d cp = new Point2d(p.X, y);
            if (clean.Count == 0 || clean[clean.Count - 1].GetDistanceTo(cp) > 1e-3)
            {
                clean.Add(cp);
            }
        }
        if (clean.Count > 2 && clean[0].GetDistanceTo(clean[clean.Count - 1]) <= 1e-3)
        {
            clean.RemoveAt(clean.Count - 1);
        }
        Polyline pl = new Polyline();
        for (int i = 0; i < clean.Count; i++)
        {
            pl.AddVertexAt(i, clean[i], 0.0, 0.0, 0.0);
        }
        pl.Closed = true;
        return pl;
    }

    private static double Inv(double alpha)
    {
        return Math.Tan(alpha) - alpha;
    }

    private static List<Point2d> ComputeInvoluteStar2D(
        int z, double rp, double rb, double rRoot, double rTip, double wPitch, double rExtend = 0.0)
    {
        double alphaP = Math.Acos(Math.Min(0.9999, rb / rp));
        double halfAng = (wPitch / (2.0 * rp)) + Inv(alphaP);
        double pitchAng = 2.0 * Math.PI / z;
        int nFlank = 4;
        double rStart = Math.Max(rb, rRoot);
        double maxInv = halfAng - 1e-3;
        double minInv = halfAng - (pitchAng * 0.5 - 1e-3);
        double aRoot = Math.Acos(Math.Min(0.9999, rb / rStart));
        double invRoot = Math.Max(minInv, Math.Min(maxInv, Inv(aRoot)));
        List<Point2d> pts = new List<Point2d>();

        for (int k = 0; k < z; k++)
        {
            double thC = k * pitchAng;
            double thRightRoot = thC - halfAng + invRoot;
            if (rRoot < rb - 1e-3)
            {
                pts.Add(new Point2d(rRoot * Math.Cos(thRightRoot), rRoot * Math.Sin(thRightRoot)));
            }
            double thRightTip = thRightRoot;
            for (int i = 0; i <= nFlank; i++)
            {
                double r = rStart + (rTip - rStart) * i / nFlank;
                double a = Math.Acos(Math.Min(0.9999, rb / r));
                double invA = Math.Max(minInv, Math.Min(maxInv, Inv(a)));
                double th = thC - halfAng + invA;
                thRightTip = th;
                pts.Add(new Point2d(r * Math.Cos(th), r * Math.Sin(th)));
            }
            // Safe radial overcut beyond true rTip (never lets steep 37.5°/45° involutes self-intersect!)
            if (rExtend > 1e-3)
            {
                double rExt = rTip + rExtend;
                double thLeftTip = thC + halfAng - Math.Max(minInv, Math.Min(maxInv, Inv(Math.Acos(Math.Min(0.9999, rb / rTip)))));
                pts.Add(new Point2d(rExt * Math.Cos(thRightTip), rExt * Math.Sin(thRightTip)));
                pts.Add(new Point2d(rExt * Math.Cos(thLeftTip), rExt * Math.Sin(thLeftTip)));
            }
            for (int i = nFlank; i >= 0; i--)
            {
                double r = rStart + (rTip - rStart) * i / nFlank;
                double a = Math.Acos(Math.Min(0.9999, rb / r));
                double invA = Math.Max(minInv, Math.Min(maxInv, Inv(a)));
                double th = thC + halfAng - invA;
                pts.Add(new Point2d(r * Math.Cos(th), r * Math.Sin(th)));
            }
            if (rRoot < rb - 1e-3)
            {
                double thLeftRoot = thC + halfAng - invRoot;
                pts.Add(new Point2d(rRoot * Math.Cos(thLeftRoot), rRoot * Math.Sin(thLeftRoot)));
            }
        }
        return pts;
    }

    private static Solid3d BuildSweptInvoluteSolid(Database targetDb, List<Point2d> pts2d, double xStart, double xEnd, double helixLeadMm)
    {
        Polyline pl = new Polyline();
        for (int i = 0; i < pts2d.Count; i++)
        {
            pl.AddVertexAt(i, pts2d[i], 0.0, 0.0, 0.0);
        }
        pl.Closed = true;
        Matrix3d toYZ = Matrix3d.AlignCoordinateSystem(
            Point3d.Origin, Vector3d.XAxis, Vector3d.YAxis, Vector3d.ZAxis,
            new Point3d(xStart, 0.0, 0.0), Vector3d.YAxis, Vector3d.ZAxis, Vector3d.XAxis);
        pl.TransformBy(toYZ);

        DBObjectCollection curves = new DBObjectCollection();
        curves.Add(pl);
        DBObjectCollection regs = Region.CreateFromCurves(curves);
        Region reg = (Region)regs[0];

        double len = xEnd - xStart;
        Solid3d sol = new Solid3d();
        sol.SetDatabaseDefaults(targetDb);

        if (Math.Abs(helixLeadMm) > 1e-3)
        {
            Line path = new Line(new Point3d(xStart, 0.0, 0.0), new Point3d(xEnd, 0.0, 0.0));
            SweepOptionsBuilder sob = new SweepOptionsBuilder();
            sob.TwistAngle = (len / helixLeadMm) * 2.0 * Math.PI;
            sob.Align = SweepOptionsAlignOption.NoAlignment;
            sol.CreateSweptSolid(reg, path, sob.ToSweepOptions());
            path.Dispose();
        }
        else
        {
            sol.Extrude(reg, len, 0.0);
        }

        reg.Dispose();
        pl.Dispose();
        return sol;
    }

    private static Solid3d BuildAxisCylinder(Database targetDb, double radius, double xStart, double xEnd)
    {
        double len = xEnd - xStart;
        Solid3d c = new Solid3d();
        c.SetDatabaseDefaults(targetDb);
        c.CreateFrustum(len, radius, radius, radius);
        c.TransformBy(Matrix3d.Rotation(Math.PI / 2.0, Vector3d.YAxis, Point3d.Origin));
        c.TransformBy(Matrix3d.Displacement(new Vector3d((xStart + xEnd) / 2.0, 0.0, 0.0)));
        return c;
    }

    private static double ResolveMetaNum(JsonElement el, string valKey, string varKey, Dictionary<string, double> liveVars, double fallback)
    {
        JsonElement tmp;
        if (el.TryGetProperty(varKey, out tmp) && tmp.ValueKind == JsonValueKind.String)
        {
            string vn = tmp.GetString();
            if (!string.IsNullOrEmpty(vn) && liveVars.ContainsKey(vn)) return liveVars[vn];
        }
        if (el.TryGetProperty(valKey, out tmp) && tmp.ValueKind == JsonValueKind.Number)
        {
            return tmp.GetDouble();
        }
        return fallback;
    }

    private static Matrix3d AlignZAxisToDirection(Vector3d targetDir)
    {
        Vector3d z = targetDir.GetNormal();
        Vector3d refVec = (Math.Abs(z.DotProduct(Vector3d.XAxis)) < 0.9) ? Vector3d.XAxis : Vector3d.YAxis;
        Vector3d x = refVec.CrossProduct(z).GetNormal();
        Vector3d y = z.CrossProduct(x).GetNormal();
        return Matrix3d.AlignCoordinateSystem(
            Point3d.Origin, Vector3d.XAxis, Vector3d.YAxis, Vector3d.ZAxis,
            Point3d.Origin, x, y, z);
    }

    [CommandMethod("BUILD3D")]
    public void RunBuild3D()
    {
        var ed = Application.DocumentManager.MdiActiveDocument.Editor;
        Database srcDb = HostApplicationServices.WorkingDatabase;
        string outDwgPath = Environment.GetEnvironmentVariable("BUILD3D_OUT_DWG");
        if (string.IsNullOrEmpty(outDwgPath)) throw new InvalidOperationException("Missing BUILD3D_OUT_DWG");

        try
        {
            AssocManager.EvaluateTopLevelNetwork(srcDb, null, 0);

            string metaJson = null;
            Dictionary<string, double> liveVars = null;
            List<List<Point2d>> revolveLoops = new List<List<Point2d>>();
            List<Tuple<string, Point3d, Point3d, double>> drills3d = new List<Tuple<string, Point3d, Point3d, double>>();
            List<Dictionary<string, object>> toothedSpecs = new List<Dictionary<string, object>>();
            List<Dictionary<string, object>> grooveSpecs = new List<Dictionary<string, object>>();
            List<Dictionary<string, object>> chamferSpecs = new List<Dictionary<string, object>>();
            double densityKgM3 = 7800.0;
            double targetMassKg = -1.0;

            using (Transaction t = srcDb.TransactionManager.StartTransaction())
            {
                metaJson = ReadMetadataJson(srcDb, t);
                if (string.IsNullOrEmpty(metaJson))
                {
                    ed.WriteMessage("\nBUILD3D_ERROR: PDF2PARAM_METADATA not found in DWG\n");
                    return;
                }
                liveVars = ReadLiveAssocVariables(srcDb, t);

                using (JsonDocument jdoc = JsonDocument.Parse(metaJson))
                {
                    JsonElement root = jdoc.RootElement;
                    JsonElement p3d;
                    if (!root.TryGetProperty("part_3d", out p3d))
                    {
                        ed.WriteMessage("\nBUILD3D_ERROR: part_3d section missing in metadata\n");
                        return;
                    }

                    string secViewName = p3d.GetProperty("section_view").GetString();
                    JsonElement viewEl = root.GetProperty("views").GetProperty(secViewName);
                    double ox = viewEl.GetProperty("ox").GetDouble();
                    double oy = viewEl.GetProperty("oy").GetDouble();
                    double sc = viewEl.GetProperty("scale").GetDouble();

                    JsonElement tmp;
                    if (p3d.TryGetProperty("extrude_handle", out tmp))
                    {
                        BuildExtrusion(srcDb,t,p3d,ox,oy,sc,outDwgPath);
                        return;
                    }
                    if (p3d.TryGetProperty("density_kg_m3", out tmp)) densityKgM3 = tmp.GetDouble();
                    if (p3d.TryGetProperty("target_mass_kg", out tmp)) targetMassKg = tmp.GetDouble();

                    // 1. Read LIVE 2D section polyline vertices directly from AutoCAD modelspace!
                    foreach (JsonElement hEl in p3d.GetProperty("revolve_handles").EnumerateArray())
                    {
                        long hval = Convert.ToInt64(hEl.GetString(), 16);
                        ObjectId oid = srcDb.GetObjectId(false, new Handle(hval), 0);
                        Polyline pl = t.GetObject(oid, OpenMode.ForRead) as Polyline;
                        if (pl == null || !pl.Closed) throw new InvalidOperationException("Open or missing revolution profile");
                        List<Point2d> pts = new List<Point2d>();
                        for (int i = 0; i < pl.NumberOfVertices; i++)
                        {
                            Point2d sp = pl.GetPoint2dAt(i);
                            double z = (sp.X - ox) / sc;
                            double r = (sp.Y - oy) / sc;
                            pts.Add(new Point2d(z, r));
                        }
                        revolveLoops.Add(pts);
                    }

                    // 2. Read LIVE 2D oil-hole centerlines + End View azimuths -> 3D cylinder axes!
                    JsonElement drillsEl;
                    if (p3d.TryGetProperty("drills", out drillsEl))
                    {
                        foreach (JsonElement dEl in drillsEl.EnumerateArray())
                        {
                            string dName = dEl.GetProperty("name").GetString();
                            string lineHandle = dEl.GetProperty("axis_line_handle").GetString();
                            string diaVar = dEl.GetProperty("dia_var").GetString();
                            double dia = liveVars.ContainsKey(diaVar) ? liveVars[diaVar] : dEl.GetProperty("dia_default").GetDouble();
                            int count = dEl.TryGetProperty("count", out tmp) ? tmp.GetInt32() : 1;
                            double azStartDeg = dEl.TryGetProperty("azimuth_deg", out tmp) ? tmp.GetDouble() : 0.0;
                            double extendMm = dEl.TryGetProperty("extend_mm", out tmp) ? tmp.GetDouble() : 8.0;

                            long lh = Convert.ToInt64(lineHandle, 16);
                            ObjectId loid = srcDb.GetObjectId(false, new Handle(lh), 0);
                            Line ln = t.GetObject(loid, OpenMode.ForRead) as Line;
                            if (ln == null) throw new InvalidOperationException("Missing drill axis");

                            double z1 = (ln.StartPoint.X - ox) / sc;
                            double r1 = Math.Abs((ln.StartPoint.Y - oy) / sc);
                            double z2 = (ln.EndPoint.X - ox) / sc;
                            double r2 = Math.Abs((ln.EndPoint.Y - oy) / sc);

                            for (int k = 0; k < count; k++)
                            {
                                double azRad = (azStartDeg + (360.0 * k / count)) * Math.PI / 180.0;
                                Point3d p1 = new Point3d(z1, r1 * Math.Cos(azRad), r1 * Math.Sin(azRad));
                                Point3d p2 = new Point3d(z2, r2 * Math.Cos(azRad), r2 * Math.Sin(azRad));
                                Vector3d dir = (p2 - p1).GetNormal();
                                drills3d.Add(new Tuple<string, Point3d, Point3d, double>(
                                    dName + "_" + k.ToString(CultureInfo.InvariantCulture),
                                    p1 - dir * extendMm,
                                    p2 + dir * extendMm,
                                    dia));
                            }
                        }
                    }

                    // 2b. Read 3D toothed features (internal splines + external helical/spur gears)
                    JsonElement tfEl;
                    if (p3d.TryGetProperty("toothed_features", out tfEl))
                    {
                        foreach (JsonElement tItem in tfEl.EnumerateArray())
                        {
                            Dictionary<string, object> d = new Dictionary<string, object>();
                            d["name"] = tItem.GetProperty("name").GetString();
                            d["kind"] = tItem.GetProperty("kind").GetString();
                            d["z_teeth"] = tItem.GetProperty("z_teeth").GetInt32();
                            d["pitch_dia"] = tItem.GetProperty("pitch_dia").GetDouble();
                            d["base_dia"] = tItem.GetProperty("base_dia").GetDouble();
                            d["major_dia"] = ResolveMetaNum(tItem, "major_dia", "major_dia_var", liveVars, 0.0);
                            d["minor_dia"] = ResolveMetaNum(tItem, "minor_dia", "minor_dia_var", liveVars, 0.0);
                            d["w_pitch"] = tItem.GetProperty("w_pitch").GetDouble();
                            d["x_start"] = ResolveMetaNum(tItem, "x_start", "x_start_var", liveVars, 0.0);
                            d["x_end"] = ResolveMetaNum(tItem, "x_end", "x_end_var", liveVars, 0.0);
                            d["helix_lead_mm"] = tItem.TryGetProperty("helix_lead_mm", out tmp) ? tmp.GetDouble() : 0.0;
                            toothedSpecs.Add(d);
                        }
                    }

                    // 2c. Read 3D circumferential grooves linked directly to live 2D Detail View polylines (e.g. View D!)
                    JsonElement rgEl;
                    if (p3d.TryGetProperty("revolve_grooves", out rgEl))
                    {
                        foreach (JsonElement gItem in rgEl.EnumerateArray())
                        {
                            Dictionary<string, object> gd = new Dictionary<string, object>();
                            gd["name"] = gItem.GetProperty("name").GetString();
                            string dvName = gItem.GetProperty("detail_view").GetString();
                            JsonElement dvEl = root.GetProperty("views").GetProperty(dvName);
                            double dvOx = dvEl.GetProperty("ox").GetDouble();
                            double dvOy = dvEl.GetProperty("oy").GetDouble();
                            double dvSc = dvEl.GetProperty("scale").GetDouble();

                            string profHandle = gItem.GetProperty("profile_handle").GetString();
                            long ph = Convert.ToInt64(profHandle, 16);
                            ObjectId poid = srcDb.GetObjectId(false, new Handle(ph), 0);
                            Polyline ppl = t.GetObject(poid, OpenMode.ForRead) as Polyline;
                            List<Point2d> dpts = new List<Point2d>();
                            if (ppl != null)
                            {
                                for (int i = 0; i < ppl.NumberOfVertices; i++)
                                {
                                    Point2d sp = ppl.GetPoint2dAt(i);
                                    dpts.Add(new Point2d((sp.X - dvOx) / dvSc, (sp.Y - dvOy) / dvSc));
                                }
                            }
                            gd["pts"] = dpts;
                            double rSurf = ResolveMetaNum(gItem, "r_surface", "r_surface_var", liveVars, 0.0);
                            double rScale = gItem.TryGetProperty("r_surface_scale", out tmp) ? tmp.GetDouble() : 1.0;
                            gd["r_surface"] = rSurf * rScale;
                            gd["side"] = gItem.TryGetProperty("side", out tmp) ? tmp.GetString() : "outer";
                            List<double> xpos = new List<double>();
                            foreach (JsonElement xp in gItem.GetProperty("x_positions").EnumerateArray())
                            {
                                xpos.Add(xp.GetDouble());
                            }
                            gd["x_positions"] = xpos;
                            grooveSpecs.Add(gd);
                        }
                    }

                    // 2d. Read 3D end chamfers (helical_tooth_acute_chamfer like View F, or conical_end_chamfer!)
                    JsonElement ecEl;
                    if (p3d.TryGetProperty("end_chamfers", out ecEl))
                    {
                        foreach (JsonElement cItem in ecEl.EnumerateArray())
                        {
                            Dictionary<string, object> cd = new Dictionary<string, object>();
                            cd["name"] = cItem.GetProperty("name").GetString();
                            cd["kind"] = cItem.GetProperty("kind").GetString();
                            cd["depth"] = ResolveMetaNum(cItem, "depth", "depth_var", liveVars, 0.9);
                            cd["angle_deg"] = cItem.TryGetProperty("angle_deg", out tmp) ? tmp.GetDouble() : 30.0;
                            cd["x_start"] = ResolveMetaNum(cItem, "x_start", "x_start_var", liveVars, 0.0);
                            cd["x_end"] = ResolveMetaNum(cItem, "x_end", "x_end_var", liveVars, 0.0);
                            cd["z_teeth"] = cItem.TryGetProperty("z_teeth", out tmp) ? tmp.GetInt32() : 0;
                            cd["pitch_dia"] = cItem.TryGetProperty("pitch_dia", out tmp) ? tmp.GetDouble() : 0.0;
                            cd["major_dia"] = ResolveMetaNum(cItem, "major_dia", "major_dia_var", liveVars, 0.0);
                            cd["minor_dia"] = ResolveMetaNum(cItem, "minor_dia", "minor_dia_var", liveVars, 0.0);
                            cd["w_pitch"] = cItem.TryGetProperty("w_pitch", out tmp) ? tmp.GetDouble() : 0.0;
                            cd["helix_lead_mm"] = cItem.TryGetProperty("helix_lead_mm", out tmp) ? tmp.GetDouble() : 0.0;
                            cd["sweep_x0"] = cItem.TryGetProperty("sweep_x0", out tmp) ? tmp.GetDouble() : 0.0;
                            cd["both_ends"] = cItem.TryGetProperty("both_ends", out tmp) ? tmp.GetBoolean() : true;
                            chamferSpecs.Add(cd);
                        }
                    }
                }
                t.Commit();
            }

            if (revolveLoops.Count == 0)
            {
                ed.WriteMessage("\nBUILD3D_ERROR: No revolve loops found!\n");
                return;
            }

            // 3. Revolve every live 2D loop into native ACIS Solid3d and unite
            // Switch WorkingDatabase to a fresh target outDb so all Solid3d/Line/Xrecord entities belong cleanly to outDb!
            using (Database outDb = new Database(true, true))
            {
                HostApplicationServices.WorkingDatabase = outDb;
                try
                {
                    outDb.Insunits = UnitsValue.Millimeters;

                    Solid3d mainSolid = null;
                    for (int i = 0; i < revolveLoops.Count; i++)
                    {
                        Polyline pl = BuildCleanPartPolyline(revolveLoops[i]);
                        DBObjectCollection curves = new DBObjectCollection();
                        curves.Add(pl);
                        DBObjectCollection regs = Region.CreateFromCurves(curves);
                        if (regs.Count != 1)
                        {
                            throw new InvalidOperationException("Region.CreateFromCurves returned 0 regions for loop " + i);
                        }
                        Region reg = (Region)regs[0];
                        Solid3d piece = new Solid3d();
                        piece.SetDatabaseDefaults(outDb);
                        piece.CreateRevolvedSolid(reg, Point3d.Origin, Vector3d.XAxis, 2.0 * Math.PI, 0.0, new RevolveOptions());
                        if (mainSolid == null)
                        {
                            mainSolid = piece;
                        }
                        else
                        {
                            mainSolid.BooleanOperation(BooleanOperationType.BoolUnite, piece);
                            piece.Dispose();
                        }
                        reg.Dispose();
                        pl.Dispose();
                    }

                    double volBeforeDrills = mainSolid.MassProperties.Volume;

                    // 4. Boolean subtract all 3D inclined drills linked to 2D multi-view axes!
                    int drillsApplied = 0;
                    foreach (var dr in drills3d)
                    {
                        Point3d p1 = dr.Item2;
                        Point3d p2 = dr.Item3;
                        double radius = dr.Item4 / 2.0;
                        double len = p1.DistanceTo(p2);
                        Vector3d dir = (p2 - p1).GetNormal();
                        Point3d mid = new Point3d((p1.X + p2.X) / 2.0, (p1.Y + p2.Y) / 2.0, (p1.Z + p2.Z) / 2.0);

                        Solid3d cyl = new Solid3d();
                        cyl.SetDatabaseDefaults(outDb);
                        cyl.CreateFrustum(len, radius, radius, radius);
                        cyl.TransformBy(AlignZAxisToDirection(dir));
                        cyl.TransformBy(Matrix3d.Displacement(mid - Point3d.Origin));
                        mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, cyl);
                        cyl.Dispose();
                        drillsApplied++;
                    }

                    double volAfterDrills = mainSolid.MassProperties.Volume;

                    // 4b. Apply 3D toothed features (internal splines H/G + external 50T helical gear!)
                    int toothedApplied = 0;
                    foreach (var tf in toothedSpecs)
                    {
                        string kind = (string)tf["kind"];
                        int z = (int)tf["z_teeth"];
                        double rp = (double)tf["pitch_dia"] / 2.0;
                        double rb = (double)tf["base_dia"] / 2.0;
                        double rMaj = (double)tf["major_dia"] / 2.0;
                        double rMin = (double)tf["minor_dia"] / 2.0;
                        double wPitch = (double)tf["w_pitch"];
                        double x0 = (double)tf["x_start"];
                        double x1 = (double)tf["x_end"];
                        double lead = (double)tf["helix_lead_mm"];

                        if (kind == "external_subtract")
                        {
                            List<Point2d> star = ComputeInvoluteStar2D(z, rp, rb, rMin, rMaj, wPitch, 1.5);
                            Solid3d gearSol = BuildSweptInvoluteSolid(outDb, star, x0, x1, lead);
                            Solid3d mask = BuildAxisCylinder(outDb, rMaj + 4.0, x0, x1);
                            mask.BooleanOperation(BooleanOperationType.BoolSubtract, gearSol);
                            gearSol.Dispose();
                            mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, mask);
                            mask.Dispose();
                            toothedApplied++;
                        }
                        else if (kind == "internal_subtract")
                        {
                            List<Point2d> star = ComputeInvoluteStar2D(z, rp, rb, rMin - 1.5, rMaj, wPitch, 0.0);
                            Solid3d spaceSol = BuildSweptInvoluteSolid(outDb, star, x0, x1, lead);
                            mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, spaceSol);
                            spaceSol.Dispose();
                            toothedApplied++;
                        }
                        else if (kind == "internal_add")
                        {
                            // Fuse solid inner sleeve [rMin .. rMaj+0.6], then carve involute tooth spaces out to rMaj+0.05!
                            Solid3d sleeve = BuildAxisCylinder(outDb, rMaj + 0.6, x0, x1);
                            Solid3d bore = BuildAxisCylinder(outDb, rMin, x0 - 0.5, x1 + 0.5);
                            sleeve.BooleanOperation(BooleanOperationType.BoolSubtract, bore);
                            bore.Dispose();
                            mainSolid.BooleanOperation(BooleanOperationType.BoolUnite, sleeve);
                            sleeve.Dispose();

                            List<Point2d> star = ComputeInvoluteStar2D(z, rp, rb, rMin - 1.5, rMaj, wPitch, 0.05);
                            Solid3d spaceSol = BuildSweptInvoluteSolid(outDb, star, x0 - 0.5, x1 + 0.5, lead);
                            mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, spaceSol);
                            spaceSol.Dispose();
                            toothedApplied++;
                        }
                    }

                    double volAfterToothed = mainSolid.MassProperties.Volume;

                    // 4c. Apply 3D circumferential grooves from live 2D Detail Views (e.g. View D 2 PLACES!)
                    int groovesApplied = 0;
                    foreach (var gd in grooveSpecs)
                    {
                        List<Point2d> dpts = (List<Point2d>)gd["pts"];
                        if (dpts.Count < 3) throw new InvalidOperationException("Groove profile has fewer than three points");
                        double rSurf = (double)gd["r_surface"];
                        string side = (string)gd["side"];
                        List<double> xpos = (List<double>)gd["x_positions"];

                        // Keep strictly the recessed groove span (drop far flat runout wings if > 0.02mm shallow)
                        List<Point2d> core = new List<Point2d>();
                        for (int i = 0; i < dpts.Count; i++)
                        {
                            if (dpts[i].Y < -0.005 || (i > 0 && dpts[i - 1].Y < -0.005) || (i + 1 < dpts.Count && dpts[i + 1].Y < -0.005))
                            {
                                core.Add(dpts[i]);
                            }
                        }
                        if (core.Count < 3) core = dpts;

                        foreach (double gx in xpos)
                        {
                            Polyline gpl = new Polyline();
                            int gi = 0;
                            double rOut = (side == "inner") ? (rSurf - 1.5) : (rSurf + 1.5);
                            double signR = (side == "inner") ? -1.0 : 1.0;
                            gpl.AddVertexAt(gi++, new Point2d(gx + core[0].X, rOut), 0, 0, 0);
                            for (int i = 0; i < core.Count; i++)
                            {
                                gpl.AddVertexAt(gi++, new Point2d(gx + core[i].X, rSurf + signR * core[i].Y), 0, 0, 0);
                            }
                            gpl.AddVertexAt(gi++, new Point2d(gx + core[core.Count - 1].X, rOut), 0, 0, 0);
                            gpl.Closed = true;

                            DBObjectCollection gc = new DBObjectCollection();
                            gc.Add(gpl);
                            DBObjectCollection gregs = Region.CreateFromCurves(gc);
                            if (gregs.Count > 0)
                            {
                                Region greg = (Region)gregs[0];
                                Solid3d gsol = new Solid3d();
                                gsol.SetDatabaseDefaults(outDb);
                                gsol.CreateRevolvedSolid(greg, Point3d.Origin, Vector3d.XAxis, 2.0 * Math.PI, 0.0, new RevolveOptions());
                                mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, gsol);
                                gsol.Dispose();
                                greg.Dispose();
                                groovesApplied++;
                            }
                            gpl.Dispose();
                        }
                    }

                    double volAfterGrooves = mainSolid.MassProperties.Volume;

                    // 4d. Apply 3D end chamfers (View F helical tooth full-depth acute bevels + general conical chamfers!)
                    int chamfersApplied = 0;
                    foreach (var cd in chamferSpecs)
                    {
                        string kind = (string)cd["kind"];
                        double fDepth = (double)cd["depth"];
                        double fAngRad = (double)cd["angle_deg"] * Math.PI / 180.0;
                        double x0 = (double)cd["x_start"];
                        double x1 = (double)cd["x_end"];
                        bool bothEnds = (bool)cd["both_ends"];

                        if (kind == "helical_tooth_acute_chamfer")
                        {
                            int z = (int)cd["z_teeth"];
                            double rp = (double)cd["pitch_dia"] / 2.0;
                            double rOD = (double)cd["major_dia"] / 2.0;
                            double rRoot = (double)cd["minor_dia"] / 2.0;
                            double wPitch = (double)cd["w_pitch"];
                            double lead = (double)cd["helix_lead_mm"];
                            double sweepX0 = (double)cd["sweep_x0"];
                            double fTan = fDepth / Math.Tan(fAngRad);
                            double halfToothPitch = wPitch / (2.0 * rp);
                            double pitchAng = 2.0 * Math.PI / z;
                            double leadSign = (lead < 0.0) ? -1.0 : 1.0;

                            int endStart = 0;
                            int endCount = bothEnds ? 2 : 1;
                            for (int endIdx = endStart; endIdx < endCount; endIdx++)
                            {
                                bool isRight = (endIdx == 1);
                                double xFace = isRight ? x1 : x0;
                                double twistAtEnd = ((xFace - sweepX0) / lead) * 2.0 * Math.PI;
                                double sX = isRight ? -1.0 : 1.0;
                                double sT = (isRight ? 1.0 : -1.0) * leadSign;

                                for (int k = 0; k < z; k++)
                                {
                                    double thAcute = k * pitchAng + twistAtEnd + sT * halfToothPitch;
                                    Polyline wpl = new Polyline();
                                    double xOut = xFace - sX * 0.4;
                                    double xIn = xFace + sX * fDepth;
                                    double tOut = sT * 0.6;
                                    double tIn = -sT * fTan;
                                    wpl.AddVertexAt(0, new Point2d(xOut, tOut), 0, 0, 0);
                                    wpl.AddVertexAt(1, new Point2d(xIn, tOut), 0, 0, 0);
                                    wpl.AddVertexAt(2, new Point2d(xIn, 0.0), 0, 0, 0);
                                    wpl.AddVertexAt(3, new Point2d(xOut, tIn), 0, 0, 0);
                                    wpl.Closed = true;
                                    wpl.TransformBy(Matrix3d.AlignCoordinateSystem(
                                        Point3d.Origin, Vector3d.XAxis, Vector3d.YAxis, Vector3d.ZAxis,
                                        new Point3d(0.0, rRoot - 0.8, 0.0), Vector3d.XAxis, Vector3d.ZAxis, -Vector3d.YAxis));
                                    DBObjectCollection wc = new DBObjectCollection();
                                    wc.Add(wpl);
                                    Region wreg = (Region)Region.CreateFromCurves(wc)[0];
                                    Solid3d wedge = new Solid3d();
                                    wedge.SetDatabaseDefaults(outDb);
                                    wedge.Extrude(wreg, -(rOD - rRoot + 2.5), 0.0);
                                    wedge.TransformBy(Matrix3d.Rotation(thAcute, Vector3d.XAxis, Point3d.Origin));
                                    mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, wedge);
                                    wedge.Dispose();
                                    wreg.Dispose();
                                    wpl.Dispose();
                                }
                                chamfersApplied++;
                            }
                        }
                        else if (kind == "conical_end_chamfer")
                        {
                            double rOD = (double)cd["major_dia"] / 2.0;
                            double rDrop = fDepth * Math.Tan(fAngRad);
                            double[] ends = bothEnds ? new double[] { x0, x1 } : new double[] { x1 };
                            for (int ei = 0; ei < ends.Length; ei++)
                            {
                                bool isRight = (bothEnds ? ei == 1 : true);
                                double xf = ends[ei];
                                double sX = isRight ? -1.0 : 1.0;
                                Polyline cpl = new Polyline();
                                cpl.AddVertexAt(0, new Point2d(xf - sX * 0.5, rOD + 1.5), 0, 0, 0);
                                cpl.AddVertexAt(1, new Point2d(xf + sX * fDepth, rOD + 1.5), 0, 0, 0);
                                cpl.AddVertexAt(2, new Point2d(xf - sX * 0.5, rOD - rDrop), 0, 0, 0);
                                cpl.Closed = true;
                                DBObjectCollection cc = new DBObjectCollection();
                                cc.Add(cpl);
                                Region creg = (Region)Region.CreateFromCurves(cc)[0];
                                Solid3d csol = new Solid3d();
                                csol.SetDatabaseDefaults(outDb);
                                csol.CreateRevolvedSolid(creg, Point3d.Origin, Vector3d.XAxis, 2.0 * Math.PI, 0.0, new RevolveOptions());
                                mainSolid.BooleanOperation(BooleanOperationType.BoolSubtract, csol);
                                csol.Dispose();
                                creg.Dispose();
                                cpl.Dispose();
                                chamfersApplied++;
                            }
                        }
                    }

                    Solid3dMassProperties mp = mainSolid.MassProperties;
                    double volFinal = mp.Volume;
                    double massKg = volFinal * densityKgM3 * 1e-9;
                    Extents3d ext = mainSolid.GeometricExtents;

                    // 5. Save clean standalone 3D DWG (part at origin (0,0,0), X = shaft axis, ready for 3D CAD/CAE!)
                    if (!string.IsNullOrEmpty(outDwgPath))
                    {
                        using (Transaction ot = outDb.TransactionManager.StartTransaction())
                        {
                            BlockTable bt = (BlockTable)ot.GetObject(outDb.BlockTableId, OpenMode.ForRead);
                            BlockTableRecord oms = (BlockTableRecord)ot.GetObject(bt[BlockTableRecord.ModelSpace], OpenMode.ForWrite);
                            LayerTable lt = (LayerTable)ot.GetObject(outDb.LayerTableId, OpenMode.ForWrite);

                            LayerTableRecord l3d = new LayerTableRecord();
                            l3d.Name = "MODEL_3D";
                            l3d.Color = Color.FromColorIndex(ColorMethod.ByAci, 4);
                            lt.Add(l3d);
                            ot.AddNewlyCreatedDBObject(l3d, true);

                            oms.AppendEntity(mainSolid);
                            ot.AddNewlyCreatedDBObject(mainSolid, true);
                            mainSolid.Layer = "MODEL_3D";

                            FrameSolid(outDb,ot,ext);
                            ot.Commit();
                        }
                        outDb.SaveAs(outDwgPath, DwgVersion.Current);
                    }
                    else
                    {
                        mainSolid.Dispose();
                    }

                    ed.WriteMessage(string.Format(
                        CultureInfo.InvariantCulture,
                        "\nBUILD3D_OK loops={0} drills={1} toothed={2} grooves={3} chamfers={4} vol_before={5:F2} vol_final={6:F2} d_cut={7:F2} f_cut={8:F2} mass_kg={9:F4} bbox_x=[{10:F3},{11:F3}] bbox_y=[{12:F3},{13:F3}]\n",
                        revolveLoops.Count, drillsApplied, toothedApplied, groovesApplied, chamfersApplied,
                        volBeforeDrills, volFinal, (volAfterToothed - volAfterGrooves), (volAfterGrooves - volFinal),
                        massKg, ext.MinPoint.X, ext.MaxPoint.X, ext.MinPoint.Y, ext.MaxPoint.Y));
                }
                finally
                {
                    HostApplicationServices.WorkingDatabase = srcDb;
                }
            }
        }
        catch (System.Exception ex)
        {
            ed.WriteMessage("\nBUILD3D_ERROR: " + ex.ToString() + "\n");
        }
    }

}
