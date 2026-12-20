"""Run in cadence-retrieval-test BFF only. Supply a base64 encoded test PDF."""
import base64
import os
import secrets
import time

import httpx


def signup():
    client = httpx.Client(base_url="http://127.0.0.1:8200", timeout=120,
                          headers={"Origin":os.environ["FRONTEND_URL"], "X-Cadence-CSRF":"1"})
    name = "retrieval" + secrets.token_hex(6)
    creds = dict(username=name, password=secrets.token_hex(16))
    client.post("/auth/create/user", json=dict(**creds, email=name+"@example.org",
                first_name="Test", last_name="Search")).raise_for_status()
    client.post("/auth/token", data=creds).raise_for_status()
    return client


def run(pdf):
    h = signup()
    team = h.get("/api/me").raise_for_status().json()["teams"][0]["key"]
    path = "/api/teams/"+team
    def project(name):
        pid = h.post(path+"/projects", json={"name":name}).raise_for_status().json()["id"]
        return f"/api/projects/{pid}", pid

    def search(url, question):
        return h.post(url+"/knowledge-search", json={"query":question}).raise_for_status().json()

    def ready(url, question):
        for _ in range(50):
            result = search(url,question)
            if result["mode"] == "hybrid" and result["hits"]:
                return result
            time.sleep(1)
        raise AssertionError("Timed out waiting for hybrid retrieval")

    first, pid = project("One")
    second, pid2 = project("Two")
    issue = h.post(path+"/issues", json={"title":"Deploy zebra"}).raise_for_status().json()
    url = "/api/issues/"+issue["identifier"]
    h.patch(url,json={"project_id":pid}).raise_for_status()
    assert ready(first,"zebra")["hits"][0]["kind"] == "issue"
    h.patch(url,json={"title":"Deploy otter"}).raise_for_status()
    assert "zebra" not in str(search(first,"zebra"))
    ready(first,"otter")
    h.patch(url,json={"project_id":pid2}).raise_for_status()
    assert not search(first,"otter")["hits"]
    ready(second,"otter")
    h.delete(url).raise_for_status()
    assert not search(second,"otter")["hits"]
    print("PASS issue create, update, move, delete")
    q = "What HTTP code is required for duplicate payments?"
    assert signup().post(first+"/knowledge-search",json={"query":q}).status_code == 404
    assert httpx.get(f"http://api:8000/internal/retrieval/{pid}").status_code == 401
    print("PASS workspace isolation and internal authentication")
    doc = h.post(first+"/documents?filename=payments.pdf", content=pdf,
                 headers={"Content-Type":"application/pdf"}).raise_for_status().json()
    assert ready(first,q)["hits"][0]["source_id"] == doc["id"]
    print("PASS PDF hybrid retrieval")
    result = h.post(first+"/knowledge-answer", json={"query":q}).raise_for_status().json()
    assert result["retrieval_mode"] == "hybrid" and result["sources"][0]["page"] == 1
    assert "409" in result["statements"][0]["text"]
    print("PASS grounded answer with page citation")


if __name__ == "__main__":
    run(base64.b64decode(os.environ["TEST_PDF"]))
