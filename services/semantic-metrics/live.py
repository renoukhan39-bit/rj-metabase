"""Run the installed CLI against *disposable* loopback Metabase, SQLite and PostgreSQL."""

import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import secrets
import sqlite3
import subprocess
import tempfile
import time
import unittest

from playwright.sync_api import expect, sync_playwright
import psycopg

from rj_metrics.publisher import Endpoint, MetricError, scalar

ORIGIN = "http://127.0.0.1:8080"
DEFINITION = Path(__file__).with_name("arr.yaml").read_text()
# Overlapping account IDs, repeated amounts, nulls, credits and inactive accounts.
ROWS = [
    ("north", 1, "active", 350),
    ("north", 2, "active", 350),
    ("north", 3, "active", None),
    ("north", 4, "active", -49),
    ("north", 5, "canceled", 888),
    ("south", 1, "active", 972),
    ("south", 2, "canceled", 255),
]
CREATE = "CREATE TABLE subscriptions (tenant_id TEXT, account INTEGER, status TEXT, annual_cents INTEGER)"


def login(email, password):
    return Endpoint(ORIGIN, {}).call("POST", "/api/session", {"username": email, "password": password})[
        "id"
    ]


def provision():
    api = Endpoint(ORIGIN, {})
    token = api.call("GET", "/api/session/properties").get("setup-token")
    if not token:
        raise RuntimeError("Expected an unused, disposable Metabase")
    password = secrets.token_hex(20) + "A1!"
    user = {
        "email": "publisher@example.com",
        "password": password,
        "first_name": "Metric",
        "last_name": "Test",
    }
    setup = api.call(
        "POST", "/api/setup", {"token": token, "prefs": {"site_name": "RJ Metrics"}, "user": user}
    )
    admin = Endpoint(ORIGIN, {"X-Metabase-Session": setup["id"]})
    admin.call("POST", "/api/user", {**user, "email": "reader@example.com"})
    fixture = Path(os.environ["FIXTURE_DIR"]) / "subscriptions.sqlite"
    with sqlite3.connect(fixture) as sqlite:
        sqlite.execute(CREATE)
        sqlite.executemany("INSERT INTO subscriptions VALUES (?,?,?,?)", ROWS)
    sqlite.close()
    fixture.chmod(0o644)
    pg = {
        "host": "127.0.0.1",
        "port": int(os.environ["PGPORT"]),
        "user": "postgres",
        "password": os.environ["PGPASSWORD"],
        "dbname": "rj_metrics_test",
    }
    with psycopg.connect(**pg) as db:
        db.execute(CREATE)
        db.cursor().executemany("INSERT INTO subscriptions VALUES (%s,%s,%s,%s)", ROWS)
    sources = {}
    for engine, details in (
        ("sqlite", {"db": str(fixture), "read-only?": True}),
        ("postgres", {**pg, "ssl": False}),
    ):
        database = admin.call(
            "POST", "/api/database", {"name": engine, "engine": engine, "details": details}
        )["id"]
        for _ in range(90):
            tables = admin.call("GET", f"/api/database/{database}/metadata")["tables"]
            synced = [t for t in tables if t["name"] == "subscriptions" and len(t["fields"]) == 4]
            if synced:
                sources[engine] = (database, synced[0]["id"])
                break
            time.sleep(1)
        else:
            raise AssertionError(f"{engine} fixture did not sync")

    # A reader may consume approved metrics but cannot author arbitrary warehouse queries.
    graph = admin.call("GET", "/api/permissions/graph")
    for rules in graph["groups"]["1"].values():
        rules["create-queries"] = "no"
    admin.call("PUT", "/api/permissions/graph", graph)
    return admin, password, sources


class LiveMetrics(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.admin, cls.password, cls.sources = provision()

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.file = Path(temp.name) / "metric.yaml"
        self.file.write_text(DEFINITION)
        self.publisher = login("publisher@example.com", self.password)
        self.reader = login("reader@example.com", self.password)

    def collection(self, engine, tenant, permission):
        self.database, self.table = self.sources[engine]
        self.tenant = tenant
        self.collection_id = self.admin.call(
            "POST", "/api/collection", {"name": f"{engine} {tenant} {self.id()}"}
        )["id"]
        self.grant(permission)

    def grant(self, permission):
        graph = self.admin.call("GET", "/api/collection/graph")
        graph["groups"]["1"][str(self.collection_id)] = permission
        self.admin.call("PUT", "/api/collection/graph", graph)

    def cli(self, *args, session=None, denied=False):
        env = {
            "PATH": os.environ["PATH"],
            "MB_URL": ORIGIN,
            "MB_SESSION": self.publisher if session is None else session,
            "RJ_DATABASE_ID": str(self.database),
            "RJ_TABLE_ID": str(self.table),
            "RJ_COLLECTION_ID": str(self.collection_id),
            "RJ_WORKSPACE": self.tenant,
            "RJ_METRIC_ACL": "metabase",
            "RJ_METRICS_STATE": str(self.file.parent),
        }
        if hasattr(self, "policy"):
            env.update(RJ_METRIC_ACL="spicedb", R22_TOKEN=self.token, R22_URL=self.policy.origin)
        proc = subprocess.run(["rj-metric", *args], env=env, text=True, capture_output=True, timeout=90)
        self.assertNotIn(self.publisher, proc.stderr + proc.stdout)
        self.assertNotIn(self.reader, proc.stderr + proc.stdout)
        self.assertEqual(proc.returncode, 2 if denied else 0, proc.stderr)
        if not denied:
            return json.loads(proc.stdout)
        return proc.stderr

    def apply(self, token, **kwargs):
        return self.cli("apply", self.file, "--approve", token, **kwargs)

    def chart(self, metric):
        return self.admin.call(
            "POST",
            "/api/card",
            {
                "name": "Approved ARR",
                "type": "question",
                "display": "scalar",
                "visualization_settings": {},
                "collection_id": self.collection_id,
                "dataset_query": {
                    "type": "query",
                    "database": self.database,
                    "query": {"source-table": self.table, "aggregation": [["metric", metric]]},
                },
            },
        )["id"]

    def check_total(self, metric, chart, value):
        viewed = self.cli("query", "arr", session=self.reader)
        self.assertEqual((viewed["card_id"], viewed["value"]), (metric, value))
        for card in [metric, chart]:
            self.assertEqual(
                scalar(self.admin.call("POST", f"/api/card/{card}/query", {"ignore_cache": True})), value
            )

    def test_known_aggregates(self):
        cases = {"sum": 651, "average": 217, "min": -49, "max": 350, "count": 3, "count_distinct": 2}
        for engine in self.sources:
            self.collection(engine, "north", "none")
            for op, expected in cases.items():
                with self.subTest(engine=engine, op=op):
                    self.file.write_text(DEFINITION.replace("agg: sum", "agg: " + op))
                    self.assertEqual(self.cli("plan", self.file)["value"], expected)
            self.file.write_text(
                DEFINITION.replace("agg: sum", "agg: count").replace("expr: annual_cents", "")
            )
            self.assertEqual(self.cli("plan", self.file)["value"], 4)
            self.file.write_text(DEFINITION.replace("active", "absent"))
            self.assertIsNone(self.cli("plan", self.file)["value"])

    def test_metric_acl_is_additive_and_rechecked(self):
        self.collection("postgres", "north", "read")
        self.token = secrets.token_hex(24)
        server = subprocess.Popen(
            [
                os.getenv("SPICEDB_BIN", "spicedb"),
                "serve",
                "--grpc-addr=127.0.0.1:50082",
                "--http-enabled",
                "--http-addr=127.0.0.1:8444",
                "--metrics-enabled=false",
                "--telemetry-endpoint=",
                "--log-level=error",
            ],
            env={"SPICEDB_GRPC_PRESHARED_KEY": self.token, "PATH": os.environ["PATH"]},
        )
        self.addCleanup(server.wait, timeout=10)
        self.addCleanup(server.terminate)
        self.policy = Endpoint("http://127.0.0.1:8444", {"Authorization": "Bearer " + self.token})
        schema = """definition user {}
        definition metric {
            relation reader: user
            relation editor: user
            permission view = reader + editor
            permission publish = editor
        }"""
        for attempt in range(50):
            try:
                self.policy.call("POST", "/v1/schema/write", {"schema": schema})
                break
            except MetricError:
                if server.poll() is not None or attempt == 49:
                    raise
                time.sleep(0.1)

        def grant(session, relation, operation):
            user = Endpoint(ORIGIN, {"X-Metabase-Session": session}).call("GET", "/api/user/current")["id"]
            relationship = {
                "resource": {"objectType": "metric", "objectId": "north/arr"},
                "relation": relation,
                "subject": {"object": {"objectType": "user", "objectId": f"north/{user}"}},
            }
            self.policy.call(
                "POST",
                "/v1/relationships/write",
                {"updates": [{"operation": operation, "relationship": relationship}]},
            )

        self.assertIn("Metric permission denied", self.cli("plan", self.file, denied=True))
        grant(self.publisher, "editor", "OPERATION_TOUCH")
        plan = self.cli("plan", self.file)
        grant(self.publisher, "editor", "OPERATION_DELETE")
        self.assertIn("Metric permission denied", self.apply(plan["approve"], denied=True))
        grant(self.publisher, "editor", "OPERATION_TOUCH")
        self.assertEqual(self.apply(plan["approve"])["action"], "create")
        grant(self.reader, "reader", "OPERATION_TOUCH")
        self.assertEqual(self.cli("query", "arr", session=self.reader)["value"], 651)
        self.assertIn(
            "Metric permission denied", self.cli("query", "other", session=self.reader, denied=True)
        )
        grant(self.reader, "reader", "OPERATION_DELETE")
        self.assertIn(
            "Metric permission denied", self.cli("query", "arr", session=self.reader, denied=True)
        )
        grant(self.reader, "reader", "OPERATION_TOUCH")
        self.grant("none")
        self.cli("query", "arr", session=self.reader, denied=True)
        server.terminate()
        server.wait(timeout=10)
        self.assertIn("unavailable", self.cli("query", "arr", denied=True))

    def test_two_dialects_saved_chart_and_rollback(self):
        with sync_playwright() as playwright:
            executable = os.getenv("CHROME_BIN")
            browser = playwright.chromium.launch(
                **({"executable_path": executable} if executable else {"channel": "chrome"})
            )
            for engine in ("postgres", "sqlite"):
                with self.subTest(engine=engine):
                    self.collection(engine, "north", "read")
                    plan = self.cli("plan", self.file)
                    self.assertEqual(plan["value"], 651)
                    with ThreadPoolExecutor(2) as pool:
                        results = list(pool.map(self.apply, [plan["approve"]] * 2))
                    self.assertCountEqual([r["action"] for r in results], ["create", "unchanged"])
                    metric = results[0]["card_id"]
                    self.assertEqual(results[1]["card_id"], metric)
                    chart = self.chart(metric)
                    self.reader = login("reader@example.com", self.password)
                    page = browser.new_page()
                    page.context.add_cookies(
                        [
                            {
                                "name": "metabase.SESSION",
                                "url": ORIGIN,
                                "value": self.reader,
                                "httpOnly": True,
                            }
                        ]
                    )
                    self.check_total(metric, chart, 651)
                    page.goto(f"{ORIGIN}/question/{chart}")
                    expect(page.get_by_text("651", exact=True)).to_be_visible(timeout=60000)

                    before = self.admin.call("GET", f"/api/card/{metric}")
                    self.file.write_text(DEFINITION.replace("annual_cents", "missing"))
                    self.assertIn("Missing or ambiguous", self.apply(plan["approve"], denied=True))
                    after = self.admin.call("GET", f"/api/card/{metric}")
                    self.assertEqual(before["updated_at"], after["updated_at"])
                    self.check_total(metric, chart, 651)

                    for status, value in [("canceled", 888), ("active", 651)]:
                        self.file.write_text(DEFINITION.replace("active", status))
                        updated = self.apply(self.cli("plan", self.file)["approve"])
                        self.assertEqual((updated["action"], updated["card_id"]), ("update", metric))
                        self.check_total(metric, chart, value)
                        page.reload()
                        expect(page.get_by_text(str(value), exact=True)).to_be_visible(timeout=30000)
                    page.close()
            browser.close()

    def test_permissions_and_tenant_separation(self):
        self.collection("postgres", "north", "read")
        token = self.cli("plan", self.file)["approve"]
        self.assertIn("write permission", self.apply(token, session=self.reader, denied=True))
        north = self.apply(token)["card_id"]
        self.assertEqual(self.cli("query", "arr", session=self.reader)["value"], 651)
        self.assertIn("HTTP 401", self.cli("query", "arr", session="expired", denied=True))
        with self.assertRaises(MetricError):
            Endpoint(ORIGIN, {}).call("POST", f"/api/card/{north}/query", {})
        self.grant("none")
        self.cli("query", "arr", session=self.reader, denied=True)
        self.apply(token, session=self.reader, denied=True)
        self.assertEqual(self.cli("query", "arr")["value"], 651)
        self.collection("postgres", "south", "none")
        south = self.apply(self.cli("plan", self.file)["approve"])["card_id"]
        self.assertNotEqual(south, north)
        self.assertEqual(self.cli("query", "arr")["value"], 972)
        self.cli("query", "arr", session=self.reader, denied=True)
        self.tenant = "north"
        self.cli("query", "arr", denied=True)
        self.assertEqual(scalar(self.admin.call("POST", f"/api/card/{north}/query", {})), 651)


if __name__ == "__main__":
    unittest.main(verbosity=2)
