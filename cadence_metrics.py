"""Private Prometheus listener for single-process ASGI containers."""
from contextlib import contextmanager
import os
from time import monotonic

_storage = None


@contextmanager
def storage_time(kind, operation):
    if _storage is None:
        yield
        return
    start = monotonic()
    outcome = "error"
    try:
        yield
        outcome = "ok"
    finally:
        _storage.labels(kind, operation, outcome).observe(monotonic() - start)


class MeasureHTTP:
    def __init__(self, app, latency, requests):
        self.app, self.latency, self.requests = app, latency, requests

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start = monotonic()
        status = 500

        async def capture(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, capture)
        except Exception:
            status = 500
            raise
        finally:
            # Never label metrics with request URLs, parameters or tenant IDs.
            route = getattr(scope.get("route"), "path", "unmatched")
            self.requests.labels(route, str(status // 100) + "xx").inc()
            self.latency.labels(route).observe(monotonic() - start)


def install(app):
    global _storage
    if os.getenv("CADENCE_METRICS") != "1":
        return
    from prometheus_client import Histogram, Counter, start_http_server

    buckets = (.01, .025, .05, .1, .25, .5, 1, 2.5, 5, 10, 20, 45, 90, 125)
    latency = Histogram("cadence_http_seconds", "End-to-end HTTP duration", ["route"], buckets=buckets)
    requests = Counter("cadence_http_requests", "HTTP responses", ["route", "code"])
    _storage = Histogram("cadence_object_seconds", "Object store operations",
                         ["kind", "operation", "outcome"], buckets=buckets)
    app.add_middleware(MeasureHTTP, latency=latency, requests=requests)
    start_http_server(9101, addr="0.0.0.0" if os.getenv("CADENCE_CONTAINER") == "1" else "127.0.0.1")
