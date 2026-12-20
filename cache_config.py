"""Redis configuration for local Compose and the private ElastiCache endpoint."""
import os
import re
from urllib.parse import quote


def redis_url():
    host = os.getenv("CADENCE_REDIS_HOST")
    password = os.getenv("CADENCE_REDIS_TOKEN")
    if host is None and password is None:
        return os.getenv("REDIS_URL", "redis://localhost:6379/0")
    if not password or not re.fullmatch(r"[A-Za-z0-9.-]+\.cache\.amazonaws\.com", host or ""):
        raise RuntimeError("Expected an ElastiCache primary endpoint and token")
    return (f"rediss://:{quote(password, safe='')}@{host}:6379/0"
            "?ssl_cert_reqs=required&ssl_check_hostname=true")
