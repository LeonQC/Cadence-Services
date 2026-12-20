"""Resume the existing Cadence Docker Desktop stack with local inference."""
import os
from pathlib import Path
import subprocess
import sys
import time

import httpx


def main():
    os.chdir(Path(__file__).resolve().parent)
    compose = ["docker", "compose"]
    subprocess.run([*compose, "config", "--quiet"], check=True)
    subprocess.run(["docker", "start", "cadence-tei-cpu", "cadence-phoenix-local"], check=True)
    subprocess.run([sys.executable, "-B", "start_local_inference.py"], check=True)
    subprocess.run([*compose, "up", "-d", "--no-build", "--pull", "never", "--no-recreate"], check=True)
    pending = {"5180/": 200, "5180/api/me": 401, "8081/health": 200,
               "8092/v1/models": 200, "8093/health": 200, "4000/health/liveliness": 200,
               "6006/healthz": 200}
    deadline = time.monotonic() + 150
    with httpx.Client(timeout=3, trust_env=False) as client:
        while pending and time.monotonic() < deadline:
            for path in list(pending):
                try:
                    if client.get("http://127.0.0.1:" + path).status_code == pending[path]:
                        del pending[path]
                except httpx.HTTPError:
                    pass
            if pending:
                time.sleep(2)
    if pending:
        raise SystemExit("Unavailable endpoints " + ", ".join(pending))
    print("Cadence ready at http://127.0.0.1:5180")


if __name__ == "__main__":
    main()
