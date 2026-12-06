# services/MachineMonitor.py
import ctypes
import json
import logging
import socket
import time
from ctypes import c_char_p, c_int, c_void_p, create_string_buffer
from datetime import datetime
from os import getenv
from typing import Optional

from domain.DoorType import DoorType
from services.DeviceMAnager import DeviceContext
from services.addAndAuthorizeUser import connect_to_device
from services.websocket import send_pointage, send_machine_status_from_ctx
from services.common import throttle_event
from services.http_client import send_pointage as send_pointage_http
from services.pointage_dispatch import diffuser_pointage

PLCOMPRO_URL = getenv("PLCOMPRO_URL")
if not PLCOMPRO_URL:
    raise RuntimeError("PLCOMPRO_URL non défini dans l'environnement")

pl = ctypes.CDLL(PLCOMPRO_URL)
pl.Connect.argtypes = [c_char_p]
pl.Connect.restype = c_void_p
pl.Disconnect.argtypes = [c_void_p]
pl.GetRTLog.argtypes = [c_void_p, c_char_p, c_int]
pl.GetRTLog.restype = c_int

ACCESS_GRANTED = {0}


def _connect_c3(ctx: DeviceContext, replace_session: bool = False) -> bool:
    with ctx.lock:
        if ctx.handle and not replace_session:
            return True
        if ctx.handle:
            try:
                pl.Disconnect(ctx.handle)
            finally:
                ctx.set_handle(None)
        handle = connect_to_device(
            ctx.machine.addresseip, str(ctx.machine.port), max_attempts=1,
            com_key=getattr(ctx.machine, "comKey", None),
        )
        if not handle:
            return False
        ctx.set_handle(handle)
        now = time.time()
        ctx.adapter.connected = True
        ctx.adapter.last_seen = now
        ctx.adapter.online_since = now
        ctx.adapter.offline_since = None
        ctx.adapter.last_error = ""
        if replace_session:
            ctx.adapter.reconnect_count = getattr(ctx.adapter, "reconnect_count", 0) + 1
        return True


def attempt_c3_reconnection(ctx: DeviceContext, max_retries: int = 3) -> bool:
    for attempt in range(max_retries):
        try:
            if _connect_c3(ctx, replace_session=attempt == 0):
                send_machine_status_from_ctx(ctx)
                return True
        except Exception:
            logging.exception("Échec de reconnexion C3 %s", ctx.machine.addresseip)
        if attempt + 1 < max_retries:
            time.sleep(5)
    return False


def is_event(line: str) -> bool:
    f = line.strip().split(",")
    if len(f) < 7:
        return False

    try:
        pin = int(f[1])
        card_no = f[2]
        event_type = int(f[4])
    except (ValueError, IndexError):
        return False

    if event_type == 255:
        return False

    if pin == 0 and card_no == "0" and event_type == 0:
        return False

    return True


def monitor_machine(ctx: DeviceContext, stop_evt):
    ip, port = ctx.machine.addresseip, str(ctx.machine.port)
    BUF_SZ = 4096
    buf = create_string_buffer(BUF_SZ)
    BRANCH_ID = str(ctx.gymBranchId)

    def _clean_exit(connected: bool = False, error: str = ""):
        """Nettoie le handle et broadcast le status final avant de sortir."""
        with ctx.lock:
            if ctx.handle:
                try:
                    pl.Disconnect(ctx.handle)
                except Exception:
                    pass
                ctx.set_handle(None)
        ctx.adapter.connected = connected
        ctx.adapter.offline_since = time.time()
        if error:
            ctx.adapter.last_error = error
        send_machine_status_from_ctx(ctx)

    while not stop_evt.is_set():
        try:
            with ctx.lock:
                if not _connect_c3(ctx):
                    _clean_exit(error="Connexion C3 indisponible")
                    return
                ret = pl.GetRTLog(ctx.handle, buf, BUF_SZ)
            if ret >= 0:
                ctx.adapter.last_seen = time.time()
            if ret > 0:
                raw = buf.value.decode(errors="replace")
                for line in raw.splitlines():
                    if not is_event(line):
                        continue
                    try:
                        pin, dt, state, door_id, card_no = parse_c3_line(line)
                    except ValueError:
                        logging.warning("Trame de pointage C3 invalide sur %s", ip)
                        continue

                    if door_id == 1:
                        porte = DoorType.ENTREE if ctx.machine.door1 == 1 else DoorType.SORTIE
                    elif door_id == 2:
                        porte = DoorType.ENTREE if ctx.machine.door2 == 1 else DoorType.SORTIE
                    elif door_id == 3:
                        porte = DoorType.ENTREE if ctx.machine.door3 == 1 else DoorType.SORTIE
                    elif door_id == 4:
                        porte = DoorType.ENTREE if ctx.machine.door4 == 1 else DoorType.SORTIE
                    else:
                        porte = DoorType.ENTREE

                    payload = make_rt_json(
                        machine_id=ctx.machine.id,
                        ip=ip,
                        mtype="C3",
                        pin=pin,
                        state_code=state,
                        dt=dt.strftime("%Y-%m-%d %H:%M:%S"),
                        door_id=door_id,
                        card_no=card_no,
                        gym_branch_id=BRANCH_ID,
                        porte_type=porte.value,
                    )

                    payload_dict = json.loads(payload)
                    diffuser_pointage(payload_dict, BRANCH_ID, ctx.machine.id,
                                       send_pointage, send_pointage_http)

                    ctx.adapter.event_count += 1
                    logging.debug("Pointage C3 transmis pour la machine %s", ctx.machine.id)

            elif ret == 0:
                stop_evt.wait(2.0 if throttle_event.is_set() else 0.2)
            elif ret == -2:
                if not attempt_c3_reconnection(ctx, max_retries=2):
                    _clean_exit(error="Session C3 expirée, reconnexion impossible")
                    return
            else:
                logging.warning(f"GetRTLog returned error {ret} for {ip}")
                _clean_exit(connected=False, error=f"GetRTLog error: {ret}")
                return

        except Exception as exc:
            logging.error("RT %s: %s", ctx.machine.alias, exc, exc_info=True)
            _clean_exit(connected=False, error=str(exc))
            return

    _clean_exit(connected=False)
    logging.warning("🔌 RT C3 arrêté %s", ip)


def make_rt_json(
    *,
    machine_id: int,
    ip: str,
    mtype: str,
    pin: int,
    state_code: int,
    dt: str,
    door_id: int,
    card_no: Optional[str],
    gym_branch_id: str,
    porte_type: str,
) -> str:
    payload = {
        "id_machine": machine_id,
        "ip_adress": ip,
        "machine_type": mtype,
        "is_access_valid": state_code in ACCESS_GRANTED,
        "pin": pin,
        "access_date_time": dt,
        "door_id": door_id,
        "gym_branch_id": gym_branch_id,
        "cardNo": card_no or "",
        "porte_type": porte_type,
    }
    return json.dumps(payload, ensure_ascii=False)


def parse_c3_line(raw: str):
    f = raw.strip().split(",")
    if len(f) < 7:
        raise ValueError(f"Trame incomplète: {raw}")
    if f[4] == "255":
        raise ValueError(f"Record de statut porte/alarme, pas un événement temps réel: {raw}")

    try:
        f_time = f[0]
        dt = datetime.strptime(f_time, "%Y-%m-%d %H:%M:%S")
        pin = int(f[1])
        card_no = f[2] if f[2] != "0" else None
        door_id = int(f[3])
        event_type = int(f[4])
        entry_exit_status = int(f[5])
        verification_mode = int(f[6])

        return pin, dt, event_type, door_id, card_no
    except (ValueError, IndexError) as e:
        raise ValueError(f"Erreur de parsing: {raw} - {e}")
