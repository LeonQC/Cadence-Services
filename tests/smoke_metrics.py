"""Run in the isolated test BFF only."""
import httpx
from smoke_retrieval import signup


def run():
    from contextlib import closing
    with closing(signup()) as h:
        key = h.get("/api/me").raise_for_status().json()["teams"][0]["key"]
        probe = "monitor-canary-8942"
        issue = h.post("/api/teams/"+key+"/issues", json={"title":probe}).raise_for_status().json()
        path = "/api/issues/"+issue["identifier"]+"/comments/files"
        response = h.post(path, files={"files":(probe+".txt", probe.encode(), "text/plain")})
        file = response.raise_for_status().json()["files"][0]
        assert h.get(path+"/"+str(file["id"])).raise_for_status().text == probe
        for service in ("api", "ai", "auth", "bff"):
            data = httpx.get(f"http://{service}:9101/metrics",trust_env=False).raise_for_status().text
            assert "cadence_http_requests" in data
            assert probe not in data and str(file["id"]) not in data and issue["identifier"] not in data
            if service == "api":
                for op in ("get","put"):
                    assert f'cadence_object_seconds_count{{kind="comment",operation="{op}",outcome="ok"}}' in data
    print("PASS four metrics listeners, RustFS upload and download, label privacy")


if __name__ == "__main__":
    run()
