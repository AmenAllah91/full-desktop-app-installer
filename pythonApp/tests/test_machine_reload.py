import unittest
from types import SimpleNamespace

from services.machine_reload import reload_new_machines


class MachineReloadTest(unittest.TestCase):
    def test_ajoute_seulement_les_moniteurs_manquants_et_conserve_leur_contexte(self):
        class Manager:
            calls = []
            @classmethod
            def register(cls, machine, tenant, branch):
                cls.calls.append((machine.id, tenant, branch))
                return 'context-' + str(machine.id)

        class Watchdog:
            factories = {1: object()}
            def is_registered(self, machine_id):
                return machine_id in self.factories
            def register(self, machine_id, factory):
                self.factories[machine_id] = factory

        machines = [SimpleNamespace(id=i) for i in (1, 2, 3)]
        watchdog = Watchdog()
        old = watchdog.factories[1]
        make_thread = lambda machine, ctx: (machine.id, ctx)
        self.assertEqual(reload_new_machines(machines, Manager, watchdog, 'tenant', 7, make_thread), 2)
        self.assertIs(watchdog.factories[1], old)
        self.assertEqual(Manager.calls, [(2, 'tenant', 7), (3, 'tenant', 7)])
        self.assertEqual(watchdog.factories[2](), (2, 'context-2'))
        self.assertEqual(watchdog.factories[3](), (3, 'context-3'))
        self.assertEqual(reload_new_machines(machines, Manager, watchdog, 'tenant', 7, make_thread), 0)


if __name__ == '__main__':
    unittest.main()
