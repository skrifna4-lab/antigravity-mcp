@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

if defined ANTIGRAVITY_MCP_INSTALL_DIR (
    set "INSTALL_DIR=%ANTIGRAVITY_MCP_INSTALL_DIR%"
) else (
    set "INSTALL_DIR=%LOCALAPPDATA%\AntigravityMCP"
)

if defined ANTIGRAVITY_MCP_STARTUP_DIR (
    set "STARTUP_DIR=%ANTIGRAVITY_MCP_STARTUP_DIR%"
) else (
    set "STARTUP_DIR=%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup"
)

set "EXE_PATH=%INSTALL_DIR%\antigravity-mcp.exe"
set "SHORTCUT_PATH=%STARTUP_DIR%\AntigravityMCP.lnk"

echo ============================================================
echo   Antigravity MCP - Desinstalador del Servidor
echo ============================================================
echo   Directorio : %INSTALL_DIR%
echo   Autostart  : %SHORTCUT_PATH%
echo.

REM 1. Detener SOLO antigravity-mcp.exe de este directorio (no toca cloudflared ni otros procesos)
echo [1/3] Deteniendo antigravity-mcp.exe (si esta en ejecucion)...
powershell -NoProfile -Command "$target = [System.IO.Path]::GetFullPath('%EXE_PATH%').ToLower(); $procs = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLower() -eq $target) }; foreach ($p in $procs) { & taskkill /F /T /PID $p.ProcessId 2>$null | Out-Null }; for ($i=0; $i -lt 20; $i++) { $alive = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLower() -eq $target) }; if (-not $alive) { break }; Start-Sleep -Milliseconds 250 }"
ping -n 2 127.0.0.1 >nul

REM 2. Quitar acceso directo del inicio automatico
echo [2/3] Eliminando inicio automatico...
if exist "%SHORTCUT_PATH%" (
    del /f /q "%SHORTCUT_PATH%"
    echo       Eliminado: %SHORTCUT_PATH%
) else (
    echo       No existia acceso directo en Startup.
)

REM 3. Eliminar archivos instalados
echo [3/3] Eliminando archivos de %INSTALL_DIR%...
if exist "%INSTALL_DIR%" (
    if "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" (
        rmdir /s /q "%INSTALL_DIR%"
    ) else (
        set /p "KEEP_CFG=Deseas conservar config.json? [S/N, Enter=N]: "
        if /i "!KEEP_CFG!"=="S" (
            if exist "%EXE_PATH%" del /f /q "%EXE_PATH%"
            if exist "%INSTALL_DIR%\gateway.pid" del /f /q "%INSTALL_DIR%\gateway.pid"
            if exist "%INSTALL_DIR%\oauth_store.json" del /f /q "%INSTALL_DIR%\oauth_store.json"
            if exist "%INSTALL_DIR%\logs" rmdir /s /q "%INSTALL_DIR%\logs"
            echo       Se conservo config.json en %INSTALL_DIR%.
        ) else (
            rmdir /s /q "%INSTALL_DIR%"
        )
    )
) else (
    echo       El directorio ya no existia.
)

echo.
echo [OK] Antigravity MCP desinstalado correctamente.
echo      (El tunel de Cloudflare no fue modificado; usa uninstall-tunnel.bat si deseas quitarlo.)
if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
exit /b 0
