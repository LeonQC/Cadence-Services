"""Exercise ALB liveness without a Redis or database connection."""
import os
import secrets
import sys
from pathlib import Path
import unittest
from unittest.mock import patch

from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path.cwd()))


class BffHealth(unittest.TestCase):
    def test_health_precedes_proxy(self):
        with patch.dict(os.environ, CADENCE_SESSION_KEY=Fernet.generate_key().decode(),
                        CADENCE_INTERNAL_KEY=secrets.token_hex(32), CADENCE_METRICS="0"):
            import web_bff
            with TestClient(web_bff.app) as client:
                response = client.get("/health/live")
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {"status": "ok"})
                self.assertNotIn("set-cookie", response.headers)
                self.assertEqual(client.get("/internal/profile").status_code, 404)
                self.assertEqual(client.post("/api/example").status_code, 403)


if __name__ == "__main__":
    unittest.main()
