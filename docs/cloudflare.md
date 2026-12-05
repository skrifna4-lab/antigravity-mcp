# Guía de Cloudflare Tunnel para Antigravity MCP (ES / EN)

> **Español** | [English version below](#english-guide)

---

## ¿Por qué SÍ o SÍ necesitas un túnel para acceso remoto?

El servidor `antigravity-mcp.exe` escucha **únicamente en `127.0.0.1` (tu propio PC)** por seguridad. Un cliente en la nube como **Claude (`claude.ai`)** no puede conectarse directamente a `127.0.0.1` ni a tu red doméstica sin abrir puertos en el router.

Para que Claude (u otro coordinador remoto) llegue a tu PC de forma cifrada (HTTPS) **sin abrir puertos ni exponer tu IP pública**, necesitas un túnel o pasarela HTTPS:

| Alternativa | Requiere dominio propio | URL fija | Coste | Recomendado para |
| :--- | :---: | :---: | :--- | :--- |
| **Cloudflare Named Tunnel** | Sí (en Cloudflare) | Sí (`https://mcp.tudominio.com`) | Gratis (túnel) + dominio | **Uso diario / producción** |
| **Cloudflare Quick Tunnel** (`trycloudflare.com`) | No | No (cambia al reiniciar) | Gratis | Pruebas rápidas (5 min) |
| **Tailscale Funnel** | No (`*.ts.net`) | Sí | Plan gratis | Usuarios de Tailscale |
| **ngrok** | Opcional | Sí (1 dominio estático gratis) | Freemium | Pruebas / desarrollo |
| **VPS propio + Reverse Proxy / WireGuard** | Sí | Sí | Coste del VPS | Infraestructura propia |

---

## Opción recomendada: Cloudflare Named Tunnel paso a paso

### 1. Crear una cuenta gratuita en Cloudflare
1. Ve a [https://dash.cloudflare.com/sign-up](https://dash.cloudflare.com/sign-up) y crea una cuenta en el plan **Free**.
2. Necesitarás un dominio gestionado por Cloudflare:
   - **Comprar uno nuevo**: puedes registrar un dominio económico directamente en **Cloudflare Registrar** (sin sobrecoste sobre el precio mayorista) o en cualquier registrador (Porkbun, Namecheap, etc.) y apuntar sus *nameservers* a Cloudflare.
   - **Probar sin comprar dominio**: usa el modo **Quick Tunnel** (`trycloudflare.com`) descrito más abajo antes de decidirte.

### 2. Instalar `cloudflared` en Windows
Puedes ejecutar `installer\install-tunnel.bat` (lo descarga automáticamente) o instalarlo manualmente por cualquiera de los dos métodos oficiales de Cloudflare:

- **Con `winget` (recomendado):**
  ```powershell
  winget install -e --id Cloudflare.cloudflared
  ```
- **Descarga directa oficial (GitHub Releases):**
  Descarga `cloudflared-windows-amd64.exe` desde [github.com/cloudflare/cloudflared/releases/latest](https://github.com/cloudflare/cloudflared/releases/latest) y renómbralo a `cloudflared.exe`.

### 3. Autenticar tu PC con Cloudflare (`tunnel login`)
```powershell
cloudflared tunnel login
```
Se abrirá tu navegador para iniciar sesión en Cloudflare y elegir el dominio que vas a autorizar. Al confirmar, Cloudflare guarda `cert.pem` en `%USERPROFILE%\.cloudflared\`.

### 4. Crear el túnel nombrado (`tunnel create`)
```powershell
cloudflared tunnel create antigravity-mcp
```
Esto registra el túnel en tu cuenta, te devuelve un **UUID** (por ejemplo `11111111-2222-3333-4444-555555555555`) y guarda las credenciales privadas en `%USERPROFILE%\.cloudflared\<TUNNEL_UUID>.json`.

> **Importante:** Nunca subas ni compartas `<TUNNEL_UUID>.json` ni `cert.pem`.

### 5. Apuntar un subdominio al túnel (`tunnel route dns`)
```powershell
cloudflared tunnel route dns antigravity-mcp mcp.tudominio.com
```
Cloudflare crea automáticamente un registro DNS `CNAME` apuntando `mcp.tudominio.com` a `<TUNNEL_UUID>.cfargotunnel.com`.

### 6. Crear `config.yml` en `%LOCALAPPDATA%\AntigravityTunnel\config.yml`
```yaml
tunnel: <TUNNEL_UUID>
credentials-file: C:\Users\<TU_USUARIO>\.cloudflared\<TUNNEL_UUID>.json

ingress:
  - hostname: mcp.tudominio.com
    service: http://127.0.0.1:18900
  - service: http_status:404
```
*(La regla final `- service: http_status:404` es obligatoria en Cloudflare Tunnel como catch-all).*

### 7. Arrancar el túnel y comprobar que responde
```powershell
cloudflared tunnel --config "%LOCALAPPDATA%\AntigravityTunnel\config.yml" run antigravity-mcp
```

Verifica desde otra terminal (asegúrate de que `antigravity-mcp.exe` esté corriendo en el puerto `18900`):
```powershell
# 1. Salud del gateway (debe devolver 200 OK con ok: true)
curl.exe -s https://mcp.tudominio.com/healthz

# 2. Seguridad: sin secreto debe devolver 401 Unauthorized
curl.exe -i -X POST https://mcp.tudominio.com/mcp -H "Content-Type: application/json" -d "{}"
```
También puedes ejecutar el smoke test incluido:
```powershell
python tests\smoke_test.py --url https://mcp.tudominio.com --config "%LOCALAPPDATA%\AntigravityMCP\config.json"
```

### 8. Añadir la URL como conector personalizado en Claude
1. Abre **Claude** (`https://claude.ai`) → **Settings (Ajustes)** → **Connectors / Integrations (Conectores)**.
2. Haz clic en **Add custom connector (Añadir conector personalizado)**.
3. Nombre: `Antigravity MCP` (o el que prefieras).
4. **Remote MCP server URL**:
   ```text
   https://mcp.tudominio.com/mcp/<TU_AUTH_TOKEN>
   ```
   *(El valor de `<TU_AUTH_TOKEN>` es el secreto largo generado en `%LOCALAPPDATA%\AntigravityMCP\config.json`).*
5. Guarda y prueba en un chat pidiéndole a Claude: *"Usa Antigravity MCP para listar los proyectos y los modelos disponibles"*.

---

## Opción rápida sin dominio: Quick Tunnel (`trycloudflare.com`)

Para probar en 1 minuto sin crear cuenta ni comprar dominio:
```powershell
cloudflared tunnel --url http://127.0.0.1:18900
```
Cloudflare imprimirá una URL temporal tipo `https://random-words-here.trycloudflare.com`. Tu URL de conector temporal será:
```text
https://random-words-here.trycloudflare.com/mcp/<TU_AUTH_TOKEN>
```
> **Aviso:** La URL de `trycloudflare.com` cambia cada vez que reinicias el túnel o el PC, por lo que tendrías que actualizarla en Claude cada vez. Para uso habitual, usa un **Named Tunnel**.

---

## Capa extra de seguridad (opcional): Cloudflare Access

Aunque el servidor MCP exige tu `auth_token` largo en cada petición, puedes añadir **Cloudflare Access** en [Cloudflare Zero Trust](https://one.dash.cloudflare.com/) → **Access** → **Applications** → **Add an application** → **Self-hosted** sobre `mcp.tudominio.com`.

> **Nota sobre clientes MCP automáticos (como Claude):** Si activas Cloudflare Access interactivo (login por email/OTP) sobre `/mcp/*`, el cliente remoto de Claude no podrá pasar una pantalla HTML de OTP. En ese caso, utiliza reglas de **Service Token** (`CF-Access-Client-Id` / `CF-Access-Client-Secret`), restricción geográfica/WAF o mantén `/mcp/<auth_token_largo>` protegido con un token de alta entropía rotado periódicamente y sin compartir nunca la URL.

---
---

<a id="english-guide"></a>
# English Guide: Cloudflare Tunnel for Antigravity MCP

## Why a Tunnel Is Required for Remote Access

`antigravity-mcp.exe` binds strictly to `127.0.0.1` (localhost) for safety. Cloud-hosted MCP clients such as **Claude (`claude.ai`)** cannot reach your local loopback interface directly. You **must** expose the local port over HTTPS via a secure tunnel (without opening router ports):

- **Recommended:** **Cloudflare Named Tunnel** (free tunnel, fixed custom subdomain `https://mcp.yourdomain.com`, zero open ports).
- **Quick testing without a domain:** **Cloudflare Quick Tunnel** (`cloudflared tunnel --url http://127.0.0.1:18900` → temporary `*.trycloudflare.com` URL that changes on every restart).
- **Other alternatives:** Tailscale Funnel, ngrok, or a self-hosted VPS reverse proxy.

## Step-by-Step Setup (Named Tunnel)

1. **Create a free Cloudflare account** at [dash.cloudflare.com/sign-up](https://dash.cloudflare.com/sign-up) and add a domain (bought via Cloudflare Registrar or any external registrar pointed to Cloudflare DNS).
2. **Install `cloudflared`** (or run `installer\install-tunnel.bat` which handles everything automatically):
   ```powershell
   winget install -e --id Cloudflare.cloudflared
   ```
   Or download `cloudflared-windows-amd64.exe` from [github.com/cloudflare/cloudflared/releases/latest](https://github.com/cloudflare/cloudflared/releases/latest).
3. **Authenticate with Cloudflare:**
   ```powershell
   cloudflared tunnel login
   ```
4. **Create the named tunnel:**
   ```powershell
   cloudflared tunnel create antigravity-mcp
   ```
5. **Route your subdomain to the tunnel:**
   ```powershell
   cloudflared tunnel route dns antigravity-mcp mcp.yourdomain.com
   ```
6. **Create `%LOCALAPPDATA%\AntigravityTunnel\config.yml`:**
   ```yaml
   tunnel: <TUNNEL_UUID>
   credentials-file: C:\Users\<YOUR_USER>\.cloudflared\<TUNNEL_UUID>.json

   ingress:
     - hostname: mcp.yourdomain.com
       service: http://127.0.0.1:18900
     - service: http_status:404
   ```
7. **Start the tunnel & verify:**
   ```powershell
   cloudflared tunnel --config "%LOCALAPPDATA%\AntigravityTunnel\config.yml" run antigravity-mcp
   python tests\smoke_test.py --url https://mcp.yourdomain.com --config "%LOCALAPPDATA%\AntigravityMCP\config.json"
   ```
8. **Connect in Claude:**
   Go to **Claude → Settings → Connectors → Add custom connector** and set the URL to:
   ```text
   https://mcp.yourdomain.com/mcp/<YOUR_AUTH_TOKEN>
   ```
   Never share this URL or commit `config.json` / `<TUNNEL_UUID>.json`.
