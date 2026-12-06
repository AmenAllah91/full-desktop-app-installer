import json
import socket
from datetime import datetime
import pythoncom, win32com.client, logging, time

from domain import AccessMachine
from services.MachineMonitor import make_rt_json
from services.websocket import send_pointage, send_machine_status
from services.http_client import send_pointage as send_pointage_http
from services.pointage_dispatch import diffuser_pointage
from services.common import zk_sdk_lock, tcp_reachable
from services.zkem_errors import zkem_last_error


# ------------------------------------------------------------------ #
# Helper : détection robuste d'un comKey valide
# ------------------------------------------------------------------ #
def has_comkey(value) -> bool:
    if value is None:
        return False
    if isinstance(value, str):
        value = value.strip()
        return value not in ("", "0")
    try:
        return int(value) != 0
    except (TypeError, ValueError):
        return False


# ------------------------------------------------------------------ #
# 1) Classe réceptrice d'événements COM
# ------------------------------------------------------------------ #
class ZkemEvents:
    def __init__(self, m: AccessMachine, ip: str, tenant: str, gym_branch_id: str):
        self.ip = ip
        self.m = m
        self.tenant = tenant
        self.gym_branch_id = gym_branch_id
        # Ici tu peux créer le producer Kafka UNE SEULE FOIS pour l'instance
        from os import getenv
        self.last_event_time = time.time()

    def OnAttTransactionEx(self, enroll, is_invalid,
                           state, verify,
                           Y, M, D, h, m, s, workcode):
        self.last_event_time = time.time()
        ts = datetime(Y, M, D, h, m, s).strftime("%Y-%m-%d %H:%M:%S")
        # AttState représente entrée/sortie, IsInvalid représente le refus.
        refused = bool(is_invalid)
        payload = make_rt_json(
            machine_id = self.m.id,
            ip = self.ip,
            mtype = "STANDALONE_NEW_FIRMWARE",
            pin = int(enroll),
            state_code=int(refused),
            dt = ts,
            door_id = 1,
            card_no = None,
            gym_branch_id = self.gym_branch_id,
            porte_type=self.m.porte_type or ""
        )
        pointage = json.loads(payload)
        if refused:
            pointage["deny_reason"] = "REFUS_POINTEUSE"
        diffuser_pointage(pointage, self.gym_branch_id, self.m.id,
                           send_pointage, send_pointage_http)

        try:
            from services.DeviceMAnager import DeviceManager
            ctx = DeviceManager.get(self.m.id)
            if ctx:
                ctx.adapter.event_count += 1
                ctx.adapter.last_seen = time.time()
        except Exception:
            pass


# ------------------------------------------------------------------ #
# 2) Thread de surveillance temps-réel — version sans conflit
# ------------------------------------------------------------------ #
def monitor_zkem(machine: AccessMachine, ip: str, port: int,
                 machine_number: int = 1, stop_evt=None,
                 tenant: str = "empire", gym_branch_id: str = "0"):
    while _monitor_zkem_session(machine, ip, port, machine_number, stop_evt, tenant, gym_branch_id):
        if stop_evt is not None and stop_evt.is_set():
            break


def _monitor_zkem_session(machine: AccessMachine, ip: str, port: int,
                          machine_number: int, stop_evt, tenant: str, gym_branch_id: str) -> bool:
    pythoncom.CoInitialize()
    base = None
    events_instance = None
    registered = False
    reconnect = False
    monitor_error = ""
    from services.DeviceMAnager import DeviceManager
    ctx = None
    try:
        ctx = DeviceManager.get(machine.id)
        if ctx:
            ctx.zkem_restart_requested = False

        # Machine éteinte : on sort tout de suite, sans jamais prendre le verrou
        # SDK. Le watchdog relancera ce thread avec un backoff croissant, et le
        # reste du parc continue de fonctionner normalement pendant ce temps.
        if not tcp_reachable(ip, port):
            monitor_error = "Machine injoignable (TCP)"
            logging.warning("ZKEM %s:%s injoignable (TCP)", ip, port)
            return False

        class Events(ZkemEvents):
            def __init__(self):
                super().__init__(machine, ip, tenant, gym_branch_id)

        # Toute la mise en place touche le SDK : elle doit être sérialisée avec
        # les opérations venant des threads Flask, sous peine de violation
        # d'accès dans la DLL (voir zk_sdk_lock).
        with zk_sdk_lock:
            generation = ctx.adapter.command_session_generation if ctx else 0
            try:
                base = win32com.client.gencache.EnsureDispatch("zkemkeeper.ZKEM")
            except Exception as ex:
                logging.error(
                    "❌ gencache.EnsureDispatch a échoué pour zkemkeeper.ZKEM (%s) — "
                    "les événements temps réel ne seront pas détectés. Essayez de "
                    "vider le cache gencache (%%TEMP%%/gen_py) puis relancez.", ex
                )
                base = win32com.client.Dispatch("zkemkeeper.ZKEM")

            com_key = getattr(machine, "comKey", None)
            if has_comkey(com_key):
                try:
                    base.SetCommPassword(int(com_key))
                    logging.info("ComKey appliqué pour %s", ip)
                except Exception as ex:
                    logging.warning("⚠️ SetCommPassword impossible pour %s : %s", ip, ex)
            else:
                logging.info("Aucun comKey défini pour %s, on ne l'applique pas.", ip)

            connected = base.Connect_Net(ip, port)
            if not connected:
                err = zkem_last_error(base)
                monitor_error = f"Connect_Net : code SDK {err}"
                logging.error("ZKEM connect KO %s:%s err=%s", ip, port, err)
                return False

            # Garder le récepteur COM en vie pendant toute la session.
            events_instance = win32com.client.WithEvents(base, Events)

            EVENT_MASK = 0xFFFF
            registered = bool(base.RegEvent(machine_number, EVENT_MASK))
            if not registered:
                monitor_error = f"RegEvent : code SDK {zkem_last_error(base)}"
                logging.error("%s (%s)", monitor_error, ip)
                return False

        logging.info("RTLog ZKEM connecté %s:%s", ip, port)
        if ctx:
            now = time.time()
            adapter = ctx.adapter
            if getattr(adapter, "offline_since", None):
                adapter.reconnect_count = getattr(adapter, "reconnect_count", 0) + 1
            adapter.monitor_connected = True
            adapter.monitor_error = ""
            adapter.last_seen = now
            adapter.online_since = now
            adapter.offline_since = None
            send_machine_status(machine, adapter)

        last_tcp_check = last_renewal = time.monotonic()
        while stop_evt is None or not stop_evt.is_set():
            if ctx:
                command_finished = generation != ctx.adapter.command_session_generation
                if command_finished or ctx.zkem_restart_requested:
                    reconnect = True
                    if command_finished:
                        logging.info("Réabonnement RTLog ZKEM après une commande (%s)", ip)
                    break
            now = time.monotonic()
            if now - last_tcp_check >= 10:
                last_tcp_check = now
                if not tcp_reachable(ip, port, timeout=2):
                    monitor_error = "Machine injoignable (TCP)"
                    break

            if now - last_renewal >= 300:
                last_renewal = now
                with zk_sdk_lock:
                    renewed = base.RegEvent(machine_number, EVENT_MASK)
                    if not renewed:
                        monitor_error = f"Renouvellement RegEvent : code SDK {zkem_last_error(base)}"
                if not renewed:
                    break
                if ctx:
                    ctx.adapter.last_seen = time.time()

            pythoncom.PumpWaitingMessages()
            time.sleep(0.05)
    except Exception as exc:
        monitor_error = str(exc)
        logging.exception("Échec du moniteur ZKEM %s", ip)
    finally:
        if base is not None:
            with zk_sdk_lock:
                if registered:
                    try:
                        base.RegEvent(machine_number, 0)
                    except Exception:
                        pass
                if events_instance is not None:
                    try:
                        events_instance.close()
                    except Exception:
                        logging.exception("Libération du récepteur COM ZKEM impossible (%s)", ip)
                try:
                    base.Disconnect()
                except Exception:
                    pass
                events_instance = None
                base = None
        pythoncom.CoUninitialize()
        if ctx and not reconnect:
            adapter = ctx.adapter
            adapter.monitor_connected = False
            adapter.monitor_error = monitor_error
            if not getattr(adapter, "offline_since", None):
                adapter.offline_since = time.time()
            send_machine_status(machine, adapter)
        if not reconnect:
            logging.warning("🔌 RTLog ZKEM déconnecté %s", ip)
    return reconnect
