"""Disposable production-image test. Refuses to run on a provisioned instance."""
import json
import os
import re
import secrets
from concurrent.futures import ThreadPoolExecutor
from urllib.error import HTTPError
from urllib.request import Request, urlopen

app = "http://127.0.0.1:8080/api"
billing = "http://127.0.0.1:8091/api/workspaces/smoke"
auth = {"Authorization": "Bearer " + os.environ["RJ_BILLING_KEY"]}


def explain_failure(req, err):
    """Keep a failed smoke test actionable without dumping request data or headers."""
    print(f"{req.get_method()} {req.selector} returned HTTP {err.code}", flush=True)
    try:
        error = json.loads(err.read(65536))
    except (ValueError, UnicodeError):
        return
    if isinstance(error, dict):
        for field in ("message", "cause", "type"):
            value = error.get(field)
            if isinstance(value, str):
                line = value.split("\n", 1)[0][:300]
                if not re.search(r"password|token|secret|authorization|session|bearer", line, re.I):
                    print(field, re.sub(r"[A-Za-z0-9_-]{28,}", "[redacted]", line), flush=True)


def request(url, data=None, headers=None, method=None, expected=None, may_refuse=False):
    req = Request(url, data=json.dumps(data).encode() if data is not None else None,
                  headers={"Content-Type": "application/json", **(headers or {})}, method=method)
    try:
        with urlopen(req, timeout=90) as response:
            assert expected is None, f"Expected HTTP {expected} for {req.get_method()} {req.selector}"
            body = response.read()
            return json.loads(body) if body else None
    except HTTPError as err:
        if may_refuse and err.code == 402:
            return None
        if expected != err.code:
            explain_failure(req, err)
            raise
        return None


token = request(app + "/session/properties")["setup-token"]
assert token
session = request(app + "/setup", {"token": token, "prefs": {"site_name": "Billing test"},
                                   "user": {"email": "billing@example.org", "first_name": "Test",
                                            "last_name": "Admin", "password": secrets.token_hex(20) + "A1!"}})
headers = {"X-Metabase-Session": session["id"]}
private = app + "/rj-billing/usage"
request(private, expected=401)
request(private, headers=headers, expected=401)
request(private, headers={"Authorization": "Bearer " + secrets.token_hex(32)}, expected=401)
assert request(private, headers=auth) == {
    "workspaceId": "smoke", "usage": {"users": 1, "databases": 0, "dashboards": 0}}


def used():
    return request(billing, headers=auth)["workspace"]["usage"]["dashboards"]


ids = []
for i in range(5):
    assert used() == i, f"Expected {i} customer dashboards, found {used()}"
    print(f"Creating permitted dashboard {i + 1}/5", flush=True)
    ids.append(request(app + "/dashboard", {"name": f"Test {i}"}, headers)["id"])
request(app + "/dashboard", {"name": "Should roll back"}, headers, expected=402)
request(app + f"/dashboard/{ids[1]}/copy", {"name": "Refused copy"}, headers, expected=402)
assert used() == 5
dashboards = request(app + "/dashboard", headers=headers)
assert not any(d["name"] in {"Should roll back", "Refused copy"} for d in dashboards)
assert set(ids) <= {d["id"] for d in dashboards}
request(app + "/dashboard/" + str(ids[0]), {"archived": True}, headers, method="PUT")
assert used() == 4


def replace(name):
    return request(app + "/dashboard", {"name": name}, headers, may_refuse=True)


with ThreadPoolExecutor(max_workers=2) as pool:
    replacements = list(pool.map(replace, ["Replacement A", "Replacement B"]))
assert sum(bool(item and item.get("id")) for item in replacements) == 1
assert used() == 5
request(app + f"/dashboard/{ids[0]}", {"archived": False}, headers, method="PUT", expected=402)
assert request(app + f"/dashboard/{ids[0]}", headers=headers)["archived"]
assert request(billing + "/check-quota", {"action": "create_dashboard"}, auth, expected=402) is None
request(billing + "/consume", {"action": "ai_query", "amount": 20}, auth)
request(billing + "/consume", {"action": "ai_query"}, auth, expected=402)

# Exercise the application API and its transactions for the remaining capacity metrics.
for i in range(3):
    request(app + "/user", {"first_name": "Test", "last_name": str(i),
                            "email": f"user{i}@example.org", "password": secrets.token_hex(20) + "A1!"},
            headers, expected=402 if i == 2 else None)
emails = {u["email"] for u in request(app + "/user", headers=headers)["data"]}
assert {"user0@example.org", "user1@example.org"} <= emails
assert "user2@example.org" not in emails
for name in ("customer", "postgres"):
    request(app + "/database", {"name": name, "engine": "postgres",
            "details": {"host": "warehouse", "port": 5432, "dbname": name, "user": "postgres",
                        "password": os.environ["POSTGRES_PASSWORD"]}},
            headers, expected=402 if name == "postgres" else None)
names = {d["name"] for d in request(app + "/database", headers=headers)["data"]}
assert "customer" in names and "postgres" not in names
usage = request(billing, headers=auth)["workspace"]["usage"]
assert usage == {"users": 3, "databases": 1, "dashboards": 5, "aiQueriesThisMonth": 20}, usage
print("Verified persisted capacity, refusals, rollback and recovery", usage)

# Save an actual retail pack into the final slot. A second save must roll back
# both the new dashboard and the questions created in the same transaction.
orders = next(table for table in request(app + "/table", headers=headers)
              if table["name"].upper() == "ORDERS" and table["db"]["is_sample"])
preview = request(app + f"/automagic-dashboards/table/{orders['id']}/rule/TransactionTable/RetailSales",
                  headers=headers)
assert any((tile.get("card") or {}).get("name") == "Total sales" for tile in preview["dashcards"])
request(app + f"/dashboard/{ids[-1]}", {"archived": True}, headers, method="PUT")
assert used() == 4
saved = request(app + "/dashboard/save", preview, headers)
assert used() == 5
reopened = request(app + f"/dashboard/{saved['id']}", headers=headers)
total = next(tile["card"] for tile in reopened["dashcards"] if (tile.get("card") or {}).get("name") == "Total sales")
result = request(app + f"/card/{total['id']}/query", {"parameters": [], "ignore_cache": True}, headers)
assert result["status"] == "completed" and result["data"]["rows"][0][0] > 0


def saved_ids():
    return {kind: {row["id"] for row in request(app + "/" + kind, headers=headers)}
            for kind in ("dashboard", "card")}


before = saved_ids()
assert saved["id"] in before["dashboard"]
request(app + "/dashboard/save", preview, headers, expected=402)
assert used() == 5 and saved_ids() == before
print("Verified the last dashboard slot, saved metric and refused pack rollback")

# Only the disposable runner has the prebuilt test images and an isolated Docker host.
if os.getenv("GITHUB_ACTIONS") == "true" and os.getenv("GITHUB_WORKFLOW") == "RJ Billing Tests":
    from postgres_live import verify_postgres
    verify_postgres(request)
