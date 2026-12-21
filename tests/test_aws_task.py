"""Offline API task checks. No credentials, network or developer database."""
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

import test_project_access as fixture
import identity_tokens
import document_storage


class TaskChecks(unittest.TestCase):
    def test_cloud_import_does_not_create_tables(self):
        import subprocess
        import sys
        env = dict(os.environ, CADENCE_EXTERNAL_MIGRATIONS="1", CADENCE_DB_ROLE="core",
                   CADENCE_BFF_ENABLED="1", CADENCE_RETRIEVAL_SPLIT="1",
                   TODOAPP_DATABASE_URL="sqlite://", CADENCE_METRICS="0")
        subprocess.run([sys.executable, "-B", "-c", """
import main
from sqlalchemy import inspect
from database import engine
assert not inspect(engine).get_table_names()
main.migrate()
assert {"todos", "users"} <= set(inspect(engine).get_table_names())
"""], env=env, check=True)

    def test_liveness(self):
        with fixture.TestClient(fixture.app) as client:
            response = client.get("/health/live")
            self.assertEqual(response.status_code, 200)
            self.assertEqual(response.json(), {"status": "ok"})

    def test_public_keys(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(identity_tokens, "KEYS", Path(tmp)), patch.dict(os.environ):
            (Path(tmp) / "jwks.json").write_text('{"keys":[{"kid":"local"}]}')
            os.environ.pop("CADENCE_JWKS_JSON", None)
            self.assertEqual(identity_tokens.jwks()["keys"][0]["kid"], "local")
            os.environ["CADENCE_JWKS_JSON"] = '{"keys":[{"kid":"cloud"}]}'
            self.assertEqual(identity_tokens.jwks()["keys"][0]["kid"], "cloud")
            os.environ["CADENCE_JWKS_JSON"] = "invalid"
            with self.assertRaises(json.JSONDecodeError):
                identity_tokens.jwks()

    def test_task_credentials(self):
        with patch.dict(os.environ, {"CADENCE_S3_REGION":"us-east-1"}, clear=True), patch("boto3.client") as sdk:
            document_storage.client.cache_clear()
            self.addCleanup(document_storage.client.cache_clear)
            document_storage.client()
            options = sdk.call_args.kwargs
            self.assertIsNone(options["endpoint_url"])
            self.assertNotIn("aws_access_key_id", options)
            self.assertNotIn("aws_secret_access_key", options)


if __name__ == "__main__":
    unittest.main()
