"""Chrome → worker → real Metabase → PostgreSQL. Only external provider hosts use test responses."""
from contextlib import closing
from datetime import timedelta
import os
from pathlib import Path
import secrets
import traceback
from tempfile import TemporaryDirectory
from threading import Thread
from unittest.mock import patch
from wsgiref.simple_server import make_server

import business
import sources
from test_business import CONFIG, Provider
import worker


def setup(live):
    token = live.request(live.MB + "/api/session/properties").get("setup-token")
    if not token or not os.environ.get("GITHUB_ACTIONS") or not __debug__:
        raise RuntimeError("Requires fresh, disposable CI containers with assertions enabled")
    live.admin = live.request(live.MB + "/api/setup", {
        "token": token, "prefs": {"site_name": "Connector test"},
        "user": {"email": "operator@example.org", "first_name": "Test", "last_name": "Admin",
                 "password": secrets.token_hex(20) + "A1!"}})["id"]
    password = secrets.token_hex(20) + "A1!"
    live.mb("user", {"email": "reader@example.org", "first_name": "Data", "last_name": "Reader",
                     "password": password})
    reader = live.request(live.MB + "/api/session", {"username": "reader@example.org", "password": password})["id"]
    live.db_id = live.mb("database", {"name": "customer", "engine": "postgres",
                                      "details": {"host": "warehouse", "port": 5432, "dbname": "customer",
                                                  "user": "postgres", "password": os.environ["POSTGRES_PASSWORD"]}})["id"]
    live.mb("setting/uploads-settings", {"value": {"db_id": live.db_id, "schema_name": "public", "table_prefix": "rjs_"}},
            method="PUT", expected=204)
    group = next(g["id"] for g in live.mb("permissions/group") if g["name"] == "Administrators")
    key = live.mb("api-key", {"name": "Connectors", "group_id": group})["unmasked_key"]
    return key, reader


def query(live, model):
    result = live.mb(f"card/{model}/query", {"parameters": [], "ignore_cache": True}, expected=202)
    assert result["status"] == "completed", result["status"]
    names = [col["name"].lower() for col in result["data"]["cols"]]
    rows = [dict(zip(names, row, strict=True)) for row in result["data"]["rows"]]
    assert len(rows) == 2, len(rows)
    return rows


def check_rows(kind, rows, day, updated):
    if kind == "stripe":
        assert sorted((r["charge_id"], r["amount_minor"], r["refunded_minor"]) for r in rows) == [
            ("ch_1", 1290, 290 if updated else 0), ("ch_2", 4500, 0)], rows
        assert all(type(r["refunded_minor"]) is int and r["currency"] == "usd" for r in rows)
        assert all(r["created_utc"].startswith(str(day)) for r in rows)
    elif kind == "shopify":
        assert sorted((r["order_id"], r["payment_status"], r["current_total"]) for r in rows) == [
            ("gid://shopify/Order/123", "PAID", 25.4 if updated else 25), ("gid://shopify/Order/456", None, 11)], rows
        assert all(r["currency"] == "EUR" for r in rows)
    elif kind == "meta":
        assert {str(r["campaign_id"]) for r in rows} == {"120000001", "120000002"}
        assert sorted(r["campaign_name"] for r in rows) == ["Summer", "Winter"]
        assert all(r["date_start"].startswith(str(day)) and r["account_currency"] == "USD" for r in rows)
        assert all((r["impressions"], r["clicks"], r["spend"]) == (650, 12 if updated else 0,
                                                                  33.75 if updated else 19.5) for r in rows), rows
    else:
        assert sorted(r["date"][:10] for r in rows) == [str(day), str(day + timedelta(days=1))]
        assert all((r["sessions"], r["active_users"], r["page_views"]) == (15 if updated else 5, 4, 13)
                   for r in rows), rows


def click(page, action, title):
    with page.expect_response(lambda r: r.url.endswith("/api/connect"), timeout=90000) as result:
        page.get_by_role("button", name=f"{action} {title}", exact=True).click()
    data = result.value.json()
    assert result.value.status == 200, data.get("error")
    page.wait_for_function("() => !document.querySelector('button:disabled') && "
                           "document.querySelector('[role=status]').textContent === 'Imported 2 rows.'")
    return data


def schedule(page, title, interval):
    selector = page.get_by_label("Refresh schedule for " + title)
    with page.expect_response(lambda r: r.url.endswith("/api/schedule")) as result:
        selector.select_option(str(interval))
    assert result.value.ok
    page.wait_for_function("() => !document.querySelector('button:disabled') && "
                           "document.querySelector('[role=status]').textContent === 'Schedule saved.'")
    assert selector.input_value() == str(interval)


def due(table):
    with worker.lock, closing(worker.connect()) as db:
        db.execute("UPDATE imports SET due=0 WHERE id=?", (table,))
        db.commit()
        worker.scheduled(db)
        return dict(worker.read(db, table))


def scenario(live, provider, reader, page, kind):
    title = business.PROVIDERS[kind][0]
    provider.updated, provider.failure = False, None
    page.goto(live.ORIGIN + "/data-sync")
    page.get_by_role("button", name="Connect " + title).wait_for()
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
    count = len(provider.calls)
    live.sync("connect", {"kind": kind}, session=reader, expected=403)
    assert len(provider.calls) == count
    new = click(page, "Connect", title)
    table, model = new["table"], new["model"]
    assert new["rows"] == 2
    day = provider.day.date()
    check_rows(kind, query(live, model), day, False)
    physical = live.physical(table)
    live.sync("refresh", {"id": table}, session=reader, expected=403)
    live.sync("schedule", {"id": table, "interval": 0}, session=reader, expected=403)
    previous = next(x for x in live.sync("list")["items"] if x["id"] == table)
    assert previous["interval"] == 86400
    provider.failure = "malformed"
    with page.expect_response(lambda r: r.url.endswith("/api/connect")) as response:
        page.get_by_role("button", name="Refresh " + title).click()
    assert response.value.status == 400
    page.get_by_text("Incomplete or inconsistent", exact=False).wait_for()
    assert next(x for x in live.sync("list")["items"] if x["id"] == table) == previous
    check_rows(kind, query(live, model), day, False)
    if kind in ("shopify", "meta"):
        # A refresh must use the current site format while preserving the existing numeric columns.
        live.mb("setting/custom-formatting", {"value": {}}, method="PUT", expected=204)
        assert sources.decimal_separator(os.environ) == "."
    provider.updated, provider.failure = True, None
    assert click(page, "Refresh", title) == new
    check_rows(kind, query(live, model), day, True)
    schedule(page, title, 3600)
    provider.failure = "denied"
    after = due(table)
    assert after["error"] and after["interval"] == 3600 and after["model"] == model
    check_rows(kind, query(live, model), day, True)
    provider.updated, provider.failure = False, None
    # A write that fails inside the database after the existing rows have been deleted must also roll back.
    if kind == "stripe":
        live.sql(f"ALTER TABLE {physical} ADD CONSTRAINT keep_refund CHECK (charge_id <> 'ch_1' OR refunded_minor > 0)")
        assert due(table)["error"]
        check_rows(kind, query(live, model), day, True)
        live.sql(f"ALTER TABLE {physical} DROP CONSTRAINT keep_refund")
    retry = due(table)
    assert not retry["error"] and retry["model"] == model and retry["due"] > retry["updated"]
    check_rows(kind, query(live, model), day, False)
    schedule(page, title, 0)
    count = len(provider.calls)
    assert due(table)["interval"] == 0 and len(provider.calls) == count
    assert live.physical(table) == physical
    items = [x for x in live.sync("list")["items"] if x["kind"] == kind]
    assert len(items) == 1 and items[0]["model"] == model
    print(kind, "passed Chrome connect, live model, refusal, replacement, retry, pause and permissions")


if __name__ == "__main__":
    from playwright.sync_api import sync_playwright
    import live

    key, reader_session = setup(live)
    provider = Provider(sources.fetch)
    with (TemporaryDirectory() as tmp,
          make_server("127.0.0.1", 0, worker.app, handler_class=worker.QuietHandler) as server,
          patch("sources.fetch", provider), patch("business.fetch", provider), sync_playwright() as pw):
        live.ORIGIN = f"http://127.0.0.1:{server.server_port}"
        os.environ.update(CONFIG, MB_API_KEY=key, MB_URL=live.MB, MB_COLLECTION="root",
                          STATE_PATH=str(Path(tmp) / "state.db"), SYNC_ORIGIN=live.ORIGIN)
        Thread(target=server.serve_forever, daemon=True).start()
        binary = os.getenv("CHROME_BIN")
        browser = pw.chromium.launch(**({"executable_path": binary} if binary else {"channel": "chrome"}))
        page = browser.new_page()
        page.context.add_cookies([{"url": live.ORIGIN, "name": "metabase.SESSION", "value": live.admin,
                                   "httpOnly": True}])
        errors = []
        for name in business.PROVIDERS:
            try:
                # Exercise locale-specific CSV serialization for the two decimal money sources.
                if name in ("shopify", "meta"):
                    live.mb("setting/custom-formatting", {"value": {"type/Number": {"number_separators": ",."}}},
                            method="PUT", expected=204)
                    assert sources.decimal_separator(os.environ) == ","
                page.set_viewport_size({"width": 390 if name in ("stripe", "meta") else 1280, "height": 850})
                scenario(live, provider, reader_session, page, name)
            except Exception as error:
                # Identify the failing provider and assertion without exposing payloads or credentials.
                if os.getenv("GITHUB_ACTIONS"):
                    frames = [frame for frame in traceback.extract_tb(error.__traceback__)
                              if Path(frame.filename).parent == Path(__file__).parent]
                    frame = frames[-1]
                    print(f"::error file=services/data-sync/{Path(frame.filename).name},line={frame.lineno}::"
                          f"{name} {frame.name} failed ({type(error).__name__})")
                error.add_note(name)
                errors.append(error)
        browser.close()
        server.shutdown()
        if errors:
            raise ExceptionGroup("Business connector integration failed", errors)
