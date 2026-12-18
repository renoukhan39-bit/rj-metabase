"""Exercise native saved questions against disposable PostgreSQL metadata."""

import copy
import json
from concurrent.futures import ThreadPoolExecutor
import os
from unittest.mock import patch

import psycopg
import unittest

import schema_gate as gate

REPORT = {
    "version": 1,
    "workspace": "north",
    "database_id": 7,
    "tables": {"sales": {"id": "bigint", "amount": "numeric", "region": "text"}},
    "cards": [
        {
            "id": 18,
            "name": "Sales",
            "sql": "SELECT region, SUM(amount) AS total FROM sales GROUP BY region",
        },
        {"id": 32, "name": "Median inputs", "sql": "SELECT amount FROM sales WHERE amount > 0"},
        {"id": 49, "name": "Count", "sql": "SELECT count(*) AS orders FROM sales"},
    ],
}


class MigrationTest(unittest.TestCase):
    def test_rename_reports_only_broken_cards_and_compatible_schema_passes(self):
        after = copy.deepcopy(REPORT)
        after["tables"]["sales"]["gross"] = "numeric"
        self.assertEqual(gate.inspect(after)["failed"], [])
        del after["tables"]["sales"]["amount"]
        result = gate.inspect(after)
        self.assertEqual(
            [(f["card"], f["reason"]) for f in result["failed"]],
            [(18, "missing_column"), (32, "missing_column")],
        )
        self.assertEqual([row["card"] for row in result["passed"]], [49])
        self.assertNotIn("SELECT", json.dumps(result))
        for card in after["cards"]:
            card["sql"] = card["sql"].replace("amount", "gross")
        self.assertEqual(gate.inspect(after)["failed"], [])

    def test_type_migration_reports_bad_literals_without_hiding_later_cards(self):
        before = copy.deepcopy(REPORT)
        before["tables"]["sales"]["id"] = "text"
        before["cards"] = [
            {"id": 1, "name": "Customer", "sql": "SELECT region FROM sales WHERE id = 'private-ref'"},
            {"id": 2, "name": "All sales", "sql": "SELECT count(*) FROM sales"},
            {"id": 3, "name": "Region", "sql": "SELECT region FROM sales WHERE region = 'east'"},
        ]
        base = gate.inspect(before)
        self.assertEqual(base["failed"], [])
        after = copy.deepcopy(before)
        after["tables"]["sales"]["id"] = "integer"
        after["tables"]["sales"]["region"] = "smallint"
        result = gate.inspect(after, base)
        self.assertEqual(
            result["failed"],
            [{"card": 1, "reason": "invalid_value"}, {"card": 3, "reason": "invalid_value"}],
        )
        self.assertEqual(result["passed"], [base["passed"][1]])
        self.assertNotIn("private-ref", json.dumps(result))

    def test_fifty_cards_rename_and_repair_preserve_unaffected_signatures(self):
        doc = copy.deepcopy(REPORT)
        doc["cards"] = [
            dict(doc["cards"][i % 2 if i <= 35 else 2], id=i, name=f"Chart {i}") for i in range(1, 51)
        ]
        base = gate.inspect(doc)
        self.assertEqual([r["card"] for r in base["passed"]], list(range(1, 51)))
        columns = doc["tables"]["sales"]
        columns["gross"] = columns.pop("amount")
        broken = gate.inspect(doc, base)
        self.assertEqual(broken["failed"], [{"card": i, "reason": "missing_column"} for i in range(1, 36)])
        self.assertEqual(broken["passed"], base["passed"][35:])
        for card in doc["cards"]:
            card["sql"] = (
                card["sql"]
                .replace("amount", "gross")
                .replace("SELECT gross FROM", "SELECT gross AS amount FROM")
            )
        fixed = gate.inspect(doc, base)
        self.assertEqual(fixed["failed"], [])
        self.assertEqual(fixed["passed"], base["passed"])

    def test_typed_output_contract_detects_renamed_alias_type_change_and_removal(self):
        base = gate.inspect(REPORT)
        after = copy.deepcopy(REPORT)
        after["cards"][0]["sql"] = after["cards"][0]["sql"].replace("AS total", "AS dollars")
        after["tables"]["sales"]["amount"] = "integer"
        after["cards"].pop()
        failures = gate.inspect(after, base)["failed"]
        self.assertEqual(
            {r["card"]: r["reason"] for r in failures},
            {18: "output_contract_changed", 32: "output_contract_changed", 49: "card_removed"},
        )
        for key, value in (("database_id", 8), ("workspace", "south")):
            with self.assertRaisesRegex(gate.Invalid, "scope_changed"):
                gate.inspect(dict(REPORT, **{key: value}), base)
        with self.assertRaisesRegex(gate.Invalid, "broken_baseline"):
            gate.inspect(REPORT, dict(base, failed=[{}]))

    def test_rejects_unsafe_sql_even_inside_ctes(self):
        for query in (
            "DELETE FROM sales",
            "SELECT 1; UPDATE sales SET id=1",
            "WITH x AS (DELETE FROM sales RETURNING id) SELECT id FROM x",
            "SELECT id INTO copy FROM sales",
            "SELECT id FROM sales FOR UPDATE",
            "SELECT pg_sleep(60)",
            "SELECT pg_catalog.count(id) FROM sales",
            "SELECT id FROM other.sales",
            "SELECT relname FROM pg_class",
            "SELECT * FROM sales",
            "SELECT CURRENT_USER",
            "SELECT x FROM generate_series(1,3) AS x",
            "SELECT $1",
            "SELECT '100'::regclass",
            "SELECT id FROM sales WHERE id OPERATOR(pg_catalog.=) 1",
            "WITH RECURSIVE x AS (SELECT 1) SELECT 1 FROM x",
        ):
            with self.subTest(query=query), self.assertRaises(gate.Invalid):
                gate.check_statement(query, REPORT["tables"])

    def test_planner_failures_do_not_hide_other_reports(self):
        sql = [
            "SELECT unknown FROM sales",
            "SELECT id FROM vanished",
            "SELECT sum(region) FROM sales",
            "SELECT FROM",
            "SELECT id FROM sales a JOIN sales b ON true",
            "SELECT 1 AS ratio FROM sales",
        ]
        cards = [dict(id=index + 1, name="Diagnostic", sql=text) for index, text in enumerate(sql)]
        result = gate.inspect(dict(REPORT, cards=cards))
        self.assertEqual(
            [r["reason"] for r in result["failed"]],
            [
                "missing_column",
                "missing_table",
                "invalid_function_or_type",
                "sql_syntax",
                "ambiguous_column",
            ],
        )
        self.assertEqual([(r["card"], r["method"]) for r in result["passed"]], [(6, "explain")])

    def test_parallel_workspaces_with_identical_ids_never_share_tables(self):
        south = copy.deepcopy(REPORT)
        south["workspace"] = "south"
        del south["tables"]["sales"]["region"]
        with ThreadPoolExecutor(max_workers=4) as pool:
            results = list(pool.map(gate.inspect, [REPORT, south, REPORT, south]))
        self.assertEqual([[f["card"] for f in r["failed"]] for r in results], [[], [18], [], [18]])
        self.assertNotEqual(results[0]["sha256"], results[1]["sha256"])
        self.assertEqual(results[0], results[2])
        self.assertEqual(results[1], results[3])

    def test_real_statement_timeout_after_prepare_has_metadata_but_bad_sql_still_fails(self):
        def slow_plan(db, statement):
            db.execute("SET statement_timeout = '15ms'")
            return db.execute("SELECT pg_sleep(1)")

        doc = copy.deepcopy(REPORT)
        doc["cards"][1]["sql"] = "SELECT absent FROM sales"
        ordinary = gate.inspect(doc)
        with patch("schema_gate.explain", side_effect=slow_plan):
            fallback = gate.inspect(doc)
        self.assertEqual([r["method"] for r in fallback["passed"]], ["metadata_only"] * 2)
        self.assertEqual([r["shape"] for r in ordinary["passed"]], [r["shape"] for r in fallback["passed"]])
        self.assertEqual(fallback["failed"], [{"card": 32, "reason": "missing_column"}])

    def test_no_live_database_or_query_execution(self):
        with patch.dict(os.environ, RJ_BI_PORT="", RJ_BI_PASSWORD=""):
            with self.assertRaisesRegex(gate.Invalid, "disposable"):
                gate.inspect(REPORT)
        with gate.connect() as db:
            gate.catalog(db, REPORT["tables"])
            self.assertEqual(db.execute("SHOW transaction_read_only").fetchone(), ("on",))
            self.assertFalse(
                db.execute("SELECT rolsuper FROM pg_roles WHERE rolname=current_user").fetchone()[0]
            )
            with self.assertRaises(psycopg.errors.ReadOnlySqlTransaction):
                db.execute("CREATE TABLE public.forbidden (id integer)")
            with (
                self.assertRaisesRegex(gate.Invalid, "missing_plan"),
                patch("schema_gate.explain", return_value=None),
            ):
                gate.check_card(db, REPORT["cards"][0], REPORT["tables"])
            self.assertEqual(
                db.execute(
                    "SELECT count(*) FROM pg_prepared_statements WHERE name LIKE 'card_%'"
                ).fetchone(),
                (0,),
            )

    def test_view_query_aliases_and_fixed_casts(self):
        card = {
            "id": 98,
            "name": "Rollup",
            "sql": """
            WITH amounts AS (SELECT id, amount::numeric AS v FROM sales)
            SELECT s.region, sum(a.v) AS total FROM amounts AS a
            JOIN sales AS s ON s.id = a.id GROUP BY s.region
        """,
        }
        result = gate.inspect(dict(REPORT, cards=[card]))
        self.assertEqual(result["failed"], [])
        self.assertEqual(result["passed"][0]["method"], "explain")
