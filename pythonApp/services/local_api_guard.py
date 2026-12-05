"""Protection des commandes HTTP utilisées par l'interface et le backend locaux."""
from flask import abort, request

LOCAL_ORIGINS = frozenset({"http://localhost:4200", "http://127.0.0.1:4200"})
PROTECTED_COMMANDS = frozenset({"/tasks/access", "/door/open"})


def install_local_command_guard(app):
    @app.before_request
    def verifier_commande_locale():
        if request.method not in {"POST", "PUT", "PATCH", "DELETE"}:
            return None
        origin = request.headers.get("Origin")
        if origin and origin not in LOCAL_ORIGINS:
            abort(403)
        if request.method == "POST" and request.path in PROTECTED_COMMANDS and not request.is_json:
            abort(415)
        return None
