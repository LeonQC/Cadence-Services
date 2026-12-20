"""Run in the isolated BFF container with an empty identity-check stack."""
import secrets
import httpx

name = "test" + secrets.token_hex(6)
login = dict(username=name, password=secrets.token_hex(14))
headers = {"Origin": "http://127.0.0.1:5180", "X-Cadence-CSRF": "1"}


def check(response, expected=200):
    assert response.status_code == expected, (response.request.url.path, response.status_code)
    return response


with httpx.Client(base_url="http://127.0.0.1:8200", headers=headers) as client:
    check(client.post("/auth/create/user", json=dict(**login, email=name+"@example.org",
                                                    first_name="Smoke", last_name="Test")))
    check(client.post("/auth/token", data=login))
    assert check(client.get("/api/me")).json()["teams"]
    assert check(client.get("/api/settings/security")).json()["has_password"]
    assert check(client.get("/api/settings/accounts")).json()["has_password"]
    check(client.patch("/api/settings/profile", json={"first_name":"Updated"}))
    assert check(client.get("/api/settings/profile")).json()["name"] == "Updated"
    print("PASS signup, personal workspace, account settings and profile")
    password = secrets.token_hex(16)
    data = dict(new_password=password, confirm_password=password, current_password="wrong")
    check(client.post("/api/settings/security/password", json=data), 422)
    data["current_password"] = login["password"]
    check(client.post("/api/settings/security/password", json=data))
    with httpx.Client(base_url=str(client.base_url), headers=headers) as other:
        check(other.post("/auth/token", data=login))
        check(other.get("/api/me"), 401)
        login["password"] = password
        check(other.post("/auth/token", data=login))
        check(other.get("/api/me"))
        check(client.post("/api/settings/security/sessions"))
        check(other.get("/api/me"), 401)
    check(client.get("/api/me"))
    check(client.delete("/api/settings/accounts/google"), 204)
    check(client.post("/auth/logout"))
    check(client.get("/api/me"), 401)
    print("PASS password, session revocation, disconnect and logout")
