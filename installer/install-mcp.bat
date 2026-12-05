@echo off
setlocal EnableExtensions EnableDelayedExpansion
chcp 65001 >nul

for %%I in ("%~dp0..") do set "REPO_ROOT=%%~fI"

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

if defined ANTIGRAVITY_MCP_PORT (
    set "MCP_PORT=%ANTIGRAVITY_MCP_PORT%"
) else (
    set "MCP_PORT=18900"
)

set "EXE_PATH=%INSTALL_DIR%\antigravity-mcp.exe"
set "CFG_PATH=%INSTALL_DIR%\config.json"
set "LOGS_DIR=%INSTALL_DIR%\logs"
set "SHORTCUT_PATH=%STARTUP_DIR%\AntigravityMCP.lnk"
set "BUILD_VENV=%TEMP%\antigravity-mcp-build-venv"
set "BUILD_WORK=%TEMP%\antigravity-mcp-pyinstaller"

echo ============================================================
echo   Antigravity MCP - Instalador del Servidor (.exe)
echo ============================================================
echo.
echo [INFO] Repositorio : %REPO_ROOT%
echo [INFO] Destino     : %INSTALL_DIR%
echo [INFO] Inicio auto : %SHORTCUT_PATH%
echo [INFO] Puerto local: %MCP_PORT%
echo.

REM 1. Comprobar Python 3.10+
set "PY_CMD="
where python >nul 2>&1
if %errorlevel%==0 (
    set "PY_CMD=python"
) else (
    where py >nul 2>&1
    if %errorlevel%==0 (
        set "PY_CMD=py -3"
    )
)

if not defined PY_CMD (
    echo [ERROR] No se encontro Python en este equipo.
    echo         Descarga Python 3.10+ desde:
    echo         https://www.python.org/downloads/windows/
    echo         IMPORTANTE: marca "Add Python to PATH" al instalar.
    echo.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

for /f "delims=" %%V in ('%PY_CMD% --version 2^>^&1') do set "PY_VER=%%V"
echo [1/6] Python detectado: %PY_VER%

REM 2. Crear venv temporal e instalar dependencias + PyInstaller (auto-repara venv incompleto)
echo [2/6] Preparando entorno de compilacion e instalando dependencias...
set "REBUILD_VENV=0"
if not exist "%BUILD_VENV%\Scripts\python.exe" set "REBUILD_VENV=1"
if "%REBUILD_VENV%"=="0" (
    "%BUILD_VENV%\Scripts\python.exe" -m pip --version >nul 2>&1
    if errorlevel 1 set "REBUILD_VENV=1"
)
if "%REBUILD_VENV%"=="1" (
    if exist "%BUILD_VENV%" rmdir /s /q "%BUILD_VENV%" >nul 2>&1
    %PY_CMD% -m venv "%BUILD_VENV%"
    if errorlevel 1 (
        echo [ERROR] No se pudo crear el entorno virtual de compilacion.
        if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
        exit /b 1
    )
)

"%BUILD_VENV%\Scripts\python.exe" -m pip install --quiet --upgrade pip
"%BUILD_VENV%\Scripts\python.exe" -m pip install --quiet -r "%REPO_ROOT%\requirements.txt" pyinstaller
if errorlevel 1 (
    echo [ERROR] Fallo al instalar dependencias o PyInstaller.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

REM 3. Compilar server\gateway.py a antigravity-mcp.exe
echo [3/6] Compilando antigravity-mcp.exe con PyInstaller (puede tardar 30-90 s)...
if exist "%BUILD_WORK%" rmdir /s /q "%BUILD_WORK%"
mkdir "%BUILD_WORK%" >nul 2>&1

pushd "%REPO_ROOT%"
"%BUILD_VENV%\Scripts\python.exe" -m PyInstaller ^
    --noconfirm ^
    --clean ^
    --onefile ^
    --noconsole ^
    --name antigravity-mcp ^
    --paths "%REPO_ROOT%\server" ^
    --distpath "%BUILD_WORK%\dist" ^
    --workpath "%BUILD_WORK%\work" ^
    --specpath "%BUILD_WORK%" ^
    --hidden-import mcp_bridge ^
    --hidden-import uvicorn.logging ^
    --hidden-import uvicorn.loops ^
    --hidden-import uvicorn.loops.auto ^
    --hidden-import uvicorn.protocols ^
    --hidden-import uvicorn.protocols.http ^
    --hidden-import uvicorn.protocols.http.auto ^
    --hidden-import uvicorn.protocols.websockets ^
    --hidden-import uvicorn.protocols.websockets.auto ^
    --hidden-import uvicorn.lifespan ^
    --hidden-import uvicorn.lifespan.on ^
    --hidden-import multipart ^
    --hidden-import python_multipart ^
    --hidden-import psutil ^
    "%REPO_ROOT%\server\gateway.py"
popd

if not exist "%BUILD_WORK%\dist\antigravity-mcp.exe" (
    echo [ERROR] PyInstaller no genero antigravity-mcp.exe.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

REM 4. Detener SOLO una instancia previa de este mismo directorio de instalacion
echo [4/6] Instalando ejecutable y configuracion en %INSTALL_DIR%...
powershell -NoProfile -Command "$target = [System.IO.Path]::GetFullPath('%EXE_PATH%').ToLower(); $procs = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLower() -eq $target) }; foreach ($p in $procs) { & taskkill /F /T /PID $p.ProcessId 2>$null | Out-Null }; for ($i=0; $i -lt 20; $i++) { $alive = Get-CimInstance Win32_Process | Where-Object { $_.ExecutablePath -and ([System.IO.Path]::GetFullPath($_.ExecutablePath).ToLower() -eq $target) }; if (-not $alive) { break }; Start-Sleep -Milliseconds 250 }"
ping -n 2 127.0.0.1 >nul

if not exist "%INSTALL_DIR%" mkdir "%INSTALL_DIR%"
if not exist "%LOGS_DIR%" mkdir "%LOGS_DIR%"
copy /y "%BUILD_WORK%\dist\antigravity-mcp.exe" "%EXE_PATH%" >nul
if errorlevel 1 (
    echo [ERROR] No se pudo copiar antigravity-mcp.exe a %INSTALL_DIR%.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)

REM Crear config.json solo si no existe (idempotente: conserva el secreto existente en reinstalaciones)
set "NEW_SECRET_CREATED=0"
if exist "%CFG_PATH%" goto :SKIP_CONFIG
set "NEW_SECRET_CREATED=1"
"%BUILD_VENV%\Scripts\python.exe" -c "import json, secrets, pathlib; tpl = json.loads(pathlib.Path(r'%REPO_ROOT%\config.example.json').read_text(encoding='utf-8')); tok = secrets.token_urlsafe(36); tpl['auth_token'] = tok; tpl['port'] = int(r'%MCP_PORT%'); pathlib.Path(r'%CFG_PATH%').write_text(json.dumps(tpl, indent=2, ensure_ascii=False) + '\n', encoding='utf-8'); print(tok)" > "%BUILD_WORK%\new_token.txt"
if errorlevel 1 (
    echo [ERROR] No se pudo generar config.json.
    if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
    exit /b 1
)
set /p GENERATED_TOKEN=<"%BUILD_WORK%\new_token.txt"
del /f /q "%BUILD_WORK%\new_token.txt" >nul 2>&1
:SKIP_CONFIG

REM Asegurar carpeta base de proyectos por defecto
if not exist "%USERPROFILE%\proyectos-ia" mkdir "%USERPROFILE%\proyectos-ia" >nul 2>&1

REM 5. Registrar inicio automatico en Startup del usuario (sin admin, sobrescribe sin duplicar)
echo [5/6] Configurando inicio automatico con Windows (carpeta Startup del usuario)...
if not exist "%STARTUP_DIR%" mkdir "%STARTUP_DIR%" >nul 2>&1
powershell -NoProfile -Command ^
    "$ws = New-Object -ComObject WScript.Shell; " ^
    "$sc = $ws.CreateShortcut('%SHORTCUT_PATH%'); " ^
    "$sc.TargetPath = '%EXE_PATH%'; " ^
    "$sc.WorkingDirectory = '%INSTALL_DIR%'; " ^
    "$sc.Description = 'Antigravity MCP Server (local gateway)'; " ^
    "$sc.Save()"
if errorlevel 1 (
    echo [AVISO] No se pudo crear el acceso directo en Startup. Puedes iniciar %EXE_PATH% manualmente.
)

REM Limpiar archivos temporales de compilacion
rmdir /s /q "%BUILD_WORK%" >nul 2>&1

REM 6. Arrancar el servicio y verificar /healthz
if "%ANTIGRAVITY_MCP_SKIP_START%"=="1" (
    echo [6/6] Arranque omitido por ANTIGRAVITY_MCP_SKIP_START=1.
    goto :AFTER_START
)
echo [6/6] Iniciando antigravity-mcp.exe en segundo plano...
powershell -NoProfile -Command "Start-Process -FilePath '%EXE_PATH%' -ArgumentList @('--data-dir', '%INSTALL_DIR%', '--config', '%CFG_PATH%') -WorkingDirectory '%INSTALL_DIR%' -WindowStyle Hidden"
powershell -NoProfile -Command "$ok = $false; for ($i=0; $i -lt 30; $i++) { try { $r = Invoke-RestMethod -Uri 'http://127.0.0.1:%MCP_PORT%/healthz' -TimeoutSec 2; if ($r.ok) { $ok = $true; break } } catch {} Start-Sleep -Milliseconds 500 }; if ($ok) { Write-Host '[OK] Servidor respondiendo en http://127.0.0.1:%MCP_PORT%/healthz' } else { Write-Host '[AVISO] El servidor esta arrancando; revisa %LOGS_DIR%\gateway.log' }"
:AFTER_START

echo.
echo ============================================================
echo   INSTALACION DEL SERVIDOR MCP COMPLETADA
echo ============================================================
echo   Ejecutable : %EXE_PATH%
echo   Config     : %CFG_PATH%
echo   Logs       : %LOGS_DIR%
echo   Autostart  : %SHORTCUT_PATH%
if "%NEW_SECRET_CREATED%"=="1" goto :SHOW_NEW_SECRET
echo.
echo   [INFO] Se conservo tu config.json existente - reinstalacion idempotente.
goto :AFTER_SECRET
:SHOW_NEW_SECRET
echo.
echo   *** GUARDA ESTE SECRETO - se muestra una sola vez ***
echo   auth_token : !GENERATED_TOKEN!
echo   URL local  : http://127.0.0.1:%MCP_PORT%/mcp/!GENERATED_TOKEN!
echo.
echo   ATENCION: Quien tenga esta URL puede ejecutar tareas en tu PC.
echo   Nunca la compartas ni la subas a GitHub.
:AFTER_SECRET
echo.
echo   Siguiente paso para acceso remoto (Claude):
echo     Ejecuta installer\install-tunnel.bat (ver docs\cloudflare.md)
echo ============================================================
if not "%ANTIGRAVITY_MCP_NONINTERACTIVE%"=="1" pause
exit /b 0
