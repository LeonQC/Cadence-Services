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
    h=signup()
    me=h.get('/api/me').raise_for_status().json()
    path="/api/teams/"+me["teams"][0]["key"]
    h.post(path+"/issues", json={"title":"trace-canary-7974"}).raise_for_status()
    for route,data in [("/api/agent/chat",dict(question="Reply only with trace-canary-7974",kind="general",workspace_id=me["workspace"]["id"])),
                       (path+"/reports/team/"+str(me["teams"][0]["id"])+"/focus",None)]:
        r=h.post(route,json=data).raise_for_status()
        print(r.headers["x-trace-id"],r.json().get("mode","chat"),flush=True)


if __name__ == "__main__":
    run()
