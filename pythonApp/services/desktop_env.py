"""Lecture des configurations desktop anciennes, sans modifier le fichier utilisateur."""

from dotenv import load_dotenv


def load_desktop_env(path):
    """Accepte les fichiers UTF-8 et les anciens fichiers Windows occidentaux."""
    try:
        return load_dotenv(dotenv_path=path, encoding="utf-8-sig")
    except UnicodeDecodeError:
        return load_dotenv(dotenv_path=path, encoding="cp1252")
