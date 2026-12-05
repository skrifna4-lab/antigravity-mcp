#!/usr/bin/env python3
"""
Smoke test rápido para Antigravity MCP.
Comprueba salud (/healthz), rechazo sin secreto (401), inicialización JSON-RPC
y listado completo de herramientas MCP. Solo usa librería estándar de Python.
"""
import argparse
import json
import sys
import urllib.error
import urllib.request
from pathlib import Path

EXPECTED_TOOLS = {
    "list_projects",
    "list_conversations",
    "list_models",
    "get_usage",
    "create_project",
    "create_and_send_task",
    "send_message",
    "get_task_status",
    "get_task_result",
    "stop_task",
    "delete_conversation",
    "delete_project",
    "cleanup_orphans",
    "list_files",
    "read_file_snippet",
    "search_in_files",
    "check_server_health",
}

HEADERS = {
    "Content-Type": "application/json",
    "User-Agent": "Antigravity-MCP-SmokeTest/1.0",
}


def http_json(url: str, payload=None, method: str = "GET", timeout: float = 10.0):
    data = json.dumps(payload).encode("utf-8") if payload is not None else None
    req = urllib.request.Request(url, data=data, headers=HEADERS, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return resp.status, json.loads(raw) if raw.strip() else {}
    except urllib.error.HTTPError as he:
        raw = he.read().decode("utf-8", errors="replace")
        try:
            body = json.loads(raw)
        except Exception:
            body = raw
        return he.code, body


def main() -> int:
    parser = argparse.ArgumentParser(description="Smoke test for Antigravity MCP")
    parser.add_argument("--url", default="", help="Base URL, e.g. http://127.0.0.1:18900 or https://mcp.example.com")
    parser.add_argument("--token", default="", help="Secret auth_token")
    parser.add_argument("--config", default="", help="Path to local config.json (reads port & auth_token)")
    args = parser.parse_args()

    base_url = args.url.strip().rstrip("/")
    token = args.token.strip()

    if args.config:
        cfg = json.loads(Path(args.config).read_text(encoding="utf-8"))
        if not base_url:
            host = cfg.get("host", "127.0.0.1")
            port = int(cfg.get("port", 18900))
            base_url = f"http://{host}:{port}"
        if not token:
            token = str(cfg.get("auth_token") or "").strip()

    if not base_url:
        base_url = "http://127.0.0.1:18900"
    if not token:
        print("[FAIL] Debes indicar --token <secreto> o --config <ruta/config.json>")
        return 1

    failures = 0

    # 1. /healthz
    try:
        code, body = http_json(f"{base_url}/healthz")
        if code == 200 and body.get("ok") is True:
            print(f"[PASS] GET /healthz -> 200 (version={body.get('version')}, antigravity_connected={body.get('antigravity_connected')}, hubs={body.get('active_hub_count')})")
        else:
            print(f"[FAIL] GET /healthz -> {code}: {body}")
            failures += 1
    except Exception as exc:
        print(f"[FAIL] No se pudo conectar a {base_url}/healthz: {exc}")
        return 1

    # 2. Rechazo sin secreto (401)
    code, body = http_json(f"{base_url}/mcp", payload={"jsonrpc": "2.0", "id": 1, "method": "ping"}, method="POST")
    if code == 401:
        print("[PASS] POST /mcp (sin secreto) -> 401 Unauthorized")
    else:
        print(f"[FAIL] POST /mcp (sin secreto) devolvió {code} en lugar de 401: {body}")
        failures += 1

    # 3. Rechazo con secreto inválido (401)
    code, body = http_json(f"{base_url}/mcp/invalid-secret-test", payload={"jsonrpc": "2.0", "id": 1, "method": "ping"}, method="POST")
    if code == 401:
        print("[PASS] POST /mcp/<invalido> -> 401 Unauthorized")
    else:
        print(f"[FAIL] POST /mcp/<invalido> devolvió {code} en lugar de 401: {body}")
        failures += 1

    # 4. JSON-RPC initialize con secreto válido
    mcp_url = f"{base_url}/mcp/{token}"
    code, body = http_json(
        mcp_url,
        payload={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-03-26",
                "capabilities": {},
                "clientInfo": {"name": "smoke-test", "version": "1.0"},
            },
        },
        method="POST",
    )
    if code == 200 and "result" in body and body["result"].get("serverInfo"):
        sinfo = body["result"]["serverInfo"]
        print(f"[PASS] initialize -> {sinfo.get('name')} v{sinfo.get('version')}")
    else:
        print(f"[FAIL] initialize -> {code}: {body}")
        failures += 1

    # 5. tools/list
    code, body = http_json(
        mcp_url,
        payload={"jsonrpc": "2.0", "id": 2, "method": "tools/list", "params": {}},
        method="POST",
    )
    tools = [t.get("name") for t in ((body.get("result") or {}).get("tools") or [])] if isinstance(body, dict) else []
    missing = sorted(EXPECTED_TOOLS - set(tools))
    if code == 200 and not missing:
        print(f"[PASS] tools/list -> {len(tools)} herramientas disponibles: {', '.join(tools)}")
    else:
        print(f"[FAIL] tools/list -> code={code}, encontradas={len(tools)}, faltantes={missing}")
        failures += 1

    # 6. check_server_health (informativo: no falla si Antigravity aún no arrancó)
    code, body = http_json(
        mcp_url,
        payload={"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "check_server_health", "arguments": {}}},
        method="POST",
    )
    if code == 200 and isinstance(body, dict) and "result" in body:
        raw_txt = (body["result"].get("content") or [{}])[0].get("text", "")
        print(f"[PASS] check_server_health -> {raw_txt[:180]}")
    else:
        print(f"[FAIL] check_server_health -> {code}: {body}")
        failures += 1

    if failures == 0:
        print("\n[OK] Todas las verificaciones del smoke test pasaron.")
        return 0
    print(f"\n[ERROR] Fallaron {failures} verificaciones.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
