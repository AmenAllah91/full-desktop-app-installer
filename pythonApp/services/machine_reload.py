"""Enregistre les moniteurs manquants sans arrêter les machines déjà suivies."""


def reload_new_machines(machines, manager, watchdog, tenant, branch_id, make_thread):
    added = 0
    for machine in machines:
        if watchdog.is_registered(machine.id):
            continue
        context = manager.register(machine, tenant, branch_id)
        watchdog.register(machine.id, lambda m=machine, ctx=context: make_thread(m, ctx))
        added += 1
    return added
