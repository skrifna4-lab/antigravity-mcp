@echo off
setlocal EnableExtensions
chcp 65001 >nul

echo ============================================================
echo   Antigravity MCP - Instalacion Completa (MCP + Tunel)
echo ============================================================
echo.
echo Paso 1 de 2: Instalando el servidor MCP...
call "%~dp0install-mcp.bat"
if errorlevel 1 (
    echo [ERROR] La instalacion del servidor MCP fallo. Se detiene install-all.bat.
    exit /b 1
)

echo.
echo Paso 2 de 2: Configurando el tunel de Cloudflare...
call "%~dp0install-tunnel.bat"
exit /b %errorlevel%
