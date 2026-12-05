import unittest
import importlib
import json
import sys
import types
import weakref
from datetime import datetime
from unittest.mock import Mock, patch

from services.http_client import send_pointage, _event_datetime
from services.pointage_dispatch import diffuser_pointage
from services.zkem_errors import zkem_last_error


class PointageLocalTest(unittest.TestCase):
    def test_date_pointage_a_un_fuseau_et_conserve_lheure_affichee(self):
        date = datetime.fromisoformat(_event_datetime("2026-11-21 10:15:00"))
        self.assertEqual(date.strftime("%Y-%m-%d %H:%M:%S"), "2026-11-21 10:15:00")
        self.assertIsNotNone(date.utcoffset())
        self.assertEqual(_event_datetime("inconnu"), "inconnu")

    def test_codes_derreur_zkem_selon_les_variantes_du_sdk(self):
        class Direct:
            def GetLastError(self, argument): return 42
        class SansArgument:
            def GetLastError(self): return 17
        class ParReference:
            def GetLastError(self, argument):
                if isinstance(argument, int): raise TypeError("référence attendue")
                argument.value = 9
        self.assertEqual(zkem_last_error(Direct()), 42)
        self.assertEqual(zkem_last_error(SansArgument()), 17)
        self.assertEqual(zkem_last_error(ParReference()), 9)

    def test_le_recepteur_zkem_reste_vivant_jusqua_la_fin_du_monitor(self):
        refs = []
        class Handler:
            pass
        class Device:
            def Connect_Net(self, ip, port): return True
            def RegEvent(self, numero, mask):
                if mask:
                    self.handler_present = refs[0]() is not None
                return True
            def Disconnect(self): pass
        appareil = Device()
        def with_events(_base, _classe):
            handler = Handler()
            refs.append(weakref.ref(handler))
            return handler
        win32com = types.ModuleType("win32com"); win32com.__path__ = []
        win32com.client = types.ModuleType("win32com.client")
        win32com.client.gencache = types.SimpleNamespace(EnsureDispatch=lambda _name: appareil)
        win32com.client.WithEvents = with_events
        pythoncom = types.ModuleType("pythoncom")
        pythoncom.CoInitialize = lambda: None
        pythoncom.CoUninitialize = lambda: None
        pywintypes = types.ModuleType("pywintypes")
        pywintypes.com_error = type("ComError", (Exception,), {})
        machine_monitor = types.ModuleType("services.MachineMonitor"); machine_monitor.make_rt_json = Mock()
        websocket_module = types.ModuleType("services.websocket")
        websocket_module.send_pointage = Mock(); websocket_module.send_machine_status = Mock()
        device_manager = types.ModuleType("services.DeviceMAnager")
        device_manager.DeviceManager = types.SimpleNamespace(get=Mock(return_value=None))
        stubs = {"pythoncom": pythoncom, "win32com": win32com, "win32com.client": win32com.client,
                 "pywintypes": pywintypes, "services.MachineMonitor": machine_monitor,
                 "services.websocket": websocket_module, "services.DeviceMAnager": device_manager}
        with patch.dict(sys.modules, stubs):
            sys.modules.pop("services.MonitorZkem", None)
            try:
                module = importlib.import_module("services.MonitorZkem")
                machine = types.SimpleNamespace(id=17, comKey=None)
                with patch.object(module, "tcp_reachable", return_value=True), self.assertLogs(level="WARNING"):
                    module.monitor_zkem(machine, "127.0.0.1", 4370, stop_evt=types.SimpleNamespace(is_set=lambda: True))
                self.assertTrue(appareil.handler_present)
            finally:
                sys.modules.pop("services.MonitorZkem", None)

    def test_evenement_zkem_est_envoye_au_backend_et_a_la_salle_reelle(self):
        machine_monitor = types.ModuleType("services.MachineMonitor")
        machine_monitor.make_rt_json = lambda **data: json.dumps(data)
        websocket_module = types.ModuleType("services.websocket")
        websocket_module.send_pointage = Mock()
        websocket_module.send_machine_status = Mock()
        win32com = types.ModuleType("win32com")
        win32com.__path__ = []
        win32com.client = types.ModuleType("win32com.client")
        pywintypes = types.ModuleType("pywintypes")
        pywintypes.com_error = type("ComError", (Exception,), {})
        device_manager = types.ModuleType("services.DeviceMAnager")
        device_manager.DeviceManager = types.SimpleNamespace(get=Mock(return_value=None))
        stubs = {"pythoncom": types.ModuleType("pythoncom"), "win32com": win32com,
                 "win32com.client": win32com.client, "pywintypes": pywintypes,
                 "services.MachineMonitor": machine_monitor, "services.websocket": websocket_module,
                 "services.DeviceMAnager": device_manager}
        with patch.dict(sys.modules, stubs):
            sys.modules.pop("services.MonitorZkem", None)
            try:
                module = importlib.import_module("services.MonitorZkem")
                machine = types.SimpleNamespace(id=17, porte_type="ENTREE")
                evenement = module.ZkemEvents(machine, "127.0.0.1", "local", "3")
                evenement.last_event_time = 0
                with patch.object(module, "send_pointage_http", return_value=True) as http:
                    evenement.OnAttTransactionEx("42", 0, 0, 0, 2026, 11, 21, 10, 0, 0, 0)
                self.assertEqual(websocket_module.send_pointage.call_args.args[1], "3")
                self.assertEqual(http.call_args.args[1], 17)
                self.assertGreater(evenement.last_event_time, 0)
            finally:
                sys.modules.pop("services.MonitorZkem", None)

    def test_diffuse_a_la_bonne_salle_et_sauvegarde_meme_si_le_websocket_echoue(self):
        websocket = Mock(side_effect=RuntimeError("indisponible"))
        http = Mock(return_value=True)
        pointage = {"pin": 42, "is_access_valid": False}
        with self.assertLogs("services.pointage_dispatch", level="ERROR"):
            ok = diffuser_pointage(pointage, "3", 17, websocket, http)
        self.assertTrue(ok)
        websocket.assert_called_once_with(pointage, "3")
        http.assert_called_once_with(pointage, 17)

    def test_enregistre_un_motif_reconnu_sans_inventer_de_motif(self):
        response = Mock()
        with patch("services.http_client._session.post", return_value=response) as post:
            self.assertTrue(send_pointage({"pin": 42, "is_access_valid": False,
                                          "deny_reason": " hors_creneau "}, 17))
            self.assertEqual(post.call_args.kwargs["json"]["remarques"], "HORS_CRENEAU")
            self.assertEqual(post.call_args.kwargs["timeout"], (2, 5))
            self.assertTrue(send_pointage({"pin": 42, "is_access_valid": True,
                                          "deny_reason": "HORS_CRENEAU"}, 17))
            self.assertEqual(post.call_args.kwargs["json"]["remarques"], "")
            self.assertTrue(send_pointage({"pin": 42, "is_access_valid": False,
                                          "deny_reason": "inconnu"}, 17))
            self.assertEqual(post.call_args.kwargs["json"]["remarques"], "")


if __name__ == "__main__":
    unittest.main()
