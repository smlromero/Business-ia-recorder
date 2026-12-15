param(
  [switch]$Deploy
)

$ErrorActionPreference = "Stop"
$csc = "C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if (-not (Test-Path $csc)) {
  throw "No se encontro csc.exe en $csc"
}

$root = Split-Path -Parent $MyInvocation.MyCommand.Path
Set-Location $root

& $csc /nologo /target:winexe /optimize+ /r:System.Web.Extensions.dll /out:TapoGrabador.exe TapoGrabador.cs TapoCommon.cs
if ($LASTEXITCODE -ne 0) { throw "Error compilando TapoGrabador.exe" }

& $csc /nologo /target:winexe /optimize+ /r:System.Web.Extensions.dll /r:System.Windows.Forms.dll /r:System.Drawing.dll /out:TapoPanel.exe TapoPanel.cs TapoCommon.cs
if ($LASTEXITCODE -ne 0) { throw "Error compilando TapoPanel.exe" }

Write-Host "Compilacion exitosa: TapoGrabador.exe y TapoPanel.exe"

if ($Deploy) {
  $sharedApp = "D:\Grabaciones_Negocio\_app"
  New-Item -ItemType Directory -Force -Path $sharedApp | Out-Null

  if (Get-Process -Name "TapoGrabador" -ErrorAction SilentlyContinue) {
    & (Join-Path $sharedApp "TapoGrabador.exe") --stop | Out-Null
  }
  Get-Process -Name "TapoPanel" -ErrorAction SilentlyContinue | Stop-Process -Force -ErrorAction SilentlyContinue

  Copy-Item (Join-Path $root "TapoGrabador.exe") (Join-Path $sharedApp "TapoGrabador.exe") -Force
  Copy-Item (Join-Path $root "TapoPanel.exe") (Join-Path $sharedApp "TapoPanel.exe") -Force
  Write-Host "Desplegados en $sharedApp"
}
