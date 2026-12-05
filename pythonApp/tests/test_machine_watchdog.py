import threading
import unittest
from services.machine_watchdog import MachineWatchdog


class FakeThread:
    def __init__(self, alive):
        self.alive = alive
        self.started = False
    def start(self): self.started = True
    def is_alive(self): return self.alive


class MachineWatchdogTest(unittest.TestCase):
    def test_machine_vivante_sans_pointage_n_est_pas_dupliquee(self):
        created = []
        def factory():
            thread = FakeThread(True); created.append(thread); return thread
        watchdog = MachineWatchdog(threading.Event(), clock=lambda: 1000)
        watchdog.register(1, factory)
        watchdog.check_all(); watchdog.check_all()
        self.assertEqual(len(created), 1)

    def test_les_pannes_sont_rejouees_sans_bloquer_les_autres_machines(self):
        now = [0]
        created = {1: [], 2: []}
        def factory(machine):
            def make():
                thread = FakeThread(False); created[machine].append(thread); return thread
            return make
        watchdog = MachineWatchdog(threading.Event(), clock=lambda: now[0])
        watchdog.register(1, factory(1)); watchdog.register(2, factory(2))
        watchdog.check_all()
        self.assertEqual([len(created[1]), len(created[2])], [2, 2])
        watchdog.check_all()
        self.assertEqual([len(created[1]), len(created[2])], [2, 2])
        now[0] = 5
        watchdog.check_all()
        self.assertEqual([len(created[1]), len(created[2])], [3, 3])

    def test_arret_empeche_une_nouvelle_relance(self):
        stop = threading.Event()
        created = []
        def factory():
            thread = FakeThread(False); created.append(thread); return thread
        watchdog = MachineWatchdog(stop, clock=lambda: 0)
        watchdog.register(1, factory)
        stop.set(); watchdog.check_all()
        self.assertEqual(len(created), 1)


if __name__ == "__main__":
    unittest.main()
