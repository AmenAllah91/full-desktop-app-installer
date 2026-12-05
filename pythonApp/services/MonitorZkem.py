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
        payload = make_rt_json(
            machine_id = self.m.id,
            ip = self.ip,
            mtype = "STANDALONE_NEW_FIRMWARE",
            pin = int(enroll),
            state_code = int(state),
            dt = ts,
            door_id = 1,
            card_no = None,
            gym_branch_id = self.gym_branch_id,
            porte_type=self.m.porte_type or ""
        )
        diffuser_pointage(json.loads(payload), self.gym_branch_id, self.m.id,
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
    pythoncom.CoInitialize()
    base = None
    try:
        # Machine éteinte : on sort tout de suite, sans jamais prendre le verrou
        # SDK. Le watchdog relancera ce thread avec un backoff croissant, et le
        # reste du parc continue de fonctionner normalement pendant ce temps.
        if not tcp_reachable(ip, port):
            logging.warning("⚠️ ZKEM %s:%s injoignable (TCP), thread non démarré", ip, port)
            return

        # Toute la mise en place touche le SDK : elle doit être sérialisée avec
        # les opérations venant des threads Flask, sous peine de violation
        # d'accès dans la DLL (voir zk_sdk_lock).
        with zk_sdk_lock:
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

        if not connected:
            logging.error("ZKEM connect KO %s:%s err=%s", ip, port, err)
            return

        def _build_event_class(m, ip_addr, tenant, gym_branch_id):
            class _Events(ZkemEvents):
                def __init__(self):
                    super().__init__(m, ip_addr, tenant, gym_branch_id)
            return _Events

        EventCls = _build_event_class(machine, ip, tenant, gym_branch_id)
        # WithEvents crée le récepteur COM : le conserver pendant toute la surveillance.
        with zk_sdk_lock:
            events_instance = win32com.client.WithEvents(base, EventCls)

            EVENT_MASK = 0xFFFF
            if not base.RegEvent(machine_number, EVENT_MASK):
                err = zkem_last_error(base)
                logging.error("RegEvent KO %s err=%s", ip, err)
                base.Disconnect()
                return

            logging.info("🟢 RTLog ZKEM connecté %s:%s", ip, port)
        try:
            from services.DeviceMAnager import DeviceManager
            ctx = DeviceManager.get(machine.id)
            if ctx:
                ctx.adapter.connected = True
                ctx.adapter.last_seen = time.time()
                ctx.adapter.online_since = time.time()
                ctx.adapter.offline_since = None
                ctx.adapter.last_error = ""
                send_machine_status(machine, ctx.adapter)
        except Exception:
            pass

        _zk_check_interval = 10
        _zk_last_check = time.time()

        while stop_evt is None or not stop_evt.is_set():
            now = time.time()
            if now - _zk_last_check >= _zk_check_interval:
                _zk_last_check = now
                try:
                    sock = socket.create_connection((ip, port), timeout=2)
                    sock.close()
                except (OSError, socket.timeout):
                    logging.warning("⚠️ ZKEM %s:%s injoignable, arrêt du thread (watchdog relancera)", ip, port)
                    try:
                        from services.DeviceMAnager import DeviceManager
                        ctx = DeviceManager.get(machine.id)
                        if ctx:
                            ctx.adapter.connected = False
                            ctx.adapter.offline_since = time.time()
                            ctx.adapter.last_error = "Machine injoignable (TCP)"
                            send_machine_status(machine, ctx.adapter)
                    except Exception:
                        pass
                    break

            pythoncom.PumpWaitingMessages()
            time.sleep(0.05)
    finally:
        if base is not None:
            with zk_sdk_lock:
                try:
                    base.RegEvent(machine_number, 0)
                except Exception:
                    pass
                try:
                    base.Disconnect()
                except Exception:
                    pass
        pythoncom.CoUninitialize()
        logging.warning("🔌 RTLog ZKEM déconnecté %s", ip)
