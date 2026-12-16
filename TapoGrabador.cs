using System;
using System.Collections.Generic;
using System.Diagnostics;
using System.Globalization;
using System.IO;
using System.Runtime.InteropServices;
using System.Security.AccessControl;
using System.Security.Principal;
using System.Text;
using System.Threading;

namespace TapoNegocio
{
    internal static class Program
    {
        private const uint ES_CONTINUOUS = 0x80000000;
        private const uint ES_SYSTEM_REQUIRED = 0x00000001;
        private const string GlobalMutexName = @"Global\TapoNegocioGrabadorMutex";

        [DllImport("kernel32.dll", SetLastError = true)]
        private static extern uint SetThreadExecutionState(uint esFlags);

        private static string _lastError = "";
        private static string _lastSavedFile = "";
        private static string _driveStatusText = "";
        private static int _pendingUploads = 0;

        private class UploadTask
        {
            public string fecha;
            public string archivo;
            public string rutaCompleta;
        }

        private static Mutex TryAcquireGlobalMutex(out bool acquired)
        {
            acquired = false;
            MutexSecurity sec = new MutexSecurity();
            SecurityIdentifier everyone = new SecurityIdentifier(WellKnownSidType.WorldSid, null);
            sec.AddAccessRule(new MutexAccessRule(everyone, MutexRights.FullControl, AccessControlType.Allow));

            Mutex m = null;
            try
            {
                bool createdNew;
                m = new Mutex(false, GlobalMutexName, out createdNew, sec);
            }
            catch (UnauthorizedAccessException)
            {
                try
                {
                    m = Mutex.OpenExisting(GlobalMutexName, MutexRights.Synchronize | MutexRights.Modify);
                }
                catch
                {
                    return null;
                }
            }

            try
            {
                acquired = m.WaitOne(0, false);
            }
            catch (AbandonedMutexException)
            {
                acquired = true;
            }

            if (!acquired)
            {
                m.Dispose();
                return null;
            }

            return m;
        }

        [STAThread]
        private static int Main(string[] args)
        {
            TapoConfig initialCfg = TapoCommon.LoadConfig();
            string enCursoDir = Path.Combine(initialCfg.storageRoot, "_en_curso");
            string stopSignalPath = Path.Combine(enCursoDir, "stop.signal");

            if (args != null && args.Length > 0 && string.Equals(args[0], "--stop", StringComparison.OrdinalIgnoreCase))
            {
                try
                {
                    Directory.CreateDirectory(enCursoDir);
                    File.WriteAllText(stopSignalPath, DateTime.Now.ToString("o"));
                }
                catch
                {
                }

                bool stopped = false;
                for (int i = 0; i < 20; i++)
                {
                    bool acquired;
                    using (Mutex m = TryAcquireGlobalMutex(out acquired))
                    {
                        if (acquired && m != null)
                        {
                            stopped = true;
                            try { m.ReleaseMutex(); } catch { }
                            break;
                        }
                    }
                    Thread.Sleep(500);
                }
                return stopped ? 0 : 1;
            }

            bool isNewInstance;
            using (Mutex mutex = TryAcquireGlobalMutex(out isNewInstance))
            {
                if (!isNewInstance || mutex == null)
                {
                    return 0;
                }

                try
                {
                    RunLoop(stopSignalPath);
                }
                finally
                {
                    try { mutex.ReleaseMutex(); } catch { }
                }
            }

            return 0;
        }

        private static void RunLoop(string stopSignalPath)
        {
            TapoConfig cfg = TapoCommon.LoadConfig();
            EnsureDirectories(cfg);

            try
            {
                if (File.Exists(stopSignalPath)) File.Delete(stopSignalPath);
            }
            catch
            {
            }

            Log(cfg, "Grabador iniciado.");

            Process ffmpegProc = null;
            Process uploadProc = null;
            UploadTask currentUpload = null;
            string activeStreamSig = "";
            DateTime lastConfigLoad = DateTime.MinValue;
            DateTime lastFinalize = DateTime.MinValue;
            DateTime lastUploadScan = DateTime.MinValue;
            DateTime lastStatusWrite = DateTime.MinValue;
            DateTime lastDiskCheck = DateTime.MinValue;
            DateTime nextReconnectAfter = DateTime.MinValue;
            DateTime nextUploadRetryAfter = DateTime.MinValue;
            bool sleepPrevented = false;

            try
            {
                while (true)
                {
                    if (File.Exists(stopSignalPath))
                    {
                        Log(cfg, "Senal de detencion recibida.");
                        StopFfmpeg(cfg, ref ffmpegProc);
                        StopUploadProc(ref uploadProc);
                        FinalizeCompletedSegments(cfg, true);
                        try { File.Delete(stopSignalPath); } catch { }
                        break;
                    }

                    DateTime now = DateTime.Now;

                    if ((now - lastConfigLoad).TotalSeconds >= 2)
                    {
                        cfg = TapoCommon.LoadConfig();
                        EnsureDirectories(cfg);
                        lastConfigLoad = now;
                    }

                    string reason;
                    bool shouldRecord = TapoCommon.ShouldRecordNow(cfg, now, out reason);
                    string desiredSig = BuildStreamSignature(cfg);

                    if (ffmpegProc != null && ffmpegProc.HasExited)
                    {
                        int exitCode = 0;
                        try { exitCode = ffmpegProc.ExitCode; } catch { }
                        ffmpegProc.Dispose();
                        ffmpegProc = null;

                        if (shouldRecord)
                        {
                            _lastError = "Reconexión tras corte de cámara (código " + exitCode + ")";
                            Log(cfg, _lastError + ". Esperando 10s para reconectar.");
                            nextReconnectAfter = now.AddSeconds(10);
                        }
                        FinalizeCompletedSegments(cfg, true);
                    }

                    if (shouldRecord)
                    {
                        if (!sleepPrevented)
                        {
                            SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED);
                            sleepPrevented = true;
                        }

                        if (ffmpegProc != null && !string.Equals(activeStreamSig, desiredSig, StringComparison.Ordinal))
                        {
                            Log(cfg, "Configuracion de grabacion modificada. Reiniciando bloque limpiamente.");
                            StopFfmpeg(cfg, ref ffmpegProc);
                            FinalizeCompletedSegments(cfg, true);
                        }

                        if (ffmpegProc == null && now >= nextReconnectAfter)
                        {
                            ffmpegProc = StartFfmpeg(cfg);
                            activeStreamSig = desiredSig;
                            if (ffmpegProc != null)
                            {
                                _lastError = "";
                            }
                            else
                            {
                                nextReconnectAfter = now.AddSeconds(15);
                            }
                        }
                    }
                    else
                    {
                        if (ffmpegProc != null)
                        {
                            Log(cfg, "Deteniendo grabacion: " + reason);
                            StopFfmpeg(cfg, ref ffmpegProc);
                            FinalizeCompletedSegments(cfg, true);
                        }

                        if (sleepPrevented)
                        {
                            SetThreadExecutionState(ES_CONTINUOUS);
                            sleepPrevented = false;
                        }
                    }

                    if ((now - lastFinalize).TotalSeconds >= 5)
                    {
                        FinalizeCompletedSegments(cfg, false);
                        lastFinalize = now;
                    }

                    if (uploadProc != null && uploadProc.HasExited)
                    {
                        int upExit = 1;
                        try { upExit = uploadProc.ExitCode; } catch { }
                        uploadProc.Dispose();
                        uploadProc = null;

                        if (upExit == 0 && currentUpload != null)
                        {
                            MarkUploadSuccessAndSyncCsv(cfg, currentUpload);
                            currentUpload = null;
                            lastUploadScan = DateTime.MinValue;
                        }
                        else
                        {
                            if (currentUpload != null)
                            {
                                Log(cfg, "Error subiendo " + currentUpload.archivo + " a Google Drive (codigo " + upExit + "). Reintento en 60s.");
                            }
                            _driveStatusText = "Google Drive: Reintentando subida (error " + upExit + ")";
                            currentUpload = null;
                            nextUploadRetryAfter = now.AddSeconds(60);
                        }
                    }

                    if (!cfg.driveUploadEnabled)
                    {
                        if (uploadProc != null)
                        {
                            StopUploadProc(ref uploadProc);
                            currentUpload = null;
                        }
                        _driveStatusText = "Google Drive: Desactivado";
                        _pendingUploads = 0;
                    }
                    else if (uploadProc == null && now >= nextUploadRetryAfter && (now - lastUploadScan).TotalSeconds >= 10)
                    {
                        lastUploadScan = now;
                        int pendingCount;
                        UploadTask nextTask;
                        if (TryGetNextPendingUpload(cfg, out pendingCount, out nextTask))
                        {
                            _pendingUploads = pendingCount;
                            if (nextTask != null)
                            {
                                uploadProc = StartRcloneUpload(cfg, nextTask);
                                if (uploadProc != null)
                                {
                                    currentUpload = nextTask;
                                    _driveStatusText = "Google Drive: Subiendo " + nextTask.archivo + " (" + pendingCount + " pendiente(s))";
                                }
                                else
                                {
                                    nextUploadRetryAfter = now.AddSeconds(60);
                                }
                            }
                            else
                            {
                                _driveStatusText = "Google Drive: Al dia (0 pendientes)";
                            }
                        }
                    }
                    else if (uploadProc != null && currentUpload != null)
                    {
                        _driveStatusText = "Google Drive: Subiendo " + currentUpload.archivo;
                    }

                    if ((now - lastDiskCheck).TotalMinutes >= 15)
                    {
                        CleanupUploadedOldFiles(cfg);
                        CheckDiskSpace(cfg);
                        lastDiskCheck = now;
                    }

                    if ((now - lastStatusWrite).TotalSeconds >= 3)
                    {
                        bool isRec = (ffmpegProc != null && !ffmpegProc.HasExited);
                        WriteCurrentStatus(cfg, true, isRec, reason, ffmpegProc);
                        lastStatusWrite = now;
                    }

                    Thread.Sleep(1000);
                }
            }
            finally
            {
                if (ffmpegProc != null)
                {
                    StopFfmpeg(cfg, ref ffmpegProc);
                    FinalizeCompletedSegments(cfg, true);
                }
                StopUploadProc(ref uploadProc);
                if (sleepPrevented)
                {
                    SetThreadExecutionState(ES_CONTINUOUS);
                }
                WriteCurrentStatus(cfg, false, false, "Servicio detenido", null);
                Log(cfg, "Grabador detenido correctamente.");
            }
        }

        private static string BuildStreamSignature(TapoConfig cfg)
        {
            return string.Format("{0}|{1}|{2}|{3}|{4}|{5}|{6}|{7}",
                cfg.cameraIp, cfg.rtspPort, cfg.username, cfg.password,
                cfg.recordStream, cfg.recordAudio, cfg.segmentMinutes, cfg.storageRoot);
        }

        private static void EnsureDirectories(TapoConfig cfg)
        {
            Directory.CreateDirectory(cfg.storageRoot);
            Directory.CreateDirectory(Path.Combine(cfg.storageRoot, "_en_curso"));
            Directory.CreateDirectory(Path.Combine(cfg.storageRoot, "logs"));
        }

        private static Process StartFfmpeg(TapoConfig cfg)
        {
            try
            {
                string ffmpegExe = TapoCommon.ResolveFfmpegPath(cfg);
                if (!File.Exists(ffmpegExe) && ffmpegExe != "ffmpeg.exe")
                {
                    _lastError = "No se encontró ffmpeg.exe en " + ffmpegExe;
                    Log(cfg, _lastError);
                    return null;
                }

                string rtspUrl = TapoCommon.BuildRtspUrl(cfg, cfg.recordStream);
                int segSeconds = Math.Max(60, cfg.segmentMinutes * 60);
                string enCursoDir = Path.Combine(cfg.storageRoot, "_en_curso");
                string outPattern = Path.Combine(enCursoDir, "seg_%Y-%m-%d_%H-%M-%S.ts");

                string audioArgs = cfg.recordAudio
                    ? "-map 0:a:0? -c:a aac -b:a 64k -ar 16000"
                    : "-an";

                string args = string.Format(
                    "-hide_banner -nostats -loglevel error -rtsp_transport tcp -timeout 10000000 -use_wallclock_as_timestamps 1 -fflags +genpts -i \"{0}\" -map 0:v:0 -c:v copy {1} -f segment -segment_time {2} -segment_atclocktime 1 -reset_timestamps 1 -strftime 1 -segment_format mpegts -flush_packets 1 \"{3}\"",
                    rtspUrl, audioArgs, segSeconds, outPattern);

                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = ffmpegExe;
                psi.Arguments = args;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardInput = true;
                psi.RedirectStandardOutput = false;
                psi.RedirectStandardError = false;
                psi.WorkingDirectory = enCursoDir;

                Process p = Process.Start(psi);
                Log(cfg, "Grabacion iniciada (PID " + p.Id + ", bloques de " + cfg.segmentMinutes + " min, stream=" + cfg.recordStream + ").");
                return p;
            }
            catch (Exception ex)
            {
                _lastError = "Error iniciando FFmpeg: " + ex.Message;
                Log(cfg, _lastError);
                return null;
            }
        }

        private static void StopFfmpeg(TapoConfig cfg, ref Process p)
        {
            if (p == null) return;
            try
            {
                if (!p.HasExited)
                {
                    try
                    {
                        p.StandardInput.WriteLine("q");
                        p.StandardInput.Flush();
                    }
                    catch
                    {
                    }

                    if (!p.WaitForExit(8000))
                    {
                        Log(cfg, "FFmpeg no respondio al cierre suave; terminando proceso.");
                        try { p.Kill(); } catch { }
                        p.WaitForExit(3000);
                    }
                }
            }
            catch (Exception ex)
            {
                Log(cfg, "Error deteniendo FFmpeg: " + ex.Message);
            }
            finally
            {
                try { p.Dispose(); } catch { }
                p = null;
            }
        }

        private static void FinalizeCompletedSegments(TapoConfig cfg, bool afterStop)
        {
            string enCursoDir = Path.Combine(cfg.storageRoot, "_en_curso");
            if (!Directory.Exists(enCursoDir)) return;

            List<string> fileList = new List<string>();
            fileList.AddRange(Directory.GetFiles(enCursoDir, "seg_*.ts"));
            fileList.AddRange(Directory.GetFiles(enCursoDir, "seg_*.mp4"));
            fileList.Sort(StringComparer.OrdinalIgnoreCase);

            for (int i = 0; i < fileList.Count; i++)
            {
                string filePath = fileList[i];
                try
                {
                    FileInfo fi = new FileInfo(filePath);
                    if (!fi.Exists) continue;
                    if (!afterStop && (DateTime.Now - fi.LastWriteTime).TotalSeconds < 4.0)
                    {
                        continue;
                    }

                    if (!CanOpenExclusive(filePath))
                    {
                        continue;
                    }

                    if (fi.Length < 15360)
                    {
                        Log(cfg, "Descartando fragmento vacio: " + fi.Name + " (" + fi.Length + " bytes)");
                        File.Delete(filePath);
                        continue;
                    }

                    DateTime startTime = ParseStartTime(fi.Name, fi.CreationTime);
                    DateTime endTime = fi.LastWriteTime;
                    if (endTime < startTime) endTime = startTime;

                    string dayStr = startTime.ToString("yyyy-MM-dd");
                    string dayFolder = Path.Combine(cfg.storageRoot, dayStr);
                    Directory.CreateDirectory(dayFolder);

                    string baseName = string.Format("caja_{0:yyyy-MM-dd}_{0:HH-mm-ss}_a_{1:HH-mm-ss}", startTime, endTime);
                    string destPath = Path.Combine(dayFolder, baseName + ".mp4");
                    int suffix = 1;
                    while (File.Exists(destPath))
                    {
                        destPath = Path.Combine(dayFolder, baseName + "_" + suffix + ".mp4");
                        suffix++;
                    }

                    if (string.Equals(Path.GetExtension(filePath), ".ts", StringComparison.OrdinalIgnoreCase))
                    {
                        if (!RemuxTsToMp4(cfg, filePath, destPath))
                        {
                            continue;
                        }
                    }
                    else
                    {
                        File.Move(filePath, destPath);
                    }

                    long bytes = new FileInfo(destPath).Length;
                    _lastSavedFile = Path.GetFileName(destPath);

                    AppendCsvIndexes(cfg, dayFolder, dayStr, startTime, endTime, bytes, destPath);
                    Log(cfg, "Bloque guardado: " + destPath + " (" + Math.Round(bytes / 1048576.0, 2).ToString(CultureInfo.InvariantCulture) + " MB)");
                }
                catch (Exception ex)
                {
                    Log(cfg, "Error finalizando " + Path.GetFileName(filePath) + ": " + ex.Message);
                }
            }
        }

        private static bool RemuxTsToMp4(TapoConfig cfg, string tsPath, string destMp4Path)
        {
            string tmpMp4 = destMp4Path + ".tmp.mp4";
            try
            {
                string ffmpegExe = TapoCommon.ResolveFfmpegPath(cfg);
                string args = string.Format(
                    "-hide_banner -nostats -loglevel error -err_detect ignore_err -fflags +genpts -i \"{0}\" -map 0:v:0 -c:v copy -map 0:a:0? -c:a copy -movflags +faststart -y \"{1}\"",
                    tsPath, tmpMp4);

                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = ffmpegExe;
                psi.Arguments = args;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = false;
                psi.RedirectStandardError = false;

                int exitCode = 1;
                using (Process p = Process.Start(psi))
                {
                    if (p != null)
                    {
                        if (!p.WaitForExit(120000))
                        {
                            try { p.Kill(); } catch { }
                            exitCode = -1;
                        }
                        else
                        {
                            exitCode = p.ExitCode;
                        }
                    }
                }

                if (exitCode == 0 && File.Exists(tmpMp4) && new FileInfo(tmpMp4).Length > 10240)
                {
                    if (File.Exists(destMp4Path)) File.Delete(destMp4Path);
                    File.Move(tmpMp4, destMp4Path);
                    File.Delete(tsPath);
                    return true;
                }

                if (File.Exists(tmpMp4)) File.Delete(tmpMp4);
                string backupDir = Path.Combine(cfg.storageRoot, "logs");
                Directory.CreateDirectory(backupDir);
                string rescuePath = Path.Combine(backupDir, "recuperar_" + Path.GetFileName(tsPath));
                if (File.Exists(rescuePath)) File.Delete(rescuePath);
                File.Move(tsPath, rescuePath);
                Log(cfg, "Error reempaquetando " + Path.GetFileName(tsPath) + " (codigo " + exitCode + "). Guardado en " + rescuePath);
                return false;
            }
            catch (Exception ex)
            {
                try { if (File.Exists(tmpMp4)) File.Delete(tmpMp4); } catch { }
                Log(cfg, "Excepcion reempaquetando " + Path.GetFileName(tsPath) + ": " + ex.Message);
                return false;
            }
        }

        private static bool CanOpenExclusive(string path)
        {
            try
            {
                using (FileStream fs = new FileStream(path, FileMode.Open, FileAccess.ReadWrite, FileShare.None))
                {
                    return fs.Length >= 0;
                }
            }
            catch
            {
                return false;
            }
        }

        private static DateTime ParseStartTime(string fileName, DateTime fallback)
        {
            // seg_YYYY-MM-DD_HH-mm-ss.mp4
            string name = Path.GetFileNameWithoutExtension(fileName);
            if (name.StartsWith("seg_", StringComparison.OrdinalIgnoreCase))
            {
                string stamp = name.Substring(4);
                DateTime parsed;
                if (DateTime.TryParseExact(stamp, "yyyy-MM-dd_HH-mm-ss", CultureInfo.InvariantCulture, DateTimeStyles.None, out parsed))
                {
                    return parsed;
                }
            }
            return fallback;
        }

        private static void AppendCsvIndexes(TapoConfig cfg, string dayFolder, string dayStr, DateTime startTime, DateTime endTime, long bytes, string destPath)
        {
            string header = "fecha,hora_inicio,hora_fin,duracion_min,tamano_mb,calidad,audio,archivo,ruta_completa,subido_drive,analizado_ia";
            double durMin = Math.Max(0.0, (endTime - startTime).TotalMinutes);
            double sizeMb = bytes / 1048576.0;
            string calidad = (cfg.recordStream == "stream1") ? "2K (stream1)" : "360p (stream2)";
            string audio = cfg.recordAudio ? "SI" : "NO";
            string fileName = Path.GetFileName(destPath);

            string row = string.Format(
                CultureInfo.InvariantCulture,
                "{0},{1},{2},{3:F2},{4:F2},{5},{6},{7},{8},{9},{10}",
                CsvEscape(dayStr),
                CsvEscape(startTime.ToString("HH:mm:ss")),
                CsvEscape(endTime.ToString("HH:mm:ss")),
                durMin,
                sizeMb,
                CsvEscape(calidad),
                CsvEscape(audio),
                CsvEscape(fileName),
                CsvEscape(destPath),
                "PENDIENTE",
                "PENDIENTE");

            string dayCsv = Path.Combine(dayFolder, "indice_" + dayStr + ".csv");
            string mainCsv = Path.Combine(cfg.storageRoot, "indice_general.csv");

            AppendCsvLine(dayCsv, header, row);
            AppendCsvLine(mainCsv, header, row);
        }

        private static void AppendCsvLine(string csvPath, string header, string row)
        {
            bool exists = File.Exists(csvPath);
            using (StreamWriter sw = new StreamWriter(csvPath, true, new UTF8Encoding(true)))
            {
                if (!exists) sw.WriteLine(header);
                sw.WriteLine(row);
            }
        }

        private static string CsvEscape(string val)
        {
            if (val == null) return "";
            if (val.IndexOfAny(new[] { ',', '"', '\r', '\n' }) >= 0)
            {
                return "\"" + val.Replace("\"", "\"\"") + "\"";
            }
            return val;
        }

        private static void StopUploadProc(ref Process p)
        {
            if (p == null) return;
            try
            {
                if (!p.HasExited)
                {
                    try { p.Kill(); } catch { }
                    p.WaitForExit(3000);
                }
            }
            catch
            {
            }
            finally
            {
                try { p.Dispose(); } catch { }
                p = null;
            }
        }

        private static bool TryGetNextPendingUpload(TapoConfig cfg, out int pendingCount, out UploadTask nextTask)
        {
            pendingCount = 0;
            nextTask = null;
            string mainCsv = Path.Combine(cfg.storageRoot, "indice_general.csv");
            if (!File.Exists(mainCsv))
            {
                return true;
            }

            try
            {
                string[] lines = File.ReadAllLines(mainCsv, Encoding.UTF8);
                for (int i = 1; i < lines.Length; i++)
                {
                    if (string.IsNullOrEmpty(lines[i])) continue;
                    List<string> cols = ParseCsvLine(lines[i]);
                    if (cols.Count < 10) continue;

                    string status = (cols[9] ?? "").Trim().ToUpperInvariant();
                    if (status != "PENDIENTE") continue;

                    string fecha = cols[0].Trim();
                    string archivo = cols[7].Trim();
                    string ruta = cols[8].Trim();

                    if (!File.Exists(ruta))
                    {
                        UpdateCsvRowStatus(cfg, mainCsv, archivo, "NO_ENCONTRADO");
                        string dayCsv = Path.Combine(cfg.storageRoot, fecha, "indice_" + fecha + ".csv");
                        if (File.Exists(dayCsv)) UpdateCsvRowStatus(cfg, dayCsv, archivo, "NO_ENCONTRADO");
                        Log(cfg, "Archivo local faltante para subida a Drive: " + ruta);
                        continue;
                    }

                    pendingCount++;
                    if (nextTask == null)
                    {
                        nextTask = new UploadTask();
                        nextTask.fecha = fecha;
                        nextTask.archivo = archivo;
                        nextTask.rutaCompleta = ruta;
                    }
                }
                return true;
            }
            catch (Exception ex)
            {
                Log(cfg, "Error leyendo cola de subida CSV: " + ex.Message);
                return false;
            }
        }

        private static Process StartRcloneUpload(TapoConfig cfg, UploadTask task)
        {
            try
            {
                string rcloneExe = cfg.rclonePath;
                string rcloneConf = cfg.rcloneConfigPath;
                if (string.IsNullOrEmpty(rcloneExe) || !File.Exists(rcloneExe))
                {
                    _driveStatusText = "Google Drive: Falta rclone.exe";
                    return null;
                }
                if (string.IsNullOrEmpty(rcloneConf) || !File.Exists(rcloneConf))
                {
                    _driveStatusText = "Google Drive: Falta vincular cuenta (rclone.conf)";
                    return null;
                }

                string remoteBase = (cfg.rcloneRemoteFolder ?? "gdrive:Grabaciones_Negocio").TrimEnd('/');
                string remoteDest = remoteBase + "/" + task.fecha + "/" + task.archivo;

                string args = string.Format(
                    "--config \"{0}\" copyto \"{1}\" \"{2}\" --transfers 1 --checkers 1 --drive-chunk-size 16M --buffer-size 8M --contimeout 15s --timeout 60s --retries 2 --low-level-retries 3 -q",
                    rcloneConf, task.rutaCompleta, remoteDest);

                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = rcloneExe;
                psi.Arguments = args;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;
                psi.RedirectStandardOutput = false;
                psi.RedirectStandardError = false;

                Process p = Process.Start(psi);
                try { p.PriorityClass = ProcessPriorityClass.BelowNormal; } catch { }
                Log(cfg, "Subiendo a Google Drive: " + task.archivo + " -> " + remoteDest);
                return p;
            }
            catch (Exception ex)
            {
                _driveStatusText = "Google Drive: Error iniciando subida";
                Log(cfg, "Error iniciando rclone: " + ex.Message);
                return null;
            }
        }

        private static void MarkUploadSuccessAndSyncCsv(TapoConfig cfg, UploadTask task)
        {
            string mainCsv = Path.Combine(cfg.storageRoot, "indice_general.csv");
            string dayCsv = Path.Combine(cfg.storageRoot, task.fecha, "indice_" + task.fecha + ".csv");

            UpdateCsvRowStatus(cfg, mainCsv, task.archivo, "SI");
            if (File.Exists(dayCsv)) UpdateCsvRowStatus(cfg, dayCsv, task.archivo, "SI");

            Log(cfg, "Subido a Google Drive OK: " + task.archivo);

            string remoteBase = (cfg.rcloneRemoteFolder ?? "gdrive:Grabaciones_Negocio").TrimEnd('/');
            if (File.Exists(dayCsv))
            {
                UploadSmallFile(cfg, dayCsv, remoteBase + "/" + task.fecha + "/indice_" + task.fecha + ".csv");
            }
            if (File.Exists(mainCsv))
            {
                UploadSmallFile(cfg, mainCsv, remoteBase + "/indice_general.csv");
            }
        }

        private static void UploadSmallFile(TapoConfig cfg, string localPath, string remoteDest)
        {
            try
            {
                string args = string.Format(
                    "--config \"{0}\" copyto \"{1}\" \"{2}\" --contimeout 15s --timeout 30s --retries 2 -q",
                    cfg.rcloneConfigPath, localPath, remoteDest);

                ProcessStartInfo psi = new ProcessStartInfo();
                psi.FileName = cfg.rclonePath;
                psi.Arguments = args;
                psi.UseShellExecute = false;
                psi.CreateNoWindow = true;

                using (Process p = Process.Start(psi))
                {
                    if (p != null && !p.WaitForExit(25000))
                    {
                        try { p.Kill(); } catch { }
                    }
                }
            }
            catch (Exception ex)
            {
                Log(cfg, "Aviso subiendo CSV a Drive: " + ex.Message);
            }
        }

        private static void UpdateCsvRowStatus(TapoConfig cfg, string csvPath, string archivo, string newStatus)
        {
            try
            {
                if (!File.Exists(csvPath)) return;
                string[] lines = File.ReadAllLines(csvPath, Encoding.UTF8);
                bool changed = false;
                for (int i = 1; i < lines.Length; i++)
                {
                    if (string.IsNullOrEmpty(lines[i])) continue;
                    List<string> cols = ParseCsvLine(lines[i]);
                    if (cols.Count < 10) continue;
                    if (string.Equals(cols[7].Trim(), archivo, StringComparison.OrdinalIgnoreCase))
                    {
                        cols[9] = newStatus;
                        lines[i] = FormatCsvLine(cols);
                        changed = true;
                    }
                }
                if (changed)
                {
                    string tmp = csvPath + ".tmp";
                    File.WriteAllLines(tmp, lines, new UTF8Encoding(true));
                    File.Replace(tmp, csvPath, null);
                }
            }
            catch (Exception ex)
            {
                Log(cfg, "Error actualizando CSV " + csvPath + ": " + ex.Message);
            }
        }

        private static List<string> ParseCsvLine(string line)
        {
            List<string> fields = new List<string>();
            if (line == null) return fields;
            StringBuilder sb = new StringBuilder();
            bool inQuotes = false;
            for (int i = 0; i < line.Length; i++)
            {
                char c = line[i];
                if (inQuotes)
                {
                    if (c == '"')
                    {
                        if (i + 1 < line.Length && line[i + 1] == '"')
                        {
                            sb.Append('"');
                            i++;
                        }
                        else
                        {
                            inQuotes = false;
                        }
                    }
                    else
                    {
                        sb.Append(c);
                    }
                }
                else
                {
                    if (c == '"')
                    {
                        inQuotes = true;
                    }
                    else if (c == ',')
                    {
                        fields.Add(sb.ToString());
                        sb.Length = 0;
                    }
                    else
                    {
                        sb.Append(c);
                    }
                }
            }
            fields.Add(sb.ToString());
            return fields;
        }

        private static string FormatCsvLine(List<string> fields)
        {
            StringBuilder sb = new StringBuilder();
            for (int i = 0; i < fields.Count; i++)
            {
                if (i > 0) sb.Append(',');
                sb.Append(CsvEscape(fields[i]));
            }
            return sb.ToString();
        }

        private static void CleanupUploadedOldFiles(TapoConfig cfg)
        {
            if (!cfg.driveUploadEnabled) return;
            try
            {
                int days = Math.Max(1, cfg.retentionDaysAfterUpload);
                DateTime cutoff = DateTime.Now.Date.AddDays(-days);
                string mainCsv = Path.Combine(cfg.storageRoot, "indice_general.csv");
                if (File.Exists(mainCsv))
                {
                    string[] lines = File.ReadAllLines(mainCsv, Encoding.UTF8);
                    for (int i = 1; i < lines.Length; i++)
                    {
                        if (string.IsNullOrEmpty(lines[i])) continue;
                        List<string> cols = ParseCsvLine(lines[i]);
                        if (cols.Count < 10) continue;
                        if (!string.Equals(cols[9].Trim(), "SI", StringComparison.OrdinalIgnoreCase)) continue;

                        DateTime fileDate;
                        if (!DateTime.TryParseExact(cols[0].Trim(), "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out fileDate))
                        {
                            continue;
                        }
                        if (fileDate < cutoff)
                        {
                            string ruta = cols[8].Trim();
                            if (File.Exists(ruta))
                            {
                                File.Delete(ruta);
                                Log(cfg, "Limpieza automatica (" + days + " dias, confirmado en Drive): " + ruta);
                            }
                        }
                    }
                }

                string[] dirs = Directory.GetDirectories(cfg.storageRoot);
                for (int i = 0; i < dirs.Length; i++)
                {
                    string name = Path.GetFileName(dirs[i]);
                    DateTime d;
                    if (DateTime.TryParseExact(name, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out d) && d < cutoff)
                    {
                        if (Directory.GetFiles(dirs[i], "*.mp4").Length == 0)
                        {
                            Directory.Delete(dirs[i], true);
                            Log(cfg, "Carpeta diaria antigua eliminada (ya respaldada en Drive): " + dirs[i]);
                        }
                    }
                }
            }
            catch (Exception ex)
            {
                Log(cfg, "Error en limpieza automatica de 7 dias: " + ex.Message);
            }
        }

        private static void CheckDiskSpace(TapoConfig cfg)
        {
            try
            {
                double freeGb = TapoCommon.GetFreeDiskGB(cfg.storageRoot);
                if (freeGb <= 0 || freeGb >= cfg.minFreeDiskGB) return;

                string today = DateTime.Now.ToString("yyyy-MM-dd");
                string[] dirs = Directory.GetDirectories(cfg.storageRoot);
                List<string> dayDirs = new List<string>();
                for (int i = 0; i < dirs.Length; i++)
                {
                    string name = Path.GetFileName(dirs[i]);
                    DateTime d;
                    if (name != today && DateTime.TryParseExact(name, "yyyy-MM-dd", CultureInfo.InvariantCulture, DateTimeStyles.None, out d))
                    {
                        dayDirs.Add(dirs[i]);
                    }
                }
                dayDirs.Sort(StringComparer.Ordinal);

                for (int i = 0; i < dayDirs.Count; i++)
                {
                    if (TapoCommon.GetFreeDiskGB(cfg.storageRoot) >= cfg.minFreeDiskGB) break;
                    Log(cfg, "Espacio libre bajo (" + freeGb + " GB). Eliminando carpeta antigua: " + dayDirs[i]);
                    Directory.Delete(dayDirs[i], true);
                }
            }
            catch (Exception ex)
            {
                Log(cfg, "Error verificando espacio en disco: " + ex.Message);
            }
        }

        private static void WriteCurrentStatus(TapoConfig cfg, bool serviceRunning, bool isRecording, string reason, Process ffmpegProc)
        {
            RecorderStatus st = new RecorderStatus();
            st.updatedAt = DateTime.Now.ToString("yyyy-MM-dd HH:mm:ss");
            st.serviceRunning = serviceRunning;
            st.isRecording = isRecording;
            st.manualOverride = (cfg.manualOverride ?? "AUTO").ToUpperInvariant();
            if (!serviceRunning)
            {
                st.statusText = "DETENIDO";
            }
            else if (isRecording)
            {
                st.statusText = "GRABANDO EN ESTE MOMENTO";
            }
            else if (st.manualOverride == "FORCE_OFF")
            {
                st.statusText = "PAUSADO MANUALMENTE";
            }
            else
            {
                st.statusText = "EN ESPERA DE HORARIO";
            }

            st.reason = reason;
            st.currentSegmentFile = GetLatestInProgressName(cfg);
            st.blocksToday = CountBlocksToday(cfg);
            st.freeDiskGB = TapoCommon.GetFreeDiskGB(cfg.storageRoot);
            st.lastError = _lastError;
            st.lastSavedFile = _lastSavedFile;
            st.ffmpegPid = (ffmpegProc != null && !ffmpegProc.HasExited) ? ffmpegProc.Id : 0;
            st.driveStatusText = _driveStatusText;
            st.pendingUploads = _pendingUploads;

            TapoCommon.WriteStatus(cfg.storageRoot, st);
        }

        private static string GetLatestInProgressName(TapoConfig cfg)
        {
            try
            {
                string dir = Path.Combine(cfg.storageRoot, "_en_curso");
                List<string> files = new List<string>();
                files.AddRange(Directory.GetFiles(dir, "seg_*.ts"));
                files.AddRange(Directory.GetFiles(dir, "seg_*.mp4"));
                if (files.Count == 0) return "";
                files.Sort(StringComparer.OrdinalIgnoreCase);
                return Path.GetFileName(files[files.Count - 1]);
            }
            catch
            {
                return "";
            }
        }

        private static int CountBlocksToday(TapoConfig cfg)
        {
            try
            {
                string dayDir = Path.Combine(cfg.storageRoot, DateTime.Now.ToString("yyyy-MM-dd"));
                if (!Directory.Exists(dayDir)) return 0;
                return Directory.GetFiles(dayDir, "*.mp4").Length;
            }
            catch
            {
                return 0;
            }
        }

        private static void Log(TapoConfig cfg, string message)
        {
            try
            {
                string logDir = Path.Combine(cfg.storageRoot, "logs");
                Directory.CreateDirectory(logDir);
                string logPath = Path.Combine(logDir, "grabador.log");
                string line = string.Format("[{0:yyyy-MM-dd HH:mm:ss}] {1}", DateTime.Now, message);
                File.AppendAllText(logPath, line + Environment.NewLine, Encoding.UTF8);
            }
            catch
            {
            }
        }
    }
}
