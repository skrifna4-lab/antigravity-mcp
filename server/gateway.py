import argparse
import concurrent.futures
import ctypes
import ctypes.wintypes
from datetime import datetime, timezone
import json
import logging
from logging.handlers import RotatingFileHandler
import os
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

import uvicorn
from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

try:
    import psutil  # type: ignore
except Exception:
    psutil = None


def _resolve_runtime_data_dir() -> Path:
    """Devuelve el directorio persistente de datos/configuración (compatible con PyInstaller --onefile)."""
    env_dir = os.environ.get("ANTIGRAVITY_MCP_DIR", "").strip()
    if env_dir:
        return Path(os.path.expandvars(env_dir)).expanduser().resolve()
    if getattr(sys, "frozen", False):
        return Path(sys.executable).resolve().parent
    return Path(__file__).resolve().parent


BASE_DIR = _resolve_runtime_data_dir()
LOGS_DIR = BASE_DIR / "logs"
CONFIG_PATH = (
    Path(os.path.expandvars(os.environ["ANTIGRAVITY_MCP_CONFIG"])).expanduser().resolve()
    if os.environ.get("ANTIGRAVITY_MCP_CONFIG", "").strip()
    else BASE_DIR / "config.json"
)
DELETIONS_LOG_PATH = LOGS_DIR / "deletions.log"

ANTIGRAVITY_HOME = Path(os.path.expandvars(r"%USERPROFILE%\.gemini\antigravity"))
DAEMON_DIR = (
    Path(os.path.expandvars(os.environ["ANTIGRAVITY_DAEMON_DIR"])).expanduser().resolve()
    if os.environ.get("ANTIGRAVITY_DAEMON_DIR", "").strip()
    else ANTIGRAVITY_HOME / "daemon"
)
BRAIN_DIR = ANTIGRAVITY_HOME / "brain"
CONVERSATIONS_DIR = ANTIGRAVITY_HOME / "conversations"
CONV_SUMMARIES_DB = ANTIGRAVITY_HOME / "conversation_summaries.db"
PROJECTS_CONFIG_DIR = Path(os.path.expandvars(r"%USERPROFILE%\.gemini\config\projects"))
AGY_EXE = Path(os.path.expandvars(r"%USERPROFILE%\.gemini\bin\agy.exe"))
AGENTAPI_BAT = ANTIGRAVITY_HOME / "bin" / "agentapi.bat"

_PLACEHOLDER_TOKENS = {"", "CHANGE_ME_GENERATE_A_RANDOM_SECRET", "YOUR_SECRET_TOKEN_HERE", "REPLACE_ME"}

_logger = logging.getLogger("antigravity_mcp")
_mcp_debug_logger_obj = logging.getLogger("antigravity_mcp.debug")


def _configure_logging() -> None:
    """Configura logs rotativos en <DATA_DIR>/logs/ (gateway.log y mcp_debug.log)."""
    LOGS_DIR.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s [%(levelname)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S")

    _logger.setLevel(logging.INFO)
    _logger.handlers.clear()
    _logger.propagate = False
    gw_handler = RotatingFileHandler(
        LOGS_DIR / "gateway.log",
        maxBytes=5 * 1024 * 1024,
        backupCount=5,
        encoding="utf-8",
    )
    gw_handler.setFormatter(fmt)
    _logger.addHandler(gw_handler)
    if sys.stdout is not None and not getattr(sys, "frozen", False):
        stream_h = logging.StreamHandler(sys.stdout)
        stream_h.setFormatter(fmt)
        _logger.addHandler(stream_h)

    _mcp_debug_logger_obj.setLevel(logging.INFO)
    _mcp_debug_logger_obj.handlers.clear()
    _mcp_debug_logger_obj.propagate = False
    dbg_handler = RotatingFileHandler(
        LOGS_DIR / "mcp_debug.log",
        maxBytes=2 * 1024 * 1024,
        backupCount=3,
        encoding="utf-8",
    )
    dbg_handler.setFormatter(logging.Formatter("[%(asctime)s] %(message)s", datefmt="%Y-%m-%d %H:%M:%S"))
    _mcp_debug_logger_obj.addHandler(dbg_handler)


def _apply_runtime_paths(
    data_dir: Optional[str] = None,
    config_path: Optional[str] = None,
    daemon_dir: Optional[str] = None,
) -> None:
    global BASE_DIR, LOGS_DIR, CONFIG_PATH, DELETIONS_LOG_PATH, DAEMON_DIR
    if data_dir:
        BASE_DIR = Path(os.path.expandvars(data_dir)).expanduser().resolve()
        os.environ["ANTIGRAVITY_MCP_DIR"] = str(BASE_DIR)
    LOGS_DIR = BASE_DIR / "logs"
    DELETIONS_LOG_PATH = LOGS_DIR / "deletions.log"
    if config_path:
        CONFIG_PATH = Path(os.path.expandvars(config_path)).expanduser().resolve()
        os.environ["ANTIGRAVITY_MCP_CONFIG"] = str(CONFIG_PATH)
    elif data_dir:
        CONFIG_PATH = BASE_DIR / "config.json"
    if daemon_dir:
        DAEMON_DIR = Path(os.path.expandvars(daemon_dir)).expanduser().resolve()
        os.environ["ANTIGRAVITY_DAEMON_DIR"] = str(DAEMON_DIR)
    _configure_logging()


_configure_logging()


def load_config() -> Dict[str, Any]:
    if not CONFIG_PATH.is_file():
        raise HTTPException(
            status_code=503,
            detail=f"Archivo de configuración no encontrado: {CONFIG_PATH}. Ejecuta install-mcp.bat o crea config.json.",
        )
    with open(CONFIG_PATH, "r", encoding="utf-8") as f:
        return json.load(f)


def _expand_user_path(raw: str) -> Path:
    return Path(os.path.expandvars(raw.strip())).expanduser().resolve()


def get_allowed_roots() -> List[Path]:
    cfg = load_config()
    raw_roots = cfg.get("workspace_roots") or [r"%USERPROFILE%\proyectos-ia"]
    roots: List[Path] = []
    for r in raw_roots:
        if isinstance(r, str) and r.strip():
            roots.append(_expand_user_path(r))
    if not roots:
        raise HTTPException(status_code=500, detail="workspace_roots no configurado")
    return roots


def _is_within_root(resolved: Path, root: Path) -> bool:
    try:
        return os.path.normcase(os.path.commonpath([str(resolved), str(root)])) == os.path.normcase(str(root))
    except ValueError:
        return False


def ensure_path_in_sandbox(raw_path: str) -> Path:
    if not raw_path or not str(raw_path).strip():
        raise HTTPException(status_code=400, detail="Ruta vacía")
    resolved = _expand_user_path(str(raw_path))
    for root in get_allowed_roots():
        if _is_within_root(resolved, root):
            return resolved
    raise HTTPException(
        status_code=403,
        detail="Acceso denegado: la ruta está fuera de los directorios permitidos (workspace_roots)",
    )


app = FastAPI(title="Antigravity MCP Gateway", version="1.7.0")
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
    expose_headers=["WWW-Authenticate", "Mcp-Session-Id", "*"],
)


@app.middleware("http")
async def _mcp_debug_logger(request: Request, call_next):
    path = request.url.path
    if path.startswith("/mcp") or path.startswith("/.well-known") or path.startswith("/oauth"):
        resp = await call_next(request)
        try:
            ua = request.headers.get("user-agent", "")[:80]
            origin = request.headers.get("origin", "")
            has_auth = "yes" if request.headers.get("authorization") else "no"
            safe_path = "/mcp/<token>" if (path.startswith("/mcp/") and len(path) > 5) else path
            _mcp_debug_logger_obj.info(
                "%s %s -> %s | auth=%s | origin=%s | ua=%s",
                request.method,
                safe_path,
                resp.status_code,
                has_auth,
                origin,
                ua,
            )
        except Exception:
            pass
        return resp
    return await call_next(request)


def _get_valid_auth_token() -> str:
    expected = str(load_config().get("auth_token") or "").strip()
    if not expected or expected in _PLACEHOLDER_TOKENS or len(expected) < 16:
        raise HTTPException(
            status_code=503,
            detail="auth_token no configurado o inseguro (debe tener al menos 16 caracteres aleatorios en config.json)",
        )
    return expected


def verify_token(
    x_auth_token: Optional[str] = Header(default=None),
):
    expected = _get_valid_auth_token()
    if not x_auth_token or not secrets.compare_digest(x_auth_token, expected):
        raise HTTPException(status_code=401, detail="Acceso no autorizado")


def _probe_hub_file(hf: Path) -> Optional[Dict[str, Any]]:
    try:
        with open(hf, "r", encoding="utf-8") as f:
            data = json.load(f)
        port = data.get("httpPort")
        if port:
            req = urllib.request.Request(f"http://127.0.0.1:{port}/healthz", method="GET")
            with urllib.request.urlopen(req, timeout=0.6) as resp:
                if resp.status == 200:
                    data["_hubFile"] = hf.name
                    return data
    except Exception:
        pass
    return None


_HUBS_CACHE_LOCK = threading.Lock()
_HUBS_CACHE: Dict[str, Any] = {"ts": 0.0, "hubs": []}
_HUBS_CACHE_TTL = 3.0

_HUB_MONITOR_LOCK = threading.Lock()
_HUB_MONITOR_STATE: Dict[str, Any] = {
    "connected": False,
    "ports": [],
    "versions": [],
    "disconnects": 0,
    "reconnects": 0,
    "last_change_at": None,
}
_HUB_MONITOR_STOP = threading.Event()


def _parse_version_tuple(ver: str) -> Tuple[int, ...]:
    nums = re.findall(r"\d+", str(ver or ""))
    return tuple(int(x) for x in nums[:4]) if nums else (0,)


def get_all_active_hubs(force: bool = False) -> List[Dict[str, Any]]:
    now = time.monotonic()
    with _HUBS_CACHE_LOCK:
        if not force and _HUBS_CACHE["hubs"] and (now - float(_HUBS_CACHE["ts"])) < _HUBS_CACHE_TTL:
            return list(_HUBS_CACHE["hubs"])
    if not DAEMON_DIR.exists():
        with _HUBS_CACHE_LOCK:
            _HUBS_CACHE["ts"] = now
            _HUBS_CACHE["hubs"] = []
        return []
    hub_files = sorted(
        DAEMON_DIR.glob("hub_*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    if not hub_files:
        with _HUBS_CACHE_LOCK:
            _HUBS_CACHE["ts"] = now
            _HUBS_CACHE["hubs"] = []
        return []
    active: List[Dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=min(16, len(hub_files))) as pool:
        for res in pool.map(_probe_hub_file, hub_files):
            if res is not None:
                active.append(res)
    # Priorizar siempre el hub con versión más reciente (p. ej. 2.37.0 sobre un hub viejo)
    active.sort(key=lambda h: _parse_version_tuple(str(h.get("lsVersion") or "")), reverse=True)
    with _HUBS_CACHE_LOCK:
        _HUBS_CACHE["ts"] = now
        _HUBS_CACHE["hubs"] = list(active)
    return active


def _hub_monitor_loop(poll_disconnected_sec: float = 3.0, poll_connected_sec: float = 5.0) -> None:
    """Sondea hubs de Antigravity en segundo plano: espera al arranque y reconecta automáticamente tras reinicios."""
    ever_connected = False
    was_connected = False
    last_ports: List[int] = []
    last_wait_log = 0.0

    while not _HUB_MONITOR_STOP.is_set():
        try:
            hubs = get_all_active_hubs(force=True)
            ports = sorted(int(h.get("httpPort") or 0) for h in hubs if h.get("httpPort"))
            versions = [str(h.get("lsVersion") or "unknown") for h in hubs]
            connected = len(hubs) > 0

            if connected and not was_connected:
                with _HUB_MONITOR_LOCK:
                    _HUB_MONITOR_STATE["connected"] = True
                    _HUB_MONITOR_STATE["ports"] = ports
                    _HUB_MONITOR_STATE["versions"] = versions
                    _HUB_MONITOR_STATE["last_change_at"] = _epoch_to_iso(time.time())
                    if ever_connected:
                        _HUB_MONITOR_STATE["reconnects"] += 1
                if ever_connected:
                    _logger.info("[hub-monitor] Reconnected to Antigravity hub(s): ports=%s versions=%s", ports, versions)
                else:
                    _logger.info("[hub-monitor] Connected to Antigravity hub(s): ports=%s versions=%s", ports, versions)
                try:
                    with _MODEL_CATALOG_LOCK:
                        _MODEL_CATALOG_CACHE["ts"] = 0.0
                        _MODEL_CATALOG_CACHE["data"] = None
                except Exception:
                    pass
                ever_connected = True
                was_connected = True
                last_ports = ports

            elif connected and ports != last_ports:
                with _HUB_MONITOR_LOCK:
                    _HUB_MONITOR_STATE["ports"] = ports
                    _HUB_MONITOR_STATE["versions"] = versions
                    _HUB_MONITOR_STATE["last_change_at"] = _epoch_to_iso(time.time())
                    _HUB_MONITOR_STATE["reconnects"] += 1
                _logger.info("[hub-monitor] Antigravity hubs changed: %s -> %s (versions=%s)", last_ports, ports, versions)
                try:
                    with _MODEL_CATALOG_LOCK:
                        _MODEL_CATALOG_CACHE["ts"] = 0.0
                        _MODEL_CATALOG_CACHE["data"] = None
                except Exception:
                    pass
                last_ports = ports

            elif not connected and was_connected:
                with _HUB_MONITOR_LOCK:
                    _HUB_MONITOR_STATE["connected"] = False
                    _HUB_MONITOR_STATE["ports"] = []
                    _HUB_MONITOR_STATE["versions"] = []
                    _HUB_MONITOR_STATE["disconnects"] += 1
                    _HUB_MONITOR_STATE["last_change_at"] = _epoch_to_iso(time.time())
                _logger.warning("[hub-monitor] Antigravity connection lost. Waiting for Antigravity to restart...")
                was_connected = False
                last_ports = []
                last_wait_log = time.monotonic()

            elif not connected:
                now_m = time.monotonic()
                if (now_m - last_wait_log) >= 60.0:
                    _logger.info("[hub-monitor] Waiting for Antigravity Desktop to start (polling %s)...", DAEMON_DIR)
                    last_wait_log = now_m
        except Exception as exc:
            _logger.debug("[hub-monitor] Probe error: %s", exc)

        _HUB_MONITOR_STOP.wait(poll_connected_sec if was_connected else poll_disconnected_sec)


def start_hub_monitor() -> threading.Thread:
    t = threading.Thread(target=_hub_monitor_loop, name="antigravity-hub-monitor", daemon=True)
    t.start()
    return t


@app.get("/healthz")
def healthz():
    """Comprobación ligera de vida del proceso local (sin exponer datos ni herramientas)."""
    hubs = get_all_active_hubs()
    with _HUB_MONITOR_LOCK:
        mon = dict(_HUB_MONITOR_STATE)
    return {
        "ok": True,
        "service": "antigravity-mcp",
        "version": app.version,
        "antigravity_connected": len(hubs) > 0,
        "waiting_for_antigravity": len(hubs) == 0,
        "active_hub_count": len(hubs),
        "active_ports": [int(h.get("httpPort") or 0) for h in hubs],
        "reconnects": int(mon.get("reconnects") or 0),
        "disconnects": int(mon.get("disconnects") or 0),
    }


def get_active_hub() -> Dict[str, Any]:
    hubs = get_all_active_hubs()
    if not hubs:
        hubs = get_all_active_hubs(force=True)
    if not hubs:
        raise HTTPException(
            status_code=503,
            detail="Antigravity Desktop no está en ejecución todavía. El gateway seguirá esperando y reconectará automáticamente cuando se inicie.",
        )
    return hubs[0]


def call_ls_rpc_on_hub(hub: Dict[str, Any], method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    port = hub["httpPort"]
    token = hub["csrfToken"]
    url = f"http://127.0.0.1:{port}/exa.language_server_pb.LanguageServerService/{method}"
    req = urllib.request.Request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "x-codeium-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=12) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise HTTPException(status_code=e.code, detail=f"Error de Antigravity RPC ({method}): {body}")
    except Exception as e:
        raise HTTPException(status_code=503, detail=f"Error de conexión con Antigravity ({method}): {e}")


def call_ls_rpc(method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    try:
        return call_ls_rpc_on_hub(get_active_hub(), method, payload)
    except HTTPException as he:
        if he.status_code == 503:
            # Reintento único tras re-descubrir hubs (p. ej. si Antigravity acaba de reiniciarse en otro puerto)
            fresh = get_all_active_hubs(force=True)
            if fresh:
                return call_ls_rpc_on_hub(fresh[0], method, payload)
        raise


def _normalize_win_path(p: str) -> str:
    if not p:
        return ""
    return os.path.normpath(p).rstrip("\\/").lower()


def find_hub_for_project(project_path: Optional[str]) -> Optional[Dict[str, Any]]:
    target = _normalize_win_path(project_path or "")
    if not target:
        return None
    for hub in get_all_active_hubs():
        try:
            live_data = call_ls_rpc_on_hub(hub, "GetAllCascadeTrajectories", {})
            for info in live_data.get("trajectorySummaries", {}).values():
                workspaces = (info.get("trajectoryMetadata") or {}).get("workspaces") or []
                for ws in workspaces:
                    wpath = _normalize_win_path(uri_to_win_path(ws.get("workspaceFolderAbsoluteUri", "")))
                    if wpath and wpath == target:
                        return hub
        except Exception:
            continue
    return None


def _resolve_agentapi_exe() -> Path:
    if AGENTAPI_BAT.exists():
        try:
            content = AGENTAPI_BAT.read_text(encoding="utf-8", errors="ignore")
            m = re.search(r'"([^"]+language_server\.exe)"', content, re.IGNORECASE)
            if m:
                candidate = Path(m.group(1))
                if candidate.is_file():
                    return candidate
        except Exception:
            pass
    fallback = Path(os.path.expandvars(r"%LOCALAPPDATA%\Programs\Antigravity\resources\bin\language_server.exe"))
    if fallback.is_file():
        return fallback
    raise HTTPException(status_code=500, detail="No se encontró language_server.exe para agentapi")


def run_agentapi(args: List[str], cwd: Optional[str] = None, hub: Optional[Dict[str, Any]] = None) -> Dict[str, Any]:
    ls_exe = _resolve_agentapi_exe()
    work_dir = cwd if cwd and os.path.isdir(cwd) else str(BASE_DIR)
    env = os.environ.copy()
    for var in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_TRAJECTORY_ID",
        "ANTIGRAVITY_SOURCE_METADATA",
        "ANTIGRAVITY_AGENT",
    ):
        env.pop(var, None)
    try:
        cfg_proj_id = str(load_config().get("antigravity_project_id") or "").strip()
        if cfg_proj_id:
            env["ANTIGRAVITY_PROJECT_ID"] = cfg_proj_id
    except Exception:
        pass
    try:
        target_hub = hub or get_active_hub()
        env["ANTIGRAVITY_LS_ADDRESS"] = f"127.0.0.1:{target_hub['httpPort']}"
        if target_hub.get("csrfToken"):
            env["ANTIGRAVITY_CSRF_TOKEN"] = target_hub["csrfToken"]
    except HTTPException:
        pass
    proc = subprocess.run(
        [str(ls_exe), "agentapi"] + args,
        cwd=work_dir,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    out = (proc.stdout or "").strip()
    err = (proc.stderr or "").strip()
    if proc.returncode != 0:
        raise HTTPException(status_code=500, detail=f"Error al ejecutar agentapi: {err or out}")
    try:
        return json.loads(out)
    except Exception:
        return {"raw": out}


def extract_user_prompt(raw: str) -> str:
    m = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>", raw, re.DOTALL)
    if m:
        return m.group(1).strip()
    return raw.strip()


def uri_to_win_path(uri: str) -> str:
    if not uri:
        return ""
    if uri.startswith("file:///"):
        p = urllib.parse.unquote(uri[8:])
        return os.path.normpath(p)
    if uri.startswith("file://"):
        p = urllib.parse.unquote(uri[7:])
        return os.path.normpath(p)
    return uri


def win_path_to_file_uri(p: Path) -> str:
    """Construye un URI file:/// compatible con Antigravity en Windows (3 barras, unidad minúscula + %3A, espacios codificados)."""
    resolved = str(p.resolve())
    posix = resolved.replace("\\", "/")
    if len(posix) >= 2 and posix[1] == ":":
        drive = posix[0].lower()
        rest = posix[2:]
        encoded_rest = urllib.parse.quote(rest, safe="/")
        return f"file:///{drive}%3A{encoded_rest}"
    return "file:///" + urllib.parse.quote(posix.lstrip("/"), safe="/")


def _normalize_project_json_uri(project_id: str, project_dir: Path) -> bool:
    """Corrige folderUri malformado (file://C:/...) en .gemini/config/projects/<id>.json."""
    if not project_id or not PROJECTS_CONFIG_DIR.exists():
        return False
    pf = PROJECTS_CONFIG_DIR / f"{project_id}.json"
    if not pf.is_file():
        return False
    try:
        data = json.loads(pf.read_text(encoding="utf-8"))
    except Exception:
        return False
    proper_uri = win_path_to_file_uri(project_dir)
    changed = False
    pr = data.get("projectResources")
    if not isinstance(pr, dict):
        pr = {"resources": [{"folderUri": proper_uri}]}
        data["projectResources"] = pr
        changed = True
    else:
        resources = pr.get("resources")
        if not isinstance(resources, list) or not resources:
            pr["resources"] = [{"folderUri": proper_uri}]
            changed = True
        else:
            for res in resources:
                if isinstance(res, dict) and res.get("folderUri") != proper_uri:
                    res["folderUri"] = proper_uri
                    changed = True
    if "permissionGrants" not in data or not isinstance(data.get("permissionGrants"), dict):
        data["permissionGrants"] = {"v2Migrated": True}
        changed = True
    if "settings" not in data or not isinstance(data.get("settings"), dict):
        data["settings"] = {}
        changed = True
    if "isWorkspaceOnly" not in data:
        data["isWorkspaceOnly"] = False
        changed = True
    if changed:
        tmp = pf.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp.replace(pf)
    return changed


def _normalize_all_sandbox_projects() -> int:
    """Normaliza todos los JSON de proyectos dentro de workspace_roots al iniciar el gateway."""
    if not PROJECTS_CONFIG_DIR.exists():
        return 0
    try:
        roots = get_allowed_roots()
    except Exception:
        return 0
    fixed = 0
    for pf in PROJECTS_CONFIG_DIR.glob("*.json"):
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
            pid = str(data.get("id") or pf.stem).strip()
            resources = (data.get("projectResources") or {}).get("resources") or []
            for res in resources:
                furi = str(res.get("folderUri") or "")
                if not furi:
                    continue
                wp = uri_to_win_path(furi)
                if not wp:
                    continue
                rp = Path(wp).resolve()
                if any(_is_within_root(rp, r) for r in roots):
                    if _normalize_project_json_uri(pid, rp):
                        fixed += 1
                    break
        except Exception:
            continue
    return fixed


def extract_db_workspace(db_path: Path) -> str:
    try:
        conn = sqlite3.connect(str(db_path))
        row = conn.execute("SELECT data FROM trajectory_metadata_blob LIMIT 1").fetchone()
        conn.close()
        if row and row[0]:
            m = re.search(rb"file:///[^\x00-\x1f\x7f\"'<>]+", row[0])
            if m:
                uri = m.group(0).decode("utf-8", errors="ignore")
                return uri_to_win_path(uri)
    except Exception:
        pass
    return ""


def read_transcript_summary(cid: str) -> Dict[str, Any]:
    tfile = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
    if not tfile.exists():
        return {"title": "", "step_count": 0}
    first_prompt = ""
    count = 0
    try:
        with open(tfile, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 15:
                    break
                line = line.strip()
                if not line:
                    continue
                count += 1
                if not first_prompt:
                    try:
                        obj = json.loads(line)
                        if obj.get("type") == "USER_INPUT":
                            txt = extract_user_prompt(obj.get("content", ""))
                            first_prompt = txt.replace("\n", " ")[:40]
                            break
                    except Exception:
                        pass
    except Exception:
        pass
    return {"title": first_prompt, "step_count": count}


# ---------- Pydantic Models ----------

class CreateProjectReq(BaseModel):
    name: str
    root_path: Optional[str] = None


class CreateConversationReq(BaseModel):
    prompt: str
    title: Optional[str] = None
    model: Optional[str] = None
    project_path: Optional[str] = None


class SendMessageReq(BaseModel):
    content: str
    model: Optional[str] = None
    interrupt: bool = False


class DeleteConversationReq(BaseModel):
    confirm: bool = False
    dry_run: bool = False
    force: bool = False
    caller_conversation_id: Optional[str] = None


class DeleteProjectReq(BaseModel):
    project: str
    delete_files: bool = False
    delete_conversations: bool = False
    confirm: bool = False
    dry_run: bool = False
    force: bool = False
    caller_conversation_id: Optional[str] = None


class CleanupOrphansReq(BaseModel):
    dry_run: bool = True
    confirm: bool = False
    delete_orphan_projects: bool = True
    delete_orphan_conversations: bool = False
    caller_conversation_id: Optional[str] = None


# ---------- Routes ----------

@app.get("/api/ping")
def ping(_: None = Depends(verify_token)):
    hub = get_active_hub()
    return {
        "ok": True,
        "version": hub.get("lsVersion", "unknown"),
        "httpPort": hub.get("httpPort"),
        "serverTime": int(time.time()),
    }


_MODEL_CATALOG_LOCK = threading.Lock()
_MODEL_CATALOG_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_MODEL_CATALOG_TTL = 30.0


def _classify_model_category(label: str) -> str:
    low = (label or "").lower()
    if "orchestrator" in low:
        return "orchestrator"
    if "(low)" in low or "flash" in low or ("hydrogen" in low and "(medium)" in low):
        return "fast"
    return "strong"


def _get_model_catalog(force: bool = False) -> Dict[str, Any]:
    now = time.monotonic()
    with _MODEL_CATALOG_LOCK:
        if not force and _MODEL_CATALOG_CACHE["data"] is not None and (now - _MODEL_CATALOG_CACHE["ts"]) < _MODEL_CATALOG_TTL:
            return _MODEL_CATALOG_CACHE["data"]

    raw_data = call_ls_rpc("GetCascadeModelConfigData", {})
    default_id = str(
        ((raw_data.get("defaultOverrideModelConfig") or {}).get("modelOrAlias") or {}).get("model") or ""
    ).strip()

    models: List[Dict[str, Any]] = []
    by_id: Dict[str, Dict[str, Any]] = {}
    by_label: Dict[str, Dict[str, Any]] = {}
    for m in raw_data.get("clientModelConfigs", []) or []:
        label = str(m.get("label") or "").strip()
        mid = str((m.get("modelOrAlias") or {}).get("model") or "").strip()
        if not label or not mid:
            continue
        qinfo = m.get("quotaInfo") or {}
        rem = qinfo.get("remainingFraction")
        rem_frac = float(rem) if isinstance(rem, (int, float)) else 1.0
        reset_time = str(qinfo.get("resetTime") or "").strip()
        cat = _classify_model_category(label)
        entry: Dict[str, Any] = {
            "id": mid,
            "name": label,
            "category": cat,
            "quota_pct": round(rem_frac * 100.0, 2),
        }
        if reset_time:
            entry["reset_at"] = reset_time
        models.append(entry)
        by_id[mid] = entry
        by_label[label.lower()] = entry

    if not default_id and models:
        default_id = models[0]["id"]

    # Elegir alias claros y deterministas para fast y strong
    fast_entry = None
    for m in models:
        low = m["name"].lower()
        if "hydrogen" in low and "(low)" in low:
            fast_entry = m
            break
    if fast_entry is None:
        for m in models:
            if m["category"] == "fast":
                fast_entry = m
                break
    if fast_entry is None and models:
        fast_entry = models[0]

    strong_entry = by_id.get(default_id)
    if strong_entry is None or strong_entry.get("category") != "strong":
        for m in models:
            if m["category"] == "strong":
                strong_entry = m
                break
    if strong_entry is None and models:
        strong_entry = models[0]

    aliases: Dict[str, str] = {}
    if default_id:
        aliases["default"] = default_id
    if fast_entry:
        aliases["fast"] = fast_entry["id"]
    if strong_entry:
        aliases["strong"] = strong_entry["id"]

    catalog = {
        "default": default_id,
        "aliases": aliases,
        "models": models,
        "_by_id": by_id,
        "_by_label": by_label,
    }
    with _MODEL_CATALOG_LOCK:
        _MODEL_CATALOG_CACHE["ts"] = now
        _MODEL_CATALOG_CACHE["data"] = catalog
    return catalog


def resolve_and_validate_model(raw_model: Optional[str]) -> Optional[Dict[str, Any]]:
    """Resuelve alias (default/fast/strong), ID exacto o model_name visible. Lanza HTTPException(400) si no coincide."""
    m = (raw_model or "").strip()
    if not m:
        return None
    catalog = _get_model_catalog()
    by_id: Dict[str, Dict[str, Any]] = catalog["_by_id"]
    by_label: Dict[str, Dict[str, Any]] = catalog["_by_label"]
    aliases: Dict[str, str] = catalog["aliases"]

    low = m.lower()
    norm_spaces = re.sub(r"\s+", " ", low)
    if low in aliases:
        target_id = aliases[low]
        found = by_id.get(target_id)
        if found:
            return dict(found)
    if m in by_id:
        return dict(by_id[m])
    # Coincidencia case-insensitive por ID
    for k, v in by_id.items():
        if k.lower() == low:
            return dict(v)
    # Coincidencia exacta o normalizada por model_name (ej. "Claude Sonnet 5.5 (Low)")
    if low in by_label:
        return dict(by_label[low])
    for lbl, v in by_label.items():
        if re.sub(r"\s+", " ", lbl) == norm_spaces:
            return dict(v)

    valid_pairs = ", ".join(f"{item['id']} ({item['name']})" for item in catalog["models"][:8])
    raise HTTPException(
        status_code=400,
        detail=(
            f"Modelo desconocido: '{m}'. Valores válidos: alias 'fast' ({aliases.get('fast', '')}), "
            f"'strong' ({aliases.get('strong', '')}), 'default', o cualquier id / model_name de list_models "
            f"(ej: {valid_pairs})."
        ),
    )


def _tokenize_model_name(s: str) -> List[str]:
    cleaned = re.sub(r"[^a-z0-9]+", " ", (s or "").lower())
    return [t for t in cleaned.split() if t and t not in ("tiered", "model", "placeholder")]


def _resolve_model_display(raw_model: str) -> Tuple[str, str]:
    """Devuelve (model_id, model_name) a partir de un ID del catálogo o slug del transcript (ej. gemini-4-hydrogen-tiered-high)."""
    raw = (raw_model or "").strip()
    if not raw:
        return "", ""
    try:
        catalog = _get_model_catalog()
    except Exception:
        return raw, raw
    by_id = catalog["_by_id"]
    if raw in by_id:
        return raw, by_id[raw]["name"]

    raw_tokens = set(_tokenize_model_name(raw))
    if not raw_tokens:
        return raw, raw
    best: Optional[Dict[str, Any]] = None
    best_score = 0
    for item in catalog["models"]:
        cand_tokens = set(_tokenize_model_name(item["name"]))
        # Evitar cruzar orchestrator con no-orchestrator
        if ("orchestrator" in raw_tokens) != ("orchestrator" in cand_tokens):
            continue
        overlap = len(raw_tokens & cand_tokens)
        if overlap == len(cand_tokens) and overlap > best_score:
            best = item
            best_score = overlap
    if best is not None:
        return best["id"], best["name"]
    return raw, raw


@app.get("/api/models")
def list_models(_: None = Depends(verify_token)):
    cat = _get_model_catalog(force=True)
    return {
        "default": cat["default"],
        "aliases": {k: v for k, v in cat["aliases"].items() if k in ("fast", "strong")},
        "models": [
            {
                "id": m["id"],
                "name": m["name"],
                "category": m["category"],
                "quota_pct": m["quota_pct"],
            }
            for m in cat["models"]
        ],
    }


def _scan_registered_projects(only_in_sandbox: bool = False) -> List[Dict[str, Any]]:
    """Lee todos los proyectos registrados en .gemini/config/projects/*.json."""
    if not PROJECTS_CONFIG_DIR.exists():
        return []
    roots = get_allowed_roots() if only_in_sandbox else []
    items: List[Dict[str, Any]] = []
    for pf in sorted(PROJECTS_CONFIG_DIR.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
        except Exception:
            continue
        pid = str(data.get("id") or pf.stem).strip()
        pname = str(data.get("name") or "").strip()
        resources = (data.get("projectResources") or {}).get("resources") or []
        folder_path = ""
        folder_uri = ""
        for res in resources:
            furi = str(res.get("folderUri") or "").strip()
            if furi:
                folder_uri = furi
                wp = uri_to_win_path(furi)
                if wp:
                    try:
                        folder_path = str(Path(wp).resolve())
                    except Exception:
                        folder_path = wp
                break
        if only_in_sandbox:
            if not folder_path:
                continue
            try:
                rp = Path(folder_path).resolve()
                if not any(_is_within_root(rp, r) for r in roots):
                    continue
            except Exception:
                continue
        folder_exists = bool(folder_path and Path(folder_path).exists() and Path(folder_path).is_dir())
        items.append({
            "project_id": pid,
            "config_file": pf,
            "name": pname or (Path(folder_path).name if folder_path else pid),
            "path": folder_path,
            "folder_uri": folder_uri,
            "folder_exists": folder_exists,
            "mtime": int(pf.stat().st_mtime),
        })
    return items


def _read_all_conversation_index() -> List[Dict[str, Any]]:
    """Índice rápido de conversaciones desde SQLite + hubs activos (sin leer transcripts)."""
    records: Dict[str, Dict[str, Any]] = {}
    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
            rows = conn.execute(
                """
                SELECT conversation_id, title, workspace_uris, status, project_id, not_fully_idle
                FROM conversation_summaries
                ORDER BY last_modified_time DESC
                LIMIT 500
                """
            ).fetchall()
            conn.close()
            for cid, title, ws_json, raw_st, pid, nfi in rows:
                scid = str(cid or "").strip()
                if not scid:
                    continue
                ws_path = ""
                if ws_json:
                    try:
                        uris = json.loads(ws_json)
                        if isinstance(uris, list) and uris:
                            wp = uri_to_win_path(str(uris[0]))
                            ws_path = str(Path(wp).resolve()) if wp else ""
                    except Exception:
                        pass
                st_up = str(raw_st or "").upper()
                records[scid] = {
                    "id": scid,
                    "title": str(title or scid[:8]).strip(),
                    "workspace": ws_path,
                    "project_id": str(pid or "").strip(),
                    "running_hint": any(k in st_up for k in ("RUNNING", "ACTIVE", "CANCELLING")),
                    "not_fully_idle": bool(nfi),
                }
        except Exception:
            pass

    for h in get_all_active_hubs():
        try:
            live_data = call_ls_rpc_on_hub(h, "GetAllCascadeTrajectories", {})
            for scid, info in (live_data.get("trajectorySummaries") or {}).items():
                if scid not in records and _is_stale_deleted_ghost(scid):
                    continue
                meta = info.get("trajectoryMetadata") or {}
                workspaces = meta.get("workspaces") or []
                ws_path = ""
                if workspaces and isinstance(workspaces, list):
                    wp = uri_to_win_path(workspaces[0].get("workspaceFolderAbsoluteUri", ""))
                    ws_path = str(Path(wp).resolve()) if wp else ""
                st_up = str(info.get("status") or "").upper()
                running_hint = any(k in st_up for k in ("RUNNING", "ACTIVE", "CANCELLING"))
                if scid in records:
                    records[scid]["running_hint"] = records[scid]["running_hint"] or running_hint
                    if ws_path and not records[scid]["workspace"]:
                        records[scid]["workspace"] = ws_path
                    if not records[scid]["title"] and info.get("summary"):
                        records[scid]["title"] = str(info.get("summary")).strip()
                else:
                    records[scid] = {
                        "id": scid,
                        "title": str(info.get("summary") or scid[:8]).strip(),
                        "workspace": ws_path,
                        "project_id": "",
                        "running_hint": running_hint,
                        "not_fully_idle": running_hint,
                    }
        except Exception:
            continue

    return list(records.values())


@app.get("/api/projects")
def list_projects(_: None = Depends(verify_token)):
    roots = get_allowed_roots()
    reg_projects = _scan_registered_projects(only_in_sandbox=True)
    conv_index = _read_all_conversation_index()

    # Mapear project_id y path normalizado -> proyectos registrados
    reg_by_path: Dict[str, List[Dict[str, Any]]] = {}
    for rp_item in reg_projects:
        key = _normalize_win_path(rp_item["path"])
        if key:
            reg_by_path.setdefault(key, []).append(rp_item)

    projects_by_key: Dict[str, Dict[str, Any]] = {}

    # 1) Carpetas reales en disco dentro de workspace_roots
    for rp in roots:
        if rp.exists() and rp.is_dir():
            try:
                for child in rp.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        try:
                            resolved = ensure_path_in_sandbox(str(child))
                        except HTTPException:
                            continue
                        cpath = str(resolved)
                        key = _normalize_win_path(cpath)
                        regs = reg_by_path.get(key) or []
                        pid = regs[0]["project_id"] if regs else ""
                        projects_by_key[key] = {
                            "name": resolved.name or cpath,
                            "path": cpath,
                            "project_id": pid,
                            "folder_exists": True,
                            "status": "ok" if regs else "unregistered",
                            "conversations_count": 0,
                            "active_conversations": 0,
                            "mtime": int(resolved.stat().st_mtime),
                            "_pids": {r["project_id"] for r in regs if r.get("project_id")},
                        }
            except Exception:
                pass

    # 2) Proyectos registrados en Antigravity (dentro de workspace_roots) cuya carpeta ya no existe (huérfanos)
    for rp_item in reg_projects:
        cpath = rp_item["path"]
        key = _normalize_win_path(cpath)
        if not key:
            continue
        if key not in projects_by_key:
            projects_by_key[key] = {
                "name": rp_item["name"],
                "path": cpath,
                "project_id": rp_item["project_id"],
                "folder_exists": rp_item["folder_exists"],
                "status": "ok" if rp_item["folder_exists"] else "orphan_missing_dir",
                "conversations_count": 0,
                "active_conversations": 0,
                "mtime": rp_item["mtime"],
                "_pids": {rp_item["project_id"]} if rp_item.get("project_id") else set(),
            }
        else:
            if rp_item.get("project_id"):
                projects_by_key[key]["_pids"].add(rp_item["project_id"])
                if not projects_by_key[key]["project_id"]:
                    projects_by_key[key]["project_id"] = rp_item["project_id"]

    # 3) Contar conversaciones por proyecto (por project_id o workspace)
    pid_to_key: Dict[str, str] = {}
    for key, pdata in projects_by_key.items():
        for pid in pdata["_pids"]:
            pid_to_key[pid] = key

    for conv in conv_index:
        matched_key = ""
        if conv.get("project_id") and conv["project_id"] in pid_to_key:
            matched_key = pid_to_key[conv["project_id"]]
        elif conv.get("workspace"):
            wkey = _normalize_win_path(conv["workspace"])
            if wkey in projects_by_key:
                matched_key = wkey
        if matched_key:
            projects_by_key[matched_key]["conversations_count"] += 1
            if conv.get("running_hint"):
                projects_by_key[matched_key]["active_conversations"] += 1

    projects: List[Dict[str, Any]] = []
    for pdata in projects_by_key.values():
        entry: Dict[str, Any] = {
            "name": pdata["name"],
            "path": pdata["path"],
            "status": pdata["status"],
            "folder_exists": pdata["folder_exists"],
            "conversations_count": pdata["conversations_count"],
            "mtime": pdata["mtime"],
        }
        if pdata["project_id"]:
            entry["project_id"] = pdata["project_id"]
        if pdata["active_conversations"]:
            entry["active_conversations"] = pdata["active_conversations"]
        projects.append(entry)

    projects.sort(key=lambda x: x["mtime"], reverse=True)
    return {"projects": projects, "roots": [str(r) for r in roots]}


@app.post("/api/projects")
def create_project(req: CreateProjectReq, _: None = Depends(verify_token)):
    name = (req.name or "").strip()
    if (
        not name
        or name in (".", "..")
        or any(ch in name for ch in '/\\<>:"|?*')
        or ".." in name
    ):
        raise HTTPException(status_code=400, detail="Nombre de proyecto inválido")
    roots = get_allowed_roots()
    base_root = ensure_path_in_sandbox(req.root_path) if (req.root_path and req.root_path.strip()) else roots[0]
    target = ensure_path_in_sandbox(str(base_root / name))
    already_exists = target.exists() and target.is_dir()
    target.mkdir(parents=True, exist_ok=True)
    project_id = ensure_antigravity_project(target)
    return {
        "ok": True,
        "name": name,
        "path": str(target),
        "project_id": project_id,
        "already_exists": already_exists,
    }


def _project_name_from_id(project_id: str) -> str:
    if not project_id or project_id == "outside-of-project" or not PROJECTS_CONFIG_DIR.exists():
        return ""
    pf = PROJECTS_CONFIG_DIR / f"{project_id}.json"
    if not pf.exists():
        return ""
    try:
        data = json.loads(pf.read_text(encoding="utf-8"))
        return str(data.get("name") or "").strip()
    except Exception:
        return ""


def _fts_search_cids(query: str, max_hits: int = 30) -> List[str]:
    if not query or not CONV_SUMMARIES_DB.exists():
        return []
    tokens = [t for t in re.findall(r"[\w\-]+", query, flags=re.UNICODE) if len(t) > 2]
    if not tokens:
        return []
    fts_expr = " ".join(f'"{t}"' for t in tokens[:8])
    try:
        conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
        rows = conn.execute(
            "SELECT DISTINCT conversation_id FROM conversations_fts WHERE conversations_fts MATCH ? LIMIT ?",
            (fts_expr, max_hits),
        ).fetchall()
        conn.close()
        return [str(r[0]) for r in rows if r and r[0]]
    except Exception:
        return []


_BOOTSTRAP_PROMPT_TEXT = "Responde solo OK sin usar herramientas."


def _is_ghost_or_empty_chat(cid: str, raw_title: str = "") -> Tuple[bool, bool]:
    """Devuelve (is_ghost, is_empty) para detectar chats vacíos o fantasmas creados por bootstrap/apertura."""
    tfile = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
    title_clean = (raw_title or "").strip()
    untitled = (not title_clean) or (title_clean == cid[:8])
    if not tfile.exists():
        return (untitled, True)
    user_prompts: List[str] = []
    try:
        with open(tfile, "r", encoding="utf-8", errors="replace") as f:
            for i, line in enumerate(f):
                if i > 25:
                    break
                s = line.strip()
                if not s:
                    continue
                try:
                    obj = json.loads(s)
                except Exception:
                    continue
                if obj.get("type") == "USER_INPUT":
                    txt = extract_user_prompt(obj.get("content", ""))
                    if txt:
                        user_prompts.append(txt)
                        if len(user_prompts) >= 2:
                            break
    except Exception:
        return (False, False)

    if not user_prompts:
        return (untitled, True)
    if len(user_prompts) == 1 and user_prompts[0].strip() == _BOOTSTRAP_PROMPT_TEXT:
        return (True, True)
    return (False, False)


def _purge_bootstrap_conversation(cid: str) -> None:
    """Elimina silenciosamente la conversación bootstrap generada por agy.exe --new-project en todos los hubs."""
    cid = (cid or "").strip()
    if not cid:
        return
    for h in get_all_active_hubs(force=True):
        try:
            call_product_rpc_on_hub(h, "DeleteConversation", {"conversationId": cid})
        except Exception:
            pass
        try:
            call_ls_rpc_on_hub(h, "DeleteCascadeTrajectory", {"cascadeId": cid})
        except Exception:
            pass
    for lp in (BRAIN_DIR / cid, CONVERSATIONS_DIR / f"{cid}.pb"):
        if lp.exists():
            try:
                if lp.is_dir():
                    shutil.rmtree(lp, ignore_errors=True)
                else:
                    lp.unlink(missing_ok=True)
            except Exception:
                pass
    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(str(CONV_SUMMARIES_DB), timeout=5)
            conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (cid,))
            try:
                conn.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (cid,))
            except Exception:
                pass
            try:
                conn.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (cid,))
            except Exception:
                pass
            conn.commit()
            conn.close()
        except Exception:
            pass
    _mark_cid_deleted(cid)


def search_conversations(query: str = "", project: str = "", limit: int = 5) -> Dict[str, Any]:
    limit = max(1, min(int(limit or 5), 30))
    q_low = (query or "").strip().lower()
    proj_low = (project or "").strip().lower()

    # Mapa rápido de estado en vivo (sin bloquear si tarda)
    live_map: Dict[str, Any] = {}
    try:
        live_data = call_ls_rpc("GetAllCascadeTrajectories", {})
        live_map = live_data.get("trajectorySummaries", {}) or {}
    except Exception:
        live_map = {}

    records: Dict[str, Dict[str, Any]] = {}
    order: List[str] = []

    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
            rows = conn.execute(
                """
                SELECT conversation_id, title, workspace_uris, status, project_id
                FROM conversation_summaries
                ORDER BY last_modified_time DESC
                LIMIT 250
                """
            ).fetchall()
            conn.close()
            for cid, title, ws_json, raw_st, pid in rows:
                cid = str(cid or "").strip()
                if not cid:
                    continue
                ws_path = ""
                if ws_json:
                    try:
                        uris = json.loads(ws_json)
                        if isinstance(uris, list) and uris:
                            ws_path = uri_to_win_path(str(uris[0]))
                    except Exception:
                        pass
                proj_name = os.path.basename(ws_path) if ws_path else _project_name_from_id(str(pid or ""))
                st_str = str(raw_st or "").upper()
                if cid in live_map:
                    st_str = str(live_map[cid].get("status") or st_str).upper()
                    if not title:
                        title = live_map[cid].get("summary") or ""
                raw_title_str = str(title or "").strip()
                status = "running" if ("RUNNING" in st_str or "ACTIVE" in st_str) else "idle"
                rec: Dict[str, Any] = {
                    "id": cid,
                    "title": raw_title_str or cid[:8],
                    "status": status,
                }
                if proj_name:
                    rec["project"] = proj_name
                if ws_path:
                    rec["path"] = ws_path
                is_ghost, is_empty = _is_ghost_or_empty_chat(cid, raw_title_str)
                if is_empty:
                    rec["empty"] = True
                if is_ghost:
                    rec["ghost"] = True
                records[cid] = rec
                order.append(cid)
        except Exception:
            pass

    # Incluir conversaciones muy recientes presentes solo en memoria viva (descartando fantasmas recién borrados)
    for cid, info in live_map.items():
        if cid in records or _is_stale_deleted_ghost(cid):
            continue
        meta = info.get("trajectoryMetadata") or {}
        workspaces = meta.get("workspaces") or []
        ws_path = ""
        if workspaces and isinstance(workspaces, list):
            ws_path = uri_to_win_path(workspaces[0].get("workspaceFolderAbsoluteUri", ""))
        proj_name = os.path.basename(ws_path) if ws_path else ""
        st_str = str(info.get("status") or "").upper()
        rec = {
            "id": cid,
            "title": str(info.get("summary") or cid[:8]).strip(),
            "status": "running" if ("RUNNING" in st_str or "ACTIVE" in st_str) else "idle",
        }
        if proj_name:
            rec["project"] = proj_name
        if ws_path:
            rec["path"] = ws_path
        records[cid] = rec
        order.insert(0, cid)

    def _matches_project(rec: Dict[str, Any]) -> bool:
        if not proj_low:
            return True
        return proj_low in rec.get("project", "").lower() or proj_low in rec.get("path", "").lower()

    def _matches_direct(rec: Dict[str, Any]) -> bool:
        if not q_low:
            return True
        return (
            q_low in rec.get("title", "").lower()
            or q_low in rec.get("project", "").lower()
            or q_low in rec.get("path", "").lower()
        )

    out: List[Dict[str, Any]] = []
    seen = set()
    for cid in order:
        rec = records[cid]
        if _matches_project(rec) and _matches_direct(rec):
            out.append(rec)
            seen.add(cid)
            if len(out) >= limit:
                return {"conversations": out}

    if q_low and not out:
        for cid in _fts_search_cids(query, max_hits=30):
            if cid in seen:
                continue
            rec = records.get(cid)
            if rec and _matches_project(rec):
                out.append(rec)
                seen.add(cid)
                if len(out) >= limit:
                    break

    return {"conversations": out}


@app.get("/api/conversations")
def list_conversations(
    query: str = Query(default=""),
    project: str = Query(default=""),
    limit: int = Query(default=10),
    _: None = Depends(verify_token),
):
    return search_conversations(query=query, project=project, limit=limit)


def call_product_rpc_on_hub(hub: Dict[str, Any], method: str, payload: Dict[str, Any]) -> Dict[str, Any]:
    port = hub["httpPort"]
    token = hub["csrfToken"]
    url = f"http://127.0.0.1:{port}/product.v1.ConversationService/{method}"
    req = urllib.request.Request(
        url,
        method="POST",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Content-Type": "application/json",
            "Connect-Protocol-Version": "1",
            "x-antigravity-csrf-token": token,
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as e:
        body = e.read().decode("utf-8", errors="replace")
        raise HTTPException(status_code=e.code, detail=f"ConversationService error: {body}")
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"ConversationService comm error: {e}")


def _map_model_for_conversation_service(model: Optional[str]) -> Optional[str]:
    m = (model or "").strip()
    if not m or m.lower() == "default":
        return None
    if m.lower() == "fast":
        return "flash"
    if m.lower() == "strong":
        return "pro"
    return m


def find_project_id_in_config_dir(project_dir: Path) -> str:
    if not PROJECTS_CONFIG_DIR.exists():
        return ""
    try:
        target_norm = os.path.normcase(str(project_dir.resolve()))
    except Exception:
        return ""
    cfg_files = sorted(
        PROJECTS_CONFIG_DIR.glob("*.json"),
        key=lambda p: p.stat().st_mtime,
        reverse=True,
    )
    for pf in cfg_files:
        try:
            data = json.loads(pf.read_text(encoding="utf-8"))
            resources = (data.get("projectResources") or {}).get("resources") or []
            for res in resources:
                furi = res.get("folderUri", "")
                if not furi:
                    continue
                wp = uri_to_win_path(str(furi))
                if not wp:
                    continue
                if os.path.normcase(str(Path(wp).resolve())) == target_norm:
                    pid = str(data.get("id") or "").strip()
                    if pid:
                        return pid
        except Exception:
            continue
    return ""


def ensure_antigravity_project(project_dir: Path) -> str:
    existing = find_project_id_in_config_dir(project_dir)
    if existing:
        _normalize_project_json_uri(existing, project_dir)
        return existing
    if not AGY_EXE.is_file():
        raise HTTPException(status_code=500, detail=f"No se encontró agy.exe en {AGY_EXE}")

    clean_env = os.environ.copy()
    for var in (
        "ANTIGRAVITY_PROJECT_ID",
        "ANTIGRAVITY_CONVERSATION_ID",
        "ANTIGRAVITY_TRAJECTORY_ID",
        "ANTIGRAVITY_SOURCE_METADATA",
        "ANTIGRAVITY_AGENT",
        "ANTIGRAVITY_LS_ADDRESS",
        "ANTIGRAVITY_CSRF_TOKEN",
    ):
        clean_env.pop(var, None)

    proc = subprocess.run(
        [
            str(AGY_EXE),
            "--new-project",
            "--disable-slash-commands",
            "--output-format", "json",
            "-p", "Responde solo OK sin usar herramientas.",
        ],
        cwd=str(project_dir.resolve()),
        env=clean_env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
        shell=False,
        creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    )
    if proc.returncode != 0:
        err_msg = (proc.stderr or proc.stdout or "").strip()[:300]
        raise HTTPException(status_code=500, detail=f"Error al registrar proyecto con agy.exe: {err_msg}")

    time.sleep(1.0)
    pid = find_project_id_in_config_dir(project_dir)
    if not pid:
        raise HTTPException(status_code=500, detail="agy.exe finalizó pero no se encontró el proyecto en .gemini/config/projects")
    _normalize_project_json_uri(pid, project_dir)

    # Limpiar el chat fantasma/bootstrap que agy.exe --new-project crea al registrar el proyecto
    boot_cids: set[str] = set()
    try:
        raw_out = (proc.stdout or "").strip()
        for line in raw_out.splitlines():
            s = line.strip()
            if s.startswith("{") and s.endswith("}"):
                obj = json.loads(s)
                for k in ("conversationId", "conversation_id", "session_id", "sessionId"):
                    if obj.get(k):
                        boot_cids.add(str(obj[k]).strip())
    except Exception:
        pass
    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
            rows = conn.execute(
                "SELECT conversation_id, title FROM conversation_summaries WHERE project_id = ?",
                (pid,),
            ).fetchall()
            conn.close()
            for rcid, rtitle in rows:
                s_cid = str(rcid or "").strip()
                if s_cid:
                    is_g, is_e = _is_ghost_or_empty_chat(s_cid, str(rtitle or ""))
                    if is_g or is_e:
                        boot_cids.add(s_cid)
        except Exception:
            pass
    for bcid in boot_cids:
        _purge_bootstrap_conversation(bcid)

    return pid


def find_antigravity_project_id(project_path: str) -> str:
    try:
        cfg_dir_pid = find_project_id_in_config_dir(Path(project_path))
        if cfg_dir_pid:
            return cfg_dir_pid
    except Exception:
        pass
    cfg_pid = str(load_config().get("antigravity_project_id") or "").strip()
    if cfg_pid:
        return cfg_pid
    if not CONV_SUMMARIES_DB.exists():
        return ""
    try:
        target_resolved = Path(project_path).resolve()
    except Exception:
        return ""
    allowed_roots = get_allowed_roots()
    exact_match = ""
    parent_matches: List[tuple[int, str]] = []
    try:
        conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
        rows = conn.execute(
            """
            SELECT project_id, workspace_uris
            FROM conversation_summaries
            WHERE project_id IS NOT NULL AND project_id != '' AND project_id != 'outside-of-project'
            ORDER BY last_modified_time DESC
            """
        ).fetchall()
        conn.close()
    except Exception:
        return ""

    for pid, ws_json in rows:
        if not ws_json:
            continue
        try:
            uris = json.loads(ws_json)
            if not isinstance(uris, list):
                continue
        except Exception:
            continue
        for u in uris:
            wp = uri_to_win_path(str(u))
            if not wp:
                continue
            try:
                ws_resolved = Path(wp).resolve()
            except Exception:
                continue
            if os.path.normcase(str(ws_resolved)) == os.path.normcase(str(target_resolved)):
                exact_match = pid
                break
            if any(_is_within_root(ws_resolved, r) for r in allowed_roots) and _is_within_root(target_resolved, ws_resolved):
                parent_matches.append((len(str(ws_resolved)), pid))
        if exact_match:
            break

    if exact_match:
        return exact_match
    if parent_matches:
        parent_matches.sort(key=lambda item: item[0], reverse=True)
        return parent_matches[0][1]
    return ""


@app.post("/api/conversations")
def create_conversation(req: CreateConversationReq, _: None = Depends(verify_token)):
    prompt = req.prompt.strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="El contenido de la instrucción no puede estar vacío")

    resolved_model = resolve_and_validate_model(req.model)
    effective_model = resolved_model or resolve_and_validate_model("default")

    roots = get_allowed_roots()
    raw_project = (req.project_path or "").strip()
    if raw_project:
        validated_proj = ensure_path_in_sandbox(raw_project)
        if not validated_proj.is_dir():
            raise HTTPException(status_code=404, detail="El directorio del proyecto no existe")
        target_project = str(validated_proj)
    else:
        roots[0].mkdir(parents=True, exist_ok=True)
        target_project = str(roots[0])

    matched_hub = find_hub_for_project(target_project)
    constraint = f"[Dir: {target_project}] "
    if not prompt.startswith("[Dir:") and not prompt.startswith("[Carpeta de trabajo:"):
        prompt = constraint + prompt

    prompt = " ".join(prompt.splitlines()).strip()

    project_id = find_antigravity_project_id(target_project)
    if not project_id:
        project_id = ensure_antigravity_project(Path(target_project))
    else:
        _normalize_project_json_uri(project_id, Path(target_project))

    if project_id:
        target_hub = matched_hub or get_active_hub()
        payload: Dict[str, Any] = {
            "projectId": project_id,
            "prompt": [{"text": prompt}],
        }
        if req.title:
            payload["title"] = req.title
        if resolved_model is not None:
            payload["model"] = resolved_model["id"]
        res = call_product_rpc_on_hub(target_hub, "CreateConversation", payload)
        conv_id = (res.get("conversation") or {}).get("id", "")
        out: Dict[str, Any] = {
            "ok": True,
            "conversationId": conv_id,
            "projectId": project_id,
            "routedHubPort": target_hub.get("httpPort"),
            "raw": res,
        }
        if effective_model:
            out["model"] = effective_model["id"]
            out["model_name"] = effective_model["name"]
        return out

    args = ["new-conversation"]
    if resolved_model is not None:
        args.append(f"--model={resolved_model['id']}")
    if req.title:
        args.append(f"--title={req.title}")
    args.append(prompt)

    res = run_agentapi(args, cwd=target_project, hub=matched_hub)
    conv_id = res.get("response", {}).get("newConversation", {}).get("conversationId", "")
    out = {
        "ok": True,
        "conversationId": conv_id,
        "projectId": None,
        "routedHubPort": matched_hub.get("httpPort") if matched_hub else None,
        "raw": res,
    }
    if effective_model:
        out["model"] = effective_model["id"]
        out["model_name"] = effective_model["name"]
    return out


@app.get("/api/health")
def get_server_health(detail: bool = False, _: None = Depends(verify_token)):
    hubs = get_all_active_hubs()
    hub_list: List[Dict[str, Any]] = []
    running_tasks: List[Dict[str, Any]] = []
    allowed_roots = get_allowed_roots()

    for h in hubs:
        workspaces_seen = set()
        try:
            live_data = call_ls_rpc_on_hub(h, "GetAllCascadeTrajectories", {})
            for cid, info in live_data.get("trajectorySummaries", {}).items():
                meta = info.get("trajectoryMetadata") or {}
                for ws in (meta.get("workspaces") or []):
                    wp = uri_to_win_path(ws.get("workspaceFolderAbsoluteUri", ""))
                    if wp:
                        try:
                            rp = Path(wp).resolve()
                            if any(_is_within_root(rp, r) for r in allowed_roots):
                                workspaces_seen.add(str(rp))
                        except Exception:
                            pass
                st = str(info.get("status", ""))
                if "RUNNING" in st.upper() or "ACTIVE" in st.upper():
                    running_tasks.append({
                        "conversation_id": cid,
                        "title": info.get("summary") or "Untitled conversation",
                        "status": st,
                        "hub_port": h.get("httpPort"),
                    })
        except Exception:
            pass

        entry: Dict[str, Any] = {
            "hub_file": h.get("_hubFile", ""),
            "pid": h.get("pid"),
            "http_port": h.get("httpPort"),
            "ls_version": h.get("lsVersion", "unknown"),
            "workspaces": sorted(workspaces_seen),
        }
        if detail:
            entry["https_port"] = h.get("httpsPort")
        hub_list.append(entry)

    return {
        "ok": len(hub_list) > 0,
        "active_hub_count": len(hub_list),
        "running_task_count": len(running_tasks),
        "hubs": hub_list,
        "running_tasks": running_tasks,
    }


_STEPS_LOCK = threading.Lock()
_MAX_STEPS_SEEN: Dict[str, int] = {}
_WATCHDOG_LOCK = threading.Lock()
_WATCHDOG_CANCELLED_AT: Dict[str, float] = {}
_USER_STOPPED_AT: Dict[str, float] = {}
_DELETED_CIDS_LOCK = threading.Lock()
_DELETED_CIDS: Dict[str, float] = {}  # cid -> timestamp de borrado (evita resurrección por caché en RAM de hubs)


def _mark_cid_deleted(cid: str) -> None:
    if not cid:
        return
    now = time.time()
    with _DELETED_CIDS_LOCK:
        _DELETED_CIDS[cid] = now
        # Mantener acotado (24h)
        cutoff = now - 86400
        for k in [k for k, v in _DELETED_CIDS.items() if v < cutoff]:
            _DELETED_CIDS.pop(k, None)


def _is_stale_deleted_ghost(cid: str) -> bool:
    """Devuelve True si el cid fue borrado recientemente y ya no existe en disco ni en SQLite."""
    with _DELETED_CIDS_LOCK:
        if cid not in _DELETED_CIDS:
            return False
    if (BRAIN_DIR / cid).exists() or (CONVERSATIONS_DIR / f"{cid}.pb").exists():
        return False
    return True


def _unmark_cid_deleted(cid: str) -> None:
    with _DELETED_CIDS_LOCK:
        _DELETED_CIDS.pop(cid, None)


def _parse_iso_to_epoch(ts_val: Any) -> Optional[float]:
    if ts_val is None:
        return None
    if isinstance(ts_val, (int, float)):
        v = float(ts_val)
        if v <= 0:
            return None
        # Milisegundos o nanosegundos de SQLite
        if v > 1e15:
            return v / 1e9
        if v > 1e12:
            return v / 1e3
        return v
    if not isinstance(ts_val, str):
        return None
    s = ts_val.strip()
    if not s:
        return None
    try:
        if s.isdigit():
            return _parse_iso_to_epoch(int(s))
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        m = re.match(r"^(.*\.)(\d{6})\d+([+-]\d{2}:\d{2})$", s)
        if m:
            s = m.group(1) + m.group(2) + m.group(3)
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except Exception:
        return None


def _epoch_to_iso(ts: float) -> str:
    return datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso_age_sec(ts_str: str) -> Optional[int]:
    ep = _parse_iso_to_epoch(ts_str)
    if ep is None:
        return None
    return max(0, int(time.time() - ep))


def _parse_bool_arg(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, str):
        return val.strip().lower() in ("true", "1", "yes")
    return bool(val)


def _decode_tool_arg(val: Any) -> Any:
    if isinstance(val, str):
        s = val.strip()
        if (s.startswith("{") and s.endswith("}")) or (s.startswith("[") and s.endswith("]")) or (s.startswith('"') and s.endswith('"')):
            try:
                return json.loads(s)
            except Exception:
                return val
    return val


def _read_db_conv_meta(cid: str) -> Dict[str, Any]:
    if not cid or not CONV_SUMMARIES_DB.exists():
        return {}
    try:
        conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
        row = conn.execute(
            """
            SELECT title, status, not_fully_idle, last_modified_time, workspace_uris
            FROM conversation_summaries
            WHERE conversation_id = ?
            LIMIT 1
            """,
            (cid,),
        ).fetchone()
        conn.close()
        if not row:
            return {}
        ws = ""
        if row[4]:
            try:
                uris = json.loads(row[4])
                if isinstance(uris, list) and uris:
                    ws = uri_to_win_path(str(uris[0]))
            except Exception:
                pass
        return {
            "exists": True,
            "title": str(row[0] or "").strip(),
            "status": str(row[1] or ""),
            "not_fully_idle": bool(row[2]),
            "last_modified_time": row[3],
            "workspace": ws,
        }
    except Exception:
        return {}


_BG_START_RE = re.compile(
    r"(?:^|\n)Tool is running as a background task with task id:\s*([A-Za-z0-9._-]+(?:/task-\d+)?)\s*(?:$|\r?\n)"
)
_TASK_DESC_RE = re.compile(r"(?:^|\n)Task Description:\s*(.+)")
_SERVICE_CMD_RE = re.compile(
    r"(?:"
    r"\b(?:uvicorn|gunicorn|flask|fastapi|runserver|SimpleHTTPServer|serve|server|nodemon|"
    r"cloudflared|ngrok|localtunnel|tunnel|daemon|vite)\b"
    r"|http\.server\b"
    r"|gateway\.py\b"
    r"|\brun\s+dev\b"
    r"|\b(?:npm\s+run|pnpm|yarn)\s+(?:dev|start|serve|preview)\b"
    r"|\b(?:next|nuxt|astro)\s+(?:dev|start)\b"
    r"|\bnode\s+[^\r\n]*server\b"
    r")",
    re.IGNORECASE,
)
_EXPLICIT_SERVICE_RE = re.compile(r"(?:\[service\]|\bkind\s*=\s*service\b|\bMCP_KIND\s*=\s*service\b|\bSERVICE\s*=\s*1\b)", re.IGNORECASE)
_EXPLICIT_TASK_RE = re.compile(r"(?:\[task\]|\bkind\s*=\s*task\b|\bMCP_KIND\s*=\s*task\b)", re.IGNORECASE)
_STDIN_CMD_RE = re.compile(
    r"(?:\binput\s*\(|\bsys\.stdin\b|\bread-host\b|\bread\s+-p\b|\bpause\b|\braw_input\s*\(|\breadline\s*\(|\bgetline\s*\()",
    re.IGNORECASE,
)
_STDIN_LOG_RE = re.compile(
    r"(?:^|\n).{0,90}(?:\[y/n\]|\(y/n\)|password\s*:|passphrase\s*:|press\s+(?:any\s+key|enter)|"
    r"continue\?|confirm|enter\s+[\w\s]{1,30}:|input\s*:|esperando\s+(?:entrada|stdin)|waiting\s+for\s+stdin)\s*$",
    re.IGNORECASE,
)
_URL_PORT_RE = re.compile(r"https?://(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]):(\d{2,5})(/[^\s\"'<>)\]]*)?", re.IGNORECASE)
_FLAG_PORT_RE = re.compile(
    r"(?:--port(?:=|\s+)|-p\s+|port\s*[=:]\s*|http\.server\s+|listen(?:ing)?\s+(?:on\s+)?(?:[\w.:*]+:)?|serving\s+http\s+on\s+[^\n]*?port\s+)(\d{2,5})\b",
    re.IGNORECASE,
)
_SERVICE_LOG_HEALTHY_RE = re.compile(
    r"(?:registered\s+tunnel\s+connection|connection\s+[a-f0-9-]+\s+registered|uvicorn\s+running\s+on|"
    r"serving\s+http\s+on|listening\s+on|application\s+startup\s+complete|ready\s+in\s+\d+|"
    r"running\s+on\s+http|local:\s*http)",
    re.IGNORECASE,
)


def _sanitize_task_id(raw_tid: str, expected_cid: str = "") -> str:
    """Extrae y sanea estrictamente task-<N>, descartando saltos de línea, basura o IDs de otro chat."""
    if not raw_tid or not isinstance(raw_tid, str):
        return ""
    # Cortar ante cualquier salto de línea real o literal (\n) o espacio
    cleaned = raw_tid.strip().strip('"\'')
    cleaned = cleaned.split("\\n", 1)[0].split("\\r", 1)[0]
    cleaned = re.split(r"[\r\n\t\s]+", cleaned, maxsplit=1)[0].strip()
    if not cleaned:
        return ""
    if "/" in cleaned:
        prefix, tail = cleaned.rsplit("/", 1)
        if expected_cid and prefix.lower() != expected_cid.lower():
            return ""
    else:
        tail = cleaned
    if not re.fullmatch(r"task-\d+", tail):
        return ""
    return tail


def _read_log_tail(log_file: Path, max_bytes: int = 4096) -> str:
    if not log_file.is_file():
        return ""
    try:
        size = log_file.stat().st_size
        with open(log_file, "rb") as f:
            if size > max_bytes:
                f.seek(size - max_bytes)
            return f.read().decode("utf-8", errors="replace")
    except Exception:
        return ""


def _extract_service_endpoint(command: str, summary: str, log_tail: str) -> Tuple[Optional[int], str]:
    """Extrae (port, health_url) desde log o comando."""
    for src in (log_tail, command, summary):
        if not src:
            continue
        m_url = _URL_PORT_RE.search(src)
        if m_url:
            port = int(m_url.group(1))
            if 80 <= port <= 65535:
                path = (m_url.group(2) or "/").rstrip(".,;:")
                return port, f"http://127.0.0.1:{port}{path or '/'}"
        m_flag = _FLAG_PORT_RE.search(src)
        if m_flag:
            port = int(m_flag.group(1))
            if 80 <= port <= 65535:
                return port, f"http://127.0.0.1:{port}/"
    if "gateway.py" in (command or "").lower() or "gateway.py" in (summary or "").lower():
        try:
            p = int(load_config().get("port", 18900))
            return p, f"http://127.0.0.1:{p}/api/ping"
        except Exception:
            pass
    return None, ""


def _probe_tcp_port(port: int, timeout: float = 0.25) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", int(port)), timeout=timeout):
            return True
    except Exception:
        return False


def _probe_service_health(
    port: Optional[int],
    health_url: str,
    command: str,
    log_tail: str,
    log_idle_sec: int,
) -> str:
    """Devuelve 'responding', 'listening' o 'no_response' sin bloquear más de ~0.5s."""
    if port is not None:
        if not _probe_tcp_port(port, timeout=0.25):
            return "no_response"
        probe_urls: List[str] = []
        for cand in (
            health_url,
            f"http://127.0.0.1:{port}/health",
            f"http://127.0.0.1:{port}/healthz",
            f"http://127.0.0.1:{port}/",
        ):
            if cand and cand not in probe_urls:
                probe_urls.append(cand)
        for u in probe_urls[:3]:
            try:
                req = urllib.request.Request(u, method="GET", headers={"User-Agent": "MCP-HealthProbe/1.0"})
                with urllib.request.urlopen(req, timeout=0.35) as resp:
                    if resp.status < 500:
                        return "responding"
            except urllib.error.HTTPError as he:
                # 401/403/404/405 de un servidor HTTP local confirman que el servicio HTTP responde activamente
                if he.code < 500:
                    return "responding"
            except Exception:
                continue
        return "listening"

    # Servicio sin puerto local (ej. cloudflared tunnel outbound)
    if _SERVICE_LOG_HEALTHY_RE.search(log_tail or ""):
        return "responding"
    if log_idle_sec <= 60 and (log_tail or "").strip():
        return "listening"
    # Verificar si cloudflared/ngrok sigue activo si es un túnel conocido
    low_cmd = (command or "").lower()
    if "cloudflared" in low_cmd:
        try:
            out = subprocess.run(
                ["tasklist", "/FI", "IMAGENAME eq cloudflared.exe", "/NH"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=1.5,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout or ""
            if "cloudflared.exe" in out.lower():
                return "listening"
        except Exception:
            pass
    return "no_response"


_LISTENING_PROCS_LOCK = threading.Lock()
_LISTENING_PROCS_CACHE: Dict[str, Any] = {"ts": 0.0, "data": []}
_PID_MENTION_RE = re.compile(r"\b(?:pid|processid|process_id)\s*[:=#]?\s*(\d{2,7})\b", re.IGNORECASE)
_SYSTEM_EXES_SKIP = {
    "system", "svchost.exe", "lsass.exe", "services.exe", "wininit.exe",
    "spoolsv.exe", "language_server.exe", "antigravity.exe", "code.exe",
    "dns.exe", "winrm.exe", "explorer.exe", "searchhost.exe",
}
_RUNTIME_EXES = {
    "python.exe", "pythonw.exe", "py.exe", "node.exe", "bun.exe", "deno.exe",
    "uvicorn.exe", "gunicorn", "ruby.exe", "php.exe", "java.exe", "javaw.exe",
    "go.exe", "caddy.exe", "nginx.exe", "cloudflared.exe", "ngrok.exe", "dotnet.exe",
}


def _get_listening_tcp_processes(hubs: Optional[List[Dict[str, Any]]] = None, force: bool = False) -> List[Dict[str, Any]]:
    """Snapshot rápido (~1-15ms) de procesos en escucha TCP (excluyendo sistema, gateway propio y hubs Antigravity)."""
    now = time.monotonic()
    with _LISTENING_PROCS_LOCK:
        if not force and (now - float(_LISTENING_PROCS_CACHE["ts"])) < 1.5:
            return list(_LISTENING_PROCS_CACHE["data"])

    excluded_pids = {0, 4, os.getpid()}
    excluded_ports: set[int] = set()
    try:
        cfg_port = int(load_config().get("port", 18900))
        excluded_ports.add(cfg_port)
    except Exception:
        pass
    for h in (hubs or []):
        try:
            if h.get("pid"):
                excluded_pids.add(int(h["pid"]))
            if h.get("httpPort"):
                excluded_ports.add(int(h["httpPort"]))
            if h.get("httpsPort"):
                excluded_ports.add(int(h["httpsPort"]))
        except Exception:
            pass

    entries: List[Dict[str, Any]] = []
    seen_pid_port: set[Tuple[int, int]] = set()

    if psutil is not None:
        proc_meta_cache: Dict[int, Optional[Dict[str, Any]]] = {}
        try:
            conns = psutil.net_connections(kind="tcp")
        except Exception:
            conns = []
        for c in conns:
            try:
                is_listen = (c.status == psutil.CONN_LISTEN)
                # En Windows 11, sockets servidor loopback con raddr=() a veces reportan CLOSE/FIN_WAIT1 tras un cliente
                is_loopback_server_cand = (not is_listen) and (not c.raddr) and bool(c.laddr)
                if not is_listen and not is_loopback_server_cand:
                    continue
                pid = c.pid
                if not pid or pid in excluded_pids:
                    continue
                port = int(c.laddr.port) if c.laddr else 0
                if port < 80 or port in excluded_ports:
                    continue
                if (pid, port) in seen_pid_port:
                    continue
                if is_loopback_server_cand and not _probe_tcp_port(port, timeout=0.15):
                    continue
                seen_pid_port.add((pid, port))

                if pid not in proc_meta_cache:
                    try:
                        p = psutil.Process(pid)
                        pname = str(p.name() or "")
                        if pname.lower() in _SYSTEM_EXES_SKIP:
                            proc_meta_cache[pid] = None
                            continue
                        try:
                            cmd_parts = p.cmdline() or []
                            cmdline = " ".join(str(x) for x in cmd_parts).strip()
                        except Exception:
                            cmdline = ""
                        try:
                            cwd_val = str(p.cwd() or "").strip()
                        except Exception:
                            cwd_val = ""
                        try:
                            ctime = float(p.create_time())
                        except Exception:
                            ctime = 0.0
                        proc_meta_cache[pid] = {
                            "pid": int(pid),
                            "name": pname,
                            "cmdline": cmdline,
                            "cwd": cwd_val,
                            "create_time": ctime,
                        }
                    except Exception:
                        proc_meta_cache[pid] = None

                meta = proc_meta_cache.get(pid)
                if meta is None:
                    continue
                entries.append({**meta, "port": port})
            except Exception:
                continue
    else:
        # Fallback stdlib con netstat compatible con Windows en inglés y español
        try:
            out = subprocess.run(
                ["netstat", "-ano", "-p", "tcp"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=3,
                shell=False,
                creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
            ).stdout or ""
            for line in out.splitlines():
                up = line.upper()
                if "LISTENING" not in up and "ESCUCHANDO" not in up:
                    continue
                parts = line.split()
                if len(parts) < 5:
                    continue
                local_addr = parts[1]
                try:
                    port = int(local_addr.rsplit(":", 1)[-1])
                    pid = int(parts[-1])
                except Exception:
                    continue
                if pid in excluded_pids or port < 80 or port in excluded_ports:
                    continue
                if (pid, port) in seen_pid_port:
                    continue
                seen_pid_port.add((pid, port))
                entries.append({"pid": pid, "port": port, "name": "", "cmdline": "", "cwd": "", "create_time": 0.0})
        except Exception:
            pass

    with _LISTENING_PROCS_LOCK:
        _LISTENING_PROCS_CACHE["ts"] = now
        _LISTENING_PROCS_CACHE["data"] = entries
    return list(entries)


def _discover_detached_services(
    cid: str,
    workspace: str,
    transcript: Dict[str, Any],
    existing_services: List[Dict[str, Any]],
    hubs: Optional[List[Dict[str, Any]]] = None,
) -> List[Dict[str, Any]]:
    """Detecta servicios lanzados desacoplados (run_workflow, Start-Process, Popen detached) escuchando en TCP."""
    listening = _get_listening_tcp_processes(hubs=hubs)
    if not listening:
        return []

    # Enriquecer servicios ya detectados con su PID real si coinciden por puerto
    port_to_pid = {int(e["port"]): int(e["pid"]) for e in listening if e.get("port") and e.get("pid")}
    existing_ports: set[int] = set()
    existing_pids: set[int] = set()
    for svc in existing_services:
        sp = svc.get("port")
        if sp:
            existing_ports.add(int(sp))
            if not svc.get("pid") and int(sp) in port_to_pid:
                svc["pid"] = port_to_pid[int(sp)]
        if svc.get("pid"):
            existing_pids.add(int(svc["pid"]))

    hints = transcript.get("detached_hints") or {}
    mentioned_pids: set[int] = set(hints.get("mentioned_pids") or [])
    mentioned_ports: Dict[int, str] = dict(hints.get("mentioned_ports") or {})
    had_exec = bool(hints.get("had_exec_tools", False))
    first_ts = float(hints.get("first_step_ts") or 0.0)

    ws_resolved: Optional[Path] = None
    ws_is_sandbox = False
    if workspace:
        try:
            ws_resolved = Path(workspace).resolve()
            ws_is_sandbox = any(
                _is_within_root(ws_resolved, r) and os.path.normcase(str(ws_resolved)) != os.path.normcase(str(r))
                for r in get_allowed_roots()
            )
        except Exception:
            ws_resolved = None

    # Si no es proyecto sandbox y el chat no menciona puertos/PIDs ni ejecutó herramientas, evitar falsos positivos
    if not ws_is_sandbox and not mentioned_pids and not mentioned_ports:
        return []

    now = time.time()
    discovered: List[Dict[str, Any]] = []
    added_pid_ports: set[Tuple[int, int]] = set()

    for proc in listening:
        pid = int(proc["pid"])
        port = int(proc["port"])
        if port in existing_ports or pid in existing_pids or (pid, port) in added_pid_ports:
            continue
        pname = str(proc.get("name") or "")
        cmdline = str(proc.get("cmdline") or "")
        cwd_str = str(proc.get("cwd") or "")
        ctime = float(proc.get("create_time") or 0.0)

        matched = False
        # Señal 1: PID mencionado explícitamente en el transcript del chat
        if pid in mentioned_pids and (not first_ts or not ctime or ctime >= first_ts - 15):
            matched = True
        # Señal 2: cwd del proceso está dentro del workspace del proyecto sandbox
        if not matched and ws_is_sandbox and ws_resolved is not None and cwd_str:
            try:
                cwd_path = Path(cwd_str).resolve()
                if _is_within_root(cwd_path, ws_resolved):
                    if (
                        pid in mentioned_pids
                        or port in mentioned_ports
                        or (had_exec and (not first_ts or not ctime or ctime >= first_ts - 15))
                    ):
                        matched = True
            except Exception:
                pass
        # Señal 3: cmdline referencia la carpeta del workspace
        if not matched and ws_is_sandbox and ws_resolved is not None and cmdline:
            if str(ws_resolved).lower() in cmdline.lower() and (had_exec or pid in mentioned_pids or port in mentioned_ports):
                matched = True
        # Señal 4: puerto mencionado explícitamente + ejecución de herramientas + runtime de servicio
        if not matched and port in mentioned_ports and had_exec and (not first_ts or not ctime or ctime >= first_ts - 15):
            if pname.lower() in _RUNTIME_EXES or _SERVICE_CMD_RE.search(cmdline):
                matched = True

        if not matched:
            continue

        added_pid_ports.add((pid, port))
        health_url = mentioned_ports.get(port, "")
        health = _probe_service_health(
            port=port,
            health_url=health_url,
            command=cmdline,
            log_tail="",
            log_idle_sec=0,
        )
        running_sec = max(0, int(now - ctime)) if ctime > 0 else 0
        summary = cmdline[:80] if cmdline else f"{pname or 'service'} :{port}"
        discovered.append({
            "task_id": f"detached-{pid}",
            "kind": "service",
            "detached": True,
            "pid": pid,
            "port": port,
            "running_sec": running_sec,
            "service_health": health,
            "summary": summary,
        })

    return discovered


def _classify_process_kind(
    is_daemon: bool,
    command: str,
    summary: str,
    port: Optional[int],
    port_listening: bool,
) -> str:
    combined = f"{command or ''} {summary or ''}"
    if _EXPLICIT_TASK_RE.search(combined):
        return "task"
    if is_daemon or _EXPLICIT_SERVICE_RE.search(combined):
        return "service"
    if _SERVICE_CMD_RE.search(combined):
        return "service"
    if port is not None and port_listening:
        return "service"
    return "task"


def _analyze_transcript(cid: str) -> Dict[str, Any]:
    """Lee transcript.jsonl una sola vez y extrae mensajes, pasos, modelo, tokens, plan, focus, servicios y tareas."""
    tfile = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
    tasks_dir = BRAIN_DIR / cid / ".system_generated" / "tasks"
    result: Dict[str, Any] = {
        "exists": False,
        "line_count": 0,
        "max_step_index": 0,
        "messages": [],
        "last_model": "",
        "token_usage": {
            "turns": 0,
            "input_tokens": 0,
            "cache_read_tokens": 0,
            "output_tokens": 0,
            "total_tokens": 0,
            "models_used": [],
        },
        "plan": [],
        "focus": "",
        "services": [],
        "tasks": [],
        "active_bg_tasks": [],
        "daemon_bg_tasks": [],
        "recent_tools": [],
        "last_type": "",
        "last_status": "",
        "last_tool": "",
        "last_tool_detail": "",
        "last_has_thinking": False,
        "last_has_content": False,
        "file_mtime": None,
        "latest_task_log_mtime": None,
        "latest_log_mtime": None,
    }
    if not tfile.exists():
        return result

    result["exists"] = True
    try:
        file_mtime = tfile.stat().st_mtime
        result["file_mtime"] = file_mtime
    except Exception:
        file_mtime = time.time()

    messages: List[Dict[str, Any]] = []
    recent_tools: List[str] = []
    models_used_set: List[str] = []
    last_planner_cmds: List[Dict[str, Any]] = []
    bg_processes_map: Dict[str, Dict[str, Any]] = {}

    line_count = 0
    max_step_index = 0
    last_model = ""
    plan: List[Dict[str, str]] = []
    focus = ""
    last_type = ""
    last_status = ""
    last_tool = ""
    last_tool_detail = ""
    last_has_thinking = False
    last_has_content = False

    turns = 0
    input_toks = 0
    cache_toks = 0
    output_toks = 0
    first_step_ts: Optional[float] = None
    last_chat_step_ts: Optional[float] = None
    mentioned_pids: set[int] = set()
    mentioned_ports: Dict[int, str] = {}
    had_exec_tools = False

    def _collect_detached_hints(text: str) -> None:
        if not text:
            return
        for pm in _PID_MENTION_RE.findall(text):
            try:
                pv = int(pm)
                if pv > 10:
                    mentioned_pids.add(pv)
            except Exception:
                pass
        for um in _URL_PORT_RE.finditer(text):
            try:
                pt = int(um.group(1))
                if 80 <= pt <= 65535:
                    path = (um.group(2) or "/").rstrip(".,;:")
                    mentioned_ports.setdefault(pt, f"http://127.0.0.1:{pt}{path or '/'}")
            except Exception:
                pass
        for fm in _FLAG_PORT_RE.finditer(text):
            try:
                pt = int(fm.group(1))
                if 80 <= pt <= 65535:
                    mentioned_ports.setdefault(pt, f"http://127.0.0.1:{pt}/")
            except Exception:
                pass

    try:
        with open(tfile, "r", encoding="utf-8", errors="replace") as f:
            for raw_line in f:
                ln = raw_line.strip()
                if not ln:
                    continue
                try:
                    step = json.loads(ln)
                except Exception:
                    continue
                line_count += 1
                sidx = step.get("stepIndex")
                if sidx is None:
                    sidx = step.get("step_index")
                if isinstance(sidx, int) and (sidx + 1) > max_step_index:
                    max_step_index = sidx + 1

                stype = str(step.get("type") or "")
                sstatus = str(step.get("status") or "DONE")
                last_type = stype
                last_status = sstatus
                step_ts = _parse_iso_to_epoch(step.get("createdAt") or step.get("created_at"))
                if step_ts is not None and (first_step_ts is None or step_ts < first_step_ts):
                    first_step_ts = step_ts

                if stype == "USER_INPUT":
                    if step_ts is not None and (last_chat_step_ts is None or step_ts > last_chat_step_ts):
                        last_chat_step_ts = step_ts
                    last_has_thinking = False
                    last_has_content = False
                    last_tool = ""
                    last_planner_cmds = []
                    txt = extract_user_prompt(step.get("content", ""))
                    if txt:
                        messages.append({
                            "role": "user",
                            "content": txt,
                            "thinking": "",
                            "tools": [],
                            "status": sstatus,
                            "createdAt": step.get("createdAt") or step.get("created_at", ""),
                        })

                elif stype == "SYSTEM_MESSAGE":
                    last_has_thinking = False
                    last_has_content = False
                    last_tool = ""
                    raw_sys = str(step.get("content") or "")
                    # Detectar finalización/cancelación de tareas/servicios en segundo plano
                    if "All your subagents and background tasks have finished" in raw_sys:
                        for k in list(bg_processes_map.keys()):
                            if not bg_processes_map[k].get("is_daemon"):
                                bg_processes_map.pop(k, None)
                    for finished_tid in re.findall(
                        r'Task id\s+"([^"]+)"\s+(?:finished|was canceled|was cancelled|failed|exited)',
                        raw_sys,
                        flags=re.IGNORECASE,
                    ):
                        clean_ftid = _sanitize_task_id(finished_tid, expected_cid=cid)
                        if clean_ftid:
                            bg_processes_map.pop(clean_ftid, None)

                    if (
                        'Task id "' in raw_sys
                        or "All your subagents and background tasks" in raw_sys
                        or "sender=system " in raw_sys
                        or "/task-" in raw_sys
                    ):
                        continue
                    if "sender=" in raw_sys and "content=" in raw_sys:
                        m = re.search(r"content=(.*)$", raw_sys, re.DOTALL)
                        if m:
                            msg_txt = m.group(1).replace("</SYSTEM_MESSAGE>", "").strip()
                            if msg_txt:
                                messages.append({
                                    "role": "user",
                                    "content": msg_txt,
                                    "thinking": "",
                                    "tools": [],
                                    "status": sstatus,
                                    "createdAt": step.get("createdAt") or step.get("created_at", ""),
                                })

                elif stype == "GENERIC":
                    raw_gen = str(step.get("content") or "")
                    _collect_detached_hints(raw_gen)
                    # Ignorar salidas de comandos ya terminados o lecturas de archivos que citen otros logs
                    if (
                        "Command exited with code" not in raw_gen
                        and not raw_gen.lstrip().startswith("Showing lines ")
                        and "Tool is running as a background task with task id:" in raw_gen
                    ):
                        m = _BG_START_RE.search(raw_gen)
                        if m:
                            short_tid = _sanitize_task_id(m.group(1), expected_cid=cid)
                            if short_tid:
                                meta = last_planner_cmds.pop(0) if last_planner_cmds else {}
                                m_desc = _TASK_DESC_RE.search(raw_gen)
                                desc_line = m_desc.group(1).strip() if m_desc else ""
                                cmd_str = str(meta.get("command") or desc_line or "").strip()
                                summ_str = str(meta.get("summary") or desc_line or "").strip()[:80]
                                bg_processes_map[short_tid] = {
                                    "task_id": short_tid,
                                    "is_daemon": bool(meta.get("is_daemon", False)),
                                    "command": cmd_str,
                                    "summary": summ_str,
                                    "started_ts": step_ts,
                                }
                    elif "Command exited with code" in raw_gen and last_planner_cmds:
                        # Consumir comando síncrono del último PLANNER_RESPONSE para no desalinear la cola
                        last_planner_cmds.pop(0)

                elif stype == "PLANNER_RESPONSE":
                    if step_ts is not None and (last_chat_step_ts is None or step_ts > last_chat_step_ts):
                        last_chat_step_ts = step_ts
                    content = (step.get("content") or "").strip()
                    thinking = (step.get("thinking") or "").strip()
                    last_has_thinking = bool(thinking)
                    last_has_content = bool(content)
                    # Reiniciar cola por turno para evitar arrastrar comandos viejos de otros turnos
                    last_planner_cmds = []

                    m_raw = str(step.get("model") or "").strip()
                    if m_raw:
                        last_model = m_raw
                        if m_raw not in models_used_set:
                            models_used_set.append(m_raw)

                    in_t = int(step.get("input_tokens") or step.get("inputTokens") or 0)
                    ca_t = int(step.get("cache_read_tokens") or step.get("cacheReadTokens") or 0)
                    ou_t = int(step.get("output_tokens") or step.get("outputTokens") or 0)
                    if in_t or ca_t or ou_t or content or (step.get("toolCalls") or step.get("tool_calls")):
                        turns += 1
                        input_toks += in_t
                        cache_toks += ca_t
                        output_toks += ou_t

                    tool_calls = step.get("toolCalls") or step.get("tool_calls") or []
                    tools: List[str] = []
                    for tc in tool_calls:
                        if not isinstance(tc, dict):
                            continue
                        tname = str(tc.get("name") or "").strip()
                        if not tname:
                            continue
                        tools.append(tname)
                        recent_tools.append(tname)
                        targs = tc.get("args") or tc.get("arguments") or {}
                        if isinstance(targs, str):
                            decoded_args = _decode_tool_arg(targs)
                            targs = decoded_args if isinstance(decoded_args, dict) else {}
                        if not isinstance(targs, dict):
                            targs = {}

                        if tname == "update_steps":
                            raw_steps = _decode_tool_arg(targs.get("steps"))
                            if isinstance(raw_steps, list):
                                parsed_plan: List[Dict[str, str]] = []
                                for item in raw_steps:
                                    if isinstance(item, dict) and item.get("title"):
                                        parsed_plan.append({
                                            "title": str(item.get("title") or "").strip(),
                                            "status": str(item.get("status") or "pending").strip(),
                                        })
                                if parsed_plan:
                                    plan = parsed_plan

                        elif tname == "update_focus":
                            raw_focus = _decode_tool_arg(targs.get("focus"))
                            if isinstance(raw_focus, str) and raw_focus.strip():
                                focus = raw_focus.strip()

                        elif tname in ("run_command", "schedule"):
                            had_exec_tools = True
                            is_d = _parse_bool_arg(targs.get("IsDaemon") if "IsDaemon" in targs else targs.get("is_daemon", False))
                            cmd_raw = _decode_tool_arg(targs.get("CommandLine") or targs.get("Prompt") or "")
                            summ = _decode_tool_arg(targs.get("toolSummary") or cmd_raw or "")
                            _collect_detached_hints(str(cmd_raw or ""))
                            last_planner_cmds.append({
                                "is_daemon": is_d,
                                "command": str(cmd_raw or "").strip(),
                                "summary": str(summ or "").strip()[:80],
                            })

                        elif tname == "run_workflow":
                            had_exec_tools = True
                            wf_script = _decode_tool_arg(targs.get("Script") or targs.get("ScriptPath") or "")
                            _collect_detached_hints(str(wf_script or ""))

                        elif tname == "manage_task":
                            act = str(_decode_tool_arg(targs.get("Action") or "")).strip().lower()
                            if act == "kill":
                                ktid = str(_decode_tool_arg(targs.get("TaskId") or "")).strip()
                                clean_ktid = _sanitize_task_id(ktid, expected_cid=cid)
                                if clean_ktid:
                                    bg_processes_map.pop(clean_ktid, None)

                    last_tool = tools[-1] if tools else ""
                    last_tool_detail = ""
                    if tool_calls:
                        for tc in reversed(tool_calls):
                            if not isinstance(tc, dict):
                                continue
                            tn = str(tc.get("name") or "").strip()
                            if not tn or tn in ("update_steps", "update_focus"):
                                continue
                            ta = tc.get("args") or tc.get("arguments") or {}
                            if isinstance(ta, str):
                                da = _decode_tool_arg(ta)
                                ta = da if isinstance(da, dict) else {}
                            if not isinstance(ta, dict):
                                ta = {}
                            if tn == "run_command":
                                summ = str(_decode_tool_arg(ta.get("toolSummary") or "") or "").strip()
                                if summ:
                                    last_tool_detail = summ[:80]
                                    break
                            p_arg = str(_decode_tool_arg(ta.get("Path") or ta.get("path") or "") or "").strip()
                            if p_arg:
                                last_tool_detail = f"{tn}:{os.path.basename(p_arg)}"[:80]
                                break
                            last_tool_detail = f"running_tool:{tn}"
                            break
                    if content:
                        _collect_detached_hints(content)
                    if content or tools or sstatus != "DONE":
                        messages.append({
                            "role": "assistant",
                            "content": content,
                            "thinking": thinking,
                            "tools": tools,
                            "status": sstatus,
                            "model": m_raw,
                            "createdAt": step.get("createdAt") or step.get("created_at", ""),
                        })
    except Exception:
        pass

    cfg = load_config()
    stale_sec = int(cfg.get("stale_sec", 1800))
    now = time.time()
    latest_task_log_mtime: Optional[float] = None
    services_list: List[Dict[str, Any]] = []
    tasks_list: List[Dict[str, Any]] = []

    for short_tid, rec in bg_processes_map.items():
        log_file = tasks_dir / f"{short_tid}.log"
        started_ts = rec.get("started_ts")
        log_mtime: Optional[float] = None
        if log_file.exists():
            try:
                st = log_file.stat()
                log_mtime = st.st_mtime
                if started_ts is None:
                    started_ts = st.st_ctime
            except Exception:
                pass
        if started_ts is None:
            started_ts = file_mtime
        running_sec = max(0, int(now - float(started_ts)))
        log_idle_sec = max(0, int(now - float(log_mtime))) if log_mtime is not None else running_sec
        log_tail = _read_log_tail(log_file, max_bytes=4096)

        cmd_str = rec.get("command") or ""
        summ_str = rec.get("summary") or ""
        port, health_url = _extract_service_endpoint(cmd_str, summ_str, log_tail)
        port_listening = _probe_tcp_port(port, timeout=0.25) if port is not None else False
        kind = _classify_process_kind(
            is_daemon=bool(rec.get("is_daemon", False)),
            command=cmd_str,
            summary=summ_str,
            port=port,
            port_listening=port_listening,
        )

        item_info: Dict[str, Any] = {
            "task_id": short_tid,
            "kind": kind,
            "running_sec": running_sec,
            "log_idle_sec": log_idle_sec,
        }
        if summ_str:
            item_info["summary"] = summ_str

        if kind == "service":
            health = _probe_service_health(
                port=port,
                health_url=health_url,
                command=cmd_str,
                log_tail=log_tail,
                log_idle_sec=log_idle_sec,
            )
            item_info["service_health"] = health
            if port is not None:
                item_info["port"] = port
            if health == "no_response" and log_idle_sec >= min(stale_sec, 300):
                item_info["stale"] = True
            services_list.append(item_info)
        else:
            if log_mtime is not None:
                if latest_task_log_mtime is None or log_mtime > latest_task_log_mtime:
                    latest_task_log_mtime = log_mtime
            waiting_stdin = bool(_STDIN_CMD_RE.search(cmd_str) or _STDIN_LOG_RE.search(log_tail))
            if waiting_stdin:
                item_info["waiting_for_stdin"] = True
            if log_idle_sec >= stale_sec:
                item_info["stale"] = True
            tasks_list.append(item_info)

    result.update({
        "line_count": max(line_count, max_step_index),
        "max_step_index": max_step_index,
        "messages": messages,
        "last_model": last_model,
        "token_usage": {
            "turns": turns,
            "input_tokens": input_toks,
            "cache_read_tokens": cache_toks,
            "output_tokens": output_toks,
            "total_tokens": input_toks + output_toks,
            "models_used": models_used_set,
        },
        "plan": plan,
        "focus": focus,
        "services": services_list,
        "tasks": tasks_list,
        "active_bg_tasks": tasks_list,
        "daemon_bg_tasks": [s["task_id"] for s in services_list],
        "recent_tools": recent_tools[-3:],
        "last_type": last_type,
        "last_status": last_status,
        "last_tool": last_tool,
        "last_tool_detail": last_tool_detail,
        "last_has_thinking": last_has_thinking,
        "last_has_content": last_has_content,
        "last_chat_step_ts": last_chat_step_ts,
        "latest_task_log_mtime": latest_task_log_mtime,
        "latest_log_mtime": latest_task_log_mtime,
        "detached_hints": {
            "first_step_ts": first_step_ts,
            "mentioned_pids": sorted(mentioned_pids),
            "mentioned_ports": mentioned_ports,
            "had_exec_tools": had_exec_tools,
        },
    })
    return result


_CHECKLIST_RE = re.compile(r"^\s*[-*]\s+\[([ xX/~*!\-])\]\s+(.+?)\s*$")


def _parse_markdown_checklist(md_path: Path) -> List[Dict[str, str]]:
    if not md_path.is_file():
        return []
    try:
        text = md_path.read_text(encoding="utf-8", errors="replace")
    except Exception:
        return []
    items: List[Dict[str, str]] = []
    for line in text.splitlines():
        m = _CHECKLIST_RE.match(line)
        if not m:
            continue
        mark = m.group(1).lower()
        title = re.sub(r"\s+", " ", m.group(2)).strip()
        if not title:
            continue
        if mark == "x":
            st = "done"
        elif mark in ("/", "~", "*"):
            st = "in_progress"
        elif mark == "-":
            st = "skipped"
        elif mark == "!":
            st = "failed"
        else:
            st = "pending"
        items.append({"title": title[:100], "status": st})
        if len(items) >= 20:
            break
    return items


def _read_artifact_plan(cid: str, workspace: str = "") -> List[Dict[str, str]]:
    """Fallback para chats creados vía API (sin update_steps): lee task.md / plan.md en brain/<cid>/ o workspace."""
    candidates: List[Path] = []
    brain_cid = BRAIN_DIR / cid
    if brain_cid.is_dir():
        for name in ("task.md", "plan.md", "implementation_plan.md"):
            p = brain_cid / name
            if p.is_file():
                candidates.append(p)
        try:
            other_mds = sorted(
                (p for p in brain_cid.glob("*.md") if p not in candidates),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )
            candidates.extend(other_mds[:3])
        except Exception:
            pass
    if workspace:
        ws_dir = Path(workspace)
        if ws_dir.is_dir():
            for name in ("task.md", "TASK.md", "plan.md", "PLAN.md"):
                p = ws_dir / name
                if p.is_file():
                    candidates.append(p)
    for cand in candidates:
        parsed = _parse_markdown_checklist(cand)
        if parsed:
            return parsed
    return []


def _classify_activity(
    state: str,
    transcript: Dict[str, Any],
    idle_sec: Optional[int],
    possible_hang: bool = False,
    waiting_for_stdin: bool = False,
    services_running: int = 0,
    active_tasks: Optional[List[Dict[str, Any]]] = None,
) -> str:
    if state == "idle":
        if services_running > 0:
            return "running_service"
        return "idle"
    if state == "cancelling":
        return "cancelling"
    if waiting_for_stdin:
        return "waiting_for_stdin"
    if possible_hang:
        return "possible_hang"
    if state == "waiting_for_process":
        return "waiting_for_process"
    if idle_sec is not None and idle_sec >= 45:
        return "waiting_for_process"
    if transcript.get("last_tool_detail"):
        return str(transcript["last_tool_detail"])
    if transcript.get("last_tool"):
        return f"running_tool:{transcript['last_tool']}"
    if transcript.get("last_has_thinking") and not transcript.get("last_has_content"):
        return "analyzing"
    return "processing"


def _compute_current_stage(
    state: str,
    activity: str,
    plan: List[Dict[str, str]],
    focus: str,
    services_running: int = 0,
) -> str:
    if state == "idle":
        if plan and all(s.get("status") in ("done", "skipped") for s in plan):
            return "completed"
        if services_running > 0:
            return "running_service"
        if focus:
            return focus
        return "idle"
    if focus:
        return focus
    for s in plan:
        if s.get("status") == "in_progress" and s.get("title"):
            return s["title"]
    return activity


def _is_sandbox_workspace(workspace: str) -> bool:
    if not workspace:
        return False
    try:
        rp = Path(workspace).resolve()
        return any(_is_within_root(rp, r) for r in get_allowed_roots())
    except Exception:
        return False


def compute_unified_task_state(cid: str, include_messages: bool = False, check_exists: bool = False) -> Dict[str, Any]:
    """Fuente única de verdad compartida por get_task_status y get_task_result."""
    cid = (cid or "").strip()
    hubs = get_all_active_hubs()
    raw_conv_state = ""
    raw_conv_state_ep = -1.0
    raw_traj_state = ""
    raw_traj_state_ep = -1.0
    title = ""
    workspace = ""
    traj_steps = 0
    update_epochs: List[float] = []
    hub_found = False
    matched_hub = hubs[0] if hubs else None

    for h in hubs:
        try:
            conv = call_product_rpc_on_hub(h, "GetConversation", {"conversationId": cid})
            if conv:
                hub_found = True
                st_obj = conv.get("state") or {}
                ann_obj = conv.get("annotations") or {}
                cand_state = str(st_obj.get("runState") or "")
                ep = _parse_iso_to_epoch(st_obj.get("updateTime"))
                ep_val = ep if ep is not None else 0.0
                if ep is not None:
                    update_epochs.append(ep)
                cand_active = any(k in cand_state.upper() for k in ("RUNNING", "ACTIVE", "CANCELLING"))
                if not raw_conv_state or cand_active or ep_val > raw_conv_state_ep:
                    raw_conv_state = cand_state
                    raw_conv_state_ep = ep_val
                    matched_hub = h
                t_cand = str(ann_obj.get("title") or st_obj.get("summary") or "").strip()
                if t_cand and (not title or ep_val >= raw_conv_state_ep):
                    title = t_cand
        except Exception:
            continue

    for h in hubs:
        try:
            live_data = call_ls_rpc_on_hub(h, "GetAllCascadeTrajectories", {})
            info = (live_data.get("trajectorySummaries") or {}).get(cid)
            if info:
                hub_found = True
                cand_state = str(info.get("status") or "")
                ep = _parse_iso_to_epoch(info.get("lastModifiedTime"))
                ep_val = ep if ep is not None else 0.0
                if ep is not None:
                    update_epochs.append(ep)
                cand_active = any(k in cand_state.upper() for k in ("RUNNING", "ACTIVE", "CANCELLING"))
                if not raw_traj_state or cand_active or ep_val > raw_traj_state_ep:
                    raw_traj_state = cand_state
                    raw_traj_state_ep = ep_val
                    matched_hub = h
                if not title:
                    title = str(info.get("summary") or "").strip()
                traj_steps = max(traj_steps, int(info.get("stepCount") or 0))
                workspaces = (info.get("trajectoryMetadata") or {}).get("workspaces") or []
                if workspaces and not workspace:
                    workspace = uri_to_win_path(workspaces[0].get("workspaceFolderAbsoluteUri", ""))
        except Exception:
            continue

    db_meta = _read_db_conv_meta(cid)
    if db_meta:
        if not title and db_meta.get("title"):
            title = db_meta["title"]
        if not workspace and db_meta.get("workspace"):
            workspace = db_meta["workspace"]
        ep = _parse_iso_to_epoch(db_meta.get("last_modified_time"))
        if ep is not None:
            update_epochs.append(ep)

    transcript = _analyze_transcript(cid)
    exists = (
        hub_found
        or bool(db_meta.get("exists"))
        or transcript["exists"]
        or (BRAIN_DIR / cid).exists()
        or (CONVERSATIONS_DIR / f"{cid}.pb").exists()
    )
    if check_exists and not exists:
        raise HTTPException(status_code=404, detail=f"Conversación no encontrada: {cid}")

    # idle_sec = now - last_activity_at del chat (excluyendo por completo logs/tiempos de servicios)
    if transcript.get("last_chat_step_ts") is not None:
        update_epochs.append(float(transcript["last_chat_step_ts"]))
    if transcript.get("file_mtime") is not None:
        update_epochs.append(float(transcript["file_mtime"]))
    if transcript.get("latest_task_log_mtime") is not None:
        update_epochs.append(float(transcript["latest_task_log_mtime"]))

    services_list: List[Dict[str, Any]] = list(transcript.get("services") or [])
    detached_svcs = _discover_detached_services(
        cid=cid,
        workspace=workspace,
        transcript=transcript,
        existing_services=services_list,
        hubs=hubs,
    )
    if detached_svcs:
        services_list.extend(detached_svcs)
    tasks_list: List[Dict[str, Any]] = list(transcript.get("tasks") or [])

    with _WATCHDOG_LOCK:
        stopped_at = _USER_STOPPED_AT.get(cid, 0.0)
    # Si el usuario canceló recientemente y el hub ya reporta IDLE, descartar tareas huérfanas sin actividad nueva
    states_up = [raw_conv_state.upper(), raw_traj_state.upper()]
    hub_cancelling = any("CANCELLING" in s for s in states_up)
    hub_running = any(("RUNNING" in s or "ACTIVE" in s) for s in states_up)

    if stopped_at and not hub_running and not hub_cancelling and tasks_list and (time.time() - stopped_at) < 120:
        latest_tlog = transcript.get("latest_task_log_mtime") or 0.0
        if latest_tlog <= stopped_at + 1.0:
            tasks_list = []

    live_tasks = [t for t in tasks_list if not t.get("stale")]
    healthy_services = [s for s in services_list if s.get("service_health") in ("responding", "listening")]
    services_running = len(healthy_services)

    # Estado unificado: solo tareas vivas (kind="task" no stale) mantienen waiting_for_process; servicios NO bloquean idle
    if hub_cancelling:
        state = "cancelling"
    elif hub_running:
        state = "running"
    elif live_tasks:
        state = "waiting_for_process"
    elif (
        db_meta.get("not_fully_idle")
        and not services_list
        and not tasks_list
        and transcript.get("file_mtime") is not None
        and (time.time() - float(transcript["file_mtime"])) < 180
        and (not stopped_at or float(transcript["file_mtime"]) > stopped_at)
    ):
        state = "waiting_for_process"
    else:
        state = "idle"

    busy = state != "idle"

    # Contador steps estrictamente monótono (pasos totales de trayectoria)
    raw_steps = max(traj_steps, int(transcript.get("line_count") or 0))
    with _STEPS_LOCK:
        prev_max = _MAX_STEPS_SEEN.get(cid, 0)
        steps = max(raw_steps, prev_max)
        _MAX_STEPS_SEEN[cid] = steps

    now = time.time()
    valid_epochs = [ep for ep in update_epochs if ep is not None and ep <= now + 5.0]
    last_activity_ts = min(max(valid_epochs), now) if valid_epochs else None
    last_activity_at = _epoch_to_iso(last_activity_ts) if last_activity_ts is not None else None
    idle_sec = max(0, int(round(now - last_activity_ts))) if last_activity_ts is not None else None

    # Watchdog anti-hang / stdin bloqueado — EXCLUSIVO para kind="task", NUNCA para kind="service"
    cfg = load_config()
    hang_warn_sec = int(cfg.get("hang_warn_sec", 90))
    stdin_warn_sec = int(cfg.get("stdin_warn_sec", min(hang_warn_sec, 12)))
    hang_cancel_sec = int(cfg.get("hang_cancel_sec", 600))
    hang_log_idle_sec = int(cfg.get("hang_log_idle_sec", 180))

    possible_hang = False
    waiting_for_stdin = False
    watchdog_cancelled = False

    if busy:
        if state == "waiting_for_process" and live_tasks:
            for t in live_tasks:
                t_idle = int(t.get("log_idle_sec", 0))
                if t.get("waiting_for_stdin") and t_idle >= stdin_warn_sec:
                    waiting_for_stdin = True
                    possible_hang = True
                elif t_idle >= hang_warn_sec:
                    possible_hang = True
            min_log_idle = min(int(t.get("log_idle_sec", 0)) for t in live_tasks)
            max_running = max(int(t.get("running_sec", 0)) for t in live_tasks)
            if (
                max_running >= hang_cancel_sec
                and min_log_idle >= hang_log_idle_sec
                and _is_sandbox_workspace(workspace)
                and matched_hub is not None
            ):
                with _WATCHDOG_LOCK:
                    last_cancel = _WATCHDOG_CANCELLED_AT.get(cid, 0.0)
                    should_cancel = (now - last_cancel) > 60
                    if should_cancel:
                        _WATCHDOG_CANCELLED_AT[cid] = now
                        _USER_STOPPED_AT[cid] = now
                if should_cancel:
                    try:
                        call_ls_rpc_on_hub(matched_hub, "CancelCascadeInvocation", {"cascadeId": cid})
                        watchdog_cancelled = True
                        state = "cancelling"
                    except Exception:
                        pass
        elif state == "running":
            # Si hay una tarea activa esperando stdin durante un turno en ejecución
            for t in live_tasks:
                if t.get("waiting_for_stdin") and int(t.get("log_idle_sec", 0)) >= stdin_warn_sec:
                    waiting_for_stdin = True
                    possible_hang = True
            # No disparar possible_hang en running si el último paso es un servicio arrancado sin tareas bloqueadas
            if (
                not possible_hang
                and idle_sec is not None
                and idle_sec >= hang_warn_sec
                and (not services_running or bool(live_tasks))
            ):
                possible_hang = True
            if (
                possible_hang
                and idle_sec is not None
                and idle_sec >= hang_cancel_sec
                and _is_sandbox_workspace(workspace)
                and matched_hub is not None
            ):
                with _WATCHDOG_LOCK:
                    last_cancel = _WATCHDOG_CANCELLED_AT.get(cid, 0.0)
                    should_cancel = (now - last_cancel) > 60
                    if should_cancel:
                        _WATCHDOG_CANCELLED_AT[cid] = now
                        _USER_STOPPED_AT[cid] = now
                if should_cancel:
                    try:
                        call_ls_rpc_on_hub(matched_hub, "CancelCascadeInvocation", {"cascadeId": cid})
                        watchdog_cancelled = True
                        state = "cancelling"
                    except Exception:
                        pass

    activity = _classify_activity(
        state,
        transcript,
        idle_sec,
        possible_hang=possible_hang,
        waiting_for_stdin=waiting_for_stdin,
        services_running=services_running,
        active_tasks=live_tasks,
    )
    plan = transcript.get("plan") or []
    if not plan:
        plan = _read_artifact_plan(cid, workspace=workspace)
    focus = transcript.get("focus") or ""
    current_stage = _compute_current_stage(
        state,
        activity,
        plan,
        focus,
        services_running=services_running,
    )
    model_id, model_name = _resolve_model_display(transcript.get("last_model") or "")

    unified: Dict[str, Any] = {
        "ok": True,
        "exists": exists,
        "id": cid,
        "title": title[:80] if title else "",
        "workspace": workspace,
        "busy": busy,
        "state": state,
        "activity": activity,
        "steps": steps,
        "last_activity_at": last_activity_at,
        "idle_sec": idle_sec,
        "model": model_id,
        "model_name": model_name,
        "plan": plan,
        "current_stage": current_stage,
        "recent_tools": transcript.get("recent_tools") or [],
        "services": services_list,
        "tasks": tasks_list,
        "services_running": services_running,
        "possible_hang": possible_hang,
        "watchdog_cancelled": watchdog_cancelled,
        "token_usage": transcript.get("token_usage") or {},
    }
    if include_messages:
        unified["messages"] = transcript.get("messages") or []
    return unified


@app.get("/api/status")
def get_task_status(cid: str = "", _: None = Depends(verify_token)):
    cid = (cid or "").strip()
    hubs = get_all_active_hubs()
    if not hubs:
        return {"ok": False, "busy": False, "err": "no_active_hub"}

    if not cid:
        candidate_cids: List[str] = []
        seen_cids = set()
        for h in hubs:
            try:
                live_data = call_ls_rpc_on_hub(h, "GetAllCascadeTrajectories", {})
                for item_cid, info in (live_data.get("trajectorySummaries") or {}).items():
                    st_up = str(info.get("status") or "").upper()
                    if any(k in st_up for k in ("RUNNING", "ACTIVE", "CANCELLING")):
                        if item_cid not in seen_cids:
                            seen_cids.add(item_cid)
                            candidate_cids.append(item_cid)
            except Exception:
                continue
        # También incluir chats marcados not_fully_idle en SQLite (p. ej. waiting_for_process o con servicios)
        # y chats recientes en sandbox si existen procesos desacoplados en escucha TCP
        listening_now = _get_listening_tcp_processes(hubs=hubs)
        sandbox_listening_cwds: List[Path] = []
        try:
            roots_now = get_allowed_roots()
            for lp in listening_now:
                lcwd = str(lp.get("cwd") or "").strip()
                if lcwd:
                    rp_cwd = Path(lcwd).resolve()
                    if any(_is_within_root(rp_cwd, r) for r in roots_now):
                        sandbox_listening_cwds.append(rp_cwd)
        except Exception:
            pass

        if CONV_SUMMARIES_DB.exists():
            try:
                conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
                rows = conn.execute(
                    "SELECT conversation_id FROM conversation_summaries WHERE not_fully_idle = 1 ORDER BY last_modified_time DESC LIMIT 15"
                ).fetchall()
                for (item_cid,) in rows:
                    s_cid = str(item_cid or "").strip()
                    if s_cid and s_cid not in seen_cids:
                        seen_cids.add(s_cid)
                        candidate_cids.append(s_cid)
                if sandbox_listening_cwds:
                    recent_rows = conn.execute(
                        "SELECT conversation_id, workspace_uris FROM conversation_summaries ORDER BY last_modified_time DESC LIMIT 30"
                    ).fetchall()
                    for rcid, ws_json in recent_rows:
                        s_cid = str(rcid or "").strip()
                        if not s_cid or s_cid in seen_cids or not ws_json:
                            continue
                        try:
                            uris = json.loads(ws_json)
                            if isinstance(uris, list) and uris:
                                ws_p = Path(uri_to_win_path(str(uris[0]))).resolve()
                                if any(_is_within_root(lc, ws_p) for lc in sandbox_listening_cwds):
                                    seen_cids.add(s_cid)
                                    candidate_cids.append(s_cid)
                        except Exception:
                            continue
                conn.close()
            except Exception:
                pass

        running: List[Dict[str, Any]] = []
        services_by_chat: List[Dict[str, Any]] = []
        total_services_running = 0
        for item_cid in candidate_cids:
            u = compute_unified_task_state(item_cid)
            svc_count = int(u.get("services_running") or 0)
            total_services_running += svc_count
            if svc_count > 0:
                healthy_svcs = [
                    s for s in (u.get("services") or [])
                    if s.get("service_health") in ("responding", "listening")
                ]
                services_by_chat.append({
                    "id": item_cid,
                    "title": u["title"] or item_cid[:8],
                    "state": u["state"],
                    "services_running": svc_count,
                    "services": healthy_svcs,
                })
            if not u["busy"]:
                continue
            entry: Dict[str, Any] = {
                "id": item_cid,
                "title": u["title"] or item_cid[:8],
                "state": u["state"],
                "activity": u["activity"],
                "steps": u["steps"],
                "possible_hang": bool(u.get("possible_hang", False)),
            }
            if u.get("last_activity_at"):
                entry["last_activity_at"] = u["last_activity_at"]
            if u.get("idle_sec") is not None:
                entry["idle_sec"] = u["idle_sec"]
            if u.get("model"):
                entry["model"] = u["model"]
            if u.get("current_stage"):
                entry["current_stage"] = u["current_stage"]
            if svc_count:
                entry["services_running"] = svc_count
            running.append(entry)

        out: Dict[str, Any] = {
            "ok": True,
            "busy": len(running) > 0,
            "running_count": len(running),
            "services_running": total_services_running,
        }
        if running:
            out["running"] = running
        if services_by_chat:
            out["services_by_chat"] = services_by_chat
        return out

    u = compute_unified_task_state(cid, check_exists=True)
    out = {
        "ok": True,
        "id": cid,
        "busy": u["busy"],
        "state": u["state"],
        "activity": u["activity"],
        "steps": u["steps"],
        "services_running": int(u.get("services_running") or 0),
        "possible_hang": bool(u.get("possible_hang", False)),
    }
    if u.get("title"):
        out["title"] = u["title"]
    if u.get("last_activity_at"):
        out["last_activity_at"] = u["last_activity_at"]
    if u.get("idle_sec") is not None:
        out["idle_sec"] = u["idle_sec"]
    if u.get("model"):
        out["model"] = u["model"]
    if u.get("model_name"):
        out["model_name"] = u["model_name"]
    if u.get("current_stage"):
        out["current_stage"] = u["current_stage"]
    if u.get("plan"):
        out["plan"] = u["plan"]
    if u["busy"] and u.get("recent_tools"):
        out["tools"] = u["recent_tools"]
    if u.get("services"):
        out["services"] = u["services"]
    if u.get("tasks"):
        out["tasks"] = u["tasks"]
    if u.get("watchdog_cancelled"):
        out["watchdog_cancelled"] = True
    return out


@app.post("/api/conversations/{cid}/stop")
def stop_conversation(cid: str, wait_idle: bool = True, _: None = Depends(verify_token)):
    cid = cid.strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id no puede estar vacío")

    hubs = get_all_active_hubs()
    if not hubs:
        raise HTTPException(status_code=503, detail="No se detectó ningún servicio de Antigravity en ejecución")

    # Verificar que la conversación exista
    compute_unified_task_state(cid, check_exists=True)

    target_hub = hubs[0]
    for h in hubs:
        try:
            live_data = call_ls_rpc_on_hub(h, "GetAllCascadeTrajectories", {})
            if cid in live_data.get("trajectorySummaries", {}):
                target_hub = h
                break
        except Exception:
            continue

    with _WATCHDOG_LOCK:
        _USER_STOPPED_AT[cid] = time.time()

    call_ls_rpc_on_hub(target_hub, "CancelCascadeInvocation", {"cascadeId": cid})

    def _is_still_busy() -> bool:
        try:
            live_data = call_ls_rpc_on_hub(target_hub, "GetAllCascadeTrajectories", {})
            info = (live_data.get("trajectorySummaries") or {}).get(cid)
            if info:
                st_up = str(info.get("status") or "").upper()
                return any(k in st_up for k in ("RUNNING", "ACTIVE", "CANCELLING"))
        except Exception:
            pass
        try:
            conv = call_product_rpc_on_hub(target_hub, "GetConversation", {"conversationId": cid})
            st_up = str((conv.get("state") or {}).get("runState") or "").upper()
            return any(k in st_up for k in ("RUNNING", "ACTIVE", "CANCELLING"))
        except Exception:
            pass
        return False

    still_busy = _is_still_busy()
    if wait_idle and still_busy:
        deadline = time.monotonic() + 6.0
        while time.monotonic() < deadline and still_busy:
            time.sleep(0.4)
            still_busy = _is_still_busy()

    return {
        "ok": True,
        "id": cid,
        "busy": still_busy,
        "state": "cancelling" if still_busy else "idle",
    }


@app.get("/api/conversations/{cid}/messages")
def get_conversation_messages(cid: str, _: None = Depends(verify_token)):
    u = compute_unified_task_state(cid, include_messages=True, check_exists=True)
    status_legacy = "CASCADE_RUN_STATUS_RUNNING" if u["busy"] else "CASCADE_RUN_STATUS_IDLE"
    return {
        "conversationId": cid,
        "title": u["title"],
        "status": status_legacy,
        "state": u["state"],
        "busy": u["busy"],
        "activity": u["activity"],
        "steps": u["steps"],
        "last_activity_at": u["last_activity_at"],
        "idle_sec": u["idle_sec"],
        "model": u["model"],
        "model_name": u["model_name"],
        "plan": u["plan"],
        "current_stage": u["current_stage"],
        "services": u["services"],
        "tasks": u["tasks"],
        "services_running": u["services_running"],
        "possible_hang": u["possible_hang"],
        "workspace": u["workspace"],
        "messages": u["messages"],
    }


def _fast_conversation_meta(cid: str, check_exists: bool = True) -> Dict[str, Any]:
    """Comprobación rápida (~2-5ms) de existencia, conteo de respuestas del asistente y último modelo sin sondear procesos ni puertos."""
    cid = (cid or "").strip()
    tfile = BRAIN_DIR / cid / ".system_generated" / "logs" / "transcript.jsonl"
    exists = (BRAIN_DIR / cid).exists() or (CONVERSATIONS_DIR / f"{cid}.pb").exists()
    assistant_count = 0
    last_raw_model = ""

    if tfile.exists():
        exists = True
        try:
            with open(tfile, "r", encoding="utf-8", errors="replace") as f:
                for raw_line in f:
                    if '"PLANNER_RESPONSE"' not in raw_line:
                        continue
                    try:
                        step = json.loads(raw_line)
                    except Exception:
                        continue
                    if step.get("type") != "PLANNER_RESPONSE":
                        continue
                    m_raw = str(step.get("model") or "").strip()
                    if m_raw:
                        last_raw_model = m_raw
                    content = (step.get("content") or "").strip()
                    tcs = step.get("toolCalls") or step.get("tool_calls") or []
                    if content or tcs or step.get("status") != "DONE":
                        assistant_count += 1
        except Exception:
            pass

    if not exists and CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True, timeout=1.5)
            row = conn.execute(
                "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            conn.close()
            if row is not None:
                exists = True
        except Exception:
            pass

    if not exists:
        for h in get_all_active_hubs():
            try:
                conv = call_product_rpc_on_hub(h, "GetConversation", {"conversationId": cid})
                if conv:
                    exists = True
                    break
            except Exception:
                continue

    if check_exists and not exists:
        raise HTTPException(status_code=404, detail=f"Conversación no encontrada: {cid}")

    model_id, model_name = _resolve_model_display(last_raw_model) if last_raw_model else ("", "")
    return {
        "exists": exists,
        "assistant_msg_count": assistant_count,
        "model": model_id,
        "model_name": model_name,
    }


@app.post("/api/conversations/{cid}/messages")
def send_message(cid: str, req: SendMessageReq, _: None = Depends(verify_token)):
    cid = (cid or "").strip()
    content = req.content.strip()
    if not content:
        raise HTTPException(status_code=400, detail="El mensaje no puede estar vacío")

    # Comprobación rápida de existencia (~2ms) sin bloquear en sondeos de red/procesos
    cur_meta = _fast_conversation_meta(cid, check_exists=True)

    # Validar modelo si se especificó
    resolved_model = resolve_and_validate_model(req.model)

    if getattr(req, "interrupt", False):
        try:
            stop_conversation(cid, wait_idle=True, _=None)
            time.sleep(0.3)
        except Exception:
            pass

    with _WATCHDOG_LOCK:
        _USER_STOPPED_AT.pop(cid, None)

    payload: Dict[str, Any] = {
        "cascadeId": cid,
        "items": [{"text": content}],
    }
    if resolved_model is not None:
        payload["cascadeConfig"] = {
            "plannerConfig": {
                "requestedModel": {"model": resolved_model["id"]}
            }
        }

    hubs = get_all_active_hubs()
    if not hubs:
        hubs = get_all_active_hubs(force=True)
    if not hubs:
        raise HTTPException(status_code=503, detail="Antigravity Desktop no está en ejecución todavía")

    last_err: Optional[HTTPException] = None
    sent_ok = False
    for h in hubs:
        try:
            call_ls_rpc_on_hub(h, "SendUserCascadeMessage", payload)
            sent_ok = True
            break
        except HTTPException as he:
            last_err = he
            continue

    if sent_ok:
        out: Dict[str, Any] = {
            "ok": True,
            "interrupted": bool(getattr(req, "interrupt", False)),
            "method": "SendUserCascadeMessage",
        }
        if resolved_model is not None:
            out["model"] = resolved_model["id"]
            out["model_name"] = resolved_model["name"]
        elif cur_meta.get("model"):
            out["model"] = cur_meta["model"]
            out["model_name"] = cur_meta.get("model_name") or cur_meta["model"]
        return out

    # Nunca ignorar en silencio si el usuario pidió explícitamente cambiar de modelo
    if resolved_model is not None:
        detail_txt = last_err.detail if last_err is not None else "error desconocido"
        raise HTTPException(
            status_code=400,
            detail=f"No se pudo enviar el mensaje con el modelo '{resolved_model['id']}' ({resolved_model['name']}): {detail_txt}",
        )
    # Fallback a agentapi solo si no se pidió cambio de modelo
    res = run_agentapi(["send-message", cid, content])
    out = {
        "ok": True,
        "interrupted": bool(getattr(req, "interrupt", False)),
        "method": "agentapi",
        "raw": res,
    }
    if cur_meta.get("model"):
        out["model"] = cur_meta["model"]
        out["model_name"] = cur_meta.get("model_name") or cur_meta["model"]
    return out


@app.get("/api/usage")
def get_usage(cid: str = "", _: None = Depends(verify_token)):
    cid = (cid or "").strip()
    cat = _get_model_catalog(force=True)

    # Agrupar cuota por familia/pool (mismo reset_at y familia Gemini/Claude)
    pool_map: Dict[str, Dict[str, Any]] = {}
    for m in cat["models"]:
        low = m["name"].lower()
        if "claude" in low:
            family = "claude"
        elif any(k in low for k in ("gemini", "orchestrator", "neon", "carbon", "hydrogen", "argon")):
            family = "gemini"
        else:
            family = "other"
        reset_at = m.get("reset_at") or ""
        key = f"{family}|{reset_at}"
        if key not in pool_map:
            rem_pct = float(m.get("quota_pct", 100.0))
            pool_map[key] = {
                "pool": family,
                "used_pct": round(max(0.0, 100.0 - rem_pct), 2),
                "remaining_pct": round(rem_pct, 2),
                "limit_pct": 100,
                "reset_at": reset_at,
                "models_count": 1,
            }
        else:
            pool_map[key]["models_count"] += 1

    out: Dict[str, Any] = {
        "ok": True,
        "pools": list(pool_map.values()),
    }

    if cid:
        u = compute_unified_task_state(cid, check_exists=True)
        tok = u.get("token_usage") or {}
        out["task"] = {
            "id": cid,
            "title": u.get("title") or cid[:8],
            "model": u.get("model") or "",
            "model_name": u.get("model_name") or "",
            "turns": int(tok.get("turns") or 0),
            "input_tokens": int(tok.get("input_tokens") or 0),
            "cache_read_tokens": int(tok.get("cache_read_tokens") or 0),
            "output_tokens": int(tok.get("output_tokens") or 0),
            "total_tokens": int(tok.get("total_tokens") or 0),
        }
    else:
        recent_tasks: List[Dict[str, Any]] = []
        try:
            recent = search_conversations(limit=5).get("conversations") or []
            for rec in recent[:5]:
                rcid = str(rec.get("id") or "")
                if not rcid:
                    continue
                tr = _analyze_transcript(rcid)
                tok = tr.get("token_usage") or {}
                if tok.get("turns"):
                    recent_tasks.append({
                        "id": rcid,
                        "title": str(rec.get("title") or rcid[:8])[:60],
                        "turns": int(tok.get("turns") or 0),
                        "input_tokens": int(tok.get("input_tokens") or 0),
                        "output_tokens": int(tok.get("output_tokens") or 0),
                        "total_tokens": int(tok.get("total_tokens") or 0),
                    })
        except Exception:
            pass
        if recent_tasks:
            out["recent_tasks"] = recent_tasks

    return out


@app.get("/api/files")
def list_files(path: str = Query(...), _: None = Depends(verify_token)):
    resolved = ensure_path_in_sandbox(path)
    if not resolved.exists() or not resolved.is_dir():
        raise HTTPException(status_code=404, detail="El directorio no existe")
    parent_str = ""
    if resolved.parent != resolved:
        try:
            ensure_path_in_sandbox(str(resolved.parent))
            parent_str = str(resolved.parent)
        except HTTPException:
            parent_str = ""
    entries = []
    try:
        children = sorted(resolved.iterdir(), key=lambda x: (not x.is_dir(), x.name.lower()))
    except PermissionError:
        raise HTTPException(status_code=403, detail="Sin permisos para acceder a este directorio")
    for child in children:
        if child.name.startswith(".") or child.name in ("$RECYCLE.BIN", "System Volume Information"):
            continue
        try:
            child_resolved = ensure_path_in_sandbox(str(child))
            if child_resolved.is_dir():
                entries.append({"name": child.name, "dir": True})
            else:
                entries.append({"name": child.name, "size": child_resolved.stat().st_size})
        except Exception:
            continue
    return {"path": str(resolved), "entries": entries[:300]}


# ---------- Borrado seguro (Papelera, Auditoría, Guardrails) ----------

_WILDCARD_CHARS = set("*?[]")
_DELETIONS_LOG_LOCK = threading.Lock()


class _SHFILEOPSTRUCTW(ctypes.Structure):
    _fields_ = [
        ("hwnd", ctypes.wintypes.HWND),
        ("wFunc", ctypes.c_uint),
        ("pFrom", ctypes.c_wchar_p),
        ("pTo", ctypes.c_wchar_p),
        ("fFlags", ctypes.c_ushort),
        ("fAnyOperationsAborted", ctypes.wintypes.BOOL),
        ("hNameMappings", ctypes.c_void_p),
        ("lpszProgressTitle", ctypes.c_wchar_p),
    ]


def _move_to_recycle_bin(target: Path, allow_permanent_fallback: bool = True) -> Tuple[bool, bool, str]:
    """Envía un archivo o carpeta a la papelera de reciclaje de Windows (SHFileOperationW). Devuelve (ok, trashed, error)."""
    try:
        resolved = target.resolve()
    except Exception:
        resolved = target
    if not resolved.exists():
        return True, False, ""

    # 1) Intentar Papelera de Reciclaje nativa de Windows
    try:
        FO_DELETE = 3
        FOF_SILENT = 0x0004
        FOF_NOCONFIRMATION = 0x0010
        FOF_ALLOWUNDO = 0x0040
        FOF_NOERRORUI = 0x0400
        p_from = ctypes.create_unicode_buffer(str(resolved) + "\0\0")
        op = _SHFILEOPSTRUCTW()
        op.hwnd = None
        op.wFunc = FO_DELETE
        op.pFrom = ctypes.cast(p_from, ctypes.c_wchar_p)
        op.pTo = None
        op.fFlags = FOF_ALLOWUNDO | FOF_NOCONFIRMATION | FOF_SILENT | FOF_NOERRORUI
        op.fAnyOperationsAborted = False
        op.hNameMappings = None
        op.lpszProgressTitle = None
        rc = ctypes.windll.shell32.SHFileOperationW(ctypes.byref(op))
        if rc == 0 and not op.fAnyOperationsAborted and not resolved.exists():
            return True, True, ""
    except Exception as e:
        recycle_err = str(e)
    else:
        recycle_err = f"SHFileOperationW rc={rc}"

    if not allow_permanent_fallback:
        return False, False, recycle_err

    # 2) Respaldo: borrado directo solo si la papelera falló
    try:
        if resolved.is_dir():
            shutil.rmtree(resolved)
        else:
            resolved.unlink()
        return True, False, ""
    except Exception as e:
        return False, False, f"recycle={recycle_err}; direct={e}"


def _log_deletion(
    action: str,
    target: str,
    details: Dict[str, Any],
    trashed: bool,
    caller_conversation_id: str = "",
) -> None:
    entry = {
        "ts": _epoch_to_iso(time.time()),
        "action": action,
        "target": target,
        "trashed": bool(trashed),
        "caller_conversation_id": (caller_conversation_id or "").strip() or None,
        "details": details,
    }
    try:
        with _DELETIONS_LOG_LOCK:
            with open(DELETIONS_LOG_PATH, "a", encoding="utf-8") as f:
                f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _get_protected_ids(caller_conversation_id: str = "") -> Tuple[set[str], set[str]]:
    """Devuelve (protected_conversation_ids, protected_project_ids) que nunca deben borrarse."""
    cfg = load_config()
    prot_cids: set[str] = set()
    prot_pids: set[str] = set()

    for c in (
        caller_conversation_id,
        os.environ.get("ANTIGRAVITY_CONVERSATION_ID", ""),
    ):
        s = str(c or "").strip()
        if s:
            prot_cids.add(s)

    for p in (
        os.environ.get("ANTIGRAVITY_PROJECT_ID", ""),
        cfg.get("antigravity_project_id", ""),
    ):
        s = str(p or "").strip()
        if s:
            prot_pids.add(s)

    for c in (cfg.get("protected_conversations") or []):
        if isinstance(c, str) and c.strip():
            prot_cids.add(c.strip())
    for p in (cfg.get("protected_projects") or []):
        if isinstance(p, str) and p.strip():
            prot_pids.add(p.strip())

    # Si caller_conversation_id pertenece a un proyecto, proteger también ese proyecto
    if caller_conversation_id:
        try:
            meta = _read_db_conv_meta(caller_conversation_id)
            if meta.get("workspace"):
                pid = find_project_id_in_config_dir(Path(meta["workspace"]))
                if pid:
                    prot_pids.add(pid)
        except Exception:
            pass

    return prot_cids, prot_pids


def _is_gateway_host_conversation(u: Dict[str, Any]) -> bool:
    """Detecta si una conversación hospeda gateway.py o el túnel cloudflared del propio MCP."""
    for svc in (u.get("services") or []):
        summ = str(svc.get("summary") or "").lower()
        if ("gateway.py" in summ or "antigravity-mcp" in summ or "cloudflared" in summ) and svc.get("service_health") in ("responding", "listening"):
            return True
    return False


def _validate_no_wildcards(raw_str: str) -> None:
    if any(ch in (raw_str or "") for ch in _WILDCARD_CHARS):
        raise HTTPException(
            status_code=400,
            detail="No se permiten comodines (*, ?, [, ]) en rutas o nombres de borrado.",
        )


def _validate_deletable_project_path(raw_project: str) -> Tuple[Path, List[Dict[str, Any]]]:
    """Resuelve y valida que un proyecto sea borrable de forma segura dentro de workspace_roots."""
    raw = (raw_project or "").strip()
    if not raw:
        raise HTTPException(status_code=400, detail="Debes indicar el nombre o la ruta exacta del proyecto.")
    _validate_no_wildcards(raw)
    if ".." in raw:
        raise HTTPException(status_code=400, detail="No se permite '..' en la ruta o nombre del proyecto.")

    roots = get_allowed_roots()
    all_registered = _scan_registered_projects(only_in_sandbox=False)
    sandbox_registered = _scan_registered_projects(only_in_sandbox=True)

    # Resolver como ruta explícita o como nombre de proyecto dentro de workspace_roots
    looks_like_path = ("\\" in raw) or ("/" in raw) or (":" in raw)
    if looks_like_path:
        resolved = ensure_path_in_sandbox(raw)
    else:
        matched_reg = [
            r for r in sandbox_registered
            if r["name"].lower() == raw.lower() or Path(r["path"]).name.lower() == raw.lower()
        ]
        if matched_reg:
            resolved = ensure_path_in_sandbox(matched_reg[0]["path"])
        else:
            # Buscar en cualquiera de los workspace_roots
            cand = None
            for root in roots:
                p = root / raw
                if p.exists():
                    cand = p
                    break
            resolved = ensure_path_in_sandbox(str(cand or (roots[0] / raw)))

    resolved_norm = os.path.normcase(str(resolved))
    # Rechazar si es exactamente la raíz de workspace_roots
    for root in roots:
        if os.path.normcase(str(root.resolve())) == resolved_norm:
            raise HTTPException(
                status_code=403,
                detail="Acceso denegado: no se permite borrar la raíz de workspace_roots.",
            )

    # Rechazar si es carpeta padre de algún proyecto registrado (dentro o fuera del sandbox)
    for reg in all_registered:
        rpath = reg.get("path") or ""
        if not rpath:
            continue
        try:
            reg_resolved = Path(rpath).resolve()
        except Exception:
            continue
        reg_norm = os.path.normcase(str(reg_resolved))
        if reg_norm != resolved_norm and _is_within_root(reg_resolved, resolved):
            raise HTTPException(
                status_code=403,
                detail=f"Acceso denegado: la ruta es carpeta padre del proyecto registrado '{reg['name']}' ({reg_resolved}).",
            )

    matching_configs = [
        r for r in sandbox_registered
        if r.get("path") and os.path.normcase(str(Path(r["path"]).resolve())) == resolved_norm
    ]
    return resolved, matching_configs


def _count_dir_contents(folder: Path, limit: int = 50000) -> Tuple[int, int]:
    if not folder.exists() or not folder.is_dir():
        return 0, 0
    files = 0
    dirs = 0
    try:
        for _, subdirs, filenames in os.walk(folder):
            dirs += len(subdirs)
            files += len(filenames)
            if (files + dirs) >= limit:
                break
    except Exception:
        pass
    return files, dirs


def _get_protected_system_pids() -> set[int]:
    """PIDs que jamás deben terminarse (sistema, gateway, padre del gateway, hubs Antigravity, cloudflared)."""
    prot: set[int] = {0, 4, os.getpid()}
    try:
        for h in get_all_active_hubs():
            if h.get("pid"):
                prot.add(int(h["pid"]))
    except Exception:
        pass
    if psutil is not None:
        try:
            me = psutil.Process(os.getpid())
            for anc in me.parents():
                prot.add(int(anc.pid))
        except Exception:
            pass
        try:
            for p in psutil.process_iter(["pid", "name"]):
                pname = str(p.info.get("name") or "").lower()
                if pname in _SYSTEM_EXES_SKIP or pname == "cloudflared.exe":
                    prot.add(int(p.info["pid"]))
        except Exception:
            pass
    return prot


def _kill_pid_tree_and_verify(pid: int, port: Optional[int] = None, timeout_sec: float = 4.0) -> Tuple[bool, str]:
    """Mata un PID y todos sus hijos (taskkill /F /T /PID) y verifica que el PID murió y el puerto quedó libre."""
    prot = _get_protected_system_pids()
    if pid in prot:
        return False, f"PID {pid} está protegido (servicio del sistema/gateway/túnel)"

    try:
        subprocess.run(
            ["taskkill", "/F", "/T", "/PID", str(pid)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            shell=False,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except Exception:
        pass

    if psutil is not None:
        try:
            p = psutil.Process(pid)
            for child in p.children(recursive=True):
                if child.pid not in prot:
                    try:
                        child.kill()
                    except Exception:
                        pass
            if p.is_running():
                p.kill()
        except Exception:
            pass

    deadline = time.monotonic() + timeout_sec
    while time.monotonic() < deadline:
        pid_alive = False
        if psutil is not None:
            try:
                if psutil.pid_exists(pid):
                    st = psutil.Process(pid).status()
                    pid_alive = (st != psutil.STATUS_ZOMBIE)
            except Exception:
                pid_alive = False
        port_open = _probe_tcp_port(port, timeout=0.15) if port is not None else False
        if not pid_alive and not port_open:
            return True, ""
        time.sleep(0.25)

    reasons: List[str] = []
    if psutil is not None and psutil.pid_exists(pid):
        reasons.append(f"PID {pid} sigue vivo")
    if port is not None and _probe_tcp_port(port, timeout=0.15):
        reasons.append(f"puerto {port} sigue escuchando")
    return False, "; ".join(reasons) or f"no se pudo confirmar el cierre de PID {pid}"


def _terminate_active_services(
    services: List[Dict[str, Any]],
    workspace: Optional[Path] = None,
) -> List[Dict[str, Any]]:
    """Termina todos los servicios (incluidos desacoplados) de un chat/proyecto y verifica que murieron."""
    prot = _get_protected_system_pids()
    hubs = get_all_active_hubs()
    listening = _get_listening_tcp_processes(hubs=hubs, force=True)
    port_to_pid = {int(e["port"]): int(e["pid"]) for e in listening if e.get("port") and e.get("pid")}

    targets: Dict[int, Optional[int]] = {}
    for s in services or []:
        sp = int(s["port"]) if s.get("port") else None
        spid = int(s["pid"]) if s.get("pid") else (port_to_pid.get(sp) if sp else None)
        if spid and spid not in prot:
            targets[spid] = sp if sp is not None else targets.get(spid)

    # Si se indicó workspace de proyecto sandbox, detectar también cualquier proceso vivo con cwd/cmdline dentro de él
    if workspace is not None:
        try:
            ws_res = workspace.resolve()
            is_sandbox_proj = any(
                _is_within_root(ws_res, r) and os.path.normcase(str(ws_res)) != os.path.normcase(str(r))
                for r in get_allowed_roots()
            )
        except Exception:
            is_sandbox_proj = False
        if is_sandbox_proj and psutil is not None:
            ws_low = str(ws_res).lower()
            for e in listening:
                epid = int(e.get("pid") or 0)
                if not epid or epid in prot:
                    continue
                ecwd = str(e.get("cwd") or "")
                ecmd = str(e.get("cmdline") or "")
                in_ws = False
                if ecwd:
                    try:
                        in_ws = _is_within_root(Path(ecwd).resolve(), ws_res)
                    except Exception:
                        in_ws = False
                if not in_ws and ecmd and ws_low in ecmd.lower():
                    in_ws = True
                if in_ws:
                    targets[epid] = int(e["port"]) if e.get("port") else targets.get(epid)

            # También buscar procesos no-TCP que mantengan cwd dentro de la carpeta del proyecto (salvo protegidos)
            try:
                for p in psutil.process_iter(["pid", "name", "cwd", "cmdline"]):
                    epid = int(p.info.get("pid") or 0)
                    if not epid or epid in prot or epid in targets:
                        continue
                    pname = str(p.info.get("name") or "").lower()
                    if pname in _SYSTEM_EXES_SKIP or pname == "cloudflared.exe":
                        continue
                    ecwd = str(p.info.get("cwd") or "")
                    if ecwd:
                        try:
                            if _is_within_root(Path(ecwd).resolve(), ws_res):
                                targets[epid] = None
                        except Exception:
                            pass
            except Exception:
                pass

    killed: List[Dict[str, Any]] = []
    failures: List[str] = []
    for pid, port in targets.items():
        ok, err_msg = _kill_pid_tree_and_verify(pid, port=port, timeout_sec=4.0)
        if ok:
            item: Dict[str, Any] = {"pid": pid}
            if port is not None:
                item["port"] = port
            killed.append(item)
        else:
            failures.append(f"PID {pid}" + (f" (puerto {port})" if port else "") + f": {err_msg}")

    # Invalidar caché de sockets para reflejar de inmediato los cierres
    _get_listening_tcp_processes(hubs=hubs, force=True)

    if failures:
        raise HTTPException(
            status_code=409,
            detail="No se pudieron apagar todos los servicios antes de borrar: " + "; ".join(failures),
        )
    return killed


def _delete_conversation_internal(
    cid: str,
    caller_conversation_id: str = "",
    force: bool = False,
    allow_missing_workspace_in_sandbox: bool = False,
) -> Dict[str, Any]:
    """Ejecuta el borrado real de una conversación (con RPC nativo + papelera de respaldo)."""
    u = compute_unified_task_state(cid, check_exists=True)
    prot_cids, prot_pids = _get_protected_ids(caller_conversation_id)
    if cid in prot_cids or _is_gateway_host_conversation(u):
        raise HTTPException(
            status_code=403,
            detail="No se permite borrar la conversación desde la que se ejecuta la llamada o el servicio MCP.",
        )

    # Validar que la conversación pertenezca a workspace_roots
    ws = u.get("workspace") or ""
    db_pid = ""
    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
            row = conn.execute(
                "SELECT project_id FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            conn.close()
            if row and row[0]:
                db_pid = str(row[0]).strip()
        except Exception:
            pass
    if db_pid and db_pid in prot_pids:
        raise HTTPException(status_code=403, detail="No se permite borrar una conversación del proyecto protegido.")

    if not ws and db_pid and PROJECTS_CONFIG_DIR.exists():
        pf = PROJECTS_CONFIG_DIR / f"{db_pid}.json"
        if pf.is_file():
            try:
                pdata = json.loads(pf.read_text(encoding="utf-8"))
                for res in (pdata.get("projectResources") or {}).get("resources") or []:
                    if res.get("folderUri"):
                        ws = uri_to_win_path(str(res["folderUri"]))
                        break
            except Exception:
                pass

    if ws:
        ensure_path_in_sandbox(ws)
    elif not allow_missing_workspace_in_sandbox:
        raise HTTPException(
            status_code=403,
            detail="Acceso denegado: la conversación no tiene workspace dentro de workspace_roots.",
        )

    live_tasks = [t for t in (u.get("tasks") or []) if not t.get("stale")]
    has_active = bool(u.get("busy") or int(u.get("services_running") or 0) > 0 or live_tasks)
    if has_active and not force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"La conversación tiene procesos o actividad en curso "
                f"(state={u['state']}, services_running={u.get('services_running', 0)}, active_tasks={len(live_tasks)}). "
                f"Detén la tarea primero o usa force=true."
            ),
        )

    killed_services: List[Dict[str, Any]] = []
    if has_active and force:
        try:
            stop_conversation(cid, wait_idle=True, _=None)
            time.sleep(0.4)
        except Exception:
            pass
        # Apagar explícitamente servicios del chat (incluyendo desacoplados) y verificar que murieron
        svcs_to_kill = [
            s for s in (u.get("services") or [])
            if s.get("service_health") in ("responding", "listening") or s.get("pid") or s.get("port")
        ]
        if svcs_to_kill:
            killed_services = _terminate_active_services(svcs_to_kill)
        u_after = compute_unified_task_state(cid)
        if u_after.get("busy"):
            raise HTTPException(
                status_code=409,
                detail="No se pudo detener la conversación antes de borrarla; sigue activa.",
            )
        if int(u_after.get("services_running") or 0) > 0:
            rem = [f"PID={s.get('pid')} port={s.get('port')}" for s in (u_after.get("services") or [])]
            raise HTTPException(
                status_code=409,
                detail=f"Siguen activos servicios de esta conversación tras intentar detenerlos ({', '.join(rem)}); borrado cancelado.",
            )

    # 1) Borrado nativo en TODOS los hubs activos (evita que un hub secundario conserve el chat en RAM y lo resucite)
    method_used = "DeleteConversation"
    rpc_ok = False
    rpc_hubs_cleared = 0
    for h in get_all_active_hubs(force=True):
        hub_hit = False
        try:
            call_product_rpc_on_hub(h, "DeleteConversation", {"conversationId": cid})
            rpc_ok = True
            hub_hit = True
        except Exception:
            pass
        try:
            call_ls_rpc_on_hub(h, "DeleteCascadeTrajectory", {"cascadeId": cid})
            hub_hit = True
        except Exception:
            pass
        if hub_hit:
            rpc_hubs_cleared += 1

    # 2) Enviar a la papelera restos en disco si quedasen (incluyendo annotations)
    trashed_any = False
    leftover_paths = [
        BRAIN_DIR / cid,
        CONVERSATIONS_DIR / f"{cid}.pb",
        ANTIGRAVITY_HOME / "annotations" / f"{cid}.pbtxt",
        ANTIGRAVITY_HOME / "annotations" / f"{cid}.json",
    ]
    for lp in leftover_paths:
        if lp.exists():
            ok_rm, was_trashed, _ = _move_to_recycle_bin(lp, allow_permanent_fallback=True)
            if ok_rm and was_trashed:
                trashed_any = True
    if not rpc_ok:
        method_used = "disk_cleanup"

    # 3) Limpiar índice SQLite si DeleteConversation no lo borró todavía
    def _purge_sqlite_cid(target_cid: str) -> None:
        if not CONV_SUMMARIES_DB.exists():
            return
        try:
            conn = sqlite3.connect(str(CONV_SUMMARIES_DB), timeout=5)
            row = conn.execute(
                "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (target_cid,),
            ).fetchone()
            if row is not None:
                conn.execute("DELETE FROM conversation_summaries WHERE conversation_id = ?", (target_cid,))
                try:
                    conn.execute("DELETE FROM conversations_fts WHERE conversation_id = ?", (target_cid,))
                except Exception:
                    pass
                try:
                    conn.execute("DELETE FROM conversation_parents WHERE conversation_id = ?", (target_cid,))
                except Exception:
                    pass
                conn.commit()
            conn.close()
        except Exception:
            pass

    _purge_sqlite_cid(cid)
    _mark_cid_deleted(cid)

    # 4) Segunda lectura de verificación para confirmar que el chat ya no existe en disco, SQLite ni índice
    verified_gone = True
    time.sleep(0.2)
    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
            still_db = conn.execute(
                "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            conn.close()
            if still_db is not None:
                _purge_sqlite_cid(cid)
                conn2 = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True, timeout=2.0)
                still_db2 = conn2.execute(
                    "SELECT 1 FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                    (cid,),
                ).fetchone()
                conn2.close()
                if still_db2 is not None:
                    verified_gone = False
        except Exception:
            pass
    if (BRAIN_DIR / cid).exists() or (CONVERSATIONS_DIR / f"{cid}.pb").exists():
        verified_gone = False
    if any(c.get("id") == cid for c in _read_all_conversation_index()):
        verified_gone = False

    with _STEPS_LOCK:
        _MAX_STEPS_SEEN.pop(cid, None)

    proj_name = os.path.basename(ws) if ws else _project_name_from_id(db_pid)
    deleted_info = {
        "conversation_id": cid,
        "title": u.get("title") or cid[:8],
        "project": proj_name,
        "workspace": ws,
        "method": method_used,
        "hubs_cleared": rpc_hubs_cleared,
        "verified_gone": verified_gone,
    }
    if killed_services:
        deleted_info["killed_services"] = killed_services
    _log_deletion(
        action="delete_conversation",
        target=cid,
        details=deleted_info,
        trashed=trashed_any,
        caller_conversation_id=caller_conversation_id,
    )
    trashed_note = (
        "Restos locales del chat enviados a la papelera de reciclaje de Windows."
        if trashed_any
        else "Los chats borrados mediante RPC nativo de Antigravity se eliminan permanentemente y no pasan por la papelera de Windows."
    )
    return {
        "ok": True,
        "dry_run": False,
        "trashed": trashed_any,
        "trashed_note": trashed_note,
        "deleted": deleted_info,
    }


@app.post("/api/conversations/{cid}/delete")
def delete_conversation(cid: str, req: DeleteConversationReq, _: None = Depends(verify_token)):
    cid = (cid or "").strip()
    if not cid:
        raise HTTPException(status_code=400, detail="conversation_id es obligatorio.")

    caller_cid = (req.caller_conversation_id or "").strip()
    u = compute_unified_task_state(cid, check_exists=True)
    prot_cids, prot_pids = _get_protected_ids(caller_cid)
    if cid in prot_cids or _is_gateway_host_conversation(u):
        raise HTTPException(
            status_code=403,
            detail="No se permite borrar la conversación desde la que se ejecuta la llamada o el servicio MCP.",
        )

    ws = u.get("workspace") or ""
    db_pid = ""
    if CONV_SUMMARIES_DB.exists():
        try:
            conn = sqlite3.connect(f"file:{CONV_SUMMARIES_DB}?mode=ro", uri=True)
            row = conn.execute(
                "SELECT project_id FROM conversation_summaries WHERE conversation_id = ? LIMIT 1",
                (cid,),
            ).fetchone()
            conn.close()
            if row and row[0]:
                db_pid = str(row[0]).strip()
        except Exception:
            pass
    if db_pid and db_pid in prot_pids:
        raise HTTPException(status_code=403, detail="No se permite borrar una conversación del proyecto protegido.")
    if not ws and db_pid and PROJECTS_CONFIG_DIR.exists():
        pf = PROJECTS_CONFIG_DIR / f"{db_pid}.json"
        if pf.is_file():
            try:
                pdata = json.loads(pf.read_text(encoding="utf-8"))
                for res in (pdata.get("projectResources") or {}).get("resources") or []:
                    if res.get("folderUri"):
                        ws = uri_to_win_path(str(res["folderUri"]))
                        break
            except Exception:
                pass
    if ws:
        ensure_path_in_sandbox(ws)
    else:
        raise HTTPException(
            status_code=403,
            detail="Acceso denegado: la conversación no pertenece a un proyecto dentro de workspace_roots.",
        )

    live_tasks = [t for t in (u.get("tasks") or []) if not t.get("stale")]
    proj_name = os.path.basename(ws) if ws else _project_name_from_id(db_pid)
    has_active = bool(u.get("busy") or int(u.get("services_running") or 0) > 0 or live_tasks)

    if req.dry_run:
        plan_obj: Dict[str, Any] = {
            "conversation_id": cid,
            "title": u.get("title") or cid[:8],
            "project": proj_name,
            "workspace": ws,
            "state": u.get("state"),
            "services_running": int(u.get("services_running") or 0),
            "active_tasks": len(live_tasks),
        }
        if has_active:
            plan_obj["warning"] = "Tiene actividad/procesos en curso; requerirá detenerla o force=true."
        return {"ok": True, "dry_run": True, "would_delete": plan_obj}

    if req.confirm is not True:
        raise HTTPException(
            status_code=400,
            detail="Confirmación obligatoria: pasa confirm=true para borrar (recomendado: usa dry_run=true primero).",
        )

    return _delete_conversation_internal(
        cid=cid,
        caller_conversation_id=caller_cid,
        force=bool(req.force),
    )


@app.post("/api/projects/delete")
def delete_project(req: DeleteProjectReq, _: None = Depends(verify_token)):
    caller_cid = (req.caller_conversation_id or "").strip()
    resolved, matching_configs = _validate_deletable_project_path(req.project)
    folder_exists = resolved.exists() and resolved.is_dir()

    if not folder_exists and not matching_configs:
        raise HTTPException(status_code=404, detail=f"Proyecto no encontrado dentro de workspace_roots: {req.project}")

    prot_cids, prot_pids = _get_protected_ids(caller_cid)
    matched_pids = {c["project_id"] for c in matching_configs if c.get("project_id")}
    if matched_pids & prot_pids:
        raise HTTPException(
            status_code=403,
            detail="No se permite borrar el proyecto desde el que se ejecuta la llamada o el servicio MCP.",
        )

    # Buscar conversaciones asociadas por project_id o workspace
    resolved_norm = os.path.normcase(str(resolved))
    conv_index = _read_all_conversation_index()
    associated_cids: List[str] = []
    for c in conv_index:
        c_ws = c.get("workspace") or ""
        c_pid = c.get("project_id") or ""
        in_proj = False
        if c_pid and c_pid in matched_pids:
            in_proj = True
        elif c_ws:
            try:
                if os.path.normcase(str(Path(c_ws).resolve())) == resolved_norm:
                    in_proj = True
            except Exception:
                pass
        if in_proj:
            associated_cids.append(c["id"])

    if any(cid in prot_cids for cid in associated_cids):
        raise HTTPException(
            status_code=403,
            detail="No se permite borrar un proyecto que contiene la conversación actual.",
        )

    affected_chats: List[Dict[str, Any]] = []
    active_blockers: List[Dict[str, Any]] = []
    for acid in associated_cids:
        u = compute_unified_task_state(acid)
        if _is_gateway_host_conversation(u):
            raise HTTPException(
                status_code=403,
                detail="No se permite borrar un proyecto que hospeda el servicio MCP.",
            )
        live_t = [t for t in (u.get("tasks") or []) if not t.get("stale")]
        svc_n = int(u.get("services_running") or 0)
        chat_summary = {
            "id": acid,
            "title": u.get("title") or acid[:8],
            "state": u.get("state"),
            "services_running": svc_n,
            "active_tasks": len(live_t),
        }
        affected_chats.append(chat_summary)
        if u.get("busy") or svc_n > 0 or live_t:
            active_blockers.append(chat_summary)

    file_count, dir_count = _count_dir_contents(resolved) if folder_exists else (0, 0)
    proj_name = matching_configs[0]["name"] if matching_configs else resolved.name

    if req.dry_run:
        plan_obj: Dict[str, Any] = {
            "project": proj_name,
            "path": str(resolved),
            "folder_exists": folder_exists,
            "file_count": file_count,
            "dir_count": dir_count,
            "project_config_ids": sorted(matched_pids),
            "delete_files": bool(req.delete_files),
            "delete_conversations": bool(req.delete_conversations),
            "affected_conversations_count": len(affected_chats),
            "affected_conversations": affected_chats[:20],
        }
        if active_blockers:
            plan_obj["blocked_by_active_work"] = active_blockers
        return {"ok": True, "dry_run": True, "would_delete": plan_obj}

    if req.confirm is not True:
        raise HTTPException(
            status_code=400,
            detail="Confirmación obligatoria: pasa confirm=true para borrar el proyecto (recomendado: usa dry_run=true primero).",
        )

    if active_blockers and not req.force:
        raise HTTPException(
            status_code=409,
            detail=(
                f"El proyecto '{proj_name}' tiene {len(active_blockers)} conversación(es) con tareas o servicios activos. "
                f"Detenlos primero o pasa force=true."
            ),
        )

    # Orden seguro/transaccional:
    # 1) Detener tareas/servicios si force=True
    # 2) Si delete_files=True, comprobar bloqueo sin destruir nada y mover carpeta a la papelera PRIMERO
    # 3) Solo si el paso 2 tuvo éxito, desregistrar el proyecto (.gemini/config/projects/*.json)
    # 4) Solo si el paso 3 tuvo éxito, borrar conversaciones asociadas
    completed_steps: List[str] = []
    killed_project_services: List[Dict[str, Any]] = []
    if req.force:
        all_proj_services: List[Dict[str, Any]] = []
        for acid in associated_cids:
            u_a = compute_unified_task_state(acid)
            if u_a.get("busy"):
                try:
                    stop_conversation(acid, wait_idle=True, _=None)
                except Exception:
                    pass
            all_proj_services.extend(u_a.get("services") or [])
        killed_project_services = _terminate_active_services(
            all_proj_services,
            workspace=resolved if folder_exists else None,
        )
        if killed_project_services:
            completed_steps.append("killed_services")
        time.sleep(0.3)

    # 2) Mover carpeta a la papelera ANTES de tocar el registro del proyecto ni los chats
    files_deleted = False
    trashed_all = True
    trashed_any = False
    if req.delete_files and folder_exists:
        # Comprobación atómica no destructiva: si algún archivo o subcarpeta está bloqueado,
        # os.rename falla sin borrar ni mover nada parcial.
        probe_path = resolved.with_name(f".__delprobe_{secrets.token_hex(4)}_{resolved.name}")
        try:
            os.rename(resolved, probe_path)
            os.rename(probe_path, resolved)
        except OSError as lock_err:
            # Si quedó renombrada por algún error intermedio, restaurarla
            if probe_path.exists() and not resolved.exists():
                try:
                    os.rename(probe_path, resolved)
                except Exception:
                    pass
            raise HTTPException(
                status_code=409,
                detail=(
                    f"No se pudo borrar la carpeta '{resolved}' porque está bloqueada o en uso ({lock_err}). "
                    f"Operación cancelada sin modificar el registro del proyecto ni sus conversaciones "
                    f"(completed_steps={completed_steps})."
                ),
            )

        ok_rm, was_tr, err_rm = _move_to_recycle_bin(resolved, allow_permanent_fallback=True)
        if not ok_rm:
            raise HTTPException(
                status_code=500,
                detail=(
                    f"No se pudo mover la carpeta '{resolved}' a la papelera: {err_rm}. "
                    f"El registro del proyecto y las conversaciones no fueron modificados "
                    f"(completed_steps={completed_steps})."
                ),
            )
        files_deleted = True
        trashed_any = trashed_any or was_tr
        trashed_all = trashed_all and was_tr
        completed_steps.append("deleted_files")

    # 3) Quitar de la barra Projects de Antigravity (.gemini/config/projects/<uuid>.json)
    removed_configs: List[str] = []
    for cfg_item in matching_configs:
        pf: Path = cfg_item["config_file"]
        if pf.exists():
            ok_rm, was_tr, err_rm = _move_to_recycle_bin(pf, allow_permanent_fallback=True)
            if not ok_rm:
                raise HTTPException(
                    status_code=500,
                    detail=(
                        f"No se pudo quitar el registro del proyecto '{proj_name}': {err_rm} "
                        f"(completed_steps={completed_steps})."
                    ),
                )
            removed_configs.append(cfg_item["project_id"])
            trashed_any = trashed_any or was_tr
            trashed_all = trashed_all and was_tr
    if removed_configs:
        completed_steps.append("removed_project_configs")

    # 4) Borrar conversaciones asociadas al final, solo tras confirmar pasos previos
    deleted_convs: List[Dict[str, Any]] = []
    if req.delete_conversations:
        for acid in associated_cids:
            try:
                res_c = _delete_conversation_internal(
                    cid=acid,
                    caller_conversation_id=caller_cid,
                    force=bool(req.force),
                    allow_missing_workspace_in_sandbox=True,
                )
                deleted_convs.append(res_c["deleted"])
                if res_c.get("trashed"):
                    trashed_any = True
            except HTTPException:
                raise
            except Exception:
                continue
        if deleted_convs:
            completed_steps.append("deleted_conversations")

    trashed_flag = bool(trashed_any and trashed_all) if (removed_configs or files_deleted) else bool(trashed_any)
    deleted_summary = {
        "project": proj_name,
        "path": str(resolved),
        "removed_project_configs": removed_configs,
        "deleted_files": files_deleted,
        "files_removed": file_count if files_deleted else 0,
        "deleted_conversations_count": len(deleted_convs),
        "deleted_conversations": [c["conversation_id"] for c in deleted_convs],
    }
    if killed_project_services:
        deleted_summary["killed_services"] = killed_project_services
    _log_deletion(
        action="delete_project",
        target=str(resolved),
        details=deleted_summary,
        trashed=trashed_flag,
        caller_conversation_id=caller_cid,
    )
    trashed_note = (
        "El registro del proyecto y/o la carpeta fueron enviados a la papelera de reciclaje de Windows (recuperables)."
        if trashed_flag
        else "Los elementos se eliminaron sin pasar por la papelera de reciclaje de Windows."
    )
    return {
        "ok": True,
        "dry_run": False,
        "trashed": trashed_flag,
        "trashed_note": trashed_note,
        "deleted": deleted_summary,
    }


@app.post("/api/cleanup/orphans")
def cleanup_orphans(req: CleanupOrphansReq, _: None = Depends(verify_token)):
    caller_cid = (req.caller_conversation_id or "").strip()
    prot_cids, prot_pids = _get_protected_ids(caller_cid)
    roots = get_allowed_roots()

    # 1) Proyectos huérfanos dentro de workspace_roots (JSON registrado pero carpeta inexistente)
    sandbox_regs = _scan_registered_projects(only_in_sandbox=True)
    valid_pids = {r["project_id"] for r in sandbox_regs if r["folder_exists"]}
    orphan_projects = [
        r for r in sandbox_regs
        if (not r["folder_exists"]) and (r["project_id"] not in prot_pids)
    ]

    # 2) Chats huérfanos dentro de workspace_roots (workspace borrado o project_id inexistente)
    orphan_conversations: List[Dict[str, Any]] = []
    for c in _read_all_conversation_index():
        cid = c["id"]
        if cid in prot_cids:
            continue
        ws = c.get("workspace") or ""
        if not ws:
            continue
        try:
            ws_rp = Path(ws).resolve()
        except Exception:
            continue
        if not any(_is_within_root(ws_rp, r) for r in roots):
            continue
        ws_exists = ws_rp.exists() and ws_rp.is_dir()
        pid = c.get("project_id") or ""
        pid_missing = bool(pid and pid != "outside-of-project" and pid not in valid_pids and not (PROJECTS_CONFIG_DIR / f"{pid}.json").exists())
        is_ghost, is_empty = _is_ghost_or_empty_chat(cid, str(c.get("title") or ""))
        if not ws_exists or pid_missing or is_ghost:
            u = compute_unified_task_state(cid)
            live_t = [t for t in (u.get("tasks") or []) if not t.get("stale")]
            if u.get("busy") or int(u.get("services_running") or 0) > 0 or live_t or _is_gateway_host_conversation(u):
                continue
            reason = "missing_folder" if not ws_exists else ("missing_project_config" if pid_missing else "ghost_empty_chat")
            orphan_conversations.append({
                "id": cid,
                "title": u.get("title") or c.get("title") or cid[:8],
                "workspace": ws,
                "reason": reason,
                "ghost": bool(is_ghost),
                "empty": bool(is_empty),
            })

    if req.dry_run:
        return {
            "ok": True,
            "dry_run": True,
            "orphan_projects_count": len(orphan_projects),
            "orphan_projects": [
                {"project_id": r["project_id"], "name": r["name"], "path": r["path"]}
                for r in orphan_projects
            ],
            "orphan_conversations_count": len(orphan_conversations),
            "orphan_conversations": orphan_conversations[:30],
        }

    if req.confirm is not True:
        raise HTTPException(
            status_code=400,
            detail="Confirmación obligatoria: pasa confirm=true junto con dry_run=false para limpiar huérfanos.",
        )

    removed_projs: List[Dict[str, Any]] = []
    removed_convs: List[Dict[str, Any]] = []
    trashed_any = False

    if req.delete_orphan_projects:
        for r in orphan_projects:
            pf: Path = r["config_file"]
            if pf.exists():
                ok_rm, was_tr, _ = _move_to_recycle_bin(pf, allow_permanent_fallback=True)
                if ok_rm:
                    trashed_any = trashed_any or was_tr
                    removed_projs.append({"project_id": r["project_id"], "name": r["name"], "path": r["path"]})

    if req.delete_orphan_conversations:
        for oc in orphan_conversations:
            try:
                res_c = _delete_conversation_internal(
                    cid=oc["id"],
                    caller_conversation_id=caller_cid,
                    force=False,
                )
                trashed_any = trashed_any or bool(res_c.get("trashed"))
                removed_convs.append(res_c["deleted"])
            except Exception:
                continue

    summary = {
        "removed_projects_count": len(removed_projs),
        "removed_projects": removed_projs,
        "removed_conversations_count": len(removed_convs),
        "removed_conversations": [c["conversation_id"] for c in removed_convs],
    }
    _log_deletion(
        action="cleanup_orphans",
        target="workspace_roots",
        details=summary,
        trashed=trashed_any,
        caller_conversation_id=caller_cid,
    )
    return {
        "ok": True,
        "dry_run": False,
        "trashed": trashed_any,
        "deleted": summary,
    }


from mcp_bridge import create_mcp_router

app.include_router(
    create_mcp_router(
        load_config_fn=load_config,
        list_projects_fn=list_projects,
        list_conversations_fn=list_conversations,
        create_conversation_fn=create_conversation,
        get_messages_fn=get_conversation_messages,
        send_message_fn=send_message,
        list_files_fn=list_files,
        health_fn=get_server_health,
        stop_task_fn=stop_conversation,
        create_conv_req_cls=CreateConversationReq,
        send_msg_req_cls=SendMessageReq,
        create_project_fn=create_project,
        create_project_req_cls=CreateProjectReq,
        ensure_allowed_path_fn=ensure_path_in_sandbox,
        search_conversations_fn=search_conversations,
        get_task_status_fn=get_task_status,
        list_models_fn=list_models,
        get_usage_fn=get_usage,
        unified_state_fn=compute_unified_task_state,
        delete_conversation_fn=delete_conversation,
        delete_conv_req_cls=DeleteConversationReq,
        delete_project_fn=delete_project,
        delete_project_req_cls=DeleteProjectReq,
        cleanup_orphans_fn=cleanup_orphans,
        cleanup_orphans_req_cls=CleanupOrphansReq,
        fast_conv_meta_fn=_fast_conversation_meta,
    )
)


def main() -> None:
    parser = argparse.ArgumentParser(description="Antigravity MCP Gateway")
    parser.add_argument("--config", default=None, help="Ruta a config.json")
    parser.add_argument("--data-dir", default=None, help="Directorio de datos y logs")
    parser.add_argument("--daemon-dir", default=None, help="Directorio daemon de Antigravity (hub_*.json)")
    parser.add_argument("--port", type=int, default=None, help="Puerto HTTP local (override de config.json)")
    parser.add_argument("--host", default=None, help="Host local (siempre restringido a 127.0.0.1)")
    args = parser.parse_args()

    _apply_runtime_paths(
        data_dir=args.data_dir,
        config_path=args.config,
        daemon_dir=args.daemon_dir,
    )

    # Modo headless (--noconsole .exe): evitar fallos si stdout/stderr son None
    if sys.stdout is None or sys.stderr is None:
        null_log = open(LOGS_DIR / "console.log", "a", encoding="utf-8", buffering=1)
        if sys.stdout is None:
            sys.stdout = null_log
        if sys.stderr is None:
            sys.stderr = null_log

    try:
        BASE_DIR.mkdir(parents=True, exist_ok=True)
        with open(BASE_DIR / "gateway.pid", "w", encoding="utf-8") as pf:
            pf.write(str(os.getpid()))
    except Exception:
        pass

    # Cargar configuración y asegurar carpetas base de proyectos
    cfg = load_config()
    _get_valid_auth_token()  # Validar que el secreto esté configurado antes de abrir el puerto
    for root in get_allowed_roots():
        try:
            root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:
            _logger.warning("[startup] No se pudo crear workspace_root %s: %s", root, exc)

    try:
        fixed_count = _normalize_all_sandbox_projects()
        if fixed_count:
            _logger.info("[startup] Normalizados %d proyectos con folderUri corregido", fixed_count)
    except Exception as _norm_err:
        _logger.warning("[startup] Aviso al normalizar proyectos: %s", _norm_err)

    # Iniciar monitor de reconexión automática de Antigravity (espera pacientemente si aún no está abierto)
    start_hub_monitor()

    host = str(args.host or cfg.get("host") or "127.0.0.1").strip()
    if host != "127.0.0.1":
        host = "127.0.0.1"
    port = int(args.port if args.port is not None else cfg.get("port", 18900))
    _logger.info("[startup] Antigravity MCP Gateway v%s escuchando en http://%s:%d (data_dir=%s)", app.version, host, port, BASE_DIR)
    uvicorn.run(
        app,
        host=host,
        port=port,
        log_config=None,
    )


if __name__ == "__main__":
    main()
