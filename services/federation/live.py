"""Run only against disposable loopback databases and a fresh local RJ Metabase."""

import http.client
import json
import os
import secrets
import statistics
import subprocess
import tempfile
import time
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import psycopg
import pyarrow as pa
import pyarrow.flight as flight
import pyarrow.parquet as pq
from moto.server import ThreadedMotoServer
from playwright.sync_api import expect, sync_playwright
from pyarrow.fs import S3FileSystem

ORIGIN = "http://127.0.0.1:8080"
PORT = 18842
PLAN = Path(__file__).with_name("example.json")
EXPECTED = [[f"region_{i}", 1010000, 1000000] for i in range(10)]


def ch(sql, reader=None):
    headers = {
        "X-ClickHouse-User": "north_reader" if reader else os.environ["RJ_CH_USER"],
        "X-ClickHouse-Key": reader or os.environ["RJ_CH_PASSWORD"],
    }
    connection = http.client.HTTPConnection("127.0.0.1", 18142, timeout=45)
    try:
        connection.request("POST", "/", sql, headers)
        with connection.getresponse() as response:
            data = response.read()
            if response.status != 200:
                # Never echo the CREATE USER statement or a source exception.
                raise RuntimeError(f"ClickHouse error {response.status}")
            return data
    finally:
        connection.close()


def api(method, path, payload=None, session=None):
    headers = {"Content-Type": "application/json"}
    if session:
        headers["X-Metabase-Session"] = session
    data = None if payload is None else json.dumps(payload).encode()
    request = Request(ORIGIN + "/api/" + path, method=method, headers=headers, data=data)
    with urlopen(request, timeout=60) as response:
        return json.load(response)


def seed():
    with psycopg.connect(os.environ["RJ_PG"]) as db:
        db.execute("""
            CREATE TABLE accounts AS
            SELECT 'north'::text AS tenant_id, id::bigint, ('region_' || (id % 10))::text AS region
            FROM generate_series(1,10000) id UNION ALL SELECT 'south', 1, 'wrong'
        """)
    ch("""CREATE TABLE events ENGINE=MergeTree ORDER BY (tenant_id, account_id) AS
        SELECT 'north' AS tenant_id, toInt64(number % 10000 + 1) AS account_id,
               toDecimal64('1.01', 2) AS amount FROM numbers(10000000)""")
    ch("INSERT INTO events VALUES ('south',1,200)")


def start(plan=PLAN):
    proc = subprocess.Popen(["rj-join", str(plan), "--port", str(PORT), "--trust-local-clickhouse"])
    try:
        with flight.connect(f"grpc://127.0.0.1:{PORT}") as client:
            client.wait_for_available(timeout=10)
            client.get_schema(flight.FlightDescriptor.for_path("revenue"))
        return proc
    except Exception:
        stop(proc)
        raise


def stop(proc):
    proc.terminate()
    proc.wait(timeout=10)


def provision(key):
    token = api("GET", "session/properties").get("setup-token")
    if not token:
        raise RuntimeError("expected a fresh local application")
    user = {
        "email": "admin@example.com",
        "password": secrets.token_hex(20) + "A1!",
        "first_name": "Join",
        "last_name": "Test",
    }
    admin = api("POST", "setup", {"token": token, "prefs": {"site_name": "RJ Joins"}, "user": user})["id"]

    def admin_call(method, path, data=None):
        return api(method, path, data, admin)

    email = "reader@example.com"
    admin_call("POST", "user", {**user, "email": email})
    details = {
        "host": "127.0.0.1",
        "port": 18142,
        "user": "north_reader",
        "password": key,
        "dbname": "default",
        "enable-multiple-db": False,
        "ssl": False,
    }
    database = admin_call(
        "POST", "database", {"name": "North", "engine": "clickhouse", "details": details}
    )["id"]
    permissions = admin_call("GET", "permissions/graph")
    permissions["groups"]["1"][str(database)]["create-queries"] = "no"
    admin_call("PUT", "permissions/graph", permissions)
    collection = admin_call("POST", "collection", {"name": "North"})["id"]
    card = admin_call(
        "POST",
        "card",
        {
            "name": "North revenue",
            "collection_id": collection,
            "display": "table",
            "visualization_settings": {},
            "dataset_query": {
                "database": database,
                "type": "native",
                "native": {
                    "query": "SELECT region, revenue, events FROM default.north_revenue ORDER BY region"
                },
            },
        },
    )["id"]

    def grant(permission):
        graph = admin_call("GET", "collection/graph")
        graph["groups"]["1"][str(collection)] = permission
        admin_call("PUT", "collection/graph", graph)

    grant("read")
    reader = api("POST", "session", {"username": email, "password": user["password"]})["id"]
    return card, reader, grant


class LiveFederation(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        seed()

    def test_benchmark(self):
        server = start()
        self.addCleanup(stop, server)
        timings = []
        with flight.connect(f"grpc://127.0.0.1:{PORT}") as client:
            for _ in range(3):
                before = time.perf_counter()
                result = client.do_get(flight.Ticket(b"revenue")).read_all()
                timings.append(time.perf_counter() - before)
                self.assertEqual(
                    sorted([r["region"], r["revenue"], r["events"]] for r in result.to_pylist()), EXPECTED
                )
        print("10M ClickHouse + 10k PostgreSQL Flight seconds:", timings, flush=True)
        self.assertLess(statistics.median(timings), 1.5)

    def test_decimal_duplicates_nulls_and_postgres_recovery(self):
        with psycopg.connect(os.environ["RJ_PG"]) as db:
            db.execute("CREATE TABLE balances (tenant_id text, id bigint, amount numeric(18,2))")
            db.execute("""INSERT INTO balances VALUES
                ('north', 1, 0.03), ('north', 1, -0.01), ('north', 2, NULL), ('north', NULL, 800),
                ('south', 1, 999)""")
        ch("CREATE TABLE keys (tenant_id String, account_id Nullable(Int64)) ENGINE=Memory")
        ch(
            "INSERT INTO keys VALUES ('north', 1), ('north', 1), ('north', 2), ('north', NULL), ('south', 1)"
        )
        plan = json.loads(PLAN.read_text())
        plan["sources"]["accounts"].update(
            table="public.balances", columns={"id": "int64", "amount": "decimal(18,2)"}
        )
        plan["sources"]["events"].update(table="default.keys", columns={"account_id": "int64"})
        plan["select"] = {"id": "accounts.id", "balance": "sum(accounts.amount)", "count": "count(*)"}
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "balances.json"
        path.write_text(json.dumps(plan))
        self.addCleanup(stop, start(path))
        with flight.connect(f"grpc://127.0.0.1:{PORT}") as client:

            def query():
                return client.do_get(flight.Ticket(b"revenue")).read_all().to_pylist()

            self.assertCountEqual(
                query(),
                [
                    {"id": 1, "balance": Decimal("0.04"), "count": 4},
                    {"id": 2, "balance": None, "count": 1},
                ],
            )
            with psycopg.connect(os.environ["RJ_PG"]) as db:
                db.execute("ALTER TABLE balances RENAME TO unavailable")
            with self.assertRaises(flight.FlightServerError):
                query()
            with psycopg.connect(os.environ["RJ_PG"]) as db:
                db.execute("ALTER TABLE unavailable RENAME TO balances")
                db.execute("UPDATE balances SET amount=0.05 WHERE tenant_id='north' AND id=1")
            self.assertCountEqual(
                query(),
                [
                    {"id": 1, "balance": Decimal("0.20"), "count": 4},
                    {"id": 2, "balance": None, "count": 1},
                ],
            )

    def test_saved_question(self):
        server = start()
        self.addCleanup(stop, server)
        key = secrets.token_hex(24)
        ch(PLAN.with_name("example-view.sql").read_text())
        ch(f"CREATE USER north_reader IDENTIFIED WITH sha256_password BY '{key}'")
        ch("GRANT SELECT ON default.north_revenue TO north_reader")
        for sql in (
            "SELECT * FROM events LIMIT 1",
            f"SELECT * FROM arrowflight('127.0.0.1:{PORT}','revenue')",
        ):
            with self.assertRaises(RuntimeError):
                ch(sql, key)
        card, reader, grant = provision(key)

        def rows(session):
            response = api("POST", f"card/{card}/query", {"ignore_cache": True}, session)
            self.assertEqual(response["status"], "completed")
            self.assertEqual(response["data"]["cols"][1]["base_type"], "type/Decimal")
            self.assertNotEqual(response["data"]["cols"][2]["base_type"], "type/Text")
            return [
                [region, Decimal(str(amount)), Decimal(str(count))]
                for region, amount, count in response["data"]["rows"]
            ]

        with self.assertRaises(HTTPError) as denied:
            rows(None)
        self.assertEqual(denied.exception.code, 401)
        self.assertEqual(rows(reader), EXPECTED)
        with sync_playwright() as playwright:
            binary = os.getenv("CHROME_BIN")
            browser = playwright.chromium.launch(
                **({"executable_path": binary} if binary else {"channel": "chrome"})
            )
            page = browser.new_page()
            page.context.add_cookies(
                [{"name": "metabase.SESSION", "url": ORIGIN, "value": reader, "httpOnly": True}]
            )
            page.goto(f"{ORIGIN}/question/{card}")
            expect(page.get_by_text("region_0", exact=True)).to_be_visible(timeout=60000)
            expect(page.get_by_text("1,010,000", exact=True).first).to_be_visible(timeout=30000)
            browser.close()

        stop(server)
        with self.assertRaises(RuntimeError):
            ch("SELECT * FROM north_revenue", key)
        self.addCleanup(stop, start())
        self.assertEqual(rows(reader), EXPECTED)
        grant("none")
        with self.assertRaises(HTTPError) as denied:
            rows(reader)
        self.assertIn(denied.exception.code, (403, 404))
        self.assertEqual(ch("SELECT count() FROM events"), b"10000001\n")

    def test_three_sources_with_s3_emulator(self):
        s3 = ThreadedMotoServer(ip_address="127.0.0.1", port=0, verbose=False)
        s3.start()
        self.addCleanup(s3.stop)
        endpoint = f"127.0.0.1:{s3.get_host_and_port()[1]}"
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "AWS_ACCESS_KEY_ID": "test",
                    "AWS_SECRET_ACCESS_KEY": "test",
                    "AWS_REGION": "us-east-1",
                    "AWS_EC2_METADATA_DISABLED": "true",
                    "AWS_ENDPOINT_URL_S3": "http://" + endpoint,
                    "RJ_ZONES": "s3://north/zones.parquet",
                },
            )
        )
        fs = S3FileSystem(
            region="us-east-1", scheme="http", endpoint_override=endpoint, allow_bucket_creation=True
        )
        fs.create_dir("north")
        pq.write_table(
            pa.table(
                {
                    "tenant_id": ["north", "south"],
                    "region": ["region_0", "region_0"],
                    "zone": ["east", "wrong"],
                }
            ),
            "north/zones.parquet",
            filesystem=fs,
        )
        plan = json.loads(PLAN.read_text())
        plan["sources"]["zones"] = {
            "kind": "parquet",
            "connection": "RJ_ZONES",
            "columns": {"region": "string", "zone": "string"},
        }
        plan["joins"].append({"kind": "inner", "left": "accounts.region", "right": "zones.region"})
        plan["select"]["zone"] = "zones.zone"
        path = Path(self.enterContext(tempfile.TemporaryDirectory())) / "three.json"
        path.write_text(json.dumps(plan))
        self.addCleanup(stop, start(path))
        with flight.connect(f"grpc://127.0.0.1:{PORT}") as client:
            data = client.do_get(flight.Ticket(b"revenue")).read_all()
            self.assertEqual(
                data.to_pylist(),
                [{"region": "region_0", "zone": "east", "events": 1000000, "revenue": 1010000}],
            )
