"""R37-F42 compiler regressions for the dependency-free roadmap gate."""

import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "services/federation/src"))
from rj_federation.plan import compile_query, load, source_query, unique

sys.path.pop(0)
SERVICE = Path(__file__).resolve().parents[3] / "services/federation"


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.plan = load(SERVICE / "example.json")

    def test_filter_before_overflow_probe(self):
        for source in self.plan["sources"].values():
            sql = source_query(source, "north", 1000)
            self.assertIn("""WHERE "tenant_id" = 'north' LIMIT 1001""", sql)
        self.assertIn(
            'INNER JOIN "accounts" ON "events"."account_id" = "accounts"."id"', compile_query(self.plan)
        )
        self.assertTrue(compile_query(self.plan).endswith("GROUP BY ALL LIMIT 10001"))

    def test_reject_sql_and_ambiguous_plans(self):
        for field, bad in (
            ("name", "a;drop"),
            ("workspace", "north' OR true --"),
            ("select", {"exposed": "accounts.unknown"}),
            ("select", {"x": "sum(events.amount) FROM accounts"}),
            ("select", {"x": "sum(accounts.region)"}),
            ("joins", []),
            ("sql", "SELECT * FROM accounts"),
        ):
            with self.subTest(field=field), self.assertRaises(ValueError):
                compile_query({**self.plan, field: bad})
        with self.assertRaises(ValueError):
            unique([("name", "a"), ("name", "b")])

    def test_only_compatible_keys_and_positive_budgets(self):
        for key in self.plan["limits"]:
            for value in (False, -1, 1.25):
                with self.subTest(key=key), self.assertRaises(ValueError):
                    compile_query({**self.plan, "limits": {**self.plan["limits"], key: value}})
        self.plan["sources"]["accounts"]["columns"]["id"] = "string"
        with self.assertRaisesRegex(ValueError, "same type"):
            compile_query(self.plan)

    def test_source_sql_cannot_be_overridden(self):
        for key, value in (
            ("connection", "postgres://host"),
            ("table", "public.x WHERE 1=1"),
            ("kind", "sql"),
            ("columns", {"id": "DOUBLE"}),
        ):
            with self.subTest(key=key), self.assertRaises(ValueError):
                plan = load(SERVICE / "example.json")
                plan["sources"]["accounts"][key] = value
                compile_query(plan)
