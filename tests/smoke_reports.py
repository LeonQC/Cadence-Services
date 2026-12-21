"""Run only inside the isolated test stack's BFF."""
from datetime import datetime, timezone, timedelta

import os
import secrets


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



def run():
    h = signup()
    t = h.get("/api/me").raise_for_status().json()["teams"][0]
    path = "/api/teams/"+t["key"]
    pid = h.post(path+"/projects", json={"name":"Reports"}).raise_for_status().json()["id"]
    report = path+"/reports/project/"+str(pid)
    assert h.get(report).raise_for_status().json()["total"] == 0
    assert h.post(report+"/focus").raise_for_status().json()["mode"] == "empty"
    cycle = h.get(path+"/cycles/current").raise_for_status().json()["cycle"]
    yesterday = (datetime.now(timezone.utc).date()-timedelta(days=1)).isoformat()
    for state in ["cadence", "done", "canceled"]:
        issue = h.post(path+"/issues", json={"title":"Review deployment "+state}).raise_for_status().json()
        h.patch("/api/issues/"+issue["identifier"], json=dict(project_id=pid, issue_status=state,
                due_date=yesterday, cycle_id=cycle["id"], assignee_id=None)).raise_for_status()
    for url in [report, path+"/reports/cycle/"+str(cycle["id"]), path+"/reports/team/"+str(t["id"])]:
        d = h.get(url).raise_for_status().json()
        assert len(d["created"]) >= 3 and len(d["completed"]) == 1
        assert d["risk"] == "High" and len(d["overdue"]) == 1 and len(d["suggestions"]) >= 1
    other = signup()
    key = other.get("/api/me").raise_for_status().json()["teams"][0]["key"]
    denied = "/api/teams/"+key+"/reports/project/"+str(pid)
    assert other.get(denied).status_code == other.post(denied+"/focus").status_code == 404
    print("PASS scopes, dates, canceled, workload and isolation")
    out = h.post(report+"/focus").raise_for_status().json()
    assert out["identifier"] == d["overdue"][0]["identifier"]
    print("PASS focus", out["mode"], out["action"])


if __name__ == "__main__":
    run()
