"""In the isolated Compose BFF, with storage initialized and a running gateway."""
import secrets
import httpx


def browser():
    client = httpx.Client(base_url="http://127.0.0.1:8200", timeout=120,
                          headers={"Origin":"http://127.0.0.1:5180", "X-Cadence-CSRF":"1"})
    name = "agent"+secrets.token_hex(6)
    credentials = dict(username=name, password=secrets.token_urlsafe(24))
    client.post("/auth/create/user", json=dict(**credentials, first_name="Test",
                last_name="Agent", email=name+"@example.org")).raise_for_status()
    client.post("/auth/token", data=credentials).raise_for_status()
    me = client.get("/api/me").raise_for_status().json()
    issue = client.post("/api/teams/"+me["teams"][0]["key"]+"/issues",
                        json={"title":"Delivery", "description":"Delivery code is 8253."}).raise_for_status().json()
    return client, me["workspace"]["id"], issue["identifier"]


a, workspace, ref = browser()
b, other, other_ref = browser()
path = f"/api/issues/{ref}/comments"
comment = a.post(path+"/files", files=[("files",("demo.txt",b"test")),("files",("demo.bin",b"abc"))]).raise_for_status().json()
assert not comment["body"] and len(comment["files"]) == 2
reply = a.post(path+"/files", files={"files":("reply.txt",b"reply")}, data={"parent_id":comment["id"], "body":"Ack"}).raise_for_status().json()
assert reply["parent_id"] == comment["id"]
assert len(a.get(path).json()["comments"]) == 2
link = path+"/files/"+comment["files"][0]["id"]
assert a.get(link).content == b"test"
assert b.get(link).status_code == 404
assert b.post("/api/agent/chat",json=dict(workspace_id=workspace,question="hi")).status_code == 409
assert a.get("/api/agent/references").raise_for_status().json()
print("PASS comments, reply, downloads, workspace isolation")
for kind,q in [("general","What is 2+2? Reply with just the number."), ("issue","What is the delivery code?"),("workspace","List my issues")]:
    result = a.post("/api/agent/chat",json=dict(workspace_id=workspace,kind=kind,ref=ref,question=q)).raise_for_status().json()
    print(kind, result["answer"][:95])
    assert result["answer"] and (kind != "general" or not result["references"])
