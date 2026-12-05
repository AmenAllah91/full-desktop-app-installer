"""Diffusion locale d'un pointage sans coupler l'affichage à la sauvegarde."""
import logging

logger = logging.getLogger(__name__)


def diffuser_pointage(payload, gym_branch_id, machine_id, envoyer_ws, enregistrer_http):
    """Envoie aux deux destinations même si l'une d'elles échoue."""
    try:
        envoyer_ws(payload, gym_branch_id)
    except Exception:
        logger.exception("Diffusion WebSocket du pointage impossible")
    try:
        return bool(enregistrer_http(payload, machine_id))
    except Exception:
        logger.exception("Enregistrement local du pointage impossible")
        return False
