using System;
using System.Collections.Generic;
using System.Globalization;
using System.IO;
using System.Text;
using System.Web.Script.Serialization;

namespace TapoNegocio
{
    public class TapoConfig
    {
        public string cameraIp { get; set; }
        public int rtspPort { get; set; }
        public string username { get; set; }
        public string password { get; set; }
        public string recordStream { get; set; }
        public string liveStream { get; set; }
        public bool recordAudio { get; set; }
        public int segmentMinutes { get; set; }
        public string storageRoot { get; set; }
        public int minFreeDiskGB { get; set; }
        public bool driveUploadEnabled { get; set; }
        public int retentionDaysAfterUpload { get; set; }
        public string manualOverride { get; set; }
        public string ffmpegPath { get; set; }
        public string vlcPath { get; set; }
        public string rclonePath { get; set; }
        public string rcloneConfigPath { get; set; }
        public string rcloneRemoteFolder { get; set; }
        public string weekdayStart { get; set; }
        public string weekdayEnd { get; set; }
        public bool saturday24h { get; set; }
        public bool sunday24h { get; set; }

        public TapoConfig()
        {
            cameraIp = "192.168.100.53";
            rtspPort = 554;
            username = "";
            password = "";
            recordStream = "stream1";
            liveStream = "stream1";
            recordAudio = true;
            segmentMinutes = 30;
            storageRoot = @"D:\Grabaciones_Negocio";
            minFreeDiskGB = 20;
            driveUploadEnabled = false;
            retentionDaysAfterUpload = 7;
            manualOverride = "AUTO";
            ffmpegPath = "";
            vlcPath = @"C:\Program Files\VideoLAN\VLC\vlc.exe";
            rclonePath = @"D:\Grabaciones_Negocio\_app\rclone.exe";
            rcloneConfigPath = @"D:\Grabaciones_Negocio\_app\rclone.conf";
            rcloneRemoteFolder = "gdrive:Grabaciones_Negocio";
            weekdayStart = "05:30";
            weekdayEnd = "22:30";
            saturday24h = true;
            sunday24h = true;
        }
    }

    public class RecorderStatus
    {
        public string updatedAt { get; set; }
        public bool serviceRunning { get; set; }
        public bool isRecording { get; set; }
        public string manualOverride { get; set; }
        public string statusText { get; set; }
        public string reason { get; set; }
        public string currentSegmentFile { get; set; }
        public int blocksToday { get; set; }
        public double freeDiskGB { get; set; }
        public string lastError { get; set; }
        public string lastSavedFile { get; set; }
        public int ffmpegPid { get; set; }
        public string driveStatusText { get; set; }
        public int pendingUploads { get; set; }

        public RecorderStatus()
        {
            updatedAt = "";
            serviceRunning = false;
            isRecording = false;
            manualOverride = "AUTO";
            statusText = "Sin iniciar";
            reason = "";
            currentSegmentFile = "";
            blocksToday = 0;
            freeDiskGB = 0;
            lastError = "";
            lastSavedFile = "";
            ffmpegPid = 0;
            driveStatusText = "";
            pendingUploads = 0;
        }
    }

    public static class TapoCommon
    {
        public static string BaseDir
        {
            get { return AppDomain.CurrentDomain.BaseDirectory; }
        }

        public static string ConfigFilePath
        {
            get
            {
                string sharedCfg = @"D:\Grabaciones_Negocio\_app\config.json";
                if (File.Exists(sharedCfg)) return sharedCfg;
                return Path.Combine(BaseDir, "config.json");
            }
        }

        public static string StatusFileName
        {
            get { return "estado_actual.json"; }
        }

        public static TapoConfig LoadConfig()
        {
            return LoadConfig(ConfigFilePath);
        }

        public static TapoConfig LoadConfig(string path)
        {
            TapoConfig cfg = new TapoConfig();
            try
            {
                if (!File.Exists(path)) return cfg;
                string json = File.ReadAllText(path, Encoding.UTF8);
                JavaScriptSerializer ser = new JavaScriptSerializer();
                TapoConfig loaded = ser.Deserialize<TapoConfig>(json);
                if (loaded != null)
                {
                    if (string.IsNullOrEmpty(loaded.storageRoot)) loaded.storageRoot = @"D:\Grabaciones_Negocio";
                    if (string.IsNullOrEmpty(loaded.recordStream)) loaded.recordStream = "stream1";
                    if (string.IsNullOrEmpty(loaded.liveStream)) loaded.liveStream = "stream1";
                    if (string.IsNullOrEmpty(loaded.manualOverride)) loaded.manualOverride = "AUTO";
                    if (string.IsNullOrEmpty(loaded.weekdayStart)) loaded.weekdayStart = "05:30";
                    if (string.IsNullOrEmpty(loaded.weekdayEnd)) loaded.weekdayEnd = "22:30";
                    if (string.IsNullOrEmpty(loaded.rclonePath)) loaded.rclonePath = @"D:\Grabaciones_Negocio\_app\rclone.exe";
                    if (string.IsNullOrEmpty(loaded.rcloneConfigPath)) loaded.rcloneConfigPath = @"D:\Grabaciones_Negocio\_app\rclone.conf";
                    if (string.IsNullOrEmpty(loaded.rcloneRemoteFolder)) loaded.rcloneRemoteFolder = "gdrive:Grabaciones_Negocio";
                    if (loaded.rtspPort <= 0) loaded.rtspPort = 554;
                    if (loaded.segmentMinutes < 1) loaded.segmentMinutes = 30;
                    if (loaded.minFreeDiskGB < 5) loaded.minFreeDiskGB = 20;
                    cfg = loaded;
                }
            }
            catch
            {
            }
            return cfg;
        }

        public static void SaveConfig(TapoConfig cfg)
        {
            SaveConfig(ConfigFilePath, cfg);
        }

        public static void SaveConfig(string path, TapoConfig cfg)
        {
            JavaScriptSerializer ser = new JavaScriptSerializer();
            string raw = ser.Serialize(cfg);
            string pretty = FormatJson(raw);
            string tmp = path + ".tmp";
            File.WriteAllText(tmp, pretty, new UTF8Encoding(false));
            if (File.Exists(path))
            {
                File.Replace(tmp, path, null);
            }
            else
            {
                File.Move(tmp, path);
            }

            try
            {
                if (!string.IsNullOrEmpty(cfg.storageRoot))
                {
                    string sharedAppDir = Path.Combine(cfg.storageRoot, "_app");
                    string sharedCfgPath = Path.Combine(sharedAppDir, "config.json");
                    if (Directory.Exists(sharedAppDir) &&
                        !string.Equals(Path.GetFullPath(path), Path.GetFullPath(sharedCfgPath), StringComparison.OrdinalIgnoreCase))
                    {
                        File.Copy(path, sharedCfgPath, true);
                    }
                }

                string localCfgPath = Path.Combine(BaseDir, "config.json");
                if (!string.Equals(Path.GetFullPath(path), Path.GetFullPath(localCfgPath), StringComparison.OrdinalIgnoreCase) &&
                    Directory.Exists(BaseDir))
                {
                    File.Copy(path, localCfgPath, true);
                }
            }
            catch
            {
            }
        }

        public static RecorderStatus ReadStatus(string storageRoot)
        {
            RecorderStatus st = new RecorderStatus();
            try
            {
                string path = Path.Combine(storageRoot, StatusFileName);
                if (!File.Exists(path)) return st;
                string json = File.ReadAllText(path, Encoding.UTF8);
                JavaScriptSerializer ser = new JavaScriptSerializer();
                RecorderStatus loaded = ser.Deserialize<RecorderStatus>(json);
                if (loaded != null) st = loaded;
            }
            catch
            {
            }
            return st;
        }

        public static void WriteStatus(string storageRoot, RecorderStatus st)
        {
            try
            {
                if (!Directory.Exists(storageRoot)) Directory.CreateDirectory(storageRoot);
                string path = Path.Combine(storageRoot, StatusFileName);
                string tmp = path + ".tmp";
                JavaScriptSerializer ser = new JavaScriptSerializer();
                string pretty = FormatJson(ser.Serialize(st));
                File.WriteAllText(tmp, pretty, new UTF8Encoding(false));
                if (File.Exists(path))
                {
                    File.Replace(tmp, path, null);
                }
                else
                {
                    File.Move(tmp, path);
                }
            }
            catch
            {
            }
        }

        public static string BuildRtspUrl(TapoConfig cfg, string streamName)
        {
            string user = Uri.EscapeDataString(cfg.username ?? "");
            string pass = Uri.EscapeDataString(cfg.password ?? "");
            string stream = string.IsNullOrEmpty(streamName) ? "stream1" : streamName.Trim();
            return string.Format("rtsp://{0}:{1}@{2}:{3}/{4}", user, pass, cfg.cameraIp, cfg.rtspPort, stream);
        }

        public static string ResolveFfmpegPath(TapoConfig cfg)
        {
            if (cfg != null && !string.IsNullOrEmpty(cfg.ffmpegPath) && File.Exists(cfg.ffmpegPath))
            {
                return cfg.ffmpegPath;
            }

            string baseFfmpeg = Path.Combine(BaseDir, "ffmpeg.exe");
            if (File.Exists(baseFfmpeg)) return baseFfmpeg;

            string root = (cfg != null && !string.IsNullOrEmpty(cfg.storageRoot)) ? cfg.storageRoot : @"D:\Grabaciones_Negocio";
            string sharedFfmpeg = Path.Combine(root, @"_app\ffmpeg.exe");
            if (File.Exists(sharedFfmpeg)) return sharedFfmpeg;

            string localApp = Environment.GetFolderPath(Environment.SpecialFolder.LocalApplicationData);
            string linkPath = Path.Combine(localApp, @"Microsoft\WinGet\Links\ffmpeg.exe");
            if (File.Exists(linkPath)) return linkPath;

            string pkgRoot = Path.Combine(localApp, @"Microsoft\WinGet\Packages");
            if (Directory.Exists(pkgRoot))
            {
                try
                {
                    string[] dirs = Directory.GetDirectories(pkgRoot, "Gyan.FFmpeg*");
                    for (int i = 0; i < dirs.Length; i++)
                    {
                        string[] hits = Directory.GetFiles(dirs[i], "ffmpeg.exe", SearchOption.AllDirectories);
                        if (hits.Length > 0) return hits[0];
                    }
                }
                catch
                {
                }
            }

            return "ffmpeg.exe";
        }

        public static bool TryParseTimeOfDay(string text, out TimeSpan result)
        {
            return TimeSpan.TryParseExact((text ?? "").Trim(), new[] { @"hh\:mm", @"h\:mm", @"hh\:mm\:ss" }, CultureInfo.InvariantCulture, out result);
        }

        public static bool ShouldRecordNow(TapoConfig cfg, DateTime now, out string reason)
        {
            string mode = (cfg.manualOverride ?? "AUTO").Trim().ToUpperInvariant();
            if (mode == "FORCE_ON")
            {
                reason = "Grabación manual forzada";
                return true;
            }
            if (mode == "FORCE_OFF")
            {
                reason = "Pausado manualmente";
                return false;
            }

            if (now.DayOfWeek == DayOfWeek.Saturday && cfg.saturday24h)
            {
                reason = "Horario Sábado (24 horas)";
                return true;
            }
            if (now.DayOfWeek == DayOfWeek.Sunday && cfg.sunday24h)
            {
                reason = "Horario Domingo (24 horas)";
                return true;
            }

            TimeSpan start;
            TimeSpan end;
            if (!TryParseTimeOfDay(cfg.weekdayStart, out start)) start = new TimeSpan(5, 30, 0);
            if (!TryParseTimeOfDay(cfg.weekdayEnd, out end)) end = new TimeSpan(22, 30, 0);

            TimeSpan t = now.TimeOfDay;
            bool inWindow;
            if (start <= end)
            {
                inWindow = (t >= start && t < end);
            }
            else
            {
                inWindow = (t >= start || t < end);
            }

            string rango = string.Format("{0:hh\\:mm} a {1:hh\\:mm}", start, end);
            if (inWindow)
            {
                reason = "Horario diario (" + rango + ")";
                return true;
            }

            reason = "Fuera de horario (activo " + rango + ")";
            return false;
        }

        public static double GetFreeDiskGB(string path)
        {
            try
            {
                string root = Path.GetPathRoot(path);
                if (string.IsNullOrEmpty(root)) return 0;
                DriveInfo di = new DriveInfo(root);
                return Math.Round(di.AvailableFreeSpace / (1024.0 * 1024.0 * 1024.0), 1);
            }
            catch
            {
                return 0;
            }
        }

        public static string FormatJson(string json)
        {
            if (string.IsNullOrEmpty(json)) return "{}";
            StringBuilder sb = new StringBuilder();
            bool inQuotes = false;
            bool escaped = false;
            int indent = 0;

            for (int i = 0; i < json.Length; i++)
            {
                char ch = json[i];
                if (escaped)
                {
                    sb.Append(ch);
                    escaped = false;
                    continue;
                }
                if (ch == '\\' && inQuotes)
                {
                    sb.Append(ch);
                    escaped = true;
                    continue;
                }
                if (ch == '"')
                {
                    sb.Append(ch);
                    inQuotes = !inQuotes;
                    continue;
                }
                if (inQuotes)
                {
                    sb.Append(ch);
                    continue;
                }

                if (ch == '{' || ch == '[')
                {
                    sb.Append(ch);
                    sb.AppendLine();
                    indent++;
                    sb.Append(new string(' ', indent * 2));
                }
                else if (ch == '}' || ch == ']')
                {
                    sb.AppendLine();
                    indent = Math.Max(0, indent - 1);
                    sb.Append(new string(' ', indent * 2));
                    sb.Append(ch);
                }
                else if (ch == ',')
                {
                    sb.Append(ch);
                    sb.AppendLine();
                    sb.Append(new string(' ', indent * 2));
                }
                else if (ch == ':')
                {
                    sb.Append(": ");
                }
                else if (!char.IsWhiteSpace(ch))
                {
                    sb.Append(ch);
                }
            }
            sb.AppendLine();
            return sb.ToString();
        }
    }
}
