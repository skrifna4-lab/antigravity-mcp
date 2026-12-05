![Antigravity MCP](docs/banner.jpg)

# Antigravity MCP

> **Español** | [English version below](#english-readme)

Servidor **MCP (Model Context Protocol)** remoto para Windows que conecta un coordinador de IA en la nube (como **Claude**) con **Antigravity Desktop** ejecutándose localmente en tu PC, de forma segura, aislada en un sandbox de proyectos y con instaladores automáticos independientes.

---

## ¿Para qué sirve?

Permite usar a **Claude** (desde web o móvil) como coordinador de alto nivel mientras tu instancia local de **Antigravity** ejecuta el trabajo pesado en tu PC:

- Crear proyectos reales visibles en la barra **Projects** de Antigravity (dentro de tu carpeta sandbox autorizada).
- Lanzar tareas, enviar mensajes de seguimiento, interrumpir ejecuciones y cambiar de modelo (`fast`, `strong`, ID exacto o nombre visible).
- Monitorear progreso real en vivo (`running`, `waiting_for_process`, `idle`, `plan` por etapas, `current_stage`, procesos desacoplados en `services` con `service_health`, y detección de bloqueos en `stdin` sin falsos positivos).
- Consultar consumo de suscripción por pool y tokens por conversación (`get_usage`).
- Borrar conversaciones, proyectos y huérfanos de forma segura (con `dry_run`, `confirm`, protección contra autoborrado, terminación verificada de procesos con `force=true`, papelera de Windows y auditoría en `deletions.log`).

---

## Cómo funciona

```mermaid
flowchart LR
    C["Claude (Web / App)\nCoordinador remoto"] -->|"HTTPS + /mcp/<auth_token>"| CF["Cloudflare Tunnel\n(Proceso independiente)"]
    CF -->|"http://127.0.0.1:18900"| MCP["antigravity-mcp.exe\n(Gateway + MCP Bridge)"]
    MCP -->|"RPC local + reconexión automática"| AGY["Antigravity Desktop\n(Hub local)"]
    AGY -->|"Sandbox workspace_roots"| FS["%USERPROFILE%\\proyectos-ia"]
```

- **Dos piezas 100% independientes**: el servidor MCP (`%LOCALAPPDATA%\AntigravityMCP`) y el túnel de Cloudflare (`%LOCALAPPDATA%\AntigravityTunnel`) tienen sus propios ejecutables, configuraciones, logs e inicios automáticos. Si uno se reinicia o cae, el otro sigue vivo.
- **Espera y reconexión automática**: `antigravity-mcp.exe` espera pacientemente si Antigravity Desktop todavía no está abierto y se reconecta automáticamente si Antigravity se cierra o cambia de puerto al actualizarse.

---

## Requisitos

- **Windows 10 / 11** (64-bit).
- **Antigravity Desktop** instalado en el equipo.
- **Python 3.10+** (solo necesario durante la compilación del `.exe` con `install-mcp.bat`).
- **Túnel HTTPS** (por ejemplo **Cloudflare Tunnel**) si vas a conectarlo desde un cliente remoto como Claude. Consulta [docs/cloudflare.md](docs/cloudflare.md).

---

## Instalación rápida

### Opción A — Paso a paso independiente (recomendado)
1. **Instalar el servidor MCP** (compila `antigravity-mcp.exe`, genera un secreto aleatorio largo en `%LOCALAPPDATA%\AntigravityMCP\config.json` y configura el inicio automático sin requerir permisos de administrador):
   ```cmd
   installer\install-mcp.bat
   ```
   Guarda el `auth_token` que se muestra una única vez al terminar.

2. **Instalar el túnel de Cloudflare** (descarga `cloudflared` oficial, guía `login` / `create` / `route dns` o modo rápido temporal `trycloudflare.com`):
   ```cmd
   installer\install-tunnel.bat
   ```

### Opción B — Todo en orden
```cmd
installer\install-all.bat
```

### Verificar la instalación (Smoke Test)
```powershell
python tests\smoke_test.py --config "%LOCALAPPDATA%\AntigravityMCP\config.json"
```
Y a través de tu dominio público:
```powershell
python tests\smoke_test.py --url https://mcp.tudominio.com --config "%LOCALAPPDATA%\AntigravityMCP\config.json"
```

> ¿Eres una IA instalando esto en el PC de un usuario? Sigue la guía paso a paso en **[AGENT.md](AGENT.md)**.

---

## Herramientas MCP incluidas (17)

| Herramienta | Descripción |
| :--- | :--- |
| `list_projects` | Lista proyectos dentro de `workspace_roots` con `status` (`ok`, `unregistered`, `orphan_missing_dir`) y conteo de chats. |
| `create_project` | Crea la carpeta y la registra en la barra **Projects** de Antigravity (URI Windows normalizado, sin chats fantasma). |
| `list_conversations` | Busca conversaciones por título, proyecto o texto completo (FTS5), marcando chats `ghost`/`empty`. |
| `list_models` | Devuelve el catálogo vivo de modelos de Antigravity (`id`, `name`, `category`, cuota) y alias `fast`/`strong`. |
| `get_usage` | Consulta cuotas por pool (`gemini`, `claude`, restante y fecha de reinicio) y consumo exacto de tokens por chat. |
| `create_and_send_task` | Crea un chat en un proyecto y envía la tarea (idempotencia por `request_id`, espera opcional máx. 20 s). |
| `send_message` | Envía mensajes a un chat existente por ID o búsqueda, con `interrupt`, cambio de modelo y `request_id` idempotente. |
| `get_task_status` | Estado unificado (`idle`, `running`, `waiting_for_process`, `cancelling`), `services` (incluyendo desacoplados con `pid`/`port`/`service_health`) separados de `tasks`, `possible_hang`, `plan`, `current_stage`, `last_activity_at` e `idle_sec`. |
| `get_task_result` | Obtiene la respuesta final o parcial (`is_partial`, `partial_reason`) paginada desde la misma fuente de estado. |
| `stop_task` | Detiene una ejecución en curso y espera a que el chat pase a `idle`. |
| `delete_conversation` | Borra una conversación en todos los hubs activos (`dry_run`, `confirm`, `force=true` mata servicios desacoplados, verificación post-borrado). |
| `delete_project` | Borra un proyecto en orden seguro (detiene servicios → comprueba bloqueo y mueve carpeta a papelera → desregistra → borra chats). |
| `cleanup_orphans` | Detecta y limpia proyectos sin carpeta o chats huérfanos/fantasma dentro del sandbox (`dry_run=true` por defecto). |
| `list_files` | Lista archivos de una carpeta permitida dentro del sandbox. |
| `read_file_snippet` | Lee hasta 200 líneas de un archivo dentro del sandbox. |
| `search_in_files` | Busca texto dentro de archivos del proyecto permitido. |
| `check_server_health` | Muestra instancias/hubs activos de Antigravity y tareas en ejecución. |

---

## Configuración (`config.json`)

El instalador crea `%LOCALAPPDATA%\AntigravityMCP\config.json` a partir de [config.example.json](config.example.json):

```json
{
  "host": "127.0.0.1",
  "port": 18900,
  "auth_token": "SECRETO_ALEATORIO_GENERADO_AUTOMATICAMENTE",
  "workspace_roots": [
    "%USERPROFILE%\\proyectos-ia"
  ],
  "hang_warn_sec": 90,
  "stdin_warn_sec": 12,
  "hang_cancel_sec": 600,
  "hang_log_idle_sec": 180,
  "stale_sec": 1800
}
```

- **Logs con rotación:** `%LOCALAPPDATA%\AntigravityMCP\logs\` (`gateway.log`, `mcp_debug.log` y auditoría `deletions.log`).
- **Flags opcionales del ejecutable:** `antigravity-mcp.exe --port 18950 --data-dir "C:\ruta" --config "C:\ruta\config.json"`.

---

## Seguridad (LEE ESTO ANTES DE EXPONER EL SERVIDOR)

> **ADVERTENCIA CRÍTICA:** Este servidor permite enviar instrucciones a Antigravity, lo que incluye crear archivos y ejecutar comandos en tu PC dentro del entorno local. **Quien tenga tu URL con el `auth_token` puede ejecutar acciones en tu equipo.**

Medidas obligatorias y recomendadas:
1. **URL secreta larga:** `install-mcp.bat` genera un token criptográfico de 48 caracteres (`secrets.token_urlsafe(36)`). El servidor rechaza (`401` / `503`) cualquier petición sin secreto válido o con el valor de ejemplo.
2. **Nunca compartas ni subas `config.json`:** `.gitignore` lo excluye, junto con `oauth_store.json`, `*.log`, `*.db` y credenciales de túneles.
3. **Rota el secreto periódicamente:** reemplaza `auth_token` en `config.json`, reinicia `antigravity-mcp.exe` y actualiza la URL en Claude.
4. **Sandbox estricto:** todas las operaciones de archivos, proyectos y borrado están limitadas a `workspace_roots`.
5. **Solo `127.0.0.1`:** el gateway nunca abre puertos en `0.0.0.0` ni en el firewall de Windows.
6. **Cloudflare Access / WAF (opcional):** consulta [docs/cloudflare.md](docs/cloudflare.md) para endurecer el subdominio.

---

## Solución de problemas

- **`antigravity_connected: false` en `/healthz`:** Antigravity Desktop no está abierto todavía. Ábrelo y el servidor se conectará automáticamente en ≤ 5 segundos.
- **`401 Unauthorized`:** revisa que la URL termine en `/mcp/<auth_token>` exactamente igual que en `%LOCALAPPDATA%\AntigravityMCP\config.json`.
- **Error `1010` desde scripts Python contra Cloudflare:** añade una cabecera `User-Agent` normal (por ejemplo `Antigravity-MCP-SmokeTest/1.0`); `tests/smoke_test.py` ya la incluye.
- **Reinstalar o actualizar:** ejecuta `installer\install-mcp.bat` de nuevo; es idempotente y conserva tu `config.json` y `auth_token`.

---

## Desinstalación

Cada componente se desinstala de forma independiente sin afectar al otro:

```cmd
installer\uninstall-mcp.bat
installer\uninstall-tunnel.bat
```

---

## Licencia

Distribuido bajo licencia **MIT**. Consulta [LICENSE](LICENSE).

---
---

<a id="english-readme"></a>
# English Overview — Antigravity MCP

**Antigravity MCP** is a Windows remote **Model Context Protocol (MCP)** server that lets cloud AI coordinators (such as **Claude**) securely manage projects, run tasks, monitor live execution (including detached services, multi-stage plans, and stdin-hang detection), inspect model catalogs/usage, and safely clean up chats/projects on your local **Antigravity Desktop** installation.

### Key Features
- **Standalone `.exe` build** (`installer\install-mcp.bat`) compiled via PyInstaller into `%LOCALAPPDATA%\AntigravityMCP\` with user-level Windows autostart (no admin required) and rotating logs in `%LOCALAPPDATA%\AntigravityMCP\logs\`.
- **Patient startup & auto-reconnect**: waits cleanly if Antigravity Desktop is not running yet and automatically re-discovers hubs/ports if Antigravity restarts or updates.
- **Independent Cloudflare Tunnel installer** (`installer\install-tunnel.bat`) in `%LOCALAPPDATA%\AntigravityTunnel\` supporting both permanent named tunnels and temporary `trycloudflare.com` quick tunnels (see [docs/cloudflare.md](docs/cloudflare.md#english-guide)).
- **17 MCP tools** with strict `workspace_roots` sandboxing, idempotent `request_id` dispatch, detached-service health monitoring (`psutil` + TCP/HTTP probes), transactional safe deletion with Windows Recycle Bin support, and audit logging.

### Quick Start (Windows)
1. Run `installer\install-mcp.bat` (installs dependencies, builds `antigravity-mcp.exe`, generates a 48-char random `auth_token`, registers Startup, and starts the server).
2. Run `installer\install-tunnel.bat` to expose `http://127.0.0.1:18900` over HTTPS (see [docs/cloudflare.md](docs/cloudflare.md#english-guide)).
3. Run the smoke test:
   ```powershell
   python tests\smoke_test.py --config "%LOCALAPPDATA%\AntigravityMCP\config.json"
   ```
4. Add `https://<your-subdomain>/mcp/<auth_token>` as a Custom Connector in Claude.

### Security Warning
This server allows remote task execution on your local machine through Antigravity. Anyone possessing your secret MCP URL can issue tasks inside your Antigravity environment. Always keep `auth_token` private, rotate it if exposed, never commit `config.json` or tunnel credentials, and keep `workspace_roots` tightly scoped.

### Uninstall
Run `installer\uninstall-mcp.bat` and/or `installer\uninstall-tunnel.bat` independently at any time.

### License
MIT — see [LICENSE](LICENSE).
