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

set "SHORTCUT_PATH=%STARTUP_DIR%\AntigravityTunnel.lnk"

echo ============================================================
echo   Antigravity Tunnel - Desinstalador Independiente
echo ============================================================
echo   Directorio : %TUNNEL_DIR%
echo   Autostart  : %SHORTCUT_PATH%
echo.

REM 1. Detener SOLO antigravity-tunnel.exe y cloudflared.exe asociados a %TUNNEL_DIR%
echo [1/3] Deteniendo solo el tunel de AntigravityTunnel...
set "LAUNCHER_EXE=%TUNNEL_DIR%\antigravity-tunnel.exe"
powershell -NoProfile -Command "$tExe = [System.IO.Path]::GetFullPath('%LAUNCHER_EXE%').ToLower(); $m1 = '%TUNNEL_DIR%'.ToLower(); $m2 = [System.IO.Path]::GetFullPath('%TUNNEL_DIR%').ToLower(); Get-CimInstance Win32_Process | Where-Object { ($_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLower() -eq $tExe)) -or ($_.Name -eq 'cloudflared.exe' -and $_.CommandLine -and ($_.CommandLine.ToLower().Contains($m1) -or $_.CommandLine.ToLower().Contains($m2))) } | ForEach-Object { & taskkill /F /T /PID $_.ProcessId 2>$null | Out-Null }"
ping -n 2 127.0.0.1 >nul

REM 2. Quitar acceso directo de Startup
echo [2/3] Eliminando inicio automatico del tunel...
if exist "%SHORTCUT_PATH%" (
    del /f /q "%SHORTCUT_PATH%"
    echo       Eliminado: %SHORTCUT_PATH%
) else (
    echo       No existia acceso directo en Startup.
)

REM 3. Eliminar directorio local del tunel
echo [3/3] Eliminando %TUNNEL_DIR%...
if exist "%TUNNEL_DIR%" (
    if "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" (
        rmdir /s /q "%TUNNEL_DIR%"
    ) else (
        set /p "KEEP_YML=Deseas conservar config.yml? [S/N, Enter=N]: "
        if /i "!KEEP_YML!"=="S" (
            if exist "%TUNNEL_DIR%\antigravity-tunnel.exe" del /f /q "%TUNNEL_DIR%\antigravity-tunnel.exe"
            if exist "%TUNNEL_DIR%\cloudflared.path" del /f /q "%TUNNEL_DIR%\cloudflared.path"
            if exist "%TUNNEL_DIR%\tunnel.pid" del /f /q "%TUNNEL_DIR%\tunnel.pid"
            if exist "%TUNNEL_DIR%\cloudflared.exe" del /f /q "%TUNNEL_DIR%\cloudflared.exe"
            if exist "%TUNNEL_DIR%\run-tunnel.bat" del /f /q "%TUNNEL_DIR%\run-tunnel.bat"
            if exist "%TUNNEL_DIR%\run-quick-tunnel.bat" del /f /q "%TUNNEL_DIR%\run-quick-tunnel.bat"
            if exist "%TUNNEL_DIR%\logs" rmdir /s /q "%TUNNEL_DIR%\logs"
            echo       Se conservo config.yml en %TUNNEL_DIR%.
        ) else (
            rmdir /s /q "%TUNNEL_DIR%"
        )
    )
) else (
    echo       El directorio ya no existia.
)

echo.
echo [OK] Antigravity Tunnel desinstalado correctamente.
echo      (El servidor MCP y otros tuneles de Cloudflare no fueron modificados.)
if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
exit /b 0
