# AGENT.md — Guía de Instalación Automatizada para Agentes de IA

Este documento está escrito para que **otro agente de IA** (Antigravity, Claude Code, Codex, Cursor, etc.) pueda instalar, verificar y dejar funcionando **Antigravity MCP** paso a paso en el PC Windows de un usuario de forma segura y sin improvisar.

---

## 1. Reglas estrictas — Qué NO hacer

1. **NUNCA expongas el servidor sin un `auth_token` aleatorio largo** (mínimo 32 caracteres). Nunca uses el valor placeholder de `config.example.json`.
2. **NUNCA imprimas `auth_token`, `config.json`, `cert.pem`, `<uuid>.json` de Cloudflare ni tokens de GitHub en logs públicos, commits ni repositorios.** Si necesitas mostrar el secreto al usuario tras crearlo por primera vez, indícale que lo guarde en privado.
3. **NUNCA commitees `config.json`, `oauth_store.json`, `*.log`, `*.db`, `*.exe` ni archivos de credenciales.**
4. **NUNCA mates procesos o túneles que no pertenezcan a esta instalación** (por ejemplo, otros `cloudflared.exe` o `python.exe` del usuario). Filtra siempre por `ExecutablePath` o por la ruta específica `%LOCALAPPDATA%\AntigravityMCP` / `%LOCALAPPDATA%\AntigravityTunnel`.
5. **NUNCA abras puertos en el router ni en el firewall de Windows**, ni cambies `host` de `127.0.0.1` a `0.0.0.0`.
6. **NUNCA modifiques ni borres carpetas del usuario fuera de `workspace_roots`.**

---

## 2. Qué preguntar al usuario antes de empezar

Antes de ejecutar los instaladores, confirma con el usuario:
1. **Carpeta sandbox de proyectos (`workspace_roots`)**: por defecto `%USERPROFILE%\proyectos-ia`. Pregunta si desea usar esa carpeta u otra.
2. **Puerto local del servidor MCP**: por defecto `18900`. (Comprueba primero si ya está ocupado).
3. **Acceso remoto (túnel)**:
   - ¿Tiene un dominio en Cloudflare para un túnel permanente (recomendado)?
   - ¿O prefiere probar primero con un túnel rápido temporal (`trycloudflare.com`)?
   - ¿O solo quiere probar en local (`127.0.0.1`) sin túnel por ahora?

---

## 3. Prerrequisitos y comprobaciones iniciales

Ejecuta estos comandos en PowerShell para comprobar el entorno:

```powershell
# 1. Verificar Python 3.10+
python --version

# 2. Verificar si Antigravity Desktop está instalado
Test-Path "$env:USERPROFILE\.gemini\antigravity"
Test-Path "$env:USERPROFILE\.gemini\bin\agy.exe"

# 3. Verificar que el puerto 18900 está libre
Get-NetTCPConnection -LocalPort 18900 -State Listen -ErrorAction SilentlyContinue
```

**Salidas esperadas:**
- `Python 3.10.x` o superior. Si falta, pide al usuario instalarlo desde `https://www.python.org/downloads/windows/` marcando **"Add Python to PATH"**.
- `True` en las rutas de Antigravity (si aún no está abierto, no es bloqueante: el `.exe` esperará pacientemente).
- Sin resultados en `Get-NetTCPConnection` (puerto libre; si está ocupado, elige otro puerto libre como `18910` y define `ANTIGRAVITY_MCP_PORT=18910`).

---

## 4. Paso 1: Instalar y compilar el servidor MCP

Ejecuta el instalador independiente del MCP desde la raíz del repositorio:

```cmd
installer\install-mcp.bat
```

Para ejecución no interactiva desde un agente (evita el `pause` final):
```powershell
$env:ANTIGRAVITY_MCP_NONINTERACTIVE = "1"
cmd /c "installer\install-mcp.bat"
```

**Qué hace automáticamente:**
1. Crea un entorno virtual temporal en `%TEMP%\antigravity-mcp-build-venv`, instala `requirements.txt` y `pyinstaller`.
2. Compila `server\gateway.py` + `server\mcp_bridge.py` en un binario único `antigravity-mcp.exe`.
3. Copia `antigravity-mcp.exe` a `%LOCALAPPDATA%\AntigravityMCP\`.
4. Genera `%LOCALAPPDATA%\AntigravityMCP\config.json` con un `auth_token` aleatorio de 48 caracteres (sin sobrescribir si ya existía).
5. Crea `%USERPROFILE%\proyectos-ia` y `%LOCALAPPDATA%\AntigravityMCP\logs\`.
6. Registra `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AntigravityMCP.lnk` (sin necesidad de administrador, idempotente).
7. Arranca `antigravity-mcp.exe` en segundo plano.

### Verificación obligatoria del Paso 1

```powershell
# Comprobar proceso activo, archivo config y acceso directo de Startup
Test-Path "$env:LOCALAPPDATA\AntigravityMCP\antigravity-mcp.exe"
Test-Path "$env:LOCALAPPDATA\AntigravityMCP\config.json"
Test-Path "$env:APPDATA\Microsoft\Windows\Start Menu\Programs\Startup\AntigravityMCP.lnk"

# Ejecutar smoke test local (verifica /healthz, 401 sin secreto, initialize y 17 herramientas)
python tests\smoke_test.py --config "$env:LOCALAPPDATA\AntigravityMCP\config.json"
```

**Salida esperada del smoke test:**
```text
[PASS] GET /healthz -> 200 (...)
[PASS] POST /mcp (sin secreto) -> 401 Unauthorized
[PASS] POST /mcp/<invalido> -> 401 Unauthorized
[PASS] initialize -> antigravity-remote-mcp v1.7.0
[PASS] tools/list -> 17 herramientas disponibles: ...
[PASS] check_server_health -> ...
[OK] Todas las verificaciones del smoke test pasaron.
```

---

## 5. Paso 2: Configurar el túnel de Cloudflare (independiente)

Solo si el usuario quiere acceso remoto desde Claude:

```cmd
installer\install-tunnel.bat
```

- **Modo 1 (Named Tunnel, recomendado):** el usuario debe completar `cloudflared tunnel login` en el navegador. Luego el instalador crea el túnel, añade el registro DNS `CNAME`, escribe `%LOCALAPPDATA%\AntigravityTunnel\config.yml`, registra `%APPDATA%\Microsoft\Windows\Start Menu\Programs\Startup\AntigravityTunnel.lnk` y lo arranca.
- **Modo 2 (Quick Tunnel temporal):** lanza `cloudflared tunnel --url http://127.0.0.1:18900` para pruebas rápidas sin dominio.

### Verificación obligatoria del Paso 2

```powershell
python tests\smoke_test.py --url "https://<SUBDOMINIO_DEL_USUARIO>" --config "$env:LOCALAPPDATA\AntigravityMCP\config.json"
```

**Salida esperada:** `[OK] Todas las verificaciones del smoke test pasaron.` (código de salida `0`).

Indica al usuario añadir en **Claude → Settings → Connectors → Add custom connector**:
```text
https://<SUBDOMINIO_DEL_USUARIO>/mcp/<AUTH_TOKEN_DE_CONFIG_JSON>
```

---

## 6. Errores comunes y soluciones

| Síntoma | Causa probable | Solución |
| :--- | :--- | :--- |
| `Python not found` en `install-mcp.bat` | Python no instalado o sin PATH | Instalar Python 3.10+ marcando *Add Python to PATH* y reabrir terminal. |
| `/healthz` muestra `antigravity_connected: false` | Antigravity Desktop está cerrado | Abrir Antigravity Desktop; `antigravity-mcp.exe` reconectará automáticamente en ≤ 5 s (revisar `logs\gateway.log`). |
| `403` con `error code: 1010` al probar con Python `urllib` | Cloudflare bloquea el `User-Agent` por defecto de Python | Enviar una cabecera `User-Agent` estándar (como hace `tests/smoke_test.py`). |
| `503 auth_token_not_configured` | `config.json` conserva el placeholder o token < 16 chars | Generar un secreto aleatorio con `python -c "import secrets; print(secrets.token_urlsafe(36))"` y guardarlo en `config.json`. |
| Puerto `18900` ocupado | Otra app usa ese puerto | Cambiar `port` en `config.json` y en `config.yml` del túnel, y reiniciar ambos procesos. |
| Windows Defender / SmartScreen avisa del `.exe` | Binario recién compilado localmente con PyInstaller | Es normal en ejecutables locales no firmados; permitirlo o excluir `%LOCALAPPDATA%\AntigravityMCP\antigravity-mcp.exe`. |

---

## 7. Desinstalación limpia

```powershell
$env:ANTIGRAVITY_MCP_NONINTERACTIVE = "1"
cmd /c "installer\uninstall-mcp.bat"
cmd /c "installer\uninstall-tunnel.bat"
```
Cada desinstalador borra únicamente su propio proceso, acceso directo de `Startup` y carpeta en `%LOCALAPPDATA%`.
