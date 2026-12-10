using System;
using System.Drawing;
using System.Runtime.InteropServices;
using System.Windows.Forms;
using Microsoft.Web.WebView2.Core;
using Microsoft.Web.WebView2.WinForms;

internal static class GearBotWindow
{
    // The launcher may use a guest Chrome window on a machine without WebView2.
    private const int RuntimeMissing = 42;

    [DllImport("user32.dll")]
    private static extern bool SetProcessDPIAware();

    [STAThread]
    private static int Main(string[] args)
    {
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

        using (var window = new Form())
        using (var view = new WebView2())
        {
            window.Text = "GearBot";
            window.Icon = Icon.ExtractAssociatedIcon(Application.ExecutablePath);
            window.AutoScaleMode = AutoScaleMode.Dpi;
            window.Size = new Size(1120, 760);
            window.StartPosition = FormStartPosition.CenterScreen;
            view.Dock = DockStyle.Fill;
            window.Controls.Add(view);
            window.Shown += async delegate
            {
                try
                {
                    var options = new CoreWebView2EnvironmentOptions
                    {
                        AllowSingleSignOnUsingOSPrimaryAccount = false
                    };
                    var env = await CoreWebView2Environment.CreateAsync(null, args[1], options);
                    if (window.IsDisposed) return;
                    await view.EnsureCoreWebView2Async(env);
                    if (window.IsDisposed) return;
                    view.CoreWebView2.Settings.IsPasswordAutosaveEnabled = false;
                    view.CoreWebView2.Settings.IsGeneralAutofillEnabled = false;
                    view.CoreWebView2.Settings.IsStatusBarEnabled = false;
                    view.CoreWebView2.NewWindowRequested += (sender, e) => e.Handled = true;
                    view.CoreWebView2.Navigate(page.AbsoluteUri);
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
        }
        return 0;
    }
}
