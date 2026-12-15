using System;
using System.Diagnostics;
using System.Drawing;
using System.IO;
using System.Reflection;
using System.Threading;
using System.Windows.Forms;

namespace TapoNegocio
{
    public class PanelForm : Form
    {
        private TapoConfig _cfg;

        private Panel _statusCard;
        private Label _lblStateTitle;
        private Label _lblStateReason;
        private Label _lblMetrics;
        private Label _lblLastInfo;
        private Button _btnServiceToggle;

        private ComboBox _cmbLiveQuality;
        private Button _btnWatchLive;

        private Button _btnModeAuto;
        private Button _btnModeForceOn;
        private Button _btnModeForceOff;
        private Button _btnOpenFolder;
        private Button _btnOpenCsv;

        private TextBox _txtStart;
        private TextBox _txtEnd;
        private CheckBox _chkSat24;
        private CheckBox _chkSun24;
        private NumericUpDown _numMinutes;
        private ComboBox _cmbRecQuality;
        private CheckBox _chkAudio;
        private TextBox _txtIp;
        private TextBox _txtUser;
        private TextBox _txtPass;
        private CheckBox _chkShowPass;
        private CheckBox _chkDriveUpload;

        private Button _btnSaveConfig;
        private Button _btnShortcuts;

        private System.Windows.Forms.Timer _refreshTimer;

        public PanelForm()
        {
            _cfg = TapoCommon.LoadConfig();
            InitializeUi();
            LoadConfigToControls();
            RefreshStatus();
        }

        private void InitializeUi()
        {
            Text = "Tapo C210 - Control de Cámara y Grabaciones";
            ClientSize = new Size(650, 650);
            FormBorderStyle = FormBorderStyle.FixedSingle;
            MaximizeBox = false;
            StartPosition = FormStartPosition.CenterScreen;
            BackColor = Color.FromArgb(244, 246, 250);
            Font = new Font("Segoe UI", 9.5f);

            // 1. Tarjeta de Estado
            _statusCard = CreateCard(16, 14, 618, 126);
            Controls.Add(_statusCard);

            _lblStateTitle = new Label();
            _lblStateTitle.Location = new Point(16, 12);
            _lblStateTitle.Size = new Size(420, 26);
            _lblStateTitle.Font = new Font("Segoe UI", 12f, FontStyle.Bold);
            _lblStateTitle.Text = "● Verificando estado...";
            _statusCard.Controls.Add(_lblStateTitle);

            _btnServiceToggle = new Button();
            _btnServiceToggle.Location = new Point(448, 12);
            _btnServiceToggle.Size = new Size(154, 30);
            _btnServiceToggle.FlatStyle = FlatStyle.Flat;
            _btnServiceToggle.BackColor = Color.FromArgb(235, 239, 245);
            _btnServiceToggle.Text = "Iniciar Grabador";
            _btnServiceToggle.Click += OnServiceToggleClick;
            _statusCard.Controls.Add(_btnServiceToggle);

            _lblStateReason = new Label();
            _lblStateReason.Location = new Point(18, 42);
            _lblStateReason.Size = new Size(584, 22);
            _lblStateReason.ForeColor = Color.FromArgb(70, 80, 95);
            _lblStateReason.Text = "";
            _statusCard.Controls.Add(_lblStateReason);

            _lblMetrics = new Label();
            _lblMetrics.Location = new Point(18, 68);
            _lblMetrics.Size = new Size(584, 22);
            _lblMetrics.ForeColor = Color.FromArgb(40, 50, 65);
            _lblMetrics.Text = "";
            _statusCard.Controls.Add(_lblMetrics);

            _lblLastInfo = new Label();
            _lblLastInfo.Location = new Point(18, 93);
            _lblLastInfo.Size = new Size(584, 22);
            _lblLastInfo.ForeColor = Color.FromArgb(95, 105, 120);
            _lblLastInfo.Text = "";
            _statusCard.Controls.Add(_lblLastInfo);

            // 2. Vista en Vivo
            Panel liveCard = CreateCard(16, 152, 618, 86);
            Controls.Add(liveCard);

            Label lblLiveTitle = CreateSectionTitle("Vista en Vivo (Live Stream)", 16, 10);
            liveCard.Controls.Add(lblLiveTitle);

            Label lblLiveQ = new Label();
            lblLiveQ.Location = new Point(16, 44);
            lblLiveQ.Size = new Size(110, 24);
            lblLiveQ.Text = "Calidad en vivo:";
            liveCard.Controls.Add(lblLiveQ);

            _cmbLiveQuality = new ComboBox();
            _cmbLiveQuality.Location = new Point(128, 40);
            _cmbLiveQuality.Size = new Size(215, 26);
            _cmbLiveQuality.DropDownStyle = ComboBoxStyle.DropDownList;
            _cmbLiveQuality.Items.Add("Alta definición 2K (stream1)");
            _cmbLiveQuality.Items.Add("Ligera fluida (stream2)");
            liveCard.Controls.Add(_cmbLiveQuality);

            _btnWatchLive = new Button();
            _btnWatchLive.Location = new Point(362, 34);
            _btnWatchLive.Size = new Size(240, 36);
            _btnWatchLive.FlatStyle = FlatStyle.Flat;
            _btnWatchLive.FlatAppearance.BorderSize = 0;
            _btnWatchLive.BackColor = Color.FromArgb(25, 118, 210);
            _btnWatchLive.ForeColor = Color.White;
            _btnWatchLive.Font = new Font("Segoe UI", 10f, FontStyle.Bold);
            _btnWatchLive.Text = "Ver Cámara en Vivo (VLC)";
            _btnWatchLive.Click += OnWatchLiveClick;
            liveCard.Controls.Add(_btnWatchLive);

            // 3. Modo de Grabación y Carpetas
            Panel modeCard = CreateCard(16, 250, 618, 124);
            Controls.Add(modeCard);

            Label lblModeTitle = CreateSectionTitle("Modo de Grabación y Archivos", 16, 10);
            modeCard.Controls.Add(lblModeTitle);

            _btnModeAuto = CreateModeButton("Automático (Horario)", 16, 38, 188);
            _btnModeAuto.Click += delegate { ChangeMode("AUTO"); };
            modeCard.Controls.Add(_btnModeAuto);

            _btnModeForceOn = CreateModeButton("Grabar Ahora (Manual)", 214, 38, 190);
            _btnModeForceOn.Click += delegate { ChangeMode("FORCE_ON"); };
            modeCard.Controls.Add(_btnModeForceOn);

            _btnModeForceOff = CreateModeButton("Pausar Grabación", 414, 38, 188);
            _btnModeForceOff.Click += delegate { ChangeMode("FORCE_OFF"); };
            modeCard.Controls.Add(_btnModeForceOff);

            _btnOpenFolder = new Button();
            _btnOpenFolder.Location = new Point(16, 80);
            _btnOpenFolder.Size = new Size(330, 32);
            _btnOpenFolder.FlatStyle = FlatStyle.Flat;
            _btnOpenFolder.BackColor = Color.FromArgb(238, 242, 247);
            _btnOpenFolder.Text = @"Abrir Carpeta de Grabaciones (D:\Grabaciones_Negocio)";
            _btnOpenFolder.Click += OnOpenFolderClick;
            modeCard.Controls.Add(_btnOpenFolder);

            _btnOpenCsv = new Button();
            _btnOpenCsv.Location = new Point(358, 80);
            _btnOpenCsv.Size = new Size(244, 32);
            _btnOpenCsv.FlatStyle = FlatStyle.Flat;
            _btnOpenCsv.BackColor = Color.FromArgb(238, 242, 247);
            _btnOpenCsv.Text = "Abrir Tabla Índice (.csv)";
            _btnOpenCsv.Click += OnOpenCsvClick;
            modeCard.Controls.Add(_btnOpenCsv);

            // 4. Configuración
            Panel cfgCard = CreateCard(16, 386, 618, 250);
            Controls.Add(cfgCard);

            Label lblCfgTitle = CreateSectionTitle("Configuración de Horarios, Calidad y Cámara", 16, 10);
            cfgCard.Controls.Add(lblCfgTitle);

            Label lblWeek = new Label();
            lblWeek.Location = new Point(16, 42);
            lblWeek.Size = new Size(140, 22);
            lblWeek.Text = "Lunes a Viernes de:";
            cfgCard.Controls.Add(lblWeek);

            _txtStart = new TextBox();
            _txtStart.Location = new Point(158, 39);
            _txtStart.Size = new Size(58, 24);
            cfgCard.Controls.Add(_txtStart);

            Label lblTo = new Label();
            lblTo.Location = new Point(222, 42);
            lblTo.Size = new Size(22, 22);
            lblTo.Text = "a";
            lblTo.TextAlign = ContentAlignment.MiddleCenter;
            cfgCard.Controls.Add(lblTo);

            _txtEnd = new TextBox();
            _txtEnd.Location = new Point(248, 39);
            _txtEnd.Size = new Size(58, 24);
            cfgCard.Controls.Add(_txtEnd);

            _chkSat24 = new CheckBox();
            _chkSat24.Location = new Point(328, 41);
            _chkSat24.Size = new Size(135, 24);
            _chkSat24.Text = "Sábado 24 horas";
            cfgCard.Controls.Add(_chkSat24);

            _chkSun24 = new CheckBox();
            _chkSun24.Location = new Point(468, 41);
            _chkSun24.Size = new Size(140, 24);
            _chkSun24.Text = "Domingo 24 horas";
            cfgCard.Controls.Add(_chkSun24);

            Label lblMin = new Label();
            lblMin.Location = new Point(16, 78);
            lblMin.Size = new Size(140, 22);
            lblMin.Text = "Duración por bloque:";
            cfgCard.Controls.Add(lblMin);

            _numMinutes = new NumericUpDown();
            _numMinutes.Location = new Point(158, 75);
            _numMinutes.Size = new Size(58, 24);
            _numMinutes.Minimum = 5;
            _numMinutes.Maximum = 120;
            cfgCard.Controls.Add(_numMinutes);

            Label lblMinUnit = new Label();
            lblMinUnit.Location = new Point(220, 78);
            lblMinUnit.Size = new Size(35, 22);
            lblMinUnit.Text = "min";
            cfgCard.Controls.Add(lblMinUnit);

            Label lblRecQ = new Label();
            lblRecQ.Location = new Point(265, 78);
            lblRecQ.Size = new Size(65, 22);
            lblRecQ.Text = "Calidad:";
            cfgCard.Controls.Add(lblRecQ);

            _cmbRecQuality = new ComboBox();
            _cmbRecQuality.Location = new Point(328, 74);
            _cmbRecQuality.Size = new Size(158, 26);
            _cmbRecQuality.DropDownStyle = ComboBoxStyle.DropDownList;
            _cmbRecQuality.Items.Add("Alta 2K (stream1)");
            _cmbRecQuality.Items.Add("Ligera (stream2)");
            cfgCard.Controls.Add(_cmbRecQuality);

            _chkAudio = new CheckBox();
            _chkAudio.Location = new Point(496, 76);
            _chkAudio.Size = new Size(112, 24);
            _chkAudio.Text = "Grabar audio";
            cfgCard.Controls.Add(_chkAudio);

            Label lblIp = new Label();
            lblIp.Location = new Point(16, 118);
            lblIp.Size = new Size(85, 22);
            lblIp.Text = "IP cámara:";
            cfgCard.Controls.Add(lblIp);

            _txtIp = new TextBox();
            _txtIp.Location = new Point(102, 115);
            _txtIp.Size = new Size(125, 24);
            cfgCard.Controls.Add(_txtIp);

            Label lblUser = new Label();
            lblUser.Location = new Point(242, 118);
            lblUser.Size = new Size(60, 22);
            lblUser.Text = "Usuario:";
            cfgCard.Controls.Add(lblUser);

            _txtUser = new TextBox();
            _txtUser.Location = new Point(304, 115);
            _txtUser.Size = new Size(105, 24);
            cfgCard.Controls.Add(_txtUser);

            Label lblPass = new Label();
            lblPass.Location = new Point(422, 118);
            lblPass.Size = new Size(46, 22);
            lblPass.Text = "Clave:";
            cfgCard.Controls.Add(lblPass);

            _txtPass = new TextBox();
            _txtPass.Location = new Point(470, 115);
            _txtPass.Size = new Size(132, 24);
            _txtPass.UseSystemPasswordChar = true;
            cfgCard.Controls.Add(_txtPass);

            _chkShowPass = new CheckBox();
            _chkShowPass.Location = new Point(470, 142);
            _chkShowPass.Size = new Size(135, 22);
            _chkShowPass.Text = "Mostrar clave";
            _chkShowPass.CheckedChanged += delegate { _txtPass.UseSystemPasswordChar = !_chkShowPass.Checked; };
            cfgCard.Controls.Add(_chkShowPass);

            _chkDriveUpload = new CheckBox();
            _chkDriveUpload.Location = new Point(16, 150);
            _chkDriveUpload.Size = new Size(442, 24);
            _chkDriveUpload.ForeColor = Color.FromArgb(40, 50, 65);
            _chkDriveUpload.Text = "Subir automáticamente a Google Drive (limpia copia local a los 7 días)";
            cfgCard.Controls.Add(_chkDriveUpload);

            _btnSaveConfig = new Button();
            _btnSaveConfig.Location = new Point(16, 192);
            _btnSaveConfig.Size = new Size(280, 38);
            _btnSaveConfig.FlatStyle = FlatStyle.Flat;
            _btnSaveConfig.FlatAppearance.BorderSize = 0;
            _btnSaveConfig.BackColor = Color.FromArgb(30, 136, 75);
            _btnSaveConfig.ForeColor = Color.White;
            _btnSaveConfig.Font = new Font("Segoe UI", 9.5f, FontStyle.Bold);
            _btnSaveConfig.Text = "Guardar Configuración";
            _btnSaveConfig.Click += OnSaveConfigClick;
            cfgCard.Controls.Add(_btnSaveConfig);

            _btnShortcuts = new Button();
            _btnShortcuts.Location = new Point(312, 192);
            _btnShortcuts.Size = new Size(290, 38);
            _btnShortcuts.FlatStyle = FlatStyle.Flat;
            _btnShortcuts.BackColor = Color.FromArgb(238, 242, 247);
            _btnShortcuts.Text = "Crear Accesos Directos en el Escritorio";
            _btnShortcuts.Click += OnCreateShortcutsClick;
            cfgCard.Controls.Add(_btnShortcuts);

            _refreshTimer = new System.Windows.Forms.Timer();
            _refreshTimer.Interval = 2000;
            _refreshTimer.Tick += delegate { RefreshStatus(); };
            _refreshTimer.Start();
        }

        private Panel CreateCard(int x, int y, int w, int h)
        {
            Panel p = new Panel();
            p.Location = new Point(x, y);
            p.Size = new Size(w, h);
            p.BackColor = Color.White;
            p.BorderStyle = BorderStyle.FixedSingle;
            return p;
        }

        private Label CreateSectionTitle(string text, int x, int y)
        {
            Label l = new Label();
            l.Location = new Point(x, y);
            l.Size = new Size(560, 22);
            l.Font = new Font("Segoe UI", 10f, FontStyle.Bold);
            l.ForeColor = Color.FromArgb(35, 45, 60);
            l.Text = text;
            return l;
        }

        private Button CreateModeButton(string text, int x, int y, int w)
        {
            Button b = new Button();
            b.Location = new Point(x, y);
            b.Size = new Size(w, 32);
            b.FlatStyle = FlatStyle.Flat;
            b.Text = text;
            return b;
        }

        private void LoadConfigToControls()
        {
            _cfg = TapoCommon.LoadConfig();
            _cmbLiveQuality.SelectedIndex = (_cfg.liveStream == "stream2") ? 1 : 0;
            _cmbRecQuality.SelectedIndex = (_cfg.recordStream == "stream2") ? 1 : 0;
            _txtStart.Text = _cfg.weekdayStart;
            _txtEnd.Text = _cfg.weekdayEnd;
            _chkSat24.Checked = _cfg.saturday24h;
            _chkSun24.Checked = _cfg.sunday24h;
            _numMinutes.Value = Math.Max(5, Math.Min(120, _cfg.segmentMinutes));
            _chkAudio.Checked = _cfg.recordAudio;
            _txtIp.Text = _cfg.cameraIp;
            _txtUser.Text = _cfg.username;
            _txtPass.Text = _cfg.password;
            _chkDriveUpload.Checked = _cfg.driveUploadEnabled;
            _btnOpenFolder.Text = "Abrir Carpeta (" + _cfg.storageRoot + ")";
        }

        private bool IsGrabadorProcessRunning()
        {
            try
            {
                Process[] procs = Process.GetProcessesByName("TapoGrabador");
                bool alive = procs.Length > 0;
                for (int i = 0; i < procs.Length; i++) procs[i].Dispose();
                return alive;
            }
            catch
            {
                return false;
            }
        }

        private void RefreshStatus()
        {
            _cfg = TapoCommon.LoadConfig();
            bool procAlive = IsGrabadorProcessRunning();
            RecorderStatus st = TapoCommon.ReadStatus(_cfg.storageRoot);
            double freeGb = TapoCommon.GetFreeDiskGB(_cfg.storageRoot);
            if (freeGb <= 0) freeGb = st.freeDiskGB;

            if (!procAlive)
            {
                _lblStateTitle.Text = "● GRABADOR APAGADO";
                _lblStateTitle.ForeColor = Color.FromArgb(190, 45, 45);
                _lblStateReason.Text = "El servicio en segundo plano no está ejecutándose.";
                _btnServiceToggle.Text = "Iniciar Grabador";
            }
            else if (st.isRecording)
            {
                _lblStateTitle.Text = "● GRABANDO EN ESTE MOMENTO";
                _lblStateTitle.ForeColor = Color.FromArgb(24, 130, 65);
                _lblStateReason.Text = "Motivo: " + st.reason;
                _btnServiceToggle.Text = "Detener Grabador";
            }
            else if (string.Equals(_cfg.manualOverride, "FORCE_OFF", StringComparison.OrdinalIgnoreCase))
            {
                _lblStateTitle.Text = "● PAUSADO MANUALMENTE";
                _lblStateTitle.ForeColor = Color.FromArgb(200, 115, 10);
                _lblStateReason.Text = "La grabación está pausada hasta que vuelvas a Automático o Grabar Ahora.";
                _btnServiceToggle.Text = "Detener Grabador";
            }
            else
            {
                _lblStateTitle.Text = "● EN ESPERA DE HORARIO";
                _lblStateTitle.ForeColor = Color.FromArgb(25, 110, 200);
                _lblStateReason.Text = "Estado: " + st.reason;
                _btnServiceToggle.Text = "Detener Grabador";
            }

            _lblMetrics.Text = string.Format(
                "Bloques guardados hoy: {0}   |   Espacio libre en disco: {1:F1} GB   |   Bloque actual: {2}",
                st.blocksToday,
                freeGb,
                string.IsNullOrEmpty(st.currentSegmentFile) ? "Ninguno" : st.currentSegmentFile);

            if (!string.IsNullOrEmpty(st.lastError))
            {
                _lblLastInfo.Text = "Aviso: " + st.lastError;
                _lblLastInfo.ForeColor = Color.FromArgb(185, 50, 50);
            }
            else if (!string.IsNullOrEmpty(st.driveStatusText))
            {
                _lblLastInfo.Text = st.driveStatusText + (string.IsNullOrEmpty(st.lastSavedFile) ? "" : "   |   Último bloque: " + st.lastSavedFile);
                _lblLastInfo.ForeColor = Color.FromArgb(30, 110, 80);
            }
            else if (!string.IsNullOrEmpty(st.lastSavedFile))
            {
                _lblLastInfo.Text = "Último bloque cerrado: " + st.lastSavedFile;
                _lblLastInfo.ForeColor = Color.FromArgb(90, 100, 115);
            }
            else
            {
                _lblLastInfo.Text = "Actualizado: " + (string.IsNullOrEmpty(st.updatedAt) ? "ahora" : st.updatedAt);
                _lblLastInfo.ForeColor = Color.FromArgb(90, 100, 115);
            }

            HighlightModeButtons((_cfg.manualOverride ?? "AUTO").ToUpperInvariant());
        }

        private void HighlightModeButtons(string mode)
        {
            StyleModeButton(_btnModeAuto, mode == "AUTO", Color.FromArgb(25, 118, 210));
            StyleModeButton(_btnModeForceOn, mode == "FORCE_ON", Color.FromArgb(30, 136, 75));
            StyleModeButton(_btnModeForceOff, mode == "FORCE_OFF", Color.FromArgb(200, 115, 10));
        }

        private void StyleModeButton(Button b, bool active, Color activeColor)
        {
            if (active)
            {
                b.BackColor = activeColor;
                b.ForeColor = Color.White;
                b.Font = new Font("Segoe UI", 9f, FontStyle.Bold);
            }
            else
            {
                b.BackColor = Color.FromArgb(238, 242, 247);
                b.ForeColor = Color.FromArgb(40, 50, 65);
                b.Font = new Font("Segoe UI", 9f, FontStyle.Regular);
            }
        }

        private void ChangeMode(string mode)
        {
            _cfg = TapoCommon.LoadConfig();
            _cfg.manualOverride = mode;
            TapoCommon.SaveConfig(_cfg);
            if (!IsGrabadorProcessRunning() && mode != "FORCE_OFF")
            {
                StartGrabadorProcess();
            }
            RefreshStatus();
        }

        private void OnServiceToggleClick(object sender, EventArgs e)
        {
            string exePath = Path.Combine(TapoCommon.BaseDir, "TapoGrabador.exe");
            if (!File.Exists(exePath))
            {
                MessageBox.Show("No se encontró TapoGrabador.exe en la carpeta del programa.", "Error", MessageBoxButtons.OK, MessageBoxIcon.Error);
                return;
            }

            if (IsGrabadorProcessRunning())
            {
                _btnServiceToggle.Enabled = false;
                _btnServiceToggle.Text = "Deteniendo...";
                try
                {
                    Process p = Process.Start(new ProcessStartInfo(exePath, "--stop") { CreateNoWindow = true, UseShellExecute = false });
                    if (p != null) p.WaitForExit(12000);
                }
                catch
                {
                }
                _btnServiceToggle.Enabled = true;
            }
            else
            {
                StartGrabadorProcess();
                Thread.Sleep(600);
            }
            RefreshStatus();
        }

        private static void StartGrabadorProcess()
        {
            string exePath = Path.Combine(TapoCommon.BaseDir, "TapoGrabador.exe");
            if (File.Exists(exePath))
            {
                Process.Start(new ProcessStartInfo(exePath) { WorkingDirectory = TapoCommon.BaseDir, UseShellExecute = false });
            }
        }

        private void OnWatchLiveClick(object sender, EventArgs e)
        {
            _cfg = TapoCommon.LoadConfig();
            string selectedLive = (_cmbLiveQuality.SelectedIndex == 1) ? "stream2" : "stream1";
            if (_cfg.liveStream != selectedLive)
            {
                _cfg.liveStream = selectedLive;
                TapoCommon.SaveConfig(_cfg);
            }

            LaunchLiveVlc(_cfg);
        }

        public static void LaunchLiveVlc(TapoConfig cfg)
        {
            string vlc = cfg.vlcPath;
            if (string.IsNullOrEmpty(vlc) || !File.Exists(vlc))
            {
                string pf = @"C:\Program Files\VideoLAN\VLC\vlc.exe";
                string pf86 = @"C:\Program Files (x86)\VideoLAN\VLC\vlc.exe";
                if (File.Exists(pf)) vlc = pf;
                else if (File.Exists(pf86)) vlc = pf86;
            }

            if (string.IsNullOrEmpty(vlc) || !File.Exists(vlc))
            {
                MessageBox.Show("No se encontró VLC Media Player en el equipo.", "VLC no encontrado", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }

            string url = TapoCommon.BuildRtspUrl(cfg, cfg.liveStream);
            ProcessStartInfo psi = new ProcessStartInfo();
            psi.FileName = vlc;
            psi.Arguments = string.Format("\"{0}\" --network-caching=400", url);
            psi.UseShellExecute = false;
            Process.Start(psi);
        }

        private void OnOpenFolderClick(object sender, EventArgs e)
        {
            Directory.CreateDirectory(_cfg.storageRoot);
            Process.Start("explorer.exe", _cfg.storageRoot);
        }

        private void OnOpenCsvClick(object sender, EventArgs e)
        {
            string mainCsv = Path.Combine(_cfg.storageRoot, "indice_general.csv");
            if (!File.Exists(mainCsv))
            {
                MessageBox.Show("Todavía no hay grabaciones cerradas en la tabla índice.\nSe creará automáticamente cuando termine el primer bloque.", "Tabla índice aún vacía", MessageBoxButtons.OK, MessageBoxIcon.Information);
                return;
            }
            Process.Start(new ProcessStartInfo(mainCsv) { UseShellExecute = true });
        }

        private void OnSaveConfigClick(object sender, EventArgs e)
        {
            TimeSpan t1;
            TimeSpan t2;
            if (!TapoCommon.TryParseTimeOfDay(_txtStart.Text, out t1) || !TapoCommon.TryParseTimeOfDay(_txtEnd.Text, out t2))
            {
                MessageBox.Show("Escribe las horas en formato 24h HH:MM (por ejemplo 05:30 y 22:30).", "Formato de hora inválido", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }
            if (string.IsNullOrEmpty(_txtIp.Text.Trim()) || string.IsNullOrEmpty(_txtUser.Text.Trim()))
            {
                MessageBox.Show("La IP de la cámara y el usuario no pueden quedar vacíos.", "Datos incompletos", MessageBoxButtons.OK, MessageBoxIcon.Warning);
                return;
            }

            _cfg = TapoCommon.LoadConfig();
            _cfg.weekdayStart = string.Format("{0:hh\\:mm}", t1);
            _cfg.weekdayEnd = string.Format("{0:hh\\:mm}", t2);
            _cfg.saturday24h = _chkSat24.Checked;
            _cfg.sunday24h = _chkSun24.Checked;
            _cfg.segmentMinutes = (int)_numMinutes.Value;
            _cfg.recordStream = (_cmbRecQuality.SelectedIndex == 1) ? "stream2" : "stream1";
            _cfg.liveStream = (_cmbLiveQuality.SelectedIndex == 1) ? "stream2" : "stream1";
            _cfg.recordAudio = _chkAudio.Checked;
            _cfg.cameraIp = _txtIp.Text.Trim();
            _cfg.username = _txtUser.Text.Trim();
            _cfg.password = _txtPass.Text;
            _cfg.driveUploadEnabled = _chkDriveUpload.Checked;

            TapoCommon.SaveConfig(_cfg);
            RefreshStatus();
            MessageBox.Show("Configuración guardada correctamente.", "Listo", MessageBoxButtons.OK, MessageBoxIcon.Information);
        }

        private void OnCreateShortcutsClick(object sender, EventArgs e)
        {
            try
            {
                string desktop = Environment.GetFolderPath(Environment.SpecialFolder.DesktopDirectory);
                string panelExe = Path.Combine(TapoCommon.BaseDir, "TapoPanel.exe");
                string vlcIcon = File.Exists(_cfg.vlcPath) ? (_cfg.vlcPath + ",0") : "";

                CreateShortcut(
                    Path.Combine(desktop, "Panel Cámara Tapo.lnk"),
                    panelExe,
                    "",
                    TapoCommon.BaseDir,
                    "Abrir panel de control y grabaciones de Tapo C210",
                    "");

                CreateShortcut(
                    Path.Combine(desktop, "Ver Cámara en Vivo.lnk"),
                    panelExe,
                    "--live",
                    TapoCommon.BaseDir,
                    "Abrir vista en vivo de Tapo C210 en VLC",
                    vlcIcon);

                CreateShortcut(
                    Path.Combine(desktop, "Ver Cámara en Vivo (Ligera).lnk"),
                    panelExe,
                    "--live-lite",
                    TapoCommon.BaseDir,
                    "Abrir vista en vivo de Tapo C210 en VLC (resolución ligera stream2)",
                    vlcIcon);

                MessageBox.Show("Se crearon los accesos directos en tu Escritorio:\n• Panel Cámara Tapo\n• Ver Cámara en Vivo\n• Ver Cámara en Vivo (Ligera)", "Accesos directos creados", MessageBoxButtons.OK, MessageBoxIcon.Information);
            }
            catch (Exception ex)
            {
                MessageBox.Show("No se pudieron crear los accesos directos: " + ex.Message, "Error", MessageBoxButtons.OK, MessageBoxIcon.Error);
            }
        }

        private static void CreateShortcut(string shortcutPath, string targetPath, string arguments, string workDir, string description, string iconLocation)
        {
            Type shellType = Type.GetTypeFromProgID("WScript.Shell");
            object shell = Activator.CreateInstance(shellType);
            object sc = shellType.InvokeMember("CreateShortcut", BindingFlags.InvokeMethod, null, shell, new object[] { shortcutPath });
            Type scType = sc.GetType();
            scType.InvokeMember("TargetPath", BindingFlags.SetProperty, null, sc, new object[] { targetPath });
            scType.InvokeMember("Arguments", BindingFlags.SetProperty, null, sc, new object[] { arguments });
            scType.InvokeMember("WorkingDirectory", BindingFlags.SetProperty, null, sc, new object[] { workDir });
            scType.InvokeMember("Description", BindingFlags.SetProperty, null, sc, new object[] { description });
            if (!string.IsNullOrEmpty(iconLocation))
            {
                scType.InvokeMember("IconLocation", BindingFlags.SetProperty, null, sc, new object[] { iconLocation });
            }
            scType.InvokeMember("Save", BindingFlags.InvokeMethod, null, sc, null);
        }

        [STAThread]
        private static void Main(string[] args)
        {
            if (args != null && args.Length > 0)
            {
                if (string.Equals(args[0], "--live", StringComparison.OrdinalIgnoreCase))
                {
                    TapoConfig cfg = TapoCommon.LoadConfig();
                    LaunchLiveVlc(cfg);
                    return;
                }
                if (string.Equals(args[0], "--live-lite", StringComparison.OrdinalIgnoreCase))
                {
                    TapoConfig cfg = TapoCommon.LoadConfig();
                    cfg.liveStream = "stream2";
                    LaunchLiveVlc(cfg);
                    return;
                }
            }

            Application.EnableVisualStyles();
            Application.SetCompatibleTextRenderingDefault(false);
            Application.Run(new PanelForm());
        }
    }
}
