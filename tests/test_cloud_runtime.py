"""Launch each worker import in a fresh interpreter without app credentials."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path.cwd()))
from init_identity import ensure_keys


class CloudRuntime(unittest.TestCase):
    def run_code(self, code, **values):
        env = dict(CADENCE_CONTAINER="1", CADENCE_EXTERNAL_MIGRATIONS="1",
                   CADENCE_RETRIEVAL_SPLIT="1", TODOAPP_DATABASE_URL="sqlite://", **values)
        for key in ("PATH", "SYSTEMROOT", "TEMP", "TMP"):
            if key in os.environ:
                env[key] = os.environ[key]
        subprocess.run([sys.executable, "-B", "-c", code], check=True, env=env, timeout=30)

    def test_workers_do_not_require_identity(self):
        for module in ("document_worker", "comment_indexer", "retrieval_worker"):
            with self.subTest(module=module):
                self.run_code(f"import sys, {module}; assert 'routers.auth' not in sys.modules")

    def test_injected_keys(self):
        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            ensure_keys(root)
            self.run_code("""
from fastapi.testclient import TestClient
from auth_service import app
from database import engine
from sqlalchemy import inspect
assert inspect(engine).get_table_names() == []
with TestClient(app) as h:
    r = h.get('/.well-known/jwks.json')
    assert r.status_code == 200 and r.json()['keys'][0]['kid']
    assert 'PRIVATE KEY' not in r.text
    assert h.get('/internal/profile').status_code == 401
""", CADENCE_DB_ROLE="auth", CADENCE_BFF_ENABLED="1", SECRET_KEY="a"*40,
                CADENCE_PROFILE_KEY="b"*40, CADENCE_INTERNAL_KEY="c"*40,
                CADENCE_JWKS_JSON=(root/"jwks.json").read_text(),
                CADENCE_SIGNING_PEM=(root/"signing.pem").read_text())


if __name__ == "__main__":
    unittest.main()
