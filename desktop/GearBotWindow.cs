using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Runtime.InteropServices;
using System.Text;
using System.Threading.Tasks;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class GearBotWindow
{
    // The launcher may use a guest Chrome window on a machine without WebView2.
    private const int RuntimeMissing = 42;
    private const int SwRestore = 9;
    private const int HResultErrorBusy = unchecked((int)0x800700AA);

    private delegate bool EnumWindowsProc(IntPtr hWnd, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();

    [DllImport("user32.dll")]
    private static extern bool EnumWindows(EnumWindowsProc lpEnumFunc, IntPtr lParam);

    [DllImport("user32.dll")]
    private static extern uint GetWindowThreadProcessId(IntPtr hWnd, out uint pid);

    [DllImport("user32.dll", CharSet = CharSet.Unicode)]
    private static extern int GetWindowText(IntPtr hWnd, StringBuilder lpString, int nMaxCount);

    [DllImport("user32.dll")]
    private static extern bool IsWindowVisible(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool IsIconic(IntPtr hWnd);

    [DllImport("user32.dll")]
    private static extern bool ShowWindow(IntPtr hWnd, int nCmdShow);

    [DllImport("user32.dll")]
    private static extern bool SetForegroundWindow(IntPtr hWnd);

    private static IntPtr FindMainWindow(uint targetPid)
    {
        var fallback = IntPtr.Zero;
        var matched = IntPtr.Zero;
        EnumWindows(delegate(IntPtr hWnd, IntPtr lParam)
        {
            uint pid;
            GetWindowThreadProcessId(hWnd, out pid);
            if (pid != targetPid || !IsWindowVisible(hWnd)) return true;
            var title = new StringBuilder(128);
            GetWindowText(hWnd, title, title.Capacity);
            var text = title.ToString();
            if (string.Equals(text, "GearBot", StringComparison.OrdinalIgnoreCase))
            {
                matched = hWnd;
                return false;
            }
            if (fallback == IntPtr.Zero && text.Length > 0) fallback = hWnd;
            return true;
        }, IntPtr.Zero);
        return matched != IntPtr.Zero ? matched : fallback;
    }

    private static int FocusProcess(string pidText)
    {
        uint pid;
        if (!uint.TryParse(pidText, out pid) || pid == 0) return 1;
        try
        {
            var hWnd = FindMainWindow(pid);
            if (hWnd == IntPtr.Zero) return 1;
            if (IsIconic(hWnd)) ShowWindow(hWnd, SwRestore);
            SetForegroundWindow(hWnd);
            return 0;
        }
        catch
        {
            return 1;
        }
    }

    private static string SessionRootFor(string baseUserDataFolder)
    {
        var full = Path.GetFullPath(baseUserDataFolder.TrimEnd('\\', '/'));
        var parent = Path.GetDirectoryName(full);
        var name = Path.GetFileName(full);
        if (string.IsNullOrEmpty(name)) name = "WebView2";
        return Path.Combine(string.IsNullOrEmpty(parent) ? full : parent, name + "-sessions");
    }

    private static void TryCleanupDirectory(string path)
    {
        if (string.IsNullOrEmpty(path)) return;
        try
        {
            if (Directory.Exists(path)) Directory.Delete(path, true);
        }
        catch
        {
        }
    }

    private static void CleanupStaleSessions(string baseUserDataFolder)
    {
        try
        {
            var root = SessionRootFor(baseUserDataFolder);
            if (!Directory.Exists(root)) return;
            foreach (var dir in Directory.GetDirectories(root, "session-*"))
            {
                TryCleanupDirectory(dir);
            }
        }
        catch
        {
        }
    }

    [STAThread]
    private static int Main(string[] args)
    {
        if (args.Length >= 2 && string.Equals(args[0], "--focus", StringComparison.OrdinalIgnoreCase))
        {
            return FocusProcess(args[1]);
        }

        Uri page;
        if (args.Length < 2 || !Uri.TryCreate(args[0], UriKind.Absolute, out page)
            || page.Scheme != "http" || page.Host != "127.0.0.1") return 1;

        SetProcessDPIAware();
        Application.EnableVisualStyles();
        Application.SetCompatibleTextRenderingDefault(false);
        try
        {
            CoreWebView2Environment.GetAvailableBrowserVersionString();
        }
        catch (WebView2RuntimeNotFoundException)
        {
            if (args.Length == 2)
                MessageBox.Show("请安装 Microsoft Edge WebView2 Runtime 后重新打开 GearBot。", "GearBot");
            return RuntimeMissing;
        }

        CleanupStaleSessions(args[1]);

        string fallbackFolder = null;
        WebView2 activeView = null;
        using (var window = new Form())
        {
            activeView = new WebView2();
            window.Text = "GearBot";
            window.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            window.AutoScaleMode = AutoScaleMode.Dpi;
            window.Size = new Size(1120, 760);
            window.StartPosition = FormStartPosition.CenterScreen;
            activeView.Dock = DockStyle.Fill;
            window.Controls.Add(activeView);
            window.Shown += async delegate
            {
                try
                {
                    for (var attempt = 0; attempt < 4; attempt++)
                    {
                        var useFallback = attempt == 3;
                        var folderPath = args[1];
                        if (useFallback)
                        {
                            var root = SessionRootFor(args[1]);
                            fallbackFolder = Path.Combine(root,
                                string.Format("session-{0}-{1}", Process.GetCurrentProcess().Id,
                                    Guid.NewGuid().ToString("N").Substring(0, 8)));
                            Directory.CreateDirectory(fallbackFolder);
                            folderPath = fallbackFolder;
                        }
                        var retryBusy = false;
                        try
                        {
                            var options = new CoreWebView2EnvironmentOptions
                            {
                                AllowSingleSignOnUsingOSPrimaryAccount = false
                            };
                            var env = await CoreWebView2Environment.CreateAsync(null, folderPath, options);
                            if (window.IsDisposed) return;
                            await activeView.EnsureCoreWebView2Async(env);
                            if (window.IsDisposed) return;
                            break;
                        }
                        catch (COMException ex)
                        {
                            if (ex.HResult != HResultErrorBusy || useFallback) throw;
                            retryBusy = true;
                        }
                        if (retryBusy)
                        {
                            if (window.IsDisposed) return;
                            window.Controls.Remove(activeView);
                            activeView.Dispose();
                            activeView = new WebView2();
                            activeView.Dock = DockStyle.Fill;
                            window.Controls.Add(activeView);
                            await Task.Delay(500);
                            if (window.IsDisposed) return;
                        }
                    }

                    activeView.CoreWebView2.Settings.IsPasswordAutosaveEnabled = false;
                    activeView.CoreWebView2.Settings.IsGeneralAutofillEnabled = false;
                    activeView.CoreWebView2.Settings.IsStatusBarEnabled = false;
                    activeView.CoreWebView2.NewWindowRequested += (sender, e) => e.Handled = true;
                    activeView.CoreWebView2.Navigate(page.AbsoluteUri);
                }
                catch (Exception error)
                {
                    if (window.IsDisposed) return;
                    MessageBox.Show(window, "工作台窗口启动失败。\n" + error.Message, "GearBot",
                        MessageBoxButtons.OK, MessageBoxIcon.Error);
                    window.Close();
                }
            };
            Application.Run(window);
            if (activeView != null && !activeView.IsDisposed) activeView.Dispose();
        }
        TryCleanupDirectory(fallbackFolder);
        return 0;
    }
}
