import unittest
from types import SimpleNamespace

from services.adms_server import ADMSServer


class AdmsDispatchTest(unittest.TestCase):
    def test_chaque_pointage_va_au_callback_de_sa_machine(self):
        server = ADMSServer()
        old_adapters, old_ips = server._adapters, server._ip_adapters
        old_callbacks, old_callback = server._attendance_callbacks, server.on_attendance
        try:
            first, second = SimpleNamespace(), SimpleNamespace()
            server._adapters = {'A': first, 'B': second}
            server._ip_adapters = {'ip1': first, 'ip2': second}
            server._attendance_callbacks = {}
            events = []
            server.register_attendance_callback(first, lambda sn, record: events.append((1, record['pin'])))
            server.register_attendance_callback(second, lambda sn, record: events.append((2, record['pin'])))
            server._handle_attendance('A', '10\t2026-11-21 08:00:00\t0')
            server._handle_attendance('B', '20\t2026-11-21 08:01:00\t0')
            server._handle_attendance('inconnu', '30\t2026-11-21 08:02:00\t0')
            self.assertEqual(events, [(1, '10'), (2, '20')])
        finally:
            server._adapters, server._ip_adapters = old_adapters, old_ips
            server._attendance_callbacks, server.on_attendance = old_callbacks, old_callback


if __name__ == '__main__':
    unittest.main()
