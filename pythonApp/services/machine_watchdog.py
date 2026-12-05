"""Surveillance des threads de machines sans interpréter l'inactivité comme une panne."""
import logging
import threading
import time

logger = logging.getLogger(__name__)


class MachineWatchdog:
    BASE_DELAY = 5
    MAX_DELAY = 120
    CHECK_INTERVAL = 10

    def __init__(self, stop_event, clock=time.monotonic):
        self._stop_event = stop_event
        self._clock = clock
        self._lock = threading.RLock()
        self._entries = {}
        self._watcher = threading.Thread(target=self._watch_loop, daemon=True, name="MachineWatchdog")

    def register(self, machine_id, factory):
        with self._lock:
            if machine_id in self._entries:
                raise ValueError("Machine déjà enregistrée dans le superviseur")
            thread = factory()
            thread.start()
            self._entries[machine_id] = {"thread": thread, "factory": factory,
                                         "delay": self.BASE_DELAY, "retry_at": 0.0}

    def start(self):
        self._watcher.start()

    def is_registered(self, machine_id):
        with self._lock:
            return machine_id in self._entries

    def _watch_loop(self):
        while not self._stop_event.wait(self.CHECK_INTERVAL):
            try:
                self.check_all()
            except Exception:
                logger.exception("Erreur dans le superviseur des machines")

    def check_all(self):
        with self._lock:
            entries = list(self._entries.items())
        now = self._clock()
        for machine_id, entry in entries:
            if self._stop_event.is_set():
                return
            with self._lock:
                if entry["thread"].is_alive():
                    entry["delay"] = self.BASE_DELAY
                    entry["retry_at"] = 0.0
                    continue
                if now < entry["retry_at"]:
                    continue
                try:
                    thread = entry["factory"]()
                    thread.start()
                except Exception:
                    entry["retry_at"] = now + entry["delay"]
                    entry["delay"] = min(entry["delay"] * 2, self.MAX_DELAY)
                    logger.exception("Relance impossible pour la machine %s", machine_id)
                    continue
                entry["thread"] = thread
                entry["retry_at"] = now + entry["delay"]
                entry["delay"] = min(entry["delay"] * 2, self.MAX_DELAY)
                logger.info("Surveillance relancée pour la machine %s", machine_id)
