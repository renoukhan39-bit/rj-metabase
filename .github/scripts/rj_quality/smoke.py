"""Exercise a freshly built application through real, disposable HTTP sessions."""

import json
from pathlib import Path
import secrets
import sys
import traceback
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from contracts import verify_contract, verify_dashboard


def request(path, data=None, *, session=None, method=None, expected=200):
    headers = {"Content-Type": "application/json"}
    if session:
        headers["X-Metabase-Session"] = session
    body = None if data is None else json.dumps(data).encode()
    req = Request("http://127.0.0.1:8080/api/" + path, body, headers, method=method)
    try:
        # The jar generates its entire OpenAPI document on the first request.
        with urlopen(req, timeout=180 if path == "docs/openapi.json" else 60) as response:
            if response.status != expected:
                raise AssertionError(f"{path} returned {response.status}, expected {expected}")
            return json.load(response)
    except HTTPError as error:
        if error.code != expected:
            raise AssertionError(f"{path} returned {error.code}, expected {expected}") from None


def main():
    token = request("session/properties").get("setup-token")
    if not token or not __debug__:
        raise SystemExit("Expected a fresh test instance with assertions enabled")
    admin = {
        "first_name": "QA",
        "last_name": "Admin",
        "email": "admin@example.org",
        "password": "Rj1!" + secrets.token_hex(20),
    }
    request("setup", {"token": token, "user": admin, "prefs": {"site_name": "Quality test"}})

    def login(user):
        session = request("session", {"username": user["email"], "password": user["password"]})["id"]
        assert request("user/current", session=session)["email"] == user["email"]
        return session

    owner = login(admin)
    referenced = verify_contract(request("docs/openapi.json", session=owner))
    print(
        "::notice::The production OpenAPI document passed the consumer contract. "
        "Resolved references for " + (", ".join(referenced) or "no required string fields")
    )
    reader = {
        **admin,
        "last_name": "Reader",
        "email": "reader@example.org",
        "password": "Rj1!" + secrets.token_hex(20),
    }
    request("user", reader, session=owner)
    limited = login(reader)
    request("setting/site-name", {"value": "Forbidden"}, session=limited, method="PUT", expected=403)
    # Site name is only visible to users with settings access.
    assert request("session/properties", session=owner)["site-name"] == "Quality test"
    request("dashboard", {}, session=owner, expected=400)
    request("dashboard", {"name": " "}, session=owner, expected=400)
    request("dashboard", {"name": "Invalid", "cache_ttl": -1}, session=owner, expected=400)
    dashboard = request("dashboard", {"name": "QA dashboard"}, session=owner)
    verify_dashboard(dashboard, "QA dashboard")
    path = f"dashboard/{dashboard['id']}"
    verify_dashboard(request(path, session=owner), "QA dashboard", dashboard["id"])
    request(path, {"name": "Saved revision"}, method="PUT", session=owner)
    request(path, expected=401)
    request(path, {"name": "Forbidden"}, method="PUT", expected=401)
    saved = request(path, session=login(admin))
    verify_dashboard(saved, "Saved revision", dashboard["id"])
    sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "services/bi-as-code"))
    from live import verify as verify_bi

    verify_bi(request, login(admin))
    print(
        "Verified two roles, denied settings write, invalid input, dashboard edit, anonymous denial and fresh login readback"
    )


def diagnostic(error):
    """Publish the call site and expected codes. Never print bodies or tokens."""
    frames = traceback.extract_tb(error.__traceback__)
    sites = [
        f"{f.name} line {f.lineno}"
        for f in frames
        if f.filename.endswith(("contracts.py", "smoke.py", "live.py", "schema_gate.py"))
    ]
    reason = type(error).__name__
    if isinstance(error, (ValueError, AssertionError)) and frames:
        # Only these exceptions have messages made entirely from our own constants and HTTP codes.
        origin = frames[-1]
        if origin.filename.endswith("contracts.py") and origin.name in (
            "verify_contract",
            "string_field",
            "verify_dashboard",
        ):
            reason = str(error)
        elif origin.name == "request" and isinstance(error, AssertionError):
            reason = str(error)
    return f"Production API check failed at {', '.join(sites)} ({reason})"


if __name__ == "__main__":
    try:
        main()
    except (Exception, SystemExit) as error:
        print("::error::" + diagnostic(error), file=sys.stderr)
        raise
