import socket
import threading

throttle_event = threading.Event()

# La DLL ZKEM est partagée par le moniteur et les commandes du pont.
zk_sdk_lock = threading.RLock()


def tcp_reachable(ip: str, port, timeout: float = 1.5) -> bool:
    """
    Sonde rapide de joignabilité, à utiliser AVANT d'entrer dans le SDK.

    Une machine éteinte est une situation normale chez les clients. Sans ce
    filtre, Connect_Net part sur ses 3 tentatives avec le timeout interne du
    SDK — des dizaines de secondes — tout en retenant zk_sdk_lock, ce qui gèle
    le pont entier pour une seule machine absente.
    """
    try:
        with socket.create_connection((ip, int(port)), timeout=timeout):
            return True
    except (OSError, ValueError, TypeError):
        return False
