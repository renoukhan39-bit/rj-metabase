"""Disposable production-image test. Refuses to run on a provisioned instance."""
import json
import os
import secrets
from urllib.error import HTTPError
from urllib.request import Request, urlopen

app = "http://127.0.0.1:8080/api"
billing = "http://127.0.0.1:8091/api/workspaces/smoke"
auth = {"Authorization": "Bearer " + os.environ["RJ_BILLING_KEY"]}


def request(url, data=None, headers=None, method=None, expected=None):
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urlopen(req, timeout=90) as response:
            assert expected is None, "Expected a quota refusal"
            body = response.read()
            return json.loads(body) if body else None
    except HTTPError as err:
        if expected != err.code:
            raise
        return None


token = request(app + "/session/properties")["setup-token"]
assert token
session = request(app + "/setup", {"token": token, "prefs": {"site_name": "Billing test"},
                                   "user": {"email": "billing@example.org", "first_name": "Test",
                                            "last_name": "Admin", "password": secrets.token_hex(20) + "A1!"}})
headers = {"X-Metabase-Session": session["id"]}
def used():
    return request(billing, headers=auth)["workspace"]["usage"]["dashboards"]


ids = []
for i in range(5):
    assert used() == i, f"Expected {i} customer dashboards, found {used()}"
    ids.append(request(app + "/dashboard", {"name": f"Test {i}"}, headers)["id"])
request(app + "/dashboard", {"name": "Should roll back"}, headers, expected=402)
assert request(billing, headers=auth)["workspace"]["usage"]["dashboards"] == 5
request(app + "/dashboard/" + str(ids[0]), {"archived": True}, headers, method="PUT")
request(app + "/dashboard", {"name": "Replacement"}, headers)
request(billing + "/consume", {"action": "ai_query", "amount": 20}, auth)
request(billing + "/consume", {"action": "ai_query"}, auth, expected=402)

# Exercise the application API and its transactions for the remaining capacity metrics.
for i in range(3):
    request(app + "/user", {"first_name": "Test", "last_name": str(i),
                            "email": f"user{i}@example.org", "password": secrets.token_hex(20) + "A1!"},
            headers, expected=402 if i == 2 else None)
for name in ("customer", "postgres"):
    request(app + "/database", {"name": name, "engine": "postgres",
            "details": {"host": "warehouse", "port": 5432, "dbname": name, "user": "postgres",
                        "password": os.environ["POSTGRES_PASSWORD"]}},
            headers, expected=402 if name == "postgres" else None)
usage = request(billing, headers=auth)["workspace"]["usage"]
assert usage == {"users": 3, "databases": 1, "dashboards": 5, "aiQueriesThisMonth": 20}, usage
