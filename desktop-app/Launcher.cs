using System;
using System.Diagnostics;
using System.IO;
using System.Windows.Forms;

static class Program
{
    private const string EmbeddedProjectRoot = @"C:\Users\Kamer\.gemini\antigravity\scratch\gta6-shorts-bot";

    [STAThread]
    static void Main(string[] args)
    {
        try
        {
            string exeDir = AppDomain.CurrentDomain.BaseDirectory;
            string root = FindProjectRoot(exeDir);
            if (root == null)
            {
                root = PromptForProjectRoot();
            }
            if (root == null)
            {
                return;
            }

            string pythonw = Path.Combine(root, ".venv", "Scripts", "pythonw.exe");
            string python = Path.Combine(root, ".venv", "Scripts", "python.exe");
            string runner = File.Exists(pythonw) ? pythonw : python;

            var psi = new ProcessStartInfo
            {
                FileName = runner,
                Arguments = "-m gta6_shorts.desktop_app",
                WorkingDirectory = root,
                UseShellExecute = false,
                CreateNoWindow = true
            };
            Process.Start(psi);
        }
        catch (Exception ex)
        {
            MessageBox.Show(
                "Failed to start Viral Shorts Command Center:\n\n" + ex.Message,
                "Viral Shorts Bot — Command Center",
                MessageBoxButtons.OK,
                MessageBoxIcon.Error
            );
        }
    }

    static bool IsValidProjectRoot(string dir)
    {
        if (string.IsNullOrWhiteSpace(dir)) return false;
        return File.Exists(Path.Combine(dir, ".venv", "Scripts", "python.exe"))
            || File.Exists(Path.Combine(dir, ".venv", "Scripts", "pythonw.exe"));
    }

    static string SavedRootConfigPath()
    {
        string appData = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
        return Path.Combine(appData, "ViralShortsDashboard", "project_root.txt");
    }

    static string FindProjectRoot(string startDir)
    {
        // 1. Check parent folders from where the .exe is located (portable mode)
        DirectoryInfo cur = new DirectoryInfo(startDir);
        for (int i = 0; i < 5 && cur != null; i++)
        {
            if (IsValidProjectRoot(cur.FullName)) return cur.FullName;
            cur = cur.Parent;
        }

        // 2. Check optional environment variable
        string envRoot = Environment.GetEnvironmentVariable("GTA6_SHORTS_BOT_ROOT");
        if (IsValidProjectRoot(envRoot)) return envRoot;

        // 3. Check saved user selection in %LOCALAPPDATA%
        string cfg = SavedRootConfigPath();
        if (File.Exists(cfg))
        {
            string saved = File.ReadAllText(cfg).Trim();
            if (IsValidProjectRoot(saved)) return saved;
        }

        // 4. Check known installed project path (works even if .exe is copied to Desktop/Downloads)
        if (IsValidProjectRoot(EmbeddedProjectRoot)) return EmbeddedProjectRoot;

        string userProfile = Environment.GetFolderPath(Environment.SpecialFolder.UserProfile);
        string fallback = Path.Combine(userProfile, ".gemini", "antigravity", "scratch", "gta6-shorts-bot");
        if (IsValidProjectRoot(fallback)) return fallback;

        return null;
    }

    static string PromptForProjectRoot()
    {
        using (var dlg = new FolderBrowserDialog())
        {
            dlg.Description = "Select your gta6-shorts-bot project folder (containing .venv)";
            dlg.ShowNewFolderButton = false;
            if (dlg.ShowDialog() == DialogResult.OK && IsValidProjectRoot(dlg.SelectedPath))
            {
                string cfg = SavedRootConfigPath();
                Directory.CreateDirectory(Path.GetDirectoryName(cfg));
                File.WriteAllText(cfg, dlg.SelectedPath);
                return dlg.SelectedPath;
            }
        }
        MessageBox.Show(
            "Could not locate a valid gta6-shorts-bot folder containing .venv\\Scripts\\python.exe.",
            "Viral Shorts Bot — Command Center",
            MessageBoxButtons.OK,
            MessageBoxIcon.Error
        );
        return null;
    }
}
