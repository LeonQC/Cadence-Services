# Local Cadence monitoring

From Cadence-Services, start the normal cadence-dev stack first. If building on a new machine, build bootstrap and start the app with the metrics image from compose.yaml. The four single-process Python web containers expose 9101 only inside Docker. No public metrics route is needed.

```powershell
docker compose -f compose.monitor.yaml up -d
python -B tests/check_monitor.py
```

Open [Grafana](http://127.0.0.1:3000/d/cadence-health), [targets](http://127.0.0.1:9090/targets) or [alerts](http://127.0.0.1:9090/alerts).
The dashboards use anonymous Viewer access on loopback. Keep these ports private. Anyone on the same host can query metrics. Configuration is provisioned from monitoring/. Prometheus stores samples in a Docker volume with seven-day and 1 GB retention limits.

* The target stat reports successful metrics scraping. Use the separate web and authentication checks for application availability.
* HTTP covers each service hop separately. One browser action can trigger multiple requests. The labels use route templates and status classes. Expect empty rate panels until at least two samples and matching traffic exist.
* AI p95 covers the internal model routes. Use Phoenix for individual traces.
* RustFS panels cover S3-compatible transfers observed by the API for project documents and comment files. Upload a comment attachment and download it again to generate activity. Counts reset on API restart. Worker traffic, integrity verification, disk space and server health are outside this measurement.
* Rules flag failed scrapes, repeated server errors and increases in object errors. A counter's first observation is its baseline, so an initial error may only appear on the operations panel. Rules are local to Prometheus without external notifications.

For an isolated smoke test with cadence-retrieval-test running and its BFF configured for the test origin, execute the following from PowerShell.

```powershell
docker compose -p cadence-retrieval-test cp tests/smoke_retrieval.py bff:/tmp/smoke_retrieval.py
docker compose -p cadence-retrieval-test cp tests/smoke_metrics.py bff:/tmp/smoke_metrics.py
docker compose -p cadence-retrieval-test exec -T bff python /tmp/smoke_metrics.py
```

Before tearing down the main Docker network, use docker compose -f compose.monitor.yaml down to detach Prometheus. This preserves the metrics volume.
