"""End-to-end check against a fresh, disposable RJ Metabase on loopback."""
import hashlib
import html
import json
import os
from pathlib import Path
import secrets
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.error import HTTPError
from urllib.request import Request, urlopen
from uuid import uuid4

from playwright.sync_api import expect, sync_playwright

METABASE = "http://127.0.0.1:8080"
PORTAL = "http://127.0.0.1:8090"


def request(url, *, method="GET", data=None, headers=None):
    payload = json.dumps(data).encode() if data is not None else None
    req = Request(url, data=payload, method=method,
                  headers={"Content-Type": "application/json", **(headers or {})})
    with urlopen(req, timeout=60) as response:
        return json.load(response)


def provision():
    token = request(METABASE + "/api/session/properties")["setup-token"]
    assert token, "This test requires an unused, disposable Metabase instance"
    setup = request(METABASE + "/api/setup", method="POST", data={
        "token": token, "prefs": {"site_name": "Portal integration test"},
        "user": {"email": "portal-test@example.com", "first_name": "Portal",
                 "last_name": "Test", "password": secrets.token_hex(20) + "A1!"},
    })
    admin = {"X-Metabase-Session": setup["id"]}
    for _ in range(60):
        databases = request(METABASE + "/api/database", headers=admin)["data"]
        sample = next((d for d in databases if d.get("is_sample")), None)
        if sample:
            break
        time.sleep(1)
    else:
        raise AssertionError("Sample database is unavailable")

    customer = {"id": "tenant", "name": "Customer", "slug": "customer_id", "type": "string/="}
    card = request(METABASE + "/api/card", method="POST", headers=admin, data={
        "name": "Tenant rows", "display": "table", "visualization_settings": {},
        "dataset_query": {"database": sample["id"], "type": "native", "native": {
            "query": "SELECT client FROM (SELECT 'AcmeRow' AS client UNION ALL SELECT 'BetaRow') t WHERE client = {{customer_id}}",
            "template-tags": {"customer_id": {"id": str(uuid4()), "name": "customer_id",
                                              "display-name": "Customer", "type": "text"}},
        }},
    })
    dashboards = []
    for title in ["Revenue", "Orders"]:
        dashboard = request(METABASE + "/api/dashboard", method="POST", headers=admin,
                            data={"name": title, "parameters": [customer]})
        card_id = card["id"]
        request(METABASE + "/api/dashboard/" + str(dashboard["id"]), method="PUT", headers=admin, data={
            "enable_embedding": True, "embedding_type": "static-legacy", "embedding_params": {"customer_id": "locked"},
            "dashcards": [{"id": -1, "card_id": card_id, "row": 0, "col": 0, "size_x": 12, "size_y": 6,
                           "parameter_mappings": [{"parameter_id": "tenant", "card_id": card_id,
                                                   "target": ["variable", ["template-tag", "customer_id"]]}]}],
        })
        dashboards.append({"id": dashboard["id"], "name": title})
    return dashboards, admin


def check_filter_revocation(launch_url, admin):
    ticket = launch_url.split("#", 1)[1]
    manifest = request(PORTAL + "/api/acme/dashboards", headers={"Authorization": "Bearer " + ticket})
    endpoint = manifest["dashboards"][0]["url"].replace("/embed/", "/api/embed/")
    published = request(endpoint)
    url = METABASE + "/api/dashboard/" + str(published["id"])
    dashcard = request(url, headers=admin)["dashcards"][0]
    edit = {k: dashcard[k] for k in ("id", "card_id", "row", "col", "size_x", "size_y")}
    edit["parameter_mappings"] = []
    request(url, method="PUT", headers=admin, data={"dashcards": [edit]})
    query = endpoint + "/dashcard/{id}/card/{card_id}".format(**edit)
    for path in (endpoint, query):
        try:
            request(path)
        except HTTPError as err:
            assert err.code in (400, 403), err.code
        else:
            raise AssertionError("An old portal token worked without the customer filter")


def smoke():
    dashboards, admin = provision()
    launch_urls = {}

    class Host(BaseHTTPRequestHandler):
        def do_GET(self):
            launch = launch_urls.get(self.path)
            if not launch:
                self.send_error(404)
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html")
            self.end_headers()
            self.wfile.write(f'<iframe title="Client portal" src="{html.escape(launch, quote=True)}" width="1100" height="700"></iframe>'.encode())

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Host) as host, tempfile.TemporaryDirectory() as tmp:
        host_origin = f"http://127.0.0.1:{host.server_port}"
        threading.Thread(target=host.serve_forever, daemon=True).start()
        keys = {name: secrets.token_hex(32) for name in ["acme", "beta"]}
        records = []
        for client, key in keys.items():
            assigned = dashboards if client == "acme" else dashboards[:1]
            records.append({"id": client, "name": client.title(), "accent": "#275664",
                            "issuerKeyHash": hashlib.sha256(key.encode()).hexdigest(), "allowedOrigins": [host_origin],
                            "dashboards": [{**d, "lockedParams": {"customer_id": client.title() + "Row"}} for d in assigned]})
        config_path = Path(tmp) / "portals.json"
        config_path.write_text(json.dumps({"portals": records}))
        env = {**os.environ, "RJ_PORTAL_CONFIG": str(config_path), "RJ_PORTAL_ORIGIN": PORTAL,
               "RJ_METABASE_ORIGIN": METABASE, "HOST": "127.0.0.1", "PORT": "8090"}
        config_path.chmod(0o644)  # The container runs as node, the host directory stays private.
        compose = ["docker", "compose", "-f", "docker-compose.local.yml", "-f", "docker-compose.portals.yml"]
        subprocess.run([*compose, "up", "-d", "--no-deps", "client-portals"], env=env, check=True)
        try:
            for _ in range(100):
                try:
                    with urlopen(PORTAL + "/p/acme", timeout=1):
                        break
                except OSError:
                    time.sleep(.1)
            else:
                raise AssertionError("Portal did not start")
            for client, key in keys.items():
                session = request(f"{PORTAL}/api/{client}/sessions", method="POST",
                                  headers={"Authorization": "Bearer " + key})
                launch_urls["/" + client] = session["url"]
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(channel="chrome")
                page = browser.new_page()
                for client in keys:
                    page.goto(host_origin + "/" + client)
                    portal = page.frame_locator('iframe[title="Client portal"]')
                    expect(portal.get_by_role("heading", name=client.title())).to_be_visible()
                    titles = ["Revenue", "Orders"] if client == "acme" else ["Revenue"]
                    expect(portal.get_by_role("button")).to_have_count(len(titles))
                    for title in titles:
                        portal.get_by_role("button", name=title).click()
                        chart = portal.frame_locator(f'iframe[title="{title}"]')
                        expect(chart.get_by_text(client.title() + "Row", exact=True).first).to_be_visible(timeout=60000)
                        other = "BetaRow" if client == "acme" else "AcmeRow"
                        expect(chart.get_by_text(other, exact=True)).to_have_count(0)
                browser.close()
            check_filter_revocation(launch_urls["/acme"], admin)
        finally:
            subprocess.run([*compose, "rm", "-sf", "client-portals"], env=env, check=True)
            host.shutdown()


if __name__ == "__main__":
    smoke()
