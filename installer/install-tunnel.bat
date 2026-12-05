@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

if defined ANTIGRAVITY_TUNNEL_DIR (
    set "TUNNEL_DIR=%ANTIGRAVITY_TUNNEL_DIR%"
) else (
    set "TUNNEL_DIR=%LOCALAPPDATA%\AntigravityTunnel"
)

if defined ANTIGRAVITY_MCP_STARTUP_DIR (
    set "STARTUP_DIR=%ANTIGRAVITY_MCP_STARTUP_DIR%"
) else (
    set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
)

if defined ANTIGRAVITY_TUNNEL_PORT (
    set "TARGET_PORT=%ANTIGRAVITY_TUNNEL_PORT%"
) else (
    set "TARGET_PORT=18900"
)

set "CF_LOCAL_EXE=%TUNNEL_DIR%\cloudflared.exe"
set "TUNNEL_LOGS=%TUNNEL_DIR%\logs"
set "SHORTCUT_PATH=%STARTUP_DIR%\AntigravityTunnel.lnk"
set "CF_DOWNLOAD_URL=https://github.com/cloudflare/cloudflared/releases/latest/download/cloudflared-windows-amd64.exe"

echo ============================================================
echo   Antigravity Tunnel - Instalador Independiente (Cloudflare)
echo ============================================================
echo   Directorio : %TUNNEL_DIR%
echo   Autostart  : %SHORTCUT_PATH%
echo   Nota: Este tunel es 100%% independiente del servidor MCP.
echo.

if not exist "%TUNNEL_DIR%" mkdir "%TUNNEL_DIR%"
if not exist "%TUNNEL_LOGS%" mkdir "%TUNNEL_LOGS%"

REM 1. Localizar o descargar cloudflared oficial
set "CF_BIN="
if exist "%CF_LOCAL_EXE%" (
    set "CF_BIN=%CF_LOCAL_EXE%"
) else (
    where cloudflared >nul 2>&1
    if %errorlevel%==0 (
        for /f "delims=" %%C in ('where cloudflared') do if not defined CF_BIN set "CF_BIN=%%C"
    )
)

if defined CF_BIN goto :CF_READY
echo [1/4] Descargando cloudflared oficial de Cloudflare...
echo       URL: %CF_DOWNLOAD_URL%
powershell -NoProfile -Command "try { [Net.ServicePointManager]::SecurityProtocol = [Net.SecurityProtocolType]::Tls12; Invoke-WebRequest -Uri '%CF_DOWNLOAD_URL%' -OutFile '%CF_LOCAL_EXE%' -UseBasicParsing; exit 0 } catch { Write-Host $_; exit 1 }"
if errorlevel 1 (
    echo [ERROR] No se pudo descargar cloudflared automaticamente.
    echo         Alternativa oficial con winget:
    echo           winget install -e --id Cloudflare.cloudflared
    echo         O descarga manual desde:
    echo           https://github.com/cloudflare/cloudflared/releases/latest
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)
set "CF_BIN=%CF_LOCAL_EXE%"
:CF_READY

for /f "delims=" %%V in ('"%CF_BIN%" --version 2^>^&1') do set "CF_VER=%%V"
echo [1/4] cloudflared listo: %CF_VER%
echo       Binario: %CF_BIN%
echo.

REM 2. Elegir modo de tunel
echo Elige el modo de tunel:
echo   [1] Tunel nombrado permanente con tu dominio en Cloudflare (RECOMENDADO)
echo   [2] Tunel rapido temporal trycloudflare.com (sin cuenta/dominio, para pruebas)
echo.
set "TUNNEL_MODE=1"
if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" (
    set /p "TUNNEL_MODE=Opcion [1/2, Enter=1]: "
)
if "!TUNNEL_MODE!"=="" set "TUNNEL_MODE=1"

if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" (
    set /p "USER_PORT=Puerto local del servidor MCP [Enter=%TARGET_PORT%]: "
    if not "!USER_PORT!"=="" set "TARGET_PORT=!USER_PORT!"
)

if "!TUNNEL_MODE!"=="2" goto :QUICK_TUNNEL

REM ==================== MODO 1: TUNEL NOMBRADO ====================
echo.
echo [2/4] Iniciando sesion en Cloudflare (se abrira tu navegador)...
echo       Autoriza el dominio que quieres usar para el subdominio del MCP.
"%CF_BIN%" tunnel login
if errorlevel 1 (
    echo [ERROR] Fallo cloudflared tunnel login. Verifica tu cuenta y dominio en Cloudflare.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

echo.
set "TUNNEL_NAME=antigravity-mcp"
set /p "IN_NAME=Nombre del tunel [Enter=antigravity-mcp]: "
if not "!IN_NAME!"=="" set "TUNNEL_NAME=!IN_NAME!"

set "SUBDOMAIN="
set /p "SUBDOMAIN=Subdominio completo (ej. mcp.tudominio.com): "
if "!SUBDOMAIN!"=="" (
    echo [ERROR] Debes indicar un subdominio valido, ej. mcp.tudominio.com.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

echo [3/4] Creando tunel "!TUNNEL_NAME!" y ruta DNS "!SUBDOMAIN!"...
"%CF_BIN%" tunnel create "!TUNNEL_NAME!"
REM Obtener UUID del tunel creado o existente
for /f "delims=" %%U in ('powershell -NoProfile -Command "$j = & '%CF_BIN%' tunnel list --output json | ConvertFrom-Json; ($j | Where-Object { $_.name -eq '!TUNNEL_NAME!' } | Select-Object -First 1).id"') do set "TUNNEL_UUID=%%U"

if "!TUNNEL_UUID!"=="" (
    echo [ERROR] No se pudo obtener el UUID del tunel "!TUNNEL_NAME!".
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

"%CF_BIN%" tunnel route dns "!TUNNEL_NAME!" "!SUBDOMAIN!"
if errorlevel 1 (
    echo [AVISO] route dns devolvio un aviso; puede que el registro CNAME ya existiera.
)

set "CRED_FILE=%USERPROFILE%\.cloudflared\!TUNNEL_UUID!.json"
set "CFG_YML=%TUNNEL_DIR%\config.yml"

(
    echo tunnel: !TUNNEL_UUID!
    echo credentials-file: !CRED_FILE!
    echo.
    echo ingress:
    echo   - hostname: !SUBDOMAIN!
    echo     service: http://127.0.0.1:!TARGET_PORT!
    echo   - service: http_status:404
) > "%CFG_YML%"

set "LAUNCHER_BAT=%TUNNEL_DIR%\run-tunnel.bat"
(
    echo @echo off
    echo setlocal
    echo :LOOP
    echo "%CF_BIN%" tunnel --config "%CFG_YML%" --logfile "%TUNNEL_LOGS%\tunnel.log" run "!TUNNEL_NAME!"
    echo ping -n 6 127.0.0.1 ^>nul
    echo goto LOOP
) > "%LAUNCHER_BAT%"

set "LAUNCHER_EXE=%TUNNEL_DIR%\antigravity-tunnel.exe"
set "LAUNCHER_CS=%~dp0tunnel_launcher.cs"
set "CSC_BIN=C:\Windows\Microsoft.NET\Framework64\v4.0.30319\csc.exe"
if not exist "%CSC_BIN%" set "CSC_BIN=C:\Windows\Microsoft.NET\Framework\v4.0.30319\csc.exe"

> "%TUNNEL_DIR%\cloudflared.path" echo %CF_BIN%

REM Detener instancia previa de ESTE tunel solamente (exe y cloudflared)
powershell -NoProfile -Command "$tExe = [System.IO.Path]::GetFullPath('%LAUNCHER_EXE%').ToLower(); $m1 = '%TUNNEL_DIR%'.ToLower(); $m2 = [System.IO.Path]::GetFullPath('%TUNNEL_DIR%').ToLower(); Get-CimInstance Win32_Process | Where-Object { ($_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLower() -eq $tExe)) -or ($_.Name -eq 'cloudflared.exe' -and $_.CommandLine -and ($_.CommandLine.ToLower().Contains($m1) -or $_.CommandLine.ToLower().Contains($m2))) } | ForEach-Object { & taskkill /F /T /PID $_.ProcessId 2>$null | Out-Null }"
ping -n 2 127.0.0.1 >nul

set "USE_SILENT_EXE=0"
if exist "%CSC_BIN%" if exist "%LAUNCHER_CS%" (
    "%CSC_BIN%" /nologo /target:winexe /optimize+ /out:"%LAUNCHER_EXE%" "%LAUNCHER_CS%" >nul 2>&1
    if exist "%LAUNCHER_EXE%" set "USE_SILENT_EXE=1"
)

echo [4/4] Configurando inicio automatico independiente y arrancando tunel...
if not exist "%STARTUP_DIR%" mkdir "%STARTUP_DIR%" >nul 2>&1
if "%USE_SILENT_EXE%"=="1" (
    powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut('%SHORTCUT_PATH%'); $sc.TargetPath = '%LAUNCHER_EXE%'; $sc.Arguments = ''; $sc.WorkingDirectory = '%TUNNEL_DIR%'; $sc.Description = 'Antigravity Cloudflare Tunnel (silent)'; $sc.Save()"
    powershell -NoProfile -Command "Start-Process -FilePath '%LAUNCHER_EXE%' -WorkingDirectory '%TUNNEL_DIR%'"
) else (
    powershell -NoProfile -Command "$ws = New-Object -ComObject WScript.Shell; $sc = $ws.CreateShortcut('%SHORTCUT_PATH%'); $sc.TargetPath = '%CF_BIN%'; $sc.Arguments = 'tunnel --config \"%CFG_YML%\" --logfile \"%TUNNEL_LOGS%\tunnel.log\" run \"!TUNNEL_NAME!\"'; $sc.WorkingDirectory = '%TUNNEL_DIR%'; $sc.WindowStyle = 7; $sc.Description = 'Antigravity Cloudflare Tunnel (independent)'; $sc.Save()"
    powershell -NoProfile -Command "Start-Process -FilePath '%CF_BIN%' -ArgumentList @('tunnel', '--config', '%CFG_YML%', '--logfile', '%TUNNEL_LOGS%\tunnel.log', 'run', '!TUNNEL_NAME!') -WorkingDirectory '%TUNNEL_DIR%' -WindowStyle Hidden"
)

echo.
echo ============================================================
echo   TUNEL DE CLOUDFLARE CONFIGURADO Y ACTIVO
echo ============================================================
echo   Tunel      : !TUNNEL_NAME! (!TUNNEL_UUID!)
if "%USE_SILENT_EXE%"=="1" echo   Ejecutable : %LAUNCHER_EXE% (sin ventana de terminal)
echo   Subdominio : https://!SUBDOMAIN!
echo   Destino    : http://127.0.0.1:!TARGET_PORT!
echo   Config     : %CFG_YML%
echo   Autostart  : %SHORTCUT_PATH%
echo.
echo   URL para agregar como conector personalizado en Claude:
echo     https://!SUBDOMAIN!/mcp/^<TU_AUTH_TOKEN_DE_CONFIG_JSON^>
echo ============================================================
if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
exit /b 0

REM ==================== MODO 2: QUICK TUNNEL TEMPORAL ====================
:QUICK_TUNNEL
echo.
echo [AVISO IMPORTANTE - TUNEL RAPIDO TEMPORAL]
echo   - Usa trycloudflare.com sin cuenta ni dominio propio.
echo   - La URL publica CAMBIA cada vez que se reinicia el PC o el tunel.
echo   - Solo recomendado para pruebas rapidas (no se agrega al inicio automatico).
echo.
set "QUICK_BAT=%TUNNEL_DIR%\run-quick-tunnel.bat"
(
    echo @echo off
    echo echo Iniciando tunel temporal trycloudflare hacia http://127.0.0.1:!TARGET_PORT!...
    echo echo Copia la URL https://xxxx.trycloudflare.com y anade /mcp/TU_AUTH_TOKEN
    echo "%CF_BIN%" tunnel --url http://127.0.0.1:!TARGET_PORT!
) > "%QUICK_BAT%"
echo Lanzador guardado en: %QUICK_BAT%
echo Iniciando tunel temporal ahora (pulsa Ctrl+C para detener)...
echo.
"%CF_BIN%" tunnel --url http://127.0.0.1:!TARGET_PORT!
exit /b %errorlevel%
