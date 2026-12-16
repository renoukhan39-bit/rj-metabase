"""Browser integration against a disposable HTTP fixture, no live account required."""
import os
import threading
import tempfile
from pathlib import Path
from wsgiref.simple_server import make_server
from playwright.sync_api import sync_playwright, expect
from test_business import Provider
import sources
import worker


def fixture(env, start):
    if env["PATH_INFO"] == "/api/user/current":
        assert env["HTTP_COOKIE"] == "metabase.SESSION=admin"
        start("200 OK", [("Content-Type", "application/json")])
        return [b'{"is_superuser":true}']
    assert env["PATH_INFO"] == "/api/upload/csv" and env["HTTP_X_API_KEY"] == "test"
    body = env["wsgi.input"].read(int(env["CONTENT_LENGTH"]))
    if b'filename="Stripe_charges.csv"' in body:
        assert b"ch_1" in body and b"ch_2" in body
        start("200 OK", [("Content-Type", "application/json"), ("metabase-table-id", "10")])
        return [b"8"]
    assert b'filename="sales.csv"' in body and b"total\r\n42" in body
    start("200 OK", [("Content-Type", "application/json"), ("metabase-table-id", "9")])
    return [b"7"]


with tempfile.TemporaryDirectory() as tmp, make_server("127.0.0.1", 0, fixture) as mb, make_server("127.0.0.1", 0, worker.app) as app:
    origin = f"http://127.0.0.1:{app.server_port}"
    os.environ.update(SYNC_ORIGIN=origin, MB_URL=f"http://127.0.0.1:{mb.server_port}", MB_API_KEY="test",
                      STATE_PATH=str(Path(tmp) / "state.db"))
    os.environ["STRIPE_READ_KEY"] = "test-stripe"
    worker.business.fetch = Provider(sources.fetch)
    for server in (mb, app):
        threading.Thread(target=server.serve_forever, daemon=True).start()
    with sync_playwright() as pw:
        binary = os.getenv("CHROME_BIN")
        browser = pw.chromium.launch(**({"executable_path": binary} if binary else {"channel": "chrome"}))
        page = browser.new_page()
        page.context.add_cookies([{"url": origin, "name": "metabase.SESSION", "value": "admin", "httpOnly": True}])
        page.goto(origin + "/data-sync")
        expect(page.get_by_text("No tables imported yet.")).to_be_visible()
        expect(page.locator("#apps button")).to_have_count(1)
        transfer = page.evaluate_handle("""() => {
          const transfer = new DataTransfer();
          transfer.items.add(new File(["total\\n42"], "sales.csv", {type:"text/csv"}));
          return transfer;
        }""")
        page.locator(".drop").dispatch_event("drop", {"dataTransfer": transfer})
        page.get_by_role("button", name="Upload file").click()
        expect(page.get_by_text("Model #7", exact=False)).to_be_visible()
        page.get_by_role("button", name="Connect Stripe charges").click()
        expect(page.get_by_text("Model #8", exact=False)).to_be_visible()
        expect(page.get_by_role("button", name="Refresh Stripe charges")).to_be_visible()
        browser.close()
    for server in (mb, app):
        server.shutdown()
