using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

internal static class EchoBridgeLauncher
{
    [STAThread]
    private static int Main()
    {
        string home = AppDomain.CurrentDomain.BaseDirectory;
        try
        {
            var start = new ProcessStartInfo {
                FileName = Path.Combine(home, "runtime", "pythonw.exe"),
                Arguments = "-m echobridge run",
                WorkingDirectory = home,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            start.EnvironmentVariables["ECHOBRIDGE_HOME"] = home;
            using (var process = Process.Start(start))
            {
                process.WaitForExit();
                if (process.ExitCode == 0) return 0;
                MessageBox.Show("EchoBridge 启动失败。详情请查看 logs\\app.log。", "EchoBridge",
                    MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }
        catch (Exception error)
        {
            MessageBox.Show("请完整解压 EchoBridge 后再启动。\n\n" + error.Message, "EchoBridge",
                MessageBoxButtons.OK, MessageBoxIcon.Error);
        }
        return 1;
    }
}
