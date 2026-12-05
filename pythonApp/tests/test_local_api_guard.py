import unittest
from flask import Flask
from services.local_api_guard import install_local_command_guard


class LocalApiGuardTest(unittest.TestCase):
    def setUp(self):
        app = Flask(__name__)
        install_local_command_guard(app)
        app.add_url_rule("/door/open", "door", lambda: "ok", methods=["POST"])
        app.add_url_rule("/tasks/access", "access", lambda: "ok", methods=["POST"])
        app.add_url_rule("/fingerprint/actions", "fingerprint", lambda: "ok", methods=["POST"])
        self.client = app.test_client()

    def test_autorise_le_front_local_et_le_backend_sans_origine(self):
        self.assertEqual(self.client.post("/door/open", json={}, headers={"Origin": "http://localhost:4200"}).status_code, 200)
        self.assertEqual(self.client.post("/tasks/access", json={}).status_code, 200)

    def test_refuse_les_origines_externes_et_les_formulaires(self):
        self.assertEqual(self.client.post("/door/open", json={}, headers={"Origin": "https://example.com"}).status_code, 403)
        self.assertEqual(self.client.post("/tasks/access", data="{}", content_type="text/plain").status_code, 415)
        self.assertEqual(self.client.post("/fingerprint/actions", json={}, headers={"Origin": "https://example.com"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
