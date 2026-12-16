"""Run only on CI's fresh, disposable Compose project and PostgreSQL warehouse."""
import base64
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
import io
import json
import os
from pathlib import Path
import re
import secrets
import subprocess
from tempfile import TemporaryDirectory
import time
from unittest.mock import patch
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

import openpyxl
from playwright.sync_api import expect, sync_playwright
import xlwt

import sources
import worker

MB = "http://127.0.0.1:8080"
ORIGIN = "http://127.0.0.1:8093"
COMPOSE = ["docker", "compose", "-p", "sync-test", "-f", "docker-compose.local.yml",
           "-f", "docker-compose.data-sync.yml"]
INITIAL = b"region,amount\nNorth,12\nSouth,31\n"
UPDATED = b"region,amount\nEast,75\n"


def request(url, body=None, headers=None, method=None, expected=200):
    payload = body if isinstance(body, bytes) or body is None else json.dumps(body).encode()
    req = Request(url, data=payload, method=method, headers={"Content-Type": "application/json", **(headers or {})})
    try:
        with urlopen(req, timeout=90) as response:
            assert response.status == expected, (req.selector, response.status, expected)
            data = response.read()
            return json.loads(data) if data else None
    except HTTPError as error:
        if expected != error.code:
            print(req.get_method(), req.selector, "returned", error.code)
            raise
        return json.loads(error.read())


def mb(path, body=None, method=None, expected=200):
    return request(MB + "/api/" + path, body, {"X-Metabase-Session": admin}, method, expected)


def sync(path, body=None, session=None, expected=200):
    return request(ORIGIN + "/data-sync/api/" + path, {} if body is None else body,
                   {"X-RJ-Sync": "1", "Cookie": "metabase.SESSION=" + (session or admin), "Origin": ORIGIN},
                   expected=expected)


def sql(statement):
    return subprocess.check_output(["docker", "exec", "warehouse", "psql", "-U", "postgres", "-d", "customer",
                                    "-v", "ON_ERROR_STOP=1", "-qAt", "-c", statement], text=True).strip()


def start_worker(restart=False):
    action = ["restart"] if restart else ["up", "-d", "--no-build", "--no-deps"]
    subprocess.run(COMPOSE + action + ["data-sync"], check=True)
    for _ in range(40):
        try:
            return sync("list")["items"]
        except (URLError, ConnectionError):
            time.sleep(0.5)
    raise AssertionError("Worker did not start")


def workbook(ext, rows=None):
    if ext == "csv":
        return INITIAL
    if rows is None:
        rows = [["region", "amount"], ["North", 12], ["South", 31]]
    content = io.BytesIO()
    if ext == "xlsx":
        book = openpyxl.Workbook()
        for row in rows:
            book.active.append(row)
    else:
        book = xlwt.Workbook()
        sheet = book.add_sheet("Sales")
        for i, row in enumerate(rows):
            for j, cell in enumerate(row):
                sheet.write(i, j, cell)
    book.save(content)
    return content.getvalue()


def check_result(result, expected):
    assert result.get("status") == "completed", result.get("status")
    names = [col["name"].lower() for col in result["data"]["cols"]]
    actual = [(row[names.index("region")], row[names.index("amount")]) for row in result["data"]["rows"]]
    assert sorted(actual) == sorted(expected), actual


def check_model(model, expected):
    # Metabase streams query results with HTTP 202. Check the final status and every returned row too.
    check_result(mb(f"card/{model}/query", {"parameters": [], "ignore_cache": True}, expected=202), expected)


def physical(table):
    info = mb(f"table/{table}")
    assert info["db_id"] == db_id and info["schema"] == "public" and info["is_upload"]
    assert re.fullmatch("rjs_[a-zA-Z0-9_]+", info["name"])
    return 'public."' + info["name"] + '"'


def identity(table):
    # Relations, index OIDs and explicit grants must survive both success and failure.
    return sql(f"""SELECT c.oid, c.relacl, array_agg(i.indexrelid ORDER BY i.indexrelid)
                   FROM pg_class c JOIN pg_index i ON c.oid=i.indrelid WHERE c.oid='{table}'::regclass
                   GROUP BY c.oid, c.relacl""")


def drops():
    with sync_playwright() as pw:
        binary = os.getenv("CHROME_BIN")
        browser = pw.chromium.launch(**({"executable_path": binary} if binary else {"channel": "chrome"}))
        page = browser.new_page(viewport={"width": 390, "height": 844})
        page.context.add_cookies([{"url": ORIGIN, "name": "metabase.SESSION", "value": admin, "httpOnly": True}])
        page.goto(ORIGIN + "/data-sync")
        expect(page.get_by_text("No tables imported yet.")).to_be_visible()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        for i, ext in enumerate(("csv", "xls", "xlsx"), 1):
            if i == 2:
                page.set_viewport_size({"width": 1280, "height": 850})
            name = "revenue_" + ext
            transfer = page.evaluate_handle("""([data, name]) => {
                const dt = new DataTransfer();
                dt.items.add(new File([Uint8Array.from(atob(data), c => c.charCodeAt(0))], name));
                return dt;
            }""", [base64.b64encode(workbook(ext)).decode(), name + "." + ext])
            page.locator(".drop").dispatch_event("drop", {"dataTransfer": transfer})
            with page.expect_response(lambda r: "/api/file?" in r.url, timeout=90000) as response:
                page.get_by_role("button", name="Upload file").click()
            reply = response.value.json()
            assert response.value.ok, reply.get("error")
            expect(page.locator("#imports article")).to_have_count(i, timeout=20000)
            expect(page.get_by_text(name, exact=True)).to_be_visible()
            assert reply["rows"] == 2
            check_model(reply["model"], [("North", 12), ("South", 31)])
            print(ext, "Chrome drop and real model query passed")
        browser.close()
    return {item["name"]: item for item in sync("list")["items"]}


def rejected_upload(table, content, code):
    try:
        sources.upload("rejected", content, table)
    except HTTPError as error:
        assert error.code == code, error.code
        error.close()
    else:
        raise AssertionError("Metabase accepted an invalid upload")


def compare_native_refresh():
    # Control on a second disposable upload. No sync worker uses this route.
    table_id, _ = sources.upload("Control", INITIAL)
    table = physical(table_id)
    sql(f"ALTER TABLE {table} ADD CONSTRAINT valid_amount CHECK (amount <> 9999)")
    boundary = secrets.token_hex(24)
    body = (f'--{boundary}\r\nContent-Disposition: form-data; name="file"; filename="control.csv"\r\n'
            f'Content-Type: text/csv\r\n\r\nregion,amount\r\nEast,9999\r\n\r\n--{boundary}--\r\n')
    request(MB + f"/api/table/{table_id}/replace-csv", body.encode(),
            {"X-API-Key": os.environ["MB_API_KEY"], "Content-Type": "multipart/form-data; boundary=" + boundary},
            expected=422)
    print("Control using native replace-csv, rows remaining after failed insert out of 2",
          sql(f"SELECT count(*) FROM {table}"))


def check_files(items, restricted):
    original = items["revenue_csv"]
    table_id, model = original["id"], original["model"]
    table = physical(table_id)
    path = f"file?ext=csv&id={table_id}"
    with patch.dict(os.environ, MB_API_KEY=restricted):
        rejected_upload(table_id, UPDATED, 403)
    rejected_upload(table_id, b"region,amount\n", 422)
    rejected_upload(table_id, b"region,amount,extra\nEast,50,99\n", 422)
    rejected_upload(table_id, b"region,amount\nEast,not_numeric\n", 422)
    sync(path, b"changed,amount\nNorth,12\n", expected=400)
    sync(path, b"region,amount\n", expected=400)
    print("Restricted key, empty data, changed headers and incompatible types refused")
    dash = mb("dashboard", {"name": "Sync regression"})["id"]
    dc = mb(f"dashboard/{dash}", {"dashcards": [{"id": -1, "card_id": model, "row": 0, "col": 0,
                                                  "size_x": 8, "size_y": 6}]}, method="PUT")["dashcards"][0]["id"]
    query = f"dashboard/{dash}/dashcard/{dc}/card/{model}/query"
    old = [("North", 12), ("South", 31)]
    check_result(mb(query, {"parameters": []}, expected=202), old)
    sql(f"""CREATE ROLE sync_reader;
            GRANT SELECT ON {table} TO sync_reader;
            CREATE INDEX sync_region_idx ON {table}(region);
            ALTER TABLE {table} ADD CONSTRAINT valid_amount CHECK (amount <> 9999);
            CREATE FUNCTION pause_copy() RETURNS trigger LANGUAGE plpgsql AS $$
              BEGIN PERFORM pg_sleep(4); RETURN NEW; END $$;
            CREATE TRIGGER pause_copy BEFORE INSERT ON {table}
              FOR EACH ROW WHEN (NEW.amount = 9999) EXECUTE FUNCTION pause_copy()""")
    before = identity(table)
    assert "sync_reader" in before
    # A failure after an entire COPY chunk must roll back both that chunk and the DELETE.
    fail = b"region,amount\n" + b"West,64\n" * 1000 + b"West,9999\n"
    with ThreadPoolExecutor(max_workers=1) as pool:
        pending = pool.submit(sync, path, fail, expected=502)
        for _ in range(150):
            if pending.done() or sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'") == "1":
                break
            time.sleep(0.1)
        assert not pending.done() and sql("SELECT count(*) FROM pg_stat_activity WHERE wait_event='PgSleep'") == "1"
        assert sql(f"SET ROLE sync_reader; SET statement_timeout='2s'; SELECT sum(amount) FROM {table}") == "43"
        assert "422" in pending.result()["error"]
    assert identity(table) == before
    check_model(model, old)
    check_result(mb(query, {"parameters": []}, expected=202), old)
    assert {row["name"]: row for row in start_worker(restart=True)} == items
    print("Old snapshot readable during COPY and after rollback, dashboard and worker restart passed")
    for ext in ("csv", "xls", "xlsx"):
        item = items["revenue_" + ext]
        reply = sync(f"file?ext={ext}&id=" + str(item["id"]),
                     UPDATED if ext == "csv" else workbook(ext))
        assert reply == {"table": item["id"], "model": item["model"], "rows": 1 if ext == "csv" else 2}
        check_model(item["model"], [("East", 75)] if ext == "csv" else old)
    check_result(mb(query, {"parameters": []}, expected=202), [("East", 75)])
    assert identity(table) == before and sql(f"SET ROLE sync_reader; SELECT sum(amount) FROM {table}") == "75"
    print("All formats retried on stable table/model IDs, dashboard, indexes and grants verified")


def check_decimal_imports():
    previous = mb("session/properties")["custom-formatting"]
    try:
        mb("setting/custom-formatting", {"value": {"type/Number": {"number_separators": ",."}}},
           method="PUT", expected=204)
        assert sources.decimal_separator(os.environ) == ","
        for ext in ("xls", "xlsx"):
            item = sync(f"file?ext={ext}&name=decimal_{ext}", workbook(ext, [["region", "amount"], ["North", 12.34]]))
            check_model(item["model"], [("North", 12.34)])
            sync(f"file?ext={ext}&id=" + str(item["table"]), workbook(ext, [["region", "amount"], ["East", -0.05]]))
            check_model(item["model"], [("East", -0.05)])
    finally:
        mb("setting/custom-formatting", {"value": previous}, method="PUT", expected=204)
    print("Excel decimals preserved on create and refresh with comma-decimal formatting")


def check_sheets():
    """Only the two Google hosts use fixtures. Uploads, API key, DB, model and SQLite are real."""
    fetch = sources.fetch
    rows = [["region", "amount"], ["North", 12.75]]
    revoked = False

    def provider(url, headers, body=None, **kwargs):
        if url == "https://oauth2.googleapis.com/token":
            assert b"grant_type=refresh_token" in body
            if revoked:
                raise HTTPError(url, 400, "invalid_grant", {}, None)
            return b'{"access_token":"fixture"}', {}
        if url.startswith("https://sheets.googleapis.com/v4/spreadsheets/"):
            assert "Sales%21A1%3AB99" in url and "valueRenderOption=UNFORMATTED_VALUE" in url
            assert headers["Authorization"] == "Bearer fixture"
            return json.dumps({"values": rows}).encode(), {}
        assert url.startswith(MB + "/api/")
        return fetch(url, headers, body, **kwargs)

    data = {"spreadsheet": "https://docs.google.com/spreadsheets/d/01234567890/edit", "range": "Sales!A1:B99",
            "name": "Google Sales", "interval": 3600}
    with patch("sources.fetch", provider), patch.dict(os.environ, GOOGLE_CLIENT_ID="id", GOOGLE_CLIENT_SECRET="secret",
                                                      GOOGLE_REFRESH_TOKEN="offline"):
        with closing(worker.connect()) as db:
            item = worker.dispatch(db, "/data-sync/api/sheets", {}, json.dumps(data))
            table_id, model = item["table"], item["model"]
            check_model(model, [("North", 12.75)])
            rows[1] = ["East", 31.25]
            assert worker.dispatch(db, "/data-sync/api/refresh", {}, json.dumps({"id": table_id})) == item
            check_model(model, [("East", 31.25)])
            table = physical(table_id)
            sql(f"ALTER TABLE {table} ADD CONSTRAINT price_limit CHECK (amount < 500)")
            updated = worker.read(db, table_id)["updated"]
        for revoked, value in [(True, 55.25), (False, 999.25), (False, 84.75)]:
            rows[1] = ["West", value]
            with closing(worker.connect()) as db:
                db.execute("UPDATE imports SET due=0")
                db.commit()
                worker.scheduled(db)
                row = worker.read(db, table_id)
                assert row["model"] == model
                if revoked or value > 500:
                    assert row["error"] and 850 <= row["due"] - time.time() <= 900 and row["updated"] == updated
                    check_model(model, [("East", 31.25)])
                else:
                    assert not row["error"] and row["due"] - time.time() > 3500
                    check_model(model, [("West", 84.75)])
                    worker.dispatch(db, "/data-sync/api/schedule", {}, json.dumps({"id": table_id, "interval": 0}))
                    db.execute("UPDATE imports SET due=0")
                    rows[1] = ["Paused", 33.25]
                    worker.scheduled(db)
                    check_model(model, [("West", 84.75)])
    print("Google fixtures to real warehouse passed manual, revoked grant, rollback, scheduled retry and pause")


if __name__ == "__main__":
    token = request(MB + "/api/session/properties").get("setup-token")
    if not token or not os.environ.get("GITHUB_ACTIONS") or not __debug__:
        raise RuntimeError("This test requires fresh disposable CI containers and enabled assertions")
    admin = request(MB + "/api/setup", {"token": token, "prefs": {"site_name": "Sync test"},
                                        "user": {"email": "sync@example.org", "first_name": "Test", "last_name": "Admin",
                                                 "password": secrets.token_hex(20) + "A1!"}})["id"]
    password = secrets.token_hex(20) + "A1!"
    mb("user", {"email": "reader@example.org", "first_name": "Data", "last_name": "Reader", "password": password})
    reader = request(MB + "/api/session", {"username": "reader@example.org", "password": password})["id"]
    db_id = mb("database", {"name": "customer", "engine": "postgres",
                            "details": {"host": "warehouse", "port": 5432, "dbname": "customer", "user": "postgres",
                                        "password": os.environ["POSTGRES_PASSWORD"]}})["id"]
    mb("setting/uploads-settings", {"value": {"db_id": db_id, "schema_name": "public", "table_prefix": "rjs_"}},
       method="PUT", expected=204)
    group = next(g["id"] for g in mb("permissions/group") if g["name"] == "Administrators")
    key = mb("api-key", {"name": "Sync test", "group_id": group})["unmasked_key"]
    restricted_key = mb("api-key", {"name": "Restricted", "group_id": group, "scope": "workspace-manager"})["unmasked_key"]
    with TemporaryDirectory() as tmp:
        env = Path(tmp) / "sync.env"
        env.write_text("MB_API_KEY=" + key + "\nMB_COLLECTION=root\n")
        os.environ.update(MB_API_KEY=key, MB_URL=MB, MB_COLLECTION="root", SYNC_ENV=str(env),
                          SYNC_ORIGIN=ORIGIN, STATE_PATH=str(Path(tmp) / "state.sqlite"))
        assert not start_worker()
        sync("file?ext=csv&name=denied", INITIAL, session=reader, expected=403)
        sync("list", session="expired", expected=403)
        assert not sync("list")["items"]
        print("Signed-in administrator accepted, non-admin and expired sessions refused")
        # Report independent failures together, even if one source type fails its assertions.
        failures = []
        for name, scenario in [("control", compare_native_refresh), ("sheets", check_sheets),
                               ("files", lambda: check_files(drops(), restricted_key)),
                               ("decimals", check_decimal_imports)]:
            try:
                scenario()
            except Exception as error:
                error.add_note(name)
                failures.append(error)
        if failures:
            raise ExceptionGroup("Sync integration failed", failures)
