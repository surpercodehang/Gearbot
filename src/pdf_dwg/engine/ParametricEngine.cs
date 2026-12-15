using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices.Core;
using Autodesk.AutoCAD.Colors;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.Runtime;

public partial class ParametricEngine
{
    private Database db;
    private Transaction tr;
    private BlockTableRecord ms;
    private AssocNetwork net;
    private Assoc2dConstraintGroup grp;
    private Dictionary<string, ObjectId> userVars;
    private Dictionary<string, ObjectId> exprVars;
    private Dictionary<string, ConstrainedGeometry> anchors;
    private Dictionary<string, ConstrainedGeometry> edgeCache;
    private int helperCount;
    private int groupEdges;
    private string groupLastHandle;

    // All cross-entity dimensions share AssocVariables. Keep all vertices of a
    // polyline together, but solve independent entities in smaller groups.
    private void SelectGroup(string handle)
    {
        if (grp == null || (groupEdges >= 10 && groupLastHandle != handle))
        {
            FinishGroup();
            grp = new Assoc2dConstraintGroup(new Plane(Point3d.Origin, Vector3d.ZAxis));
            net.AddAction(Post(grp), true);
            grp.SetStatus(AssocStatus.SuppressedAssocStatus, false, false);
            anchors.Clear();
            edgeCache.Clear();
            groupEdges = 0;
        }
        groupEdges++;
        groupLastHandle = handle;
    }

    private void FinishGroup()
    {
        if (grp == null) return;
        grp.SetStatus(AssocStatus.IsUpToDateAssocStatus, false, false);
        grp.SetStatus(AssocStatus.ChangedDirectlyAssocStatus, true, false);
    }

    private const string META_DICT_KEY = "PDF2PARAM_METADATA";

    private string Fmt(double v)
    {
        return v.ToString("0.############", CultureInfo.InvariantCulture);
    }

    private ObjectId Post(DBObject obj)
    {
        ObjectId id = db.AddDBObject(obj);
        tr.AddNewlyCreatedDBObject(obj, true);
        return id;
    }

    private ObjectId AddEnt(Entity e)
    {
        ObjectId id = ms.AppendEntity(e);
        tr.AddNewlyCreatedDBObject(e, true);
        return id;
    }

    private ObjectId HandleId(string hex)
    {
        return db.GetObjectId(false, new Handle(Convert.ToInt64(hex, 16)), 0);
    }

    private ObjectId CreateVar(string name, double value, string expr, bool isConstant = false)
    {
        AssocVariable v = new AssocVariable();
        net.AddAction(Post(v), true);
        bool named = !string.IsNullOrEmpty(name);
        if (named) v.SetName(name, true);
        v.Value = new ResultBuffer(new TypedValue(40, value));
        string err = "";
        string ex = string.IsNullOrEmpty(expr) ? Fmt(value) : expr;
        // Anonymous coordinate helpers are never referenced by other variables, so skipping
        // cycle-graph traversal and symbol dependency lookup on pure constants is exact and fast.
        v.SetExpression(ex, "", named, named || !isConstant, ref err, !named);
        if (!string.IsNullOrEmpty(err))
        {
            throw new System.Exception("AssocVariable error on " + name + " (" + ex + "): " + err);
        }
        return v.ObjectId;
    }

    private ObjectId GetOrCreateExprVar(string expr, double value, bool isConstant = false)
    {
        if (userVars.ContainsKey(expr)) return userVars[expr];
        if (exprVars.ContainsKey(expr)) return exprVars[expr];
        // Distance constraints reference this variable by ObjectId. A name
        // would publish the solver's coordinate expression in PARAMETERS.
        helperCount++;
        ObjectId id = CreateVar(null, value, expr, isConstant);
        exprVars[expr] = id;
        return id;
    }

    private ObjectId MakeValDep(ObjectId varId)
    {
        AssocValueDependency dep = new AssocValueDependency();
        ObjectId id = Post(dep);
        dep.IsReadDependency = true;
        dep.AttachToObject(new CompoundObjectId(varId));
        return id;
    }

    private ConstrainedGeometry AddOrGetEdge(ObjectId entId, int edgeIndex1Based)
    {
        string key = entId.Handle.ToString() + ":" + edgeIndex1Based.ToString(CultureInfo.InvariantCulture);
        if (edgeCache.ContainsKey(key)) return edgeCache[key];
        FullSubentityPath path = new FullSubentityPath(
            new ObjectId[] { entId },
            new SubentityId(SubentityType.Edge, new IntPtr(edgeIndex1Based)));
        ConstrainedGeometry g = grp.AddConstrainedGeometry(path);
        edgeCache[key] = g;
        return g;
    }

    private ConstrainedGeometry ImplicitPt(ConstrainedGeometry geom, ImplicitPointType ptType)
    {
        AssocGeomDependency gdep = (AssocGeomDependency)tr.GetObject(geom.GeomDependencyId, OpenMode.ForRead);
        return grp.GetConstrainedGeometry(gdep, ptType, -1, true);
    }

    private void FixGeom(ConstrainedGeometry g)
    {
        try
        {
            grp.AddGeometricalConstraint(GeometricalConstraint.ConstraintType.Fix, new ConstrainedGeometry[] { g });
        }
        catch (Autodesk.AutoCAD.Runtime.Exception ex)
        {
            if (ex.Message != "eOverDefinedConstraint") throw;
        }
    }

    private ConstrainedGeometry GetAnchor(double ax, double ay)
    {
        string key = Fmt(ax) + "," + Fmt(ay);
        if (anchors.ContainsKey(key)) return anchors[key];
        EnsureLayer("Defpoints", 7);
        Line ln = new Line(new Point3d(ax, ay, 0.0), new Point3d(ax + 1.0, ay + 1.0, 0.0));
        ln.Layer = "Defpoints";
        ln.Visible = false;
        ObjectId lid = AddEnt(ln);
        ConstrainedGeometry g = AddOrGetEdge(lid, 1);
        FixGeom(g);
        ConstrainedGeometry pt = ImplicitPt(g, ImplicitPointType.StartImplicit);
        anchors[key] = pt;
        return pt;
    }

    private void EnsureLayer(string layerName, short colorIndex)
    {
        LayerTable lt = (LayerTable)tr.GetObject(db.LayerTableId, OpenMode.ForRead);
        if (!lt.Has(layerName))
        {
            lt.UpgradeOpen();
            LayerTableRecord ltr = new LayerTableRecord();
            ltr.Name = layerName;
            ltr.Color = Color.FromColorIndex(ColorMethod.ByAci, colorIndex);
            lt.Add(ltr);
            tr.AddNewlyCreatedDBObject(ltr, true);
        }
    }

    private void BindVertex(string handleHex, int edge0, int endpoint, double ax, double ay,
                            string fx, string fy, double vx, double vy)
    {
        ObjectId entId = HandleId(handleHex);
        ConstrainedGeometry edge = AddOrGetEdge(entId, edge0 + 1);
        ImplicitPointType ptype = (endpoint == 0) ? ImplicitPointType.StartImplicit : ImplicitPointType.EndImplicit;
        ConstrainedGeometry node = ImplicitPt(edge, ptype);
        Point3d p = ((ConstrainedPoint)node).Point;
        double errX = Math.Abs((p.X - ax) - vx);
        double errY = Math.Abs((p.Y - ay) - vy);
        if (errX > 0.05 || errY > 0.05)
        {
            throw new System.Exception(string.Format(
                CultureInfo.InvariantCulture,
                "Node mismatch handle={0} edge={1} ep={2}: actual=({3:F4},{4:F4}) expected=({5:F4},{6:F4})",
                handleHex, edge0, endpoint, p.X - ax, p.Y - ay, vx, vy));
        }

        if (string.IsNullOrEmpty(fx) && string.IsNullOrEmpty(fy))
        {
            FixGeom(node);
            return;
        }

        ConstrainedGeometry anc = GetAnchor(ax, ay);
        bool constX = string.IsNullOrEmpty(fx);
        bool constY = string.IsNullOrEmpty(fy);
        string exX = constX ? Fmt(vx) : fx;
        string exY = constY ? Fmt(vy) : fy;

        if (vx <= 0.001 || vy <= 0.001)
        {
            throw new System.Exception("Anchor must be strictly left and below every bound vertex: handle=" + handleHex);
        }

        ObjectId varX = GetOrCreateExprVar(exX, vx, constX);
        ObjectId varY = GetOrCreateExprVar(exY, vy, constY);

        try
        {
            grp.AddDistanceConstraint(
                anc, node,
                DistanceConstraint.DistanceDirectionType.FixedDirection,
                MakeValDep(varX), ObjectId.Null, Vector3d.XAxis, null);
        }
        catch (Autodesk.AutoCAD.Runtime.Exception ex)
        {
            if (ex.Message != "eOverDefinedConstraint") throw;
        }
        try
        {
            grp.AddDistanceConstraint(
                anc, node,
                DistanceConstraint.DistanceDirectionType.FixedDirection,
                MakeValDep(varY), ObjectId.Null, Vector3d.YAxis, null);
        }
        catch (Autodesk.AutoCAD.Runtime.Exception ex)
        {
            if (ex.Message != "eOverDefinedConstraint") throw;
        }
    }

    private void BindCircle(string handleHex, double ax, double ay,
                            string cxExpr, string cyExpr, double cxVal, double cyVal,
                            string diaExpr, double diaVal)
    {
        ObjectId cid = HandleId(handleHex);
        ConstrainedGeometry cg = AddOrGetEdge(cid, 1);
        ConstrainedGeometry center = ImplicitPt(cg, ImplicitPointType.CenterImplicit);

        if (string.IsNullOrEmpty(cxExpr) && string.IsNullOrEmpty(cyExpr))
        {
            FixGeom(center);
        }
        else
        {
            ConstrainedGeometry anc = GetAnchor(ax, ay);
            bool constX = string.IsNullOrEmpty(cxExpr);
            bool constY = string.IsNullOrEmpty(cyExpr);
            string exX = constX ? Fmt(cxVal) : cxExpr;
            string exY = constY ? Fmt(cyVal) : cyExpr;
            grp.AddDistanceConstraint(
                anc, center,
                DistanceConstraint.DistanceDirectionType.FixedDirection,
                MakeValDep(GetOrCreateExprVar(exX, cxVal, constX)), ObjectId.Null, Vector3d.XAxis, null);
            grp.AddDistanceConstraint(
                anc, center,
                DistanceConstraint.DistanceDirectionType.FixedDirection,
                MakeValDep(GetOrCreateExprVar(exY, cyVal, constY)), ObjectId.Null, Vector3d.YAxis, null);
        }

        ObjectId diaVar = GetOrCreateExprVar(diaExpr, diaVal);
        grp.AddRadiusDiameterConstraint(
            cg,
            RadiusDiameterConstraint.RadDiaConstrType.CircleDiameter,
            MakeValDep(diaVar),
            ObjectId.Null);
        // Ensure EvaluateTopLevelNetwork emits a geometry-modified event so any
        // imported ACAD_DIMASSOC on this circle synchronizes before tr2 recomputes blocks.
        Circle circle = (Circle)tr.GetObject(cid, OpenMode.ForWrite);
        circle.Radius += 1e-6;
    }

    // ==================== Metadata Dictionary Helpers ====================

    private static void WriteMetadataJson(Database targetDb, Transaction t, string jsonText)
    {
        DBDictionary nod = (DBDictionary)t.GetObject(targetDb.NamedObjectsDictionaryId, OpenMode.ForWrite);
        if (nod.Contains(META_DICT_KEY))
        {
            ObjectId oldId = nod.GetAt(META_DICT_KEY);
            DBObject oldObj = t.GetObject(oldId, OpenMode.ForWrite);
            oldObj.Erase();
            nod.Remove(META_DICT_KEY);
        }
        Xrecord xrec = new Xrecord();
        ResultBuffer rb = new ResultBuffer();
        // Compact single-line JSON avoids AutoCAD DXF ^M^J caret escaping
        string compact = jsonText.Replace("\r", "").Replace("\n", "");
        const int chunkSize = 200;
        for (int i = 0; i < compact.Length; i += chunkSize)
        {
            int len = Math.Min(chunkSize, compact.Length - i);
            rb.Add(new TypedValue((int)DxfCode.Text, compact.Substring(i, len)));
        }
        xrec.Data = rb;
        nod.SetAt(META_DICT_KEY, xrec);
        t.AddNewlyCreatedDBObject(xrec, true);
    }

    private static string ReadMetadataJson(Database sourceDb, Transaction t)
    {
        DBDictionary nod = (DBDictionary)t.GetObject(sourceDb.NamedObjectsDictionaryId, OpenMode.ForRead);
        if (!nod.Contains(META_DICT_KEY)) return null;
        Xrecord xrec = t.GetObject(nod.GetAt(META_DICT_KEY), OpenMode.ForRead) as Xrecord;
        if (xrec == null || xrec.Data == null) return null;
        StringBuilder sb = new StringBuilder();
        foreach (TypedValue tv in xrec.Data)
        {
            if (tv.Value != null) sb.Append(tv.Value.ToString());
        }
        return sb.ToString();
    }

    private static Dictionary<string, double> ReadLiveAssocVariables(Database sourceDb, Transaction t)
    {
        Dictionary<string, double> res = new Dictionary<string, double>(StringComparer.OrdinalIgnoreCase);
        BlockTableRecord curMs = (BlockTableRecord)t.GetObject(sourceDb.CurrentSpaceId, OpenMode.ForRead);
        ObjectId nid = AssocNetwork.GetInstanceFromObject(curMs.ObjectId, false, true, "");
        if (nid.IsNull) return res;
        AssocNetwork anet = t.GetObject(nid, OpenMode.ForRead) as AssocNetwork;
        if (anet == null) return res;
        foreach (ObjectId aid in anet.GetActions)
        {
            AssocVariable v = t.GetObject(aid, OpenMode.ForRead) as AssocVariable;
            if (v == null || string.IsNullOrEmpty(v.Name)) continue;
            ResultBuffer rb = v.Value;
            if (rb != null)
            {
                foreach (TypedValue tv in rb)
                {
                    if (tv.Value is double)
                    {
                        res[v.Name] = (double)tv.Value;
                        break;
                    }
                    if (tv.Value is int)
                    {
                        res[v.Name] = (double)(int)tv.Value;
                        break;
                    }
                }
            }
        }
        return res;
    }

    private static int ReadoutDigits(double value, int digits)
    {
        while (digits < 6 && Math.Abs(value - Math.Round(value, digits)) > .000005) digits++;
        return digits;
    }

    private static string ReadoutNumber(double value, int digits, string separator)
    {
        digits = ParameterDigits(value,digits);
        return value.ToString("F" + digits, CultureInfo.InvariantCulture).Replace(".", separator);
    }

    // User inputs carry up to eight decimal places. Do not infer their
    // precision from roundoff in the independently measured CAD geometry.
    private static int ParameterDigits(double value, int digits)
    {
        digits = Math.Max(0,Math.Min(8,digits));
        while (digits < 8 && Math.Abs(value-Math.Round(value,digits)) > 5e-9) digits++;
        return digits;
    }

    private static string NominalDeviationText(JsonElement style, double nominal, double upper, double lower, bool measured)
    {
        int digits = style.GetProperty("digits").GetInt32();
        int toleranceDigits = style.GetProperty("tolerance_digits").GetInt32();
        string separator = style.GetProperty("separator").GetString();
        JsonElement angularEl;
        string unit = style.TryGetProperty("angular", out angularEl) && angularEl.GetBoolean() ? "%%d" : "";
        JsonElement radialEl;
        string radial = style.TryGetProperty("radial", out radialEl) && radialEl.GetBoolean() ? "R" : "";
        string result = style.GetProperty("prefix").GetString() + radial
            + (measured ? "<>" : ReadoutNumber(nominal, digits, separator) + unit);
        if (upper > 0 && Math.Abs(upper + lower) < 0.0000001)
            return result + "%%p" + ReadoutNumber(upper, toleranceDigits, separator) + unit;
        string es = (upper >= 0 ? "+" : "") + ReadoutNumber(upper, toleranceDigits, separator) + unit;
        string ei = (lower >= 0 ? "+" : "") + ReadoutNumber(lower, toleranceDigits, separator) + unit;
        return result + "{\\H0.7x;\\S" + es + "^ " + ei + ";}";
    }

    private sealed class GuideMap
    {
        public Dictionary<string, string> Linear = new Dictionary<string, string>(StringComparer.OrdinalIgnoreCase);
        public Dictionary<string, string[]> Angular = new Dictionary<string, string[]>(StringComparer.OrdinalIgnoreCase);
    }

    private static GuideMap LoadGuideMap(JsonElement root)
    {
        var map = new GuideMap();
        JsonElement guidesEl;
        if (root.TryGetProperty("dim_guides", out guidesEl) && guidesEl.ValueKind == JsonValueKind.Object)
        {
            foreach (JsonProperty prop in guidesEl.EnumerateObject())
            {
                if (prop.Value.ValueKind == JsonValueKind.String)
                    map.Linear[prop.Name] = prop.Value.GetString();
            }
        }
        JsonElement angEl;
        if (root.TryGetProperty("dim_angular_guides", out angEl) && angEl.ValueKind == JsonValueKind.Object)
        {
            foreach (JsonProperty prop in angEl.EnumerateObject())
            {
                if (prop.Value.ValueKind == JsonValueKind.Array)
                {
                    var hs = new List<string>();
                    foreach (JsonElement h in prop.Value.EnumerateArray())
                        if (h.ValueKind == JsonValueKind.String) hs.Add(h.GetString());
                    if (hs.Count == 2) map.Angular[prop.Name] = hs.ToArray();
                }
            }
        }
        return map;
    }

    private static bool LineMatches(Line g, Point3d a, Point3d b)
    {
        return (g.StartPoint.DistanceTo(a) <= 1e-4 && g.EndPoint.DistanceTo(b) <= 1e-4)
            || (g.StartPoint.DistanceTo(b) <= 1e-4 && g.EndPoint.DistanceTo(a) <= 1e-4);
    }

    private static bool IsGuidePending(Database targetDb, Transaction t, Dimension dim, GuideMap guides)
    {
        if (guides == null || dim == null) return false;
        string handle = dim.Handle.ToString();
        var linear = dim as RotatedDimension;
        string gh;
        if (linear != null && guides.Linear.TryGetValue(handle, out gh))
        {
            ObjectId gid;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(gh, 16)), out gid) || gid.IsErased)
                return false;
            var guide = t.GetObject(gid, OpenMode.ForRead) as Line;
            if (guide == null) return false;
            return !LineMatches(guide, linear.XLine1Point, linear.XLine2Point);
        }
        var angular = dim as LineAngularDimension2;
        string[] ahs;
        if (angular != null && guides.Angular.TryGetValue(handle, out ahs) && ahs.Length == 2)
        {
            ObjectId g1Id, g2Id;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(ahs[0], 16)), out g1Id) || g1Id.IsErased)
                return false;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(ahs[1], 16)), out g2Id) || g2Id.IsErased)
                return false;
            var g1 = t.GetObject(g1Id, OpenMode.ForRead) as Line;
            var g2 = t.GetObject(g2Id, OpenMode.ForRead) as Line;
            if (g1 == null || g2 == null) return false;
            bool direct = LineMatches(g1, angular.XLine1Start, angular.XLine1End)
                && LineMatches(g2, angular.XLine2Start, angular.XLine2End);
            bool swapped = LineMatches(g1, angular.XLine2Start, angular.XLine2End)
                && LineMatches(g2, angular.XLine1Start, angular.XLine1End);
            return !(direct || swapped);
        }
        return false;
    }

    private static void SnapDimensionsToGuides(Database targetDb, Transaction t)
    {
        string metaJson = ReadMetadataJson(targetDb, t);
        if (string.IsNullOrEmpty(metaJson)) return;
        GuideMap guides;
        using (JsonDocument jdoc = JsonDocument.Parse(metaJson))
            guides = LoadGuideMap(jdoc.RootElement);
        foreach (var kv in guides.Linear)
        {
            ObjectId dimId, guideId;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(kv.Key, 16)), out dimId) || dimId.IsErased) continue;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(kv.Value, 16)), out guideId) || guideId.IsErased) continue;
            var linear = t.GetObject(dimId, OpenMode.ForRead) as RotatedDimension;
            var guide = t.GetObject(guideId, OpenMode.ForRead) as Line;
            if (linear == null || guide == null) continue;
            bool need1 = linear.XLine1Point.DistanceTo(guide.StartPoint) > 1e-12;
            bool need2 = linear.XLine2Point.DistanceTo(guide.EndPoint) > 1e-12;
            if (need1 || need2)
            {
                linear.UpgradeOpen();
                if (need1) linear.XLine1Point = guide.StartPoint;
                if (need2) linear.XLine2Point = guide.EndPoint;
            }
        }
        foreach (var kv in guides.Angular)
        {
            ObjectId dimId, g1Id, g2Id;
            if (kv.Value.Length != 2) continue;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(kv.Key, 16)), out dimId) || dimId.IsErased) continue;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(kv.Value[0], 16)), out g1Id) || g1Id.IsErased) continue;
            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(kv.Value[1], 16)), out g2Id) || g2Id.IsErased) continue;
            var angular = t.GetObject(dimId, OpenMode.ForRead) as LineAngularDimension2;
            var g1 = t.GetObject(g1Id, OpenMode.ForRead) as Line;
            var g2 = t.GetObject(g2Id, OpenMode.ForRead) as Line;
            if (angular == null || g1 == null || g2 == null) continue;
            if (angular.XLine1Start.DistanceTo(g1.StartPoint) > 1e-12
                || angular.XLine1End.DistanceTo(g1.EndPoint) > 1e-12
                || angular.XLine2Start.DistanceTo(g2.StartPoint) > 1e-12
                || angular.XLine2End.DistanceTo(g2.EndPoint) > 1e-12)
            {
                angular.UpgradeOpen();
                angular.XLine1Start = g1.StartPoint;
                angular.XLine1End = g1.EndPoint;
                angular.XLine2Start = g2.StartPoint;
                angular.XLine2End = g2.EndPoint;
            }
        }
    }

    private static int SyncToleranceDimensions(Database targetDb, Transaction t, bool liveOnly = false)
    {
        int skipped;
        return SyncToleranceDimensions(targetDb, t, liveOnly, out skipped);
    }

    private static int SyncToleranceDimensions(Database targetDb, Transaction t, bool liveOnly, out int skippedPending)
    {
        skippedPending = 0;
        string metaJson = ReadMetadataJson(targetDb, t);
        if (string.IsNullOrEmpty(metaJson)) return 0;
        Dictionary<string, double> liveVars = ReadLiveAssocVariables(targetDb, t);
        int synced = 0;
        using (JsonDocument jdoc = JsonDocument.Parse(metaJson))
        {
            JsonElement root = jdoc.RootElement;
            GuideMap guides = liveOnly ? LoadGuideMap(root) : null;
            JsonElement bindingsEl;
            if (root.TryGetProperty("dim_tol_bindings", out bindingsEl))
            {
                foreach (JsonElement item in bindingsEl.EnumerateArray())
                {
                    string hexH = item.GetProperty("handle").GetString();
                    long hval = Convert.ToInt64(hexH, 16);
                    ObjectId oid;
                    if (!targetDb.TryGetObjectId(new Handle(hval), out oid) || oid.IsErased) continue;
                    Dimension dim = t.GetObject(oid, liveOnly ? OpenMode.ForRead : OpenMode.ForWrite) as Dimension;
                    if (dim == null) continue;
                    if (liveOnly && IsGuidePending(targetDb, t, dim, guides))
                    {
                        skippedPending++;
                        continue;
                    }

                    string tolMode = item.GetProperty("tol_mode").GetString();
                    string tolDisplay = "limits";
                    JsonElement tmp;
                    if (item.TryGetProperty("tol_display", out tmp) && tmp.ValueKind == JsonValueKind.String)
                    {
                        tolDisplay = tmp.GetString();
                    }

                    string valVar = item.GetProperty("value_var").GetString();
                    double M;
                    if (!liveVars.TryGetValue(valVar, out M)) continue;

                    double U, L;
                    if (tolMode == "limits")
                    {
                        string maxVar = item.GetProperty("max_var").GetString();
                        string minVar = item.GetProperty("min_var").GetString();
                        if (!liveVars.TryGetValue(maxVar, out U) || !liveVars.TryGetValue(minVar, out L)) continue;
                    }
                    else if (tolMode == "deviation")
                    {
                        string nomVar = item.GetProperty("nom_var").GetString();
                        string esVar = item.GetProperty("es_var").GetString();
                        string eiVar = item.GetProperty("ei_var").GetString();
                        double nom, es, ei;
                        if (!liveVars.TryGetValue(nomVar, out nom) || !liveVars.TryGetValue(esVar, out es) || !liveVars.TryGetValue(eiVar, out ei)) continue;
                        U = nom + es;
                        L = nom + ei;
                        JsonElement style;
                        if (item.TryGetProperty("nominal_deviation", out style))
                        {
                            // At nominal geometry retain the native measurement placeholder.
                            // It can update even when this companion is absent.
                            bool measured = Math.Abs(M-nom) < .0000001;
                            string text = NominalDeviationText(style, nom, es, ei, measured);
                            int digits = ParameterDigits(nom,style.GetProperty("digits").GetInt32());
                            JsonElement angularEl;
                            bool angular = style.TryGetProperty("angular", out angularEl) && angularEl.GetBoolean();
                            if (liveOnly && !dim.Dimtol && !dim.Dimlim && dim.DimensionText == text
                                && dim.Dimpost == "<>" && (!measured || (angular ? dim.Dimadec : dim.Dimdec) == digits)) continue;
                            if (!dim.IsWriteEnabled) dim.UpgradeOpen();
                            dim.Dimtol = false;
                            dim.Dimlim = false;
                            dim.Dimpost = "<>";
                            if (measured)
                            {
                                if (angular) dim.Dimadec = digits;
                                else dim.Dimdec = digits;
                            }
                            dim.DimensionText = text;
                            dim.RecomputeDimensionBlock(true);
                            synced++;
                            continue;
                        }
                    }
                    else
                    {
                        continue;
                    }

                    // Exact AutoCAD 2026 verified convention:
                    // Upper display = M + Dimtp = U  =>  Dimtp = U - M
                    // Lower display = M - Dimtm = L  =>  Dimtm = M - L
                    bool showDeviation = tolDisplay == "deviation";
                    JsonElement precision;
                    int sourceDigits = item.TryGetProperty("tolerance_digits", out precision)
                        ? precision.GetInt32() : dim.Dimtdec;
                    int tolDigits = ParameterDigits(showDeviation ? U-M : U, sourceDigits);
                    tolDigits = ParameterDigits(showDeviation ? M-L : L, tolDigits);
                    if (liveOnly && Math.Abs(dim.Dimtp-(U-M))<1e-8 && Math.Abs(dim.Dimtm-(M-L))<1e-8
                        && dim.Dimtdec == tolDigits
                        && dim.Dimtol == showDeviation && dim.Dimlim != showDeviation) continue;
                    if (!dim.IsWriteEnabled) dim.UpgradeOpen();
                    dim.Dimtdec = tolDigits;
                    dim.Dimtp = U - M;
                    dim.Dimtm = M - L;
                    if (tolDisplay == "deviation")
                    {
                        dim.Dimtol = true;
                        dim.Dimlim = false;
                    }
                    else
                    {
                        dim.Dimlim = true;
                        dim.Dimtol = false;
                    }
                    dim.RecomputeDimensionBlock(true);
                    synced++;
                }
            }

            JsonElement textPosEl;
            JsonElement precisionEl;
            if (root.TryGetProperty("readout_precisions", out precisionEl))
            {
                foreach (JsonElement item in precisionEl.EnumerateArray())
                {
                    ObjectId oid;
                    if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(item.GetProperty("handle").GetString(),16)),out oid)
                        || oid.IsErased) continue;
                    // An associative dimension cache may still have the previous
                    // endpoints when the parameter command ends. Read its solved guide.
                    Dimension dim = t.GetObject(oid, liveOnly ? OpenMode.ForRead : OpenMode.ForWrite) as Dimension;
                    if (dim == null) continue;
                    if (liveOnly && IsGuidePending(targetDb, t, dim, guides))
                    {
                        skippedPending++;
                        continue;
                    }
                    double measured = dim.Measurement;
                    JsonElement guideHandle;
                    ObjectId guideId;
                    var linear = dim as RotatedDimension;
                    if (linear != null && item.TryGetProperty("guide",out guideHandle)
                        && targetDb.TryGetObjectId(new Handle(Convert.ToInt64(guideHandle.GetString(),16)),out guideId)
                        && !guideId.IsErased)
                    {
                        var guide = t.GetObject(guideId,OpenMode.ForRead) as Line;
                        if (guide != null)
                        {
                            double angle = linear.Rotation;
                            var direction = new Vector3d(Math.Cos(angle),Math.Sin(angle),0);
                            measured = Math.Abs((guide.EndPoint-guide.StartPoint).DotProduct(direction));
                        }
                    }
                    var radial = dim as RadialDimension;
                    JsonElement circleHandle;
                    if (radial != null && item.TryGetProperty("circle", out circleHandle)
                        && targetDb.TryGetObjectId(new Handle(Convert.ToInt64(circleHandle.GetString(), 16)), out guideId)
                        && !guideId.IsErased)
                    {
                        var circle = t.GetObject(guideId, OpenMode.ForRead) as Circle;
                        if (circle != null) measured = circle.Radius;
                    }
                    JsonElement angularGuides;
                    bool angular = item.TryGetProperty("angular_guides",out angularGuides);
                    if (angular)
                    {
                        var vectors = new List<Vector3d>();
                        foreach (JsonElement h in angularGuides.EnumerateArray())
                        {
                            if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(h.GetString(),16)),out guideId)
                                || guideId.IsErased) continue;
                            var guide = t.GetObject(guideId,OpenMode.ForRead) as Line;
                            if (guide != null) vectors.Add(guide.EndPoint-guide.StartPoint);
                        }
                        measured = (vectors.Count==2 ? vectors[0].GetAngleTo(vectors[1]) : dim.Measurement)*180/Math.PI;
                    }
                    else measured *= Math.Abs(dim.Dimlfac);
                    int digits = ReadoutDigits(measured,item.GetProperty("digits").GetInt32());
                    if (digits == (angular ? dim.Dimadec : dim.Dimdec)) continue;
                    if (!dim.IsWriteEnabled) dim.UpgradeOpen();
                    if (angular) dim.Dimadec = digits;
                    else dim.Dimdec = digits;
                    dim.RecomputeDimensionBlock(true);
                    synced++;
                }
            }
            if (!liveOnly && root.TryGetProperty("dim_text_positions", out textPosEl))
            {
                foreach (JsonElement tp in textPosEl.EnumerateArray())
                {
                    string hexH = tp.GetProperty("handle").GetString();
                    long hval = Convert.ToInt64(hexH, 16);
                    ObjectId oid;
                    if (!targetDb.TryGetObjectId(new Handle(hval), out oid) || oid.IsErased) continue;
                    Dimension dim = t.GetObject(oid, OpenMode.ForWrite) as Dimension;
                    if (dim == null) continue;
                    double tx = tp.GetProperty("x").GetDouble();
                    double ty = tp.GetProperty("y").GetDouble();
                    dim.UsingDefaultTextPosition = false;
                    dim.TextPosition = new Point3d(tx, ty, 0.0);
                    dim.RecomputeDimensionBlock(true);
                }
            }
        }
        return synced;
    }

    private static int SyncBoundAnnotations(Database targetDb, Transaction t, bool liveOnly, out int skippedPending)
    {
        skippedPending = 0;
        string metaJson = ReadMetadataJson(targetDb, t);
        if (string.IsNullOrEmpty(metaJson)) return 0;
        int synced = 0;
        using (JsonDocument jdoc = JsonDocument.Parse(metaJson))
        {
            JsonElement root = jdoc.RootElement;
            GuideMap guides = liveOnly ? LoadGuideMap(root) : null;
            JsonElement textEl;
            if (root.TryGetProperty("text_bindings", out textEl) && textEl.ValueKind == JsonValueKind.Array)
            {
                foreach (JsonElement item in textEl.EnumerateArray())
                {
                    string hexH = item.GetProperty("handle").GetString();
                    string guideH = item.GetProperty("guide").GetString();
                    ObjectId entId, guideId;
                    if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(hexH, 16)), out entId) || entId.IsErased) continue;
                    if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(guideH, 16)), out guideId) || guideId.IsErased) continue;
                    var guide = t.GetObject(guideId, OpenMode.ForRead) as Line;
                    var ent = t.GetObject(entId, OpenMode.ForRead) as Entity;
                    if (guide == null || ent == null) continue;
                    Point3d target = guide.StartPoint;
                    Point3d origin;
                    var mt = ent as MText;
                    var dt = ent as DBText;
                    if (mt != null) origin = mt.Location;
                    else if (dt != null) origin = (dt.Justify != AttachmentPoint.BaseLeft) ? dt.AlignmentPoint : dt.Position;
                    else continue;
                    Vector3d delta = new Vector3d(target.X - origin.X, target.Y - origin.Y, 0.0);
                    if (delta.Length > 1e-4)
                    {
                        ent.UpgradeOpen();
                        ent.TransformBy(Matrix3d.Displacement(delta));
                        synced++;
                    }
                }
            }
            JsonElement followEl;
            if (root.TryGetProperty("dim_line_followers", out followEl) && followEl.ValueKind == JsonValueKind.Array)
            {
                foreach (JsonElement item in followEl.EnumerateArray())
                {
                    string hexH = item.GetProperty("handle").GetString();
                    string guideH = item.GetProperty("guide").GetString();
                    int shiftAxis = item.GetProperty("axis").GetInt32();
                    ObjectId dimId, guideId;
                    if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(hexH, 16)), out dimId) || dimId.IsErased) continue;
                    if (!targetDb.TryGetObjectId(new Handle(Convert.ToInt64(guideH, 16)), out guideId) || guideId.IsErased) continue;
                    var linear = t.GetObject(dimId, OpenMode.ForRead) as RotatedDimension;
                    var guide = t.GetObject(guideId, OpenMode.ForRead) as Line;
                    if (linear == null || guide == null) continue;
                    if (liveOnly && IsGuidePending(targetDb, t, linear, guides))
                    {
                        skippedPending++;
                        continue;
                    }
                    double targetU = (shiftAxis == 0) ? guide.StartPoint.X : guide.StartPoint.Y;
                    double curU = (shiftAxis == 0) ? linear.DimLinePoint.X : linear.DimLinePoint.Y;
                    double delta = targetU - curU;
                    if (Math.Abs(delta) > 1e-4)
                    {
                        linear.UpgradeOpen();
                        Point3d dp = linear.DimLinePoint;
                        linear.DimLinePoint = (shiftAxis == 0)
                            ? new Point3d(dp.X + delta, dp.Y, dp.Z)
                            : new Point3d(dp.X, dp.Y + delta, dp.Z);
                        if (!linear.UsingDefaultTextPosition)
                        {
                            Point3d tp = linear.TextPosition;
                            linear.TextPosition = (shiftAxis == 0)
                                ? new Point3d(tp.X + delta, tp.Y, tp.Z)
                                : new Point3d(tp.X, tp.Y + delta, tp.Z);
                        }
                        linear.RecomputeDimensionBlock(true);
                        synced++;
                    }
                }
            }
        }
        return synced;
    }

    // ==================== Command 1: PARAMBUILD ====================

    [CommandMethod("PARAMBUILD")]
    public void RunBuild()
    {
        var ed = Application.DocumentManager.MdiActiveDocument.Editor;
        string specPath = Environment.GetEnvironmentVariable("PARAM_SPEC_JSON");
        if (string.IsNullOrEmpty(specPath) || !File.Exists(specPath))
        {
            ed.WriteMessage("\nPARAMBUILD_ERROR: PARAM_SPEC_JSON not set or missing: " + (specPath ?? "null") + "\n");
            return;
        }

        db = HostApplicationServices.WorkingDatabase;
        userVars = new Dictionary<string, ObjectId>();
        exprVars = new Dictionary<string, ObjectId>();
        anchors = new Dictionary<string, ConstrainedGeometry>();
        edgeCache = new Dictionary<string, ConstrainedGeometry>();
        helperCount = 0;

        int nVars = 0, nVerts = 0, nCircles = 0, nHatches = 0;

        try
        {
            string jsonText = File.ReadAllText(specPath);
            using (JsonDocument jdoc = JsonDocument.Parse(jsonText))
            {
                JsonElement root = jdoc.RootElement;
                using (tr = db.TransactionManager.StartTransaction())
                {
                    ms = (BlockTableRecord)tr.GetObject(db.CurrentSpaceId, OpenMode.ForWrite);
                    ObjectId nid = AssocNetwork.GetInstanceFromObject(ms.ObjectId, true, true, "");
                    net = (AssocNetwork)tr.GetObject(nid, OpenMode.ForWrite);
                    grp = null;

                    JsonElement varsEl;
                    if (root.TryGetProperty("vars", out varsEl))
                    {
                        foreach (JsonElement item in varsEl.EnumerateArray())
                        {
                            string name = item.GetProperty("name").GetString();
                            double val = item.GetProperty("value").GetDouble();
                            string expr = null;
                            JsonElement exEl;
                            if (item.TryGetProperty("expr", out exEl) && exEl.ValueKind == JsonValueKind.String)
                            {
                                expr = exEl.GetString();
                            }
                            ObjectId vid = CreateVar(name, val, expr);
                            userVars[name] = vid;
                            nVars++;
                        }
                    }

                    JsonElement vertsEl;
                    if (root.TryGetProperty("bind_vertices", out vertsEl))
                    {
                        foreach (JsonElement item in vertsEl.EnumerateArray())
                        {
                            string h = item.GetProperty("handle").GetString();
                            int edge = item.GetProperty("edge").GetInt32();
                            int ep = item.GetProperty("endpoint").GetInt32();
                            double ax = item.GetProperty("ax").GetDouble();
                            double ay = item.GetProperty("ay").GetDouble();
                            double vx = item.GetProperty("vx").GetDouble();
                            double vy = item.GetProperty("vy").GetDouble();
                            string fx = null, fy = null;
                            JsonElement tmp;
                            if (item.TryGetProperty("fx", out tmp) && tmp.ValueKind == JsonValueKind.String) fx = tmp.GetString();
                            if (item.TryGetProperty("fy", out tmp) && tmp.ValueKind == JsonValueKind.String) fy = tmp.GetString();
                            SelectGroup(h);
                            BindVertex(h, edge, ep, ax, ay, fx, fy, vx, vy);
                            nVerts++;
                        }
                    }

                    JsonElement circlesEl;
                    if (root.TryGetProperty("bind_circles", out circlesEl))
                    {
                        foreach (JsonElement item in circlesEl.EnumerateArray())
                        {
                            string h = item.GetProperty("handle").GetString();
                            double ax = item.GetProperty("ax").GetDouble();
                            double ay = item.GetProperty("ay").GetDouble();
                            double cxv = item.GetProperty("cx_val").GetDouble();
                            double cyv = item.GetProperty("cy_val").GetDouble();
                            double dv = item.GetProperty("dia_val").GetDouble();
                            string cxe = null, cye = null;
                            JsonElement tmp;
                            if (item.TryGetProperty("cx_expr", out tmp) && tmp.ValueKind == JsonValueKind.String) cxe = tmp.GetString();
                            if (item.TryGetProperty("cy_expr", out tmp) && tmp.ValueKind == JsonValueKind.String) cye = tmp.GetString();
                            string de = item.GetProperty("dia_expr").GetString();
                            SelectGroup(h);
                            BindCircle(h, ax, ay, cxe, cye, cxv, cyv, de, dv);
                            nCircles++;
                        }
                    }

                    FinishGroup();
                    JsonElement hatchesEl;
                    if (root.TryGetProperty("hatches", out hatchesEl))
                    {
                        foreach (JsonElement item in hatchesEl.EnumerateArray())
                        {
                            string layer = item.GetProperty("layer").GetString();
                            string pattern = item.GetProperty("pattern").GetString();
                            double scale = item.GetProperty("scale").GetDouble();
                            double angleDeg = item.GetProperty("angle_deg").GetDouble();
                            short color = (short)item.GetProperty("color").GetInt32();
                            EnsureLayer(layer, color);

                            Hatch h = new Hatch();
                            h.SetDatabaseDefaults();
                            h.Layer = layer;
                            h.Color = Color.FromColorIndex(ColorMethod.ByAci, color);
                            AddEnt(h);
                            h.SetHatchPattern(HatchPatternType.PreDefined, pattern);
                            h.PatternScale = scale;
                            h.PatternAngle = angleDeg * Math.PI / 180.0;
                            h.Associative = true;

                            ObjectIdCollection outerIds = new ObjectIdCollection();
                            foreach (JsonElement oh in item.GetProperty("outer_handles").EnumerateArray())
                            {
                                outerIds.Add(HandleId(oh.GetString()));
                            }
                            h.AppendLoop(HatchLoopTypes.External, outerIds);

                            JsonElement islEl;
                            if (item.TryGetProperty("island_handles", out islEl))
                            {
                                foreach (JsonElement ih in islEl.EnumerateArray())
                                {
                                    ObjectIdCollection islIds = new ObjectIdCollection();
                                    islIds.Add(HandleId(ih.GetString()));
                                    h.AppendLoop(HatchLoopTypes.Default, islIds);
                                }
                            }
                            h.EvaluateHatch(true);
                            nHatches++;
                        }
                    }

                    // Store full machine-readable tolerance + multi-view 3D metadata into DWG Named Objects Dictionary
                    JsonElement metaEl;
                    if (root.TryGetProperty("metadata", out metaEl))
                    {
                        WriteMetadataJson(db, tr, metaEl.GetRawText());
                    }

                    tr.Commit();
                }
            }

            AssocManager.EvaluateTopLevelNetwork(db, null, 0);

            int nSynced = 0;
            using (Transaction tr2 = db.TransactionManager.StartTransaction())
            {
                SnapDimensionsToGuides(db, tr2);
                nSynced = SyncToleranceDimensions(db, tr2);
                int ignoredPending;
                SyncBoundAnnotations(db, tr2, false, out ignoredPending);
                BlockTableRecord ms2 = (BlockTableRecord)tr2.GetObject(db.CurrentSpaceId, OpenMode.ForRead);
                foreach (ObjectId oid in ms2)
                {
                    Dimension dim = tr2.GetObject(oid, OpenMode.ForRead) as Dimension;
                    if (dim != null && dim.Layer == "PARAM_DIM")
                    {
                        dim.UpgradeOpen();
                        if (dim.Dimlim || dim.Dimtol)
                        {
                            dim.Dimtolj = 1;
                            if (dim.Dimlim && dim.Dimpost == "(<>)")
                            {
                                dim.Dimpost = "{\\H1.85x;(}<>{\\H1.85x;)}";
                            }
                        }
                        dim.RecomputeDimensionBlock(true);
                    }
                }
                tr2.Commit();
            }

            ed.WriteMessage(string.Format(
                CultureInfo.InvariantCulture,
                "\nPARAMBUILD_OK vars={0} verts={1} circles={2} hatches={3} helpers={4} tol_synced={5}\n",
                nVars, nVerts, nCircles, nHatches, helperCount, nSynced));
        }
        catch (System.Exception ex)
        {
            ed.WriteMessage("\nPARAMBUILD_ERROR: " + ex.ToString() + "\n");
        }
    }

    // ==================== Command 2: PARAMSYNC ====================

    [CommandMethod("GBEDITPARAMS")]
    public void EditParameters()
    {
        var current = HostApplicationServices.WorkingDatabase;
        var editor = Application.DocumentManager.MdiActiveDocument.Editor;
        try
        {
            string path = Environment.GetEnvironmentVariable("GEARBOT_CAD_EDITS");
            int applied = 0;
            using (var edits = JsonDocument.Parse(File.ReadAllText(path)))
            using (var t = current.TransactionManager.StartTransaction())
            {
                int requested = 0;
                foreach (var property in edits.RootElement.EnumerateObject()) requested++;
                var networkId = AssocNetwork.GetInstanceFromObject(current.CurrentSpaceId, false, true, "");
                var network = (AssocNetwork)t.GetObject(networkId, OpenMode.ForRead);
                foreach (ObjectId id in network.GetActions)
                {
                    var variable = t.GetObject(id, OpenMode.ForRead) as AssocVariable;
                    JsonElement value;
                    if (variable == null || !edits.RootElement.TryGetProperty(variable.Name, out value)) continue;
                    variable.UpgradeOpen();
                    string error = "";
                    variable.SetExpression(Fmt(value.GetDouble()), "", true, true, ref error, false);
                    if (!string.IsNullOrEmpty(error)) throw new InvalidOperationException(variable.Name + " " + error);
                    applied++;
                }
                if (applied != requested) throw new InvalidOperationException("Requested parameter missing");
                t.Commit();
            }
            AssocManager.EvaluateTopLevelNetwork(current, null, 0);
            using (var t2 = current.TransactionManager.StartTransaction())
            {
                GuideMap editGuides = null;
                string metaJson = ReadMetadataJson(current, t2);
                if (!string.IsNullOrEmpty(metaJson))
                    using (JsonDocument jdoc = JsonDocument.Parse(metaJson))
                        editGuides = LoadGuideMap(jdoc.RootElement);
                int ignoredPending;
                SyncBoundAnnotations(current, t2, false, out ignoredPending);
                var ms2 = (BlockTableRecord)t2.GetObject(current.CurrentSpaceId, OpenMode.ForRead);
                foreach (ObjectId oid in ms2)
                {
                    var dim = t2.GetObject(oid, OpenMode.ForRead) as Dimension;
                    if (dim != null && dim.Layer == "PARAM_DIM" && !IsGuidePending(current, t2, dim, editGuides))
                    {
                        dim.UpgradeOpen();
                        dim.RecomputeDimensionBlock(true);
                    }
                }
                t2.Commit();
            }
            editor.WriteMessage("\nGBEDIT_OK " + applied + "\n");
        }
        catch (System.Exception ex) { editor.WriteMessage("\nGBEDIT_ERROR " + ex.Message + "\n"); }
    }

    [CommandMethod("PARAMSYNC")]
    public void RunParamSync()
    {
        var ed = Application.DocumentManager.MdiActiveDocument.Editor;
        Database curDb = HostApplicationServices.WorkingDatabase;
        try
        {
            AssocManager.EvaluateTopLevelNetwork(curDb, null, 0);
            int synced = 0;
            using (Transaction t = curDb.TransactionManager.StartTransaction())
            {
                synced = SyncToleranceDimensions(curDb, t);
                int ignoredPending;
                synced += SyncBoundAnnotations(curDb, t, false, out ignoredPending);
                BlockTableRecord curMs = (BlockTableRecord)t.GetObject(curDb.CurrentSpaceId, OpenMode.ForRead);
                foreach (ObjectId oid in curMs)
                {
                    Dimension dim = t.GetObject(oid, OpenMode.ForRead) as Dimension;
                    if (dim != null && dim.Layer == "PARAM_DIM")
                    {
                        dim.UpgradeOpen();
                        if (dim.Dimlim || dim.Dimtol)
                        {
                            dim.Dimtolj = 1;
                            if (dim.Dimlim && dim.Dimpost == "(<>)")
                            {
                                dim.Dimpost = "{\\H1.85x;(}<>{\\H1.85x;)}";
                            }
                        }
                        dim.RecomputeDimensionBlock(true);
                    }
                }
                t.Commit();
            }
            if (Environment.GetEnvironmentVariable("GEARBOT_CAD_BATCH") != "1")
            {
                ed.Regen();
                ReportDimensionLayout(true);
            }
            ed.WriteMessage(string.Format(CultureInfo.InvariantCulture, "\nPARAMSYNC_OK synced={0}\n", synced));
        }
        catch (System.Exception ex)
        {
            ed.WriteMessage("\nPARAMSYNC_ERROR: " + ex.ToString() + "\n");
        }
    }
}
