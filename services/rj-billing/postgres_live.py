"""Exercise opt-in on a populated Postgres app DB in a separate disposable Compose project."""
import os
import secrets
import subprocess
from concurrent.futures import ThreadPoolExecutor


def verify_postgres(request):
    project = "billing-upgrade-" + secrets.token_hex(6)
    app = "http://127.0.0.1:18080/api"
    billing = "http://127.0.0.1:18091/api/workspaces/upgrade"
    env = dict(os.environ, RJ_METABASE_PORT="18080", RJ_BILLING_PORT="18091",
               RJ_WORKSPACE_ID="upgrade", RJ_BILLING_KEY=secrets.token_hex(32), TEST_BILLING_URL="")
    auth = {"Authorization": "Bearer " + env["RJ_BILLING_KEY"]}

    def compose(*args):
        return subprocess.check_output([
            "docker", "compose", "-p", project, "-f", "docker-compose.local.yml",
            "-f", "docker-compose.billing.yml", "-f", "services/rj-billing/compose.postgres-test.yml",
            *args], text=True, env=env)

    def start():
        compose("up", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "120")
        subprocess.run(["curl", "-fs", "--retry", "90", "--retry-delay", "2", "--retry-all-errors",
                        "--max-time", "10", "--retry-max-time", "240", app + "/health"], check=True)

    def assert_count(expected):
        # Independently check durable rows, including after the service is stopped.
        query = "SELECT count(*) FROM report_dashboard WHERE NOT archived AND name LIKE 'PG smoke %'"
        actual = compose("exec", "-T", "app-db", "psql", "-U", "metabase", "-d", "metabase", "-Atc", query)
        assert int(actual) == expected, (actual, expected)

    def usage():
        return request(billing, headers=auth)["workspace"]["usage"]["dashboards"]

    print("Seeding an unmetered PostgreSQL application database", flush=True)
    start()
    token = request(app + "/session/properties")["setup-token"]
    assert token
    credentials = {"email": "billing@example.org", "password": secrets.token_hex(20) + "A1!"}
    session = request(app + "/setup", {"token": token, "prefs": {"site_name": "Upgrade"},
                                      "user": {**credentials, "first_name": "Test", "last_name": "Admin"}})
    headers = {"X-Metabase-Session": session["id"]}
    ids = [request(app + "/dashboard", {"name": f"PG smoke {i}"}, headers)["id"] for i in range(6)]
    assert_count(6)
    request(billing, headers=auth, expected=503)

    print("Enabling billing on the same PostgreSQL data", flush=True)
    env["TEST_BILLING_URL"] = "http://rj-billing:8090"
    start()
    session = request(app + "/session", {"username": credentials["email"], "password": credentials["password"]})
    headers = {"X-Metabase-Session": session["id"]}
    assert usage() == 6
    request(app + "/dashboard", {"name": "PG smoke over quota"}, headers, expected=402)
    assert_count(6)

    def archive(index):
        request(app + f"/dashboard/{ids[index]}", {"archived": True}, headers, method="PUT")

    def compete(index):
        return request(app + "/dashboard", {"name": f"PG smoke race {index}"}, headers, may_refuse=True)

    archive(0)
    archive(1)
    assert usage() == 4
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert sum(bool(item and item.get("id")) for item in pool.map(compete, range(2))) == 1
    assert_count(5)
    assert usage() == 5

    # Only stop this test project's sidecar. A reduction is safe even while it is offline.
    compose("stop", "rj-billing")
    archive(2)
    request(app + "/dashboard", {"name": "PG smoke unavailable"}, headers, expected=503)
    assert_count(4)
    compose("up", "--no-build", "--pull", "never", "--wait", "--wait-timeout", "60", "rj-billing")
    assert usage() == 4
    request(app + "/dashboard", {"name": "PG smoke recovered"}, headers)
    assert_count(5)
    assert usage() == 5
    print("Verified PostgreSQL opt-in, concurrent quota, outage rollback and recovery", flush=True)
