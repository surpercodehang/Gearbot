using System;
using System.Collections.Generic;
using System.IO;
using Autodesk.AutoCAD.ApplicationServices;
using Autodesk.AutoCAD.DatabaseServices;
using Autodesk.AutoCAD.Runtime;
using Application = Autodesk.AutoCAD.ApplicationServices.Core.Application;

[assembly: ExtensionApplication(typeof(GearBotLiveReadouts))]
#if GEARBOT_DESKTOP_READOUTS
[assembly: CommandClass(typeof(GearBotLiveReadouts))]
#endif

public sealed class GearBotLiveReadouts : IExtensionApplication
{
    private readonly HashSet<Document> documents = new HashSet<Document>();
    private readonly HashSet<Database> queued = new HashSet<Database>();
    private readonly HashSet<Database> pendingOnCommand = new HashSet<Database>();
    private readonly HashSet<Database> pendingOnRegen = new HashSet<Database>();
    private readonly Dictionary<Database, int> idleRetries = new Dictionary<Database, int>();
    private bool updating;

    public void Initialize()
    {
        if (Environment.GetEnvironmentVariable("GEARBOT_DISABLE_LIVE_READOUTS")=="1") return;
#if GEARBOT_DESKTOP_READOUTS
        if (String.Equals(Path.GetFileNameWithoutExtension(Environment.GetCommandLineArgs()[0]),
                          "accoreconsole",StringComparison.OrdinalIgnoreCase)) return;
#endif
        var manager = Application.DocumentManager;
        manager.DocumentCreated += DocumentCreated;
        manager.DocumentToBeDestroyed += DocumentClosing;
        foreach (Document document in manager) Attach(document);
        Application.Idle += Idle;
    }

#if GEARBOT_DESKTOP_READOUTS
    [CommandMethod("GBREADOUTSTATUS")]
    public void Status()
    {
        Application.DocumentManager.MdiActiveDocument.Editor.WriteMessage("\nGearBot live readouts active.\n");
    }
#endif

    public void Terminate()
    {
        Application.Idle -= Idle;
        var manager = Application.DocumentManager;
        manager.DocumentCreated -= DocumentCreated;
        manager.DocumentToBeDestroyed -= DocumentClosing;
        foreach (Document document in new List<Document>(documents)) Detach(document);
    }

    private void DocumentCreated(object sender, DocumentCollectionEventArgs args) { Attach(args.Document); }
    private void DocumentClosing(object sender, DocumentCollectionEventArgs args) { Detach(args.Document); }

    private void Attach(Document document)
    {
        if (!documents.Add(document)) return;
        document.Database.ObjectModified += ObjectModified;
        document.CommandEnded += CommandEnded;
    }

    private void Detach(Document document)
    {
        if (!documents.Remove(document)) return;
        document.Database.ObjectModified -= ObjectModified;
        document.CommandEnded -= CommandEnded;
        queued.Remove(document.Database);
        pendingOnCommand.Remove(document.Database);
        pendingOnRegen.Remove(document.Database);
        idleRetries.Remove(document.Database);
    }

    private void ObjectModified(object sender, ObjectEventArgs args)
    {
        // AutoCAD raises this while its transaction is still running.
        // Only queue work; recompute after the parameter editor releases the database.
        var variable = args.DBObject as AssocVariable;
        if (!updating && variable != null && !String.IsNullOrEmpty(variable.Name))
        {
            queued.Add(variable.Database);
            pendingOnRegen.Add(variable.Database);
            idleRetries[variable.Database] = 2;
        }
    }

    private void CommandEnded(object sender, CommandEventArgs args)
    {
        var document = sender as Document;
        if (document == null) return;
        string cmd = args.GlobalCommandName ?? "";
        if (pendingOnCommand.Remove(document.Database))
            queued.Add(document.Database);
        if ((String.Equals(cmd, "DIMREGEN", StringComparison.OrdinalIgnoreCase)
             || String.Equals(cmd, "REGENALL", StringComparison.OrdinalIgnoreCase))
            && pendingOnRegen.Remove(document.Database))
        {
            queued.Add(document.Database);
        }
        Update(document, false);
    }

    private void Idle(object sender, EventArgs args)
    {
        var document = Application.DocumentManager.MdiActiveDocument;
        if (document != null && String.IsNullOrEmpty(document.CommandInProgress)) Update(document, true);
    }

    private void Update(Document document, bool fromIdle)
    {
        Database db = document.Database;
        if (updating || !queued.Remove(db) || document.IsReadOnly) return;
        updating = true;
        try
        {
            int pending;
            int changed;
            using (document.LockDocument())
                changed = ParametricEngine.RefreshLiveReadouts(db, out pending);
            if (pending > 0)
            {
                pendingOnCommand.Add(db);
                int left;
                if (idleRetries.TryGetValue(db, out left) && left > 0)
                {
                    idleRetries[db] = fromIdle ? left - 1 : left;
                    if (!fromIdle || left > 1) queued.Add(db);
                }
            }
            else
            {
                pendingOnCommand.Remove(db);
                idleRetries.Remove(db);
            }
            if (changed > 0)
            {
                document.Editor.Regen();
                if (Environment.GetEnvironmentVariable("GEARBOT_VERIFY_LIVE") == "1")
                    document.Editor.WriteMessage("\nGBPARAM_REFRESH changed={0}\n",changed);
            }
        }
        catch (Autodesk.AutoCAD.Runtime.Exception error)
        {
            if (error.ErrorStatus == ErrorStatus.LockViolation) queued.Add(db);
            else document.Editor.WriteMessage("\nGearBot 尺寸读数刷新失败：{0}\n",error.Message);
        }
        finally { updating = false; }
    }
}

public partial class ParametricEngine
{
    internal static int RefreshLiveReadouts(Database db, out int pending)
    {
        pending = 0;
        using (Transaction t = db.TransactionManager.StartTransaction())
        {
            var dictionary=(DBDictionary)t.GetObject(db.NamedObjectsDictionaryId,OpenMode.ForRead);
            if (!dictionary.Contains(META_DICT_KEY)) return 0;
            int skipped;
            int count = SyncToleranceDimensions(db,t,true,out skipped);
            int skippedAnnot;
            count += SyncBoundAnnotations(db,t,true,out skippedAnnot);
            int[] layout=LayoutDimensionReadouts(db,t,true,true);
            pending = skipped + skippedAnnot + layout[3];
            t.Commit();
            return count+layout[1];
        }
    }
}
