"""File SQLite existante du pont : reprise des commandes sans perte ni désordre par machine."""
import json
import sqlite3

BACKOFF_SECONDS = (5, 30, 120, 300, 900)


def _machine_id(raw):
    try:
        value = json.loads(raw).get("machineId")
        return None if value is None else str(value)
    except (ValueError, TypeError, AttributeError):
        return None


def initialize(path):
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute("""CREATE TABLE IF NOT EXISTS task_queue (
            id INTEGER PRIMARY KEY AUTOINCREMENT, task_data TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'PENDING', created_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP)""")
        columns = {row[1] for row in conn.execute("PRAGMA table_info(task_queue)")}
        if "attempts" not in columns:
            conn.execute("ALTER TABLE task_queue ADD COLUMN attempts INTEGER NOT NULL DEFAULT 0")
        if "next_attempt_at" not in columns:
            conn.execute("ALTER TABLE task_queue ADD COLUMN next_attempt_at TIMESTAMP")
        if "machine_id" not in columns:
            conn.execute("ALTER TABLE task_queue ADD COLUMN machine_id TEXT")
        rows = conn.execute("SELECT id, task_data FROM task_queue WHERE machine_id IS NULL").fetchall()
        for task_id, raw in rows:
            machine = _machine_id(raw)
            if machine is not None:
                conn.execute("UPDATE task_queue SET machine_id = ? WHERE id = ?", (machine, task_id))
        conn.execute("CREATE INDEX IF NOT EXISTS idx_task_machine_order ON task_queue(machine_id, id, status)")


def enqueue(path, task):
    raw = json.dumps(task)
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute("INSERT INTO task_queue (task_data, status, machine_id) VALUES (?, 'PENDING', ?)",
                     (raw, _machine_id(raw)))


def next_task(path):
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute("UPDATE task_queue SET status = 'PENDING' WHERE status = 'WAITING_MACHINE' "
                     "AND (next_attempt_at IS NULL OR next_attempt_at <= datetime('now'))")
        return conn.execute("""
            SELECT current.id, current.task_data FROM task_queue current
            WHERE current.status = 'PENDING' AND (current.machine_id IS NULL OR NOT EXISTS (
              SELECT 1 FROM task_queue previous WHERE previous.machine_id = current.machine_id
                AND previous.id < current.id AND previous.status IN ('PENDING', 'WAITING_MACHINE', 'FAILED_INVALID')
            )) ORDER BY current.id LIMIT 1
        """).fetchone()


def defer(path, task_id):
    with sqlite3.connect(path, timeout=10) as conn:
        row = conn.execute("SELECT attempts FROM task_queue WHERE id = ?", (task_id,)).fetchone()
        if row is None:
            return None
        attempts = row[0] + 1
        delay = BACKOFF_SECONDS[min(attempts - 1, len(BACKOFF_SECONDS) - 1)]
        conn.execute("UPDATE task_queue SET status = 'WAITING_MACHINE', attempts = ?, "
                     "next_attempt_at = datetime('now', ?) WHERE id = ?",
                     (attempts, "+%d seconds" % delay, task_id))
        return attempts, delay


def fail_unsupported(path, task_id):
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute("UPDATE task_queue SET status = 'FAILED_UNSUPPORTED', "
                     "next_attempt_at = NULL WHERE id = ?", (task_id,))


def fail_invalid(path, task_id):
    with sqlite3.connect(path, timeout=10) as conn:
        conn.execute("UPDATE task_queue SET status = 'FAILED_INVALID' WHERE id = ?", (task_id,))
