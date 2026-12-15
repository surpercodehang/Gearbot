using System;
using System.Collections.Generic;
using System.Text.Json;
using Autodesk.AutoCAD.ApplicationServices.Core;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Geometry;
using Autodesk.AutoCAD.Runtime;

public partial class ParametricEngine
{
    private struct PaperBox
    {
        public readonly double Left, Bottom, Right, Top;
        public PaperBox(double left, double bottom, double right, double top)
        {
            Left = left; Bottom = bottom; Right = right; Top = top;
        }
        public PaperBox(Extents3d extents) : this(extents.MinPoint.X, extents.MinPoint.Y,
                                                  extents.MaxPoint.X, extents.MaxPoint.Y) {}
        public PaperBox(Point3d[] points)
        {
            Left = Right = points[0].X;
            Bottom = Top = points[0].Y;
            foreach (Point3d point in points)
            {
                Left = Math.Min(Left,point.X); Right = Math.Max(Right,point.X);
                Bottom = Math.Min(Bottom,point.Y); Top = Math.Max(Top,point.Y);
            }
        }
        public PaperBox Expanded(double d)
        {
            return new PaperBox(Left-d, Bottom-d, Right+d, Top+d);
        }
        public bool Touches(PaperBox other)
        {
            return Left <= other.Right && Right >= other.Left && Bottom <= other.Top && Top >= other.Bottom;
        }
        public bool Contains(PaperBox other)
        {
            return Left <= other.Left && Right >= other.Right && Bottom <= other.Bottom && Top >= other.Top;
        }
    }

    // Text has an oriented paper-space footprint, including stacked tolerances.
    private struct ReadoutFootprint
    {
        public readonly Point3d[] Corners;
        public readonly PaperBox Bounds;
        private readonly Vector3d along, across;

        public ReadoutFootprint(DrawingInk text, double gap)
        {
            if (text.TextCorners != null)
            {
                Point3d[] corners = text.TextCorners;
                along = (corners[1]-corners[0]).GetNormal();
                across = (corners[3]-corners[0]).GetNormal();
                Corners = new[] {corners[0]-along*gap-across*gap, corners[1]+along*gap-across*gap,
                                 corners[2]+along*gap+across*gap, corners[3]-along*gap+across*gap};
                Bounds = new PaperBox(Corners);
            }
            else
            {
                Bounds = text.Bounds.Expanded(gap);
                Corners = new[] {new Point3d(Bounds.Left,Bounds.Bottom,0),new Point3d(Bounds.Right,Bounds.Bottom,0),
                                 new Point3d(Bounds.Right,Bounds.Top,0),new Point3d(Bounds.Left,Bounds.Top,0)};
                along = Vector3d.XAxis;
                across = Vector3d.YAxis;
            }
        }

        private static bool Clip(double start, double delta, double width, ref double enter, ref double exit)
        {
            if (Math.Abs(delta)<1e-10) return start>=0 && start<=width;
            double a = -start/delta, b = (width-start)/delta;
            enter = Math.Max(enter,Math.Min(a,b));
            exit = Math.Min(exit,Math.Max(a,b));
            return enter<=exit;
        }

        public bool CrossesSegment(Point3d a, Point3d b)
        {
            Vector3d offset = a-Corners[0], delta = b-a;
            double enter = 0, exit = 1;
            return Clip(offset.DotProduct(along),delta.DotProduct(along),Corners[0].DistanceTo(Corners[1]),ref enter,ref exit)
                && Clip(offset.DotProduct(across),delta.DotProduct(across),Corners[0].DistanceTo(Corners[3]),ref enter,ref exit);
        }
    }

    private sealed class DrawingInk
    {
        public Entity Entity;
        public PaperBox Bounds;
        public Point3d[] TextCorners;
        public Point3d[] Segments;
        public List<DrawingInk> FillLoops;

        public bool Crosses(ReadoutFootprint text)
        {
            if (!Bounds.Touches(text.Bounds)) return false;
            if (FillLoops != null)
            {
                bool inside = false;
                Point3d center = text.Corners[0]+(text.Corners[2]-text.Corners[0])*.5;
                foreach (DrawingInk loop in FillLoops)
                {
                    if (loop.Crosses(text)) return true;
                    if (loop.Bounds.Touches(text.Bounds) && PointInLoop(center,loop.Segments)) inside = !inside;
                }
                return inside;
            }
            if (Segments != null)
            {
                for (int i = 1; i < Segments.Length; i++)
                    if (text.CrossesSegment(Segments[i-1],Segments[i])) return true;
                return false;
            }
            Curve curve = Entity as Curve;
            if (curve == null || text.Bounds.Contains(Bounds)) return true;
            Point3d[] corners = text.Corners;
            var intersections = new Point3dCollection();
            try
            {
                for (int i = 0; i < corners.Length; i++)
                {
                    using (var edge = new Line(corners[i],corners[(i+1)%corners.Length]))
                    {
                        curve.IntersectWith(edge,Intersect.OnBothOperands,intersections,IntPtr.Zero,IntPtr.Zero);
                    }
                    if (intersections.Count != 0) return true;
                }
                return false;
            }
            catch (Autodesk.AutoCAD.Runtime.Exception)
            {
                return true;
            }
        }
    }

    private static bool PointInLoop(Point3d point, Point3d[] loop)
    {
        bool inside = false;
        for (int i=1; i<loop.Length; i++)
        {
            Point3d a=loop[i-1],b=loop[i];
            if ((a.Y>point.Y)!=(b.Y>point.Y) && point.X<(b.X-a.X)*(point.Y-a.Y)/(b.Y-a.Y)+a.X)
                inside=!inside;
        }
        return inside;
    }

    private static void RecordHatch(Hatch hatch,List<DrawingInk> drawing)
    {
        var loops = new List<DrawingInk>();
        Matrix3d transform = Matrix3d.PlaneToWorld(hatch.Normal);
        for (int i=0; i<hatch.NumberOfLoops; i++)
        {
            try
            {
                HatchLoop loop = hatch.GetLoopAt(i);
                var path = new List<Point2d>();
                if (loop.IsPolyline)
                {
                    using (var polyline = new Polyline())
                    {
                        foreach (BulgeVertex vertex in loop.Polyline)
                            polyline.AddVertexAt(polyline.NumberOfVertices,vertex.Vertex,vertex.Bulge,0,0);
                        if (polyline.NumberOfVertices<3) continue;
                        polyline.Closed = true;
                        for (int j=0; j<polyline.NumberOfVertices; j++)
                        {
                            int steps = Math.Abs(polyline.GetBulgeAt(j))<1e-6 ? 1 : 20;
                            for (int k=0; k<steps; k++)
                            {
                                Point3d p = polyline.GetPointAtParameter(j+(double)k/steps);
                                path.Add(new Point2d(p.X,p.Y));
                            }
                        }
                    }
                }
                else
                {
                    foreach (Curve2d curve in loop.Curves)
                        path.AddRange(curve.GetSamplePoints(curve is LineSegment2d ? 2 : 32));
                }
                if (path.Count<3) continue;
                path.Add(path[0]);
                Point3d[] points=path.ConvertAll(p=>new Point3d(p.X,p.Y,hatch.Elevation).TransformBy(transform)).ToArray();
                loops.Add(new DrawingInk { Entity=hatch, Bounds=new PaperBox(points), Segments=points });
            }
            catch (Autodesk.AutoCAD.Runtime.Exception) { }
        }
        // PDFIMPORT can store disjoint arrow fills as loops of one hatch.
        // Only each painted region is occupied, including islands in a section.
        if (loops.Count>0)
            drawing.Add(new DrawingInk { Entity=hatch, Bounds=new PaperBox(hatch.GeometricExtents), FillLoops=loops });
    }

    private static bool IsVisibleInk(Entity entity, Transaction t, Dictionary<ObjectId,bool> layers)
    {
        if (!entity.Visible || entity is DBPoint || entity is RasterImage) return false;
        bool visible;
        if (!layers.TryGetValue(entity.LayerId,out visible))
        {
            var layer = (LayerTableRecord)t.GetObject(entity.LayerId,OpenMode.ForRead);
            visible = !layer.IsOff && !layer.IsFrozen && layer.Name != "Defpoints";
            layers[entity.LayerId] = visible;
        }
        return visible;
    }

    private static void RecordInk(Entity entity, List<DrawingInk> target)
    {
        try
        {
            var item = new DrawingInk { Entity = entity, Bounds = new PaperBox(entity.GeometricExtents) };
            var text = entity as MText;
            if (text != null)
            {
                var points = text.GetBoundingPoints();
                if (points.Count==4 && points[0].DistanceTo(points[1])>1e-6 && points[0].DistanceTo(points[2])>1e-6)
                {
                    item.TextCorners = new[] {points[0],points[1],points[3],points[2]};
                    item.Bounds = new PaperBox(item.TextCorners);
                }
            }
            var line = entity as Line;
            if (line != null) item.Segments = new[] {line.StartPoint,line.EndPoint};
            var polyline = entity as Polyline;
            if (polyline != null && polyline.NumberOfVertices>1 && !polyline.HasBulges)
            {
                int vertices = polyline.NumberOfVertices;
                item.Segments = new Point3d[vertices+(polyline.Closed ? 1 : 0)];
                for (int i = 0; i < item.Segments.Length; i++) item.Segments[i] = polyline.GetPoint3dAt(i%vertices);
            }
            target.Add(item);
        }
        catch (Autodesk.AutoCAD.Runtime.Exception) { }
    }

    private static void ReadDimensionInk(Dimension dim, Transaction t, List<DrawingInk> text,
                                         List<DrawingInk> strokes)
    {
        if (dim.DimBlockId.IsNull || dim.DimBlockId.IsErased) return;
        var block = (BlockTableRecord)t.GetObject(dim.DimBlockId,OpenMode.ForRead);
        foreach (ObjectId id in block)
        {
            var entity = t.GetObject(id,OpenMode.ForRead) as Entity;
            if (entity == null || !entity.Visible) continue;
            RecordInk(entity,entity is MText || entity is DBText ? text : strokes);
        }
    }

    private static int AnnotationCollisions(Dimension dim, Transaction t, List<DrawingInk> surroundings)
    {
        var text = new List<DrawingInk>();
        var strokes = new List<DrawingInk>();
        ReadDimensionInk(dim,t,text,strokes);
        if (text.Count == 0) return 1;
        double gap = Math.Max(.10,dim.Dimtxt*.16);
        int count = 0;
        foreach (DrawingInk item in text)
        {
            var area = new ReadoutFootprint(item,gap);
            // The native leader may legitimately terminate at the text edge.
            var ownArea = dim.Dimtmove==1 ? new ReadoutFootprint(item,-.008) : area;
            foreach (DrawingInk line in strokes)
                if (line.Crosses(ownArea)) count++;
            foreach (DrawingInk line in surroundings)
                if (line.Crosses(area)) count++;
        }
        return count;
    }

    private static void SetReadout(Dimension dim, Point3d position)
    {
        dim.UsingDefaultTextPosition = false;
        dim.TextPosition = position;
        dim.RecomputeDimensionBlock(true);
    }

    private sealed class ReadoutScene
    {
        private const double CellSize = 8.0;
        public readonly List<DrawingInk> Drawing = new List<DrawingInk>();
        public readonly List<Dimension> Dimensions = new List<Dimension>();
        public readonly Dictionary<ObjectId,List<DrawingInk>> DimensionsInk = new Dictionary<ObjectId,List<DrawingInk>>();
        private readonly Dictionary<long,List<int>> grid = new Dictionary<long,List<int>>();

        private static long CellKey(int gx, int gy)
        {
            return ((long)gx << 32) ^ (uint)gy;
        }

        private void IndexDrawingItem(int idx, PaperBox b)
        {
            int x0 = (int)Math.Floor(b.Left / CellSize);
            int x1 = (int)Math.Floor(b.Right / CellSize);
            int y0 = (int)Math.Floor(b.Bottom / CellSize);
            int y1 = (int)Math.Floor(b.Top / CellSize);
            // Guard against huge sheet-border entities flooding thousands of cells.
            if ((long)(x1 - x0 + 1) * (y1 - y0 + 1) > 256)
            {
                List<int> huge;
                if (!grid.TryGetValue(long.MinValue, out huge))
                {
                    huge = new List<int>();
                    grid[long.MinValue] = huge;
                }
                huge.Add(idx);
                return;
            }
            for (int gx = x0; gx <= x1; gx++)
                for (int gy = y0; gy <= y1; gy++)
                {
                    long k = CellKey(gx, gy);
                    List<int> bucket;
                    if (!grid.TryGetValue(k, out bucket))
                    {
                        bucket = new List<int>();
                        grid[k] = bucket;
                    }
                    bucket.Add(idx);
                }
        }

        public ReadoutScene(Database db, Transaction t)
        {
            var layers = new Dictionary<ObjectId,bool>();
            var space = (BlockTableRecord)t.GetObject(db.CurrentSpaceId,OpenMode.ForRead);
            foreach (ObjectId id in space)
            {
                var entity = t.GetObject(id,OpenMode.ForRead) as Entity;
                if (entity == null || !IsVisibleInk(entity,t,layers)) continue;
                var dim = entity as Dimension;
                if (dim != null)
                {
                    UpdateDimension(dim,t);
                    if (dim.Layer == "PARAM_DIM") Dimensions.Add(dim);
                }
                else if (entity is Hatch)
                {
                    int before = Drawing.Count;
                    RecordHatch((Hatch)entity,Drawing);
                    for (int i = before; i < Drawing.Count; i++) IndexDrawingItem(i, Drawing[i].Bounds);
                }
                else
                {
                    int before = Drawing.Count;
                    RecordInk(entity,Drawing);
                    for (int i = before; i < Drawing.Count; i++) IndexDrawingItem(i, Drawing[i].Bounds);
                }
            }
        }

        public void UpdateDimension(Dimension dim,Transaction t)
        {
            var ink = new List<DrawingInk>();
            ReadDimensionInk(dim,t,ink,ink);
            DimensionsInk[dim.ObjectId] = ink;
        }

        public List<DrawingInk> Nearby(Dimension dim, double travel)
        {
            Point3d center = dim.TextPosition;
            double reach = Math.Max(.36,dim.Dimtxt)*2+travel;
            foreach (DrawingInk item in DimensionsInk[dim.ObjectId])
                if (item.Entity is MText || item.Entity is DBText)
                {
                    PaperBox b = item.Bounds;
                    double spread = Math.Max(Math.Max(Math.Abs(b.Left-center.X),Math.Abs(b.Right-center.X)),
                                             Math.Max(Math.Abs(b.Bottom-center.Y),Math.Abs(b.Top-center.Y)));
                    reach = Math.Max(reach,spread+travel+dim.Dimtxt);
                }
            var area = new PaperBox(center.X-reach,center.Y-reach,center.X+reach,center.Y+reach);
            var local = new List<DrawingInk>();
            var seen = new HashSet<int>();
            List<int> huge;
            if (grid.TryGetValue(long.MinValue, out huge))
            {
                foreach (int idx in huge)
                {
                    if (seen.Add(idx) && Drawing[idx].Bounds.Touches(area))
                        local.Add(Drawing[idx]);
                }
            }
            int x0 = (int)Math.Floor(area.Left / CellSize);
            int x1 = (int)Math.Floor(area.Right / CellSize);
            int y0 = (int)Math.Floor(area.Bottom / CellSize);
            int y1 = (int)Math.Floor(area.Top / CellSize);
            for (int gx = x0; gx <= x1; gx++)
                for (int gy = y0; gy <= y1; gy++)
                {
                    List<int> bucket;
                    if (!grid.TryGetValue(CellKey(gx, gy), out bucket)) continue;
                    foreach (int idx in bucket)
                    {
                        if (seen.Add(idx) && Drawing[idx].Bounds.Touches(area))
                            local.Add(Drawing[idx]);
                    }
                }
            foreach (var item in DimensionsInk)
                if (item.Key != dim.ObjectId)
                    foreach (DrawingInk ink in item.Value)
                        if (ink.Bounds.Touches(area)) local.Add(ink);
            return local;
        }
    }

    private static bool ArrangeReadout(Dimension dim, Transaction t, ReadoutScene scene)
    {
        double step = Math.Max(.36,dim.Dimtxt);
        var local = scene.Nearby(dim,step*18);
        int bestScore = AnnotationCollisions(dim,t,local);
        if (bestScore == 0) return false;

        if (!dim.IsWriteEnabled) dim.UpgradeOpen();
        Point3d origin = dim.TextPosition;
        bool defaultPosition = dim.UsingDefaultTextPosition;
        bool inside = dim.Dimtih, outside = dim.Dimtoh;
        bool changedOrientation = false;
        Point3d best = origin;
        var linear = dim as RotatedDimension;
        var along = linear == null ? Vector3d.XAxis
            : new Vector3d(Math.Cos(linear.Rotation),Math.Sin(linear.Rotation),0);
        var across = Vector3d.ZAxis.CrossProduct(along);
        double originalSide = linear != null && (origin-linear.DimLinePoint).DotProduct(across)<0 ? -1 : 1;

        // The nearest open position wins. Keep the original side first
        // and try alongside the dimension before a larger displacement.
        foreach (bool horizontal in (linear == null || (inside && outside) ? new[] {false} : new[] {false,true}))
        {
            if (horizontal) { dim.Dimtih = true; dim.Dimtoh = true; }
            foreach (double distance in new[] {0,.85,1.35,2.0,3.0,4.5,6.5,9.0,13.0,17.0})
            {
                if (distance==0 && !horizontal) continue;
                Vector3d side=across*originalSide;
                Vector3d[] directions=distance==0 ? new[] {side} : new[] {side,-side,along,-along,
                    (side+along)*.7071,(side-along)*.7071,(-side+along)*.7071,(-side-along)*.7071,
                    (side*2+along)*.4472,(side*2-along)*.4472,(-side*2+along)*.4472,(-side*2-along)*.4472};
                foreach (Vector3d direction in directions)
                {
                    var candidate = origin+direction*(distance*step);
                    SetReadout(dim,candidate);
                    int score = AnnotationCollisions(dim,t,local);
                    if (score < bestScore) { best = candidate; bestScore = score; changedOrientation=horizontal; }
                    if (score == 0) break;
                }
                if (bestScore == 0) break;
            }
            if (bestScore == 0) break;
        }
        dim.Dimtih = inside || changedOrientation;
        dim.Dimtoh = outside || changedOrientation;
        SetReadout(dim,best);
        bool moved = changedOrientation || best.DistanceTo(origin)>1e-5;
        // A readout moved past an adjacent dimension keeps a native leader
        // when AutoCAD can draw it without bringing ink back over the text.
        if (Math.Abs((best-origin).DotProduct(across))>1.8*step && dim.Dimtmove==2)
        {
            dim.Dimtmove=1;
            SetReadout(dim,best);
            if (AnnotationCollisions(dim,t,local)>bestScore)
            {
                dim.Dimtmove=2;
                SetReadout(dim,best);
            }
        }
        if (!moved && defaultPosition)
        {
            dim.UsingDefaultTextPosition = true;
            dim.RecomputeDimensionBlock(true);
        }
        scene.UpdateDimension(dim,t);
        return moved;
    }

    private static int[] LayoutDimensionReadouts(Database db, Transaction t, bool adjust = true, bool skipPendingGuides = false)
    {
        GuideMap dimGuides = null;
        if (skipPendingGuides)
        {
            string metaJson = ReadMetadataJson(db, t);
            if (!string.IsNullOrEmpty(metaJson))
                using (JsonDocument jdoc = JsonDocument.Parse(metaJson))
                    dimGuides = LoadGuideMap(jdoc.RootElement);
        }
        var scene = new ReadoutScene(db,t);
        var moved = new HashSet<ObjectId>();
        var pendingIds = new HashSet<ObjectId>();
        if (skipPendingGuides)
        {
            foreach (Dimension dim in scene.Dimensions)
                if (IsGuidePending(db, t, dim, dimGuides)) pendingIds.Add(dim.ObjectId);
        }
        if (adjust)
            for (int pass=0; pass<2; pass++)
            {
                bool any=false;
                foreach (Dimension dim in scene.Dimensions)
                {
                    if (pendingIds.Contains(dim.ObjectId)) continue;
                    if (ArrangeReadout(dim,t,scene)) { any=true; moved.Add(dim.ObjectId); }
                }
                if (!any) break;
            }
        var remaining = new List<string>();
        foreach (Dimension dim in scene.Dimensions)
            if (!pendingIds.Contains(dim.ObjectId) && AnnotationCollisions(dim,t,scene.Nearby(dim,0))>0)
                remaining.Add(dim.Handle.ToString());
        if (remaining.Count>0 && !adjust)
            Application.DocumentManager.MdiActiveDocument.Editor.WriteMessage("\nGBDIM_OVERLAPS {0}\n",String.Join(",",remaining));
        return new[] {scene.Dimensions.Count,moved.Count,remaining.Count,pendingIds.Count};
    }

    [CommandMethod("GBDIMLAYOUT")]
    public void ReflowDimensionReadouts() { ReportDimensionLayout(true); }

    [CommandMethod("GBDIMCHECK")]
    public void VerifyDimensionReadouts() { ReportDimensionLayout(false); }

    private static void ReportDimensionLayout(bool adjust)
    {
        Database current=HostApplicationServices.WorkingDatabase;
        var editor=Application.DocumentManager.MdiActiveDocument.Editor;
        using (Transaction t=current.TransactionManager.StartTransaction())
        {
            int[] stats=LayoutDimensionReadouts(current,t,adjust);
            t.Commit();
            editor.WriteMessage("\nGBDIM_{0} checked={1} moved={2} residual={3}\n",
                adjust ? "LAYOUT" : "CHECK",stats[0],stats[1],stats[2]);
        }
    }
}
