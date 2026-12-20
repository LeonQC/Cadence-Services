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



h=signup()
me=h.get('/api/me').json()
team=me["teams"][0]["key"]
path="/api/teams/"+team
i=h.post(path+"/issues",json=dict(title="Orchid rollout",description="Use warehouse Maple")).raise_for_status().json()
url="/api/issues/"+i["identifier"]
p=h.post(path+"/projects",json=dict(name="Delivery")).raise_for_status().json()["id"]
base=f"/api/projects/{p}"
for ext in ["docx","xlsx"]:
    data=base64.b64decode(os.environ[ext])
    doc=h.post(base+"/documents?filename=demo."+ext,content=data).raise_for_status().json()
    assert h.get(base+"/documents/"+doc["id"]+"/file").content==data
    h.post(url+"/comments/files",data={"body":"Blue delivery uses rail"},files={"files":("report."+ext,data)}).raise_for_status()
print("PASS project and comment uploads, original byte downloads")
for _ in range(40):
    docs=h.get(base+"/documents").raise_for_status().json()["documents"]
    if all(d["status"]=="ready" for d in docs): break
    if any(d["status"]=="failed" for d in docs): raise AssertionError(docs)
    time.sleep(2)
else:raise AssertionError("parser timeout")
time.sleep(5)
for query,ext in [('orchid','docx'),('cobalt','xlsx')]:
    r=h.post(base+"/knowledge-search",json=dict(query=query)).raise_for_status().json()
    print("project",query,r["mode"],[x["title"] for x in r["hits"]])
    assert r["mode"]=="hybrid" and any(x["title"].endswith(ext) for x in r["hits"])
other=signup()
ws=other.get('/api/me').json()['workspace']['id']
assert other.post("/api/agent/chat",json=dict(kind="document",ref=doc["id"],workspace_id=ws,question="cobalt")).status_code==404
assert other.get(url+"/comments").status_code==404
print('PASS isolation')
for kind,query,word in [('issue','What is the cobalt quantity?','7342'),('workspace','Which weekday is the orchid shipment scheduled for?','Friday')]:
    out=h.post('/api/agent/chat',json=dict(kind=kind,ref=i["identifier"],workspace_id=me["workspace"]["id"],question=query)).raise_for_status().json()
    print(kind,out["answer"][:105],[(r["label"],r.get("kind")) for r in out["references"]][:6])
    assert any(r.get("kind")=="attachment" and word in r.get("excerpt","") for r in out["references"])
    assert any(r.get("kind")=="comment" for r in out["references"])
    assert any(r.get("kind")=="issue" for r in out["references"])
