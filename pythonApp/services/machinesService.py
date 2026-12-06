# service.py
import logging
import os
import time

import requests

from domain import AccessMachine

logger = logging.getLogger(__name__)


class AccessMachineService:
    def __init__(self, base_url=None, timeout=5):
        self.base_url = base_url or os.getenv("API_BASE_URL", "http://localhost:8081/public")
        self.session = requests.Session()
        self.timeout = timeout

    def wait_for_access_machines(self, gym_branch_id, tenant, stop_event, startup_timeout=40):
        """Attend l'API locale pendant le démarrage des services desktop."""
        deadline = time.monotonic() + startup_timeout
        delay = 1
        while not stop_event.is_set():
            try:
                return self.get_access_machines(gym_branch_id, tenant)
            except requests.exceptions.SSLError:
                raise
            except (requests.exceptions.ConnectionError, requests.exceptions.Timeout) as exc:
                error = exc
                detail = type(exc).__name__
            except requests.exceptions.HTTPError as exc:
                if exc.response is None or exc.response.status_code not in {502, 503, 504}:
                    raise
                error = exc
                detail = f"HTTP {exc.response.status_code}"

            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise RuntimeError(f"API des machines indisponible sur {self.base_url} ({detail})") from error

            logger.warning("En attente de Spring Boot sur %s (%s)", self.base_url, detail)
            if stop_event.wait(min(delay, remaining)):
                break
            delay = min(delay * 2, 5)

        raise RuntimeError("Démarrage du pont interrompu")

    def get_access_machines(self, gym_branch_id: str , tenant: str) -> list[AccessMachine]:
        url = f"{self.base_url}/am/gb/{gym_branch_id}/{tenant}"
        resp = self.session.get(url, timeout=self.timeout)
        resp.raise_for_status()
        data = resp.json()  # liste de dicts

        # mapping vers vos dataclasses
        machines = []
        for item in data:
            machines.append(AccessMachine(
                id=item.get("id"),
                alias=item.get("alias"),
                addresseip=item.get("addresseip"),
                port=item.get("port"),
                statut=item.get("statut"),
                type=item.get("type"),
                door1=item.get("door1"),
                door2=item.get("door2"),
                door3=item.get("door3"),
                door4=item.get("door4"),
                porte_type=item.get("porte_type"),
                comKey=item.get("comKey") or 0
            ))
        return machines
