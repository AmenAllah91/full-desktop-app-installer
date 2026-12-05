import json
import os
import sqlite3
import tempfile
import unittest

from services import local_task_queue as queue


class LocalTaskQueueTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = os.path.join(self.tmp.name, "queue.db")

    def rows(self):
        with sqlite3.connect(self.path) as conn:
            return conn.execute("SELECT id, status, machine_id, attempts FROM task_queue ORDER BY id").fetchall()

    def test_migration_conserve_les_commandes_existantes(self):
        with sqlite3.connect(self.path) as conn:
            conn.execute("CREATE TABLE task_queue (id INTEGER PRIMARY KEY AUTOINCREMENT, task_data TEXT NOT NULL, "
                         "status TEXT NOT NULL DEFAULT 'PENDING', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)")
            conn.execute("INSERT INTO task_queue(task_data) VALUES (?)", (json.dumps({"machineId": 17, "operation": "ADD_USER"}),))
        queue.initialize(self.path)
        queue.initialize(self.path)
        self.assertEqual(self.rows(), [(1, "PENDING", "17", 0)])
        self.assertEqual(queue.next_task(self.path)[0], 1)

    def test_une_machine_en_panne_ne_bloque_pas_les_autres_et_garde_son_ordre(self):
        queue.initialize(self.path)
        queue.enqueue(self.path, {"machineId": 1, "operation": "ADD_USER"})
        queue.enqueue(self.path, {"machineId": 1, "operation": "UNAUTHORIZE_USER"})
        queue.enqueue(self.path, {"machineId": 2, "operation": "ADD_USER"})
        self.assertEqual(queue.next_task(self.path)[0], 1)
        self.assertEqual(queue.defer(self.path, 1), (1, 5))
        self.assertEqual(queue.next_task(self.path)[0], 3)
        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM task_queue WHERE id = 3")
        self.assertIsNone(queue.next_task(self.path))
        with sqlite3.connect(self.path) as conn:
            conn.execute("UPDATE task_queue SET next_attempt_at = datetime('now', '-1 second') WHERE id = 1")
        self.assertEqual(queue.next_task(self.path)[0], 1)
        with sqlite3.connect(self.path) as conn:
            conn.execute("DELETE FROM task_queue WHERE id = 1")
        self.assertEqual(queue.next_task(self.path)[0], 2)

    def test_commande_invalide_conservee_et_suivante_meme_machine_bloquee(self):
        queue.initialize(self.path)
        queue.enqueue(self.path, {"machineId": 1, "operation": "inconnue"})
        queue.enqueue(self.path, {"machineId": 1, "operation": "UNAUTHORIZE_USER"})
        queue.enqueue(self.path, {"machineId": 2, "operation": "ADD_USER"})
        queue.fail_invalid(self.path, 1)
        self.assertEqual(self.rows()[0][1], "FAILED_INVALID")
        self.assertEqual(queue.next_task(self.path)[0], 3)

    def test_temporisation_progresse_sans_supprimer_la_commande(self):
        queue.initialize(self.path)
        queue.enqueue(self.path, {"machineId": 1})
        self.assertEqual(queue.defer(self.path, 1), (1, 5))
        self.assertEqual(queue.defer(self.path, 1), (2, 30))
        self.assertEqual(self.rows()[0][1:], ("WAITING_MACHINE", "1", 2))


if __name__ == "__main__":
    unittest.main()
