import asyncio
import threading
import time
import logging
import json
from datetime import datetime
from urllib.parse import parse_qs
from typing import Dict, Any, Optional, Set

import websockets
from websockets.server import WebSocketServerProtocol

logger = logging.getLogger(__name__)

_ws_loop = None
_ws_clients: Set[WebSocketServerProtocol] = set()
_ws_server_ready = threading.Event()
_machine_status_snapshot = tuple


def _ws_headers(headers_or_request):
    """Normaliser l'accès aux headers (Request ou Headers selon la version websockets)."""
    if hasattr(headers_or_request, "headers"):
        return headers_or_request.headers
    return headers_or_request


async def _ws_process_request(path, request_headers):
    """Handle CORS preflight for Chrome Private Network Access (CORS-RFC1918)."""
    h = _ws_headers(request_headers)
    upgrade = h.get("Upgrade", "")
    if upgrade.lower() == "websocket":
        return None

    origin = h.get("Origin", "")
    cors_origin = origin if origin else "*"

    response_headers = [
        ("Access-Control-Allow-Origin", cors_origin),
        ("Access-Control-Allow-Private-Network", "true"),
        ("Access-Control-Allow-Methods", "GET, OPTIONS"),
        ("Access-Control-Allow-Headers",
         "Content-Type, Authorization, Sec-WebSocket-Protocol, Sec-WebSocket-Extensions"),
        ("Access-Control-Max-Age", "86400"),
    ]
    return 200, response_headers, b"OK"


async def _ws_process_response(path, request_headers, response_headers):
    """Add CORS + Private Network Access headers to WebSocket upgrade response."""
    h = _ws_headers(request_headers)
    origin = h.get("Origin", "")
    if origin:
        rh = getattr(response_headers, "headers", response_headers)
        rh["Access-Control-Allow-Origin"] = origin
        rh["Access-Control-Allow-Private-Network"] = "true"
        rh["Access-Control-Allow-Credentials"] = "true"
    return response_headers


async def _ws_handler(ws: WebSocketServerProtocol):
    _ws_clients.add(ws)
    authenticated = False
    gym_branch_id = None

    ws_path = getattr(ws, "path", None) or getattr(getattr(ws, "request", None), "path", "")
    query = parse_qs(ws_path.split("?", 1)[1]) if "?" in ws_path else {}
    token_from_url = query.get("access_token", [None])[0]
    if token_from_url:
        logger.info("[WebSocket] Token extrait de l'URL (length=%s)", len(token_from_url))
        authenticated = True

    try:
        async for raw in ws:
            try:
                data = json.loads(raw)
            except json.JSONDecodeError:
                logger.warning("[WebSocket] JSON invalide: %s", raw[:200])
                continue

            action = data.get("action")

            if action == "ping":
                await ws.send('{"type":"pong"}')

            elif action == "authenticate":
                token = data.get("access_token", "")
                logger.info("[WebSocket] Authentification reçue (token length=%s)", len(token))
                authenticated = True
                gym_branch_id = data.get("gymBranchId")
                await ws.send(json.dumps({"action": "authenticated", "status": "ok"}))

            elif action == "subscribe":
                ch = data.get("channel")
                gb = data.get("gymBranchId")
                logger.info("[WebSocket] Subscribe channel=%s gymBranchId=%s", ch, gb)
                if gb:
                    gym_branch_id = gb

                if ch in {"machine_status", "mahcinestatus"}:
                    for status in _machine_status_snapshot():
                        await ws.send(json.dumps({
                            "type": "machine_status_changed", "data": status
                        }, ensure_ascii=False))

            else:
                logger.info("[WebSocket] Message non géré: %s", data)

    except websockets.exceptions.ConnectionClosed:
        pass
    except Exception as e:
        logger.error("[WebSocket] Erreur handler: %s", e)
    finally:
        _ws_clients.discard(ws)
        logger.info("[WebSocket] Client déconnecté (total: %s)", len(_ws_clients))


async def _ws_broadcast(payload: dict):
    clients = tuple(_ws_clients)
    if not clients:
        if payload.get("type") == "pointage":
            logger.info("[WebSocket] Aucun client connecté pour le pointage de la salle %s",
                        payload.get("gymBranchId"))
        return

    msg = json.dumps(payload, ensure_ascii=False)
    results = await asyncio.gather(*(ws.send(msg) for ws in clients), return_exceptions=True)
    delivered = 0
    for ws, result in zip(clients, results):
        if isinstance(result, websockets.exceptions.ConnectionClosed):
            _ws_clients.discard(ws)
        elif isinstance(result, BaseException):
            logger.warning("[WebSocket] Erreur d'envoi au client : %s", result)
        else:
            delivered += 1

    if payload.get("type") == "pointage":
        logger.info("[WebSocket] Pointage salle %s envoyé à %s/%s clients",
                    payload.get("gymBranchId"), delivered, len(clients))


def _ws_thread():
    global _ws_loop
    _ws_loop = asyncio.new_event_loop()
    asyncio.set_event_loop(_ws_loop)

    async def _start():
        server = await websockets.serve(
            _ws_handler,
            "localhost",
            8765,
            process_request=_ws_process_request,
            process_response=_ws_process_response,
            ping_interval=20,
            ping_timeout=20,
        )
        logger.info("[WebSocket] Démarré sur ws://localhost:8765")
        _ws_server_ready.set()
        await server.wait_closed()

    _ws_loop.create_task(_start())
    _ws_loop.run_forever()


def start_ws_server(machine_status_snapshot=tuple):
    global _machine_status_snapshot
    _machine_status_snapshot = machine_status_snapshot
    t = threading.Thread(target=_ws_thread, daemon=True, name="WebSocketThread")
    t.start()

    while _ws_loop is None:
        time.sleep(0.05)

    if not _ws_server_ready.wait(timeout=5):
        logger.warning("[WebSocket] Le serveur ne s'est pas signalé prêt dans les 5s")


def broadcast_ws(payload: dict):
    if _ws_loop:
        asyncio.run_coroutine_threadsafe(_ws_broadcast(payload), _ws_loop)


def send_pointage(pointage_data: Dict[str, Any], gym_branch_id: str):
    payload = {
        "type": "pointage",
        "channel": "pointage",
        "gymBranchId": gym_branch_id,
        "data": pointage_data,
        "timestamp": time.time()
    }
    broadcast_ws(payload)


def send_session(session_data: Dict[str, Any], gym_branch_id: str):
    payload = {
        "type": "session",
        "channel": "session",
        "gymBranchId": gym_branch_id,
        "data": session_data,
        "timestamp": time.time()
    }
    logger.info("[WebSocket] Broadcasting session for gym %s", gym_branch_id)
    broadcast_ws(payload)


def send_fingerprint(fingerprint_data: Dict[str, Any], gym_branch_id: str):
    payload = {
        "type": "fingerprint",
        "channel": "fingerprint",
        "gymBranchId": gym_branch_id,
        "data": fingerprint_data,
        "timestamp": time.time()
    }
    logger.info("[WebSocket] Broadcasting fingerprint for gym %s", gym_branch_id)
    broadcast_ws(payload)


def _ts_value(val) -> Optional[int]:
    """Convert a datetime/string/float to Unix timestamp (int) or None."""
    if val is None:
        return None
    if isinstance(val, datetime):
        return int(val.timestamp())
    if isinstance(val, (int, float)):
        return int(val)
    if isinstance(val, str):
        try:
            return int(datetime.strptime(val, "%Y-%m-%d %H:%M:%S").timestamp())
        except (ValueError, TypeError):
            return None
    return None


C3_SESSION_FRESHNESS = 15


def build_machine_status(machine, adapter, app_version: str = "v1"):
    """Utilise les sessions existantes pour éviter toute connexion de sondage."""
    last_seen = _ts_value(getattr(adapter, "last_seen", None))
    if machine.type == "C3":
        connected = bool(getattr(adapter, "handle", None) and last_seen
                         and time.time() - last_seen < C3_SESSION_FRESHNESS)
    elif app_version == "v2" or machine.type in {"PUSH", "TA_PUSH"}:
        connected = adapter.is_connected()
    else:
        connected = bool(getattr(adapter, "monitor_connected", False))

    return {
        "type": "machine_status_changed",
        "machineId": machine.id,
        "alias": machine.alias,
        "ip": machine.addresseip,
        "port": machine.port,
        "machineType": machine.type,
        "connected": connected,
        "lastError": getattr(adapter, "monitor_error", "") or getattr(adapter, "last_error", ""),
        "lastSeen": last_seen,
        "onlineSince": _ts_value(getattr(adapter, "online_since", None)),
        "offlineSince": _ts_value(getattr(adapter, "offline_since", None)),
        "reconnectCount": getattr(adapter, "reconnect_count", 0),
        "eventCount": getattr(adapter, "event_count", 0),
        "reason": "connected" if connected else "disconnected",
        "timestamp": int(time.time()),
    }


def send_machine_status(machine, adapter, app_version: str = "v1"):
    broadcast_ws({"type": "machine_status_changed",
                  "data": build_machine_status(machine, adapter, app_version)})


def send_machine_status_from_ctx(ctx, app_version: str = "v1"):
    """Convenience: extract machine+adapter from a DeviceContext object."""
    send_machine_status(ctx.machine, ctx.adapter, app_version)


def start_machine_status_broadcast(get_devices_fn, interval: int = 5, stop_event=None):
    """
    Lance un thread qui broadcast l'état de toutes les machines toutes les `interval` secondes.
    `get_devices_fn` doit retourner une liste de tuples (machine, adapter, app_version).
    """
    stopped = stop_event if stop_event is not None else threading.Event()

    def _loop():
        while not stopped.is_set():
            try:
                devices = get_devices_fn()
                for machine, adapter, app_version in devices:
                    send_machine_status(machine, adapter, app_version)
            except Exception as e:
                logger.warning("[Broadcast] Erreur lors du broadcast périodique: %s", e)
            stopped.wait(interval)

    t = threading.Thread(target=_loop, daemon=True, name="MachineStatusBroadcast")
    t.start()
    logger.info("[Broadcast] Thread de statut machines démarré (interval=%ss)", interval)


def get_connected_clients_count() -> int:
    return len(_ws_clients)


def is_server_running() -> bool:
    return _ws_server_ready.is_set() and _ws_loop is not None and not _ws_loop.is_closed()
