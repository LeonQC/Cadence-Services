"""Read-only local deployment verification."""
import time
import httpx


def verify():
    with httpx.Client(timeout=5, trust_env=False) as client:
        def get(port, path, **kwargs):
            return client.get(f"http://127.0.0.1:{port}"+path, **kwargs).raise_for_status().json()

        for _ in range(24):
            try:
                targets = get(9090, "/api/v1/targets")["data"]["activeTargets"]
                healthy = {t["labels"]["service"] for t in targets if t["health"] == "up"}
                if healthy == {"api", "auth", "bff", "ai"}:
                    dashboard = get(3000, "/api/dashboards/uid/cadence-health")["dashboard"]
                    break
            except httpx.HTTPError:
                pass
            time.sleep(3)
        else:
            raise RuntimeError("Check metrics targets and Grafana provisioning")
        groups = get(9090, "/api/v1/rules")["data"]["groups"]
        assert sum(len(g["rules"]) for g in groups) == 3
        assert len(dashboard["panels"]) == 8
        for panel in dashboard["panels"]:
            result = get(3000, "/api/datasources/proxy/uid/cadence-prom/api/v1/query",
                         params={"query":panel["targets"][0]["expr"]})
            assert result["status"] == "success"
            if panel["id"] == 1:
                assert len(result["data"]["result"]) == 4
        assert client.get("http://127.0.0.1:5180/").status_code == 200
        assert client.get("http://127.0.0.1:5180/api/me").status_code == 401
        print("PASS four scrapes, three alerts, eight Grafana queries, web and auth")


if __name__ == "__main__":
    verify()
