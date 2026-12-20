"""Opt-in test. Creates a synthetic account, project and PDF in cadence-dev."""
import io
import secrets
import time
import httpx
from reportlab.pdfgen import canvas

URL = "http://127.0.0.1:5180"


def check():
    with httpx.Client(base_url=URL, trust_env=False, timeout=135) as client:
        import re
        page = client.get("/").raise_for_status()
        bundle = re.search(r'src="(/assets/[^"]+\.js)"', page.text)
        assert bundle and "javascript" in client.get(bundle[1]).headers["content-type"]
        assert client.get("/api/me").status_code == 401
        assert client.post("/auth/token").status_code == 403
        client.headers.update({"Origin": URL, "X-Cadence-CSRF": "1"})
        name = "smoke" + secrets.token_hex(6)
        credentials = dict(username=name, password=secrets.token_urlsafe(24))
        client.post("/auth/create/user", json=dict(**credentials, first_name="Test",
                    last_name="User", email=name+"@example.org")).raise_for_status()
        login = client.post("/auth/token", data=credentials)
        login.raise_for_status()
        assert "httponly" in login.headers["set-cookie"].lower()
        assert "access_token" not in login.text and "refresh_token" not in login.text
        team = client.get("/api/me").raise_for_status().json()["teams"][0]["key"]
        print("PASS session and CSRF")
        project = client.post(f"/api/teams/{team}/projects", json={"name":"Payments"}).raise_for_status().json()
        base = f"/api/projects/{project['id']}"
        out = io.BytesIO()
        pdf = canvas.Canvas(out)
        fact = "For duplicate payments the service must return HTTP 409."
        pdf.drawString(72, 720, fact)
        pdf.save()
        doc = client.post(base+"/documents?filename=payments.pdf", content=out.getvalue(),
                          headers={"Content-Type":"application/pdf"}).raise_for_status().json()
        query = {"query": "What is the required HTTP code for duplicate payments?"}
        for _ in range(40):
            hits = client.post(base+"/knowledge-search", json=query).raise_for_status().json()
            if hits["mode"] == "hybrid" and hits["hits"] and hits["hits"][0]["source_id"] == doc["id"]:
                break
            time.sleep(2)
        else:
            raise AssertionError("PDF hybrid index not ready")
        print("PASS PDF search")
        answer = client.post(base+"/knowledge-answer", json=query).raise_for_status().json()
        print(answer["retrieval_mode"], answer["status"])
        assert answer["retrieval_mode"] == "hybrid" and answer["status"] == "answered"
        assert answer["sources"][0]["page"] == 1 and answer["sources"][0]["source_id"] == doc["id"]
        statement = answer["statements"][0]
        assert "409" in statement["text"] and statement["citations"][0]["quote"] in fact
        client.post("/auth/logout").raise_for_status()
        assert client.get("/api/me").status_code == 401
        print("PASS citation and logout")


if __name__ == "__main__":
    check()
