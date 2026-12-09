# Secret impresora: dirección y credenciales de la Bambu A1 (modo LAN), que NO van al repo en claro.
#   .\deploy\impresora.ps1            pide los datos, carga el Secret y guarda la copia cifrada
#   .\deploy\impresora.ps1 aplicar    vuelve a cargar el Secret desde deploy\secretos\impresora.enc.yaml
#
# PRINTER_HOST: front del ESP32 de CamNet donde están mapeados los puertos de la Bambu
#   (portmap TCP 8883 y 6000 hacia la IP interna de la impresora en CamNet). Suele ser la IP LAN del ESP32.
# PRINTER_SERIAL: número de serie de la impresora (pantalla / Bambu Handy).
# PRINTER_ACCESS_CODE: access code de "LAN Only" (se regenera al activar el modo LAN).
# La copia se cifra con SOPS (age, .sops.yaml); el texto plano solo pasa por un temporal con permisos
# del usuario, que se borra al terminar, y por la tubería de ssh hasta kubectl.
param([Parameter(Position = 0)][ValidateSet("cargar", "aplicar")][string]$Accion = "cargar")
$ErrorActionPreference = "Stop"
$NodeHost = if ($env:NODE_HOST) { $env:NODE_HOST } else { "thehook@mykaly" }
$Root = Split-Path $PSScriptRoot -Parent
$Cifrado = Join-Path $Root "deploy\secretos\impresora.enc.yaml"
if (-not (Get-Command sops -ErrorAction SilentlyContinue)) { Write-Host "Falta sops." -ForegroundColor Red; exit 1 }

function Enviar([string]$Archivo) {
    # cmd.exe arma la tubería: la de PowerShell 5.1 recodifica el texto.
    & cmd.exe /c "type `"$Archivo`" | ssh -o BatchMode=yes $NodeHost `"kubectl apply -f - `" > NUL"
    if ($LASTEXITCODE -ne 0) { throw "no se pudo cargar el Secret en $NodeHost" }
}

function Temporal {
    $t = [IO.Path]::GetTempFileName()
    $yo = [Security.Principal.WindowsIdentity]::GetCurrent().User.Value
    & icacls $t /inheritance:r /grant:r "*${yo}:F" | Out-Null
    if ($LASTEXITCODE -ne 0) { Remove-Item -Force $t; throw "no se pudieron restringir los permisos del temporal" }
    return $t
}

if ($Accion -eq "aplicar") {
    if (-not (Test-Path $Cifrado)) { Write-Host "No existe $Cifrado" -ForegroundColor Red; exit 1 }
    $t = Temporal
    try {
        & cmd.exe /c "sops --decrypt `"$Cifrado`" > `"$t`""
        if ($LASTEXITCODE -ne 0) { throw "sops no pudo descifrar" }
        Enviar $t
    } finally { Remove-Item -Force $t -ErrorAction SilentlyContinue }
    Write-Host "Listo: Secret impresora restaurado. Reiniciá el puente: kubectl -n videorepo rollout restart deploy/impresora"
    exit 0
}

$Host_ = (Read-Host "Front del ESP32 de CamNet (PRINTER_HOST, IP o nombre)").Trim()
if ($Host_ -notmatch '^[A-Za-z0-9.\-]+$') { Write-Host "Host inválido." -ForegroundColor Red; exit 1 }
$Serial = (Read-Host "Número de serie de la impresora (PRINTER_SERIAL)").Trim()
if (-not $Serial) { Write-Host "El serial no puede estar vacío." -ForegroundColor Red; exit 1 }
$Sec = Read-Host "Access code LAN (PRINTER_ACCESS_CODE)" -AsSecureString
$Code = [Runtime.InteropServices.Marshal]::PtrToStringAuto([Runtime.InteropServices.Marshal]::SecureStringToBSTR($Sec))
if (-not $Code) { Write-Host "El access code no puede estar vacío." -ForegroundColor Red; exit 1 }

$yaml = "apiVersion: v1`nkind: Secret`nmetadata:`n  name: impresora`n  namespace: videorepo`ntype: Opaque`nstringData:`n"
$yaml += "  PRINTER_HOST: `"$Host_`"`n  PRINTER_SERIAL: `"$Serial`"`n  PRINTER_ACCESS_CODE: `"$Code`"`n"
$t = Temporal
try {
    [IO.File]::WriteAllText($t, $yaml, (New-Object Text.UTF8Encoding($false)))
    New-Item -ItemType Directory -Force (Split-Path $Cifrado) | Out-Null
    $enc = & sops --encrypt --filename-override $Cifrado $t
    if ($LASTEXITCODE -ne 0) { throw "sops no pudo cifrar" }
    [IO.File]::WriteAllText($Cifrado, (($enc -join "`n") + "`n"), (New-Object Text.UTF8Encoding($false)))
    Enviar $t
} finally {
    Remove-Item -Force $t -ErrorAction SilentlyContinue
    $yaml = $null; $Code = $null
}
Write-Host "Listo: Secret impresora cargado y copia cifrada en deploy\secretos\impresora.enc.yaml (commitearla)."
Write-Host "Reiniciá el puente para que tome el Secret: kubectl -n videorepo rollout restart deploy/impresora"
