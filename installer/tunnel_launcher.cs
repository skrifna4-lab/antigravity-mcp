using System;
using System.Diagnostics;
using System.IO;
using System.Security.Cryptography;
using System.Text;
using System.Threading;

namespace AntigravityTunnelLauncher
{
    internal static class Program
    {
        private static string ComputeHash12(string value)
        {
            using (SHA256 sha = SHA256.Create())
            {
                byte[] bytes = sha.ComputeHash(Encoding.UTF8.GetBytes(value));
                StringBuilder sb = new StringBuilder(12);
                for (int i = 0; i < 6; i++)
                {
                    sb.Append(bytes[i].ToString("x2"));
                }
                return sb.ToString();
            }
        }

        private static string ResolveCloudflared(string baseDir)
        {
            string pathHint = Path.Combine(baseDir, "cloudflared.path");
            if (File.Exists(pathHint))
            {
                string candidate = File.ReadAllText(pathHint, Encoding.UTF8).Trim();
                if (!string.IsNullOrEmpty(candidate) && File.Exists(candidate))
                {
                    return candidate;
                }
            }

            string[] candidates = new[]
            {
                Path.Combine(baseDir, "cloudflared.exe"),
                @"C:\Program Files (x86)\cloudflared\cloudflared.exe",
                @"C:\Program Files\cloudflared\cloudflared.exe",
            };
            foreach (string c in candidates)
            {
                if (File.Exists(c))
                {
                    return c;
                }
            }

            return "cloudflared.exe";
        }

        [STAThread]
        private static int Main()
        {
            string baseDir = AppDomain.CurrentDomain.BaseDirectory.TrimEnd('\\');
            string cfgYml = Path.Combine(baseDir, "config.yml");
            if (!File.Exists(cfgYml))
            {
                return 1;
            }

            string mutexName = @"Local\AntigravityTunnel_" + ComputeHash12(baseDir.ToLowerInvariant());
            bool createdNew;
            using (Mutex mutex = new Mutex(true, mutexName, out createdNew))
            {
                if (!createdNew)
                {
                    return 0;
                }

                string logsDir = Path.Combine(baseDir, "logs");
                Directory.CreateDirectory(logsDir);
                string logFile = Path.Combine(logsDir, "tunnel.log");
                string pidFile = Path.Combine(baseDir, "tunnel.pid");
                try
                {
                    File.WriteAllText(pidFile, Process.GetCurrentProcess().Id.ToString(), Encoding.UTF8);
                }
                catch
                {
                }

                while (File.Exists(cfgYml))
                {
                    string cfBin = ResolveCloudflared(baseDir);
                    ProcessStartInfo psi = new ProcessStartInfo
                    {
                        FileName = cfBin,
                        Arguments = string.Format("tunnel --config \"{0}\" --logfile \"{1}\" run", cfgYml, logFile),
                        WorkingDirectory = baseDir,
                        UseShellExecute = false,
                        CreateNoWindow = true,
                        WindowStyle = ProcessWindowStyle.Hidden,
                        RedirectStandardInput = true,
                    };

                    try
                    {
                        using (Process proc = Process.Start(psi))
                        {
                            if (proc != null)
                            {
                                try
                                {
                                    proc.StandardInput.Close();
                                }
                                catch
                                {
                                }
                                proc.WaitForExit();
                            }
                        }
                    }
                    catch
                    {
                    }

                    Thread.Sleep(5000);
                }
            }

            return 0;
        }
    }
}
