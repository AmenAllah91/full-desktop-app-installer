"""Lecture compatible des codes d'erreur exposés par les versions du SDK ZKEM."""
import ctypes


def zkem_last_error(zk):
    try:
        return int(zk.GetLastError(0))
    except Exception:
        pass
    try:
        return int(zk.GetLastError())
    except Exception:
        pass
    try:
        code = ctypes.c_long()
        zk.GetLastError(code)
        return code.value
    except Exception:
        return "?"
