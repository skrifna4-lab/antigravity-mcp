"""
Antigravity Remote MCP Server (Streamable HTTP) + OAuth 2.1 (PKCE + Dynamic Client Registration).
Mounted on gateway.py so remote AI coordinators (such as Claude) can safely drive local Antigravity.
"""
import asyncio
import base64
import hashlib
import html
import json
import logging
import os
import secrets
import sys
import time
import urllib.parse
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, RedirectResponse, StreamingResponse

_PLACEHOLDER_TOKENS = {"", "CHANGE_ME_GENERATE_A_RANDOM_SECRET", "YOUR_SECRET_TOKEN_HERE", "REPLACE_ME"}


def _get_data_dir() -> Path:
    env_dir = os.environ.get("ANTIGRAVITY_MCP_DIR", "").strip()
    if env_dir:
        return Path(os.path.expandvars(env_dir)).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


def _get_oauth_store_path() -> Path:
    return _get_data_dir() / "oauth_store.json"


ACCESS_TOKEN_TTL = 30 * 24 * 3600    # 30-day access token for long-running sessions
REFRESH_TOKEN_TTL = 180 * 24 * 3600  # 180-day refresh token
AUTH_CODE_TTL = 300                  # 5-minute OAuth authorization code

MAX_TOTAL_WAIT_SEC = 20              # Límite duro (s) por llamada MCP para responder siempre antes del timeout del conector
DEDUP_TTL_SEC = 180                  # Ventana de deduplicación automática por contenido (s)
IDEMPOTENCY_TTL_SEC = 600            # Ventana de idempotencia explícita por request_id / message_id (s)

DEFAULT_STATIC_CLIENT_ID = "antigravity-mcp"

DEFAULT_ALLOWED_REDIRECT_URIS = {
    "https://claude.ai/api/mcp/auth_callback",
    "https://claude.com/api/mcp/auth_callback",
}
MAX_REGISTERED_CLIENTS = 20
AUTH_FAIL_WINDOW_SEC = 300
AUTH_MAX_FAILS = 5
_AUTH_FAILS: Dict[str, List[float]] = {}

# In-memory dispatch deduplication & concurrency lock
_RECENT_DISPATCHES: Dict[str, Dict[str, Any]] = {}
_DISPATCH_LOCK = asyncio.Lock()


def _make_dispatch_fingerprint(kind: str, scope: str, payload: str) -> str:
    digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
    return json.dumps((kind, scope, digest), ensure_ascii=False)


def _cleanup_recent_dispatches(now: Optional[float] = None) -> None:
    ts_now = time.monotonic() if now is None else now
    expired = [
        key
        for key, rec in _RECENT_DISPATCHES.items()
        if (ts_now - float(rec.get("ts", 0.0))) > float(rec.get("ttl", DEDUP_TTL_SEC))
    ]
    for key in expired:
        _RECENT_DISPATCHES.pop(key, None)


def _load_store() -> Dict[str, Any]:
    store_path = _get_oauth_store_path()
    if store_path.exists():
        try:
            with open(store_path, "r", encoding="utf-8") as f:
                data = json.load(f)
                if isinstance(data, dict):
                    return data
        except Exception:
            pass
    return {}


def _save_store(data: Dict[str, Any]) -> None:
    store_path = _get_oauth_store_path()
    store_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = store_path.with_suffix(".tmp")
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    tmp.replace(store_path)


def _ensure_store() -> Dict[str, Any]:
    data = _load_store()
    changed = False
    if "clients" not in data or not isinstance(data["clients"], dict):
        data["clients"] = {}
        changed = True
    if DEFAULT_STATIC_CLIENT_ID not in data["clients"]:
        data["clients"][DEFAULT_STATIC_CLIENT_ID] = {
            "client_id": DEFAULT_STATIC_CLIENT_ID,
            "client_secret": secrets.token_urlsafe(24),
            "client_name": "Gemini Antigravity MCP",
            "redirect_uris": [],
            "token_endpoint_auth_method": "client_secret_post",
            "created_at": int(time.time()),
        }
        changed = True
    for k in ("codes", "tokens", "refresh_tokens"):
        if k not in data or not isinstance(data[k], dict):
            data[k] = {}
            changed = True
    if changed:
        _save_store(data)
    return data


def get_static_client_credentials() -> Dict[str, str]:
    store = _ensure_store()
    c = store["clients"][DEFAULT_STATIC_CLIENT_ID]
    return {
        "client_id": c["client_id"],
        "client_secret": c["client_secret"],
    }


def _get_base_url(request: Request) -> str:
    proto = request.headers.get("x-forwarded-proto") or request.url.scheme or "https"
    host = request.headers.get("x-forwarded-host") or request.headers.get("host") or "your-domain.example.com"
    # Force HTTPS when served behind Cloudflare Tunnel or a public reverse proxy
    if not host.startswith("127.0.0.1") and not host.startswith("localhost"):
        proto = "https"
    return f"{proto}://{host}".rstrip("/")


def _verify_pkce(verifier: str, challenge: str, method: str) -> bool:
    if not challenge:
        return True
    if not verifier:
        return False
    m = (method or "plain").upper()
    if m == "S256":
        digest = hashlib.sha256(verifier.encode("ascii")).digest()
        computed = base64.urlsafe_b64encode(digest).decode("ascii").rstrip("=")
        return secrets.compare_digest(computed, challenge)
    if m == "PLAIN":
        return secrets.compare_digest(verifier, challenge)
    return False


def _cleanup_expired(store: Dict[str, Any]) -> bool:
    now = int(time.time())
    changed = False
    for bucket in ("codes", "tokens", "refresh_tokens"):
        expired = [k for k, v in store[bucket].items() if v.get("exp", 0) < now]
        for k in expired:
            del store[bucket][k]
            changed = True
    return changed


def create_mcp_router(
    load_config_fn: Callable[[], Dict[str, Any]],
    list_projects_fn: Callable[..., Dict[str, Any]],
    list_conversations_fn: Callable[..., Dict[str, Any]],
    create_conversation_fn: Callable[..., Dict[str, Any]],
    get_messages_fn: Callable[..., Dict[str, Any]],
    send_message_fn: Callable[..., Dict[str, Any]],
    list_files_fn: Callable[..., Dict[str, Any]],
    health_fn: Callable[..., Dict[str, Any]],
    stop_task_fn: Callable[..., Dict[str, Any]],
    create_conv_req_cls: Any,
    send_msg_req_cls: Any,
    create_project_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    create_project_req_cls: Any = None,
    ensure_allowed_path_fn: Optional[Callable[[str], Path]] = None,
    search_conversations_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    get_task_status_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    list_models_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    get_usage_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    unified_state_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    delete_conversation_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    delete_conv_req_cls: Any = None,
    delete_project_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    delete_project_req_cls: Any = None,
    cleanup_orphans_fn: Optional[Callable[..., Dict[str, Any]]] = None,
    cleanup_orphans_req_cls: Any = None,
    fast_conv_meta_fn: Optional[Callable[..., Dict[str, Any]]] = None,
) -> APIRouter:
    router = APIRouter()
    _ensure_store()

    def _get_allowed_redirect_uris() -> set[str]:
        raw = load_config_fn().get("allowed_redirect_uris")
        if isinstance(raw, list):
            cleaned = {str(u).strip() for u in raw if isinstance(u, str) and u.strip()}
            if cleaned:
                return cleaned
        return set(DEFAULT_ALLOWED_REDIRECT_URIS)

    def _is_allowed_redirect_uri(uri: str) -> bool:
        if not uri or not isinstance(uri, str):
            return False
        u = uri.strip()
        return (
            u.startswith("https://")
            or u.startswith("http://localhost")
            or u.startswith("http://127.0.0.1")
        )

    def _client_key(request: Request) -> str:
        xff = (request.headers.get("x-forwarded-for") or "").split(",")[0].strip()
        cf_ip = (request.headers.get("cf-connecting-ip") or "").strip()
        host = request.client.host if request.client else "unknown"
        return cf_ip or xff or host

    def _is_rate_limited(key: str) -> bool:
        now = time.monotonic()
        cutoff = now - AUTH_FAIL_WINDOW_SEC
        recent = [t for t in _AUTH_FAILS.get(key, []) if t > cutoff]
        if recent:
            _AUTH_FAILS[key] = recent
        else:
            _AUTH_FAILS.pop(key, None)
        return len(recent) >= AUTH_MAX_FAILS

    def _record_auth_fail(key: str) -> None:
        now = time.monotonic()
        cutoff = now - AUTH_FAIL_WINDOW_SEC
        recent = [t for t in _AUTH_FAILS.get(key, []) if t > cutoff]
        recent.append(now)
        _AUTH_FAILS[key] = recent

    # ---------- OAuth 2.1 Discovery (RFC 9728 / RFC 8414) ----------

    @router.get("/.well-known/oauth-protected-resource")
    @router.get("/.well-known/oauth-protected-resource/{subpath:path}")
    def oauth_protected_resource(request: Request, subpath: str = ""):
        base = _get_base_url(request)
        return {
            "resource": f"{base}/mcp",
            "authorization_servers": [base],
            "bearer_methods_supported": ["header"],
            "scopes_supported": ["mcp:tools"],
        }

    @router.get("/.well-known/oauth-authorization-server")
    @router.get("/.well-known/oauth-authorization-server/{subpath:path}")
    @router.get("/.well-known/openid-configuration")
    @router.get("/.well-known/openid-configuration/{subpath:path}")
    def oauth_authorization_server(request: Request, subpath: str = ""):
        base = _get_base_url(request)
        return {
            "issuer": base,
            "authorization_endpoint": f"{base}/oauth/authorize",
            "token_endpoint": f"{base}/oauth/token",
            "registration_endpoint": f"{base}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "code_challenge_methods_supported": ["S256", "plain"],
            "token_endpoint_auth_methods_supported": [
                "client_secret_post",
                "client_secret_basic",
                "none",
            ],
            "scopes_supported": ["mcp:tools"],
        }

    # ---------- RFC 7591 Dynamic Client Registration ----------

    @router.post("/oauth/register")
    async def oauth_register(request: Request):
        try:
            body = await request.json()
        except Exception:
            raise HTTPException(status_code=400, detail="Invalid JSON body")

        redirect_uris = body.get("redirect_uris") or []
        if not isinstance(redirect_uris, list):
            raise HTTPException(status_code=400, detail="redirect_uris must be a list")
        cleaned_uris: List[str] = []
        for u in redirect_uris:
            u_str = str(u).strip() if isinstance(u, str) else ""
            if not _is_allowed_redirect_uri(u_str):
                raise HTTPException(status_code=400, detail="redirect_uri no permitido")
            cleaned_uris.append(u_str)

        auth_method = body.get("token_endpoint_auth_method") or "client_secret_post"
        if auth_method not in ("client_secret_post", "client_secret_basic", "none"):
            raise HTTPException(status_code=400, detail="Unsupported token_endpoint_auth_method")
        client_id = f"mcp_{secrets.token_urlsafe(12)}"
        client_secret = "" if auth_method == "none" else secrets.token_urlsafe(24)

        store = _ensure_store()
        # Mantener acotado el número de clientes registrados dinámicamente
        dynamic_clients = [
            (cid, c) for cid, c in store["clients"].items()
            if cid != DEFAULT_STATIC_CLIENT_ID
        ]
        if len(dynamic_clients) >= MAX_REGISTERED_CLIENTS:
            dynamic_clients.sort(key=lambda item: int(item[1].get("created_at", 0)))
            to_prune = len(dynamic_clients) - MAX_REGISTERED_CLIENTS + 1
            for cid, _ in dynamic_clients[:to_prune]:
                store["clients"].pop(cid, None)

        record: Dict[str, Any] = {
            "client_id": client_id,
            "client_secret": client_secret,
            "client_name": body.get("client_name") or "Claude MCP Client",
            "redirect_uris": cleaned_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": body.get("grant_types") or ["authorization_code", "refresh_token"],
            "response_types": body.get("response_types") or ["code"],
            "created_at": int(time.time()),
        }
        store["clients"][client_id] = record
        _save_store(store)

        resp = {
            "client_id": client_id,
            "client_id_issued_at": record["created_at"],
            "redirect_uris": cleaned_uris,
            "token_endpoint_auth_method": auth_method,
            "grant_types": record["grant_types"],
            "response_types": record["response_types"],
            "client_name": record["client_name"],
        }
        if client_secret:
            resp["client_secret"] = client_secret
            resp["client_secret_expires_at"] = 0
        return JSONResponse(status_code=201, content=resp)

    # ---------- OAuth 2.1 Authorization Endpoint ----------

    def _render_auth_page(
        client_id: str,
        redirect_uri: str,
        state: str,
        scope: str,
        code_challenge: str,
        code_challenge_method: str,
        error_msg: str = "",
    ) -> HTMLResponse:
        err_html = f'<div class="err">{html.escape(error_msg)}</div>' if error_msg else ""
        page = f"""<!doctype html>
<html lang="es">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <title>Autorizar Antigravity MCP</title>
  <style>
    body{{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;background:#0f172a;color:#e2e8f0;display:flex;align-items:center;justify-content:center;min-height:100vh;margin:0;padding:16px;}}
    .card{{background:#1e293b;border:1px solid #334155;border-radius:16px;padding:24px;max-width:420px;width:100%;box-shadow:0 12px 32px rgba(0,0,0,.4);}}
    h2{{margin:0 0 8px;font-size:20px;color:#f8fafc;}}
    p{{margin:0 0 18px;font-size:14px;color:#94a3b8;line-height:1.5;}}
    label{{display:block;font-size:13px;color:#cbd5e1;margin-bottom:6px;}}
    input[type=password]{{width:100%;box-sizing:border-box;padding:12px;border-radius:10px;border:1px solid #475569;background:#0f172a;color:#fff;font-size:16px;margin-bottom:16px;}}
    button{{width:100%;padding:12px;border:none;border-radius:10px;background:#3b82f6;color:#fff;font-size:16px;font-weight:600;cursor:pointer;}}
    button:active{{background:#2563eb;}}
    .err{{background:#7f1d1d;color:#fecaca;padding:10px 12px;border-radius:8px;font-size:13px;margin-bottom:14px;}}
    .meta{{margin-top:14px;font-size:12px;color:#64748b;word-break:break-all;}}
  </style>
</head>
<body>
  <div class="card">
    <h2>Autorizar conexión MCP remota</h2>
    <p>Un cliente remoto (Claude) solicita permiso para gestionar proyectos en tu carpeta autorizada y enviar tareas a Antigravity.</p>
    {err_html}
    <form method="post" action="/oauth/authorize">
      <input type="hidden" name="client_id" value="{html.escape(client_id)}" />
      <input type="hidden" name="redirect_uri" value="{html.escape(redirect_uri)}" />
      <input type="hidden" name="state" value="{html.escape(state)}" />
      <input type="hidden" name="scope" value="{html.escape(scope)}" />
      <input type="hidden" name="code_challenge" value="{html.escape(code_challenge)}" />
      <input type="hidden" name="code_challenge_method" value="{html.escape(code_challenge_method)}" />
      <label for="pwd">Token de acceso del gateway (config.json → auth_token)</label>
      <input id="pwd" type="password" name="password" placeholder="Pega aquí tu auth_token" required autofocus />
      <button type="submit">Autorizar y conectar</button>
    </form>
    <div class="meta">Client: {html.escape(client_id)}<br/>Redirect: {html.escape(redirect_uri)}</div>
  </div>
</body>
</html>"""
        return HTMLResponse(content=page)

    def _validate_authorize_params(
        store: Dict[str, Any],
        client_id: str,
        redirect_uri: str,
        code_challenge: str,
        code_challenge_method: str,
    ) -> None:
        if client_id not in store["clients"]:
            raise HTTPException(status_code=400, detail="Unknown client_id")
        if not _is_allowed_redirect_uri(redirect_uri):
            raise HTTPException(status_code=400, detail="redirect_uri no permitido")
        client_rec = store["clients"][client_id]
        registered_uris = client_rec.get("redirect_uris") or []
        if registered_uris and redirect_uri not in registered_uris:
            raise HTTPException(status_code=400, detail="redirect_uri does not match registered client")

    @router.get("/oauth/authorize")
    def oauth_authorize_get(
        client_id: str,
        redirect_uri: str,
        response_type: str = "code",
        state: str = "",
        scope: str = "mcp:tools",
        code_challenge: str = "",
        code_challenge_method: str = "S256",
    ):
        if response_type != "code":
            raise HTTPException(status_code=400, detail="Unsupported response_type")
        store = _ensure_store()
        _validate_authorize_params(store, client_id, redirect_uri, code_challenge, code_challenge_method)
        return _render_auth_page(
            client_id=client_id,
            redirect_uri=redirect_uri,
            state=state,
            scope=scope,
            code_challenge=code_challenge,
            code_challenge_method=code_challenge_method,
        )

    @router.post("/oauth/authorize")
    async def oauth_authorize_post(request: Request):
        ckey = _client_key(request)
        if _is_rate_limited(ckey):
            raise HTTPException(status_code=429, detail="Demasiados intentos fallidos; espera unos minutos")

        form = await request.form()
        client_id = str(form.get("client_id", ""))
        redirect_uri = str(form.get("redirect_uri", ""))
        state = str(form.get("state", ""))
        scope = str(form.get("scope", "mcp:tools"))
        code_challenge = str(form.get("code_challenge", ""))
        code_challenge_method = str(form.get("code_challenge_method", "S256"))
        password = str(form.get("password", ""))

        store = _ensure_store()
        _validate_authorize_params(store, client_id, redirect_uri, code_challenge, code_challenge_method)

        expected = load_config_fn().get("auth_token", "")
        if not expected:
            raise HTTPException(status_code=503, detail="auth_token no configurado")
        if not password or not secrets.compare_digest(password, expected):
            _record_auth_fail(ckey)
            return _render_auth_page(
                client_id=client_id,
                redirect_uri=redirect_uri,
                state=state,
                scope=scope,
                code_challenge=code_challenge,
                code_challenge_method=code_challenge_method,
                error_msg="Token incorrecto. Verifica auth_token e inténtalo de nuevo.",
            )

        _AUTH_FAILS.pop(ckey, None)

        code = secrets.token_urlsafe(24)
        store["codes"][code] = {
            "client_id": client_id,
            "redirect_uri": redirect_uri,
            "scope": scope,
            "code_challenge": code_challenge,
            "code_challenge_method": code_challenge_method,
            "exp": int(time.time()) + AUTH_CODE_TTL,
        }
        _cleanup_expired(store)
        _save_store(store)

        sep = "&" if "?" in redirect_uri else "?"
        params = {"code": code}
        if state:
            params["state"] = state
        return RedirectResponse(url=f"{redirect_uri}{sep}{urllib.parse.urlencode(params)}", status_code=302)

    # ---------- OAuth 2.1 Token Endpoint ----------

    @router.post("/oauth/token")
    async def oauth_token(request: Request):
        ctype = (request.headers.get("content-type") or "").lower()
        if "application/json" in ctype:
            data = await request.json()
        else:
            form = await request.form()
            data = dict(form)

        # Support HTTP Basic Auth for client_id / client_secret
        client_id = str(data.get("client_id") or "")
        client_secret = str(data.get("client_secret") or "")
        auth_header = request.headers.get("authorization") or ""
        if auth_header.lower().startswith("basic "):
            try:
                decoded = base64.b64decode(auth_header[6:].strip()).decode("utf-8")
                if ":" in decoded:
                    cid_b, csec_b = decoded.split(":", 1)
                    client_id = client_id or urllib.parse.unquote(cid_b)
                    client_secret = client_secret or urllib.parse.unquote(csec_b)
            except Exception:
                pass

        grant_type = str(data.get("grant_type") or "")
        store = _ensure_store()
        _cleanup_expired(store)

        if grant_type == "authorization_code":
            code = str(data.get("code") or "")
            redirect_uri = str(data.get("redirect_uri") or "")
            code_verifier = str(data.get("code_verifier") or "")

            rec = store["codes"].pop(code, None)
            if not rec or rec.get("exp", 0) < int(time.time()):
                _save_store(store)
                return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "Invalid or expired code"})

            if client_id and rec["client_id"] != client_id:
                _save_store(store)
                return JSONResponse(status_code=400, content={"error": "invalid_client"})

            client_rec = store["clients"].get(rec["client_id"], {})
            expected_secret = client_rec.get("client_secret", "")
            if expected_secret and client_secret and not secrets.compare_digest(client_secret, expected_secret):
                _save_store(store)
                return JSONResponse(status_code=401, content={"error": "invalid_client"})

            if rec.get("redirect_uri") and redirect_uri and rec["redirect_uri"] != redirect_uri:
                _save_store(store)
                return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "redirect_uri mismatch"})

            if not _verify_pkce(code_verifier, rec.get("code_challenge", ""), rec.get("code_challenge_method", "")):
                _save_store(store)
                return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "PKCE verification failed"})

            now = int(time.time())
            access_token = f"agy_at_{secrets.token_urlsafe(32)}"
            refresh_token = f"agy_rt_{secrets.token_urlsafe(32)}"
            store["tokens"][access_token] = {
                "client_id": rec["client_id"],
                "scope": rec.get("scope", "mcp:tools"),
                "exp": now + ACCESS_TOKEN_TTL,
            }
            store["refresh_tokens"][refresh_token] = {
                "client_id": rec["client_id"],
                "scope": rec.get("scope", "mcp:tools"),
                "exp": now + REFRESH_TOKEN_TTL,
            }
            _save_store(store)
            return {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL,
                "refresh_token": refresh_token,
                "scope": rec.get("scope", "mcp:tools"),
            }

        if grant_type == "refresh_token":
            rt = str(data.get("refresh_token") or "")
            rt_rec = store["refresh_tokens"].get(rt)
            if not rt_rec or rt_rec.get("exp", 0) < int(time.time()):
                return JSONResponse(status_code=400, content={"error": "invalid_grant", "error_description": "Invalid or expired refresh_token"})

            if client_id and rt_rec["client_id"] != client_id:
                return JSONResponse(status_code=400, content={"error": "invalid_client"})

            client_rec = store["clients"].get(rt_rec["client_id"], {})
            expected_secret = client_rec.get("client_secret", "")
            if expected_secret:
                if not client_secret or not secrets.compare_digest(client_secret, expected_secret):
                    return JSONResponse(status_code=401, content={"error": "invalid_client"})

            # Rotar el refresh token
            store["refresh_tokens"].pop(rt, None)
            now = int(time.time())
            access_token = f"agy_at_{secrets.token_urlsafe(32)}"
            new_rt = f"agy_rt_{secrets.token_urlsafe(32)}"
            store["tokens"][access_token] = {
                "client_id": rt_rec["client_id"],
                "scope": rt_rec.get("scope", "mcp:tools"),
                "exp": now + ACCESS_TOKEN_TTL,
            }
            store["refresh_tokens"][new_rt] = {
                "client_id": rt_rec["client_id"],
                "scope": rt_rec.get("scope", "mcp:tools"),
                "exp": now + REFRESH_TOKEN_TTL,
            }
            _save_store(store)
            return {
                "access_token": access_token,
                "token_type": "Bearer",
                "expires_in": ACCESS_TOKEN_TTL,
                "refresh_token": new_rt,
                "scope": rt_rec.get("scope", "mcp:tools"),
            }

        return JSONResponse(status_code=400, content={"error": "unsupported_grant_type"})

    # ---------- Bearer Verification ----------

    def _check_mcp_auth(request: Request, path_token: str = "") -> Optional[Response]:
        expected_cfg_token = str(load_config_fn().get("auth_token") or "").strip()
        if not expected_cfg_token or expected_cfg_token in _PLACEHOLDER_TOKENS or len(expected_cfg_token) < 16:
            return JSONResponse(status_code=503, content={"error": "auth_token_not_configured"})
        query_token = (request.query_params.get("token") or "").strip()
        x_auth = (request.headers.get("x-auth-token") or "").strip()
        auth = request.headers.get("authorization") or ""
        bearer_token = ""
        if auth.lower().startswith("bearer "):
            bearer_token = auth[7:].strip()

        for candidate in (path_token, query_token, x_auth, bearer_token):
            if candidate and secrets.compare_digest(candidate, expected_cfg_token):
                return None

        base = _get_base_url(request)
        unauth_headers = {
            "WWW-Authenticate": f'Bearer resource_metadata="{base}/.well-known/oauth-protected-resource"'
        }

        if not bearer_token:
            return JSONResponse(status_code=401, content={"error": "unauthorized"}, headers=unauth_headers)

        store = _ensure_store()
        rec = store["tokens"].get(bearer_token)
        if not rec or rec.get("exp", 0) < int(time.time()):
            return JSONResponse(status_code=401, content={"error": "invalid_token"}, headers=unauth_headers)
        return None

    # ---------- MCP Tools Definition & Execution ----------

    MCP_TOOLS = [
        {
            "name": "list_projects",
            "description": "List allowed projects with chat counts and status (ok/unregistered/orphan_missing_dir).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "keyword": {"type": "string", "description": "Filter by name."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "list_conversations",
            "description": "Search chats by title, project, or text.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Title or text keyword."},
                    "project": {"type": "string", "description": "Filter by project name or path."},
                    "limit": {"type": "integer", "description": "Max results (default 5, max 30)."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "list_models",
            "description": "List available Antigravity models with exact ID, display name, category, and fast/strong aliases.",
            "inputSchema": {
                "type": "object",
                "properties": {},
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "get_usage",
            "description": "Get subscription quota usage/reset pools and token consumption per task.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Optional chat ID for exact task token usage."},
                    "chat_query": {"type": "string", "description": "Optional chat title/keyword."},
                    "project": {"type": "string", "description": "Optional project filter."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "create_and_send_task",
            "description": "Create a chat and run a task in Antigravity (fast dispatch, max 20s wait, idempotent via request_id).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "prompt": {"type": "string", "description": "Task instruction."},
                    "project_path": {"type": "string", "description": "Project folder path."},
                    "title": {"type": "string", "description": "Short chat title."},
                    "model": {"type": "string", "description": "Optional: 'fast', 'strong', exact ID, or model_name from list_models."},
                    "request_id": {"type": "string", "description": "Optional idempotency key (10m TTL) to prevent duplicate tasks on retries."},
                    "wait_seconds": {"type": "integer", "description": "Wait 0-20s (default 0 for instant dispatched receipt)."},
                },
                "required": ["prompt"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "send_message",
            "description": "Send a follow-up by conversation_id or chat_query (fast dispatch, idempotent via request_id/message_id).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Chat ID (optional if chat_query set)."},
                    "chat_query": {"type": "string", "description": "Find chat by title/keyword in 1 call."},
                    "project": {"type": "string", "description": "Optional project filter with chat_query."},
                    "content": {"type": "string", "description": "Prompt text."},
                    "interrupt": {"type": "boolean", "description": "Cancel running task first, then send."},
                    "model": {"type": "string", "description": "Optional: 'fast', 'strong', exact ID, or model_name from list_models."},
                    "request_id": {"type": "string", "description": "Optional idempotency key (10m TTL) to prevent duplicate messages on retries."},
                    "message_id": {"type": "string", "description": "Alias for request_id."},
                    "wait_seconds": {"type": "integer", "description": "Wait 0-20s (default 0 for instant dispatched receipt)."},
                },
                "required": ["content"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "get_task_status",
            "description": "Check busy state, separated services (with service_health) vs tasks, possible_hang, model, and plan stages.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Optional chat ID (omit to check all running)."},
                    "chat_query": {"type": "string", "description": "Optional chat title/keyword."},
                    "project": {"type": "string", "description": "Optional project filter."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "get_task_result",
            "description": "Get unified task status, model, and final or partial reply.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Chat ID."},
                    "status_only": {"type": "boolean", "description": "Return status only without reply text."},
                    "from_end": {"type": "boolean", "description": "Read the end of a long reply."},
                    "offset": {"type": "integer", "description": "Char offset (default 0)."},
                    "max_chars": {"type": "integer", "description": "Max chars (default 3500)."},
                    "wait_seconds": {"type": "integer", "description": "Wait 0-25s if running."},
                },
                "required": ["conversation_id"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "list_files",
            "description": "List files in an allowed directory.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Directory path."},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "read_file_snippet",
            "description": "Read up to 200 lines of a file.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "File path."},
                    "start_line": {"type": "integer", "description": "Start line (default 1)."},
                    "end_line": {"type": "integer", "description": "End line."},
                },
                "required": ["path"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "check_server_health",
            "description": "Check active Antigravity instances and running tasks.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "detail": {"type": "boolean", "description": "Include extra details."},
                },
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "stop_task",
            "description": "Stop a running chat by conversation_id or chat_query.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Chat ID."},
                    "chat_query": {"type": "string", "description": "Chat title/keyword if no ID."},
                    "project": {"type": "string", "description": "Optional project filter."},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "create_project",
            "description": "Create and register a new Antigravity project.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "name": {"type": "string", "description": "Project folder name."},
                    "root_path": {"type": "string", "description": "Optional parent folder."},
                },
                "required": ["name"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "search_in_files",
            "description": "Search text inside allowed project files.",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "path": {"type": "string", "description": "Folder or file path."},
                    "query": {"type": "string", "description": "Search text."},
                    "file_ext": {"type": "string", "description": "Optional extension e.g. '.py'."},
                    "max_results": {"type": "integer", "description": "Max matches (default 30)."},
                },
                "required": ["path", "query"],
            },
            "annotations": {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False},
        },
        {
            "name": "delete_conversation",
            "description": "Delete a chat inside workspace_roots (recommended: dry_run=true first, then confirm=true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "conversation_id": {"type": "string", "description": "Chat ID (optional if chat_query set)."},
                    "chat_query": {"type": "string", "description": "Find chat by title/keyword."},
                    "project": {"type": "string", "description": "Optional project filter with chat_query."},
                    "confirm": {"type": "boolean", "description": "Required true to actually delete."},
                    "dry_run": {"type": "boolean", "description": "Preview what would be deleted without deleting."},
                    "force": {"type": "boolean", "description": "Stop active tasks/services before deleting."},
                    "caller_conversation_id": {"type": "string", "description": "Optional caller chat ID for audit/self-guard."},
                },
                "required": ["confirm"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "delete_project",
            "description": "Unregister a project inside workspace_roots and optionally trash files/chats (dry_run=true recommended first).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Project name or exact path inside workspace_roots."},
                    "delete_files": {"type": "boolean", "description": "Also move project folder to Recycle Bin (default false)."},
                    "delete_conversations": {"type": "boolean", "description": "Also delete associated chats (default false)."},
                    "confirm": {"type": "boolean", "description": "Required true to actually delete."},
                    "dry_run": {"type": "boolean", "description": "Preview folder, file count, and affected chats."},
                    "force": {"type": "boolean", "description": "Allow deleting even with active tasks/services."},
                    "caller_conversation_id": {"type": "string", "description": "Optional caller chat ID for audit/self-guard."},
                },
                "required": ["project", "confirm"],
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
        {
            "name": "cleanup_orphans",
            "description": "List or clean orphan projects (missing folder) and orphan chats inside workspace_roots (dry_run defaults true).",
            "inputSchema": {
                "type": "object",
                "properties": {
                    "dry_run": {"type": "boolean", "description": "Preview only (default true)."},
                    "confirm": {"type": "boolean", "description": "Required true when dry_run=false."},
                    "delete_orphan_projects": {"type": "boolean", "description": "Remove orphan project entries (default true)."},
                    "delete_orphan_conversations": {"type": "boolean", "description": "Also remove orphan chats (default false)."},
                    "caller_conversation_id": {"type": "string", "description": "Optional caller chat ID for audit."},
                },
            },
            "annotations": {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": False},
        },
    ]

    def _build_task_result(
        cid: str,
        offset: int = 0,
        max_chars: int = 3500,
        from_end: bool = False,
    ) -> Dict[str, Any]:
        res = get_messages_fn(cid, None)
        state = str(res.get("state") or "").strip().lower()
        if not state:
            raw_status = str(res.get("status") or "CASCADE_RUN_STATUS_IDLE").upper()
            state = "running" if ("RUNNING" in raw_status or "ACTIVE" in raw_status) else "idle"
        busy = bool(res.get("busy")) if "busy" in res else (state != "idle")
        msgs = res.get("messages") or []

        assistant_msgs = [m for m in msgs if m.get("role") == "assistant"]
        latest_content = ""
        recent_tools: List[str] = list(res.get("recent_tools") or [])
        for m in reversed(assistant_msgs):
            if not recent_tools and m.get("tools"):
                recent_tools = m["tools"][-3:]
            if not latest_content and m.get("content"):
                latest_content = m["content"]
            if latest_content and recent_tools:
                break

        total_len = len(latest_content)
        truncated_end = False
        if from_end and total_len > max_chars:
            chunk = latest_content[-max_chars:]
            has_more = True
            truncated_end = True
        else:
            chunk = latest_content[offset : offset + max_chars]
            has_more = (offset + len(chunk)) < total_len
        has_error = bool(assistant_msgs and assistant_msgs[-1].get("status") == "ERROR")

        return {
            "conversation_id": cid,
            "title": res.get("title", ""),
            "state": state,
            "busy": busy,
            "is_running": busy,
            "activity": str(res.get("activity") or state),
            "has_error": has_error,
            "total_steps": int(res.get("steps") or len(msgs)),
            "last_activity_at": res.get("last_activity_at"),
            "idle_sec": res.get("idle_sec"),
            "model": str(res.get("model") or ""),
            "model_name": str(res.get("model_name") or ""),
            "plan": res.get("plan") or [],
            "current_stage": str(res.get("current_stage") or ""),
            "services": res.get("services") or [],
            "tasks": res.get("tasks") or [],
            "services_running": int(res.get("services_running") or 0),
            "possible_hang": bool(res.get("possible_hang", False)),
            "assistant_msg_count": len(assistant_msgs),
            "recent_tools": recent_tools,
            "response_total_chars": total_len,
            "has_more": has_more,
            "truncated_end": truncated_end,
            "latest_response": chunk,
        }

    def _compact_task_out(
        res: Dict[str, Any],
        status_only: bool = False,
        dedup: bool = False,
        completed_override: Optional[bool] = None,
        fallback_model: str = "",
        fallback_model_name: str = "",
    ) -> Dict[str, Any]:
        state = str(res.get("state") or ("running" if res.get("is_running") else "idle"))
        busy = bool(res.get("busy", res.get("is_running", False)))

        awaiting_reply = False
        if completed_override is False and not busy:
            busy = True
            state = "running"
            awaiting_reply = True

        if state == "waiting_for_process":
            status_label = "waiting_for_process"
            busy = True
        elif state == "cancelling":
            status_label = "cancelling"
            busy = True
        elif busy:
            status_label = "running"
        else:
            has_reply = bool(res.get("latest_response"))
            status_label = "completed" if (completed_override is True or has_reply) else "idle"

        has_more = bool(res.get("has_more", False))
        truncated_end = bool(res.get("truncated_end", False))
        is_partial = bool(busy or has_more or truncated_end)
        partial_reason = ""
        if awaiting_reply:
            partial_reason = "awaiting_reply"
        elif busy:
            partial_reason = status_label
        elif has_more or truncated_end:
            partial_reason = "truncated"

        out: Dict[str, Any] = {
            "ok": True,
            "id": res.get("conversation_id", ""),
            "busy": busy,
            "status": status_label,
            "steps": int(res.get("total_steps") or 0),
            "is_partial": is_partial,
        }
        if partial_reason:
            out["partial_reason"] = partial_reason
        if res.get("last_activity_at"):
            out["last_activity_at"] = res["last_activity_at"]
        model_id = str(res.get("model") or fallback_model or "").strip()
        model_name = str(res.get("model_name") or fallback_model_name or "").strip()
        if model_id:
            out["model"] = model_id
        if model_name:
            out["model_name"] = model_name
        title = str(res.get("title") or "").strip()
        if title:
            out["title"] = title
        if busy and res.get("activity"):
            out["activity"] = res["activity"]
        if (busy or res.get("plan")) and res.get("current_stage"):
            out["current_stage"] = res["current_stage"]
        if res.get("services_running"):
            out["services_running"] = int(res["services_running"])
        if res.get("services"):
            out["services"] = res["services"]
        if res.get("tasks"):
            out["tasks"] = res["tasks"]
        if res.get("possible_hang"):
            out["possible_hang"] = True
        tools = res.get("recent_tools") or []
        if tools and (busy or status_only):
            out["tools"] = tools[:3]
        if res.get("has_error"):
            out["error"] = True
        if dedup:
            out["dedup"] = True
        if not status_only:
            reply = res.get("latest_response") or ""
            if reply:
                out["reply"] = reply
            if has_more:
                out["has_more"] = True
                out["total_chars"] = int(res.get("response_total_chars") or 0)
            if truncated_end:
                out["from_end"] = True
        return out

    async def _safe_snapshot(
        cid: str,
        offset: int = 0,
        max_chars: int = 3500,
        from_end: bool = False,
    ) -> Dict[str, Any]:
        try:
            return await asyncio.wait_for(
                asyncio.to_thread(_build_task_result, cid, offset, max_chars, from_end),
                timeout=3.0,
            )
        except HTTPException:
            raise
        except Exception:
            return {
                "conversation_id": cid,
                "title": "",
                "state": "running",
                "busy": True,
                "is_running": True,
                "activity": "processing",
                "has_error": False,
                "total_steps": 0,
                "last_activity_at": None,
                "idle_sec": None,
                "model": "",
                "model_name": "",
                "plan": [],
                "current_stage": "",
                "services": [],
                "tasks": [],
                "services_running": 0,
                "possible_hang": False,
                "assistant_msg_count": 0,
                "recent_tools": [],
                "response_total_chars": 0,
                "has_more": False,
                "truncated_end": False,
                "latest_response": "",
            }

    async def _wait_for_result(
        cid: str,
        wait_seconds: float,
        min_assistant_msgs: int = 1,
        offset: int = 0,
        max_chars: int = 3500,
        from_end: bool = False,
        initial_delay: float = 1.5,
    ) -> Dict[str, Any]:
        capped = max(0.0, min(float(wait_seconds or 0.0), float(MAX_TOTAL_WAIT_SEC)))
        deadline = time.monotonic() + capped
        if capped > 0.0 and initial_delay > 0.0:
            await asyncio.sleep(min(initial_delay, capped))
        while True:
            result = await _safe_snapshot(cid, offset=offset, max_chars=max_chars, from_end=from_end)
            done = (
                (not result["busy"])
                and (result.get("state") == "idle")
                and (result["assistant_msg_count"] >= min_assistant_msgs)
                and bool(result["latest_response"])
            )
            left = deadline - time.monotonic()
            if done or left <= 0.0:
                return result
            await asyncio.sleep(min(1.5, left))

    def _finalize_polled_receipt(
        polled: Dict[str, Any],
        min_assistant_msgs: int,
        deduplicated: bool = False,
        require_content: bool = True,
        status_only: bool = False,
        fallback_model: str = "",
        fallback_model_name: str = "",
    ) -> Dict[str, Any]:
        is_completed = (
            (not polled.get("busy", polled.get("is_running", False)))
            and (polled.get("state") == "idle")
            and (int(polled.get("assistant_msg_count") or 0) >= min_assistant_msgs)
            and ((not require_content) or bool(polled.get("latest_response")))
        )
        return _compact_task_out(
            polled,
            status_only=status_only,
            dedup=deduplicated,
            completed_override=is_completed,
            fallback_model=fallback_model,
            fallback_model_name=fallback_model_name,
        )

    def _resolve_cid_from_args(args: Dict[str, Any], required: bool = True) -> tuple[str, Optional[Dict[str, Any]]]:
        cid = str(args.get("conversation_id") or "").strip()
        chat_query = str(args.get("chat_query") or "").strip()
        proj_filter = str(args.get("project") or "").strip()
        if cid:
            return cid, None
        if not (chat_query or proj_filter):
            if required:
                raise ValueError("conversation_id or chat_query is required")
            return "", None
        if search_conversations_fn is None:
            raise ValueError("search_conversations is not available")
        found = search_conversations_fn(query=chat_query, project=proj_filter, limit=5).get("conversations", [])
        if not found:
            return "", {"ok": False, "err": "no_match"}
        exact = [c for c in found if chat_query and c.get("title", "").lower() == chat_query.lower()]
        if len(exact) == 1:
            return exact[0]["id"], None
        if len(found) == 1:
            return found[0]["id"], None
        return "", {"ok": False, "err": "ambiguous", "matches": found}

    async def _call_tool(name: str, args: Dict[str, Any]) -> Dict[str, Any]:
        if name == "list_models":
            if list_models_fn is None:
                raise ValueError("list_models is not enabled on this server")
            return await asyncio.to_thread(list_models_fn, None)

        if name == "get_usage":
            if get_usage_fn is None:
                raise ValueError("get_usage is not enabled on this server")
            cid, err_obj = _resolve_cid_from_args(args, required=False)
            if err_obj is not None:
                return err_obj
            return await asyncio.to_thread(get_usage_fn, cid, None)

        if name == "list_projects":
            res = await asyncio.to_thread(list_projects_fn, None)
            projs = res.get("projects", [])
            kw = str(args.get("keyword") or "").strip().lower()
            if kw:
                projs = [p for p in projs if kw in p.get("name", "").lower() or kw in p.get("path", "").lower()]
            compact: List[Dict[str, Any]] = []
            for p in projs:
                item: Dict[str, Any] = {
                    "name": p.get("name", ""),
                    "path": p.get("path", ""),
                    "status": p.get("status", "ok"),
                    "conversations_count": int(p.get("conversations_count") or 0),
                }
                if p.get("project_id"):
                    item["project_id"] = p["project_id"]
                if p.get("active_conversations"):
                    item["active_conversations"] = int(p["active_conversations"])
                compact.append(item)
            return {"projects": compact}

        if name == "list_conversations":
            limit = max(1, min(int(args.get("limit") or 5), 30))
            q = str(args.get("query") or "").strip()
            proj = str(args.get("project") or "").strip()
            if search_conversations_fn is not None:
                return search_conversations_fn(query=q, project=proj, limit=limit)
            res = list_conversations_fn(query=q, project=proj, limit=limit)
            return {"conversations": res.get("conversations", [])[:limit]}

        if name == "create_and_send_task":
            req_start = time.monotonic()
            orig_prompt = str(args.get("prompt") or "").strip()
            proj_path = str(args.get("project_path") or "").strip()
            model_arg = str(args.get("model") or "").strip()
            req_id_arg = str(args.get("request_id") or args.get("message_id") or "").strip()
            if req_id_arg:
                fp_key = _make_dispatch_fingerprint("create_reqid", proj_path.strip().lower(), req_id_arg)
                entry_ttl = IDEMPOTENCY_TTL_SEC
            else:
                fp_key = _make_dispatch_fingerprint("create", proj_path.strip().lower(), f"{model_arg}|{orig_prompt}")
                entry_ttl = DEDUP_TTL_SEC
            raw_prompt = orig_prompt
            if proj_path and raw_prompt and not raw_prompt.startswith("[Dir:") and not raw_prompt.startswith("[Carpeta de trabajo:"):
                raw_prompt = f"[Dir: {proj_path}] {raw_prompt}"
            wait_sec = max(0.0, min(float(args.get("wait_seconds") or 0), float(MAX_TOTAL_WAIT_SEC)))

            cid = ""
            used_model = ""
            used_model_name = ""
            msg_id = req_id_arg or f"msg_{secrets.token_hex(6)}"
            deduplicated = False
            for _attempt in range(2):
                pending_event: Optional[asyncio.Event] = None
                existing_rec: Optional[Dict[str, Any]] = None
                own_entry: Optional[Dict[str, Any]] = None

                async with _DISPATCH_LOCK:
                    now_ts = time.monotonic()
                    _cleanup_recent_dispatches(now_ts)
                    existing = _RECENT_DISPATCHES.get(fp_key)
                    if existing is not None:
                        if existing.get("status") == "ready" and existing.get("cid"):
                            cid = str(existing["cid"])
                            used_model = str(existing.get("model") or "")
                            used_model_name = str(existing.get("model_name") or "")
                            msg_id = str(existing.get("message_id") or msg_id)
                            deduplicated = True
                            break
                        if existing.get("status") == "pending":
                            existing_rec = existing
                            pending_event = existing.get("event")
                    if existing_rec is None:
                        own_entry = {
                            "status": "pending",
                            "ts": now_ts,
                            "ttl": entry_ttl,
                            "event": asyncio.Event(),
                            "cid": "",
                            "model": "",
                            "model_name": "",
                            "message_id": msg_id,
                        }
                        _RECENT_DISPATCHES[fp_key] = own_entry

                if pending_event is not None and existing_rec is not None:
                    wait_budget = max(0.0, min(8.0, float(MAX_TOTAL_WAIT_SEC) - (time.monotonic() - req_start)))
                    if wait_budget > 0.0:
                        try:
                            await asyncio.wait_for(pending_event.wait(), timeout=wait_budget)
                        except asyncio.TimeoutError:
                            pass
                    if existing_rec.get("status") == "ready" and existing_rec.get("cid"):
                        cid = str(existing_rec["cid"])
                        used_model = str(existing_rec.get("model") or "")
                        used_model_name = str(existing_rec.get("model_name") or "")
                        msg_id = str(existing_rec.get("message_id") or msg_id)
                        deduplicated = True
                        break
                    if existing_rec.get("status") == "pending":
                        return {
                            "ok": True,
                            "status": "dispatched",
                            "id": "",
                            "message_id": str(existing_rec.get("message_id") or msg_id),
                            "dedup": True,
                        }
                    continue

                req = create_conv_req_cls(
                    prompt=raw_prompt,
                    title=args.get("title"),
                    model=args.get("model"),
                    project_path=args.get("project_path"),
                )
                try:
                    res = await asyncio.to_thread(create_conversation_fn, req, None)
                    cid = str(res.get("conversationId") or "")
                    used_model = str(res.get("model") or "")
                    used_model_name = str(res.get("model_name") or "")
                except Exception:
                    async with _DISPATCH_LOCK:
                        if own_entry is not None and _RECENT_DISPATCHES.get(fp_key) is own_entry:
                            _RECENT_DISPATCHES.pop(fp_key, None)
                        if own_entry is not None:
                            own_entry["status"] = "failed"
                            own_entry["event"].set()
                    raise

                async with _DISPATCH_LOCK:
                    if own_entry is not None:
                        if cid:
                            own_entry["cid"] = cid
                            own_entry["model"] = used_model
                            own_entry["model_name"] = used_model_name
                            own_entry["message_id"] = msg_id
                            own_entry["status"] = "ready"
                            own_entry["ts"] = time.monotonic()
                        else:
                            if _RECENT_DISPATCHES.get(fp_key) is own_entry:
                                _RECENT_DISPATCHES.pop(fp_key, None)
                            own_entry["status"] = "failed"
                        own_entry["event"].set()
                break

            if wait_sec > 0.0 and cid:
                remaining = max(0.0, min(wait_sec, float(MAX_TOTAL_WAIT_SEC)) - (time.monotonic() - req_start))
                if remaining > 0.5:
                    polled = await _wait_for_result(
                        cid,
                        remaining,
                        min_assistant_msgs=1,
                        initial_delay=0.0 if deduplicated else 1.2,
                    )
                else:
                    polled = await _safe_snapshot(cid)
                out_p = _finalize_polled_receipt(
                    polled,
                    min_assistant_msgs=1,
                    deduplicated=deduplicated,
                    fallback_model=used_model,
                    fallback_model_name=used_model_name,
                )
                out_p["message_id"] = msg_id
                if req_id_arg:
                    out_p["request_id"] = req_id_arg
                return out_p

            out: Dict[str, Any] = {
                "ok": True,
                "status": "dispatched",
                "id": cid,
                "message_id": msg_id,
                "dedup": deduplicated,
                "busy": True,
                "is_partial": True,
            }
            if req_id_arg:
                out["request_id"] = req_id_arg
            if used_model:
                out["model"] = used_model
            if used_model_name:
                out["model_name"] = used_model_name
            return out

        if name == "send_message":
            req_start = time.monotonic()
            cid, err_obj = _resolve_cid_from_args(args, required=True)
            if err_obj is not None:
                return err_obj
            content_raw = str(args.get("content") or "")
            model_arg = str(args.get("model") or "").strip()
            interrupt = bool(args.get("interrupt") or False)
            req_id_arg = str(args.get("request_id") or args.get("message_id") or "").strip()
            wait_sec = max(0.0, min(float(args.get("wait_seconds") or 0), float(MAX_TOTAL_WAIT_SEC)))
            if req_id_arg:
                fp_key = _make_dispatch_fingerprint("send_reqid", cid, req_id_arg)
                entry_ttl = IDEMPOTENCY_TTL_SEC
            else:
                fp_payload = f"{int(interrupt)}|{model_arg}|{content_raw.strip()}"
                fp_key = _make_dispatch_fingerprint("send", cid, fp_payload)
                entry_ttl = DEDUP_TTL_SEC

            prev_count = 0
            used_model = ""
            used_model_name = ""
            msg_id = req_id_arg or f"msg_{secrets.token_hex(6)}"
            deduplicated = False
            for _attempt in range(2):
                pending_event = None
                existing_rec = None
                own_entry = None

                async with _DISPATCH_LOCK:
                    now_ts = time.monotonic()
                    _cleanup_recent_dispatches(now_ts)
                    existing = _RECENT_DISPATCHES.get(fp_key)
                    if existing is not None:
                        if existing.get("status") == "ready" and existing.get("cid"):
                            prev_count = int(existing.get("prev_count") or 0)
                            used_model = str(existing.get("model") or "")
                            used_model_name = str(existing.get("model_name") or "")
                            msg_id = str(existing.get("message_id") or msg_id)
                            deduplicated = True
                            break
                        if existing.get("status") == "pending":
                            existing_rec = existing
                            pending_event = existing.get("event")
                    if existing_rec is None:
                        own_entry = {
                            "status": "pending",
                            "ts": now_ts,
                            "ttl": entry_ttl,
                            "event": asyncio.Event(),
                            "cid": cid,
                            "prev_count": 0,
                            "model": "",
                            "model_name": "",
                            "message_id": msg_id,
                        }
                        _RECENT_DISPATCHES[fp_key] = own_entry

                if pending_event is not None and existing_rec is not None:
                    wait_budget = max(0.0, min(8.0, float(MAX_TOTAL_WAIT_SEC) - (time.monotonic() - req_start)))
                    if wait_budget > 0.0:
                        try:
                            await asyncio.wait_for(pending_event.wait(), timeout=wait_budget)
                        except asyncio.TimeoutError:
                            pass
                    if existing_rec.get("status") == "ready" and existing_rec.get("cid"):
                        prev_count = int(existing_rec.get("prev_count") or 0)
                        used_model = str(existing_rec.get("model") or "")
                        used_model_name = str(existing_rec.get("model_name") or "")
                        msg_id = str(existing_rec.get("message_id") or msg_id)
                        deduplicated = True
                        break
                    if existing_rec.get("status") == "pending":
                        return {
                            "ok": True,
                            "status": "dispatched",
                            "id": cid,
                            "message_id": str(existing_rec.get("message_id") or msg_id),
                            "dedup": True,
                            "busy": True,
                            "is_partial": True,
                        }
                    continue

                try:
                    if fast_conv_meta_fn is not None:
                        meta = await asyncio.to_thread(fast_conv_meta_fn, cid, True)
                        prev_count = int(meta.get("assistant_msg_count") or 0)
                    else:
                        try:
                            prev_res = await asyncio.to_thread(_build_task_result, cid)
                            prev_count = int(prev_res.get("assistant_msg_count") or 0)
                        except HTTPException:
                            raise
                        except Exception:
                            prev_count = 0

                    req = send_msg_req_cls(
                        content=content_raw,
                        model=args.get("model"),
                        interrupt=interrupt,
                    )
                    send_res = await asyncio.to_thread(send_message_fn, cid, req, None)
                    used_model = str(send_res.get("model") or "")
                    used_model_name = str(send_res.get("model_name") or "")
                except Exception:
                    async with _DISPATCH_LOCK:
                        if own_entry is not None and _RECENT_DISPATCHES.get(fp_key) is own_entry:
                            _RECENT_DISPATCHES.pop(fp_key, None)
                        if own_entry is not None:
                            own_entry["status"] = "failed"
                            own_entry["event"].set()
                    raise

                async with _DISPATCH_LOCK:
                    if own_entry is not None:
                        own_entry["cid"] = cid
                        own_entry["prev_count"] = prev_count
                        own_entry["model"] = used_model
                        own_entry["model_name"] = used_model_name
                        own_entry["message_id"] = msg_id
                        own_entry["status"] = "ready"
                        own_entry["ts"] = time.monotonic()
                        own_entry["event"].set()
                break

            if wait_sec > 0.0:
                remaining = max(0.0, min(wait_sec, float(MAX_TOTAL_WAIT_SEC)) - (time.monotonic() - req_start))
                if remaining > 0.5:
                    polled = await _wait_for_result(
                        cid,
                        remaining,
                        min_assistant_msgs=prev_count + 1,
                        initial_delay=0.0 if deduplicated else 1.2,
                    )
                else:
                    polled = await _safe_snapshot(cid)
                res_out = _finalize_polled_receipt(
                    polled,
                    min_assistant_msgs=prev_count + 1,
                    deduplicated=deduplicated,
                    fallback_model=used_model,
                    fallback_model_name=used_model_name,
                )
                res_out["message_id"] = msg_id
                if req_id_arg:
                    res_out["request_id"] = req_id_arg
                if interrupt:
                    res_out["interrupted"] = True
                return res_out

            res_out = {
                "ok": True,
                "status": "dispatched",
                "id": cid,
                "message_id": msg_id,
                "dedup": deduplicated,
                "busy": True,
                "is_partial": True,
            }
            if req_id_arg:
                res_out["request_id"] = req_id_arg
            if used_model:
                res_out["model"] = used_model
            if used_model_name:
                res_out["model_name"] = used_model_name
            if interrupt:
                res_out["interrupted"] = True
            return res_out

        if name == "get_task_result":
            req_start = time.monotonic()
            cid = str(args.get("conversation_id") or "").strip()
            if not cid:
                raise ValueError("conversation_id is required")
            status_only = bool(args.get("status_only") or False)
            from_end = bool(args.get("from_end") or False)
            offset = max(0, int(args.get("offset") or 0))
            max_chars = max(300, min(int(args.get("max_chars") or 3500), 20000))
            wait_sec = max(0.0, min(float(args.get("wait_seconds") or 0), float(MAX_TOTAL_WAIT_SEC)))
            if wait_sec > 0.0:
                remaining = max(0.0, min(wait_sec, float(MAX_TOTAL_WAIT_SEC)) - (time.monotonic() - req_start))
                if remaining > 0.0:
                    polled = await _wait_for_result(
                        cid,
                        remaining,
                        min_assistant_msgs=1,
                        offset=offset,
                        max_chars=max_chars,
                        from_end=from_end,
                        initial_delay=0.0,
                    )
                else:
                    polled = await _safe_snapshot(cid, offset=offset, max_chars=max_chars, from_end=from_end)
                return _compact_task_out(polled, status_only=status_only)
            res = await asyncio.to_thread(_build_task_result, cid, offset, max_chars, from_end)
            return _compact_task_out(res, status_only=status_only)

        if name == "list_files":
            p = str(args.get("path") or "").strip()
            if not p:
                raise ValueError("path is required")
            if ensure_allowed_path_fn is None:
                raise HTTPException(status_code=500, detail="Sandbox de rutas no configurado")
            p = str(ensure_allowed_path_fn(p))
            return list_files_fn(path=p, _=None)

        if name == "read_file_snippet":
            raw_path = str(args.get("path") or "").strip()
            if not raw_path:
                raise ValueError("path is required")
            if ensure_allowed_path_fn is None:
                raise HTTPException(status_code=500, detail="Sandbox de rutas no configurado")
            p = ensure_allowed_path_fn(raw_path)
            if not p.exists() or not p.is_file():
                raise ValueError(f"File not found: {p}")
            start = max(1, int(args.get("start_line") or 1))
            end = int(args.get("end_line") or (start + 199))
            end = min(end, start + 199)
            lines: List[str] = []
            with open(p, "r", encoding="utf-8", errors="replace") as f:
                for idx, line in enumerate(f, start=1):
                    if idx < start:
                        continue
                    if idx > end:
                        break
                    lines.append(f"{idx}: {line.rstrip()}")
            return {
                "path": str(p.resolve()),
                "start_line": start,
                "end_line": start + len(lines) - 1 if lines else start,
                "content": "\n".join(lines),
            }

        if name == "check_server_health":
            detail = bool(args.get("detail") or False)
            return health_fn(detail=detail, _=None)

        if name == "get_task_status":
            if get_task_status_fn is None:
                raise ValueError("get_task_status is not enabled")
            cid = str(args.get("conversation_id") or "").strip()
            chat_query = str(args.get("chat_query") or "").strip()
            proj_filter = str(args.get("project") or "").strip()
            if not cid and (chat_query or proj_filter):
                if search_conversations_fn is None:
                    raise ValueError("search_conversations is not available")
                found = search_conversations_fn(query=chat_query, project=proj_filter, limit=5).get("conversations", [])
                if not found:
                    return {"ok": False, "err": "no_match"}
                exact = [c for c in found if chat_query and c.get("title", "").lower() == chat_query.lower()]
                if len(exact) == 1:
                    cid = exact[0]["id"]
                elif len(found) == 1:
                    cid = found[0]["id"]
                else:
                    return {"ok": False, "err": "ambiguous", "matches": found}
            return await asyncio.to_thread(get_task_status_fn, cid)

        if name == "stop_task":
            cid = str(args.get("conversation_id") or "").strip()
            chat_query = str(args.get("chat_query") or "").strip()
            proj_filter = str(args.get("project") or "").strip()
            if not cid:
                if not (chat_query or proj_filter):
                    raise ValueError("conversation_id or chat_query is required")
                if search_conversations_fn is None:
                    raise ValueError("search_conversations is not available")
                found = search_conversations_fn(query=chat_query, project=proj_filter, limit=5).get("conversations", [])
                if not found:
                    return {"ok": False, "err": "no_match"}
                exact = [c for c in found if chat_query and c.get("title", "").lower() == chat_query.lower()]
                if len(exact) == 1:
                    cid = exact[0]["id"]
                elif len(found) == 1:
                    cid = found[0]["id"]
                else:
                    return {"ok": False, "err": "ambiguous", "matches": found}
            return await asyncio.to_thread(stop_task_fn, cid, True, None)

        if name == "create_project":
            if create_project_fn is None or create_project_req_cls is None:
                raise ValueError("create_project is not enabled on this server")
            proj_name = str(args.get("name") or "").strip()
            if not proj_name:
                raise ValueError("name is required")
            root_path = args.get("root_path")
            req = create_project_req_cls(name=proj_name, root_path=root_path)
            return await asyncio.to_thread(create_project_fn, req, None)

        if name == "delete_conversation":
            if delete_conversation_fn is None or delete_conv_req_cls is None:
                raise ValueError("delete_conversation is not enabled on this server")
            cid, err_obj = _resolve_cid_from_args(args, required=True)
            if err_obj is not None:
                return err_obj
            req = delete_conv_req_cls(
                confirm=bool(args.get("confirm") is True),
                dry_run=bool(args.get("dry_run") or False),
                force=bool(args.get("force") or False),
                caller_conversation_id=args.get("caller_conversation_id"),
            )
            return await asyncio.to_thread(delete_conversation_fn, cid, req, None)

        if name == "delete_project":
            if delete_project_fn is None or delete_project_req_cls is None:
                raise ValueError("delete_project is not enabled on this server")
            proj_val = str(args.get("project") or "").strip()
            if not proj_val:
                raise ValueError("project is required")
            req = delete_project_req_cls(
                project=proj_val,
                delete_files=bool(args.get("delete_files") or False),
                delete_conversations=bool(args.get("delete_conversations") or False),
                confirm=bool(args.get("confirm") is True),
                dry_run=bool(args.get("dry_run") or False),
                force=bool(args.get("force") or False),
                caller_conversation_id=args.get("caller_conversation_id"),
            )
            return await asyncio.to_thread(delete_project_fn, req, None)

        if name == "cleanup_orphans":
            if cleanup_orphans_fn is None or cleanup_orphans_req_cls is None:
                raise ValueError("cleanup_orphans is not enabled on this server")
            dry_val = True if ("dry_run" not in args or args.get("dry_run") is None) else bool(args.get("dry_run"))
            req = cleanup_orphans_req_cls(
                dry_run=dry_val,
                confirm=bool(args.get("confirm") is True),
                delete_orphan_projects=True if "delete_orphan_projects" not in args else bool(args.get("delete_orphan_projects")),
                delete_orphan_conversations=bool(args.get("delete_orphan_conversations") or False),
                caller_conversation_id=args.get("caller_conversation_id"),
            )
            return await asyncio.to_thread(cleanup_orphans_fn, req, None)

        if name == "search_in_files":
            raw_target = str(args.get("path") or "").strip()
            if not raw_target:
                raise ValueError("path is required")
            if ensure_allowed_path_fn is None:
                raise HTTPException(status_code=500, detail="Sandbox de rutas no configurado")
            target = ensure_allowed_path_fn(raw_target)
            query = str(args.get("query") or "").strip()
            if not query:
                raise ValueError("query is required")
            if not target.exists():
                raise ValueError(f"Path not found: {target}")
            ext = str(args.get("file_ext") or "").strip().lower()
            if ext and not ext.startswith("."):
                ext = "." + ext
            max_results = max(1, min(int(args.get("max_results") or 30), 80))

            def _do_search() -> Dict[str, Any]:
                skip_dirs = {".git", "node_modules", "__pycache__", "build", ".gradle", ".idea", "venv", ".venv"}
                q_low = query.lower()
                matches: List[Dict[str, Any]] = []
                scanned_files = 0
                truncated = False

                files_iter = [target] if target.is_file() else []
                if target.is_dir():
                    for root, dirs, files in os.walk(target):
                        dirs[:] = [d for d in dirs if d not in skip_dirs and not d.startswith(".git")]
                        for fn in files:
                            files_iter.append(Path(root) / fn)

                for fp in files_iter:
                    try:
                        fp = ensure_allowed_path_fn(str(fp))
                    except Exception:
                        continue
                    if ext and fp.suffix.lower() != ext:
                        continue
                    try:
                        if fp.stat().st_size > 1024 * 1024:
                            continue
                    except OSError:
                        continue
                    scanned_files += 1
                    try:
                        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                            for line_no, line in enumerate(f, 1):
                                if q_low in line.lower():
                                    matches.append({
                                        "path": str(fp),
                                        "line": line_no,
                                        "text": line.strip()[:240],
                                    })
                                    if len(matches) >= max_results:
                                        truncated = True
                                        return {
                                            "query": query,
                                            "scanned_files": scanned_files,
                                            "match_count": len(matches),
                                            "truncated": truncated,
                                            "matches": matches,
                                        }
                    except Exception:
                        continue

                return {
                    "query": query,
                    "scanned_files": scanned_files,
                    "match_count": len(matches),
                    "truncated": truncated,
                    "matches": matches,
                }

            return await asyncio.to_thread(_do_search)

        raise ValueError(f"Unknown tool: {name}")

    # ---------- MCP Streamable HTTP Endpoint (/mcp) ----------

    def _log_rpc(detail: str) -> None:
        try:
            logging.getLogger("antigravity_mcp.debug").info("RPC %s", detail)
        except Exception:
            pass

    async def _handle_jsonrpc(msg: Dict[str, Any], accept_hdr: str = "") -> Optional[Dict[str, Any]]:
        req_id = msg.get("id")
        method = msg.get("method", "")
        params = msg.get("params") or {}

        # Notification (no id) -> no JSON-RPC response body
        if req_id is None:
            _log_rpc(f"notify method={method}")
            return None

        if method == "initialize":
            client_proto = params.get("protocolVersion") or "2025-03-26"
            _log_rpc(f"initialize proto={client_proto} accept={accept_hdr}")
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": client_proto,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {"name": "antigravity-remote-mcp", "version": "1.7.0"},
                    "instructions": (
                        "Antigravity coordinator MCP. Use list_models for exact model IDs/names and get_usage for quota/tokens. "
                        "Wait max 25s (wait_seconds). Check busy/services/tasks/plan with get_task_status "
                        "(ask Antigravity to maintain a task.md checklist with - [ ] / - [/] / - [x] for explicit multi-stage plans); "
                        "interrupt with send_message(interrupt=true) or stop_task; read final/partial output with get_task_result. "
                        "Before delete_conversation/delete_project/cleanup_orphans, run dry_run=true first, then confirm=true."
                    ),
                },
            }

        if method == "ping":
            _log_rpc("ping")
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            _log_rpc(f"tools/list accept={accept_hdr}")
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": MCP_TOOLS}}

        if method == "tools/call":
            tool_name = params.get("name", "")
            tool_args = params.get("arguments") or {}
            try:
                out = await _call_tool(tool_name, tool_args)
                txt = json.dumps(out, ensure_ascii=False, separators=(",", ":"))
                _log_rpc(f"tools/call name={tool_name} ok len={len(txt)}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": txt}],
                        "isError": False,
                    },
                }
            except HTTPException as he:
                _log_rpc(f"tools/call name={tool_name} http_err={he.status_code} {he.detail}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error {he.status_code}: {he.detail}"}],
                        "isError": True,
                    },
                }
            except Exception as e:
                _log_rpc(f"tools/call name={tool_name} err={e}")
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": f"Error: {e}"}],
                        "isError": True,
                    },
                }

        _log_rpc(f"unknown method={method}")
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }

    @router.post("/mcp")
    @router.post("/mcp/{path_token}")
    async def mcp_post(request: Request, path_token: str = ""):
        unauth = _check_mcp_auth(request, path_token=path_token)
        if unauth is not None:
            return unauth

        try:
            payload = await request.json()
        except Exception:
            return JSONResponse(
                status_code=400,
                content={"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "Parse error"}},
            )

        accept_hdr = request.headers.get("accept", "")
        session_id = request.headers.get("mcp-session-id") or secrets.token_hex(16)
        headers = {"Mcp-Session-Id": session_id}

        if isinstance(payload, list):
            results = []
            for item in payload:
                if isinstance(item, dict):
                    resp = await _handle_jsonrpc(item, accept_hdr)
                    if resp is not None:
                        results.append(resp)
            if not results:
                return Response(status_code=202, headers=headers)
            return JSONResponse(status_code=200, content=results, headers=headers)

        if isinstance(payload, dict):
            resp = await _handle_jsonrpc(payload, accept_hdr)
            if resp is None:
                return Response(status_code=202, headers=headers)
            return JSONResponse(status_code=200, content=resp, headers=headers)

        return JSONResponse(
            status_code=400,
            content={"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}},
        )

    @router.get("/mcp")
    @router.get("/mcp/{path_token}")
    async def mcp_get(request: Request, path_token: str = ""):
        unauth = _check_mcp_auth(request, path_token=path_token)
        if unauth is not None:
            return unauth

        session_id = request.headers.get("mcp-session-id") or secrets.token_hex(16)

        async def _sse_stream():
            yield ": connected\n\n"
            while not await request.is_disconnected():
                await asyncio.sleep(15)
                yield ": keepalive\n\n"

        return StreamingResponse(
            _sse_stream(),
            media_type="text/event-stream",
            headers={
                "Cache-Control": "no-cache",
                "Connection": "keep-alive",
                "Mcp-Session-Id": session_id,
            },
        )

    @router.head("/mcp")
    @router.head("/mcp/{path_token}")
    async def mcp_head(request: Request, path_token: str = ""):
        unauth = _check_mcp_auth(request, path_token=path_token)
        if unauth is not None:
            return unauth
        return Response(status_code=200)

    @router.delete("/mcp")
    @router.delete("/mcp/{path_token}")
    async def mcp_delete(request: Request, path_token: str = ""):
        unauth = _check_mcp_auth(request, path_token=path_token)
        if unauth is not None:
            return unauth
        return Response(status_code=200)

    return router
